"""Load demo data (SPEC §9). Phase 2: tenants and API keys only.

Idempotent: tenants are matched by slug and keys by name, so running it again creates only
what is missing. Raw keys can't be recovered from their hashes, so only newly created keys are
printed, and they are merged into ``.env.local`` (git-ignored) for local use.

Usage: ``python -m scripts.seed`` (or ``make seed``).
"""

import sys
from dataclasses import dataclass
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.audit import record_audit
from app.db import get_session_factory
from app.models import ApiKey, Role, Tenant
from app.services.api_keys import issue_api_key

ENV_LOCAL_PATH = Path(".env.local")
API_URL = "http://localhost:8000/api/v1"

TENANTS: tuple[tuple[str, str], ...] = (("Acme Inc.", "acme"), ("Globex Corporation", "globex"))
SEED_ROLES: tuple[Role, ...] = (Role.admin, Role.viewer, Role.agent)
MCP_TENANT = "acme"  # the agent key the MCP server uses by default


@dataclass(frozen=True)
class NewKey:
    """A key created by this seed run."""

    env_var: str
    raw_key: str


def env_var_name(slug: str, role: Role) -> str:
    """Name of the ``.env.local`` variable for a seeded key, e.g. ``ACME_AGENT_API_KEY``."""
    return f"{slug.upper()}_{role.value.upper()}_API_KEY"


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


def seed(db: Session) -> list[NewKey]:
    """Create missing tenants and keys; return the keys created in this run. Does not commit."""
    created: list[NewKey] = []
    for name, slug in TENANTS:
        tenant = get_or_create_tenant(db, name, slug)
        for role in SEED_ROLES:
            key_name = f"{slug}-{role.value}"
            exists = db.scalar(
                select(ApiKey.id).where(
                    ApiKey.tenant_id == tenant.id,
                    ApiKey.name == key_name,
                    ApiKey.is_active.is_(True),
                )
            )
            if exists is None:
                issued = issue_api_key(
                    db, tenant_id=tenant.id, name=key_name, role=role, actor=None
                )
                created.append(NewKey(env_var_name(slug, role), issued.raw_key))
    return created


def write_env_local(path: Path, new_keys: list[NewKey]) -> None:
    """Merge new keys into a dotenv file, keeping existing lines and other variables."""
    lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    existing = {line.split("=", 1)[0].strip() for line in lines if "=" in line}

    updates = {key.env_var: key.raw_key for key in new_keys}
    mcp_var = env_var_name(MCP_TENANT, Role.agent)
    if mcp_var in updates:
        updates["ORDER_OPS_API_KEY"] = updates[mcp_var]
    if "ORDER_OPS_API_URL" not in existing:
        updates["ORDER_OPS_API_URL"] = API_URL

    kept = [line for line in lines if line.split("=", 1)[0].strip() not in updates]
    if not lines:
        kept.append("# Local demo credentials written by scripts/seed.py. Do not commit.")
    kept.extend(f"{name}={value}" for name, value in updates.items())
    path.write_text("\n".join(kept) + "\n", encoding="utf-8")


def main() -> int:
    """Seed the configured database and report new keys."""
    with get_session_factory()() as db:
        new_keys = seed(db)
        db.commit()

    if not new_keys:
        print("Seed data already present; no new API keys created.")
        return 0

    write_env_local(ENV_LOCAL_PATH, new_keys)
    print("Created API keys (shown once; also written to .env.local):")
    for key in new_keys:
        print(f"  {key.env_var}={key.raw_key}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
