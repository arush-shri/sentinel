import logging


def configure_logging(log_level: str) -> logging.Logger:
    """Configure and return the Sentinel logger using the existing format."""
    logger = logging.getLogger("sentinel")
    logger.setLevel(getattr(logging, log_level.upper()))
    handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s"))
    logger.addHandler(handler)
    return logger
