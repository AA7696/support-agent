"""Settings for the api and the worker, read from environment variables or the repo's .env.

Both processes import this one module, so they always agree on configuration.
Nothing secret has a default here: secrets come only from the environment.
"""

from pathlib import Path

from pydantic import BaseModel, Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

# support_agent/config.py -> parents[2] is the repo root, where .env lives.
REPO_ROOT_ENV = Path(__file__).resolve().parents[2] / ".env"


class ModelPrice(BaseModel):
    """US dollars per million tokens. Cached input is the part of the input OpenAI served
    from its prompt cache, billed at a discount."""

    input: float = Field(ge=0)
    cached_input: float = Field(ge=0)
    output: float = Field(ge=0)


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
    openai_model: str = "gpt-5.4-mini"
    # An agent stops after this many model calls, even if it still wants tools (Step 3.1).
    agent_max_steps: int = 6
    # Triage (Step 4.1): a model that only sorts each message before an agent answers it.
    # gpt-5-mini, not nano: nano misrouted clear messages and wobbled between runs, and
    # its long reasoning made it barely cheaper per call (D-031).
    triage_model: str = "gpt-5.4-mini"
    # Below this self-reported confidence, a message goes to a person, not a department.
    # A setting, so it can be tuned against real messages without changing code.
    triage_min_confidence: float = Field(default=0.7, ge=0, le=1)
    # A department manager may hand out at most this many tasks per message (Step 4.2);
    # wanting more ends in a hand-over. Each worker also has agent_max_steps.
    manager_max_delegations: int = Field(default=3, ge=1)
    # The supervisor (Step 4.4) checks every reply against the tool results. It should be at
    # least as capable as the agents it checks. After this many retries a reply it still
    # rejects goes to a person; 0 means no retries.
    supervisor_model: str = "gpt-5.4-mini"
    supervisor_max_retries: int = Field(default=2, ge=0)
    # What each model costs, in US dollars per million tokens (Step 7.2, D-042), for the
    # trace view's cost. Standard processing, from
    # https://developers.openai.com/api/docs/pricing, checked 2026-12-12 (gpt-5-mini and
    # gpt-5 were retired). A model missing here is shown with no cost. As JSON in .env:
    # MODEL_PRICES={"gpt-5.4-mini": {"input": 0.75, "cached_input": 0.075, "output": 4.5}}
    model_prices: dict[str, ModelPrice] = {
        "gpt-5.4-mini": ModelPrice(input=0.75, cached_input=0.075, output=4.50),
        # The evaluation's judge (Step 8.1); same page, under 272K tokens of context.
        "gpt-5.4": ModelPrice(input=2.50, cached_input=0.25, output=15.00),
    }
    # The evaluation (Step 8.1, D-044): the model that judges replies, stronger than the
    # agents it judges, and how many cases run at once.
    eval_judge_model: str = "gpt-5.4"
    eval_concurrency: int = Field(default=4, ge=1)

    # The job queue (D-008, Step 5.1): ElasticMQ locally, Amazon SQS on AWS. The api sends
    # one job per customer message; the worker receives, runs the agents and deletes it.
    sqs_endpoint_url: str | None = "http://127.0.0.1:9324"  # None on AWS: the real SQS
    sqs_queue_url: str = "http://127.0.0.1:9324/000000000000/agent-runs"
    sqs_dlq_url: str = "http://127.0.0.1:9324/000000000000/agent-runs-dlq"
    aws_region: str = "us-east-1"
    # Read here, not by boto3 itself: pydantic-settings loads .env into these settings, not
    # into the process environment. Leave them unset on AWS, where an IAM role signs in.
    aws_access_key_id: SecretStr | None = None
    aws_secret_access_key: SecretStr | None = None
    # Long polling: a receive waits up to this long for a job instead of returning empty.
    sqs_wait_seconds: int = Field(default=20, ge=0, le=20)
    # Must match the queue's own settings (docker/elasticmq.conf; Terraform in Phase 9).
    # A received job stays hidden this long; a run still "running" after it is abandoned
    # (its worker died) and may be claimed again.
    sqs_visibility_timeout: int = Field(default=300, ge=1)
    # On the receive that is the queue's last before the dead-letter queue, a failing run
    # is marked failed instead of queued again.
    sqs_max_receives: int = Field(default=3, ge=1)

    # Live updates (D-009, Step 5.3): one Redis stream per conversation.
    redis_url: str = "redis://127.0.0.1:6380/0"
    events_max_length: int = Field(default=1000, ge=10)  # entries kept per stream, about
    events_ttl_seconds: int = Field(
        default=86400, ge=60
    )  # a stream expires this long after its last event

    api_host: str = "127.0.0.1"
    # 8000 is taken on this machine (codebase-qa); 8001 is store_api.
    api_port: int = 8002


settings = Settings()
