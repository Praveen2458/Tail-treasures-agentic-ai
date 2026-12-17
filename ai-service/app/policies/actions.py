from decimal import Decimal
from enum import Enum
from typing import Annotated, Any, Dict, List, Literal, Optional, Union

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator

ProductId = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=128)]
MoneyDecimal = Annotated[Decimal, Field(gt=0, max_digits=12, decimal_places=2)]
ProductCategory = Literal["food", "toys", "accessories", "grooming", "health", "training", "other"]
PetType = Literal["dog", "cat", "bird", "rabbit", "all", "other"]


class OperationType(str, Enum):
    SELLER_BULK_UPDATE = "seller_bulk_update"
    SELLER_CREATE_PRODUCT = "seller_create_product"
    CART_FILL = "cart_fill"
    VET_BOOKING = "vet_booking"


class SellerActionBase(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SetStockAction(SellerActionBase):
    type: Literal["set_stock"]
    product_id: ProductId
    quantity: int = Field(ge=0, le=1_000_000)


class AdjustStockAction(SellerActionBase):
    type: Literal["adjust_stock"]
    product_id: ProductId
    delta: int = Field(ge=-1_000_000, le=1_000_000)

    @field_validator("delta")
    @classmethod
    def delta_must_not_be_zero(cls, value: int) -> int:
        if value == 0:
            raise ValueError("stock adjustment cannot be zero")
        return value


class SetBasePriceAction(SellerActionBase):
    type: Literal["set_base_price"]
    product_id: ProductId
    price: MoneyDecimal


class AdjustBasePriceAmountAction(SellerActionBase):
    type: Literal["adjust_base_price_amount"]
    product_id: ProductId
    amount: Annotated[Decimal, Field(max_digits=12, decimal_places=2)]

    @field_validator("amount")
    @classmethod
    def amount_must_not_be_zero(cls, value: Decimal) -> Decimal:
        if value == 0:
            raise ValueError("price adjustment cannot be zero")
        return value


class AdjustBasePricePercentAction(SellerActionBase):
    type: Literal["adjust_base_price_percent"]
    product_id: ProductId
    percent: Annotated[Decimal, Field(gt=-100, le=1000, max_digits=8, decimal_places=4)]

    @field_validator("percent")
    @classmethod
    def percent_must_not_be_zero(cls, value: Decimal) -> Decimal:
        if value == 0:
            raise ValueError("percentage adjustment cannot be zero")
        return value


class SetSalePriceAction(SellerActionBase):
    type: Literal["set_sale_price"]
    product_id: ProductId
    price: MoneyDecimal


class AdjustSalePriceAmountAction(SellerActionBase):
    type: Literal["adjust_sale_price_amount"]
    product_id: ProductId
    amount: Annotated[Decimal, Field(max_digits=12, decimal_places=2)]

    @field_validator("amount")
    @classmethod
    def amount_must_not_be_zero(cls, value: Decimal) -> Decimal:
        if value == 0:
            raise ValueError("sale-price adjustment cannot be zero")
        return value


class AdjustSalePricePercentAction(SellerActionBase):
    type: Literal["adjust_sale_price_percent"]
    product_id: ProductId
    percent: Annotated[Decimal, Field(gt=-100, le=1000, max_digits=8, decimal_places=4)]

    @field_validator("percent")
    @classmethod
    def percent_must_not_be_zero(cls, value: Decimal) -> Decimal:
        if value == 0:
            raise ValueError("percentage adjustment cannot be zero")
        return value


class CreateProductAction(SellerActionBase):
    type: Literal["create_product"]
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=2, max_length=120)]
    description: Annotated[str, StringConstraints(strip_whitespace=True, min_length=10, max_length=3000)]
    category: ProductCategory
    pet_type: PetType = Field(alias="petType")
    price: MoneyDecimal
    stock: int = Field(ge=0, le=1_000_000)

    model_config = ConfigDict(extra="forbid", populate_by_name=True)


SellerAction = Annotated[
    Union[
        SetStockAction,
        AdjustStockAction,
        SetBasePriceAction,
        AdjustBasePriceAmountAction,
        AdjustBasePricePercentAction,
        SetSalePriceAction,
        AdjustSalePriceAmountAction,
        AdjustSalePricePercentAction,
        CreateProductAction,
    ],
    Field(discriminator="type"),
]


class PreviewChange(BaseModel):
    model_config = ConfigDict(extra="forbid")

    target_id: str
    target_name: Optional[str] = None
    field: str
    old_value: Any
    new_value: Any
    warning: Optional[str] = None


class OperationPreview(BaseModel):
    model_config = ConfigDict(extra="forbid")

    summary: str = Field(min_length=1, max_length=1000)
    changes: List[PreviewChange]
    warnings: List[str] = Field(default_factory=list)
    metadata: Dict[str, Any] = Field(default_factory=dict)
