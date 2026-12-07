from collections.abc import Iterator

import pytest
from sqlalchemy import Engine, text
from sqlalchemy.orm import Session

from app import db
from app.config import Settings


@pytest.fixture
def sqlite_settings(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Point the session factory at an in-memory SQLite DB (no Postgres needed)."""
    db.get_session_factory.cache_clear()
    monkeypatch.setattr(db, "get_settings", lambda: Settings(database_url="sqlite://"))
    yield
    db.get_session_factory.cache_clear()


@pytest.mark.usefixtures("sqlite_settings")
def test_get_db_yields_working_session_and_closes_it() -> None:
    generator = db.get_db()
    session = next(generator)

    assert isinstance(session, Session)
    assert session.execute(text("SELECT 1")).scalar_one() == 1

    with pytest.raises(StopIteration):
        next(generator)
    assert not session.in_transaction()


@pytest.mark.postgres
def test_postgres_test_database_is_reachable(pg_engine: Engine) -> None:
    with pg_engine.connect() as conn:
        version = conn.execute(text("SHOW server_version")).scalar_one()

    assert str(version).startswith("16")
