"""JSON logging to stderr for the MCP server (stdout is the MCP protocol channel)."""

import json
import logging
import re
import sys
from datetime import UTC, datetime
from typing import Any

_SECRET_KEY = re.compile(r"key|token|secret|password|authorization", re.IGNORECASE)
_RAW_API_KEY = re.compile(r"oo_[a-z0-9]{8}_[A-Za-z0-9]{32}")
REDACTED = "[redacted]"

logger = logging.getLogger("order_ops.mcp")


def redact(value: Any) -> Any:
    """Copy of ``value`` with secret-looking keys and raw API keys replaced."""
    if isinstance(value, dict):
        return {k: REDACTED if _SECRET_KEY.search(str(k)) else redact(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [redact(v) for v in value]
    if isinstance(value, str):
        return _RAW_API_KEY.sub(REDACTED, value)
    return value


class JsonFormatter(logging.Formatter):
    """One JSON object per line."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "timestamp": datetime.fromtimestamp(record.created, tz=UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        fields = getattr(record, "fields", None)
        if isinstance(fields, dict):
            payload.update(fields)
        return json.dumps(payload, default=str)


def configure_logging(level: str = "INFO") -> None:
    """Send ``order_ops.mcp`` logs to stderr as JSON."""
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(JsonFormatter())
    logger.handlers = [handler]
    logger.setLevel(level.upper())
    logger.propagate = False
