"""Load demo data (SPEC §9): tenants, API keys, customers, orders and ERP records.

Idempotent: tenants are matched by slug, keys by name, customers and orders by external ID, so
running it again creates only what is missing and never overwrites changes made since. Raw keys
can't be recovered from their hashes, so only newly created keys are printed, and they are
merged into ``.env.local`` (git-ignored) for local use.

Orders are generated from a fixed random seed per tenant, so every run produces the same data.
Writes go through the services (totals, audit log). Two fields are then set directly to
simulate history: ``created_at`` (spread over the last weeks) and the ERP sync state.

ERP records (the simulated external system, so not audited) match every synced order except
for deliberate differences, per tenant: 2 missing in ERP (the first two orders: one never
synced, one whose sync failed), 2 amount mismatches, 1 status mismatch (refunded in the app,
still paid in the ERP) and 1 record missing in the app. They are created once per tenant.

Usage: ``python -m scripts.seed`` (or ``make seed``).
"""

import argparse
import random
import sys
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.audit import record_audit
from app.db import get_session_factory
from app.models import ApiKey, ErpRecord, ErpSyncStatus, Order, OrderStatus, Role, Tenant
from app.schemas import CustomerUpsert, OrderItemIn, OrderUpsert
from app.services.api_keys import issue_api_key
from app.services.customers import upsert_customer
from app.services.orders import ERP_STATUSES, upsert_order
from app.services.reconciliation import expected_erp_status

ENV_LOCAL_PATH = Path(".env.local")
API_URL = "http://localhost:8000/api/v1"

# (key kind, role). The key is named "<slug>-<kind>"; agent-debug is a second agent key for
# debugging sessions (MCP Inspector), so their traffic can be told apart (SPEC §7.1).
SEED_KEYS: tuple[tuple[str, Role], ...] = (
    ("admin", Role.admin),
    ("viewer", Role.viewer),
    ("agent", Role.agent),
    ("agent-debug", Role.agent),
)
DEBUG_KEY_KIND = "agent-debug"
MCP_TENANT = "acme"  # whose agent keys the MCP server uses by default
ORDERS_PER_TENANT = 50


@dataclass(frozen=True)
class TenantSpec:
    """A demo tenant and how its order numbers look."""

    name: str
    slug: str
    order_prefix: str
    first_order_number: int
    currency: str


TENANTS: tuple[TenantSpec, ...] = (
    TenantSpec("Acme Inc.", "acme", "SHOP", 1001, "CAD"),
    TenantSpec("Globex Corporation", "globex", "GLX", 2001, "USD"),
)

CUSTOMERS: tuple[tuple[str, str | None], ...] = (
    ("Jane Doe", "jane@example.com"),
    ("Liam Chen", "liam.chen@example.com"),
    ("Sofia Rossi", "sofia@example.org"),
    ("Noah Patel", None),
    ("Emma Tremblay", "emma.t@example.ca"),
    ("Lucas Martin", "lucas@example.com"),
    ("Mia Nguyen", "mia.nguyen@example.net"),
    ("Oliver Smith", None),
    ("Ava Garcia", "ava@example.com"),
    ("Ethan Kim", "ethan.kim@example.org"),
)

PRODUCTS: tuple[tuple[str, str, str], ...] = (
    ("TSHIRT-BLK-M", "Black T-shirt, M", "19.99"),
    ("HOODIE-GRY-L", "Grey hoodie, L", "54.50"),
    ("MUG-01", "Ceramic mug", "12.00"),
    ("CAP-NVY", "Navy cap", "24.95"),
    ("BOTTLE-750", "Steel bottle 750 ml", "29.00"),
    ("SOCKS-3PK", "Socks, 3-pack", "15.75"),
    ("TOTE-CNV", "Canvas tote bag", "18.40"),
    ("STICKER-SET", "Sticker set", "4.99"),
)

STATUS_WEIGHTS: dict[OrderStatus, int] = {
    OrderStatus.pending: 10,
    OrderStatus.paid: 16,
    OrderStatus.fulfilled: 16,
    OrderStatus.cancelled: 4,
    OrderStatus.refunded: 4,
}
CENT = Decimal("0.01")

# Order index -> forced (status, ERP sync state); these orders carry the deliberate mismatches.
FORCED_ORDERS: dict[int, tuple[OrderStatus, ErpSyncStatus]] = {
    0: (OrderStatus.paid, ErpSyncStatus.not_synced),  # missing in ERP; SPEC example order
    1: (OrderStatus.fulfilled, ErpSyncStatus.failed),  # missing in ERP: sync failed
    2: (OrderStatus.paid, ErpSyncStatus.synced),  # ERP amount 10% lower
    3: (OrderStatus.fulfilled, ErpSyncStatus.synced),  # ERP amount 12.50 higher
    4: (OrderStatus.refunded, ErpSyncStatus.synced),  # ERP still says paid
}
AMOUNT_LOW_INDEX, AMOUNT_HIGH_INDEX, STATUS_MISMATCH_INDEX = 2, 3, 4
ORPHAN_ERP_REFERENCE = "INV-9921"
ORPHAN_ERP_AMOUNT = Decimal("45.00")


@dataclass(frozen=True)
class NewKey:
    """A key created by this seed run."""

    env_var: str
    raw_key: str


@dataclass
class SeedResult:
    """What one seed run created."""

    new_keys: list[NewKey] = field(default_factory=list)
    customers_created: int = 0
    orders_created: int = 0
    erp_records_created: int = 0


def env_var_name(slug: str, kind: str) -> str:
    """``.env.local`` variable for a seeded key, e.g. ``ACME_AGENT_API_KEY``.

    ``kind`` is a key kind from ``SEED_KEYS`` (a ``Role`` works too): ``agent-debug`` gives
    ``ACME_AGENT_DEBUG_API_KEY``.
    """
    return f"{slug.upper()}_{kind.upper().replace('-', '_')}_API_KEY"


def get_or_create_tenant(db: Session, name: str, slug: str) -> Tenant:
    """Return the tenant with ``slug``, creating it if needed."""
    tenant = db.scalar(select(Tenant).where(Tenant.slug == slug))
    if tenant is None:
        tenant = Tenant(name=name, slug=slug)
        db.add(tenant)
        db.flush()
        record_audit(
            db,
            tenant_id=tenant.id,
            actor=None,
            action="tenant.create",
            entity_type="tenant",
            entity_id=tenant.id,
            after={"id": tenant.id, "name": name, "slug": slug},
        )
    return tenant


def seed_keys(db: Session, tenant: Tenant) -> list[NewKey]:
    """Create the tenant's missing admin, viewer, agent and agent-debug keys."""
    created: list[NewKey] = []
    for kind, role in SEED_KEYS:
        key_name = f"{tenant.slug}-{kind}"
        exists = db.scalar(
            select(ApiKey.id).where(
                ApiKey.tenant_id == tenant.id,
                ApiKey.name == key_name,
                ApiKey.is_active.is_(True),
            )
        )
        if exists is None:
            issued = issue_api_key(db, tenant_id=tenant.id, name=key_name, role=role, actor=None)
            created.append(NewKey(env_var_name(tenant.slug, kind), issued.raw_key))
    return created


def seed_customers(db: Session, tenant: Tenant) -> int:
    """Upsert ``CUST-001`` ... ``CUST-010``; return how many were created."""
    created = 0
    for number, (name, email) in enumerate(CUSTOMERS, start=1):
        result = upsert_customer(
            db, None, tenant.id, f"CUST-{number:03d}", CustomerUpsert(name=name, email=email)
        )
        created += result.created
    return created


def seed_orders(db: Session, tenant: Tenant, spec: TenantSpec) -> int:
    """Create the tenant's missing demo orders; return how many were created.

    Orders that belong in the ERP are synced, except the forced ones (see ``FORCED_ORDERS``).
    The first order (e.g. ``SHOP-1001``) is paid and not yet synced, so the SPEC's example
    prompts have something to act on.
    """
    rng = random.Random(f"order-ops-{spec.slug}")  # noqa: S311 - demo data, not security
    now = datetime.now(UTC)
    created = 0
    for index in range(ORDERS_PER_TENANT):
        number = spec.first_order_number + index
        # Draw every random value before deciding to skip, so the data never shifts.
        customer_ext = f"CUST-{rng.randint(1, len(CUSTOMERS)):03d}"
        products = rng.sample(PRODUCTS, rng.randint(1, 3))
        quantities = [rng.randint(1, 4) for _ in products]
        status = rng.choices(list(STATUS_WEIGHTS), weights=list(STATUS_WEIGHTS.values()))[0]
        age = timedelta(days=ORDERS_PER_TENANT - index, hours=rng.randint(0, 23))
        sync = ErpSyncStatus.synced if status in ERP_STATUSES else ErpSyncStatus.not_synced
        status, sync = FORCED_ORDERS.get(index, (status, sync))

        external_id = f"{spec.order_prefix}-{number}"
        if db.scalar(
            select(Order.id).where(Order.tenant_id == tenant.id, Order.external_id == external_id)
        ):
            continue
        items = [
            OrderItemIn(sku=sku, description=desc, quantity=qty, unit_price=Decimal(price))
            for (sku, desc, price), qty in zip(products, quantities, strict=True)
        ]
        body = OrderUpsert(
            customer_external_id=customer_ext,
            currency=spec.currency,
            items=items,
            status=status,
            source="shopify",
        )
        order = upsert_order(db, None, tenant.id, external_id, body).order
        order.created_at = now - age
        order.erp_sync_status = sync
        if sync == ErpSyncStatus.synced:
            order.erp_reference = erp_reference(number)
        created += 1
    db.commit()
    return created


def erp_reference(order_number: int) -> str:
    """ERP invoice number of a seeded order, e.g. ``INV-9001`` for order 1001."""
    return f"INV-{order_number + 8000}"


def seed_erp_records(db: Session, tenant: Tenant, spec: TenantSpec) -> int:
    """Create the tenant's ERP records once (skipped if it has any); return how many."""
    if db.scalar(select(ErpRecord.id).where(ErpRecord.tenant_id == tenant.id).limit(1)):
        return 0

    def external_id(index: int) -> str:
        return f"{spec.order_prefix}-{spec.first_order_number + index}"

    synced = db.scalars(
        select(Order).where(
            Order.tenant_id == tenant.id,
            Order.erp_sync_status == ErpSyncStatus.synced,
            Order.status.in_(ERP_STATUSES),
        )
    ).all()
    records: list[ErpRecord] = []
    for order in synced:
        amount = order.total_amount
        if order.external_id == external_id(AMOUNT_LOW_INDEX):
            amount = (amount * Decimal("0.9")).quantize(CENT)
        elif order.external_id == external_id(AMOUNT_HIGH_INDEX):
            amount += Decimal("12.50")
        status = expected_erp_status(order.status) or "paid"
        if order.external_id == external_id(STATUS_MISMATCH_INDEX):
            status = "paid"
        records.append(
            ErpRecord(
                tenant_id=tenant.id,
                order_external_id=order.external_id,
                erp_reference=order.erp_reference or f"INV-{order.external_id}",
                amount=amount,
                currency=order.currency,
                status=status,
            )
        )
    records.append(  # an invoice for an order the app has never heard of
        ErpRecord(
            tenant_id=tenant.id,
            order_external_id=external_id(ORDERS_PER_TENANT + 48),
            erp_reference=ORPHAN_ERP_REFERENCE,
            amount=ORPHAN_ERP_AMOUNT,
            currency=spec.currency,
            status="paid",
        )
    )
    db.add_all(records)
    db.commit()
    return len(records)


def seed(db: Session) -> SeedResult:
    """Create everything that is missing. Commits as it goes (each step is idempotent)."""
    result = SeedResult()
    for spec in TENANTS:
        tenant = get_or_create_tenant(db, spec.name, spec.slug)
        result.new_keys += seed_keys(db, tenant)
        db.commit()
        result.customers_created += seed_customers(db, tenant)
        result.orders_created += seed_orders(db, tenant, spec)
        result.erp_records_created += seed_erp_records(db, tenant, spec)
    return result


def write_env_local(path: Path, new_keys: list[NewKey]) -> None:
    """Merge new keys into a dotenv file, keeping existing lines and other variables."""
    lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    existing = {line.split("=", 1)[0].strip() for line in lines if "=" in line}

    updates = {key.env_var: key.raw_key for key in new_keys}
    mcp_var = env_var_name(MCP_TENANT, Role.agent)
    if mcp_var in updates:
        updates["ORDER_OPS_API_KEY"] = updates[mcp_var]
    debug_var = env_var_name(MCP_TENANT, DEBUG_KEY_KIND)
    if debug_var in updates:
        updates["ORDER_OPS_DEBUG_API_KEY"] = updates[debug_var]
    if "ORDER_OPS_API_URL" not in existing:
        updates["ORDER_OPS_API_URL"] = API_URL

    kept = [line for line in lines if line.split("=", 1)[0].strip() not in updates]
    if not lines:
        kept.append("# Local demo credentials written by scripts/seed.py. Do not commit.")
    kept.extend(f"{name}={value}" for name, value in updates.items())
    path.write_text("\n".join(kept) + "\n", encoding="utf-8")


def parse_args(argv: Sequence[str]) -> argparse.Namespace:
    """Command-line options."""
    parser = argparse.ArgumentParser(prog="python -m scripts.seed", description=__doc__)
    parser.add_argument(
        "--no-env-file",
        action="store_true",
        help="print new keys but do not write .env.local (e.g. in a read-only container)",
    )
    return parser.parse_args(argv)


def main(argv: Sequence[str] = ()) -> int:
    """Seed the configured database and report what was created."""
    args = parse_args(argv)
    with get_session_factory()() as db:
        result = seed(db)

    print(
        f"Customers created: {result.customers_created}, orders created: "
        f"{result.orders_created}, ERP records created: {result.erp_records_created}"
    )
    if not result.new_keys:
        print("API keys already present; no new keys created.")
        return 0

    if args.no_env_file:
        print("Created API keys (shown once; not written to a file):")
    else:
        write_env_local(ENV_LOCAL_PATH, result.new_keys)
        print("Created API keys (shown once; also written to .env.local):")
    for key in result.new_keys:
        print(f"  {key.env_var}={key.raw_key}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
