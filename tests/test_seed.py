from pathlib import Path

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.auth import hash_api_key
from app.models import ApiKey, AuditLog, Role, Tenant
from scripts import seed as seed_module
from scripts.seed import NewKey, env_var_name, seed, write_env_local


def test_seed_creates_tenants_and_keys_once(db_session: Session) -> None:
    first = seed(db_session)
    second = seed(db_session)

    assert {key.env_var for key in first} == {
        f"{slug}_{role}_API_KEY"
        for slug in ("ACME", "GLOBEX")
        for role in ("ADMIN", "VIEWER", "AGENT")
    }
    assert second == []
    assert db_session.scalar(select(func.count()).select_from(Tenant)) == 2
    assert db_session.scalar(select(func.count()).select_from(ApiKey)) == 6
    for key in first:
        stored = db_session.scalar(
            select(ApiKey).where(ApiKey.key_hash == hash_api_key(key.raw_key))
        )
        assert stored is not None and stored.is_active
    audit_actions = db_session.scalars(select(AuditLog.action)).all()
    assert audit_actions.count("tenant.create") == 2
    assert audit_actions.count("api_key.create") == 6


def test_seed_recreates_a_deactivated_key(db_session: Session) -> None:
    seed(db_session)
    key = db_session.scalars(select(ApiKey).where(ApiKey.name == "acme-agent")).one()
    key.is_active = False
    db_session.flush()

    created = seed(db_session)

    assert [k.env_var for k in created] == [env_var_name("acme", Role.agent)]


def test_write_env_local_creates_file(tmp_path: Path) -> None:
    path = tmp_path / ".env.local"

    write_env_local(
        path, [NewKey("ACME_AGENT_API_KEY", "oo_a_1"), NewKey("ACME_ADMIN_API_KEY", "oo_b_2")]
    )

    content = path.read_text(encoding="utf-8")
    assert "ACME_AGENT_API_KEY=oo_a_1\n" in content
    assert "ACME_ADMIN_API_KEY=oo_b_2\n" in content
    assert "ORDER_OPS_API_KEY=oo_a_1\n" in content
    assert "ORDER_OPS_API_URL=http://localhost:8000/api/v1\n" in content


def test_write_env_local_merges_existing(tmp_path: Path) -> None:
    path = tmp_path / ".env.local"
    path.write_text(
        "OTHER=keep\nGLOBEX_VIEWER_API_KEY=old\nORDER_OPS_API_URL=http://custom\n",
        encoding="utf-8",
    )

    write_env_local(path, [NewKey("GLOBEX_VIEWER_API_KEY", "oo_new")])

    lines = path.read_text(encoding="utf-8").splitlines()
    assert "OTHER=keep" in lines
    assert "GLOBEX_VIEWER_API_KEY=oo_new" in lines
    assert "GLOBEX_VIEWER_API_KEY=old" not in lines
    assert "ORDER_OPS_API_URL=http://custom" in lines
    assert not any(line.startswith("ORDER_OPS_API_KEY=") for line in lines)


def test_main_prints_new_keys_then_nothing(
    db_session: Session,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env_path = tmp_path / ".env.local"
    monkeypatch.setattr(seed_module, "get_session_factory", lambda: lambda: db_session)
    monkeypatch.setattr(seed_module, "ENV_LOCAL_PATH", env_path)

    assert seed_module.main() == 0
    first_output = capsys.readouterr().out
    assert seed_module.main() == 0
    second_output = capsys.readouterr().out

    assert first_output.count("_API_KEY=oo_") == 6
    assert env_path.exists()
    assert "no new API keys" in second_output
