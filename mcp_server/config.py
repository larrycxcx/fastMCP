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
    """Where the API is, which (agent-role) keys to use, and whether to record usage."""

    model_config = SettingsConfigDict(
        env_prefix="ORDER_OPS_",
        env_file=ENV_LOCAL,
        env_file_encoding="utf-8",
        extra="ignore",
    )

    api_url: str = Field(default="http://localhost:8000/api/v1")
    api_key: SecretStr
    # A second agent key for debugging sessions (MCP Inspector), used with --debug-key.
    debug_api_key: SecretStr | None = None
    # ORDER_OPS_MCP_USAGE_LOG: record every tool call in the API's usage log (SPEC §7.1).
    mcp_usage_log: bool = True


@lru_cache
def get_settings() -> McpSettings:
    """Load settings once; raises ``ValidationError`` if the API key is missing."""
    return McpSettings()
