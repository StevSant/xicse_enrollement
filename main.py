from enrollment.logger_setup import setup_logging
from enrollment.config import load_config
from enrollment.auth import obtener_session
from enrollment.registrar import fetch_periodo, fetch_cursos, inscribir_curso


logger = setup_logging()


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

    try:
        data = fetch_cursos(session, id_periodo, nivel)
    except Exception:
        logger.exception("Fallo al obtener la lista de cursos")
        return 1

    materias = data.get("materias")
    if not materias:
        logger.error("No se encontraron materias en la respuesta del servidor")
        return 1

    logger.info("Se encontraron %d cursos", len(materias))

    inscritos = []
    fallidos = []

    for curso in materias:
        paralelo = curso.get("paralelo", "").upper()
        nombre = curso.get("descripcion", "<sin descripcion>")
        logger.info("Detectado: %s (paralelo %s)", nombre, paralelo)
        if paralelo == paralelo_objetivo:
            boton = curso.get("boton", "Registrarme")
            if boton != "Registrarme":
                logger.info("(ya inscrito) %s paralelo %s — boton='%s'", nombre, paralelo, boton)
                continue
            try:
                ok = inscribir_curso(session, curso)
                (inscritos if ok else fallidos).append(nombre)
            except Exception:
                logger.exception("Error al intentar inscribir %s", nombre)
                fallidos.append(nombre)
        else:
            logger.debug(
                "Salteando %s: paralelo %s distinto de objetivo %s",
                nombre,
                paralelo,
                paralelo_objetivo,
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

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
