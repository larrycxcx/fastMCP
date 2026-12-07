"""Small helpers shared by tests."""

import io
import logging
from collections.abc import Iterator
from contextlib import contextmanager

from app.logging import JsonFormatter


def bearer(raw_key: str) -> dict[str, str]:
    """Authorization header for a raw API key."""
    return {"Authorization": f"Bearer {raw_key}"}


@contextmanager
def capture_logs() -> Iterator[io.StringIO]:
    """Capture JSON output of the ``order_ops`` logger tree."""
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(JsonFormatter())
    logger = logging.getLogger("order_ops")
    logger.addHandler(handler)
    try:
        yield stream
    finally:
        logger.removeHandler(handler)
