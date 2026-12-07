"""Shared test fixtures.

Tests that need PostgreSQL use the ``pg_engine`` fixture. It connects to ``TEST_DATABASE_URL``
(a database separate from development). When the database is unreachable the test is skipped
locally, but fails when ``CI`` is set, so CI can never pass silently without a database.
"""

import os
from collections.abc import Iterator

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text
from sqlalchemy.exc import OperationalError

from app.config import Settings
from app.db import build_engine
from app.main import create_app

DEFAULT_TEST_DATABASE_URL = "postgresql+psycopg://order_ops:order_ops@localhost:5432/order_ops_test"


@pytest.fixture
def settings() -> Settings:
    """Settings for tests; never points at the development database."""
    return Settings(
        database_url=os.environ.get("TEST_DATABASE_URL", DEFAULT_TEST_DATABASE_URL),
        log_level="INFO",
    )


@pytest.fixture
def app(settings: Settings) -> FastAPI:
    """A fresh application instance per test."""
    return create_app(settings)


@pytest.fixture
def client(app: FastAPI) -> Iterator[TestClient]:
    """HTTP client bound to the test application."""
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture(scope="session")
def pg_engine() -> Iterator[Engine]:
    """Engine for the PostgreSQL test database (skip locally / fail in CI if unreachable)."""
    url = os.environ.get("TEST_DATABASE_URL", DEFAULT_TEST_DATABASE_URL)
    engine = build_engine(url)
    try:
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
    except OperationalError as exc:
        engine.dispose()
        message = f"PostgreSQL test database unreachable ({exc.__class__.__name__})"
        if os.environ.get("CI"):
            pytest.fail(message)
        pytest.skip(f"{message}; run `make up` to enable")
    yield engine
    engine.dispose()
