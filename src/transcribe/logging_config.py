"""Single import-safe logging constructor for repository services."""

from __future__ import annotations

import logging

_FORMAT = "%(asctime)s [%(levelname)s] %(name)s[%(process)d] - %(message)s"


def setup_logging(service: str) -> logging.Logger:
    """Configure stderr logging once for ``service``; systemd owns persistence."""
    logger = logging.getLogger(service)
    logger.setLevel(logging.INFO)
    logger.propagate = False
    if not logger.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter(_FORMAT))
        logger.addHandler(handler)
    return logger
