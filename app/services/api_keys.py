"""API key management: issue, list and deactivate keys within one tenant."""

import uuid
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.audit import record_audit
from app.auth import Principal, generate_api_key
from app.errors import AppError
from app.models import ApiKey, Role

ENTITY_TYPE = "api_key"


@dataclass(frozen=True)
class IssuedKey:
    """A stored key plus its raw value, which is returned to the caller exactly once."""

    api_key: ApiKey
    raw_key: str


def snapshot(api_key: ApiKey) -> dict[str, Any]:
    """Audit snapshot of a key. Never includes the hash or the raw key."""
    return {
        "id": api_key.id,
        "name": api_key.name,
        "key_prefix": api_key.key_prefix,
        "role": api_key.role,
        "is_active": api_key.is_active,
    }


def issue_api_key(
    db: Session,
    *,
    tenant_id: uuid.UUID,
    name: str,
    role: Role,
    actor: Principal | None,
) -> IssuedKey:
    """Create a key for ``tenant_id`` and audit it. Flushes; the caller commits."""
    generated = generate_api_key()
    api_key = ApiKey(
        tenant_id=tenant_id,
        name=name,
        key_prefix=generated.prefix,
        key_hash=generated.hash,
        role=role,
        is_active=True,
    )
    db.add(api_key)
    db.flush()
    record_audit(
        db,
        tenant_id=tenant_id,
        actor=actor,
        action="api_key.create",
        entity_type=ENTITY_TYPE,
        entity_id=api_key.id,
        after=snapshot(api_key),
    )
    return IssuedKey(api_key=api_key, raw_key=generated.raw)


def create_api_key(db: Session, principal: Principal, *, name: str, role: Role) -> IssuedKey:
    """Create a key in the caller's tenant and commit."""
    issued = issue_api_key(db, tenant_id=principal.tenant_id, name=name, role=role, actor=principal)
    db.commit()
    return issued


def list_api_keys(db: Session, tenant_id: uuid.UUID) -> list[ApiKey]:
    """All keys of a tenant, newest first."""
    query = (
        select(ApiKey)
        .where(ApiKey.tenant_id == tenant_id)
        .order_by(ApiKey.created_at.desc(), ApiKey.id)
    )
    return list(db.scalars(query))


def deactivate_api_key(db: Session, principal: Principal, key_id: uuid.UUID) -> None:
    """Deactivate a key in the caller's tenant. Idempotent; 404 for unknown or foreign keys."""
    api_key = db.scalar(
        select(ApiKey).where(ApiKey.id == key_id, ApiKey.tenant_id == principal.tenant_id)
    )
    if api_key is None:
        raise AppError(404, "api_key_not_found", "API key not found")
    if not api_key.is_active:
        return

    before = snapshot(api_key)
    api_key.is_active = False
    record_audit(
        db,
        tenant_id=principal.tenant_id,
        actor=principal,
        action="api_key.deactivate",
        entity_type=ENTITY_TYPE,
        entity_id=api_key.id,
        before=before,
        after=snapshot(api_key),
    )
    db.commit()
