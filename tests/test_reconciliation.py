from collections.abc import Callable
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import ErpRecord, Order, OrderStatus, Role, Tenant
from app.schemas import CustomerUpsert, OrderItemIn, OrderUpsert
from app.services.customers import upsert_customer
from app.services.orders import ERP_STATUSES, upsert_order
from app.services.reconciliation import expected_erp_status, reconcile_erp
from scripts.seed import seed
from tests.helpers import bearer

MakeKey = Callable[[Tenant, Role], str]
URL = "/api/v1/reconciliation/erp"


# --- Seeded data (Phase 4 acceptance) ------------------------------------------------------


@pytest.mark.parametrize(("slug", "prefix"), [("acme", "SHOP"), ("globex", "GLX")])
def test_seeded_mismatches_are_detected_exactly(
    db_client: TestClient, db_session: Session, slug: str, prefix: str
) -> None:
    keys = {k.env_var: k.raw_key for k in seed(db_session).new_keys}
    tenant = db_session.scalars(select(Tenant).where(Tenant.slug == slug)).one()
    in_scope = db_session.scalars(
        select(Order).where(Order.tenant_id == tenant.id, Order.status.in_(ERP_STATUSES))
    ).all()
    first = 1001 if slug == "acme" else 2001
    order = {o.external_id: o for o in in_scope}

    response = db_client.get(URL, headers=bearer(keys[f"{slug.upper()}_VIEWER_API_KEY"]))

    assert response.status_code == 200
    report = response.json()
    assert report["checked"] == len(in_scope)
    assert report["matched"] == len(in_scope) - 5
    by_type: dict[str, list[dict[str, object]]] = {}
    for mismatch in report["mismatches"]:
        by_type.setdefault(str(mismatch["type"]), []).append(mismatch)

    missing_erp = by_type.pop("missing_in_erp")
    assert [(m["order_external_id"], m["erp_sync_status"]) for m in missing_erp] == [
        (f"{prefix}-{first}", "not_synced"),
        (f"{prefix}-{first + 1}", "failed"),
    ]

    low, high = by_type.pop("amount_mismatch")
    low_total = order[f"{prefix}-{first + 2}"].total_amount
    high_total = order[f"{prefix}-{first + 3}"].total_amount
    assert (low["order_external_id"], low["app_amount"]) == (
        f"{prefix}-{first + 2}",
        str(low_total),
    )
    assert low["erp_amount"] == str((low_total * Decimal("0.9")).quantize(Decimal("0.01")))
    assert high["order_external_id"] == f"{prefix}-{first + 3}"
    assert high["erp_amount"] == str(high_total + Decimal("12.50"))

    (status,) = by_type.pop("status_mismatch")
    assert status["order_external_id"] == f"{prefix}-{first + 4}"
    assert (status["app_status"], status["erp_status"]) == ("refunded", "paid")

    (orphan,) = by_type.pop("missing_in_app")
    assert orphan["erp_reference"] == "INV-9921"
    assert orphan["erp_amount"] == "45.00"
    assert orphan["order_external_id"] == f"{prefix}-{first + 98}"

    assert by_type == {}


def test_seeded_tenants_only_see_their_own_erp_data(db_session: Session) -> None:
    seed(db_session)
    tenants = db_session.scalars(select(Tenant).order_by(Tenant.slug)).all()

    reports = [reconcile_erp(db_session, t.id) for t in tenants]

    for report, prefix in zip(reports, ("SHOP", "GLX"), strict=True):
        assert all(m.order_external_id.startswith(prefix) for m in report.mismatches)


# --- Focused scenarios ---------------------------------------------------------------------


@pytest.fixture
def make_order(db_session: Session, tenant_a: Tenant) -> Callable[..., Order]:
    """Factory: create an order for tenant A through the service (as the system)."""
    upsert_customer(db_session, None, tenant_a.id, "CUST-1", CustomerUpsert(name="Jane"))

    def factory(external_id: str, status: OrderStatus, price: str = "10.00") -> Order:
        body = OrderUpsert(
            customer_external_id="CUST-1",
            currency="CAD",
            items=[OrderItemIn(sku="A", quantity=1, unit_price=Decimal(price))],
            status=status,
        )
        return upsert_order(db_session, None, tenant_a.id, external_id, body).order

    return factory


@pytest.fixture
def add_erp(db_session: Session) -> Callable[..., ErpRecord]:
    """Factory: add an ERP record."""

    def factory(
        tenant: Tenant,
        order_external_id: str,
        amount: str = "10.00",
        status: str = "paid",
        currency: str = "CAD",
    ) -> ErpRecord:
        record = ErpRecord(
            tenant_id=tenant.id,
            order_external_id=order_external_id,
            erp_reference=f"INV-{order_external_id}",
            amount=Decimal(amount),
            currency=currency,
            status=status,
        )
        db_session.add(record)
        db_session.flush()
        return record

    return factory


def test_matching_records_count_as_matched(
    db_session: Session,
    tenant_a: Tenant,
    make_order: Callable[..., Order],
    add_erp: Callable[..., ErpRecord],
) -> None:
    for external_id, status in [("P", OrderStatus.paid), ("F", OrderStatus.fulfilled)]:
        make_order(external_id, status)
        add_erp(tenant_a, external_id, status="paid")
    make_order("R", OrderStatus.refunded)
    add_erp(tenant_a, "R", status="refunded")

    report = reconcile_erp(db_session, tenant_a.id)

    assert (report.checked, report.matched, report.mismatches) == (3, 3, [])


def test_orders_outside_scope_are_not_checked(
    db_session: Session, tenant_a: Tenant, make_order: Callable[..., Order]
) -> None:
    make_order("PEND", OrderStatus.pending)
    make_order("CANC", OrderStatus.cancelled)

    report = reconcile_erp(db_session, tenant_a.id)

    assert (report.checked, report.matched, report.mismatches) == (0, 0, [])


def test_refunded_order_missing_in_erp_is_reported(
    db_session: Session, tenant_a: Tenant, make_order: Callable[..., Order]
) -> None:
    make_order("R", OrderStatus.refunded)

    (mismatch,) = reconcile_erp(db_session, tenant_a.id).mismatches

    assert mismatch.type == "missing_in_erp"
    assert mismatch.app_status == OrderStatus.refunded


def test_one_cent_difference_is_an_amount_mismatch(
    db_session: Session,
    tenant_a: Tenant,
    make_order: Callable[..., Order],
    add_erp: Callable[..., ErpRecord],
) -> None:
    make_order("P", OrderStatus.paid, price="80.50")
    add_erp(tenant_a, "P", amount="80.49")

    report = reconcile_erp(db_session, tenant_a.id)

    (mismatch,) = report.mismatches
    assert mismatch.type == "amount_mismatch"
    assert (mismatch.app_amount, mismatch.erp_amount) == (Decimal("80.50"), Decimal("80.49"))
    assert report.matched == 0


def test_currency_difference_is_an_amount_mismatch(
    db_session: Session,
    tenant_a: Tenant,
    make_order: Callable[..., Order],
    add_erp: Callable[..., ErpRecord],
) -> None:
    make_order("P", OrderStatus.paid)
    add_erp(tenant_a, "P", currency="USD")

    (mismatch,) = reconcile_erp(db_session, tenant_a.id).mismatches

    assert mismatch.type == "amount_mismatch"
    assert (mismatch.app_currency, mismatch.erp_currency) == ("CAD", "USD")


def test_amount_and_status_wrong_gives_two_mismatches(
    db_session: Session,
    tenant_a: Tenant,
    make_order: Callable[..., Order],
    add_erp: Callable[..., ErpRecord],
) -> None:
    make_order("R", OrderStatus.refunded)
    add_erp(tenant_a, "R", amount="9.00", status="paid")

    report = reconcile_erp(db_session, tenant_a.id)

    assert [m.type for m in report.mismatches] == ["amount_mismatch", "status_mismatch"]
    assert (report.checked, report.matched) == (1, 0)


def test_erp_record_for_cancelled_order_is_a_status_mismatch(
    db_session: Session,
    tenant_a: Tenant,
    make_order: Callable[..., Order],
    add_erp: Callable[..., ErpRecord],
) -> None:
    make_order("C", OrderStatus.cancelled)
    add_erp(tenant_a, "C", status="paid")

    report = reconcile_erp(db_session, tenant_a.id)

    (mismatch,) = report.mismatches
    assert mismatch.type == "status_mismatch"
    assert (mismatch.app_status, mismatch.erp_status) == (OrderStatus.cancelled, "paid")
    assert report.checked == 0


def test_erp_record_without_order_is_missing_in_app(
    db_session: Session, tenant_a: Tenant, add_erp: Callable[..., ErpRecord]
) -> None:
    add_erp(tenant_a, "GHOST", amount="45.00")

    (mismatch,) = reconcile_erp(db_session, tenant_a.id).mismatches

    assert mismatch.type == "missing_in_app"
    assert (mismatch.erp_reference, mismatch.erp_amount) == ("INV-GHOST", Decimal("45.00"))


def test_other_tenants_records_are_ignored(
    db_session: Session,
    tenant_a: Tenant,
    tenant_b: Tenant,
    make_order: Callable[..., Order],
    add_erp: Callable[..., ErpRecord],
) -> None:
    make_order("P", OrderStatus.paid)
    add_erp(tenant_b, "P")  # same external ID, but tenant B's ERP

    report_a = reconcile_erp(db_session, tenant_a.id)
    report_b = reconcile_erp(db_session, tenant_b.id)

    assert [m.type for m in report_a.mismatches] == ["missing_in_erp"]
    assert [m.type for m in report_b.mismatches] == ["missing_in_app"]


def test_expected_erp_status() -> None:
    assert expected_erp_status(OrderStatus.paid) == "paid"
    assert expected_erp_status(OrderStatus.fulfilled) == "paid"
    assert expected_erp_status(OrderStatus.refunded) == "refunded"
    assert expected_erp_status(OrderStatus.pending) is None
    assert expected_erp_status(OrderStatus.cancelled) is None


# --- Endpoint ------------------------------------------------------------------------------


@pytest.mark.parametrize("role", list(Role))
def test_every_role_can_reconcile(
    db_client: TestClient, tenant_a: Tenant, make_key: MakeKey, role: Role
) -> None:
    response = db_client.get(URL, headers=bearer(make_key(tenant_a, role)))

    assert response.status_code == 200
    assert response.json() == {"checked": 0, "matched": 0, "mismatches": []}


def test_reconcile_requires_a_key(db_client: TestClient) -> None:
    assert db_client.get(URL).status_code == 401


def test_amounts_are_strings_in_json(
    db_client: TestClient,
    tenant_a: Tenant,
    make_key: MakeKey,
    make_order: Callable[..., Order],
) -> None:
    make_order("P", OrderStatus.paid, price="80.50")

    report = db_client.get(URL, headers=bearer(make_key(tenant_a, Role.viewer))).json()

    assert report["mismatches"][0]["app_amount"] == "80.50"
