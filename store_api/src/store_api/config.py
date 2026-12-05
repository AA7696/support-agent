"""Settings for store_api, read from environment variables or the repo's .env file."""

from pathlib import Path

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

# src/store_api/config.py -> parents[3] is the repo root, where .env lives.
REPO_ROOT_ENV = Path(__file__).resolve().parents[3] / ".env"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=REPO_ROOT_ENV,  # ignored if the file doesn't exist (e.g. in Docker)
        extra="ignore",  # .env also holds the backend's settings; skip them
    )

    # The store's own database on the shared Postgres server (see D-021).
    store_database_url: str = "postgresql+psycopg://support:support@127.0.0.1:5434/store"

    # Shared secret callers send as "Authorization: Bearer <token>". No default on
    # purpose: without it the API refuses to start rather than run unprotected.
    # SecretStr hides the value in logs and error messages.
    store_api_token: SecretStr | None = None
    store_api_port: int = 8001


settings = Settings()
