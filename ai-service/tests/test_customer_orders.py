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
from app.seller_workflow import SellerCopilotWorkflow
from app.shopping_interpreter import interpret_shopping_request_rules
from app.storage import SQLiteStorage
from app.tools.customer_orders import (
    CustomerOrderAccessError,
    CustomerOrderInputError,
    CustomerOrderReadTools,
)

ORDER_A_ID = "6b2e5248c9f56ecb20389001"
ORDER_B_ID = "6b2e5248c9f56ecb20389002"
CUSTOMER_A_ID = "6b2e5248c9f56ecb20382334"
CUSTOMER_B_ID = "6b2e5248c9f56ecb20382399"


def _sample_order(order_id: str, customer_id: str, *, status: str = "shipped", order_number: str = "TT-1001"):
    return {
        "_id": order_id,
        "orderNumber": order_number,
        "customer": {"_id": customer_id, "name": "Alice", "email": "alice@secret.test", "phoneNumber": "9999999999"},
        "status": status,
        "paymentStatus": "paid",
        "transactionId": "TXN-SECRET-12345",
        "shippingAddress": {
            "fullName": "Alice Secret",
            "phone": "9999999999",
            "street": "123 Private Lane",
            "city": "Hyderabad",
        },
        "total": 899.5,
        "createdAt": "2026-12-18T10:00:00.000Z",
        "items": [
            {
                "product": {"_id": "6b2e5248c9f56ecb2038234c", "name": "Cat Chicken Free Food"},
                "seller": {"_id": "6b2e5248c9f56ecb2038232b", "email": "seller@secret.test"},
                "name": "Cat Chicken Free Food",
                "price": 449.75,
                "quantity": 2,
            }
        ],
    }


def _make_client(handler):
    transport = httpx.MockTransport(handler)
    async_client = httpx.AsyncClient(transport=transport)
    return async_client, BackendClient("http://backend.local", client=async_client)


async def test_customer_orders_tool_strips_pii_and_scopes_to_owner() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/orders/my-orders":
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "data": [
                        _sample_order(ORDER_A_ID, CUSTOMER_A_ID),
                        _sample_order(ORDER_B_ID, CUSTOMER_B_ID, order_number="TT-OTHER"),
                    ],
                    "pagination": {"totalOrders": 2},
                },
            )
        if request.url.path == f"/api/orders/{ORDER_B_ID}":
            return httpx.Response(200, json={"success": True, "data": _sample_order(ORDER_B_ID, CUSTOMER_B_ID)})
        if request.url.path == f"/api/orders/{ORDER_A_ID}":
            return httpx.Response(200, json={"success": True, "data": _sample_order(ORDER_A_ID, CUSTOMER_A_ID)})
        return httpx.Response(404, json={"success": False})

    async_client, backend = _make_client(handler)
    try:
        tools = CustomerOrderReadTools(backend)
        customer_a = CurrentUser(id=CUSTOMER_A_ID, role="customer", isApproved=True)

        snapshot = await tools.list_my_orders("token-a", customer_a)
        assert len(snapshot.orders) == 1
        assert snapshot.orders[0].order_number == "TT-1001"
        assert snapshot.malformed_order_count == 1
        dumped = snapshot.model_dump_json()
        for secret in ("alice@secret.test", "9999999999", "123 Private Lane", "TXN-SECRET-12345", "seller@secret.test"):
            assert secret not in dumped

        # Cross-customer single order read is blocked even if backend returns 200
        other = await tools.get_my_order_details("token-a", customer_a, ORDER_B_ID)
        assert other is None

        own = await tools.get_my_order_details("token-a", customer_a, ORDER_A_ID)
        assert own is not None and own.id == ORDER_A_ID
    finally:
        await async_client.aclose()


async def test_customer_orders_tool_rejects_non_customer_and_invalid_id() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"Backend should not be called: {request.url}")

    async_client, backend = _make_client(handler)
    try:
        tools = CustomerOrderReadTools(backend)
        seller = CurrentUser(id="seller-1", role="seller", isApproved=True)
        customer = CurrentUser(id=CUSTOMER_A_ID, role="customer", isApproved=True)

        with pytest.raises(CustomerOrderAccessError):
            await tools.list_my_orders("token", seller)

        with pytest.raises(CustomerOrderInputError):
            await tools.get_my_order_details("token", customer, "../admin/all")
    finally:
        await async_client.aclose()


def test_order_help_chat_flow_and_cancel_refusal(tmp_path) -> None:
    store = SQLiteStorage(str(tmp_path / "orders-chat.sqlite3"))
    asyncio.run(store.initialize())

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/orders/my-orders":
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "data": [_sample_order(ORDER_A_ID, CUSTOMER_A_ID, status="shipped")],
                    "pagination": {"totalOrders": 1},
                },
            )
        return httpx.Response(404, json={"success": False})

    async_client, backend = _make_client(handler)

    async def override_identity() -> CurrentUser:
        return CurrentUser(id=CUSTOMER_A_ID, role="customer", isApproved=True)

    app.dependency_overrides[get_current_identity] = override_identity
    app.dependency_overrides[get_storage] = lambda: store
    app.dependency_overrides[get_llm_provider] = lambda: FakeLLMProvider()
    app.dependency_overrides[get_backend_client] = lambda: backend
    try:
        with TestClient(app) as client:
            r1 = client.post(
                "/v1/chat/stream",
                json={"message": "Where is my order?"},
                headers={"Authorization": "Bearer customer-token"},
            )
            r2 = client.post(
                "/v1/chat/stream",
                json={"message": "cancel my order"},
                headers={"Authorization": "Bearer customer-token"},
            )
            r3 = client.post(
                "/v1/chat/stream",
                json={"message": "isnt the status for TT-1001 shipped?"},
                headers={"Authorization": "Bearer customer-token"},
            )
    finally:
        app.dependency_overrides.clear()
        asyncio.run(async_client.aclose())

    events1 = [json.loads(line) for line in r1.text.splitlines() if line.strip()]
    text1 = "".join(e.get("content", "") for e in events1 if e.get("type") == "token")
    assert "TT-1001" in text1
    assert "shipped" in text1
    assert "123 Private Lane" not in text1
    assert "TXN-SECRET-12345" not in text1

    events2 = [json.loads(line) for line in r2.text.splitlines() if line.strip()]
    text2 = "".join(e.get("content", "") for e in events2 if e.get("type") == "token")
    assert "cannot cancel" in text2.lower()
    assert all(e.get("type") != "approval_required" for e in events2)
    assert r3.status_code == 200


def test_order_interpreter_supports_order_number_and_seller_has_order_tools() -> None:
    q = interpret_shopping_request_rules("show my shipped orders")
    assert q.kind.value == "view_orders"
    assert q.order_status == "shipped"

    d = interpret_shopping_request_rules(f"check order {ORDER_A_ID}")
    assert d.kind.value == "view_orders"
    assert d.order_id == ORDER_A_ID

    n = interpret_shopping_request_rules("isnt the status for ORD-1798285857074-WWPFJQ2TA is processing?")
    assert n.kind.value == "view_orders"
    assert n.order_number == "ORD-1798285857074-WWPFJQ2TA"
    assert n.order_status is None

    seller_wf = SellerCopilotWorkflow(
        backend_client=BackendClient("http://backend.local"),
        llm_provider=FakeLLMProvider(),
        settings=Settings(),
    )
    assert hasattr(seller_wf, "_seller_order_tools")
