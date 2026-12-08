# Common developer commands. Requires uv (https://docs.astral.sh/uv/) and Docker.
UV ?= uv

.PHONY: help install up down migrate seed run test lint format mcp-inspect mcp-docs

help:
	@echo "install  - install dependencies into .venv"
	@echo "up/down  - start/stop PostgreSQL via Docker Compose"
	@echo "migrate  - apply Alembic migrations"
	@echo "seed     - load demo tenants and API keys (writes .env.local)"
	@echo "run      - start the API with reload on port 8000"
	@echo "test     - run tests with coverage"
	@echo "lint     - ruff (lint + format check) and mypy"
	@echo "format   - apply ruff fixes and formatting"
	@echo "mcp-inspect - open the MCP Inspector against the MCP server (needs Node.js 22+)"
	@echo "mcp-docs - regenerate docs/mcp-tools.md from the MCP server's tool list"

install:
	$(UV) sync

up:
	docker compose up -d --wait db

down:
	docker compose down

migrate:
	$(UV) run alembic upgrade head

seed:
	$(UV) run python -m scripts.seed

run:
	$(UV) run uvicorn app.main:app --reload --port 8000

test:
	$(UV) run pytest --cov --cov-report=term-missing

lint:
	$(UV) run ruff check .
	$(UV) run ruff format --check .
	$(UV) run mypy

format:
	$(UV) run ruff check --fix .
	$(UV) run ruff format .

# Starts the MCP server over stdio inside the MCP Inspector, with the agent-debug key
# (ORDER_OPS_DEBUG_API_KEY from the environment or .env.local), so debugging calls can be
# told apart from real use in the logs and the usage log.
mcp-inspect:
	npx -y @modelcontextprotocol/inspector $(UV) run python -m mcp_server.server --debug-key

# Regenerates docs/mcp-tools.md from what the MCP server advertises (no API needed).
# `make test` fails when the committed copy is stale.
mcp-docs:
	$(UV) run python -m scripts.mcp_docs
