from __future__ import annotations

from functools import lru_cache

from pydantic import Field, computed_field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from integrations.paths import ENV_FILE


class GithubAppSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=ENV_FILE,
        env_file_encoding="utf-8",
        extra="ignore",
    )

    GITHUB_APP_ID: int
    GITHUB_APP_PRIVATE_KEY: str = Field(min_length=1)

    @field_validator("GITHUB_APP_PRIVATE_KEY", mode="before")
    @classmethod
    def _normalize_pem(cls, value: object) -> object:
        if isinstance(value, str):
            return value.strip().replace("\\n", "\n")
        return value

    @computed_field
    @property
    def private_key(self) -> str:
        return self.GITHUB_APP_PRIVATE_KEY


@lru_cache
def get_github_settings() -> GithubAppSettings:
    return GithubAppSettings()
