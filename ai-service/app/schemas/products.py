from decimal import Decimal
from enum import Enum
from typing import Annotated, List, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from app.policies.validation import UntrustedText
from app.schemas.catalog import PetType, ProductCategory

OptionalPriceFilter = Annotated[
    Decimal,
    Field(ge=0, max_digits=12, decimal_places=2),
]


class ProductSaleState(str, Enum):
    NOT_ON_SALE = "not_on_sale"
    VALID_SALE = "valid_sale"
    MISSING_SALE_PRICE = "missing_sale_price"
    NON_POSITIVE_SALE_PRICE = "non_positive_sale_price"
    INVERTED_SALE_PRICE = "inverted_sale_price"
    INVALID_PRICE_DATA = "invalid_price_data"


def classify_product_sale_state(
    *,
    price: Optional[Decimal],
    sale_price: Optional[Decimal],
    on_sale: bool,
) -> ProductSaleState:
    if price is None or price <= 0:
        return ProductSaleState.INVALID_PRICE_DATA
    if not on_sale:
        return ProductSaleState.NOT_ON_SALE
    if sale_price is None:
        return ProductSaleState.MISSING_SALE_PRICE
    if sale_price <= 0:
        return ProductSaleState.NON_POSITIVE_SALE_PRICE
    if sale_price >= price:
        return ProductSaleState.INVERTED_SALE_PRICE
    return ProductSaleState.VALID_SALE


def effective_product_price(
    *,
    price: Optional[Decimal],
    sale_price: Optional[Decimal],
    on_sale: bool,
) -> Optional[Decimal]:
    if price is None or price <= 0:
        return None
    if on_sale and sale_price is not None and sale_price > 0:
        return sale_price
    return price


class ProductReviewRead(BaseModel):
    model_config = ConfigDict(extra="forbid")

    rating: Optional[int] = Field(default=None, ge=1, le=5)
    comment: Optional[UntrustedText] = None


class SellerProductSummary(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    seller_id: str
    name: UntrustedText
    description: UntrustedText
    category: Optional[ProductCategory] = None
    pet_type: Optional[PetType] = None
    price: Optional[Decimal] = None
    sale_price: Optional[Decimal] = None
    on_sale: bool = False
    stock: Optional[int] = None
    average_rating: Optional[Decimal] = None
    ratings_count: int = 0
    effective_price: Optional[Decimal] = None
    sale_state: ProductSaleState
    warnings: List[str] = Field(default_factory=list)


class SellerProductDetails(SellerProductSummary):
    reviews: List[ProductReviewRead] = Field(default_factory=list, max_length=10)


class SellerProductFilter(BaseModel):
    model_config = ConfigDict(extra="forbid")

    search: Optional[Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]] = None
    category: Optional[ProductCategory] = None
    pet_type: Optional[PetType] = None
    on_sale: Optional[bool] = None
    stock_state: Literal["any", "in_stock", "out_of_stock", "low_stock"] = "any"
    low_stock_threshold: int = Field(default=3, ge=1, le=100)
    min_stock: Optional[int] = Field(default=None, ge=0, le=1_000_000)
    max_stock: Optional[int] = Field(default=None, ge=0, le=1_000_000)
    min_base_price: Optional[OptionalPriceFilter] = None
    max_base_price: Optional[OptionalPriceFilter] = None
    min_effective_price: Optional[OptionalPriceFilter] = None
    max_effective_price: Optional[OptionalPriceFilter] = None

    @model_validator(mode="after")
    def price_ranges_are_ordered(self):
        if (
            self.min_base_price is not None
            and self.max_base_price is not None
            and self.min_base_price > self.max_base_price
        ):
            raise ValueError("min_base_price cannot exceed max_base_price")
        if (
            self.min_effective_price is not None
            and self.max_effective_price is not None
            and self.min_effective_price > self.max_effective_price
        ):
            raise ValueError("min_effective_price cannot exceed max_effective_price")
        if (
            self.min_stock is not None
            and self.max_stock is not None
            and self.min_stock > self.max_stock
        ):
            raise ValueError("min_stock cannot exceed max_stock")
        return self


class ProductScanResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    products: List[SellerProductSummary]
    scanned_count: int = Field(ge=0)
    matched_count: int = Field(ge=0)
    total_available: Optional[int] = Field(default=None, ge=0)
    skipped_malformed_count: int = Field(default=0, ge=0)
    truncated: bool
    scan_cap: int = Field(gt=0)
    pages_fetched: int = Field(ge=0)
    truncation_reason: Optional[str] = None


class PriceDistribution(BaseModel):
    model_config = ConfigDict(extra="forbid")

    count: int = Field(ge=0)
    minimum: Optional[Decimal] = None
    median: Optional[Decimal] = None
    maximum: Optional[Decimal] = None


class CatalogComparisonResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    products: List[SellerProductSummary]
    price_distribution: PriceDistribution
    malformed_price_count: int = Field(ge=0)
    scanned_count: int = Field(ge=0)
    matched_count: int = Field(ge=0)
    total_available: Optional[int] = Field(default=None, ge=0)
    skipped_malformed_count: int = Field(default=0, ge=0)
    truncated: bool
    scan_cap: int = Field(gt=0)
    pages_fetched: int = Field(ge=0)
    truncation_reason: Optional[str] = None
