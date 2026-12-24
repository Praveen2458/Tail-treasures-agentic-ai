from dataclasses import dataclass
from decimal import Decimal
from enum import Enum
from typing import Any, List, Optional, Sequence

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError

from app.policies.actions import (
    AdjustBasePriceAmountAction,
    AdjustBasePricePercentAction,
    AdjustSalePriceAmountAction,
    AdjustSalePricePercentAction,
    AdjustStockAction,
    CreateProductAction,
    DisableSaleAction,
    EnableSaleAction,
    SellerAction,
    SetBasePriceAction,
    SetSalePriceAction,
    SetStockAction,
)
from app.policies.validation import PolicyViolationError, round_money, validate_action_batch
from app.schemas.auth import CurrentUser
from app.schemas.products import (
    ProductSaleState,
    SellerProductSummary,
    classify_product_sale_state,
)

_MAX_STOCK = 1_000_000
_MAX_MONEY = Decimal("9999999999.99")
_SELLER_ACTION_LIST_ADAPTER = TypeAdapter(List[SellerAction])


class SellerActionEvaluationStatus(str, Enum):
    VALID = "valid"
    BLOCKED = "blocked"
    CLARIFICATION_REQUIRED = "clarification_required"


class SellerActionIssue(BaseModel):
    model_config = ConfigDict(extra="forbid")

    code: str = Field(min_length=1, max_length=80)
    message: str = Field(min_length=1, max_length=500)


class SellerActionEvaluation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action_index: int = Field(ge=0)
    action_type: str
    product_id: Optional[str] = None
    status: SellerActionEvaluationStatus
    current_stock: Optional[int] = None
    new_stock: Optional[int] = None
    current_base_price: Optional[Decimal] = None
    new_base_price: Optional[Decimal] = None
    current_sale_price: Optional[Decimal] = None
    new_sale_price: Optional[Decimal] = None
    current_on_sale: Optional[bool] = None
    new_on_sale: Optional[bool] = None
    blocking_issues: List[SellerActionIssue] = Field(default_factory=list)
    clarification_issues: List[SellerActionIssue] = Field(default_factory=list)
    warnings: List[SellerActionIssue] = Field(default_factory=list)


class SellerActionBatchValidation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    actions: List[SellerAction]
    evaluations: List[SellerActionEvaluation]
    max_batch_size: int = Field(gt=0)

    @property
    def valid_evaluations(self) -> List[SellerActionEvaluation]:
        return [
            evaluation
            for evaluation in self.evaluations
            if evaluation.status == SellerActionEvaluationStatus.VALID
        ]

    @property
    def has_previewable_actions(self) -> bool:
        return bool(self.valid_evaluations)

    @property
    def has_blocked_items(self) -> bool:
        return any(
            evaluation.status == SellerActionEvaluationStatus.BLOCKED
            for evaluation in self.evaluations
        )

    @property
    def requires_clarification(self) -> bool:
        return any(
            evaluation.status == SellerActionEvaluationStatus.CLARIFICATION_REQUIRED
            for evaluation in self.evaluations
        )


@dataclass
class _MutableProductState:
    stock: Optional[int]
    base_price: Optional[Decimal]
    sale_price: Optional[Decimal]
    on_sale: bool

    @classmethod
    def from_product(cls, product: SellerProductSummary) -> "_MutableProductState":
        return cls(
            stock=product.stock,
            base_price=product.price,
            sale_price=product.sale_price,
            on_sale=product.on_sale,
        )


def parse_seller_actions(payload: Any) -> List[SellerAction]:
    try:
        parsed = _SELLER_ACTION_LIST_ADAPTER.validate_python(payload)
    except ValidationError as exc:
        raise PolicyViolationError(_pydantic_error_reasons(exc)) from exc

    normalized: List[SellerAction] = []
    for action in parsed:
        if isinstance(action, CreateProductAction):
            normalized.append(action)
        else:
            normalized.append(action.model_copy(update={"product_id": action.product_id.lower()}))
    return normalized


def validate_seller_action_batch(
    *,
    user: CurrentUser,
    actions: Sequence[SellerAction],
    products: Sequence[SellerProductSummary],
    max_batch_size: int,
) -> SellerActionBatchValidation:
    if user.role != "seller" or not user.is_approved:
        raise PolicyViolationError(["seller catalog actions require an approved seller account"])
    if max_batch_size < 1:
        raise PolicyViolationError(["max_batch_size must be positive"])

    parsed_actions = parse_seller_actions(list(actions))
    validate_action_batch(parsed_actions, max_batch_size=max_batch_size)

    product_map = {product.id.lower(): product for product in products}
    state_map = {}
    unevaluated_product_ids = set()
    evaluations: List[SellerActionEvaluation] = []

    for index, action in enumerate(parsed_actions):
        if isinstance(action, CreateProductAction):
            evaluations.append(_evaluate_create_product(index, action))
            continue

        product_id = action.product_id.lower()
        if product_id in unevaluated_product_ids:
            evaluations.append(
                _blocked_evaluation(
                    index=index,
                    action_type=action.type,
                    product_id=product_id,
                    code="dependent_action_not_evaluated",
                    message=(
                        "An earlier action for the same product was blocked or requires clarification, "
                        "so this dependent action was not evaluated."
                    ),
                )
            )
            continue

        product = product_map.get(product_id)
        if product is None:
            evaluations.append(
                _blocked_evaluation(
                    index=index,
                    action_type=action.type,
                    product_id=product_id,
                    code="product_not_in_seller_catalog",
                    message=(
                        "Product was not present in the seller-scoped catalog data. "
                        "Refresh the catalog and clarify the product selection before previewing."
                    ),
                )
            )
            continue

        if product.seller_id.lower() != user.id.lower():
            evaluations.append(
                _blocked_evaluation(
                    index=index,
                    action_type=action.type,
                    product_id=product_id,
                    code="cross_seller_product",
                    message="Product belongs to a different seller and cannot be previewed or modified.",
                )
            )
            continue

        state = state_map.get(product_id)
        if state is None:
            state = _MutableProductState.from_product(product)
            state_map[product_id] = state

        evaluation = _evaluate_update_action(index=index, action=action, state=state)
        evaluations.append(evaluation)
        if evaluation.status == SellerActionEvaluationStatus.VALID:
            _apply_evaluation_to_state(state, evaluation)
        else:
            unevaluated_product_ids.add(product_id)

    return SellerActionBatchValidation(
        actions=parsed_actions,
        evaluations=evaluations,
        max_batch_size=max_batch_size,
    )


def _evaluate_create_product(index: int, action: CreateProductAction) -> SellerActionEvaluation:
    return SellerActionEvaluation(
        action_index=index,
        action_type=action.type,
        status=SellerActionEvaluationStatus.VALID,
        new_stock=action.stock,
        new_base_price=round_money(action.price),
        warnings=[
            _issue(
                "missing_product_images",
                "Product images are not supported in this v1 flow; the listing will be created without images.",
            )
        ],
    )


def _evaluate_update_action(
    *,
    index: int,
    action: SellerAction,
    state: _MutableProductState,
) -> SellerActionEvaluation:
    current_stock = state.stock
    current_base_price = state.base_price
    current_sale_price = state.sale_price
    current_on_sale = state.on_sale
    new_stock: Optional[int] = None
    new_base_price: Optional[Decimal] = None
    new_sale_price: Optional[Decimal] = None
    new_on_sale: Optional[bool] = None
    blocking_issues: List[SellerActionIssue] = []
    clarification_issues: List[SellerActionIssue] = []
    warnings = _sale_data_warnings(state)

    if isinstance(action, SetStockAction):
        new_stock = action.quantity
    elif isinstance(action, AdjustStockAction):
        if state.stock is None:
            blocking_issues.append(
                _issue(
                    "current_stock_unavailable",
                    "Current stock is unavailable or malformed, so a relative stock adjustment cannot be previewed.",
                )
            )
        else:
            new_stock = state.stock + action.delta
            if new_stock < 0:
                blocking_issues.append(
                    _issue("negative_resulting_stock", "Resulting stock cannot be negative.")
                )
            elif new_stock > _MAX_STOCK:
                blocking_issues.append(
                    _issue(
                        "stock_limit_exceeded",
                        f"Resulting stock exceeds the maximum of {_MAX_STOCK}.",
                    )
                )
    elif isinstance(action, SetBasePriceAction):
        new_base_price = round_money(action.price)
        blocking_issues.extend(_validate_resulting_base_price(state, new_base_price))
    elif isinstance(action, (AdjustBasePriceAmountAction, AdjustBasePricePercentAction)):
        if state.base_price is None or state.base_price <= 0:
            blocking_issues.append(
                _issue(
                    "current_base_price_unavailable",
                    "Current base price is unavailable or invalid, so a relative price adjustment cannot be previewed.",
                )
            )
        else:
            if isinstance(action, AdjustBasePriceAmountAction):
                new_base_price = round_money(state.base_price + action.amount)
            else:
                new_base_price = _adjust_money_by_percent(state.base_price, action.percent)
            blocking_issues.extend(_validate_resulting_base_price(state, new_base_price))
    elif isinstance(action, SetSalePriceAction):
        sale_issue = _validate_sale_edit_target(state)
        if sale_issue is not None:
            clarification_issues.append(sale_issue)
        elif state.base_price is None or state.base_price <= 0:
            blocking_issues.append(
                _issue(
                    "current_base_price_unavailable",
                    "Current base price is unavailable or invalid, so sale-price validity cannot be checked.",
                )
            )
        else:
            new_sale_price = round_money(action.price)
            new_sale_price = round_money(new_sale_price)
            blocking_issues.extend(_validate_resulting_sale_price(state.base_price, new_sale_price))
    elif isinstance(action, EnableSaleAction):
        if state.base_price is None or state.base_price <= 0:
            blocking_issues.append(
                _issue(
                    "current_base_price_unavailable",
                    "Current base price is unavailable or invalid, so sale-price validity cannot be checked.",
                )
            )
        else:
            candidate_sale = round_money(action.sale_price)
            sale_errors = _validate_resulting_sale_price(state.base_price, candidate_sale)
            if sale_errors:
                blocking_issues.extend(sale_errors)
            else:
                new_on_sale = True
                new_sale_price = candidate_sale
    elif isinstance(action, DisableSaleAction):
        if not state.on_sale:
            base_label = f"₹{state.base_price}" if state.base_price is not None else "unknown"
            clarification_issues.append(
                _issue(
                    "product_not_on_sale",
                    f"This product is not currently on sale (base price {base_label}).",
                )
            )
        else:
            new_on_sale = False
            new_sale_price = None
            new_base_price = state.base_price
    elif isinstance(action, (AdjustSalePriceAmountAction, AdjustSalePricePercentAction)):
        sale_issue = _validate_sale_edit_target(state)
        if sale_issue is not None:
            clarification_issues.append(sale_issue)
        elif state.base_price is None or state.base_price <= 0:
            blocking_issues.append(
                _issue(
                    "current_base_price_unavailable",
                    "Current base price is unavailable or invalid, so sale-price validity cannot be checked.",
                )
            )
        elif (
            state.sale_price is None
            or state.sale_price <= 0
            or state.sale_price >= state.base_price
        ):
            clarification_issues.append(
                _issue(
                    "current_sale_price_inconsistent",
                    "The existing sale price is missing or inconsistent. Specify an exact new sale price instead of a relative adjustment.",
                )
            )
        else:
            if isinstance(action, AdjustSalePriceAmountAction):
                new_sale_price = round_money(state.sale_price + action.amount)
            else:
                new_sale_price = _adjust_money_by_percent(state.sale_price, action.percent)
            new_sale_price = round_money(new_sale_price)
            blocking_issues.extend(_validate_resulting_sale_price(state.base_price, new_sale_price))
    elif isinstance(action, EnableSaleAction):
        if state.base_price is None or state.base_price <= 0:
            blocking_issues.append(
                _issue(
                    "current_base_price_unavailable",
                    "Current base price is unavailable or invalid, so sale-price validity cannot be checked.",
                )
            )
        else:
            candidate_sale = round_money(action.sale_price)
            sale_errors = _validate_resulting_sale_price(state.base_price, candidate_sale)
            if sale_errors:
                blocking_issues.extend(sale_errors)
            else:
                new_on_sale = True
                new_sale_price = candidate_sale
    elif isinstance(action, DisableSaleAction):
        if not state.on_sale:
            base_label = f"₹{state.base_price}" if state.base_price is not None else "unknown"
            clarification_issues.append(
                _issue(
                    "product_not_on_sale",
                    f"This product is not currently on sale (base price {base_label}).",
                )
            )
        else:
            new_on_sale = False
            new_sale_price = None
            new_base_price = state.base_price

    if blocking_issues:
        status = SellerActionEvaluationStatus.BLOCKED
    elif clarification_issues:
        status = SellerActionEvaluationStatus.CLARIFICATION_REQUIRED
    else:
        status = SellerActionEvaluationStatus.VALID

    return SellerActionEvaluation(
        action_index=index,
        action_type=action.type,
        product_id=action.product_id.lower(),
        status=status,
        current_stock=current_stock,
        new_stock=new_stock,
        current_base_price=current_base_price,
        new_base_price=new_base_price,
        current_sale_price=current_sale_price,
        new_sale_price=new_sale_price,
        current_on_sale=current_on_sale,
        new_on_sale=new_on_sale,
        blocking_issues=blocking_issues,
        clarification_issues=clarification_issues,
        warnings=warnings,
    )


def _validate_resulting_base_price(
    state: _MutableProductState,
    new_base_price: Decimal,
) -> List[SellerActionIssue]:
    issues: List[SellerActionIssue] = []
    if new_base_price <= 0 or new_base_price > _MAX_MONEY:
        issues.append(
            _issue(
                "invalid_resulting_base_price",
                f"Resulting base price must be positive and no greater than {_MAX_MONEY}.",
            )
        )
    elif state.on_sale and state.sale_price is not None and state.sale_price <= 0:
        issues.append(
            _issue(
                "existing_sale_price_not_positive",
                "The existing sale price is not positive. Repair it with an exact sale-price action before changing the base price.",
            )
        )
    elif (
        state.on_sale
        and state.sale_price is not None
        and state.sale_price >= new_base_price
    ):
        issues.append(
            _issue(
                "sale_price_would_not_be_below_base",
                "The existing sale price would be greater than or equal to the new base price.",
            )
        )
    return issues


def _validate_resulting_sale_price(
    base_price: Decimal,
    new_sale_price: Decimal,
) -> List[SellerActionIssue]:
    if new_sale_price <= 0 or new_sale_price >= base_price or new_sale_price > _MAX_MONEY:
        return [
            _issue(
                "invalid_resulting_sale_price",
                f"Sale price must be positive, below the base price, and no greater than {_MAX_MONEY}.",
            )
        ]
    return []


def _validate_sale_edit_target(state: _MutableProductState) -> Optional[SellerActionIssue]:
    if state.on_sale:
        return None
    return _issue(
        "sale_edit_requires_existing_sale",
        "This product is not marked onSale. Clarify whether the seller intended a base-price edit; enabling sales is outside v1.",
    )


def _sale_data_warnings(state: _MutableProductState) -> List[SellerActionIssue]:
    sale_state = classify_product_sale_state(
        price=state.base_price,
        sale_price=state.sale_price,
        on_sale=state.on_sale,
    )
    if not state.on_sale or sale_state == ProductSaleState.VALID_SALE:
        return []
    return [
        _issue(
            "inconsistent_sale_data",
            f"Before this action, the product's sale data is inconsistent ({sale_state.value}).",
        )
    ]


def _adjust_money_by_percent(value: Decimal, percent: Decimal) -> Decimal:
    return round_money(value * (Decimal("100") + percent) / Decimal("100"))


def _apply_evaluation_to_state(
    state: _MutableProductState,
    evaluation: SellerActionEvaluation,
) -> None:
    if evaluation.new_stock is not None:
        state.stock = evaluation.new_stock
    if evaluation.new_base_price is not None:
        state.base_price = evaluation.new_base_price
    if evaluation.new_sale_price is not None:
        state.sale_price = evaluation.new_sale_price
    if evaluation.new_on_sale is not None:
        state.on_sale = evaluation.new_on_sale
        if not evaluation.new_on_sale:
            state.sale_price = None


def _blocked_evaluation(
    *,
    index: int,
    action_type: str,
    product_id: str,
    code: str,
    message: str,
) -> SellerActionEvaluation:
    return SellerActionEvaluation(
        action_index=index,
        action_type=action_type,
        product_id=product_id,
        status=SellerActionEvaluationStatus.BLOCKED,
        blocking_issues=[_issue(code, message)],
    )


def _issue(code: str, message: str) -> SellerActionIssue:
    return SellerActionIssue(code=code, message=message)


def _pydantic_error_reasons(exc: ValidationError, *, limit: int = 12) -> List[str]:
    reasons = []
    errors = exc.errors()
    for error in errors[:limit]:
        location = ".".join(str(part) for part in error.get("loc", ())) or "action"
        reasons.append(f"{location}: {error.get('msg', 'invalid seller action')}")
    if len(errors) > limit:
        reasons.append(f"and {len(errors) - limit} additional validation errors")
    return reasons or ["invalid seller action batch"]
