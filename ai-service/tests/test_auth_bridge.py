import httpx
import pytest
from fastapi.testclient import TestClient

from app.auth_bridge import get_backend_client, get_current_identity
from app.backend_client import BackendClient
from app.errors import (
    BackendAuthenticationError,
    BackendResponseError,
    BackendUnavailableError,
)
from app.main import app
from app.schemas.auth import CurrentUser


def backend_user(role="seller", is_approved=True):
    return {
        "_id": "65f000000000000000000001",
        "name": "Test User",
        "email": "test@example.com",
        "role": role,
        "isApproved": is_approved,
    }


async def test_backend_client_fetches_current_user_with_bearer_token() -> None:
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["authorization"] = request.headers.get("authorization")
        return httpx.Response(200, json={"success": True, "user": backend_user()})

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        backend = BackendClient("http://backend.test", client=client)
        identity = await backend.get_current_user("test-token")

    assert captured["url"] == "http://backend.test/api/auth/current"
    assert captured["authorization"] == "Bearer test-token"
    assert identity.id == "65f000000000000000000001"
    assert identity.role == "seller"
    assert identity.is_approved is True


async def test_backend_client_rejects_invalid_or_expired_token() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"success": False, "message": "Invalid token"})

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        backend = BackendClient("http://backend.test", client=client)

        with pytest.raises(BackendAuthenticationError):
            await backend.get_current_user("expired-token")


async def test_backend_client_fails_closed_when_backend_is_unreachable() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection failed", request=request)

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        backend = BackendClient("http://backend.test", client=client)

        with pytest.raises(BackendUnavailableError):
            await backend.get_current_user("test-token")


async def test_backend_client_rejects_malformed_identity_response() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"success": True, "user": {"role": "seller"}})

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        backend = BackendClient("http://backend.test", client=client)

        with pytest.raises(BackendResponseError):
            await backend.get_current_user("test-token")


def test_whoami_requires_authorization_header() -> None:
    with TestClient(app) as client:
        response = client.get("/v1/auth/whoami")

    assert response.status_code == 401
    assert response.json()["success"] is False


def test_whoami_returns_minimal_identity_without_sensitive_user_fields() -> None:
    async def override_identity() -> CurrentUser:
        return CurrentUser(
            id="65f000000000000000000001",
            role="customer",
            isApproved=True,
        )

    app.dependency_overrides[get_current_identity] = override_identity
    try:
        with TestClient(app) as client:
            response = client.get(
                "/v1/auth/whoami",
                headers={"Authorization": "Bearer test-token"},
            )
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 200
    payload = response.json()
    assert payload["success"] is True
    assert payload["user"] == {
        "id": "65f000000000000000000001",
        "role": "customer",
        "isApproved": True,
    }
    assert "email" not in str(payload)
    assert "phone" not in str(payload)


def test_whoami_uses_backend_client_with_exact_bearer_token() -> None:
    class FakeBackendClient:
        def __init__(self) -> None:
            self.tokens = []

        async def get_current_user(self, token: str) -> CurrentUser:
            self.tokens.append(token)
            return CurrentUser(
                id="65f000000000000000000002",
                role="seller",
                isApproved=True,
            )

    fake_client = FakeBackendClient()
    app.dependency_overrides[get_backend_client] = lambda: fake_client
    try:
        with TestClient(app) as client:
            response = client.get(
                "/v1/auth/whoami",
                headers={"Authorization": "Bearer exact-test-token"},
            )
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 200
    assert fake_client.tokens == ["exact-test-token"]
    assert response.json()["user"]["role"] == "seller"


def test_whoami_maps_backend_auth_failure_to_401() -> None:
    class RejectingBackendClient:
        async def get_current_user(self, token: str) -> CurrentUser:
            raise BackendAuthenticationError()

    app.dependency_overrides[get_backend_client] = lambda: RejectingBackendClient()
    try:
        with TestClient(app) as client:
            response = client.get(
                "/v1/auth/whoami",
                headers={"Authorization": "Bearer invalid-token"},
            )
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 401
    payload = response.json()
    assert payload["success"] is False
    assert payload["code"] == "backend_authentication_failed"
