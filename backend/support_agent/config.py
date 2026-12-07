"""Settings for the api and the worker, read from environment variables or the repo's .env.

Both processes import this one module, so they always agree on configuration.
Nothing secret has a default here: secrets come only from the environment.
"""

from pathlib import Path

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

# support_agent/config.py -> parents[2] is the repo root, where .env lives.
REPO_ROOT_ENV = Path(__file__).resolve().parents[2] / ".env"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=REPO_ROOT_ENV,  # ignored if missing (e.g. in Docker, where env vars are set)
        extra="ignore",  # .env also holds store_api's settings
    )

    # Postgres + pgvector. psycopg 3 serves both the sync and the async engine.
    database_url: str = "postgresql+psycopg://support:support@127.0.0.1:5434/support_agent"
    # Log every SQL statement (handy while learning; noisy otherwise).
    sql_echo: bool = False

    # Where the version 1 tenant's store lives. Read once, when the seed migration runs.
    store_api_url: str = "http://127.0.0.1:8001"

    # Signs and checks login tokens (HS256). No default on purpose: the API refuses to start
    # without one (see api/app.py). At least 32 characters: HS256 needs a 256-bit key.
    jwt_secret: SecretStr | None = None
    # How long a login token stays valid. Short, because a JWT can't be taken back early.
    jwt_expires_minutes: int = 60

    # OpenAI (D-005). The key has no default: commands that call the model refuse to run
    # without it. The model is a setting so it can change without touching code.
    openai_api_key: SecretStr | None = None
    openai_model: str = "gpt-5-mini"
    # An agent stops after this many model calls, even if it still wants tools (Step 3.1).
    agent_max_steps: int = 6
    # Triage (Step 4.1): a model that only sorts each message before an agent answers it.
    # gpt-5-mini, not nano: nano misrouted clear messages and wobbled between runs, and
    # its long reasoning made it barely cheaper per call (D-031).
    triage_model: str = "gpt-5-mini"
    # Below this self-reported confidence, a message goes to a person, not a department.
    # A setting, so it can be tuned against real messages without changing code.
    triage_min_confidence: float = Field(default=0.7, ge=0, le=1)
    # A department manager may hand out at most this many tasks per message (Step 4.2);
    # wanting more ends in a hand-over. Each worker also has agent_max_steps.
    manager_max_delegations: int = Field(default=3, ge=1)
    # The supervisor (Step 4.4) checks every reply against the tool results. It should be at
    # least as capable as the agents it checks. After this many retries a reply it still
    # rejects goes to a person; 0 means no retries.
    supervisor_model: str = "gpt-5-mini"
    supervisor_max_retries: int = Field(default=2, ge=0)

    api_host: str = "127.0.0.1"
    # 8000 is taken on this machine (codebase-qa); 8001 is store_api.
    api_port: int = 8002


settings = Settings()
