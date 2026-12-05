"""The error shape for failures nobody planned for."""

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from store_api.app import create_app
from store_api.config import settings


def test_unexpected_error_has_the_usual_shape_and_hides_details(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(settings, "store_api_token", SecretStr("x" * 16))
    app = create_app()

    @app.get("/boom")
    def boom() -> None:
        raise ValueError("database password is hunter2")

    with TestClient(app, raise_server_exceptions=False) as client:
        r = client.get("/boom")

    assert r.status_code == 500
    assert r.json() == {
        "error": {"code": "internal_error", "message": "Something went wrong in the store"}
    }
    assert "hunter2" not in r.text  # the caller learns nothing internal
    assert "hunter2" in caplog.text  # but the log has the real error
