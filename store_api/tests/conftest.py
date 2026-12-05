"""Shared test fixtures.

The tests run against a real Postgres database, `store_test`, next to the dev `store`
database, so the unique constraints, CHECK rules and row locks are the real ones.

Isolation: each test runs inside one outer transaction that is rolled back at the end.
The services call session.commit(); with join_transaction_mode="create_savepoint" those
commits only release a savepoint inside the outer transaction, so nothing is ever saved
and every test starts from the same seed data. Race tests need real commits from several
connections at once; they use `committing_sessions`, which re-seeds afterwards.
"""

from collections.abc import Callable, Iterator
from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import Engine, create_engine, make_url
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker

from store_api.app import create_app
from store_api.config import settings
from store_api.db import get_session
from store_api.reset import reset

# Every date in the seed data is relative to this, so tests can assert exact dates.
FIXED_NOW = datetime(2026, 1, 15, 12, 0, tzinfo=UTC)
TEST_TOKEN = "test-token-only-for-the-test-suite"


def database_url_for_tests() -> str:
    """The dev database's URL with `_test` added to the name: store -> store_test."""
    url = make_url(settings.store_database_url)
    return url.set(database=f"{url.database}_test").render_as_string(hide_password=False)


@pytest.fixture(scope="session")
def engine() -> Iterator[Engine]:
    """Once per test run: create store_test if needed and load the seed data."""
    url = database_url_for_tests()
    # Guard: reset() drops tables. Never let the tests point at a non-test database.
    assert (make_url(url).database or "").endswith("_test"), url
    test_engine = create_engine(url)
    try:
        reset(test_engine, now=FIXED_NOW)
    except OperationalError as exc:
        pytest.exit(f"Postgres not reachable; run `docker compose up -d` first.\n{exc}")
    yield test_engine
    test_engine.dispose()


@pytest.fixture
def session(engine: Engine) -> Iterator[Session]:
    """A session whose changes are all undone after the test."""
    with engine.connect() as conn:
        outer = conn.begin()
        s = Session(bind=conn, join_transaction_mode="create_savepoint", expire_on_commit=False)
        try:
            yield s
        finally:
            s.close()
            outer.rollback()


@pytest.fixture
def client(session: Session, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    """The real app, using the test session and a known token."""
    monkeypatch.setattr(settings, "store_api_token", SecretStr(TEST_TOKEN))
    app = create_app()

    def test_session() -> Iterator[Session]:
        yield session

    # Every route that asks for get_session gets the rolled-back test session instead.
    app.dependency_overrides[get_session] = test_session
    with TestClient(app) as c:
        yield c


@pytest.fixture
def auth() -> dict[str, str]:
    return {"Authorization": f"Bearer {TEST_TOKEN}"}


@pytest.fixture
def committing_sessions(engine: Engine) -> Iterator[Callable[[], Session]]:
    """For race tests: a factory of independent sessions that really commit.
    The database is re-seeded afterwards so later tests see the seed data again."""
    factory = sessionmaker(engine, expire_on_commit=False)
    try:
        yield factory
    finally:
        reset(engine, now=FIXED_NOW)
