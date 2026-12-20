from decimal import Decimal, InvalidOperation
from typing import Any, List, Optional

from app.backend_client import BackendClient
from app.policies.validation import label_untrusted_text, round_money
from app.schemas.auth import CurrentUser
from app.schemas.shopping import (
    CustomerOrderItemSummary,
    CustomerOrderListSnapshot,
    CustomerOrderSummary,
    OrderStatusFilter,
)


class CustomerOrderAccessError(PermissionError):
    pass


class CustomerOrderInputError(ValueError):
    pass


class CustomerOrderReadTools:
    """Customer-scoped read-only order status tools.

    Strips PII (shipping addresses, phone numbers, emails, transaction IDs, and
    seller contact info) and enforces customer ownership on single-order reads.
    No cancel, modify, or place-order tools exist.
    """

    def __init__(self, backend_client: BackendClient) -> None:
        self._backend_client = backend_client

    async def list_my_orders(
        self,
        token: str,
        user: CurrentUser,
        *,
        limit: int = 10,
        status: Optional[OrderStatusFilter] = None,
    ) -> CustomerOrderListSnapshot:
        self._require_customer(user)
        safe_limit = max(1, min(int(limit), 20))
        payload = await self._backend_client.list_my_orders(
            token,
            page=1,
            limit=safe_limit,
            status=status,
        )
        raw_orders = payload.get("data", [])
        orders: List[CustomerOrderSummary] = []
        malformed = 0

        for raw_order in raw_orders:
            summary = self._sanitize_order(raw_order, expected_customer_id=user.id)
            if summary is None:
                malformed += 1
                continue
            orders.append(summary)

        pagination = payload.get("pagination")
        total_orders = len(orders)
        if isinstance(pagination, dict) and type(pagination.get("totalOrders")) is int:
            total_orders = max(pagination["totalOrders"], len(orders))

        return CustomerOrderListSnapshot(
            orders=orders,
            total_orders=total_orders,
            malformed_order_count=malformed,
        )

    async def get_my_order_details(
        self,
        token: str,
        user: CurrentUser,
        order_id: str,
    ) -> Optional[CustomerOrderSummary]:
        self._require_customer(user)
        cleaned = _normalize_object_id(order_id)
        if cleaned is None:
            raise CustomerOrderInputError("order id must be a valid 24-character hex identifier")

        raw_order = await self._backend_client.get_order(token, cleaned)
        if raw_order is None:
            return None
        return self._sanitize_order(raw_order, expected_customer_id=user.id, require_owner_match=True)

    @staticmethod
    def _sanitize_order(
        raw_order: Any,
        *,
        expected_customer_id: str,
        require_owner_match: bool = False,
    ) -> Optional[CustomerOrderSummary]:
        if not isinstance(raw_order, dict):
            return None

        order_id = _extract_id(raw_order.get("_id") or raw_order.get("id"))
        if order_id is None:
            return None

        owner_id = _extract_id(raw_order.get("customer"))
        if owner_id is not None and owner_id != expected_customer_id.lower():
            return None
        if require_owner_match and owner_id is None:
            return None

        items: List[CustomerOrderItemSummary] = []
        raw_items = raw_order.get("items")
        if isinstance(raw_items, list):
            for raw_item in raw_items[:20]:
                item = _sanitize_order_item(raw_item)
                if item is not None:
                    items.append(item)

        order_number = raw_order.get("orderNumber")
        if not isinstance(order_number, str) or not order_number.strip():
            order_number = None
        else:
            order_number = order_number.strip()[:64]

        status = raw_order.get("status")
        status_text = status.strip().lower()[:32] if isinstance(status, str) and status.strip() else "unknown"

        payment_status = raw_order.get("paymentStatus")
        payment_text = (
            payment_status.strip().lower()[:32]
            if isinstance(payment_status, str) and payment_status.strip()
            else None
        )

        created_at = raw_order.get("createdAt")
        created_text = created_at.strip()[:40] if isinstance(created_at, str) and created_at.strip() else None

        return CustomerOrderSummary(
            id=order_id,
            order_number=order_number,
            status=status_text,
            payment_status=payment_text,
            total=_coerce_nonnegative_money(raw_order.get("total")),
            item_count=len(items),
            items=items,
            created_at=created_text,
        )

    @staticmethod
    def _require_customer(user: CurrentUser) -> None:
        if user.role != "customer":
            raise CustomerOrderAccessError("customer order tools require a customer account")


def _sanitize_order_item(raw_item: Any) -> Optional[CustomerOrderItemSummary]:
    if not isinstance(raw_item, dict):
        return None
    raw_product = raw_item.get("product")
    raw_name = raw_item.get("name")
    if not isinstance(raw_name, str) or not raw_name.strip():
        if isinstance(raw_product, dict) and isinstance(raw_product.get("name"), str):
            raw_name = raw_product.get("name")
        else:
            raw_name = "Unknown product"

    quantity = raw_item.get("quantity")
    if type(quantity) is not int or quantity < 1:
        return None

    return CustomerOrderItemSummary(
        name=label_untrusted_text(raw_name, source="backend_order.item.name", max_length=120),
        quantity=quantity,
        unit_price=_coerce_nonnegative_money(raw_item.get("price")),
    )


def _normalize_object_id(value: Any) -> Optional[str]:
    if not isinstance(value, str):
        return None
    cleaned = value.strip().lower()
    if len(cleaned) != 24 or any(c not in "0123456789abcdef" for c in cleaned):
        return None
    return cleaned


def _extract_id(value: Any) -> Optional[str]:
    if isinstance(value, str):
        return _normalize_object_id(value)
    if isinstance(value, dict):
        return _normalize_object_id(value.get("_id") or value.get("id"))
    return None


def _coerce_nonnegative_money(value: Any) -> Optional[Decimal]:
    if value is None or isinstance(value, bool):
        return None
    try:
        dec = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    if not dec.is_finite() or dec < 0:
        return None
    return round_money(dec)
