"""Create the git-ignored dev Secret file for the local overlay (SPEC §14.3).

Writes ``deploy/k8s/overlays/local/secret.env`` with a random PostgreSQL password and the matching
database URL, unless the file already exists (an existing cluster keeps working). Nothing is
printed except the path.

Usage: ``python -m scripts.deploy_secret``
"""

import secrets
import sys
from pathlib import Path

SECRET_PATH = (
    Path(__file__).resolve().parent.parent / "deploy" / "k8s" / "overlays" / "local" / "secret.env"
)
DB_USER = "order_ops"
DB_NAME = "order_ops"
DB_HOST = "postgres"  # the in-cluster Service name


def render(password: str) -> str:
    """The env file content for ``password`` (URL-safe, so it needs no escaping in the URL)."""
    url = f"postgresql+psycopg://{DB_USER}:{password}@{DB_HOST}:5432/{DB_NAME}"
    return f"POSTGRES_PASSWORD={password}\nORDER_OPS_DATABASE_URL={url}\n"


def ensure_secret_file(path: Path) -> bool:
    """Create ``path`` with a fresh password if it is missing; return True if it was created."""
    if path.exists():
        return False
    path.write_text(render(secrets.token_urlsafe(24)), encoding="utf-8", newline="\n")
    return True


def main() -> int:
    """Create the file if needed and say what happened."""
    created = ensure_secret_file(SECRET_PATH)
    print(f"{'Created' if created else 'Kept existing'} {SECRET_PATH}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
