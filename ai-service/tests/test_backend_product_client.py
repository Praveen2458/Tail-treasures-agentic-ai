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
