import time
import requests
from enrollment.logger_setup import setup_logging
from enrollment.config import load_config
from enrollment.auth import obtener_session
from enrollment.registrar import (
    CourseListUnavailableError,
    EnrollmentOutcomeUnknown,
    EnrollmentSkipped,
    SessionExpiredError,
    fetch_cursos,
    fetch_periodo,
    inscribir_curso,
)

_MAX_GLOBAL_RETRIES = 2
_GLOBAL_BACKOFF = 2.0
_ENROLLMENT_REQUEST_DELAY = 0.5

logger = setup_logging()


def _es_error_transitorio_de_cursos(exc: Exception) -> bool:
    """Returns whether loading the read-only course list can be retried."""
    if isinstance(exc, (requests.exceptions.Timeout, requests.exceptions.ConnectionError)):
        return True
    if isinstance(exc, requests.exceptions.HTTPError):
        response = exc.response
        return response is not None and response.status_code in (429, 500, 502, 503, 504)
    if isinstance(exc, CourseListUnavailableError):
        return True
    return False


def _cargar_cursos_hasta_disponible(
    session,
    id_periodo,
    nivel,
    username,
    password,
    deadline_at,
    retry_backoff_seconds,
    retry_backoff_max_seconds,
):
    """Keeps the read-only course request alive through an enrollment peak.

    ``fetch_cursos`` itself performs one portal-style long request. This outer
    loop retries only after that request has finished with a transient error,
    preventing overlapping expensive queries on the portal.
    """
    backoff = float(retry_backoff_seconds)
    last_error = None
    attempt = 0

    while True:
        attempt += 1
        try:
            return session, fetch_cursos(session, id_periodo, nivel)
        except SessionExpiredError as exc:
            last_error = exc
            logger.warning(
                "Sesión expirada al cargar cursos; re-autenticando antes de continuar..."
            )
            try:
                if deadline_at - time.monotonic() <= 0:
                    raise TimeoutError("Se agotó el plazo antes de re-autenticar")
                old_session = session
                session, _ = obtener_session(username, password)
                old_session.close()
                logger.info(
                    "Re-autenticación completada; se esperará antes de repetir "
                    "la consulta de cursos"
                )
                backoff = float(retry_backoff_seconds)
            except Exception as reauth_error:
                last_error = reauth_error
                logger.warning(
                    "La re-autenticación también falló durante la recuperación: %s",
                    reauth_error,
                )
        except Exception as exc:
            if not _es_error_transitorio_de_cursos(exc):
                raise
            last_error = exc

        remaining = deadline_at - time.monotonic()
        if remaining <= 0:
            logger.error(
                "Se agotó el plazo de recuperación de cursos después de %d intento(s)",
                attempt,
            )
            if last_error is not None:
                raise last_error
            raise RuntimeError("Se agotó el plazo de recuperación de cursos")

        wait = min(backoff, remaining)
        logger.warning(
            "Carga de cursos no disponible (intento %d). "
            "Esperando %.0fs antes de reintentar; quedan %.0fs del plazo...",
            attempt,
            wait,
            remaining,
        )
        time.sleep(wait)
        backoff = min(backoff * 2, float(retry_backoff_max_seconds))


def _filtrar_cursos(materias, paralelo_objetivo):
    """Filtra los cursos del paralelo objetivo que necesitan inscripción."""
    a_inscribir = []
    niveles_con_registro = {
        curso.get("nivel")
        for curso in materias
        if curso.get("boton") == "Retirarme"
    }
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
        if curso.get("nivel") in niveles_con_registro:
            logger.info(
                "Omitiendo %s paralelo %s: ya existe una inscripción en otro paralelo del nivel %s",
                nombre,
                paralelo,
                curso.get("nivel"),
            )
            continue
        a_inscribir.append(curso)
    return a_inscribir


def _reconciliar_inciertos(
    session,
    inciertos,
    id_periodo,
    nivel,
    needs_reauth,
    username,
    password,
    course_deadline_at,
    course_retry_backoff_seconds,
    course_retry_backoff_max_seconds,
):
    """Refresh auth before reconciling any enrollment with an unknown result."""
    if not inciertos:
        return session, [], [], [], needs_reauth

    if needs_reauth:
        logger.info("Re-autenticando antes de reconciliar inscripciones inciertas...")
        try:
            session, _ = obtener_session(username, password)
            needs_reauth = False
        except Exception:
            logger.exception("No se pudo re-autenticar para reconciliar inscripciones")
            return session, [], [], inciertos, True

    try:
        session, data = _cargar_cursos_hasta_disponible(
            session,
            id_periodo,
            nivel,
            username,
            password,
            course_deadline_at,
            course_retry_backoff_seconds,
            course_retry_backoff_max_seconds,
        )
        materias = data.get("materias", [])
    except Exception:
        logger.exception("No se pudo reconciliar el estado de inscripciones inciertas")
        return session, [], [], inciertos, needs_reauth

    actuales = {
        (
            str(curso.get("idcurso")),
            str(curso.get("idhorario")),
            str(curso.get("idmateria")),
        ): curso
        for curso in materias
        if isinstance(curso, dict)
    }
    confirmados = []
    seguros_para_reintento = []
    no_resueltos = []
    for curso in inciertos:
        actual = actuales.get(
            (
                str(curso.get("idcurso")),
                str(curso.get("idhorario")),
                str(curso.get("idmateria")),
            )
        )
        if actual is not None and actual.get("boton") != "Registrarme":
            confirmados.append(curso)
        elif actual is not None and actual.get("boton") == "Registrarme":
            seguros_para_reintento.append(curso)
        else:
            no_resueltos.append(curso)

    return session, confirmados, seguros_para_reintento, no_resueltos, needs_reauth


def _inscribir_paralelo(session, cursos):
    """Envía inscripciones con backpressure y una sola petición activa.

    El endpoint de inscripción modifica estado y el servidor se satura durante
    la matrícula. Procesar una petición por vez evita sobrecargarlo y evita
    compartir una ``requests.Session`` mutable entre hilos.

    Devuelve (inscritos, fallidos, pendientes, inciertos, session_expired).
    """
    inscritos = []
    fallidos = []
    pendientes = []
    inciertos = []

    if not cursos:
        return inscritos, fallidos, pendientes, inciertos, False

    logger.info("Enviando %d inscripción(es) con una petición activa...", len(cursos))
    session_expired = False
    for index, curso in enumerate(cursos):
        if index:
            time.sleep(_ENROLLMENT_REQUEST_DELAY)
        nombre = curso.get("descripcion", "<sin descripcion>")
        try:
            ok = inscribir_curso(session, curso)
            (inscritos if ok else fallidos).append(nombre)
        except SessionExpiredError:
            logger.warning("Sesión expirada al inscribir %s", nombre)
            session_expired = True
            inciertos.append(curso)
            # Do not send more requests with an expired session. Courses that
            # were not started are safe to retry after re-authentication.
            pendientes.extend(cursos[index + 1 :])
            break
        except EnrollmentOutcomeUnknown:
            logger.warning("Resultado incierto al inscribir %s", nombre)
            inciertos.append(curso)
        except EnrollmentSkipped as exc:
            logger.info("Inscripción omitida: %s", exc)
        except Exception:
            # Non-transient failures are not replayed against a state-changing
            # endpoint. They are reported to the caller instead.
            logger.exception("Error no recuperable al inscribir %s", nombre)
            fallidos.append(nombre)

    return inscritos, fallidos, pendientes, inciertos, session_expired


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

    course_deadline_at = time.monotonic() + cfg["course_load_deadline_seconds"]

    try:
        session, data = _cargar_cursos_hasta_disponible(
            session,
            id_periodo,
            nivel,
            username,
            password,
            course_deadline_at,
            cfg["course_retry_backoff_seconds"],
            cfg["course_retry_backoff_max_seconds"],
        )
    except Exception:
        logger.exception("Fallo al obtener la lista de cursos durante el plazo de recuperación")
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

    inscritos, fallidos, pendientes, inciertos, _needs_reauth = _inscribir_paralelo(
        session, cursos_objetivo
    )

    if inciertos:
        (
            session,
            confirmados,
            seguros_para_reintento,
            inciertos,
            _needs_reauth,
        ) = _reconciliar_inciertos(
            session,
            inciertos,
            id_periodo,
            nivel,
            _needs_reauth,
            username,
            password,
            course_deadline_at,
            cfg["course_retry_backoff_seconds"],
            cfg["course_retry_backoff_max_seconds"],
        )
        inscritos.extend(
            curso.get("descripcion", "<sin descripcion>") for curso in confirmados
        )
        pendientes.extend(seguros_para_reintento)

    # Only session-expired requests and POSTs proven safe by reconciliation are
    # retried. Never replay an enrollment whose outcome is still unknown.
    for ronda in range(1, _MAX_GLOBAL_RETRIES + 1):
        if not pendientes:
            break
        wait = _GLOBAL_BACKOFF * (2 ** (ronda - 1))
        logger.info(
            "Reintentando %d curso(s) pendiente(s) en %.0fs (ronda %d/%d)...",
            len(pendientes), wait, ronda, _MAX_GLOBAL_RETRIES,
        )
        time.sleep(wait)

        if _needs_reauth:
            logger.info("Re-autenticando sesión...")
            try:
                session, _ = obtener_session(username, password)
                _needs_reauth = False
            except Exception:
                logger.exception("No se pudo re-autenticar; no se repetirán los POST")
                break

        (
            r_inscritos,
            r_fallidos,
            nuevos_pendientes,
            r_inciertos,
            _needs_reauth,
        ) = _inscribir_paralelo(session, pendientes)
        inscritos.extend(r_inscritos)
        fallidos.extend(r_fallidos)
        pendientes = nuevos_pendientes

        if r_inciertos:
            (
                session,
                confirmados,
                seguros_para_reintento,
                r_inciertos,
                _needs_reauth,
            ) = _reconciliar_inciertos(
                session,
                r_inciertos,
                id_periodo,
                nivel,
                _needs_reauth,
                username,
                password,
                course_deadline_at,
                cfg["course_retry_backoff_seconds"],
                cfg["course_retry_backoff_max_seconds"],
            )
            inscritos.extend(
                curso.get("descripcion", "<sin descripcion>")
                for curso in confirmados
            )
            pendientes.extend(seguros_para_reintento)
            inciertos.extend(r_inciertos)

    # Cursos que agotaron todos los reintentos
    for curso in pendientes:
        fallidos.append(curso.get("descripcion", "<sin descripcion>"))

    for curso in inciertos:
        logger.error(
            "? Resultado incierto; verificar manualmente: %s",
            curso.get("descripcion", "<sin descripcion>"),
        )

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

    return 1 if fallidos or inciertos else 0


if __name__ == "__main__":
    raise SystemExit(main())
