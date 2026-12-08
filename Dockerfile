# API image (SPEC §14.1). One image runs the API, the migrate Job and the seed Job.
# Builds for linux/amd64 and linux/arm64 (Oracle Cloud's free tier is Arm).

# --- build stage: resolve and install dependencies into /app/.venv ---------------------------
FROM python:3.12-slim AS build

COPY --from=ghcr.io/astral-sh/uv:0.13.13 /uv /usr/local/bin/uv

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/app/.venv

WORKDIR /app
# Dependencies first, so code changes do not invalidate this layer.
COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-install-project

# --- runtime stage: the virtualenv plus the code, no build tools ------------------------------
FROM python:3.12-slim AS runtime

# Fixed non-root UID/GID so Kubernetes can enforce runAsNonRoot with a numeric user.
RUN groupadd --system --gid 10001 app \
    && useradd --system --uid 10001 --gid app --no-create-home --shell /usr/sbin/nologin app

ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app
COPY --from=build /app/.venv /app/.venv
COPY alembic.ini ./
COPY migrations/ migrations/
COPY app/ app/
COPY scripts/ scripts/

USER 10001:10001
EXPOSE 8000

# One process per container; scale with replicas. Uvicorn stops gracefully on SIGTERM.
# The app writes its own JSON request log, so uvicorn's access log would only duplicate it.
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--no-access-log"]
