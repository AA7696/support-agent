"""Service-token protection."""

import pytest
from fastapi.testclient import TestClient

from store_api.app import create_app
from store_api.config import settings

PROTECTED = [
    ("GET", "/orders?email=riya.sharma@example.com"),
    ("GET", "/orders/ORD-10001"),
    ("GET", "/orders/ORD-10001/shipments"),
    ("GET", "/orders/ORD-10001/payments"),
    ("PUT", "/orders/ORD-10003/shipping-address"),
    ("POST", "/orders/ORD-10003/cancel"),
    ("POST", "/orders/ORD-10008/refunds"),
]


def test_health_needs_no_token(client: TestClient) -> None:
    r = client.get("/health")
    assert r.status_code == 200
    assert r.json() == {"status": "ok"}


@pytest.mark.parametrize(("method", "path"), PROTECTED)
def test_every_endpoint_rejects_a_missing_token(client: TestClient, method: str, path: str) -> None:
    r = client.request(method, path)
    assert r.status_code == 401
    assert r.json()["error"]["code"] == "unauthorized"
    assert r.headers["WWW-Authenticate"] == "Bearer"


@pytest.mark.parametrize(
    "header",
    [
        "Bearer wrong-token",
        "Bearer ",
        "Basic dGVzdDp0ZXN0",  # right header, wrong scheme
        "test-token-only-for-the-test-suite",  # the right token without "Bearer"
    ],
)
def test_wrong_credentials_are_rejected(client: TestClient, header: str) -> None:
    r = client.get("/orders/ORD-10001", headers={"Authorization": header})
    assert r.status_code == 401


def test_right_token_is_accepted(client: TestClient, auth: dict[str, str]) -> None:
    assert client.get("/orders/ORD-10001", headers=auth).status_code == 200


def test_app_refuses_to_start_without_a_token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "store_api_token", None)
    with pytest.raises(RuntimeError, match="STORE_API_TOKEN"), TestClient(create_app()):
        pass
