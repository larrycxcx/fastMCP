"""FastAPI application factory."""

import logging

from fastapi import APIRouter, FastAPI
from pydantic import BaseModel
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from app.config import Settings, get_settings
from app.errors import AppError, register_error_handlers
from app.logging import RequestContextMiddleware, configure_logging
from app.routers import api_keys, customers, mcp_usage, orders, reconciliation
from app.routers.common import DbSession, error_example

logger = logging.getLogger("order_ops.health")


class HealthResponse(BaseModel):
    """Liveness probe response."""

    status: str = "ok"


class ReadinessResponse(BaseModel):
    """Readiness probe response."""

    status: str = "ready"


health_router = APIRouter(tags=["health"])


@health_router.get(
    "/health",
    summary="Liveness check",
    description="Returns `ok` when the API process is up. No authentication required.",
    response_model=HealthResponse,
    responses={200: {"content": {"application/json": {"example": {"status": "ok"}}}}},
)
def health() -> HealthResponse:
    """Report that the API process is alive."""
    return HealthResponse()


@health_router.get(
    "/health/ready",
    summary="Readiness check",
    description=(
        "Returns `ready` when the API can reach its database, 503 `database_unavailable` "
        "otherwise. Kubernetes sends traffic to a pod only while this succeeds. No "
        "authentication required."
    ),
    response_model=ReadinessResponse,
    responses={
        200: {"content": {"application/json": {"example": {"status": "ready"}}}},
        503: error_example("database_unavailable", "The database is not reachable"),
    },
)
def ready(db: DbSession) -> ReadinessResponse:
    """Report whether the database answers a trivial query."""
    try:
        db.execute(text("SELECT 1"))
    except SQLAlchemyError as exc:
        # Log the type only: driver messages can include host names and user names.
        logger.warning("readiness_failed", extra={"fields": {"error_type": type(exc).__name__}})
        raise AppError(503, "database_unavailable", "The database is not reachable") from None
    return ReadinessResponse()


def create_app(settings: Settings | None = None) -> FastAPI:
    """Build and configure the FastAPI application."""
    settings = settings or get_settings()
    configure_logging(settings.log_level)

    app = FastAPI(title=settings.app_name, version="0.1.0")
    app.add_middleware(RequestContextMiddleware)
    register_error_handlers(app)

    # /health is served at the root (for probes) and under the versioned API prefix.
    app.include_router(health_router)
    app.include_router(health_router, prefix=settings.api_prefix)
    routers = (
        api_keys.router,
        customers.router,
        orders.router,
        reconciliation.router,
        mcp_usage.router,
    )
    for router in routers:
        app.include_router(router, prefix=settings.api_prefix)
    return app


app = create_app()
