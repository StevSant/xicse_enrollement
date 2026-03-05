import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from urllib.parse import urlparse, parse_qs, urljoin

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

# Timeouts ultra-agresivos: en época de matrículas, si no responde en 5s,
# esa conexión está muerta. Mejor cortar y reintentar inmediatamente.
_ESCALATING_TIMEOUTS = (5, 7, 10, 12)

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
    # Reintentos mínimos a nivel HTTP — solo para errores de conexión en GETs.
    # NO reintentar POSTs a nivel urllib3 (riesgo de doble-inscripción).
    # Los reintentos reales los maneja la capa de aplicación, más rápido.
    retries = Retry(
        total=2,
        backoff_factor=0.3,
        backoff_max=2,
        status_forcelist=[502, 503, 504],
        allowed_methods=frozenset(["GET", "HEAD"]),
        connect=2,
        read=1,
    )
    adapter = HTTPAdapter(
        max_retries=retries,
        pool_connections=10,
        pool_maxsize=10,
    )
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    session.headers.update(_BROWSER_HEADERS)
    return session


def _saml_intento(
    username: str, password: str, ipreal: str, timeout: int = 30
) -> tuple[requests.Session, str]:
    """Realiza UN intento del flujo SAML completo con una sesión NUEVA.

    Devuelve ``(session, gestregistro_html)`` si tiene éxito.
    Lanza ``RuntimeError`` si el ACS devuelve 500 (estado perdido en el servidor)
    o cualquier otro error inesperado.
    """
    session = _make_session()
    logger.debug("Timeout para este intento: %ds", timeout)

    # ── Paso 1: visitar el portal → redirects SAML → formulario de login ──
    logger.debug("Abriendo nueva sesión SAML...")
    resp = session.get(_PORTAL_URL, timeout=timeout, allow_redirects=True)
    resp.raise_for_status()

    login_url = resp.url  # URL final tras los redirects
    logger.debug("Página de login recibida: %s", login_url)

    # ── Paso 2: extraer AuthState e ipreal del formulario ──
    soup = BeautifulSoup(resp.text, "html.parser")
    auth_state_input = soup.find("input", {"name": "AuthState"})
    if auth_state_input:
        auth_state = auth_state_input.get("value", "")
    else:
        qs = parse_qs(urlparse(login_url).query)
        auth_state = qs.get("AuthState", [""])[0]

    if not auth_state:
        raise RuntimeError("No se pudo obtener el AuthState del formulario de login")

    # Usar el ipreal que el servidor genera en el formulario (si existe)
    ipreal_input = soup.find("input", {"name": "ipreal"})
    form_ipreal = ipreal_input.get("value", "") if ipreal_input else ""
    # Respetar el valor original del formulario (puede ser vacío intencionalmente)
    effective_ip = form_ipreal if ipreal_input is not None else ipreal
    logger.debug("AuthState obtenido: %s…", auth_state[:40])
    logger.debug("ipreal del formulario: %r, usando: %r", form_ipreal, effective_ip)

    # Extraer la URL de acción del formulario (puede diferir del login_url)
    form_tag = soup.find("form")
    form_action = login_url
    if form_tag and form_tag.get("action"):
        raw_action = form_tag["action"]
        if raw_action.startswith("http"):
            form_action = raw_action
        else:
            form_action = urljoin(login_url, raw_action)
    logger.debug("Form action: %s", form_action)

    # ── Paso 3: POST de credenciales ──
    login_payload = {
        "username": username,
        "password": password,
        "AuthState": auth_state,
        "ipreal": effective_ip,
    }
    resp2 = session.post(
        form_action,
        data=login_payload,
        timeout=timeout,
        allow_redirects=False,
        headers={"Referer": login_url, "Origin": "https://aulavirtual.uleam.edu.ec"},
    )
    resp2.raise_for_status()

    # Si el servidor responde con 302/303, seguir el redirect para obtener
    # la página con el SAMLResponse (simpleSAMLphp hace esto tras login exitoso).
    if resp2.status_code in (302, 303):
        redirect_location = resp2.headers.get("Location", "")
        if redirect_location:
            resp2 = session.get(
                redirect_location,
                timeout=timeout,
                allow_redirects=True,
                headers={"Referer": login_url},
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

    resp3 = session.post(
        acs_action,
        data={"SAMLResponse": saml_response, "RelayState": relay_state},
        timeout=timeout,
        allow_redirects=False,
        headers={"Referer": resp2.url, "Origin": "https://aulavirtual.uleam.edu.ec"},
    )

    if resp3.status_code == 500:
        raise RuntimeError(
            f"ACS devolvió 500 (estado perdido en el servidor): {resp3.text[:200]}"
        )

    if resp3.status_code not in (200, 302, 303):
        raise RuntimeError(
            f"ACS devolvió status inesperado {resp3.status_code}: {resp3.text[:300]}"
        )

    redirect_url = resp3.headers.get("location")
    if redirect_url:
        logger.debug("Siguiendo redirect ACS → %s", redirect_url)
        session.get(redirect_url, timeout=timeout, allow_redirects=True)

    logger.info("SAML completado. Cookies activas: %s", list(session.cookies.keys()))

    # ── Paso 5: preflight XHR ──
    logger.info("Realizando preflight XHR a gestregistro/gestregistro...")
    session.headers.update(_XHR_HEADERS)
    resp4 = session.get(_GESTREGISTRO_URL, timeout=timeout, allow_redirects=True)
    resp4.raise_for_status()
    gestregistro_html = resp4.content.decode("utf-8-sig", errors="replace")
    logger.debug("Preflight URL final: %s", resp4.url)
    logger.info(
        "Preflight completado. Cookies activas: %s", list(session.cookies.keys())
    )

    if "idperiodo" not in gestregistro_html:
        raise RuntimeError(
            "Preflight no contiene el selector de periodo — "
            "posible redirect a login o respuesta vacía del servidor"
        )

    return session, gestregistro_html


def _es_transitorio(exc: Exception) -> bool:
    if isinstance(exc, (requests.exceptions.Timeout, requests.exceptions.ReadTimeout)):
        return True
    if isinstance(exc, requests.exceptions.HTTPError):
        return exc.response is not None and exc.response.status_code in (
            500,
            502,
            503,
            504,
        )
    if isinstance(exc, RuntimeError):
        msg = str(exc).lower()
        return any(
            k in msg for k in ("500", "502", "503", "504", "preflight", "selector")
        )
    if isinstance(exc, requests.exceptions.ConnectionError):
        return True
    if isinstance(exc, requests.exceptions.RetryError):
        return True
    return False


def obtener_session(username: str, password: str) -> tuple[requests.Session, str]:
    """Realiza el flujo SAML completo y devuelve ``(session, gestregistro_html)``.

    Estrategia "racing": lanza varios intentos SAML en paralelo y usa el
    primero que tenga éxito. Esto es mucho más rápido cuando el servidor está
    sobrecargado porque no espera secuencialmente a que cada intento falle.
    """
    _MAX_RONDAS = 4          # rondas de racing
    _PARALELOS_POR_RONDA = 3  # intentos simultáneos por ronda
    _BACKOFF_ENTRE_RONDAS = 1.0  # segundos entre rondas (mínimo)

    ipreal = _get_public_ip()
    logger.info("Iniciando flujo SAML con racing... (ipreal=%s)", ipreal)

    last_exc = None
    for ronda in range(1, _MAX_RONDAS + 1):
        if ronda > 1:
            wait = _BACKOFF_ENTRE_RONDAS * ronda
            logger.info(
                "Ronda %d/%d de racing SAML (esperando %.0fs)...",
                ronda, _MAX_RONDAS, wait,
            )
            time.sleep(wait)

        timeout = _ESCALATING_TIMEOUTS[min(ronda - 1, len(_ESCALATING_TIMEOUTS) - 1)]
        logger.info(
            "Lanzando %d intentos SAML en paralelo (timeout=%ds)...",
            _PARALELOS_POR_RONDA, timeout,
        )

        with ThreadPoolExecutor(max_workers=_PARALELOS_POR_RONDA) as pool:
            futuros = [
                pool.submit(_saml_intento, username, password, ipreal, timeout)
                for _ in range(_PARALELOS_POR_RONDA)
            ]
            for futuro in as_completed(futuros):
                try:
                    result = futuro.result()
                    # Cancelar los demás intentos pendientes
                    for f in futuros:
                        f.cancel()
                    logger.info("SAML racing exitoso en ronda %d", ronda)
                    return result
                except (
                    RuntimeError,
                    requests.exceptions.HTTPError,
                    requests.exceptions.ConnectionError,
                    requests.exceptions.Timeout,
                    requests.exceptions.ReadTimeout,
                    requests.exceptions.RetryError,
                ) as exc:
                    last_exc = exc
                    if _es_transitorio(exc):
                        logger.debug("Intento SAML falló (transitorio): %s", exc)
                    else:
                        # Error no transitorio (credenciales malas, etc.) → abortar
                        raise

    raise RuntimeError(
        f"Se agotaron {_MAX_RONDAS} rondas de racing SAML. Último error: {last_exc}"
    )
