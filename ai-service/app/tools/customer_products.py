from decimal import Decimal
from typing import Optional

from app.backend_client import BackendClient
from app.schemas.auth import CurrentUser
from app.schemas.products import (
    ProductScanResult,
    SellerProductFilter,
    SellerProductSummary,
)
from app.tools.seller_products import (
    MAX_SCAN_CAP,
    SellerProductInputError,
    SellerProductReadTools,
)

_CUSTOMER_VISIBLE_SPECIFIC_PET_TYPES = {"dog", "cat", "bird", "rabbit"}


class CustomerProductAccessError(PermissionError):
    pass


class CustomerProductReadTools:
    """Customer-scoped, read-only public catalog access with sanitized output."""

    def __init__(self, backend_client: BackendClient):
        self._backend_client = backend_client
        self._catalog_scanner = SellerProductReadTools(backend_client)

    async def list_catalog_products(
        self,
        token: str,
        user: CurrentUser,
        filters: Optional[SellerProductFilter] = None,
        *,
        scan_cap: int = 100,
    ) -> ProductScanResult:
        self._require_customer(user)
        scan_cap = self._validate_scan_cap(scan_cap)
        filters = filters or SellerProductFilter()

        scan = await self._catalog_scanner.scan_products(
            token,
            seller_id=None,
            scan_cap=scan_cap,
        )
        products = [product for product in scan.products if self._matches_customer_filters(product, filters)]
        return ProductScanResult(
            products=products,
            scanned_count=scan.scanned_count,
            matched_count=len(products),
            total_available=scan.total_available,
            skipped_malformed_count=scan.skipped_malformed_count,
            truncated=scan.truncated,
            scan_cap=scan.scan_cap,
            pages_fetched=scan.pages_fetched,
            truncation_reason=scan.truncation_reason,
        )

    async def get_catalog_product_details(
        self,
        token: str,
        user: CurrentUser,
        product_id: str,
    ) -> Optional[SellerProductSummary]:
        self._require_customer(user)
        raw_product = await self._backend_client.get_product(token, product_id)
        if raw_product is None:
            return None
        return SellerProductReadTools.sanitize_product(raw_product)

    @staticmethod
    def _require_customer(user: CurrentUser) -> None:
        if user.role != "customer":
            raise CustomerProductAccessError("customer catalog tools require a customer account")

    @staticmethod
    def _validate_scan_cap(scan_cap: int) -> int:
        if isinstance(scan_cap, bool) or not isinstance(scan_cap, int):
            raise SellerProductInputError("scan_cap must be an integer")
        if scan_cap < 1 or scan_cap > MAX_SCAN_CAP:
            raise SellerProductInputError(f"scan_cap must be between 1 and {MAX_SCAN_CAP}")
        return scan_cap

    @classmethod
    def _matches_customer_filters(
        cls,
        product: SellerProductSummary,
        filters: SellerProductFilter,
    ) -> bool:
        if filters.search:
            needle = filters.search.casefold()
            searchable = f"{product.name.content} {product.description.content}".casefold()
            if needle not in searchable:
                return False
        if filters.category is not None and product.category != filters.category:
            return False
        if filters.pet_type is not None:
            if filters.pet_type in _CUSTOMER_VISIBLE_SPECIFIC_PET_TYPES:
                if product.pet_type not in {filters.pet_type, "all"}:
                    return False
            elif product.pet_type != filters.pet_type:
                return False
        if filters.on_sale is not None and product.on_sale != filters.on_sale:
            return False

        if filters.stock_state == "in_stock" and not (product.stock is not None and product.stock > 0):
            return False
        if filters.stock_state == "out_of_stock" and product.stock != 0:
            return False
        if filters.stock_state == "low_stock" and not (
            product.stock is not None and 0 < product.stock <= filters.low_stock_threshold
        ):
            return False

        if not _within_range(product.price, filters.min_base_price, filters.max_base_price):
            return False
        if not _within_range(
            product.effective_price,
            filters.min_effective_price,
            filters.max_effective_price,
        ):
            return False
        return True


def _within_range(
    value: Optional[Decimal],
    minimum: Optional[Decimal],
    maximum: Optional[Decimal],
) -> bool:
    if minimum is None and maximum is None:
        return True
    if value is None:
        return False
    if minimum is not None and value < minimum:
        return False
    if maximum is not None and value > maximum:
        return False
    return True


__all__ = [
    "CustomerProductAccessError",
    "CustomerProductReadTools",
]
