"""Database engine and per-request session dependency."""

from collections.abc import Iterator
from functools import lru_cache

from sqlalchemy import Engine, create_engine, make_url
from sqlalchemy.orm import Session, sessionmaker

from app.config import get_settings

# Seconds to wait for a new database connection. Without it, an unreachable host makes
# requests (and readiness probes) hang until the operating system gives up.
CONNECT_TIMEOUT_SECONDS = 5


def build_engine(database_url: str) -> Engine:
    """Create a SQLAlchemy engine for ``database_url``."""
    is_postgres = make_url(database_url).get_backend_name() == "postgresql"
    connect_args = {"connect_timeout": CONNECT_TIMEOUT_SECONDS} if is_postgres else {}
    return create_engine(database_url, pool_pre_ping=True, connect_args=connect_args)


@lru_cache
def get_session_factory() -> sessionmaker[Session]:
    """Return the session factory bound to the configured database (created lazily)."""
    engine = build_engine(get_settings().database_url)
    return sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


def get_db() -> Iterator[Session]:
    """FastAPI dependency: yield a session and always close it afterwards."""
    session = get_session_factory()()
    try:
        yield session
    finally:
        session.close()
