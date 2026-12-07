"""API key authentication, the current principal, and role checks (SPEC §5).

Keys look like ``oo_<prefix>_<secret>``: ``<prefix>`` is 8 random characters stored in
``key_prefix`` for display, ``<secret>`` is 32 random characters. Only the SHA-256 hash of the
full key is stored. Raw keys are never logged.
"""

import hashlib
import secrets
import string
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Annotated

from fastapi import Depends
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db import get_db
from app.errors import AppError
from app.logging import bind_principal
from app.models import ApiKey, Role

API_KEY_SCHEME = "oo"
PREFIX_LENGTH = 8
SECRET_LENGTH = 32
_ALPHABET = string.ascii_lowercase + string.digits
_SECRET_ALPHABET = string.ascii_letters + string.digits

_bearer = HTTPBearer(auto_error=False, description="API key: `Authorization: Bearer oo_...`")
_WWW_AUTHENTICATE = {"WWW-Authenticate": "Bearer"}


@dataclass(frozen=True)
class Principal:
    """The authenticated caller."""

    tenant_id: uuid.UUID
    key_id: uuid.UUID
    role: Role


@dataclass(frozen=True)
class GeneratedKey:
    """A freshly generated key. ``raw`` must be shown to the user once and then discarded."""

    raw: str
    prefix: str
    hash: str


def hash_api_key(raw_key: str) -> str:
    """Return the hex SHA-256 digest of a raw API key."""
    return hashlib.sha256(raw_key.encode("utf-8")).hexdigest()


def generate_api_key() -> GeneratedKey:
    """Create a new random API key in the ``oo_<prefix>_<secret>`` format."""
    prefix = "".join(secrets.choice(_ALPHABET) for _ in range(PREFIX_LENGTH))
    secret = "".join(secrets.choice(_SECRET_ALPHABET) for _ in range(SECRET_LENGTH))
    raw = f"{API_KEY_SCHEME}_{prefix}_{secret}"
    return GeneratedKey(raw=raw, prefix=prefix, hash=hash_api_key(raw))


def get_principal(
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
    db: Annotated[Session, Depends(get_db)],
) -> Principal:
    """FastAPI dependency: authenticate the bearer API key or raise 401."""
    if credentials is None:
        raise AppError(401, "missing_api_key", "Missing API key", headers=_WWW_AUTHENTICATE)

    api_key = db.scalar(
        select(ApiKey).where(ApiKey.key_hash == hash_api_key(credentials.credentials))
    )
    if api_key is None or not api_key.is_active:
        raise AppError(
            401, "invalid_api_key", "Invalid or inactive API key", headers=_WWW_AUTHENTICATE
        )

    api_key.last_used_at = datetime.now(UTC)
    db.commit()
    bind_principal(str(api_key.tenant_id), str(api_key.id))
    return Principal(tenant_id=api_key.tenant_id, key_id=api_key.id, role=api_key.role)


def require_roles(*roles: Role) -> Callable[[Principal], Principal]:
    """Build a dependency that allows only callers with one of ``roles`` (403 otherwise)."""
    allowed = frozenset(roles)
    allowed_text = ", ".join(sorted(allowed))

    def dependency(principal: Annotated[Principal, Depends(get_principal)]) -> Principal:
        if principal.role not in allowed:
            raise AppError(
                403,
                "insufficient_role",
                f"Role '{principal.role}' is not allowed to do this (requires: {allowed_text})",
            )
        return principal

    return dependency


CurrentPrincipal = Annotated[Principal, Depends(get_principal)]
AdminPrincipal = Annotated[Principal, Depends(require_roles(Role.admin))]
WriterPrincipal = Annotated[
    Principal, Depends(require_roles(Role.admin, Role.operator, Role.agent))
]
AgentPrincipal = Annotated[Principal, Depends(require_roles(Role.agent))]
