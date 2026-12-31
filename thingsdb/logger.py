import logging


logger: logging.Logger = logging.getLogger("thingsdb")
logger.addHandler(logging.NullHandler())


def set_logger(new_logger: logging.Logger) -> None:
    """Replace or redirect the package logger."""
    global logger
    logger = new_logger
