from decimal import Decimal
from enum import Enum
from typing import List, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.policies.validation import UntrustedText, truncate_untrusted_text
from app.schemas.catalog import PetType, ProductCategory
from app.schemas.products import SellerProductSummary


class ShoppingIntentType(str, Enum):
    PRODUCT_SEARCH = "product_search"
    VIEW_CART = "view_cart"
    VIEW_ORDERS = "view_orders"
    CART_PROPOSAL = "cart_proposal"
    CLARIFICATION = "clarification"
    UNSUPPORTED = "unsupported"
    GENERAL_CHAT = "general_chat"


OrderStatusFilter = Literal["pending", "processing", "shipped", "delivered", "cancelled"]


class ShoppingItemRequest(BaseModel):
    """One requested item slot extracted from natural language (e.g., 'orthopedic bed', 'bowl')."""

    model_config = ConfigDict(extra="forbid")

    category: ProductCategory
    keywords: List[str] = Field(default_factory=list, max_length=5)
    label: Optional[str] = Field(default=None, max_length=60)


class ShoppingConstraints(BaseModel):
    """Structured customer shopping need, never executable by itself."""

    model_config = ConfigDict(extra="forbid")

    pet_type: Optional[PetType] = None
    pet_age: Optional[str] = Field(default=None, max_length=40)
    categories: List[ProductCategory] = Field(default_factory=list, max_length=3)
    requested_items: List[ShoppingItemRequest] = Field(default_factory=list, max_length=6)
    budget: Optional[Decimal] = Field(default=None, gt=0, max_digits=12, decimal_places=2)
    allergens: List[str] = Field(default_factory=list, max_length=5)
    search: Optional[str] = Field(default=None, min_length=2, max_length=100)
    quantity_per_item: int = Field(default=1, ge=1, le=10)
    quantity_is_additive: bool = False
    quantity_out_of_range: bool = False
    explicit_product_id: Optional[str] = None
    explicit_product_search: Optional[str] = Field(default=None, min_length=2, max_length=100)
    allow_unknown_ingredients: bool = False

    @field_validator("categories")
    @classmethod
    def deduplicate_categories(cls, value: List[ProductCategory]) -> List[ProductCategory]:
        return list(dict.fromkeys(value))

    @field_validator("allergens")
    @classmethod
    def normalize_allergens(cls, value: List[str]) -> List[str]:
        normalized: List[str] = []
        for allergen in value:
            cleaned, _ = truncate_untrusted_text(allergen.lower(), max_length=40)
            cleaned = cleaned.strip(" .,;!?")
            if not cleaned:
                raise ValueError("allergen names cannot be blank")
            if cleaned not in normalized:
                normalized.append(cleaned)
        return normalized

    @field_validator("pet_age")
    @classmethod
    def normalize_pet_age(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        cleaned, _ = truncate_untrusted_text(value.lower(), max_length=40)
        return cleaned or None

    @field_validator("search", "explicit_product_search")
    @classmethod
    def normalize_search_text(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        cleaned, _ = truncate_untrusted_text(value, max_length=100)
        return cleaned or None

    @field_validator("explicit_product_id")
    @classmethod
    def normalize_explicit_product_id(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        cleaned = value.strip().lower()
        if len(cleaned) != 24 or any(character not in "0123456789abcdef" for character in cleaned):
            raise ValueError("explicit product id must be a Mongo ObjectId")
        return cleaned

    @model_validator(mode="after")
    def explicit_selector_is_not_contradictory(self):
        if self.explicit_product_id and self.explicit_product_search:
            raise ValueError("use either an explicit product id or product name, not both")
        return self

    def has_shopping_direction(self) -> bool:
        return bool(
            self.pet_type
            or self.categories
            or self.search
            or self.explicit_product_id
            or self.explicit_product_search
        )


class ShoppingInterpretation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: ShoppingIntentType
    constraints: ShoppingConstraints = Field(default_factory=ShoppingConstraints)
    order_id: Optional[str] = None
    order_number: Optional[str] = None
    order_status: Optional[OrderStatusFilter] = None
    clarification_question: Optional[str] = Field(default=None, max_length=1000)
    refusal_reason: Optional[str] = Field(default=None, max_length=1000)
    source: Literal["rules", "llm", "fallback"] = "rules"
    allow_model_fallback: bool = False


class ShoppingLLMOutput(BaseModel):
    """Untrusted model interpretation converted and then deterministically revalidated."""

    model_config = ConfigDict(extra="forbid")

    intent: Literal[
        "product_search",
        "view_cart",
        "view_orders",
        "cart_proposal",
        "clarification",
        "unsupported",
        "general_chat",
    ]
    constraints: ShoppingConstraints = Field(default_factory=ShoppingConstraints)
    order_id: Optional[str] = None
    order_number: Optional[str] = None
    order_status: Optional[OrderStatusFilter] = None
    clarification_question: Optional[str] = Field(default=None, max_length=1000)
    reason: Optional[str] = Field(default=None, max_length=500)


class IngredientSafetyStatus(str, Enum):
    NOT_APPLICABLE = "not_applicable"
    SAFE_TEXT_DERIVED = "safe_text_derived"
    UNKNOWN = "unknown"
    CONFLICT = "conflict"


class IngredientAssessment(BaseModel):
    model_config = ConfigDict(extra="forbid")

    allergen: str
    status: IngredientSafetyStatus
    evidence: Optional[str] = Field(default=None, max_length=200)


class CartItemSnapshot(BaseModel):
    model_config = ConfigDict(extra="forbid")

    product_id: Optional[str] = None
    quantity: Optional[int] = Field(default=None, ge=0)
    unit_price: Optional[Decimal] = Field(default=None, ge=0)
    name: Optional[UntrustedText] = None
    warnings: List[str] = Field(default_factory=list)

    @field_validator("product_id")
    @classmethod
    def normalize_product_id(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        cleaned = value.strip().lower()
        return cleaned or None


class CartSnapshot(BaseModel):
    model_config = ConfigDict(extra="forbid")

    items: List[CartItemSnapshot] = Field(default_factory=list)
    subtotal: Optional[Decimal] = Field(default=None, ge=0)
    tax: Optional[Decimal] = Field(default=None, ge=0)
    shipping: Optional[Decimal] = Field(default=None, ge=0)
    total: Optional[Decimal] = Field(default=None, ge=0)
    updated_at: Optional[str] = None
    malformed_item_count: int = Field(default=0, ge=0)

    def valid_items_for_product(self, product_id: str) -> List[CartItemSnapshot]:
        wanted = product_id.lower()
        return [
            item
            for item in self.items
            if item.product_id == wanted and item.quantity is not None and item.quantity > 0
        ]


class CartProposalItem(BaseModel):
    model_config = ConfigDict(extra="forbid", arbitrary_types_allowed=True)

    product: SellerProductSummary
    delta_quantity: int = Field(ge=1, le=20)
    baseline_quantity: int = Field(ge=0, le=100)
    baseline_unit_price: Optional[Decimal] = Field(default=None, ge=0)
    target_quantity: int = Field(ge=1, le=100)
    expected_unit_price: Decimal = Field(gt=0, max_digits=12, decimal_places=2)
    ingredient_status: IngredientSafetyStatus = IngredientSafetyStatus.NOT_APPLICABLE
    rationale: str = Field(default="", max_length=300)

    @model_validator(mode="after")
    def quantities_are_consistent(self):
        if self.target_quantity != self.baseline_quantity + self.delta_quantity:
            raise ValueError("target quantity must equal baseline quantity plus approved delta")
        return self


class ShoppingCartProposal(BaseModel):
    model_config = ConfigDict(extra="forbid")

    items: List[CartProposalItem] = Field(min_length=1, max_length=10)
    constraints: ShoppingConstraints
    proposed_subtotal: Decimal = Field(ge=0, max_digits=12, decimal_places=2)
    warnings: List[str] = Field(default_factory=list)
    uncertain_product_names: List[str] = Field(default_factory=list)
    allergen_conflict_product_names: List[str] = Field(default_factory=list)


class CustomerOrderItemSummary(BaseModel):
    """PII-free summary of one item inside a customer order."""

    model_config = ConfigDict(extra="forbid")

    name: UntrustedText
    quantity: int = Field(ge=1)
    unit_price: Optional[Decimal] = Field(default=None, ge=0)


class CustomerOrderSummary(BaseModel):
    """PII-free order summary; omits shipping address, phone, emails, and transaction IDs."""

    model_config = ConfigDict(extra="forbid")

    id: str
    order_number: Optional[str] = None
    status: str = "unknown"
    payment_status: Optional[str] = None
    total: Optional[Decimal] = Field(default=None, ge=0)
    item_count: int = Field(default=0, ge=0)
    items: List[CustomerOrderItemSummary] = Field(default_factory=list)
    created_at: Optional[str] = None


class CustomerOrderListSnapshot(BaseModel):
    model_config = ConfigDict(extra="forbid")

    orders: List[CustomerOrderSummary] = Field(default_factory=list)
    total_orders: int = Field(default=0, ge=0)
    malformed_order_count: int = Field(default=0, ge=0)
