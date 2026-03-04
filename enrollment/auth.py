from urllib.parse import urlparse, parse_qs

import requests
from bs4 import BeautifulSoup
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
from enrollment.logger_setup import setup_logging

logger = setup_logging()

_PORTAL_URL = "http://aulavirtual.uleam.edu.ec/xisce/principal/"
_ACS_URL = "https://aulavirtual.uleam.edu.ec/auth/module.php/saml/sp/saml2-acs.php/auth"
_GESTREGISTRO_URL = (
    "https://aulavirtual.uleam.edu.ec"
    "/xisce/estudiante/index.php/gestregistro/gestregistro"
)

_BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/145.0.0.0 Safari/537.36"
    ),
    "Accept": (
        "text/html,application/xhtml+xml,application/xml;"
        "q=0.9,image/avif,image/webp,*/*;q=0.8"
    ),
    "Accept-Language": "en-US,en;q=0.9,es;q=0.8",
    "Accept-Encoding": "gzip, deflate, br",
    "Upgrade-Insecure-Requests": "1",
}

_XHR_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/145.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html, */*; q=0.01",
    "Accept-Language": "en-US,en;q=0.9,es;q=0.8",
    "Accept-Encoding": "gzip, deflate, br",
    "X-Requested-With": "XMLHttpRequest",
    "Origin": "https://aulavirtual.uleam.edu.ec",
    "Referer": "https://aulavirtual.uleam.edu.ec/xisce/principal/",
}


def _get_public_ip() -> str:
    """Obtiene la IP pública del cliente (campo requerido por el formulario de login)."""
    for url in (
        "https://api.ipify.org",
        "https://checkip.amazonaws.com",
        "https://icanhazip.com",
    ):
        try:
            r = requests.get(url, timeout=5)
            ip = r.text.strip()
            if ip:
                logger.debug("IP pública detectada: %s", ip)
                return ip
        except Exception:
            continue
    logger.warning("No se pudo obtener la IP pública; se usará cadena vacía")
    return ""


def _make_session() -> requests.Session:
    session = requests.Session()
    # Reintentar en errores transitorios del servidor (excluye 500: SAMLResponse
    # es de un solo uso —  esa lógica la maneja el bucle de obtener_session—).
    # allowed_methods=None permite reintentar también métodos POST (cargarcursos,
    # preflight, etc.) cuando el servidor devuelve 502/503/504.
    retries = Retry(
        total=3,
        backoff_factor=0.6,
        status_forcelist=[429, 502, 503, 504],
        allowed_methods=None,  # reintentar TODOS los métodos incluido POST
    )
    adapter = HTTPAdapter(max_retries=retries)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    session.headers.update(_BROWSER_HEADERS)
    return session


def _saml_intento(
    username: str, password: str, ipreal: str
) -> tuple[requests.Session, str]:
    """Realiza UN intento del flujo SAML completo con una sesión NUEVA.

    Devuelve ``(session, gestregistro_html)`` si tiene éxito.
    Lanza ``RuntimeError`` si el ACS devuelve 500 (estado perdido en el servidor)
    o cualquier otro error inesperado.
    """
    session = _make_session()

    # ── Paso 1: visitar el portal → redirects SAML → formulario de login ──
    logger.debug("Abriendo nueva sesión SAML...")
    resp = session.get(_PORTAL_URL, timeout=30, allow_redirects=True)
    resp.raise_for_status()

    login_url = resp.url  # URL final tras los redirects
    logger.debug("Página de login recibida: %s", login_url)

    # ── Paso 2: extraer AuthState ──
    soup = BeautifulSoup(resp.text, "html.parser")
    auth_state_input = soup.find("input", {"name": "AuthState"})
    if auth_state_input:
        auth_state = auth_state_input.get("value", "")
    else:
        qs = parse_qs(urlparse(login_url).query)
        auth_state = qs.get("AuthState", [""])[0]

    if not auth_state:
        raise RuntimeError("No se pudo obtener el AuthState del formulario de login")

    logger.debug("AuthState obtenido: %s…", auth_state[:40])

    # ── Paso 3: POST de credenciales ──
    login_payload = {
        "username": username,
        "password": password,
        "AuthState": auth_state,
        "ipreal": ipreal,
    }
    # allow_redirects=False: la respuesta 200 incluye el formulario SAMLResponse;
    # no hay nada que seguir, y mantener allow_redirects=False preserva la
    # conexión TCP al mismo nodo del balanceador de carga.
    resp2 = session.post(
        login_url,
        data=login_payload,
        timeout=30,
        allow_redirects=False,
        headers={"Referer": login_url, "Origin": "https://aulavirtual.uleam.edu.ec"},
    )
    resp2.raise_for_status()

    # ── Paso 4: extraer SAMLResponse y enviar al ACS ──
    soup2 = BeautifulSoup(resp2.text, "html.parser")
    saml_input = soup2.find("input", {"name": "SAMLResponse"})
    relay_input = soup2.find("input", {"name": "RelayState"})

    if not saml_input:
        error_tag = soup2.find(class_="error") or soup2.find("div", {"id": "errors"})
        error_msg = error_tag.get_text(strip=True) if error_tag else "(sin detalle)"
        raise RuntimeError(
            f"Login fallido — no se recibió SAMLResponse. Error: {error_msg}"
        )

    saml_response = saml_input.get("value", "")
    relay_state = relay_input.get("value", "") if relay_input else ""
    form = soup2.find("form")
    acs_action = form.get("action", _ACS_URL) if form else _ACS_URL

    # IMPORTANTE: no introducir demoras entre el POST de credenciales y el ACS POST.
    # El servidor utiliza balanceo sin estado compartido; reutilizar la misma
    # conexión TCP garantiza que ambas peticiones lleguen al mismo nodo.
    resp3 = session.post(
        acs_action,
        data={"SAMLResponse": saml_response, "RelayState": relay_state},
        timeout=30,
        allow_redirects=False,  # SAMLResponse es de un solo uso
        headers={"Referer": resp2.url, "Origin": "https://aulavirtual.uleam.edu.ec"},
    )

    if resp3.status_code == 500:
        # "State information lost" por balanceo de carga sin estado compartido.
        # El llamador reintentará con una sesión completamente nueva.
        raise RuntimeError(
            f"ACS devolvió 500 (estado perdido en el servidor): {resp3.text[:200]}"
        )

    if resp3.status_code not in (200, 302, 303):
        raise RuntimeError(
            f"ACS devolvió status inesperado {resp3.status_code}: {resp3.text[:300]}"
        )

    # Seguir el redirect al portal autenticado
    redirect_url = resp3.headers.get("location")
    if redirect_url:
        logger.debug("Siguiendo redirect ACS → %s", redirect_url)
        session.get(redirect_url, timeout=30, allow_redirects=True)

    logger.info("SAML completado. Cookies activas: %s", list(session.cookies.keys()))

    # ── Paso 5: preflight XHR ── el servidor emite el PHPSESSID de sesión XHR y
    # devuelve el HTML con el <select id="idperiodo"> que reutilizamos para evitar
    # una petición extra de red.
    logger.info("Realizando preflight XHR a gestregistro/gestregistro...")
    session.headers.update(_XHR_HEADERS)
    resp4 = session.get(_GESTREGISTRO_URL, timeout=30, allow_redirects=True)
    resp4.raise_for_status()
    gestregistro_html = resp4.content.decode("utf-8-sig", errors="replace")
    logger.info(
        "Preflight completado. Cookies activas: %s", list(session.cookies.keys())
    )

    return session, gestregistro_html


def obtener_session(username: str, password: str) -> tuple[requests.Session, str]:
    """Realiza el flujo SAML completo y devuelve ``(session, gestregistro_html)``.

    Reintenta automáticamente hasta ``_MAX_SAML_INTENTOS`` veces cuando el
    servidor responde con 500 "State information lost" (error de balanceo de
    carga sin estado compartido).  Lanza excepción si todos los intentos fallan.
    """
    _MAX_SAML_INTENTOS = 6

    ipreal = _get_public_ip()
    logger.info("Iniciando flujo SAML con requests... (ipreal=%s)", ipreal)

    for intento in range(1, _MAX_SAML_INTENTOS + 1):
        try:
            if intento > 1:
                logger.info(
                    "Reintentando flujo SAML (intento %d/%d)...",
                    intento,
                    _MAX_SAML_INTENTOS,
                )
            logger.info("Enviando credenciales al IdP...")
            return _saml_intento(username, password, ipreal)
        except (
            RuntimeError,
            requests.exceptions.HTTPError,
            requests.exceptions.ConnectionError,
        ) as exc:
            # Reintentar en errores transitorios del servidor (5xx):
            #   - HTTPError: raised by raise_for_status() en pasos 1-3
            #   - RuntimeError: raised explícitamente en el ACS 500
            #   - ConnectionError: MaxRetryError de urllib3 tras agotar retries internos
            es_5xx = False
            if isinstance(exc, requests.exceptions.HTTPError):
                es_5xx = exc.response is not None and exc.response.status_code in (
                    500,
                    502,
                    503,
                    504,
                )
            elif isinstance(exc, RuntimeError):
                es_5xx = any(code in str(exc) for code in ("500", "502", "503", "504"))
            elif isinstance(exc, requests.exceptions.ConnectionError):
                es_5xx = True  # ConnectionError de urllib3 = reintentos agotados

            if es_5xx and intento < _MAX_SAML_INTENTOS:
                logger.warning(
                    "Error transitorio del servidor en intento %d (%s). "
                    "Reintentando con sesión nueva...",
                    intento,
                    exc,
                )
                continue
            raise

    # Controlado por el bucle; nunca se alcanza
    raise RuntimeError("Se agotaron todos los intentos SAML")  # pragma: no cover
