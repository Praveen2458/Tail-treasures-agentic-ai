import json
import httpx
import pytest

from app.backend_client import BackendClient
from app.errors import BackendResponseError


async def test_backend_client_lists_products_with_bearer_token_and_query_params() -> None:
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["authorization"] = request.headers.get("authorization")
        captured["params"] = dict(request.url.params)
        return httpx.Response(
            200,
            json={
                "success": True,
                "data": [],
                "pagination": {"totalProducts": 0},
            },
        )

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        backend = BackendClient("http://backend.test", client=client)
        payload = await backend.list_products(
            "product-token",
            {"seller": "seller-1", "page": 2, "limit": 25, "sort": "_id"},
        )

    assert captured["url"].startswith("http://backend.test/api/products")
    assert captured["authorization"] == "Bearer product-token"
    assert captured["params"] == {
        "seller": "seller-1",
        "page": "2",
        "limit": "25",
        "sort": "_id",
    }
    assert payload["success"] is True
    assert payload["data"] == []


async def test_backend_client_get_product_returns_none_for_not_found() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/products/65f000000000000000000001"
        assert len(request.url.params.get("_agent_cache_bust", "")) == 32
        assert request.headers.get("authorization") == "Bearer product-token"
        return httpx.Response(404, json={"success": False, "message": "Product not found"})

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        backend = BackendClient("http://backend.test", client=client)
        assert await backend.get_product("product-token", "65f000000000000000000001") is None


async def test_backend_client_rejects_malformed_product_list_shape() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"success": True, "data": {"not": "a-list"}})

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        backend = BackendClient("http://backend.test", client=client)
        with pytest.raises(BackendResponseError):
            await backend.list_products("product-token", {})


async def test_backend_client_rejects_malformed_product_detail_shape() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"success": True, "data": []})

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        backend = BackendClient("http://backend.test", client=client)
        with pytest.raises(BackendResponseError):
            await backend.get_product("product-token", "65f000000000000000000001")


async def test_backend_client_updates_only_allowlisted_product_fields_with_bearer_token() -> None:
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["method"] = request.method
        captured["path"] = request.url.path
        captured["authorization"] = request.headers.get("authorization")
        captured["json"] = json.loads(request.content.decode())
        return httpx.Response(200, json={"success": True, "data": {"_id": "65f000000000000000000001"}})

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        backend = BackendClient("http://backend.test", client=client)
        payload = await backend.update_product_fields(
            "write-token",
            "65f000000000000000000001",
            {"price": 499.5},
        )

    assert captured["method"] == "PUT"
    assert captured["path"] == "/api/products/65f000000000000000000001"
    assert captured["authorization"] == "Bearer write-token"
    assert captured["json"] == {"price": 499.5}
    assert payload["data"]["_id"] == "65f000000000000000000001"


async def test_backend_client_updates_stock_through_dedicated_patch_route() -> None:
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["method"] = request.method
        captured["path"] = request.url.path
        captured["authorization"] = request.headers.get("authorization")
        captured["json"] = json.loads(request.content.decode())
        return httpx.Response(200, json={"success": True, "data": {"_id": "65f000000000000000000001", "stock": 12}})

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        backend = BackendClient("http://backend.test", client=client)
        payload = await backend.update_product_stock(
            "write-token",
            "65f000000000000000000001",
            12,
        )

    assert captured["method"] == "PATCH"
    assert captured["path"] == "/api/products/65f000000000000000000001/stock"
    assert captured["authorization"] == "Bearer write-token"
    assert captured["json"] == {"stock": 12}
    assert payload["data"]["stock"] == 12


async def test_backend_client_create_product_uses_exact_json_allowlist() -> None:
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["method"] = request.method
        captured["path"] = request.url.path
        captured["json"] = json.loads(request.content.decode())
        return httpx.Response(201, json={"success": True, "data": {"_id": "65f000000000000000000099"}})

    payload = {
        "name": "Catnip Mouse",
        "description": "A catnip mouse toy for cats.",
        "category": "toys",
        "petType": "cat",
        "price": 199.5,
        "stock": 20,
    }
    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        backend = BackendClient("http://backend.test", client=client)
        result = await backend.create_product("write-token", payload)

    assert captured["method"] == "POST"
    assert captured["path"] == "/api/products"
    assert captured["json"] == payload
    assert result["data"]["_id"] == "65f000000000000000000099"


async def test_backend_client_write_payloads_reject_non_allowlisted_fields() -> None:
    transport = httpx.MockTransport(lambda request: httpx.Response(500))
    async with httpx.AsyncClient(transport=transport) as client:
        backend = BackendClient("http://backend.test", client=client)
        with pytest.raises(ValueError):
            await backend.update_product_fields("token", "65f000000000000000000001", {"name": "not allowed"})
        with pytest.raises(ValueError):
            await backend.create_product("token", {"name": "missing required fields"})
        with pytest.raises(ValueError):
            await backend.update_product_stock("token", "65f000000000000000000001", -1)
        with pytest.raises(ValueError):
            await backend.update_product_stock("token", "65f000000000000000000001", 1.5)


def test_backend_write_client_does_not_expose_product_delete_or_visibility_methods() -> None:
    write_method_names = [
        name for name in dir(BackendClient)
        if any(keyword in name for keyword in ("delete", "visibility", "publish"))
    ]

    assert write_method_names == []
