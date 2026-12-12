"""Settings every ingestion needs: the tenant metadata database and ArcadeDB."""

from __future__ import annotations

from functools import lru_cache

from pydantic import computed_field
from pydantic_settings import BaseSettings, SettingsConfigDict

from integrations.paths import ENV_FILE


class RunnerSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=ENV_FILE,
        env_file_encoding="utf-8",
        extra="ignore",
    )

    ARCADEDB_BOLT_URI: str = "bolt://localhost:7687"
    ARCADEDB_HTTP_URL: str = "http://localhost:2480"
    ARCADEDB_ROOT_PASSWORD: str
    ARCADEDB_TENANT_KEY: str

    POSTGRES_USER: str
    POSTGRES_PASSWORD: str
    POSTGRES_HOST: str
    POSTGRES_PORT: int
    POSTGRES_DB: str

    @computed_field
    @property
    def postgres_url(self) -> str:
        return (
            f"postgresql://{self.POSTGRES_USER}:{self.POSTGRES_PASSWORD}"
            f"@{self.POSTGRES_HOST}:{self.POSTGRES_PORT}/{self.POSTGRES_DB}"
        )


@lru_cache
def get_runner_settings() -> RunnerSettings:
    return RunnerSettings()
