"""Settings for the MCP server.

Read from environment variables first. For local development they fall back to the
project's ``.env.local`` (written by ``make seed``), so ``make mcp-inspect`` works as is.
"""

from functools import lru_cache
from pathlib import Path

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

ENV_LOCAL = Path(__file__).resolve().parent.parent / ".env.local"


class McpSettings(BaseSettings):
    """Where the API is and which (agent-role) key to use."""

    model_config = SettingsConfigDict(
        env_prefix="ORDER_OPS_",
        env_file=ENV_LOCAL,
        env_file_encoding="utf-8",
        extra="ignore",
    )

    api_url: str = Field(default="http://localhost:8000/api/v1")
    api_key: SecretStr


@lru_cache
def get_settings() -> McpSettings:
    """Load settings once; raises ``ValidationError`` if the API key is missing."""
    return McpSettings()
