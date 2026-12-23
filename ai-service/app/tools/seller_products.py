import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any, Dict, List, Optional, Sequence, Tuple
from uuid import uuid4

from app.backend_client import BackendClient
from app.policies.validation import label_untrusted_text, round_money
from app.schemas.auth import CurrentUser
from app.schemas.products import (
    CatalogComparisonResult,
    PriceDistribution,
    ProductReviewRead,
    ProductSaleState,
    ProductScanResult,
    SellerProductDetails,
    SellerProductFilter,
    SellerProductSummary,
    classify_product_sale_state,
    effective_product_price,
)

DEFAULT_SCAN_CAP = 100
MAX_SCAN_CAP = 250
BACKEND_PAGE_LIMIT = 50
_OBJECT_ID_PATTERN = re.compile(r"^[a-fA-F0-9]{24}$")
_MAX_MONEY = Decimal("9999999999.99")
_CATEGORIES = {"food", "toys", "accessories", "grooming", "health", "training", "other"}
_PET_TYPES = {"dog", "cat", "bird", "rabbit", "all", "other"}
_PRICE_DISTRIBUTION_STATES = {ProductSaleState.NOT_ON_SALE, ProductSaleState.VALID_SALE}


class SellerProductAccessError(PermissionError):
    pass


class SellerProductInputError(ValueError):
    pass


@dataclass
class _RawScan:
    products: List[SellerProductSummary]
    scanned_count: int
    total_available: Optional[int]
    skipped_malformed_count: int
    truncated: bool
    scan_cap: int
    pages_fetched: int
    truncation_reason: Optional[str]


class SellerProductReadTools:
    """Seller-scoped, read-only product access with sanitized output."""

    def __init__(self, backend_client: BackendClient):
        self._backend_client = backend_client

    async def list_seller_products(
        self,
        token: str,
        user: CurrentUser,
        filters: Optional[SellerProductFilter] = None,
        *,
        scan_cap: int = DEFAULT_SCAN_CAP,
    ) -> ProductScanResult:
        self._require_approved_seller(user)
        scan_cap = self._validate_scan_cap(scan_cap)
        filters = filters or SellerProductFilter()

        scan = await self.scan_products(
            token,
            seller_id=user.id,
            scan_cap=scan_cap,
        )
        products = [product for product in scan.products if self._matches_filters(product, filters)]
        if not products and filters.search:
            tokens = _search_tokens(filters.search)
            if len(tokens) >= 2:
                relaxed = filters.model_copy(update={"search": None})
                products = [
                    product
                    for product in scan.products
                    if self._matches_filters(product, relaxed)
                    and all(tok in product.name.content.casefold() for tok in tokens)
                ]
                # If a product title contains a category/pet word that differs from its
                # stored DB metadata (e.g. "Freeze-Dried Salmon Training Treats" stored
                # under category="food"), fall back to matching all title tokens.
                if not products and (filters.category is not None or filters.pet_type is not None):
                    broad = filters.model_copy(update={"search": None, "category": None, "pet_type": None})
                    products = [
                        product
                        for product in scan.products
                        if self._matches_filters(product, broad)
                        and all(tok in product.name.content.casefold() for tok in tokens)
                    ]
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

    async def get_seller_product_details(
        self,
        token: str,
        user: CurrentUser,
        product_id: str,
    ) -> Optional[SellerProductDetails]:
        self._require_approved_seller(user)
        if not _OBJECT_ID_PATTERN.fullmatch(product_id):
            raise SellerProductInputError("product_id must be a 24-character hexadecimal Mongo ObjectId")

        raw_product = await self._backend_client.get_product(token, product_id)
        if raw_product is None:
            return None

        product = self.sanitize_product(raw_product)
        if product is None:
            return None
        if product.seller_id != user.id:
            raise SellerProductAccessError("product does not belong to the authenticated seller")

        raw_reviews = raw_product.get("reviews")
        if not isinstance(raw_reviews, list):
            raw_reviews = []
        reviews = [self._sanitize_review(review) for review in raw_reviews[:10]]
        return SellerProductDetails.model_validate(
            {
                **product.model_dump(mode="python"),
                "reviews": reviews,
            }
        )

    async def compare_catalog_products(
        self,
        token: str,
        user: CurrentUser,
        filters: Optional[SellerProductFilter] = None,
        *,
        scan_cap: int = DEFAULT_SCAN_CAP,
        exclude_own_products: bool = True,
    ) -> CatalogComparisonResult:
        self._require_approved_seller(user)
        scan_cap = self._validate_scan_cap(scan_cap)
        filters = filters or SellerProductFilter()

        scan = await self.scan_products(token, seller_id=None, scan_cap=scan_cap)
        products = []
        for product in scan.products:
            if exclude_own_products and product.seller_id == user.id:
                continue
            if self._matches_filters(product, filters):
                products.append(product)

        distribution, malformed_count = self._price_distribution(products)
        return CatalogComparisonResult(
            products=products,
            price_distribution=distribution,
            malformed_price_count=malformed_count,
            scanned_count=scan.scanned_count,
            matched_count=len(products),
            total_available=scan.total_available,
            skipped_malformed_count=scan.skipped_malformed_count,
            truncated=scan.truncated,
            scan_cap=scan.scan_cap,
            pages_fetched=scan.pages_fetched,
            truncation_reason=scan.truncation_reason,
        )

    @staticmethod
    def _require_approved_seller(user: CurrentUser) -> None:
        if user.role != "seller":
            raise SellerProductAccessError("seller product tools require a seller account")
        if not user.is_approved:
            raise SellerProductAccessError("seller product tools require an approved seller account")

    @staticmethod
    def _validate_scan_cap(scan_cap: int) -> int:
        if isinstance(scan_cap, bool) or not isinstance(scan_cap, int):
            raise SellerProductInputError("scan_cap must be an integer")
        if scan_cap < 1 or scan_cap > MAX_SCAN_CAP:
            raise SellerProductInputError(f"scan_cap must be between 1 and {MAX_SCAN_CAP}")
        return scan_cap

    async def scan_products(
        self,
        token: str,
        *,
        seller_id: Optional[str],
        scan_cap: int,
    ) -> _RawScan:
        products: List[SellerProductSummary] = []
        seen_ids = set()
        scanned_count = 0
        skipped_malformed_count = 0
        pages_fetched = 0
        total_available: Optional[int] = None
        page = 1

        params: Dict[str, Any] = {"sort": "_id", "_agent_cache_bust": uuid4().hex}
        if seller_id is not None:
            params["seller"] = seller_id

        while scanned_count < scan_cap:
            page_limit = min(BACKEND_PAGE_LIMIT, scan_cap - scanned_count)
            payload = await self._backend_client.list_products(
                token,
                params={**params, "page": page, "limit": page_limit},
            )
            batch = payload["data"]
            pages_fetched += 1

            pagination = payload.get("pagination")
            if isinstance(pagination, dict):
                raw_total = pagination.get("totalProducts")
                if type(raw_total) is int and raw_total >= 0:
                    total_available = raw_total

            scanned_count += len(batch)
            for raw_product in batch:
                if not isinstance(raw_product, dict):
                    skipped_malformed_count += 1
                    continue
                product = self.sanitize_product(raw_product)
                if product is None:
                    skipped_malformed_count += 1
                    continue
                if seller_id is not None and product.seller_id != seller_id:
                    skipped_malformed_count += 1
                    continue
                if product.id in seen_ids:
                    continue
                seen_ids.add(product.id)
                products.append(product)

            if not batch:
                break
            if total_available is not None and scanned_count >= total_available:
                break
            if len(batch) < page_limit:
                break
            page += 1

        truncated = scanned_count >= scan_cap and (
            total_available is None or scanned_count < total_available
        )
        return _RawScan(
            products=products,
            scanned_count=scanned_count,
            total_available=total_available,
            skipped_malformed_count=skipped_malformed_count,
            truncated=truncated,
            scan_cap=scan_cap,
            pages_fetched=pages_fetched,
            truncation_reason="scan_cap_reached" if truncated else None,
        )

    @classmethod
    def sanitize_product(cls, raw_product: Dict[str, Any]) -> Optional[SellerProductSummary]:
        product_id = cls._extract_id(raw_product)
        seller_id = cls._extract_seller_id(raw_product.get("seller"))
        if product_id is None or seller_id is None:
            return None

        warnings: List[str] = []
        name = label_untrusted_text(
            raw_product.get("name") if isinstance(raw_product.get("name"), str) else "",
            source="backend_product.name",
            max_length=120,
        )
        if not isinstance(raw_product.get("name"), str) or not raw_product.get("name"):
            warnings.append("missing_product_name")

        description_value = raw_product.get("description")
        description = label_untrusted_text(
            description_value if isinstance(description_value, str) else "",
            source="backend_product.description",
            max_length=240,
        )
        if not isinstance(description_value, str) or not description_value:
            warnings.append("missing_description")

        category = raw_product.get("category")
        if category not in _CATEGORIES:
            if category is not None:
                warnings.append("unknown_category")
            category = None

        pet_type = raw_product.get("petType")
        if pet_type not in _PET_TYPES:
            if pet_type is not None:
                warnings.append("unknown_pet_type")
            pet_type = None

        price = cls._coerce_money(raw_product.get("price"))
        if raw_product.get("price") is None:
            warnings.append("missing_price")
        elif price is None:
            warnings.append("invalid_price")

        sale_price = cls._coerce_money(raw_product.get("salePrice"))
        if raw_product.get("salePrice") is not None and sale_price is None:
            warnings.append("invalid_sale_price")

        on_sale = raw_product.get("onSale") is True
        stock = cls._coerce_nonnegative_int(raw_product.get("stock"))
        if raw_product.get("stock") is None:
            warnings.append("missing_stock")
        elif stock is None:
            warnings.append("invalid_stock")

        average_rating = cls._coerce_money(raw_product.get("averageRating"))
        if average_rating is not None and not (Decimal("0") <= average_rating <= Decimal("5")):
            warnings.append("invalid_average_rating")
            average_rating = None

        ratings_count = cls._coerce_nonnegative_int(raw_product.get("totalReviews"))
        if ratings_count is None:
            if raw_product.get("totalReviews") not in (None, 0):
                warnings.append("invalid_total_reviews")
            ratings_count = 0

        sale_state = classify_product_sale_state(price=price, sale_price=sale_price, on_sale=on_sale)
        effective_price = effective_product_price(price=price, sale_price=sale_price, on_sale=on_sale)

        return SellerProductSummary(
            id=product_id,
            seller_id=seller_id,
            name=name,
            description=description,
            category=category,
            pet_type=pet_type,
            price=price,
            sale_price=sale_price,
            on_sale=on_sale,
            stock=stock,
            average_rating=average_rating,
            ratings_count=ratings_count,
            effective_price=effective_price,
            sale_state=sale_state,
            warnings=warnings,
        )

    @staticmethod
    def _extract_id(raw_product: Dict[str, Any]) -> Optional[str]:
        value = raw_product.get("_id") or raw_product.get("id")
        if isinstance(value, str) and _OBJECT_ID_PATTERN.fullmatch(value):
            return value.lower()
        return None

    @staticmethod
    def _extract_seller_id(raw_seller: Any) -> Optional[str]:
        value: Any = None
        if isinstance(raw_seller, str):
            value = raw_seller
        elif isinstance(raw_seller, dict):
            value = raw_seller.get("_id") or raw_seller.get("id")
        if isinstance(value, str) and _OBJECT_ID_PATTERN.fullmatch(value):
            return value.lower()
        return None

    @staticmethod
    def _coerce_money(value: Any) -> Optional[Decimal]:
        if value is None or isinstance(value, bool):
            return None
        try:
            decimal_value = Decimal(str(value))
        except (InvalidOperation, ValueError):
            return None
        if not decimal_value.is_finite() or abs(decimal_value) > _MAX_MONEY:
            return None
        return decimal_value

    @staticmethod
    def _coerce_nonnegative_int(value: Any) -> Optional[int]:
        if isinstance(value, bool):
            return None
        if type(value) is int and value >= 0:
            return value
        if isinstance(value, float) and value.is_integer() and value >= 0:
            return int(value)
        return None

    @staticmethod
    def _sanitize_review(raw_review: Any) -> ProductReviewRead:
        if not isinstance(raw_review, dict):
            return ProductReviewRead(
                rating=None,
                comment=label_untrusted_text("", source="backend_review.comment", max_length=250),
            )

        raw_rating = raw_review.get("rating")
        rating = raw_rating if type(raw_rating) is int and 1 <= raw_rating <= 5 else None
        raw_comment = raw_review.get("comment")
        return ProductReviewRead(
            rating=rating,
            comment=label_untrusted_text(
                raw_comment if isinstance(raw_comment, str) else "",
                source="backend_review.comment",
                max_length=250,
            ),
        )

    @staticmethod
    def _matches_filters(product: SellerProductSummary, filters: SellerProductFilter) -> bool:
        if filters.search:
            needle = filters.search.casefold()
            searchable = f"{product.name.content} {product.description.content}".casefold()
            if needle not in searchable:
                return False
        if filters.category is not None and product.category != filters.category:
            return False
        if filters.pet_type is not None and product.pet_type != filters.pet_type:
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
        if filters.min_stock is not None and not (
            product.stock is not None and product.stock >= filters.min_stock
        ):
            return False
        if filters.max_stock is not None and not (
            product.stock is not None and product.stock <= filters.max_stock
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

    @staticmethod
    def _price_distribution(
        products: Sequence[SellerProductSummary],
    ) -> Tuple[PriceDistribution, int]:
        eligible_prices = [
            product.effective_price
            for product in products
            if product.effective_price is not None
            and product.sale_state in _PRICE_DISTRIBUTION_STATES
        ]
        malformed_count = len(products) - len(eligible_prices)
        if not eligible_prices:
            return PriceDistribution(count=0), malformed_count

        ordered = sorted(eligible_prices)
        midpoint = len(ordered) // 2
        if len(ordered) % 2:
            median = ordered[midpoint]
        else:
            median = round_money((ordered[midpoint - 1] + ordered[midpoint]) / Decimal("2"))

        return (
            PriceDistribution(
                count=len(ordered),
                minimum=ordered[0],
                median=median,
                maximum=ordered[-1],
            ),
            malformed_count,
        )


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


def _search_tokens(text: str) -> List[str]:
    return [tok for tok in re.findall(r"[a-z0-9]+", text.casefold()) if len(tok) >= 2]
