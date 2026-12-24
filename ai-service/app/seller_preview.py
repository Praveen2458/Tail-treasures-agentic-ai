from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Dict, List, Optional

from app.policies.actions import CreateProductAction, OperationPreview, OperationType, PreviewChange
from app.policies.seller_actions import (
    SellerActionBatchValidation,
    SellerActionEvaluation,
    SellerActionEvaluationStatus,
)
from app.schemas.products import SellerProductSummary
from app.schemas.storage import OperationItemInput


@dataclass
class PreparedSellerOperation:
    preview: OperationPreview
    action_payload: Dict[str, Any]
    items: List[OperationItemInput]
    operation_type: str


class SellerPreviewError(ValueError):
    pass


def prepare_seller_operation(
    validation: SellerActionBatchValidation,
    *,
    products: List[SellerProductSummary],
) -> PreparedSellerOperation:
    """Convert fully validated actions into display-safe exact previews and ledger input."""

    invalid = [
        evaluation
        for evaluation in validation.evaluations
        if evaluation.status != SellerActionEvaluationStatus.VALID
    ]
    if invalid:
        raise SellerPreviewError("only fully valid seller action batches can be previewed")
    if len(validation.actions) != len(validation.evaluations):
        raise SellerPreviewError("seller validation output is incomplete")

    product_map = {product.id.lower(): product for product in products}
    changes: List[PreviewChange] = []
    items: List[OperationItemInput] = []
    serialized_actions: List[Dict[str, Any]] = []
    warnings: List[str] = []
    product_ids = set()
    create_count = 0

    for action, evaluation in zip(validation.actions, validation.evaluations):
        action_data = action.model_dump(mode="json", by_alias=True, exclude_none=True)
        serialized_actions.append(action_data)
        warning_texts = [issue.message for issue in evaluation.warnings]
        warnings.extend(warning_texts)

        if isinstance(action, CreateProductAction):
            create_count += 1
            target_id = f"new_product_{evaluation.action_index + 1}"
            new_value = {
                "name": action.name,
                "description": action.description,
                "category": action.category,
                "petType": action.pet_type,
                "price": _decimal_string(action.price),
                "stock": action.stock,
            }
            changes.append(
                PreviewChange(
                    target_id=target_id,
                    target_name=action.name,
                    field="create_product",
                    old_value=None,
                    new_value=new_value,
                    warning=None,
                )
            )
            items.append(
                OperationItemInput(
                    target_id=target_id,
                    action=action_data,
                    before=None,
                )
            )
            continue

        assert evaluation.product_id is not None
        product_id = evaluation.product_id.lower()
        product_ids.add(product_id)
        product = product_map.get(product_id)
        if product is None:
            raise SellerPreviewError(f"validated product {product_id} is missing from preview catalog data")

        field, old_value, new_value = _change_values(evaluation)
        before = _before_snapshot(evaluation, product)
        changes.append(
            PreviewChange(
                target_id=product_id,
                target_name=product.name.content,
                field=field,
                old_value=old_value,
                new_value=new_value,
                warning="; ".join(warning_texts) if warning_texts else None,
            )
        )
        items.append(
            OperationItemInput(
                target_id=product_id,
                action=action_data,
                before=before,
            )
        )

    operation_type = (
        OperationType.SELLER_CREATE_PRODUCT.value
        if create_count == len(serialized_actions)
        else OperationType.SELLER_BULK_UPDATE.value
    )
    if create_count:
        summary = f"Create {create_count} new product listing(s)."
    else:
        target_word = "product" if len(product_ids) == 1 else "products"
        summary = f"Apply {len(serialized_actions)} catalog change(s) across {len(product_ids)} {target_word}."

    preview = OperationPreview(
        summary=summary,
        changes=changes,
        warnings=list(dict.fromkeys(warnings)),
        metadata={
            "action_count": len(serialized_actions),
            "product_count": len(product_ids),
            "create_count": create_count,
            "validation": "seller_action_policy_v1",
            "execution": "exact_previewed_values_only",
        },
    )
    return PreparedSellerOperation(
        preview=preview,
        action_payload={"schema_version": 1, "actions": serialized_actions},
        items=items,
        operation_type=operation_type,
    )


def _change_values(evaluation: SellerActionEvaluation) -> tuple[str, Any, Any]:
    action_type = evaluation.action_type
    if action_type in {"set_stock", "adjust_stock"}:
        return "stock", evaluation.current_stock, evaluation.new_stock
    if action_type in {"set_base_price", "adjust_base_price_amount", "adjust_base_price_percent"}:
        return (
            "base_price",
            _decimal_string(evaluation.current_base_price),
            _decimal_string(evaluation.new_base_price),
        )
    if action_type in {"set_sale_price", "adjust_sale_price_amount", "adjust_sale_price_percent"}:
        return (
            "sale_price",
            _decimal_string(evaluation.current_sale_price),
            _decimal_string(evaluation.new_sale_price),
        )
    if action_type == "enable_sale":
        old_label = (
            f"On sale at ₹{_decimal_string(evaluation.current_sale_price)} (base ₹{_decimal_string(evaluation.current_base_price)})"
            if evaluation.current_on_sale
            else f"Not on sale (base ₹{_decimal_string(evaluation.current_base_price)})"
        )
        new_label = f"On sale at ₹{_decimal_string(evaluation.new_sale_price)} (base ₹{_decimal_string(evaluation.current_base_price)})"
        return "enable_sale", old_label, new_label
    if action_type == "disable_sale":
        old_sale = (
            f"₹{_decimal_string(evaluation.current_sale_price)}"
            if evaluation.current_sale_price is not None
            else "unset"
        )
        old_label = f"On sale at {old_sale} (base ₹{_decimal_string(evaluation.current_base_price)})"
        new_label = f"Not on sale (original price ₹{_decimal_string(evaluation.current_base_price)})"
        return "disable_sale", old_label, new_label
    raise SellerPreviewError(f"unsupported seller preview action type {action_type}")


def _before_snapshot(
    evaluation: SellerActionEvaluation,
    product: SellerProductSummary,
) -> Dict[str, Any]:
    return {
        "stock": evaluation.current_stock,
        "price": _decimal_string(evaluation.current_base_price),
        "salePrice": _decimal_string(evaluation.current_sale_price),
        "onSale": product.on_sale,
    }


def _decimal_string(value: Optional[Decimal]) -> Optional[str]:
    if value is None:
        return None
    return format(value, "f")
