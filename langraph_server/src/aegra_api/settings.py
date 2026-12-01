import re
from pathlib import Path
from typing import Annotated

from pydantic import BeforeValidator, computed_field
from pydantic_settings import BaseSettings, SettingsConfigDict

from aegra_api import __version__

_parents = Path(__file__).resolve().parents
_ENV_FILE: str = str(_parents[4] / ".env") if len(_parents) > 4 else ""


def parse_lower(v: str) -> str:
    """Converts to lowercase and strips whitespace."""
    return v.strip().lower() if isinstance(v, str) else v


def parse_upper(v: str) -> str:
    """Converts to uppercase and strips whitespace."""
    return v.strip().upper() if isinstance(v, str) else v


# Custom types for automatic formatting
LowerStr = Annotated[str, BeforeValidator(parse_lower)]
UpperStr = Annotated[str, BeforeValidator(parse_upper)]


class EnvBase(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=_ENV_FILE or None,
        env_file_encoding="utf-8",
        extra="ignore",
    )


class AppSettings(EnvBase):
    """General application settings."""

    PROJECT_NAME: str = "Aegra"
    VERSION: str = __version__

    # Server config
    HOST: str = "0.0.0.0"  # nosec B104
    PORT: int = 8000
    SERVER_URL: str = "http://localhost:8000"
    ARCADEDB_HTTP_URL: str = "http://arcadedb.arcadedb.svc.cluster.local:2480"
    ARCADEDB_BOLT_URI: str = "bolt://arcadedb.arcadedb.svc.cluster.local:7687"
    ARCADEDB_TENANT_KEY: str = ""

    # App logic
    AEGRA_CONFIG: str = "aegra.json"
    AUTH_TYPE: LowerStr = "noop"
    ENV_MODE: UpperStr = "LOCAL"
    DEBUG: bool = False

    # Logging
    LOG_LEVEL: UpperStr = "INFO"
    LOG_VERBOSITY: LowerStr = "verbose"


class DatabaseSettings(EnvBase):
    """Database connection settings.

    Supports two configuration modes:
    1. DATABASE_URL (standard for containerized deployments) — parsed into individual fields
    2. Individual POSTGRES_* vars — used when DATABASE_URL is not set
    """

    DATABASE_URL: str | None = None

    POSTGRES_USER: str
    POSTGRES_PASSWORD: str
    POSTGRES_HOST: str
    POSTGRES_PORT: str
    POSTGRES_DB: str
    POSTGRES_SSLMODE: str | None = "require"
    DB_ECHO_LOG: bool = False

    @staticmethod
    def _normalize_scheme(url: str, target_scheme: str) -> str:
        """Replace the URL scheme/driver prefix with the target scheme."""
        return re.sub(r"^postgres(?:ql)?(\+\w+)?://", f"{target_scheme}://", url)

    def _ssl_query(self, *, async_driver: bool) -> str:
        if not self.POSTGRES_SSLMODE:
            return ""
        key = "ssl" if async_driver else "sslmode"
        return f"?{key}={self.POSTGRES_SSLMODE}"

    @computed_field
    @property
    def database_url(self) -> str:
        """Async URL for SQLAlchemy (asyncpg)."""
        if self.DATABASE_URL:
            return self._normalize_scheme(self.DATABASE_URL, "postgresql+asyncpg")
        return (
            f"postgresql+asyncpg://{self.POSTGRES_USER}:{self.POSTGRES_PASSWORD}@"
            f"{self.POSTGRES_HOST}:{self.POSTGRES_PORT}/{self.POSTGRES_DB}"
            f"{self._ssl_query(async_driver=True)}"
        )

    @computed_field
    @property
    def database_url_sync(self) -> str:
        """Sync URL for LangGraph/Psycopg (postgresql://)."""
        if self.DATABASE_URL:
            return self._normalize_scheme(self.DATABASE_URL, "postgresql")
        return (
            f"postgresql://{self.POSTGRES_USER}:{self.POSTGRES_PASSWORD}@"
            f"{self.POSTGRES_HOST}:{self.POSTGRES_PORT}/{self.POSTGRES_DB}"
            f"{self._ssl_query(async_driver=False)}"
        )


class PoolSettings(EnvBase):
    """Connection pool settings for SQLAlchemy and LangGraph."""

    SQLALCHEMY_POOL_SIZE: int = 2
    SQLALCHEMY_MAX_OVERFLOW: int = 0

    LANGGRAPH_MIN_POOL_SIZE: int = 1
    LANGGRAPH_MAX_POOL_SIZE: int = 6


class DocCorpusSettings(EnvBase):
    """Settings for ingesting external documentation into pgvector."""

    OPENAI_API_KEY: str
    # Local GitHub Docs archive for ``python -m aegra_api.doc_ingest.github``.
    GITHUB_DOCS_ZIP_PATH: str | None = None
    DOCS_EMBED_MODEL: str = "text-embedding-3-small"
    DOCS_EMBED_DIMENSIONS: int = 1536
    DOCS_CHUNK_MAX_CHARS: int = 2000
    DOCS_CHUNK_OVERLAP_CHARS: int = 200


class RedisSettings(EnvBase):
    """Redis run broker. Unset REDIS_URL keeps the in-process broker (single replica only)."""

    REDIS_URL: str | None = None
    # How long a run's live events and finished flag stay in Redis after the last write.
    REDIS_EVENT_TTL_SECONDS: int = 3600


class Settings:
    def __init__(self) -> None:
        self.app = AppSettings()
        self.db = DatabaseSettings()
        self.pool = PoolSettings()
        self.doc_corpus = DocCorpusSettings()
        self.redis = RedisSettings()


settings = Settings()
