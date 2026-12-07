import io
import json
import logging
import sys
from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient

from app.logging import (
    JsonFormatter,
    RequestContext,
    configure_logging,
    reset_request_context,
    set_request_context,
)


@pytest.fixture
def log_stream() -> Iterator[io.StringIO]:
    """Capture JSON log output of the ``order_ops`` logger tree."""
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(JsonFormatter())
    logger = logging.getLogger("order_ops")
    logger.addHandler(handler)
    yield stream
    logger.removeHandler(handler)


def test_one_json_log_line_per_request(client: TestClient, log_stream: io.StringIO) -> None:
    client.get("/health", headers={"X-Request-ID": "log-1"})

    lines = [json.loads(line) for line in log_stream.getvalue().splitlines()]
    request_lines = [line for line in lines if line["message"] == "request"]
    assert len(request_lines) == 1
    line = request_lines[0]
    assert line["request_id"] == "log-1"
    assert line["method"] == "GET"
    assert line["path"] == "/health"
    assert line["status"] == 200
    assert isinstance(line["duration_ms"], float)
    assert line["level"] == "INFO"
    assert {"timestamp", "tenant_id", "key_id"} <= line.keys()


def test_configure_logging_writes_json_to_stderr(
    capsys: pytest.CaptureFixture[str],
) -> None:
    configure_logging("DEBUG")
    logging.getLogger("order_ops.test").debug("hello")

    payload = json.loads(capsys.readouterr().err.strip().splitlines()[-1])
    assert payload["message"] == "hello"
    assert payload["level"] == "DEBUG"


def test_formatter_includes_exception_and_context() -> None:
    token = set_request_context(RequestContext(request_id="ctx-1", tenant_id="t-1"))
    try:
        try:
            raise ValueError("bad")
        except ValueError:
            record = logging.getLogger("t").makeRecord(
                "t", logging.ERROR, __file__, 1, "failed", None, sys.exc_info()
            )
        payload = json.loads(JsonFormatter().format(record))
    finally:
        reset_request_context(token)

    assert payload["request_id"] == "ctx-1"
    assert payload["tenant_id"] == "t-1"
    assert payload["level"] == "ERROR"
    assert "ValueError: bad" in payload["exc_info"]
