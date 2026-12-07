"""API key endpoints (admin only)."""

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Response, status
from sqlalchemy.orm import Session

from app.auth import AdminPrincipal
from app.db import get_db
from app.schemas import ApiKeyCreate, ApiKeyCreated, ApiKeyList, ApiKeyOut
from app.services import api_keys as service

router = APIRouter(prefix="/api-keys", tags=["api-keys"])

DbSession = Annotated[Session, Depends(get_db)]

_ERRORS: dict[int | str, dict[str, str]] = {
    401: {"description": "Missing, invalid or inactive API key"},
    403: {"description": "Caller is not an admin"},
}


@router.post(
    "",
    status_code=status.HTTP_201_CREATED,
    response_model=ApiKeyCreated,
    summary="Create an API key",
    description="Creates a key in the caller's tenant. The raw key is returned **only once**.",
    responses=_ERRORS,
)
def create_api_key(body: ApiKeyCreate, principal: AdminPrincipal, db: DbSession) -> ApiKeyCreated:
    """Create an API key and return its raw value once."""
    issued = service.create_api_key(db, principal, name=body.name, role=body.role)
    out = ApiKeyOut.model_validate(issued.api_key)
    return ApiKeyCreated(**out.model_dump(), api_key=issued.raw_key)


@router.get(
    "",
    response_model=ApiKeyList,
    summary="List API keys",
    description="Lists the tenant's keys (prefix, role, status, last use). Hashes are never shown.",
    responses=_ERRORS,
)
def list_api_keys(principal: AdminPrincipal, db: DbSession) -> ApiKeyList:
    """List the caller's tenant's API keys."""
    keys = service.list_api_keys(db, principal.tenant_id)
    return ApiKeyList(items=[ApiKeyOut.model_validate(key) for key in keys])


@router.delete(
    "/{key_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    response_class=Response,
    summary="Deactivate an API key",
    description="Deactivates a key. Idempotent. Keys of other tenants return 404.",
    responses={**_ERRORS, 404: {"description": "API key not found"}},
)
def deactivate_api_key(key_id: uuid.UUID, principal: AdminPrincipal, db: DbSession) -> Response:
    """Deactivate an API key."""
    service.deactivate_api_key(db, principal, key_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
