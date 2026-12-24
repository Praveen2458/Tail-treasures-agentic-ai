from decimal import Decimal
from enum import Enum
from typing import List, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.schemas.catalog import PetType, ProductCategory
from app.schemas.products import SellerProductFilter


class SellerIntentType(str, Enum):
    READ_INVENTORY = "read_inventory"
    READ_ORDERS = "read_orders"
    UPDATE_ORDER_STATUS = "update_order_status"
    UPDATE_PRODUCTS = "update_products"
    CREATE_PRODUCT = "create_product"
    PRICE_ADVICE = "price_advice"
    CLARIFICATION = "clarification"
    UNSUPPORTED = "unsupported"
    GENERAL_CHAT = "general_chat"


class SellerReadFocus(str, Enum):
    ALL = "all"
    OUT_OF_STOCK = "out_of_stock"
    LOW_STOCK = "low_stock"
    LOWEST_STOCK = "lowest_stock"
    HIGHEST_STOCK = "highest_stock"
    LOWEST_PRICE = "lowest_price"
    HIGHEST_PRICE = "highest_price"
    ON_SALE = "on_sale"
    INVALID_SALE_DATA = "invalid_sale_data"


SellerUpdateActionType = Literal[
    "set_stock",
    "adjust_stock",
    "set_base_price",
    "adjust_base_price_amount",
    "adjust_base_price_percent",
    "set_sale_price",
    "adjust_sale_price_amount",
    "adjust_sale_price_percent",
    "enable_sale",
    "disable_sale",
]


class SellerProductSelector(BaseModel):
    """User-language product selection, always re-resolved inside the seller's catalog."""

    model_config = ConfigDict(extra="forbid")

    product_ids: List[str] = Field(default_factory=list, max_length=25)
    search: Optional[str] = Field(default=None, min_length=1, max_length=100)
    category: Optional[ProductCategory] = None
    pet_type: Optional[PetType] = None
    on_sale: Optional[bool] = None
    stock_state: Literal["any", "in_stock", "out_of_stock", "low_stock"] = "any"
    low_stock_threshold: int = Field(default=3, ge=1, le=100)
    min_stock: Optional[int] = Field(default=None, ge=0, le=1_000_000)
    max_stock: Optional[int] = Field(default=None, ge=0, le=1_000_000)
    min_base_price: Optional[Decimal] = Field(default=None, ge=0, max_digits=12, decimal_places=2)
    max_base_price: Optional[Decimal] = Field(default=None, ge=0, max_digits=12, decimal_places=2)
    min_effective_price: Optional[Decimal] = Field(default=None, ge=0, max_digits=12, decimal_places=2)
    max_effective_price: Optional[Decimal] = Field(default=None, ge=0, max_digits=12, decimal_places=2)

    @field_validator("product_ids")
    @classmethod
    def normalize_product_ids(cls, value: List[str]) -> List[str]:
        normalized = []
        for product_id in value:
            stripped = product_id.strip().lower()
            if len(stripped) != 24 or any(character not in "0123456789abcdef" for character in stripped):
                raise ValueError("selector product ids must be Mongo ObjectIds")
            normalized.append(stripped)
        return list(dict.fromkeys(normalized))

    @field_validator("search")
    @classmethod
    def normalize_search(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        stripped = " ".join(value.strip().split())
        return stripped or None

    @model_validator(mode="after")
    def price_ranges_are_ordered(self):
        if (
            self.min_base_price is not None
            and self.max_base_price is not None
            and self.min_base_price > self.max_base_price
        ):
            raise ValueError("minimum base price cannot exceed maximum base price")
        if (
            self.min_effective_price is not None
            and self.max_effective_price is not None
            and self.min_effective_price > self.max_effective_price
        ):
            raise ValueError("minimum effective price cannot exceed maximum effective price")
        return self

    def to_product_filter(self) -> SellerProductFilter:
        return SellerProductFilter(
            search=self.search,
            category=self.category,
            pet_type=self.pet_type,
            on_sale=self.on_sale,
            stock_state=self.stock_state,
            low_stock_threshold=self.low_stock_threshold,
            min_stock=self.min_stock,
            max_stock=self.max_stock,
            min_base_price=self.min_base_price,
            max_base_price=self.max_base_price,
            min_effective_price=self.min_effective_price,
            max_effective_price=self.max_effective_price,
        )


class SellerWriteSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action_type: SellerUpdateActionType
    value: Decimal = Field(max_digits=12, decimal_places=4)
    selector: SellerProductSelector = Field(default_factory=SellerProductSelector)

    @model_validator(mode="after")
    def value_shape_matches_action(self):
        if self.action_type in {"set_stock", "adjust_stock"}:
            if self.value != self.value.to_integral_value():
                raise ValueError("stock values must be whole numbers")
            if abs(self.value) > Decimal("1000000"):
                raise ValueError("stock values exceed the allowed stock range")
        if self.action_type == "set_stock":
            if self.value < 0:
                raise ValueError("stock cannot be negative")
        elif self.action_type == "disable_sale":
            if self.value != 0:
                raise ValueError("disable_sale value must be 0")
        elif self.action_type == "enable_sale":
            if self.value <= 0:
                raise ValueError("sale price must be positive")
        elif self.action_type.startswith("set_") and self.value <= 0:
            raise ValueError("exact price values must be positive")
        if self.action_type.startswith("adjust_") and self.value == 0:
            raise ValueError("adjustments cannot be zero")
        if self.action_type in {"adjust_base_price_percent", "adjust_sale_price_percent"}:
            if self.value <= Decimal("-100") or self.value > Decimal("1000"):
                raise ValueError("percentage adjustment is outside the allowed range")
        return self


class SellerCreateProductDraft(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: Optional[str] = Field(default=None, min_length=2, max_length=100)
    description: Optional[str] = Field(default=None, min_length=10, max_length=3000)
    category: Optional[ProductCategory] = None
    pet_type: Optional[PetType] = None
    price: Optional[Decimal] = Field(default=None, gt=0, max_digits=12, decimal_places=2)
    stock: Optional[int] = Field(default=None, ge=0, le=1_000_000)

    @field_validator("name", "description")
    @classmethod
    def normalize_text(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        stripped = " ".join(value.strip().split())
        return stripped or None

    def missing_required_fields(self) -> List[str]:
        missing = []
        for field_name in ("name", "description", "category", "pet_type", "price", "stock"):
            if getattr(self, field_name) is None:
                missing.append(field_name)
        return missing


class SellerInterpretation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: SellerIntentType
    read_focus: SellerReadFocus = SellerReadFocus.ALL
    read_filter: Optional[SellerProductFilter] = None
    write: Optional[SellerWriteSpec] = None
    create: Optional[SellerCreateProductDraft] = None
    clarification_question: Optional[str] = Field(default=None, max_length=1000)
    refusal_reason: Optional[str] = Field(default=None, max_length=1000)
    order_ref: Optional[str] = Field(default=None, max_length=64)
    order_status_filter: Optional[Literal["pending", "processing", "shipped", "delivered", "cancelled"]] = None
    target_order_status: Optional[Literal["pending", "processing", "shipped", "delivered", "cancelled"]] = None
    source: Literal["rules", "llm", "fallback"] = "rules"
    allow_model_fallback: bool = False


class SellerLLMOutput(BaseModel):
    """Untrusted model interpretation. It is converted and then deterministically revalidated."""

    model_config = ConfigDict(extra="forbid")

    intent: Literal[
        "read_inventory",
        "update_products",
        "create_product",
        "price_advice",
        "clarification",
        "unsupported",
        "general_chat",
    ]
    read_focus: Optional[SellerReadFocus] = None
    selector: SellerProductSelector = Field(default_factory=SellerProductSelector)
    action_type: Optional[SellerUpdateActionType] = None
    value: Optional[Decimal] = Field(default=None, max_digits=12, decimal_places=4)
    create: Optional[SellerCreateProductDraft] = None
    clarification_question: Optional[str] = Field(default=None, max_length=1000)
    reason: Optional[str] = Field(default=None, max_length=500)
