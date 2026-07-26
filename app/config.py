"""Application settings loaded from environment / .env file.

All config goes through this module so individual subsystems never reach for
``os.environ`` directly — that makes settings discoverable, test-friendly, and
keeps secrets out of import-time side effects.
"""

from functools import lru_cache
from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # GitHub
    github_webhook_secret: str = Field(
        ...,
        description="Shared secret used to verify webhook HMAC signatures.",
    )
    github_token: str = Field(
        ...,
        description="Token used to call the GitHub REST API (PAT or App token).",
    )

    # GitLab (optional — required only if the GitLab webhook is enabled)
    gitlab_webhook_token: str = Field(
        default="",
        description="Plain shared secret sent in X-Gitlab-Token. Empty = disabled.",
    )
    gitlab_token: str = Field(
        default="",
        description="Personal/Project access token for the GitLab REST API.",
    )
    gitlab_base_url: str = Field(
        default="https://gitlab.com",
        description="GitLab instance URL — override for self-hosted.",
    )

    # Claude
    anthropic_api_key: str = Field(..., description="Anthropic API key.")
    claude_model: str = Field(
        default="claude-sonnet-4-6",
        description="Claude model id used for reviews. Stored alongside each review row "
        "for reproducibility — see db/models.py.",
    )

    # Persistence + queue
    database_url: str = Field(
        default="postgresql+psycopg2://reviewer:reviewer@localhost:5432/reviewer"
    )
    redis_url: str = Field(default="redis://localhost:6379/0")

    # App
    app_env: Literal["development", "staging", "production"] = "development"
    log_level: str = "INFO"


@lru_cache
def get_settings() -> Settings:
    """Return a cached Settings instance.

    Cached so importing modules can call ``get_settings()`` cheaply. Tests can
    clear the cache (``get_settings.cache_clear()``) after monkey-patching env.
    """

    return Settings()  # type: ignore[call-arg]
