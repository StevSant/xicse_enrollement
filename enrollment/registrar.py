import json
import re
from time import perf_counter
from typing import Dict, Any
import requests
from bs4 import BeautifulSoup
from .logger_setup import setup_logging

_SESSION_EXPIRED_MARKERS = (
    "Se venció el tiempo de sesión",
    "Redireccionando al inicio",
)


class SessionExpiredError(Exception):
    """Raised when the server indicates the session has expired."""


class CourseListUnavailableError(Exception):
    """Raised when the course endpoint returns a non-course response."""


class EnrollmentOutcomeUnknown(Exception):
    """The enrollment POST may have reached the server, but its result is unknown."""


class EnrollmentSkipped(Exception):
    """The portal rejected a request for a known, non-transient business rule."""


_COURSE_PAGE_SIZE = 200  # exact page size used by the portal's own AJAX UI
_FETCH_TIMEOUT = (10, 180)
_ENROLLMENT_TIMEOUT = (5, 20)
_TRANSIENT_EXCEPTIONS = (
    requests.exceptions.Timeout,
    requests.exceptions.ReadTimeout,
    requests.exceptions.ConnectionError,
)

logger = setup_logging()


def fetch_periodo(html: str) -> int:
    """Auto-detecta el ID del periodo académico activo desde el HTML de gestregistro.

    Parsea el <select id="idperiodo"> recibido como argumento: el HTML parcial
    que devuelve el endpoint gestregistro/gestregistro (ya obtenido como preflight
    en el flujo de autenticación, por lo que no se hace ninguna petición extra).

    El value de cada opción tiene formato '{idperiododocente}-{idtipociclo}',
    por lo que se extrae la primera parte.

    Retorna el idperiododocente como int.
    Lanza RuntimeError si no puede determinarse.
    """
    logger.info("Auto-detectando ID de periodo desde HTML de gestregistro...")
    soup = BeautifulSoup(html, "html.parser")
    select = soup.find("select", {"id": "idperiodo"})
    if not select:
        raise RuntimeError(
            "No se encontró <select id='idperiodo'> en la página de registro"
        )

    periodos: list[dict] = []
    for opt in select.find_all("option"):
        value = opt.get("value", "").strip()
        text = opt.get_text(strip=True)
        if not value:
            continue
        id_periodo_str = value.split("-")[0]
        if not id_periodo_str.isdigit():
            continue
        periodos.append({"id": int(id_periodo_str), "text": text, "value": value})

    if not periodos:
        raise RuntimeError("El select de periodos está vacío")

    logger.info("Periodos disponibles:")
    for p in periodos:
        logger.info("  [%s] %s", p["id"], p["text"])

    # Preferencia: PERIODO ORDINARIO sin especializaciones de facultad
    # (excluir MEDICINA, SALUD, PRÁCTICAS, IDIOMAS, EXTENSIONES, etc.)
    _EXCLUIR = re.compile(
        r"MEDICINA|SALUD|PRÁCTICAS|IDIOMAS|EXTENSIONES|NIVELACION",
        re.IGNORECASE,
    )
    candidatos = [
        p
        for p in periodos
        if "ORDINARIO" in p["text"].upper() and not _EXCLUIR.search(p["text"])
    ]

    if not candidatos:
        # Fallback: cualquier PERIODO ORDINARIO
        candidatos = [p for p in periodos if "ORDINARIO" in p["text"].upper()]

    if not candidatos:
        # Último recurso: el último de la lista
        candidatos = [periodos[-1]]

    # Tomar el más reciente (mayor ID)
    elegido = max(candidatos, key=lambda p: p["id"])
    logger.info(
        "Periodo seleccionado automáticamente: [%s] %s", elegido["id"], elegido["text"]
    )
    return elegido["id"]


def fetch_cursos(
    session: requests.Session, id_periodo: int, nivel: int
) -> Dict[str, Any]:
    """Solicita la lista de cursos al endpoint y devuelve el JSON parseado."""
    url = "https://aulavirtual.uleam.edu.ec/xisce/estudiante/index.php/gestregistro/cargarcursos"
    logger.info(
        "Solicitando lista de cursos (id_periodo=%s, nivel=%s)", id_periodo, nivel
    )

    started = perf_counter()
    try:
        start = 0
        first_page: Dict[str, Any] | None = None
        materias: list[Dict[str, Any]] = []

        while True:
            # This is intentionally one long-running request. The portal's
            # own UI uses the same payload and waits for it; retrying before
            # it finishes can leave overlapping expensive queries running on
            # the already overloaded server.
            r = session.post(
                url,
                data={
                    "start": start,
                    "limit": _COURSE_PAGE_SIZE,
                    "idperiododocente": id_periodo,
                    "nivel": nivel,
                },
                timeout=_FETCH_TIMEOUT,
                headers={
                    "Accept": "application/json, text/javascript, */*; q=0.01",
                    "X-Requested-With": "XMLHttpRequest",
                    "Origin": "https://aulavirtual.uleam.edu.ec",
                    "Referer": (
                        "https://aulavirtual.uleam.edu.ec/"
                        "xisce/estudiante/index.php/gestregistro/gestregistro"
                    ),
                },
            )
            elapsed = perf_counter() - started
            if r.status_code >= 500:
                logger.warning(
                    "cargarcursos respondió HTTP %s tras %.2fs",
                    r.status_code,
                    elapsed,
                )
            r.raise_for_status()

            text = r.content.decode("utf-8-sig")
            logger.debug("Respuesta cargarcursos (start=%d): %s", start, text[:500])

            if any(m in text for m in _SESSION_EXPIRED_MARKERS):
                logger.warning(
                    "cargarcursos devolvió una respuesta de sesión inválida "
                    "(HTTP %s, URL final=%s): %s",
                    r.status_code,
                    r.url,
                    text[:300].replace("\n", " "),
                )
                raise SessionExpiredError("Sesión expirada al cargar cursos")

            try:
                page = json.loads(text)
            except json.JSONDecodeError as exc:
                logger.warning(
                    "cargarcursos devolvió una respuesta no JSON "
                    "(HTTP %s, URL final=%s): %s",
                    r.status_code,
                    r.url,
                    text[:300].replace("\n", " "),
                )
                raise CourseListUnavailableError(
                    "El endpoint de cursos no devolvió JSON"
                ) from exc

            if not isinstance(page, dict):
                raise CourseListUnavailableError(
                    "El endpoint de cursos devolvió un JSON con formato inesperado"
                )

            if first_page is None:
                first_page = page
            page_materias = page.get("materias", [])
            if not isinstance(page_materias, list):
                raise RuntimeError("La respuesta de cursos no contiene una lista de materias")
            materias.extend(item for item in page_materias if isinstance(item, dict))

            total = page.get("cant_m")
            try:
                total = int(total) if total is not None else len(materias)
            except (TypeError, ValueError):
                total = len(materias)

            received = len(page_materias)
            if received == 0 or start + received >= total or received < _COURSE_PAGE_SIZE:
                break
            start += received

        data = first_page or {}
        data["materias"] = materias
        data["cant_m"] = len(materias)
        logger.info(
            "Lista de cursos recibida en %.2fs (%d materia(s))",
            perf_counter() - started,
            len(materias),
        )
        return data
    except requests.exceptions.Timeout as exc:
        logger.error(
            "El portal no respondió la lista de cursos dentro de %.0fs: %s",
            _FETCH_TIMEOUT[1],
            exc,
        )
        raise
    except Exception:
        logger.exception(
            "No se pudo cargar la lista de cursos tras %.2fs",
            perf_counter() - started,
        )
        raise


def inscribir_curso(session: requests.Session, curso: Dict[str, Any]) -> bool:
    """Intenta inscribir un curso.

    Devuelve ``True`` si el servidor confirmó la inscripción (``codMsg == 1``),
    ``False`` en cualquier otro caso (sin cupos, ya inscrito, etc.).
    Lanza excepción si la respuesta HTTP no es 200 o no es JSON válido.
    """
    url_inscribir = "https://aulavirtual.uleam.edu.ec/xisce/estudiante/index.php/gestregistro/adicionarregistro"
    payload_inscribir = {
        "idcurso": curso["idcurso"],
        "idhorario": curso["idhorario"],
        "idmateria": curso["idmateria"],
        "idperiododocente": curso["idperiododocente"],
        "creditos": curso.get("creditos"),
        "nivel": curso.get("nivel"),
        "idtipomateria": curso.get("idtipomateria"),
    }

    nombre = curso.get("descripcion", "<sin descripcion>")
    paralelo = curso.get("paralelo", "?")
    logger.info("Intentando inscripción: %s (paralelo %s)", nombre, paralelo)

    started = perf_counter()
    try:
        # This POST changes enrollment state. Never blindly repeat it after a
        # timeout: the server may have committed the enrollment already.
        resp = session.post(
            url_inscribir,
            data=payload_inscribir,
            timeout=_ENROLLMENT_TIMEOUT,
        )
        resp.raise_for_status()
    except _TRANSIENT_EXCEPTIONS as exc:
        raise EnrollmentOutcomeUnknown(
            f"Resultado incierto al inscribir {nombre}; no se repetirá el POST automáticamente"
        ) from exc
    except requests.exceptions.HTTPError as exc:
        status = exc.response.status_code if exc.response is not None else None
        if status is not None and status >= 500:
            raise EnrollmentOutcomeUnknown(
                f"Resultado incierto al inscribir {nombre}; el servidor devolvió HTTP {status}"
            ) from exc
        raise

    resp_text = resp.content.decode("utf-8-sig")
    if any(m in resp_text for m in _SESSION_EXPIRED_MARKERS):
        raise SessionExpiredError(f"Sesión expirada al inscribir {nombre}")

    try:
        resultado = json.loads(resp_text)
    except json.JSONDecodeError as exc:
        logger.warning("Respuesta no-JSON para %s: %s", nombre, resp.text[:200])
        raise EnrollmentOutcomeUnknown(
            f"Respuesta no-JSON al inscribir {nombre}; el resultado debe verificarse"
        ) from exc

    cod = resultado.get("codMsg")
    mensaje = resultado.get("mensaje", "")
    logger.debug(
        "Respuesta adicionarregistro para %s: codMsg=%s mensaje=%s",
        nombre,
        cod,
        mensaje,
    )

    if cod == 1:
        logger.info(
            "✓ Inscripción exitosa: %s paralelo %s (%.2fs)",
            nombre,
            paralelo,
            perf_counter() - started,
        )
        return True
    elif cod == 2:
        logger.info("(ya inscrito) %s paralelo %s: %s", nombre, paralelo, mensaje)
        return False
    elif cod == 3 and "otro paralelo" in mensaje.lower():
        raise EnrollmentSkipped(
            f"{nombre}: ya existe una inscripción en otro paralelo del mismo nivel"
        )
    else:
        logger.warning(
            "✗ No se pudo inscribir %s paralelo %s — codMsg=%s: %s",
            nombre,
            paralelo,
            cod,
            mensaje,
        )
        return False


def _curso_key(curso: Dict[str, Any]) -> tuple[Any, Any, Any]:
    return (
        str(curso.get("idcurso")) if curso.get("idcurso") is not None else None,
        str(curso.get("idhorario")) if curso.get("idhorario") is not None else None,
        str(curso.get("idmateria")) if curso.get("idmateria") is not None else None,
    )


def reconciliar_inscripciones(
    session: requests.Session,
    cursos: list[Dict[str, Any]],
    id_periodo: int,
    nivel: int,
) -> tuple[list[Dict[str, Any]], list[Dict[str, Any]], list[Dict[str, Any]]]:
    """Reconciles uncertain POSTs before deciding whether a retry is safe.

    Returns ``(confirmed, safe_to_retry, unresolved)``. A fresh course list is
    the only safe way available in this API to distinguish a lost response
    from a failed enrollment.
    """
    if not cursos:
        return [], [], []

    try:
        data = fetch_cursos(session, id_periodo, nivel)
    except Exception:
        logger.exception("No se pudo reconciliar el estado de inscripciones inciertas")
        return [], [], cursos

    materias = data.get("materias", []) if isinstance(data, dict) else []
    actuales = {
        _curso_key(curso): curso
        for curso in materias
        if isinstance(curso, dict)
    }
    confirmed: list[Dict[str, Any]] = []
    safe_to_retry: list[Dict[str, Any]] = []
    unresolved: list[Dict[str, Any]] = []

    for curso in cursos:
        actual = actuales.get(_curso_key(curso))
        if actual is not None and actual.get("boton") != "Registrarme":
            confirmed.append(curso)
        elif actual is not None and actual.get("boton") == "Registrarme":
            safe_to_retry.append(curso)
        else:
            unresolved.append(curso)

    return confirmed, safe_to_retry, unresolved
