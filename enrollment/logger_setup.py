import logging


def setup_logging(level: int = logging.INFO) -> logging.Logger:
    """Configura logging con formato detallado y retorna el logger raíz del paquete.

    Formato: timestamp level [logger:func] mensaje
    """
    fmt = "%(asctime)s %(levelname)s [%(name)s:%(funcName)s] %(message)s"
    handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter(fmt))

    root = logging.getLogger()
    root.setLevel(level)

    # Evitar duplicar handlers si ya existen
    if not root.handlers:
        root.addHandler(handler)
    else:
        for h in root.handlers:
            h.setFormatter(logging.Formatter(fmt))

    # Reducir ruido de bibliotecas externas
    logging.getLogger("playwright").setLevel(logging.WARNING)
    logging.getLogger("urllib3").setLevel(logging.WARNING)
    logging.getLogger("requests").setLevel(logging.WARNING)

    return logging.getLogger("enrollment")
