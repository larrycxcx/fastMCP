from pathlib import Path

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.auth import hash_api_key
from app.models import (
    ApiKey,
    AuditLog,
    Customer,
    ErpRecord,
    ErpSyncStatus,
    Order,
    OrderStatus,
    Role,
    Tenant,
)
from app.services.orders import ERP_STATUSES
from scripts import seed as seed_module
from scripts.seed import NewKey, env_var_name, seed, write_env_local


def test_seed_creates_everything_once(db_session: Session) -> None:
    first = seed(db_session)
    second = seed(db_session)

    assert {key.env_var for key in first.new_keys} == {
        f"{slug}_{role}_API_KEY"
        for slug in ("ACME", "GLOBEX")
        for role in ("ADMIN", "VIEWER", "AGENT", "AGENT_DEBUG")
    }
    assert (first.customers_created, first.orders_created) == (20, 100)
    assert first.erp_records_created > 0
    assert (
        second.new_keys,
        second.customers_created,
        second.orders_created,
        second.erp_records_created,
    ) == ([], 0, 0, 0)

    def count(model: type) -> int:
        return db_session.scalar(select(func.count()).select_from(model)) or 0

    assert (count(Tenant), count(ApiKey), count(Customer), count(Order)) == (2, 8, 20, 100)
    for key in first.new_keys:
        stored = db_session.scalar(
            select(ApiKey).where(ApiKey.key_hash == hash_api_key(key.raw_key))
        )
        assert stored is not None and stored.is_active
    actions = db_session.scalars(select(AuditLog.action)).all()
    assert actions.count("tenant.create") == 2
    assert actions.count("api_key.create") == 8
    assert actions.count("customer.upsert") == 20
    assert actions.count("order.upsert") == 100


def test_seeded_orders_are_varied_and_consistent(db_session: Session) -> None:
    seed(db_session)
    acme = db_session.scalars(select(Tenant).where(Tenant.slug == "acme")).one()
    orders = db_session.scalars(select(Order).where(Order.tenant_id == acme.id)).all()

    assert {o.status for o in orders} == set(OrderStatus)
    assert {o.erp_sync_status for o in orders} == set(ErpSyncStatus)
    assert {o.external_id for o in orders} == {f"SHOP-{n}" for n in range(1001, 1051)}
    assert all(o.currency == "CAD" and o.source == "shopify" for o in orders)
    for order in orders:
        assert order.total_amount == sum(i.quantity * i.unit_price for i in order.items)
        assert (order.erp_reference is not None) == (order.erp_sync_status == ErpSyncStatus.synced)
        if order.status in (OrderStatus.pending, OrderStatus.cancelled):
            assert order.erp_sync_status == ErpSyncStatus.not_synced
    created = sorted(o.created_at for o in orders)
    assert created[0] < created[-1]  # spread over time, not one timestamp

    first = next(o for o in orders if o.external_id == "SHOP-1001")
    assert first.status == OrderStatus.paid
    assert first.erp_sync_status == ErpSyncStatus.not_synced

    in_scope = [o for o in orders if o.status in ERP_STATUSES]
    unsynced = [o.external_id for o in in_scope if o.erp_sync_status != ErpSyncStatus.synced]
    assert sorted(unsynced) == ["SHOP-1001", "SHOP-1002"]
    erp_count = db_session.scalar(
        select(func.count()).select_from(ErpRecord).where(ErpRecord.tenant_id == acme.id)
    )
    assert erp_count == len(in_scope) - 2 + 1  # synced orders + one orphan record


def test_seed_does_not_overwrite_later_changes(db_session: Session) -> None:
    seed(db_session)
    order = db_session.scalars(select(Order).where(Order.external_id == "SHOP-1001")).one()
    order.status = OrderStatus.fulfilled
    db_session.flush()

    seed(db_session)

    db_session.refresh(order)
    assert order.status == OrderStatus.fulfilled


def test_seed_recreates_a_deactivated_key(db_session: Session) -> None:
    seed(db_session)
    key = db_session.scalars(select(ApiKey).where(ApiKey.name == "acme-agent")).one()
    key.is_active = False
    db_session.flush()

    created = seed(db_session).new_keys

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


def test_seed_creates_an_agent_debug_key_per_tenant(db_session: Session) -> None:
    seed(db_session)

    debug_keys = db_session.scalars(
        select(ApiKey).where(ApiKey.name.like("%-agent-debug")).order_by(ApiKey.name)
    ).all()

    assert [k.name for k in debug_keys] == ["acme-agent-debug", "globex-agent-debug"]
    assert {k.role for k in debug_keys} == {Role.agent}


def test_write_env_local_sets_the_debug_key(tmp_path: Path) -> None:
    path = tmp_path / ".env.local"

    write_env_local(
        path,
        [
            NewKey("ACME_AGENT_API_KEY", "oo_a_1"),
            NewKey("ACME_AGENT_DEBUG_API_KEY", "oo_d_2"),
            NewKey("GLOBEX_AGENT_DEBUG_API_KEY", "oo_g_3"),
        ],
    )

    lines = path.read_text(encoding="utf-8").splitlines()
    assert "ORDER_OPS_API_KEY=oo_a_1" in lines
    assert "ORDER_OPS_DEBUG_API_KEY=oo_d_2" in lines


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

    assert first_output.count("_API_KEY=oo_") == 8
    assert "Customers created: 20, orders created: 100, ERP records" in first_output
    assert env_path.exists()
    assert "no new keys" in second_output
    assert "Customers created: 0, orders created: 0, ERP records created: 0" in second_output


def test_main_without_env_file_prints_keys_only(
    db_session: Session,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env_path = tmp_path / ".env.local"
    monkeypatch.setattr(seed_module, "get_session_factory", lambda: lambda: db_session)
    monkeypatch.setattr(seed_module, "ENV_LOCAL_PATH", env_path)

    assert seed_module.main(["--no-env-file"]) == 0

    output = capsys.readouterr().out
    assert output.count("_API_KEY=oo_") == 8
    assert "not written to a file" in output
    assert not env_path.exists()
