"""Settings come from the environment, not from code."""

import pytest

from support_agent.config import Settings


def test_environment_overrides_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://u:p@db.internal:5432/prod")
    monkeypatch.setenv("API_PORT", "9000")
    s = Settings(_env_file=None)
    assert s.database_url == "postgresql+psycopg://u:p@db.internal:5432/prod"
    assert s.api_port == 9000


def test_unrelated_settings_in_env_are_ignored(monkeypatch: pytest.MonkeyPatch) -> None:
    # .env is shared with store_api; its settings must not break the backend.
    monkeypatch.setenv("STORE_API_TOKEN", "x")
    Settings(_env_file=None)
