from typing import Any, Dict, Optional
from uuid import uuid4

import httpx
from pydantic import ValidationError

from app.errors import (
    BackendAuthenticationError,
    BackendResponseError,
    BackendUnavailableError,
    BackendWriteError,
)
from app.schemas.auth import CurrentUser


class BackendClient:
    """Small async wrapper for user-scoped calls to the existing Express backend."""

    def __init__(
        self,
        base_url: str,
        timeout_seconds: float = 10.0,
        client: Optional[httpx.AsyncClient] = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout_seconds = timeout_seconds
        self._client = client

    async def _get(
        self,
        path: str,
        headers: Dict[str, str],
        params: Optional[Dict[str, Any]] = None,
    ) -> httpx.Response:
        url = f"{self.base_url}{path}"
        if self._client is not None:
            return await self._client.get(url, headers=headers, params=params)

        async with httpx.AsyncClient(timeout=self.timeout_seconds) as client:
            return await client.get(url, headers=headers, params=params)

    @staticmethod
    def _bearer_headers(token: str) -> Dict[str, str]:
        if not token:
            raise BackendAuthenticationError("Missing bearer token")
        return {
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
        }

    async def _get_json(
        self,
        path: str,
        *,
        token: str,
        params: Optional[Dict[str, Any]] = None,
        allow_not_found: bool = False,
    ) -> Optional[Dict[str, Any]]:
        try:
            response = await self._get(
                path,
                headers=self._bearer_headers(token),
                params=params,
            )
        except httpx.TimeoutException as exc:
            raise BackendUnavailableError("Backend read request timed out") from exc
        except httpx.RequestError as exc:
            raise BackendUnavailableError("Could not reach the backend") from exc

        if response.status_code in (401, 403):
            raise BackendAuthenticationError()
        if response.status_code == 429:
            raise BackendUnavailableError(
                "Backend rate limit reached. Please wait a moment and try again."
            )
        if response.status_code == 404 and allow_not_found:
            return None
        if response.status_code >= 500:
            raise BackendUnavailableError("Backend returned a server error")
        if response.status_code != 200:
            raise BackendResponseError(f"Backend returned unexpected read status {response.status_code}")
        return self._parse_json(response)

    async def get_current_user(self, token: str) -> CurrentUser:
        if not token:
            raise BackendAuthenticationError("Missing bearer token")

        headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
        }

        try:
            response = await self._get("/api/auth/current", headers=headers)
        except httpx.TimeoutException as exc:
            raise BackendUnavailableError("Backend authentication request timed out") from exc
        except httpx.RequestError as exc:
            raise BackendUnavailableError("Could not reach the backend") from exc

        if response.status_code in (401, 403):
            raise BackendAuthenticationError()
        if response.status_code == 429:
            raise BackendUnavailableError(
                "Backend rate limit reached. Please wait a moment and try again."
            )
        if response.status_code >= 500:
            raise BackendUnavailableError("Backend returned a server error")
        if response.status_code != 200:
            raise BackendResponseError(
                f"Backend returned unexpected authentication status {response.status_code}"
            )

        payload = self._parse_json(response)
        user_payload: Any = payload.get("user") if isinstance(payload, dict) else None
        if not isinstance(user_payload, dict):
            raise BackendResponseError("Backend identity response did not contain a user object")

        try:
            return CurrentUser.model_validate(user_payload)
        except ValidationError as exc:
            raise BackendResponseError("Backend identity response had an invalid user shape") from exc

    async def list_products(self, token: str, params: Dict[str, Any]) -> Dict[str, Any]:
        payload = await self._get_json("/api/products", token=token, params=params)
        if payload is None or not isinstance(payload.get("data"), list):
            raise BackendResponseError("Backend product list response had an invalid shape")
        return payload

    async def get_product(self, token: str, product_id: str) -> Optional[Dict[str, Any]]:
        payload = await self._get_json(
            f"/api/products/{product_id}",
            token=token,
            params={"_agent_cache_bust": uuid4().hex},
            allow_not_found=True,
        )
        if payload is None:
            return None
        product = payload.get("data")
        if not isinstance(product, dict):
            raise BackendResponseError("Backend product detail response had an invalid shape")
        return product

    async def _send_json(
        self,
        method: str,
        path: str,
        *,
        token: str,
        payload: Dict[str, Any],
    ) -> httpx.Response:
        url = f"{self.base_url}{path}"
        headers = {
            **self._bearer_headers(token),
            "Content-Type": "application/json",
        }
        try:
            if self._client is not None:
                return await self._client.request(method, url, headers=headers, json=payload)
            async with httpx.AsyncClient(timeout=self.timeout_seconds) as client:
                return await client.request(method, url, headers=headers, json=payload)
        except httpx.TimeoutException as exc:
            raise BackendUnavailableError("Backend write request timed out") from exc
        except httpx.RequestError as exc:
            raise BackendUnavailableError("Could not reach the backend") from exc

    async def _write_json(
        self,
        method: str,
        path: str,
        *,
        token: str,
        payload: Dict[str, Any],
        expected_status: int,
        operation_name: str,
    ) -> Dict[str, Any]:
        response = await self._send_json(method, path, token=token, payload=payload)
        if response.status_code in (401, 403):
            raise BackendAuthenticationError()
        if response.status_code == 429:
            raise BackendUnavailableError(
                "Backend rate limit reached. Please wait a moment and try again."
            )
        if response.status_code >= 500:
            raise BackendUnavailableError("Backend returned a server error during write")
        if response.status_code != expected_status:
            raise BackendWriteError(
                f"Backend rejected {operation_name} with status {response.status_code}"
            )

        parsed = self._parse_json(response)
        if not isinstance(parsed.get("data"), dict):
            raise BackendResponseError(f"Backend {operation_name} response had an invalid shape")
        return parsed

    async def update_product_stock(
        self,
        token: str,
        product_id: str,
        stock: int,
    ) -> Dict[str, Any]:
        """Set exact stock through the backend's narrow dedicated stock route."""

        if type(stock) is not int or stock < 0 or stock > 1_000_000:
            raise ValueError("stock must be an integer between 0 and 1000000")
        return await self._write_json(
            "PATCH",
            f"/api/products/{product_id}/stock",
            token=token,
            payload={"stock": stock},
            expected_status=200,
            operation_name="stock update",
        )

    async def update_product_fields(
        self,
        token: str,
        product_id: str,
        fields: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Update a strict subset of seller catalog fields through the verified JSON route."""

        allowed_fields = {"stock", "price", "salePrice", "onSale"}
        if not fields or any(field not in allowed_fields for field in fields):
            raise ValueError("product update fields must be limited to stock, price, salePrice, or onSale")
        return await self._write_json(
            "PUT",
            f"/api/products/{product_id}",
            token=token,
            payload=dict(fields),
            expected_status=200,
            operation_name="product update",
        )

    async def create_product(
        self,
        token: str,
        payload: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Create a schema-validated product without images through the verified JSON route."""

        allowed_fields = {"name", "description", "category", "petType", "price", "stock"}
        if set(payload) != allowed_fields:
            raise ValueError("product creation payload must contain exactly the v1 allowlisted fields")
        return await self._write_json(
            "POST",
            "/api/products",
            token=token,
            payload=dict(payload),
            expected_status=201,
            operation_name="product creation",
        )

    async def get_cart(self, token: str) -> Dict[str, Any]:
        """Read the authenticated user's cart without using the mutating validate route."""

        payload = await self._get_json("/api/cart", token=token)
        if payload is None or not isinstance(payload.get("data"), dict):
            raise BackendResponseError("Backend cart response had an invalid shape")
        return payload

    async def add_cart_item(
        self,
        token: str,
        *,
        product_id: str,
        quantity: int,
    ) -> Dict[str, Any]:
        """Add one approved quantity delta exactly once through the backend cart route."""

        if type(quantity) is not int or quantity < 1 or quantity > 100:
            raise ValueError("cart item quantity must be an integer between 1 and 100")
        return await self._write_json(
            "POST",
            "/api/cart/items",
            token=token,
            payload={"productId": product_id, "quantity": quantity},
            expected_status=200,
            operation_name="cart item addition",
        )

    async def list_my_orders(
        self,
        token: str,
        *,
        page: int = 1,
        limit: int = 10,
        status: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Read the authenticated customer's own orders."""

        params: Dict[str, Any] = {
            "page": page,
            "limit": limit,
            "_agent_cache_bust": uuid4().hex,
        }
        if status:
            params["status"] = status
        payload = await self._get_json("/api/orders/my-orders", token=token, params=params)
        if payload is None or not isinstance(payload.get("data"), list):
            raise BackendResponseError("Backend order list response had an invalid shape")
        return payload

    async def list_seller_orders(
        self,
        token: str,
        *,
        page: int = 1,
        limit: int = 50,
        status: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Read orders containing products belonging to the authenticated seller."""

        params: Dict[str, Any] = {
            "page": page,
            "limit": limit,
            "_agent_cache_bust": uuid4().hex,
        }
        if status:
            params["status"] = status
        payload = await self._get_json("/api/orders/seller/my-orders", token=token, params=params)
        if payload is None or not isinstance(payload.get("data"), list):
            raise BackendResponseError("Backend seller order list response had an invalid shape")
        return payload

    async def update_order_status(
        self,
        token: str,
        order_id: str,
        status: str,
    ) -> Dict[str, Any]:
        """Update an order status through the verified seller/admin status route."""

        allowed_statuses = {"pending", "processing", "shipped", "delivered", "cancelled"}
        if status not in allowed_statuses:
            raise ValueError(f"order status must be one of {sorted(allowed_statuses)}")
        return await self._write_json(
            "PATCH",
            f"/api/orders/{order_id}/status",
            token=token,
            payload={"status": status},
            expected_status=200,
            operation_name="order status update",
        )

    async def get_order(self, token: str, order_id: str) -> Optional[Dict[str, Any]]:
        """Read a single order by id; callers must verify ownership."""

        payload = await self._get_json(
            f"/api/orders/{order_id}",
            token=token,
            params={"_agent_cache_bust": uuid4().hex},
            allow_not_found=True,
        )
        if payload is None:
            return None
        order = payload.get("data")
        if not isinstance(order, dict):
            raise BackendResponseError("Backend order detail response had an invalid shape")
        return order

    @staticmethod
    def _parse_json(response: httpx.Response) -> Dict[str, Any]:
        try:
            payload = response.json()
        except ValueError as exc:
            raise BackendResponseError("Backend returned a non-JSON response") from exc

        if not isinstance(payload, dict):
            raise BackendResponseError("Backend response was not a JSON object")
        return payload
