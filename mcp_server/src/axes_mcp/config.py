"""MCP server configuration, from the environment the mcp-server Terraform module sets."""

from urllib.parse import quote_plus

from pydantic_settings import BaseSettings, SettingsConfigDict

from common.db import build_database_url


class McpSettings(BaseSettings):
    model_config = SettingsConfigDict(case_sensitive=True, extra="ignore")

    SERVER_URL: str
    """Public URL of this server; MCP clients connect to ``{SERVER_URL}/mcp``."""
    INTEGRATIONS_PUBLIC_URL: str
    LANGGRAPH_API_URL: str = "http://langraph-server.langraph-server.svc.cluster.local:8000"

    # The Axes Slack app doubles as the Sign in with Slack OpenID client.
    SLACK_CLIENT_ID: str
    SLACK_CLIENT_SECRET: str
    MCP_JWT_SIGNING_KEY: str
    """Signs the tokens this server issues and encrypts its OAuth store."""

    POSTGRES_USER: str
    POSTGRES_PASSWORD: str
    POSTGRES_HOST: str
    POSTGRES_PORT: str
    POSTGRES_DB: str

    @property
    def database_url(self) -> str:
        return build_database_url(
            postgres_user=self.POSTGRES_USER,
            postgres_password=self.POSTGRES_PASSWORD,
            postgres_host=self.POSTGRES_HOST,
            postgres_port=self.POSTGRES_PORT,
            postgres_db=self.POSTGRES_DB,
            postgres_sslmode="require",
        )

    @property
    def asyncpg_url(self) -> str:
        return (
            f"postgresql://{quote_plus(self.POSTGRES_USER)}:{quote_plus(self.POSTGRES_PASSWORD)}"
            f"@{self.POSTGRES_HOST}:{self.POSTGRES_PORT}/{self.POSTGRES_DB}?sslmode=require"
        )


mcp_settings = McpSettings()  # type: ignore[call-arg]  # values come from the environment
