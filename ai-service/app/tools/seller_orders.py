from decimal import Decimal, InvalidOperation
from typing import Any, List, Optional

from pydantic import BaseModel, ConfigDict, Field

from app.backend_client import BackendClient
from app.policies.validation import UntrustedText, label_untrusted_text, round_money
from app.schemas.auth import CurrentUser


class SellerOrderAccessError(PermissionError):
    pass


class SellerOrderInputError(ValueError):
    pass


class SellerOrderItemSummary(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: UntrustedText
    quantity: int = Field(ge=1)
    unit_price: Optional[Decimal] = None


class SellerOrderSummary(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    order_number: Optional[str] = None
    status: str
    payment_status: Optional[str] = None
    seller_subtotal: Optional[Decimal] = None
    total: Optional[Decimal] = None
    item_count: int = Field(ge=0)
    items: List[SellerOrderItemSummary] = Field(default_factory=list)
    created_at: Optional[str] = None

    @property
    def is_active(self) -> bool:
        return self.status not in {"delivered", "cancelled"}


class SellerOrderListSnapshot(BaseModel):
    model_config = ConfigDict(extra="forbid")

    orders: List[SellerOrderSummary]
    total_orders: int = Field(ge=0)
    malformed_order_count: int = Field(default=0, ge=0)


_ALLOWED_STATUS_TRANSITIONS = {
    "pending": ["processing", "shipped", "delivered", "cancelled"],
    "processing": ["shipped", "delivered", "cancelled"],
    "shipped": ["delivered", "cancelled"],
    "delivered": [],
    "cancelled": [],
}


def allowed_next_order_statuses(current_status: str) -> List[str]:
    return list(_ALLOWED_STATUS_TRANSITIONS.get((current_status or "").lower(), []))


class SellerOrderReadTools:
    """Approved-seller-scoped order tools.

    Strips customer PII (email, phone, shipping address, transaction IDs) and
    restricts every order and item list strictly to the authenticated seller.
    """

    def __init__(self, backend_client: BackendClient) -> None:
        self._backend_client = backend_client

    async def list_seller_orders(
        self,
        token: str,
        user: CurrentUser,
        *,
        limit: int = 50,
        status: Optional[str] = None,
        active_only: bool = False,
    ) -> SellerOrderListSnapshot:
        self._require_approved_seller(user)
        safe_limit = max(1, min(int(limit), 100))
        payload = await self._backend_client.list_seller_orders(
            token,
            page=1,
            limit=safe_limit,
            status=status,
        )
        raw_orders = payload.get("data", [])
        orders: List[SellerOrderSummary] = []
        malformed = 0

        for raw_order in raw_orders:
            summary = self._sanitize_order(raw_order, expected_seller_id=user.id)
            if summary is None:
                malformed += 1
                continue
            if active_only and not summary.is_active:
                continue
            orders.append(summary)

        pagination = payload.get("pagination")
        total_orders = len(orders)
        if not active_only and isinstance(pagination, dict) and type(pagination.get("totalOrders")) is int:
            total_orders = max(pagination["totalOrders"], len(orders))

        return SellerOrderListSnapshot(
            orders=orders,
            total_orders=total_orders,
            malformed_order_count=malformed,
        )

    async def get_seller_order_details(
        self,
        token: str,
        user: CurrentUser,
        order_id: str,
    ) -> Optional[SellerOrderSummary]:
        self._require_approved_seller(user)
        cleaned = _normalize_object_id(order_id)
        if cleaned is None:
            raise SellerOrderInputError("order id must be a valid 24-character hex identifier")
        raw_order = await self._backend_client.get_order(token, cleaned)
        if raw_order is None:
            return None
        return self._sanitize_order(raw_order, expected_seller_id=user.id, require_seller_match=True)

    async def find_seller_order_by_ref(
        self,
        token: str,
        user: CurrentUser,
        order_ref: str,
    ) -> Optional[SellerOrderSummary]:
        """Resolve either a 24-hex ObjectId or an ORD-... order number inside seller scope."""
        self._require_approved_seller(user)
        cleaned = order_ref.strip()
        oid = _normalize_object_id(cleaned)
        if oid is not None:
            return await self.get_seller_order_details(token, user, oid)
        snapshot = await self.list_seller_orders(token, user, limit=100)
        needle = cleaned.upper()
        for order in snapshot.orders:
            if order.order_number and order.order_number.upper() == needle:
                return order
        for order in snapshot.orders:
            if order.id.upper().endswith(needle):
                return order
        return None

    @staticmethod
    def _sanitize_order(
        raw_order: Any,
        *,
        expected_seller_id: str,
        require_seller_match: bool = True,
    ) -> Optional[SellerOrderSummary]:
        if not isinstance(raw_order, dict):
            return None
        order_id = _extract_id(raw_order.get("_id") or raw_order.get("id"))
        if order_id is None:
            return None

        raw_items = raw_order.get("items")
        if not isinstance(raw_items, list):
            return None

        seller_items: List[SellerOrderItemSummary] = []
        seller_subtotal = Decimal("0")
        has_price = False
        expected_lower = expected_seller_id.lower()

        for raw_item in raw_items[:50]:
            if not isinstance(raw_item, dict):
                continue
            item_seller = _extract_id(raw_item.get("seller"))
            if require_seller_match and item_seller != expected_lower:
                continue
            item = _sanitize_item(raw_item)
            if item is None:
                continue
            seller_items.append(item)
            if item.unit_price is not None:
                has_price = True
                seller_subtotal += item.unit_price * item.quantity

        if require_seller_match and not seller_items:
            return None

        order_number = raw_order.get("orderNumber")
        order_number = order_number.strip()[:64] if isinstance(order_number, str) and order_number.strip() else None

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

        return SellerOrderSummary(
            id=order_id,
            order_number=order_number,
            status=status_text,
            payment_status=payment_text,
            seller_subtotal=round_money(seller_subtotal) if has_price else None,
            total=_coerce_nonnegative_money(raw_order.get("total")),
            item_count=len(seller_items),
            items=seller_items,
            created_at=created_text,
        )

    @staticmethod
    def _require_approved_seller(user: CurrentUser) -> None:
        if user.role != "seller":
            raise SellerOrderAccessError("seller order tools require a seller account")
        if not user.is_approved:
            raise SellerOrderAccessError("seller order tools require an approved seller account")


def _sanitize_item(raw_item: dict) -> Optional[SellerOrderItemSummary]:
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
    return SellerOrderItemSummary(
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
