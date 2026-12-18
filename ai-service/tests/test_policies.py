from decimal import Decimal

import pytest
from pydantic import TypeAdapter, ValidationError

from app.policies import (
    CUSTOMER_AGENT,
    SELLER_AGENT,
    PolicyViolationError,
    SellerAction,
    assistant_type_for_identity,
    assistant_type_for_role,
    label_untrusted_text,
    round_money,
    truncate_untrusted_text,
    validate_action_batch,
)

seller_action_adapter = TypeAdapter(SellerAction)


def test_seller_action_schema_accepts_valid_stock_and_price_actions() -> None:
    stock_action = seller_action_adapter.validate_python(
        {"type": "set_stock", "product_id": " 65f000000000000000000001 ", "quantity": 12}
    )
    price_action = seller_action_adapter.validate_python(
        {
            "type": "adjust_base_price_percent",
            "product_id": "65f000000000000000000001",
            "percent": "8.00",
        }
    )

    assert stock_action.product_id == "65f000000000000000000001"
    assert stock_action.quantity == 12
    assert price_action.percent == Decimal("8.00")


def test_seller_action_schema_rejects_zero_or_negative_price() -> None:
    with pytest.raises(ValidationError):
        seller_action_adapter.validate_python(
            {"type": "set_base_price", "product_id": "65f000000000000000000001", "price": "0"}
        )
    with pytest.raises(ValidationError):
        seller_action_adapter.validate_python(
            {"type": "set_sale_price", "product_id": "65f000000000000000000001", "price": "-1"}
        )


def test_seller_action_schema_rejects_zero_adjustments_and_extra_fields() -> None:
    with pytest.raises(ValidationError):
        seller_action_adapter.validate_python(
            {"type": "adjust_stock", "product_id": "65f000000000000000000001", "delta": 0}
        )
    with pytest.raises(ValidationError):
        seller_action_adapter.validate_python(
            {
                "type": "set_stock",
                "product_id": "65f000000000000000000001",
                "quantity": 1,
                "delete_after_update": True,
            }
        )


def test_create_product_action_uses_backend_category_and_pet_type_contract() -> None:
    action = seller_action_adapter.validate_python(
        {
            "type": "create_product",
            "name": "Grain-free cat food",
            "description": "A complete test description.",
            "category": "food",
            "petType": "cat",
            "price": "19.99",
            "stock": 10,
        }
    )

    assert action.category == "food"
    assert action.pet_type == "cat"

    with pytest.raises(ValidationError):
        seller_action_adapter.validate_python(
            {
                "type": "create_product",
                "name": "Invalid product",
                "description": "A complete test description.",
                "category": "electronics",
                "petType": "cat",
                "price": "19.99",
                "stock": 10,
            }
        )


def test_batch_validation_enforces_non_empty_bounded_actions() -> None:
    assert validate_action_batch(["one"], max_batch_size=2) == ["one"]

    with pytest.raises(PolicyViolationError, match="at least one"):
        validate_action_batch([], max_batch_size=2)
    with pytest.raises(PolicyViolationError, match="exceeds limit"):
        validate_action_batch(["one", "two", "three"], max_batch_size=2)


def test_money_rounding_uses_decimal_round_half_up() -> None:
    assert round_money(Decimal("10.005")) == Decimal("10.01")
    assert round_money(Decimal("10.004")) == Decimal("10.00")


def test_untrusted_text_is_cleaned_truncated_and_labeled() -> None:
    cleaned, truncated = truncate_untrusted_text("hello\x00\n\nworld", max_length=20)
    assert cleaned == "hello world"
    assert truncated is False

    labeled = label_untrusted_text("x" * 100, source="product.description", max_length=20)
    assert labeled.untrusted is True
    assert labeled.truncated is True
    assert len(labeled.content) <= 20
    assert labeled.source == "product.description"


def test_role_router_primitives_identify_only_v1_roles() -> None:
    assert assistant_type_for_role("seller") == SELLER_AGENT
    assert assistant_type_for_role("customer") == CUSTOMER_AGENT
    assert assistant_type_for_role("admin") is None
    assert assistant_type_for_role("veterinary") is None

    assert assistant_type_for_identity("seller", is_approved=True) == SELLER_AGENT
    assert assistant_type_for_identity("seller", is_approved=False) is None
    assert assistant_type_for_identity("customer", is_approved=False) == CUSTOMER_AGENT
