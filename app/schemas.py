"""Pydantic request and response models."""

import uuid
from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field

from app.models import Role


class ApiKeyCreate(BaseModel):
    """Request body for creating an API key."""

    model_config = ConfigDict(
        json_schema_extra={"examples": [{"name": "shopify-sync", "role": "operator"}]}
    )

    name: str = Field(min_length=1, max_length=100, description="Human-readable label.")
    role: Role = Field(description="Permissions granted to the key.")


class ApiKeyOut(BaseModel):
    """An API key as shown in listings. Never contains the hash or the raw key."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    name: str
    key_prefix: str = Field(description="First segment of the key, for recognising it.")
    role: Role
    is_active: bool
    last_used_at: datetime | None
    created_at: datetime


class ApiKeyCreated(ApiKeyOut):
    """Response to key creation: includes the raw key, shown only this once."""

    api_key: str = Field(description="The full key. Store it now; it cannot be retrieved later.")


class ApiKeyList(BaseModel):
    """A list of API keys."""

    items: list[ApiKeyOut]
