from decimal import Decimal

import pytest

from app.policies import PolicyViolationError
from app.policies.seller_actions import (
    SellerActionEvaluationStatus,
    parse_seller_actions,
    validate_seller_action_batch,
)
from app.policies.validation import label_untrusted_text
from app.schemas.auth import CurrentUser
from app.schemas.products import (
    SellerProductSummary,
    classify_product_sale_state,
    effective_product_price,
)


def oid(number: int) -> str:
    return f"65f{number:021x}"


SELLER_ID = oid(1)
OTHER_SELLER_ID = oid(2)
PRODUCT_ID = oid(10)


def seller_user(*, approved: bool = True, role: str = "seller") -> CurrentUser:
    return CurrentUser(id=SELLER_ID, role=role, isApproved=approved)


def money(value) -> Decimal | None:
    if value is None:
        return None
    return value if isinstance(value, Decimal) else Decimal(str(value))


def make_product(
    product_id: str = PRODUCT_ID,
    *,
    seller_id: str = SELLER_ID,
    stock=10,
    price="100",
    sale_price=None,
    on_sale=False,
) -> SellerProductSummary:
    base_price = money(price)
    sale = money(sale_price)
    sale_state = classify_product_sale_state(price=base_price, sale_price=sale, on_sale=on_sale)
    effective = effective_product_price(price=base_price, sale_price=sale, on_sale=on_sale)
    return SellerProductSummary(
        id=product_id,
        seller_id=seller_id,
        name=label_untrusted_text("Test Product", source="test.product"),
        description=label_untrusted_text("Test description", source="test.product"),
        category="toys",
        pet_type="dog",
        price=base_price,
        sale_price=sale,
        on_sale=on_sale,
        stock=stock,
        average_rating=None,
        ratings_count=0,
        effective_price=effective,
        sale_state=sale_state,
        warnings=[],
    )


def validate(actions, products, *, user=None, max_batch_size=25):
    return validate_seller_action_batch(
        user=user or seller_user(),
        actions=parse_seller_actions(actions),
        products=products,
        max_batch_size=max_batch_size,
    )


def validate_single(action, product, *, user=None):
    return validate([action], [product], user=user).evaluations[0]


def issue_codes(evaluation, field: str) -> list[str]:
    return [issue.code for issue in getattr(evaluation, field)]


def test_valid_stock_base_sale_actions_are_evaluated_with_decimal_money() -> None:
    product = make_product(stock=10, price="100", sale_price="80", on_sale=True)
    result = validate(
        [
            {
                "type": "adjust_base_price_percent",
                "product_id": PRODUCT_ID,
                "percent": "10",
            },
            {
                "type": "adjust_sale_price_amount",
                "product_id": PRODUCT_ID,
                "amount": "5",
            },
            {"type": "adjust_stock", "product_id": PRODUCT_ID, "delta": -2},
        ],
        [product],
    )

    assert len(result.actions) == 3
    assert [evaluation.status for evaluation in result.evaluations] == [
        SellerActionEvaluationStatus.VALID,
        SellerActionEvaluationStatus.VALID,
        SellerActionEvaluationStatus.VALID,
    ]
    assert result.evaluations[0].current_base_price == Decimal("100")
    assert result.evaluations[0].new_base_price == Decimal("110.00")
    assert result.evaluations[1].current_sale_price == Decimal("80")
    assert result.evaluations[1].new_sale_price == Decimal("85.00")
    assert result.evaluations[2].current_stock == 10
    assert result.evaluations[2].new_stock == 8
    assert result.has_previewable_actions is True
    assert result.has_blocked_items is False
    assert result.requires_clarification is False


def test_percentage_rounding_uses_decimal_round_half_up() -> None:
    product = make_product(price="99.99", on_sale=False)
    evaluation = validate_single(
        {
            "type": "adjust_base_price_percent",
            "product_id": PRODUCT_ID,
            "percent": "5",
        },
        product,
    )

    assert evaluation.status == SellerActionEvaluationStatus.VALID
    assert evaluation.new_base_price == Decimal("104.99")


def test_base_amount_and_sale_percent_adjustments_have_valid_decimal_paths() -> None:
    product = make_product(price="100", sale_price="80", on_sale=True)

    base_amount = validate_single(
        {"type": "adjust_base_price_amount", "product_id": PRODUCT_ID, "amount": "-10"},
        product,
    )
    sale_percent = validate_single(
        {"type": "adjust_sale_price_percent", "product_id": PRODUCT_ID, "percent": "-33.33"},
        product,
    )

    assert base_amount.status == SellerActionEvaluationStatus.VALID
    assert base_amount.new_base_price == Decimal("90.00")
    assert sale_percent.status == SellerActionEvaluationStatus.VALID
    assert sale_percent.new_sale_price == Decimal("53.34")


def test_actions_for_one_product_are_evaluated_sequentially_in_batch_order() -> None:
    product = make_product(price="100", sale_price="80", on_sale=True)
    result = validate(
        [
            {"type": "set_sale_price", "product_id": PRODUCT_ID, "price": "60"},
            {"type": "set_base_price", "product_id": PRODUCT_ID, "price": "70"},
        ],
        [product],
    )

    assert [evaluation.status for evaluation in result.evaluations] == [
        SellerActionEvaluationStatus.VALID,
        SellerActionEvaluationStatus.VALID,
    ]
    assert result.evaluations[0].new_sale_price == Decimal("60.00")
    assert result.evaluations[1].current_sale_price == Decimal("60")
    assert result.evaluations[1].new_base_price == Decimal("70.00")


def test_create_product_action_is_valid_when_backend_required_fields_are_present() -> None:
    result = validate(
        [
            {
                "type": "create_product",
                "name": "Grain-free cat food",
                "description": "A complete deterministic test description.",
                "category": "food",
                "petType": "cat",
                "price": "19.99",
                "stock": 10,
            }
        ],
        [],
    )

    evaluation = result.evaluations[0]
    assert evaluation.status == SellerActionEvaluationStatus.VALID
    assert evaluation.product_id is None
    assert evaluation.new_base_price == Decimal("19.99")
    assert evaluation.new_stock == 10
    assert issue_codes(evaluation, "warnings") == ["missing_product_images"]


@pytest.mark.parametrize(
    ("role", "approved"),
    [("customer", True), ("seller", False), ("veterinary", True), ("admin", True)],
)
def test_seller_action_validation_fails_closed_for_non_approved_sellers(role, approved) -> None:
    with pytest.raises(PolicyViolationError, match="approved seller"):
        validate(
            [{"type": "set_stock", "product_id": PRODUCT_ID, "quantity": 5}],
            [make_product()],
            user=seller_user(role=role, approved=approved),
        )


def test_cross_seller_product_is_blocked_without_exposing_current_product_values() -> None:
    product = make_product(seller_id=OTHER_SELLER_ID, stock=44, price="999")
    evaluation = validate_single(
        {"type": "set_stock", "product_id": PRODUCT_ID, "quantity": 1},
        product,
    )

    assert evaluation.status == SellerActionEvaluationStatus.BLOCKED
    assert issue_codes(evaluation, "blocking_issues") == ["cross_seller_product"]
    assert evaluation.current_stock is None
    assert evaluation.current_base_price is None
    assert evaluation.new_stock is None


def test_product_absent_from_seller_scoped_read_is_blocked_before_preview() -> None:
    evaluation = validate_single(
        {"type": "set_stock", "product_id": PRODUCT_ID, "quantity": 1},
        make_product(product_id=oid(99)),
    )

    assert evaluation.status == SellerActionEvaluationStatus.BLOCKED
    assert issue_codes(evaluation, "blocking_issues") == ["product_not_in_seller_catalog"]


def test_stock_adjustments_cannot_go_negative_or_exceed_the_stock_limit() -> None:
    negative = validate_single(
        {"type": "adjust_stock", "product_id": PRODUCT_ID, "delta": -3},
        make_product(stock=2),
    )
    overflow = validate_single(
        {"type": "adjust_stock", "product_id": PRODUCT_ID, "delta": 2},
        make_product(stock=999_999),
    )

    assert negative.status == SellerActionEvaluationStatus.BLOCKED
    assert issue_codes(negative, "blocking_issues") == ["negative_resulting_stock"]
    assert negative.new_stock == -1
    assert overflow.status == SellerActionEvaluationStatus.BLOCKED
    assert issue_codes(overflow, "blocking_issues") == ["stock_limit_exceeded"]
    assert overflow.new_stock == 1_000_001


def test_inconsistent_sale_data_is_surfaced_even_for_stock_edits() -> None:
    product = make_product(price="100", sale_price=None, on_sale=True, stock=4)
    evaluation = validate_single(
        {"type": "adjust_stock", "product_id": PRODUCT_ID, "delta": 1},
        product,
    )

    assert evaluation.status == SellerActionEvaluationStatus.VALID
    assert evaluation.new_stock == 5
    assert "inconsistent_sale_data" in issue_codes(evaluation, "warnings")


def test_relative_stock_adjustment_requires_current_stock_but_exact_set_can_repair_it() -> None:
    product = make_product(stock=None)

    adjust = validate_single(
        {"type": "adjust_stock", "product_id": PRODUCT_ID, "delta": 1},
        product,
    )
    exact_set = validate_single(
        {"type": "set_stock", "product_id": PRODUCT_ID, "quantity": 5},
        product,
    )

    assert adjust.status == SellerActionEvaluationStatus.BLOCKED
    assert issue_codes(adjust, "blocking_issues") == ["current_stock_unavailable"]
    assert exact_set.status == SellerActionEvaluationStatus.VALID
    assert exact_set.new_stock == 5


def test_sale_price_edit_on_non_sale_product_requires_clarification() -> None:
    product = make_product(price="100", on_sale=False)

    exact = validate_single(
        {"type": "set_sale_price", "product_id": PRODUCT_ID, "price": "80"},
        product,
    )
    relative = validate_single(
        {"type": "adjust_sale_price_amount", "product_id": PRODUCT_ID, "amount": "-5"},
        product,
    )

    for evaluation in (exact, relative):
        assert evaluation.status == SellerActionEvaluationStatus.CLARIFICATION_REQUIRED
        assert issue_codes(evaluation, "clarification_issues") == ["sale_edit_requires_existing_sale"]
        assert evaluation.new_sale_price is None


def test_sale_price_must_be_positive_and_below_base_price() -> None:
    product = make_product(price="100", sale_price="80", on_sale=True)

    equal = validate_single(
        {"type": "set_sale_price", "product_id": PRODUCT_ID, "price": "100"},
        product,
    )
    too_high = validate_single(
        {"type": "adjust_sale_price_amount", "product_id": PRODUCT_ID, "amount": "25"},
        product,
    )
    too_low = validate_single(
        {"type": "adjust_sale_price_amount", "product_id": PRODUCT_ID, "amount": "-85"},
        product,
    )

    for evaluation in (equal, too_high, too_low):
        assert evaluation.status == SellerActionEvaluationStatus.BLOCKED
        assert issue_codes(evaluation, "blocking_issues") == ["invalid_resulting_sale_price"]


def test_exact_sale_price_can_repair_inconsistent_sale_data_with_a_warning() -> None:
    products = [
        make_product(price="100", sale_price=None, on_sale=True),
        make_product(price="100", sale_price="120", on_sale=True),
        make_product(price="100", sale_price="0", on_sale=True),
        make_product(price="100", sale_price="-5", on_sale=True),
    ]

    for product in products:
        evaluation = validate_single(
            {"type": "set_sale_price", "product_id": PRODUCT_ID, "price": "75"},
            product,
        )
        assert evaluation.status == SellerActionEvaluationStatus.VALID
        assert evaluation.new_sale_price == Decimal("75.00")
        assert "inconsistent_sale_data" in issue_codes(evaluation, "warnings")


def test_relative_sale_adjustment_requires_consistent_current_sale_price() -> None:
    products = [
        make_product(price="100", sale_price=None, on_sale=True),
        make_product(price="100", sale_price="120", on_sale=True),
        make_product(price="100", sale_price="0", on_sale=True),
        make_product(price="100", sale_price="-5", on_sale=True),
    ]

    for product in products:
        evaluation = validate_single(
            {"type": "adjust_sale_price_percent", "product_id": PRODUCT_ID, "percent": "-10"},
            product,
        )
        assert evaluation.status == SellerActionEvaluationStatus.CLARIFICATION_REQUIRED
        assert issue_codes(evaluation, "clarification_issues") == ["current_sale_price_inconsistent"]


@pytest.mark.parametrize(
    "action",
    [
        {"type": "set_base_price", "product_id": PRODUCT_ID, "price": "75"},
        {"type": "adjust_base_price_amount", "product_id": PRODUCT_ID, "amount": "-30"},
        {"type": "adjust_base_price_percent", "product_id": PRODUCT_ID, "percent": "-30"},
    ],
)
def test_base_price_edit_is_blocked_when_existing_sale_would_not_be_below_new_base(action) -> None:
    product = make_product(price="100", sale_price="80", on_sale=True)
    evaluation = validate_single(action, product)

    assert evaluation.status == SellerActionEvaluationStatus.BLOCKED
    assert issue_codes(evaluation, "blocking_issues") == ["sale_price_would_not_be_below_base"]
    assert evaluation.new_base_price < Decimal("80")


def test_base_price_edit_with_missing_sale_data_is_allowed_but_warned() -> None:
    product = make_product(price="100", sale_price=None, on_sale=True)
    evaluation = validate_single(
        {"type": "set_base_price", "product_id": PRODUCT_ID, "price": "90"},
        product,
    )

    assert evaluation.status == SellerActionEvaluationStatus.VALID
    assert evaluation.new_base_price == Decimal("90.00")
    assert "inconsistent_sale_data" in issue_codes(evaluation, "warnings")


def test_relative_base_price_adjustment_requires_valid_current_base_price() -> None:
    product = make_product(price=None, on_sale=False)

    adjust = validate_single(
        {"type": "adjust_base_price_amount", "product_id": PRODUCT_ID, "amount": "5"},
        product,
    )
    exact_set = validate_single(
        {"type": "set_base_price", "product_id": PRODUCT_ID, "price": "50"},
        product,
    )

    assert adjust.status == SellerActionEvaluationStatus.BLOCKED
    assert issue_codes(adjust, "blocking_issues") == ["current_base_price_unavailable"]
    assert exact_set.status == SellerActionEvaluationStatus.VALID
    assert exact_set.new_base_price == Decimal("50.00")


@pytest.mark.parametrize("sale_price", ["0", "-5"])
def test_base_price_edit_is_blocked_while_existing_sale_price_is_not_positive(sale_price: str) -> None:
    product = make_product(price="100", sale_price=sale_price, on_sale=True)
    evaluation = validate_single(
        {"type": "set_base_price", "product_id": PRODUCT_ID, "price": "90"},
        product,
    )

    assert evaluation.status == SellerActionEvaluationStatus.BLOCKED
    assert issue_codes(evaluation, "blocking_issues") == ["existing_sale_price_not_positive"]
    assert "inconsistent_sale_data" in issue_codes(evaluation, "warnings")


def test_base_price_adjustment_cannot_produce_zero_or_negative_price() -> None:
    negative = validate_single(
        {"type": "adjust_base_price_amount", "product_id": PRODUCT_ID, "amount": "-150"},
        make_product(price="100"),
    )
    rounded_to_zero = validate_single(
        {"type": "adjust_base_price_percent", "product_id": PRODUCT_ID, "percent": "-99.999"},
        make_product(price="1"),
    )

    for evaluation in (negative, rounded_to_zero):
        assert evaluation.status == SellerActionEvaluationStatus.BLOCKED
        assert issue_codes(evaluation, "blocking_issues") == ["invalid_resulting_base_price"]


def test_sale_price_adjustment_cannot_exceed_the_money_limit() -> None:
    product = make_product(
        price="20000000000",
        sale_price="9999999999.99",
        on_sale=True,
    )
    evaluation = validate_single(
        {"type": "adjust_sale_price_amount", "product_id": PRODUCT_ID, "amount": "1"},
        product,
    )

    assert evaluation.status == SellerActionEvaluationStatus.BLOCKED
    assert issue_codes(evaluation, "blocking_issues") == ["invalid_resulting_sale_price"]
    assert evaluation.new_sale_price == Decimal("10000000000.99")


def test_base_price_adjustment_cannot_exceed_the_money_limit() -> None:
    evaluation = validate_single(
        {"type": "adjust_base_price_percent", "product_id": PRODUCT_ID, "percent": "1"},
        make_product(price="9999999999.99"),
    )

    assert evaluation.status == SellerActionEvaluationStatus.BLOCKED
    assert issue_codes(evaluation, "blocking_issues") == ["invalid_resulting_base_price"]
    assert evaluation.new_base_price == Decimal("10099999999.99")


def test_dependent_action_is_not_evaluated_after_same_product_failure() -> None:
    result = validate(
        [
            {"type": "adjust_stock", "product_id": PRODUCT_ID, "delta": -20},
            {"type": "set_stock", "product_id": PRODUCT_ID, "quantity": 5},
        ],
        [make_product(stock=10)],
    )

    assert result.evaluations[0].status == SellerActionEvaluationStatus.BLOCKED
    assert result.evaluations[1].status == SellerActionEvaluationStatus.BLOCKED
    assert issue_codes(result.evaluations[1], "blocking_issues") == ["dependent_action_not_evaluated"]


def test_batch_validation_enforces_non_empty_and_maximum_batch_size() -> None:
    with pytest.raises(PolicyViolationError, match="at least one"):
        validate([], [make_product()])

    actions = [
        {"type": "set_stock", "product_id": PRODUCT_ID, "quantity": 1},
        {"type": "set_stock", "product_id": PRODUCT_ID, "quantity": 2},
    ]
    with pytest.raises(PolicyViolationError, match="exceeds limit"):
        validate(actions, [make_product()], max_batch_size=1)


def test_product_ids_are_canonicalized_to_lowercase_after_schema_validation() -> None:
    actions = parse_seller_actions(
        [
            {
                "type": "set_stock",
                "product_id": f" {PRODUCT_ID.upper()} ",
                "quantity": 1,
            }
        ]
    )

    assert actions[0].product_id == PRODUCT_ID


def test_forbidden_unknown_actions_extra_fields_and_malformed_ids_fail_schema_validation() -> None:
    forbidden_cases = [
        [{"type": "delete_product", "product_id": PRODUCT_ID}],
        [
            {
                "type": "set_stock",
                "product_id": PRODUCT_ID,
                "quantity": 1,
                "featured": True,
            }
        ],
        [{"type": "set_stock", "product_id": "not-a-mongo-object-id", "quantity": 1}],
    ]

    for actions in forbidden_cases:
        with pytest.raises(PolicyViolationError):
            parse_seller_actions(actions)
