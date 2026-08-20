import os
from typing import Dict, Any
from dotenv import load_dotenv
from enrollment.logger_setup import setup_logging

logger = setup_logging()


def _validate_env_var(
    name: str, required: bool = True, default: str | None = None, validator=None
) -> str | None:
    value = os.getenv(name, default)
    if required and (value is None or value.strip() == ""):
        logger.error(
            f"La variable de entorno '{name}' es obligatoria y no está definida."
        )
        raise EnvironmentError(f"Falta la variable de entorno requerida: {name}")
    if validator and value is not None:
        try:
            if not validator(value):
                logger.error(
                    f"La variable de entorno '{name}' tiene un formato inválido: '{value}'"
                )
                raise ValueError(f"Formato inválido para {name}: {value}")
        except Exception as exc:
            logger.error(f"Error validando la variable de entorno '{name}': {exc}")
            raise
    return value


def _as_int(value: str | None, default: int, varname: str = "") -> int:
    try:
        if value is None or value.strip() == "":
            logger.warning(
                f"Variable de entorno '{varname}' no definida, usando valor por defecto: {default}"
            )
            return default
        return int(value)
    except (ValueError, TypeError):
        logger.error(
            f"No se pudo convertir '{varname}' ('{value}') a entero. Usando valor por defecto: {default}"
        )
        return default


def _paralelo_validator(val: str) -> bool:
    return val.isalpha() and len(val) == 1


def _load_dotenv_safe():
    try:
        load_dotenv()
        logger.debug("Archivo .env cargado correctamente")
    except Exception as exc:
        logger.warning(f"No se pudo cargar el archivo .env: {exc}")


_load_dotenv_safe()


def load_config() -> Dict[str, Any]:
    """
    Carga la configuración desde variables de entorno, validando y usando defaults seguros.
    Lanza errores claros si faltan obligatorios o hay formatos inválidos.
    """
    cfg: Dict[str, Any] = {}
    cfg["username"] = _validate_env_var("ULEAM_USER", required=True)
    cfg["password"] = _validate_env_var("ULEAM_PASS", required=True)
    raw_periodo = os.getenv("ID_PERIODO", "").strip()
    cfg["id_periodo"] = (
        _as_int(raw_periodo, 0, varname="ID_PERIODO") if raw_periodo else None
    )
    nivel = _as_int(os.getenv("NIVEL"), 6, varname="NIVEL")
    cfg["nivel"] = nivel
    paralelo = os.getenv("PARALELO_OBJETIVO", "A").upper()
    if not _paralelo_validator(paralelo):
        logger.warning(f"PARALELO_OBJETIVO inválido ('{paralelo}'), usando 'A'")
        paralelo = "A"
    cfg["paralelo_objetivo"] = paralelo
    cfg["course_load_deadline_seconds"] = max(
        60,
        _as_int(
            os.getenv("COURSE_LOAD_DEADLINE_SECONDS") or "900",
            900,
            varname="COURSE_LOAD_DEADLINE_SECONDS",
        ),
    )
    cfg["course_retry_backoff_seconds"] = max(
        5,
        _as_int(
            os.getenv("COURSE_RETRY_BACKOFF_SECONDS") or "10",
            10,
            varname="COURSE_RETRY_BACKOFF_SECONDS",
        ),
    )
    cfg["course_retry_backoff_max_seconds"] = max(
        15,
        _as_int(
            os.getenv("COURSE_RETRY_BACKOFF_MAX_SECONDS") or "60",
            60,
            varname="COURSE_RETRY_BACKOFF_MAX_SECONDS",
        ),
    )
    return cfg
