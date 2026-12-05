"""Settings for store_api, read from environment variables or the repo's .env file."""

from pathlib import Path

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


settings = Settings()
