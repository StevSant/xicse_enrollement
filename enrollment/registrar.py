import json
import re
import time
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

_MAX_RETRIES = 4
_BACKOFF_BASE = 0.3
# Timeouts ultra-cortos: en época de matrículas, si no responde en 4-8s,
# esa conexión está muerta. Cortar rápido y reintentar.
_ESCALATING_TIMEOUTS = (4, 6, 8, 10)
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


def _is_transient(exc: Exception) -> bool:
    if isinstance(exc, _TRANSIENT_EXCEPTIONS):
        return True
    if isinstance(exc, requests.exceptions.HTTPError):
        return exc.response is not None and exc.response.status_code in (500, 502, 503, 504)
    return False


def fetch_cursos(
    session: requests.Session, id_periodo: int, nivel: int
) -> Dict[str, Any]:
    """Solicita la lista de cursos al endpoint y devuelve el JSON parseado."""
    url = "https://aulavirtual.uleam.edu.ec/xisce/estudiante/index.php/gestregistro/cargarcursos"
    payload = {"limit": 200, "idperiododocente": id_periodo, "nivel": nivel}

    logger.info(
        "Solicitando lista de cursos (id_periodo=%s, nivel=%s)", id_periodo, nivel
    )

    for intento in range(1, _MAX_RETRIES + 1):
        read_timeout = _ESCALATING_TIMEOUTS[min(intento - 1, len(_ESCALATING_TIMEOUTS) - 1)]
        try:
            r = session.post(
                url,
                data=payload,
                timeout=(5, read_timeout),
                headers={"Accept": "application/json, text/javascript, */*; q=0.01"},
            )
            r.raise_for_status()

            text = r.content.decode("utf-8-sig")
            logger.debug("Respuesta cargarcursos: %s", text[:500])

            if any(m in text for m in _SESSION_EXPIRED_MARKERS):
                raise SessionExpiredError("Sesión expirada al cargar cursos")

            try:
                data = json.loads(text)
            except json.JSONDecodeError as exc:
                logger.exception("Error parseando JSON de cursos: %s", exc)
                logger.debug("Contenido recibido (truncado): %s", text[:2000])
                raise
            return data
        except Exception as exc:
            if _is_transient(exc) and intento < _MAX_RETRIES:
                wait = min(_BACKOFF_BASE * intento, 3)
                logger.warning(
                    "Error transitorio al cargar cursos (intento %d/%d, timeout=%ds: %s). "
                    "Reintentando en %.1fs...",
                    intento, _MAX_RETRIES, read_timeout, exc, wait,
                )
                time.sleep(wait)
                continue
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

    for intento in range(1, _MAX_RETRIES + 1):
        read_timeout = _ESCALATING_TIMEOUTS[min(intento - 1, len(_ESCALATING_TIMEOUTS) - 1)]
        try:
            resp = session.post(url_inscribir, data=payload_inscribir, timeout=(5, read_timeout))
            resp.raise_for_status()
            break
        except Exception as exc:
            if _is_transient(exc) and intento < _MAX_RETRIES:
                wait = min(_BACKOFF_BASE * intento, 3)
                logger.warning(
                    "Error transitorio al inscribir %s (intento %d/%d, timeout=%ds: %s). "
                    "Reintentando en %.1fs...",
                    nombre, intento, _MAX_RETRIES, read_timeout, exc, wait,
                )
                time.sleep(wait)
                continue
            raise

    resp_text = resp.content.decode("utf-8-sig")
    if any(m in resp_text for m in _SESSION_EXPIRED_MARKERS):
        raise SessionExpiredError(f"Sesión expirada al inscribir {nombre}")

    try:
        resultado = json.loads(resp_text)
    except Exception:
        logger.warning("Respuesta no-JSON para %s: %s", nombre, resp.text[:200])
        return False

    cod = resultado.get("codMsg")
    mensaje = resultado.get("mensaje", "")
    logger.debug(
        "Respuesta adicionarregistro para %s: codMsg=%s mensaje=%s",
        nombre,
        cod,
        mensaje,
    )

    if cod == 1:
        logger.info("✓ Inscripción exitosa: %s paralelo %s", nombre, paralelo)
        return True
    elif cod == 2:
        logger.info("(ya inscrito) %s paralelo %s: %s", nombre, paralelo, mensaje)
        return False
    else:
        logger.warning(
            "✗ No se pudo inscribir %s paralelo %s — codMsg=%s: %s",
            nombre,
            paralelo,
            cod,
            mensaje,
        )
        return False
