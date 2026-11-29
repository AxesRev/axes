"""MCP server configuration."""

from pathlib import Path
from urllib.parse import quote_plus

from pydantic_settings import BaseSettings, SettingsConfigDict

from common.db import build_database_url

_APP_DIR = Path(__file__).resolve().parents[2]
_REPO_DIR = _APP_DIR.parent


class McpSettings(BaseSettings):
    """MCP server settings."""

    model_config = SettingsConfigDict(
        env_file=(
            str(_APP_DIR / ".env"),
            str(_REPO_DIR / ".env"),
        ),
        case_sensitive=True,
        extra="ignore",
    )

    # The Axes Slack app doubles as the "Sign in with Slack" OpenID client.
    SLACK_CLIENT_ID: str
    SLACK_CLIENT_SECRET: str
    # Signs the tokens this server issues to MCP clients and encrypts its OAuth store.
    MCP_JWT_SIGNING_KEY: str

    HOST: str = "0.0.0.0"
    PORT: int = 8000
    SERVER_URL: str = "http://localhost:8000"
    INTEGRATIONS_PUBLIC_URL: str = ""
    LANGGRAPH_API_URL: str = "http://langraph-server.langraph-server.svc.cluster.local:8000"

    # API Gateway cuts requests at 30s, so a tool call waits at most this long for the run.
    RUN_WAIT_SECONDS: float = 20.0
    OAUTH_STORE_TABLE: str = "mcp_oauth_store"

    DATABASE_URL: str | None = None
    POSTGRES_USER: str
    POSTGRES_PASSWORD: str
    POSTGRES_HOST: str
    POSTGRES_PORT: str
    POSTGRES_DB: str
    POSTGRES_SSLMODE: str | None = "require"
    SQLALCHEMY_POOL_SIZE: int = 5
    SQLALCHEMY_MAX_OVERFLOW: int = 5
    DB_ECHO_LOG: bool = False

    @property
    def public_url(self) -> str:
        return self.SERVER_URL.rstrip("/")

    @property
    def integrations_public_url(self) -> str:
        return (self.INTEGRATIONS_PUBLIC_URL or self.SERVER_URL).rstrip("/")

    @property
    def database_url(self) -> str:
        return build_database_url(
            database_url=self.DATABASE_URL,
            postgres_user=self.POSTGRES_USER,
            postgres_password=self.POSTGRES_PASSWORD,
            postgres_host=self.POSTGRES_HOST,
            postgres_port=self.POSTGRES_PORT,
            postgres_db=self.POSTGRES_DB,
            postgres_sslmode=self.POSTGRES_SSLMODE,
        )

    @property
    def asyncpg_url(self) -> str:
        """Plain asyncpg DSN for the OAuth key-value store."""
        ssl = f"?sslmode={self.POSTGRES_SSLMODE}" if self.POSTGRES_SSLMODE else ""
        return (
            f"postgresql://{quote_plus(self.POSTGRES_USER)}:{quote_plus(self.POSTGRES_PASSWORD)}"
            f"@{self.POSTGRES_HOST}:{self.POSTGRES_PORT}/{self.POSTGRES_DB}{ssl}"
        )


mcp_settings = McpSettings()
