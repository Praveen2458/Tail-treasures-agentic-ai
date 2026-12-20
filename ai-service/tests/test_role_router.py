import asyncio
import json

import httpx
import pytest
from fastapi.testclient import TestClient

from app.auth_bridge import get_backend_client, get_current_identity
from app.backend_client import BackendClient
from app.config import Settings
from app.dependencies import get_llm_provider, get_storage
from app.llm.fake import FakeLLMProvider
from app.main import app
from app.schemas.auth import CurrentUser
from app.shopping_interpreter import interpret_shopping_request_rules
from app.shopping_workflow import ShoppingConciergeWorkflow
from app.seller_workflow import SellerCopilotWorkflow
from app.storage import SQLiteStorage


@pytest.fixture
def router_env(tmp_path):
    store = SQLiteStorage(str(tmp_path / "router-test.sqlite3"))
    asyncio.run(store.initialize())
    fake_provider = FakeLLMProvider()

    def install(role="customer", user_id="user-1", is_approved=True):
        async def override_identity() -> CurrentUser:
            return CurrentUser(id=user_id, role=role, isApproved=is_approved)

        app.dependency_overrides[get_current_identity] = override_identity
        app.dependency_overrides[get_storage] = lambda: store
        app.dependency_overrides[get_llm_provider] = lambda: fake_provider

    yield install, store, fake_provider
    app.dependency_overrides.clear()


def _parse_events(response):
    return [json.loads(line) for line in response.text.splitlines() if line.strip()]


@pytest.mark.parametrize(
    ("role", "is_approved", "expected_assistant"),
    [
        ("seller", True, "seller_copilot"),
        ("seller", False, "unsupported"),
        ("customer", True, "shopping_concierge"),
        ("veterinary", True, "unsupported"),
        ("organization", True, "unsupported"),
        ("admin", True, "unsupported"),
        ("co-admin", True, "unsupported"),
    ],
)
def test_role_router_assigns_expected_assistant_for_all_roles(
    router_env,
    role,
    is_approved,
    expected_assistant,
) -> None:
    install, _, _ = router_env
    install(role=role, user_id=f"{role}-{is_approved}", is_approved=is_approved)

    with TestClient(app) as client:
        response = client.post(
            "/v1/chat/stream",
            json={"message": "hello"},
            headers={"Authorization": "Bearer router-test-token"},
        )

    assert response.status_code == 200
    events = _parse_events(response)
    assert events[0]["type"] == "meta"
    assert events[0]["role"] == role
    assert events[0]["assistant"] == expected_assistant
    assert events[-1]["type"] == "done"


def test_role_router_fails_closed_when_backend_is_unavailable() -> None:
    async def failing_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("backend down", request=request)

    transport = httpx.MockTransport(failing_handler)
    async_client = httpx.AsyncClient(transport=transport)
    backend = BackendClient("http://backend.local", client=async_client)
    app.dependency_overrides[get_backend_client] = lambda: backend
    try:
        with TestClient(app) as client:
            response = client.post(
                "/v1/chat/stream",
                json={"message": "hello"},
                headers={"Authorization": "Bearer valid-looking-token"},
            )
    finally:
        app.dependency_overrides.clear()
        asyncio.run(async_client.aclose())

    assert response.status_code == 503
    assert response.json()["success"] is False


def test_role_router_fails_closed_on_invalid_token() -> None:
    async def unauthorized_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"success": False, "message": "Invalid token"})

    transport = httpx.MockTransport(unauthorized_handler)
    async_client = httpx.AsyncClient(transport=transport)
    backend = BackendClient("http://backend.local", client=async_client)
    app.dependency_overrides[get_backend_client] = lambda: backend
    try:
        with TestClient(app) as client:
            response = client.post(
                "/v1/chat/stream",
                json={"message": "hello"},
                headers={"Authorization": "Bearer bad-token"},
            )
    finally:
        app.dependency_overrides.clear()
        asyncio.run(async_client.aclose())

    assert response.status_code == 401
    assert response.json()["success"] is False


def test_customer_and_seller_workflows_do_not_expose_cross_role_tools() -> None:
    settings = Settings()
    fake = FakeLLMProvider()
    backend = BackendClient("http://backend.local")

    customer_wf = ShoppingConciergeWorkflow(
        backend_client=backend,
        llm_provider=fake,
        settings=settings,
    )
    seller_wf = SellerCopilotWorkflow(
        backend_client=backend,
        llm_provider=fake,
        settings=settings,
    )

    assert not hasattr(customer_wf, "_seller_tools")
    assert not hasattr(seller_wf, "_cart_tools")


def test_customer_cannot_approve_seller_operation_and_vice_versa(router_env) -> None:
    install, store, _ = router_env

    seller_thread = asyncio.run(store.create_thread("seller-1", "seller"))
    seller_op = asyncio.run(
        store.create_operation(
            thread_id=seller_thread.id,
            user_id="seller-1",
            role="seller",
            operation_type="seller_stock_update",
            preview={"items": []},
            action={"actions": []},
            items=[],
        )
    )
    customer_thread = asyncio.run(store.create_thread("customer-1", "customer"))
    customer_op = asyncio.run(
        store.create_operation(
            thread_id=customer_thread.id,
            user_id="customer-1",
            role="customer",
            operation_type="cart_fill",
            preview={"items": []},
            action={"items": []},
            items=[],
        )
    )

    with TestClient(app) as client:
        install(role="customer", user_id="customer-1")
        r1 = client.post(
            f"/v1/operations/{seller_op.id}/approve",
            headers={"Authorization": "Bearer customer-token"},
        )
        install(role="seller", user_id="seller-1")
        r2 = client.post(
            f"/v1/operations/{customer_op.id}/approve",
            headers={"Authorization": "Bearer seller-token"},
        )

    assert r1.status_code == 404
    assert r2.status_code == 404


def test_explicit_add_supports_quantity_of_object_id_phrasing() -> None:
    product_id = "6b2e5248c9f56ecb2038234c"
    interpretation = interpret_shopping_request_rules(f"add 2 of {product_id} to my cart")

    assert interpretation.kind.value == "cart_proposal"
    assert interpretation.constraints.explicit_product_id == product_id
    assert interpretation.constraints.explicit_product_search is None
    assert interpretation.constraints.quantity_per_item == 2
