import uuid
from datetime import UTC, datetime
from decimal import Decimal

import pytest

from app.audit import to_json_snapshot
from app.models import OrderStatus


def test_snapshot_keeps_money_exact_and_serializes_types() -> None:
    entity_id = uuid.uuid4()
    when = datetime(2026, 12, 7, 12, 30, tzinfo=UTC)

    snapshot = to_json_snapshot(
        {"id": entity_id, "total": Decimal("120.10"), "at": when, "status": OrderStatus.paid}
    )

    assert snapshot == {
        "id": str(entity_id),
        "total": "120.10",
        "at": "2026-12-07T12:30:00+00:00",
        "status": "paid",
    }


def test_snapshot_of_none_is_none() -> None:
    assert to_json_snapshot(None) is None


def test_snapshot_rejects_unknown_types() -> None:
    with pytest.raises(TypeError, match="object"):
        to_json_snapshot({"x": object()})
