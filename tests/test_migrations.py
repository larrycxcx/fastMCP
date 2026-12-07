from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.runtime.migration import MigrationContext
from sqlalchemy import Engine, inspect

from app.models import Base
from tests.conftest import alembic_config

EXPECTED_TABLES = {
    "tenants",
    "api_keys",
    "customers",
    "orders",
    "order_items",
    "audit_logs",
    "erp_records",
}


def test_models_match_migrations(migrated_engine: Engine) -> None:
    with migrated_engine.connect() as conn:
        context = MigrationContext.configure(conn, opts={"compare_type": True})
        diff = compare_metadata(context, Base.metadata)

    assert diff == []


def test_downgrade_and_upgrade_round_trip(migrated_engine: Engine) -> None:
    config = alembic_config(migrated_engine.url.render_as_string(hide_password=False))

    command.downgrade(config, "base")
    assert EXPECTED_TABLES.isdisjoint(inspect(migrated_engine).get_table_names())

    command.upgrade(config, "head")
    assert set(inspect(migrated_engine).get_table_names()) >= EXPECTED_TABLES
