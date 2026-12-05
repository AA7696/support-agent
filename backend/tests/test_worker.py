"""The worker entry point: the same settings and database code as the api, no HTTP.

These are plain (non-async) tests: main() starts its own event loop with asyncio.run().
"""

import pytest
from sqlalchemy.ext.asyncio import create_async_engine

from support_agent.worker import main as worker
from tests.conftest import database_url_for_tests


def test_worker_starts_when_the_database_is_reachable(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(worker, "engine", create_async_engine(database_url_for_tests()))
    worker.main()
    assert "is reachable" in capsys.readouterr().out


def test_worker_exits_with_an_error_when_the_database_is_down(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    dead = "postgresql+psycopg://support:support@127.0.0.1:1/nowhere"
    monkeypatch.setattr(worker, "engine", create_async_engine(dead))
    with pytest.raises(SystemExit) as exit_info:
        worker.main()
    assert exit_info.value.code == 1
    assert "unreachable" in capsys.readouterr().out
