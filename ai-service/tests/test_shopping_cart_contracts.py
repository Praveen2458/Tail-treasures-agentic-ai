import json
from decimal import Decimal

import httpx
import pytest

from app.backend_client import BackendClient
from app.errors import BackendResponseError
from app.policies.actions import CartFillAction, CartMergeItemAction
from app.schemas.auth import CurrentUser
from app.tools.customer_cart import CustomerCartAccessError, CustomerCartReadTools
from app.tools.customer_products import CustomerProductAccessError, CustomerProductReadTools


def oid(number: int) -> str:
    return f"65f{number:021x}"


def customer(user_id=oid(50)):
    return CurrentUser(id=user_id, role="customer", isApproved=True)


def seller(user_id=oid(1)):
    return CurrentUser(id=user_id, role="seller", isApproved=True)


async def test_backend_client_reads_cart_with_bearer_token() -> None:
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["path"] = request.url.path
        captured["authorization"] = request.headers.get("authorization")
        return httpx.Response(200, json={"success": True, "data": {"items": []}})

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        backend = BackendClient("http://backend.test", client=client)
        payload = await backend.get_cart("cart-token")

    assert captured["path"] == "/api/cart"
    assert captured["authorization"] == "Bearer cart-token"
    assert payload["data"]["items"] == []


async def test_backend_client_adds_cart_item_with_exact_payload_once() -> None:
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["method"] = request.method
        captured["path"] = request.url.path
        captured["authorization"] = request.headers.get("authorization")
        captured["json"] = json.loads(request.content.decode())
        return httpx.Response(200, json={"success": True, "data": {"items": []}})

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        backend = BackendClient("http://backend.test", client=client)
        payload = await backend.add_cart_item(
            "cart-token",
            product_id=oid(200),
            quantity=2,
        )

    assert captured["method"] == "POST"
    assert captured["path"] == "/api/cart/items"
    assert captured["authorization"] == "Bearer cart-token"
    assert captured["json"] == {"productId": oid(200), "quantity": 2}
    assert payload["data"]["items"] == []


async def test_backend_client_cart_write_rejects_invalid_quantity_before_network() -> None:
    transport = httpx.MockTransport(lambda request: httpx.Response(500))
    async with httpx.AsyncClient(transport=transport) as client:
        backend = BackendClient("http://backend.test", client=client)
        for invalid in (0, -1, 101, 1.5, True):
            with pytest.raises(ValueError):
                await backend.add_cart_item("token", product_id=oid(200), quantity=invalid)


async def test_backend_client_rejects_malformed_cart_shapes() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json={"success": True, "data": []})
        return httpx.Response(200, json={"success": True, "data": None})

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        backend = BackendClient("http://backend.test", client=client)
        with pytest.raises(BackendResponseError):
            await backend.get_cart("token")
        with pytest.raises(BackendResponseError):
            await backend.add_cart_item("token", product_id=oid(200), quantity=1)


def test_backend_client_does_not_expose_cart_clear_remove_or_order_placement_methods() -> None:
    forbidden = [
        name
        for name in dir(BackendClient)
        if any(keyword in name for keyword in ("clear", "remove_cart", "checkout", "place_order"))
    ]

    assert forbidden == []


def test_cart_action_schema_rejects_duplicate_products_and_inconsistent_targets() -> None:
    item = {
        "type": "cart_merge_item",
        "product_id": oid(200),
        "delta_quantity": 1,
        "target_quantity": 2,
        "expected_unit_price": "10.00",
    }
    with pytest.raises(ValueError):
        CartFillAction(type="cart_fill", items=[item, item])
    with pytest.raises(ValueError):
        CartMergeItemAction.model_validate({**item, "target_quantity": 1, "delta_quantity": 2})
    with pytest.raises(ValueError):
        CartMergeItemAction.model_validate({**item, "unexpected": True})


def test_cart_sanitizer_extracts_populated_product_rows_and_totals() -> None:
    product_id = oid(200)
    cart = CustomerCartReadTools.sanitize_cart(
        {
            "items": [
                {
                    "product": {"_id": product_id, "name": "Safe food"},
                    "quantity": 2,
                    "price": 125.5,
                }
            ],
            "subtotal": 251,
            "tax": 45.18,
            "shipping": 50,
            "total": 346.18,
            "updatedAt": "2026-01-01T00:00:00Z",
        }
    )

    assert cart.malformed_item_count == 0
    assert cart.items[0].product_id == product_id
    assert cart.items[0].quantity == 2
    assert cart.items[0].unit_price == Decimal("125.5")
    assert cart.items[0].name.content == "Safe food"
    assert cart.valid_items_for_product(product_id)[0].quantity == 2
    assert cart.subtotal == Decimal("251")


def test_cart_sanitizer_conservatively_marks_malformed_rows_invalid() -> None:
    product_id = oid(200)
    cart = CustomerCartReadTools.sanitize_cart(
        {
            "items": [
                {"product": {"_id": product_id, "name": "No quantity"}, "price": 10},
                {"product": {"_id": oid(201), "name": "Bad price"}, "quantity": 1, "price": "bad"},
                {"product": {"_id": product_id, "name": "Valid"}, "quantity": 1, "price": 10},
            ],
            "subtotal": "bad",
        }
    )

    assert cart.malformed_item_count >= 3
    valid = cart.valid_items_for_product(product_id)
    assert len(valid) == 1
    assert valid[0].quantity == 1


@pytest.mark.asyncio
async def test_customer_cart_and_catalog_tools_reject_seller_accounts() -> None:
    class UnusedBackend:
        async def get_cart(self, token):
            raise AssertionError("backend must not be called for a seller")

    cart_tools = CustomerCartReadTools(UnusedBackend())
    product_tools = CustomerProductReadTools(UnusedBackend())
    with pytest.raises(CustomerCartAccessError):
        await cart_tools.get_cart("token", seller())
    with pytest.raises(CustomerProductAccessError):
        await product_tools.list_catalog_products("token", seller())


@pytest.mark.asyncio
async def test_customer_cart_tool_uses_only_authenticated_backend_cart_payload() -> None:
    class CartBackend:
        def __init__(self):
            self.tokens = []

        async def get_cart(self, token):
            self.tokens.append(token)
            return {"success": True, "data": {"items": []}}

    backend = CartBackend()
    tools = CustomerCartReadTools(backend)
    snapshot = await tools.get_cart("customer-token", customer())

    assert backend.tokens == ["customer-token"]
    assert snapshot.items == []
