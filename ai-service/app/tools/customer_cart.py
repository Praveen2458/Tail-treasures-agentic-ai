from decimal import Decimal, InvalidOperation
from typing import Any, Optional

from app.backend_client import BackendClient
from app.policies.validation import label_untrusted_text
from app.schemas.auth import CurrentUser
from app.schemas.shopping import CartItemSnapshot, CartSnapshot


class CustomerCartAccessError(PermissionError):
    pass


class CustomerCartReadTools:
    """Customer-scoped cart reads. It deliberately does not call /api/cart/validate."""

    def __init__(self, backend_client: BackendClient):
        self._backend_client = backend_client

    async def get_cart(self, token: str, user: CurrentUser) -> CartSnapshot:
        self._require_customer(user)
        payload = await self._backend_client.get_cart(token)
        raw_cart = payload.get("data", {})
        return self.sanitize_cart(raw_cart)

    @staticmethod
    def sanitize_cart(raw_cart: Any) -> CartSnapshot:
        if not isinstance(raw_cart, dict):
            return CartSnapshot(malformed_item_count=1)

        malformed_count = 0
        items = []
        raw_items = raw_cart.get("items")
        if not isinstance(raw_items, list):
            raw_items = []
            malformed_count += 1

        for raw_item in raw_items:
            item, malformed = CustomerCartReadTools._sanitize_item(raw_item)
            malformed_count += malformed
            items.append(item)

        total_fields = {}
        for field_name, raw_name in (
            ("subtotal", "subtotal"),
            ("tax", "tax"),
            ("shipping", "shipping"),
            ("total", "total"),
        ):
            value = _coerce_nonnegative_decimal(raw_cart.get(raw_name))
            if raw_cart.get(raw_name) is not None and value is None:
                malformed_count += 1
            total_fields[field_name] = value

        updated_at = raw_cart.get("updatedAt")
        return CartSnapshot(
            items=items,
            **total_fields,
            updated_at=updated_at if isinstance(updated_at, str) else None,
            malformed_item_count=malformed_count,
        )

    @staticmethod
    def _sanitize_item(raw_item: Any) -> tuple[CartItemSnapshot, int]:
        malformed = 0
        warnings = []
        if not isinstance(raw_item, dict):
            return (
                CartItemSnapshot(
                    name=label_untrusted_text("", source="backend_cart.item.name", max_length=120),
                    warnings=["malformed_cart_item"],
                ),
                1,
            )

        product_id = _extract_product_id(raw_item.get("product"))
        if product_id is None:
            malformed += 1
            warnings.append("missing_or_invalid_product_id")

        quantity = _coerce_nonnegative_int(raw_item.get("quantity"))
        if quantity is None or quantity == 0:
            malformed += 1
            warnings.append("missing_or_invalid_quantity")
            quantity = None

        unit_price = _coerce_nonnegative_decimal(raw_item.get("price"))
        if unit_price is None:
            malformed += 1
            warnings.append("missing_or_invalid_unit_price")

        raw_product = raw_item.get("product")
        product_name = None
        if isinstance(raw_product, dict) and isinstance(raw_product.get("name"), str):
            product_name = raw_product.get("name")
        elif isinstance(raw_item.get("name"), str):
            product_name = raw_item.get("name")
        name = label_untrusted_text(
            product_name or "",
            source="backend_cart.item.name",
            max_length=120,
        )

        return (
            CartItemSnapshot(
                product_id=product_id,
                quantity=quantity,
                unit_price=unit_price,
                name=name,
                warnings=warnings,
            ),
            malformed,
        )

    @staticmethod
    def _require_customer(user: CurrentUser) -> None:
        if user.role != "customer":
            raise CustomerCartAccessError("customer cart tools require a customer account")


def _extract_product_id(raw_product: Any) -> Optional[str]:
    value = None
    if isinstance(raw_product, str):
        value = raw_product
    elif isinstance(raw_product, dict):
        value = raw_product.get("_id") or raw_product.get("id")
    if isinstance(value, str) and len(value) == 24 and all(c in "0123456789abcdefABCDEF" for c in value):
        return value.lower()
    return None


def _coerce_nonnegative_int(value: Any) -> Optional[int]:
    if isinstance(value, bool):
        return None
    if type(value) is int and value >= 0:
        return value
    if isinstance(value, float) and value.is_integer() and value >= 0:
        return int(value)
    return None


def _coerce_nonnegative_decimal(value: Any) -> Optional[Decimal]:
    if value is None or isinstance(value, bool):
        return None
    try:
        decimal_value = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    if not decimal_value.is_finite() or decimal_value < 0:
        return None
    return decimal_value
