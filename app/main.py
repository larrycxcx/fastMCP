"""FastAPI application factory."""

from fastapi import APIRouter, FastAPI
from pydantic import BaseModel

from app.config import Settings, get_settings
from app.errors import register_error_handlers
from app.logging import RequestContextMiddleware, configure_logging
from app.routers import api_keys, customers, mcp_usage, orders, reconciliation


class HealthResponse(BaseModel):
    """Liveness probe response."""

    status: str = "ok"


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
