"""Shared test fixtures.

Tests that need PostgreSQL use the ``pg_engine`` fixture. It connects to ``TEST_DATABASE_URL``
(a database separate from development). When the database is unreachable the test is skipped
locally, but fails when ``CI`` is set, so CI can never pass silently without a database.

``migrated_engine`` rebuilds the schema once per session with the real Alembic migrations.
``db_session`` wraps each test in a transaction that is rolled back afterwards; ``db_client`` is
an HTTP client whose requests use that same session, so API calls and direct DB checks in a
test see the same data and nothing leaks between tests.
"""

import os
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import Engine, make_url, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app.config import Settings
from app.db import build_engine, get_db
from app.main import create_app
from app.models import Role, Tenant
from app.services.api_keys import issue_api_key

PROJECT_ROOT = Path(__file__).resolve().parent.parent

DEFAULT_TEST_DATABASE_URL = "postgresql+psycopg://order_ops:order_ops@localhost:5433/order_ops_test"


@pytest.fixture
def settings() -> Settings:
    """Settings for tests; never points at the development database."""
    return Settings(
        database_url=get_test_database_url(),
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
    engine = build_engine(get_test_database_url())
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


def get_test_database_url() -> str:
    """The test database URL (env ``TEST_DATABASE_URL`` or the local default)."""
    return os.environ.get("TEST_DATABASE_URL", DEFAULT_TEST_DATABASE_URL)


def alembic_config(url: str) -> Config:
    """Alembic config pointed at ``url`` that leaves the app's logging alone."""
    config = Config(str(PROJECT_ROOT / "alembic.ini"))
    config.set_main_option("sqlalchemy.url", url.replace("%", "%%"))
    config.attributes["configure_logger"] = False
    return config


@pytest.fixture(scope="session")
def migrated_engine(pg_engine: Engine) -> Engine:
    """The test database, wiped and migrated to head once per test session."""
    url = pg_engine.url.render_as_string(hide_password=False)
    database = make_url(url).database or ""
    if not database.endswith("_test"):
        pytest.fail(f"Refusing to reset database {database!r}: its name must end with '_test'")
    with pg_engine.begin() as conn:
        conn.execute(text("DROP SCHEMA public CASCADE"))
        conn.execute(text("CREATE SCHEMA public"))
    command.upgrade(alembic_config(url), "head")
    return pg_engine


@pytest.fixture
def db_session(migrated_engine: Engine) -> Iterator[Session]:
    """A session inside an outer transaction that is rolled back after the test."""
    connection = migrated_engine.connect()
    transaction = connection.begin()
    session = Session(
        bind=connection, join_transaction_mode="create_savepoint", expire_on_commit=False
    )
    try:
        yield session
    finally:
        session.close()
        transaction.rollback()
        connection.close()


@pytest.fixture
def db_client(app: FastAPI, db_session: Session) -> Iterator[TestClient]:
    """HTTP client whose requests share ``db_session``."""

    def override_get_db() -> Iterator[Session]:
        yield db_session

    app.dependency_overrides[get_db] = override_get_db
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()


@pytest.fixture
def make_tenant(db_session: Session) -> Callable[[str], Tenant]:
    """Factory: create a tenant with the given slug."""

    def factory(slug: str) -> Tenant:
        tenant = Tenant(name=f"{slug.title()} Ltd", slug=slug)
        db_session.add(tenant)
        db_session.flush()
        return tenant

    return factory


@pytest.fixture
def make_key(db_session: Session) -> Callable[[Tenant, Role], str]:
    """Factory: create an active key for a tenant and role; returns the raw key."""

    def factory(tenant: Tenant, role: Role) -> str:
        issued = issue_api_key(
            db_session, tenant_id=tenant.id, name=f"test-{role}", role=role, actor=None
        )
        db_session.flush()
        return issued.raw_key

    return factory


@pytest.fixture
def tenant_a(make_tenant: Callable[[str], Tenant]) -> Tenant:
    return make_tenant("tenant-a")


@pytest.fixture
def tenant_b(make_tenant: Callable[[str], Tenant]) -> Tenant:
    return make_tenant("tenant-b")
