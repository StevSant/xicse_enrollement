import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from enrollment.logger_setup import setup_logging
from enrollment.config import load_config
from enrollment.auth import obtener_session
from enrollment.registrar import fetch_periodo, fetch_cursos, inscribir_curso, SessionExpiredError

_MAX_GLOBAL_RETRIES = 5
_GLOBAL_BACKOFF = 0.5  # backoff mínimo entre rondas de reintento
_MAX_WORKERS = 6  # más hilos paralelos para inscripción

logger = setup_logging()


def _filtrar_cursos(materias, paralelo_objetivo):
    """Filtra los cursos del paralelo objetivo que necesitan inscripción."""
    a_inscribir = []
    for curso in materias:
        paralelo = curso.get("paralelo", "").upper()
        nombre = curso.get("descripcion", "<sin descripcion>")
        logger.info("Detectado: %s (paralelo %s)", nombre, paralelo)
        if paralelo != paralelo_objetivo:
            logger.debug(
                "Salteando %s: paralelo %s distinto de objetivo %s",
                nombre, paralelo, paralelo_objetivo,
            )
            continue
        boton = curso.get("boton", "Registrarme")
        if boton != "Registrarme":
            logger.info(
                "(ya inscrito) %s paralelo %s — boton='%s'", nombre, paralelo, boton
            )
            continue
        a_inscribir.append(curso)
    return a_inscribir


def _inscribir_paralelo(session, cursos):
    """Envía todas las inscripciones en paralelo usando hilos.

    Devuelve (inscritos, fallidos, pendientes, session_expired).
    """
    inscritos = []
    fallidos = []
    pendientes = []

    if not cursos:
        return inscritos, fallidos, pendientes, False

    workers = min(_MAX_WORKERS, len(cursos))
    logger.info("Enviando %d inscripción(es) en paralelo (%d hilos)...", len(cursos), workers)

    with ThreadPoolExecutor(max_workers=workers) as pool:
        futuro_a_curso = {
            pool.submit(inscribir_curso, session, curso): curso
            for curso in cursos
        }
        session_expired = False
        for futuro in as_completed(futuro_a_curso):
            curso = futuro_a_curso[futuro]
            nombre = curso.get("descripcion", "<sin descripcion>")
            try:
                ok = futuro.result()
                (inscritos if ok else fallidos).append(nombre)
            except SessionExpiredError:
                logger.warning("Sesión expirada al inscribir %s", nombre)
                session_expired = True
                pendientes.append(curso)
            except Exception:
                logger.exception("Error al inscribir %s", nombre)
                pendientes.append(curso)

    return inscritos, fallidos, pendientes, session_expired


def main() -> int:
    cfg = load_config()

    username = cfg.get("username") or ""
    password = cfg.get("password") or ""
    if not username or not password:
        logger.error(
            "No se han proporcionado credenciales. Define ULEAM_USER y ULEAM_PASS en el entorno."
        )
        return 2

    id_periodo = cfg["id_periodo"]
    nivel = cfg["nivel"]
    paralelo_objetivo = cfg["paralelo_objetivo"]

    try:
        session, gestregistro_html = obtener_session(username, password)
    except Exception:
        logger.exception("No fue posible obtener sesión autenticada; abortando")
        return 1

    if id_periodo is None:
        try:
            id_periodo = fetch_periodo(gestregistro_html)
        except Exception:
            logger.exception(
                "No se pudo auto-detectar el periodo; define ID_PERIODO en .env"
            )
            return 1
    else:
        logger.info("Usando ID_PERIODO desde .env: %s", id_periodo)

    for _fetch_attempt in range(3):
        try:
            data = fetch_cursos(session, id_periodo, nivel)
            break
        except SessionExpiredError:
            logger.warning("Sesión expirada al cargar cursos; re-autenticando...")
            try:
                session, gestregistro_html = obtener_session(username, password)
            except Exception:
                logger.exception("No se pudo re-autenticar tras expiración de sesión")
                return 1
        except Exception:
            logger.exception("Fallo al obtener la lista de cursos")
            return 1
    else:
        logger.error("Sesión sigue expirando tras múltiples re-autenticaciones")
        return 1

    materias = data.get("materias")
    if not materias:
        logger.error("No se encontraron materias en la respuesta del servidor")
        return 1

    logger.info("Se encontraron %d cursos", len(materias))

    cursos_objetivo = _filtrar_cursos(materias, paralelo_objetivo)
    if not cursos_objetivo:
        logger.info("No hay cursos pendientes de inscripción para paralelo %s", paralelo_objetivo)
        return 0

    inscritos, fallidos, pendientes, _needs_reauth = _inscribir_paralelo(session, cursos_objetivo)

    # Reintentar cursos que fallaron por errores transitorios
    for ronda in range(1, _MAX_GLOBAL_RETRIES + 1):
        if not pendientes:
            break
        wait = _GLOBAL_BACKOFF * ronda
        logger.info(
            "Reintentando %d curso(s) pendiente(s) en %.0fs (ronda %d/%d)...",
            len(pendientes), wait, ronda, _MAX_GLOBAL_RETRIES,
        )
        time.sleep(wait)

        # Re-autenticarse si la sesión expiró o tras varias rondas
        if _needs_reauth or ronda >= 2:
            logger.info("Re-autenticando sesión...")
            try:
                session, _ = obtener_session(username, password)
                _needs_reauth = False
            except Exception:
                logger.warning("No se pudo re-autenticar; reintentando con sesión actual")

        r_inscritos, r_fallidos, nuevos_pendientes, _needs_reauth = _inscribir_paralelo(session, pendientes)
        inscritos.extend(r_inscritos)
        fallidos.extend(r_fallidos)
        pendientes = nuevos_pendientes

    # Cursos que agotaron todos los reintentos
    for curso in pendientes:
        fallidos.append(curso.get("descripcion", "<sin descripcion>"))

    logger.info(
        "Resumen: %d inscripción(es) exitosa(s), %d fallida(s).",
        len(inscritos),
        len(fallidos),
    )
    if inscritos:
        for n in inscritos:
            logger.info("  ✓ %s", n)
    if fallidos:
        for n in fallidos:
            logger.info("  ✗ %s", n)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
