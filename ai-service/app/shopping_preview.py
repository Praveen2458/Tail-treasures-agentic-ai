from dataclasses import dataclass
from decimal import Decimal
from typing import List, Optional, Sequence, Tuple

from app.policies.actions import CartFillAction, CartMergeItemAction, OperationPreview, PreviewChange
from app.policies.validation import round_money
from app.schemas.products import SellerProductSummary
from app.schemas.shopping import (
    CartItemSnapshot,
    CartProposalItem,
    CartSnapshot,
    IngredientSafetyStatus,
    ShoppingCartProposal,
    ShoppingConstraints,
)
from app.schemas.storage import OperationItemInput
from app.shopping_selection import ingredient_status_for_product


@dataclass
class PreparedShoppingOperation:
    preview: OperationPreview
    action_payload: dict
    items: List[OperationItemInput]
    operation_type: str = "cart_fill"


def build_shopping_cart_proposal(
    products: Sequence[SellerProductSummary],
    *,
    constraints: ShoppingConstraints,
    cart: CartSnapshot,
    uncertain_excluded_names: Optional[List[str]] = None,
    allergen_excluded_names: Optional[List[str]] = None,
) -> Tuple[Optional[ShoppingCartProposal], Optional[str]]:
    """Build exact quantity deltas against the current cart without writing anything."""

    proposal_items: List[CartProposalItem] = []
    problems: List[str] = []
    for product in products:
        matching = cart.valid_items_for_product(product.id)
        if len(matching) > 1:
            problems.append(f"{product.name.content}: the current cart has duplicate rows for this product, so the merge cannot be made safely.")
            continue

        cart_item = matching[0] if matching else None
        baseline = cart_item.quantity if cart_item is not None else 0
        baseline_unit_price = cart_item.unit_price if cart_item is not None else None
        if constraints.quantity_is_additive:
            delta = constraints.quantity_per_item
            target = baseline + delta
        else:
            target = constraints.quantity_per_item
            delta = target - baseline
        expected_price = round_money(product.effective_price or Decimal("0"))

        if delta <= 0:
            problems.append(
                f"{product.name.content}: the cart already has quantity {baseline}, which meets or exceeds the requested target {constraints.quantity_per_item}; reductions are not supported."
            )
            continue

        if product.stock is None or product.stock < target:
            problems.append(
                f"{product.name.content}: stock {product.stock if product.stock is not None else 'unknown'} cannot satisfy target cart quantity {target}."
            )
            continue
        if target > 100:
            problems.append(f"{product.name.content}: target cart quantity {target} exceeds the safe per-product limit.")
            continue
        if baseline > 0 and (baseline_unit_price is None or baseline_unit_price <= 0):
            problems.append(f"{product.name.content}: the existing cart row has missing or invalid unit-price data, so a fresh manual cart correction is required.")
            continue
        if expected_price <= 0:
            problems.append(f"{product.name.content}: current effective price is missing or invalid.")
            continue

        ingredient_status = ingredient_status_for_product(product, constraints)
        if ingredient_status == IngredientSafetyStatus.CONFLICT:
            problems.append(f"{product.name.content}: catalog text conflicts with the stated allergy constraint.")
            continue
        if ingredient_status == IngredientSafetyStatus.UNKNOWN and not constraints.allow_unknown_ingredients:
            problems.append(f"{product.name.content}: ingredient information is uncertain, so it cannot be silently added.")
            continue

        rationale = _recommendation_reason(product, ingredient_status)
        proposal_items.append(
            CartProposalItem(
                product=product,
                delta_quantity=delta,
                baseline_quantity=baseline,
                baseline_unit_price=baseline_unit_price,
                target_quantity=target,
                expected_unit_price=expected_price,
                ingredient_status=ingredient_status,
                rationale=rationale,
            )
        )

    if problems:
        return None, " ".join(problems)
    if not proposal_items:
        return None, "No safe products were available for the cart proposal."

    proposed_subtotal = round_money(
        sum(item.expected_unit_price * item.delta_quantity for item in proposal_items)
    )
    if constraints.budget is not None and proposed_subtotal > constraints.budget:
        return None, (
            f"The proposal subtotal ₹{_money_text(proposed_subtotal)} exceeds the stated proposed-items budget "
            f"₹{_money_text(constraints.budget)}. No approval preview was created."
        )

    warnings = [
        "Budget means only the subtotal of newly proposed items before tax and shipping; existing cart items, tax, and shipping are not included unless you explicitly account for them at checkout.",
        "Ingredient safety is inferred only from unstructured catalog text. It is not a veterinary or medical guarantee.",
        "Tax and shipping are calculated by the marketplace at checkout and are not included in the proposed-items budget.",
    ]
    if constraints.pet_age:
        warnings.append(
            "Pet age was recorded for transparency, but the catalog has no structured age-suitability field; product selection cannot guarantee age appropriateness."
        )
    uncertain_excluded_names = uncertain_excluded_names or []
    allergen_excluded_names = allergen_excluded_names or []
    if uncertain_excluded_names:
        warnings.append(
            "Uncertain-ingredient products excluded by default: " + ", ".join(uncertain_excluded_names[:5]) + "."
        )
    if allergen_excluded_names:
        warnings.append(
            "Known allergy-conflict products excluded: " + ", ".join(allergen_excluded_names[:5]) + "."
        )
    accepted_unknown = [
        item.product.name.content
        for item in proposal_items
        if item.ingredient_status == IngredientSafetyStatus.UNKNOWN
    ]
    if accepted_unknown:
        warnings.append(
            "You explicitly accepted unknown ingredient uncertainty for: " + ", ".join(accepted_unknown[:5]) + "."
        )
    if cart.malformed_item_count:
        warnings.append("The existing cart contains malformed rows; affected target rows may require a fresh preview if they conflict.")

    proposal = ShoppingCartProposal(
        items=proposal_items,
        constraints=constraints,
        proposed_subtotal=proposed_subtotal,
        warnings=warnings,
        uncertain_product_names=uncertain_excluded_names,
        allergen_conflict_product_names=allergen_excluded_names,
    )
    return proposal, None


def prepare_shopping_operation(
    proposal: ShoppingCartProposal,
    *,
    cart: CartSnapshot,
) -> PreparedShoppingOperation:
    changes: List[PreviewChange] = []
    action_items: List[CartMergeItemAction] = []
    operation_items: List[OperationItemInput] = []
    price_refresh_impact = Decimal("0")

    for item in proposal.items:
        product = item.product
        existing_price_impact = Decimal("0")
        if item.baseline_quantity and item.baseline_unit_price is not None:
            existing_price_impact = round_money(
                (item.expected_unit_price - item.baseline_unit_price) * item.baseline_quantity
            )
        price_refresh_impact += existing_price_impact
        price_refresh_warning = None
        if item.baseline_quantity:
            price_refresh_warning = (
                f"existing cart price is refreshed by the backend add route; existing-quantity cost impact ₹{_money_text(existing_price_impact)}"
            )
        warning = "; ".join(
            part for part in (_item_warning(item), price_refresh_warning) if part
        ) or None
        changes.append(
            PreviewChange(
                target_id=product.id,
                target_name=product.name.content,
                field="cart merge",
                old_value={
                    "cart_quantity": item.baseline_quantity,
                    "unit_price": _decimal_json(item.baseline_unit_price) if item.baseline_quantity else None,
                },
                new_value={
                    "cart_quantity": item.target_quantity,
                    "delta_quantity": item.delta_quantity,
                    "unit_price": _decimal_json(item.expected_unit_price),
                    "added_line_subtotal": _decimal_json(round_money(item.expected_unit_price * item.delta_quantity)),
                    "existing_quantity_price_adjustment": _decimal_json(round_money(existing_price_impact)),
                    "remaining_stock": product.stock - item.target_quantity if product.stock is not None else None,
                },
                warning=warning,
            )
        )

        merge_action = CartMergeItemAction(
            type="cart_merge_item",
            product_id=product.id,
            delta_quantity=item.delta_quantity,
            target_quantity=item.target_quantity,
            expected_unit_price=item.expected_unit_price,
        )
        action_items.append(merge_action)
        operation_items.append(
            OperationItemInput(
                target_id=product.id,
                action=merge_action.model_dump(mode="json"),
                before={
                    "cart_quantity": item.baseline_quantity,
                    "cart_unit_price": _decimal_json(item.baseline_unit_price) if item.baseline_quantity else None,
                    "product_stock": product.stock,
                    "product_price": _decimal_json(product.price),
                    "product_sale_price": _decimal_json(product.sale_price),
                    "product_on_sale": product.on_sale,
                    "product_category": product.category,
                    "product_pet_type": product.pet_type,
                    "effective_price": _decimal_json(item.expected_unit_price),
                    "sale_state": product.sale_state.value,
                },
            )
        )

    fill_action = CartFillAction(
        type="cart_fill",
        budget=proposal.constraints.budget,
        items=action_items,
    )
    action_payload = fill_action.model_dump(mode="json")
    item_names = ", ".join(item.product.name.content for item in proposal.items[:4])
    if len(proposal.items) > 4:
        item_names += f", and {len(proposal.items) - 4} more"
    current_subtotal = cart.subtotal
    if current_subtotal is None and not cart.items:
        current_subtotal = Decimal("0")
    projected_subtotal = None
    if current_subtotal is not None:
        projected_subtotal = round_money(current_subtotal + proposal.proposed_subtotal + price_refresh_impact)

    summary = (
        f"Proposed cart merge for {len(proposal.items)} product(s): {item_names}. "
        f"Proposed-new-items subtotal is ₹{_money_text(proposal.proposed_subtotal)} before tax and shipping."
    )
    if projected_subtotal is not None:
        summary += (
            f" Current cart subtotal is ₹{_money_text(current_subtotal)}; projected cart item subtotal after this merge "
            f"is ₹{_money_text(projected_subtotal)} before tax and shipping."
        )
    else:
        summary += " The existing cart subtotal is malformed, so the projected combined subtotal cannot be stated exactly."
    if proposal.constraints.budget is not None:
        summary += f" Budget: ₹{_money_text(proposal.constraints.budget)}."

    warnings = list(proposal.warnings)
    if price_refresh_impact:
        warnings.append(
            f"Backend cart addition refreshes the unit price of existing rows; total existing-cart cost impact is ₹{_money_text(price_refresh_impact)} in addition to the newly added items."
        )
    if projected_subtotal is None:
        warnings.append("Projected combined cart subtotal could not be computed exactly from the current backend cart response.")

    preview = OperationPreview(
        summary=summary,
        changes=changes,
        warnings=warnings,
        metadata={
            "operation_kind": "shopping_cart_merge",
            "proposed_subtotal": _decimal_json(proposal.proposed_subtotal),
            "budget": _decimal_json(proposal.constraints.budget),
            "budget_meaning": "proposed new items subtotal before tax and shipping",
            "budget_basis": "new_items_subtotal_before_tax_shipping",
            "checkout_note": "The concierge does not place orders or handle payment; continue checkout manually after approval.",
            "pet_type": proposal.constraints.pet_type,
            "pet_age": proposal.constraints.pet_age,
            "categories": list(proposal.constraints.categories),
            "allergens": list(proposal.constraints.allergens),
            "quantity_per_item": proposal.constraints.quantity_per_item,
            "quantity_semantics": "additive_delta" if proposal.constraints.quantity_is_additive else "desired_final_quantity_per_product",
            "allow_unknown_ingredients": proposal.constraints.allow_unknown_ingredients,
            "existing_cart_item_count": len(cart.items),
            "existing_cart_subtotal": _decimal_json(current_subtotal),
            "projected_cart_subtotal_before_tax_shipping": _decimal_json(projected_subtotal),
            "existing_cart_price_refresh_impact": _decimal_json(round_money(price_refresh_impact)),
            "uncertain_products_excluded": proposal.uncertain_product_names[:10],
            "allergy_conflicts_excluded": proposal.allergen_conflict_product_names[:10],
        },
    )
    return PreparedShoppingOperation(
        preview=preview,
        action_payload=action_payload,
        items=operation_items,
    )


def format_cart_snapshot(cart: CartSnapshot) -> str:
    if not cart.items:
        return "Your cart is currently empty."
    lines = ["Current cart:"]
    for item in cart.items[:10]:
        name = item.name.content if item.name else "Unknown product"
        quantity = item.quantity if item.quantity is not None else "unknown quantity"
        price = f"₹{_money_text(item.unit_price)}" if item.unit_price is not None else "unknown price"
        lines.append(f"- {name}: quantity {quantity}, unit price {price}")
    if len(cart.items) > 10:
        lines.append(f"- … {len(cart.items) - 10} more item(s)")
    if cart.subtotal is not None:
        lines.append(f"Subtotal: ₹{_money_text(cart.subtotal)}")
    if cart.tax is not None:
        lines.append(f"Tax: ₹{_money_text(cart.tax)}")
    if cart.shipping is not None:
        lines.append(f"Shipping: ₹{_money_text(cart.shipping)}")
    if cart.total is not None:
        lines.append(f"Total: ₹{_money_text(cart.total)}")
    if cart.malformed_item_count:
        lines.append("Some cart rows were malformed and are shown only conservatively.")
    return "\n".join(lines)


def _recommendation_reason(product: SellerProductSummary, status: IngredientSafetyStatus) -> str:
    reasons = []
    if product.category is not None:
        reasons.append(f"matches {product.category}")
    if product.pet_type is not None:
        reasons.append(f"for {product.pet_type}")
    if status == IngredientSafetyStatus.SAFE_TEXT_DERIVED:
        reasons.append("ingredient text did not conflict")
    elif status == IngredientSafetyStatus.UNKNOWN:
        reasons.append("ingredients uncertain and explicitly accepted")
    return ", ".join(reasons)


def _item_warning(item: CartProposalItem) -> Optional[str]:
    if item.ingredient_status == IngredientSafetyStatus.UNKNOWN:
        return "ingredient information is uncertain; included only because uncertainty was explicitly accepted"
    if item.ingredient_status == IngredientSafetyStatus.SAFE_TEXT_DERIVED:
        return "allergy check is text-derived, not a guarantee"
    return None


def _decimal_json(value: Optional[Decimal]) -> Optional[str]:
    if value is None:
        return None
    return format(round_money(value), "f")


def _money_text(value: Optional[Decimal]) -> str:
    if value is None:
        return "0.00"
    return format(round_money(value), "f")
