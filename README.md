# Order Ops

Multi-tenant order service (FastAPI + PostgreSQL) exposed to AI agents through an MCP server.
See `SPEC.md` for the full specification. The full README arrives in Phase 6.

## Quick start

```bash
cp .env.example .env
make install
make up      # PostgreSQL 16 in Docker
make run     # http://localhost:8000/health
make lint
make test
```
