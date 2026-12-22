import re
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Dict, List, Optional, Sequence, Tuple

from app.policies.validation import round_money
from app.schemas.catalog import ProductCategory
from app.schemas.products import ProductSaleState, SellerProductSummary
from app.schemas.shopping import (
    IngredientAssessment,
    IngredientSafetyStatus,
    ShoppingConstraints,
)

_ALLERGY_SENSITIVE_CATEGORIES = {"food", "health"}
_VALID_PRICE_STATES = {ProductSaleState.NOT_ON_SALE, ProductSaleState.VALID_SALE}


@dataclass
class ProductSelectionOutcome:
    selected: List[SellerProductSummary] = field(default_factory=list)
    uncertain_excluded_names: List[str] = field(default_factory=list)
    allergen_excluded_names: List[str] = field(default_factory=list)
    invalid_excluded_count: int = 0
    missing_categories: List[ProductCategory] = field(default_factory=list)
    cheapest_total: Optional[Decimal] = None
    ingredient_statuses: Dict[str, IngredientSafetyStatus] = field(default_factory=dict)
    failure_reason: Optional[str] = None


def assess_ingredient_safety(
    product: SellerProductSummary,
    allergens: Sequence[str],
) -> Tuple[IngredientSafetyStatus, List[IngredientAssessment]]:
    """Conservatively classify allergy risk from unstructured catalog text.

    This is not medical or veterinary evidence. It only distinguishes explicit
    text-derived conflicts, explicit/list-based absence, and missing information.
    """

    if not allergens or product.category not in _ALLERGY_SENSITIVE_CATEGORIES:
        return IngredientSafetyStatus.NOT_APPLICABLE, []

    text = _normalize_text(f"{product.name.content} {product.description.content}")
    assessments = []
    for allergen in allergens:
        assessments.append(_assess_one_allergen(text, allergen))

    if any(item.status == IngredientSafetyStatus.CONFLICT for item in assessments):
        return IngredientSafetyStatus.CONFLICT, assessments
    if any(item.status == IngredientSafetyStatus.UNKNOWN for item in assessments):
        return IngredientSafetyStatus.UNKNOWN, assessments
    return IngredientSafetyStatus.SAFE_TEXT_DERIVED, assessments


def filter_purchasable_products(
    products: Sequence[SellerProductSummary],
    constraints: ShoppingConstraints,
) -> ProductSelectionOutcome:
    outcome = ProductSelectionOutcome()
    for product in products:
        if not _is_purchasable_product(product):
            outcome.invalid_excluded_count += 1
            continue

        status, _ = assess_ingredient_safety(product, constraints.allergens)
        outcome.ingredient_statuses[product.id] = status
        if status == IngredientSafetyStatus.CONFLICT:
            outcome.allergen_excluded_names.append(product.name.content)
            continue
        if status == IngredientSafetyStatus.UNKNOWN and not constraints.allow_unknown_ingredients:
            outcome.uncertain_excluded_names.append(product.name.content)
            continue
        outcome.selected.append(product)
    return outcome


def select_products_for_constraints(
    products: Sequence[SellerProductSummary],
    constraints: ShoppingConstraints,
    *,
    excluded_product_ids: Optional[Sequence[str]] = None,
) -> ProductSelectionOutcome:
    outcome = filter_purchasable_products(products, constraints)
    candidates = outcome.selected
    outcome.selected = []
    excluded_ids = {pid.lower() for pid in (excluded_product_ids or ())}

    if constraints.search and not constraints.requested_items:
        needle = constraints.search.casefold()
        candidates = [
            product
            for product in candidates
            if needle in f"{product.name.content} {product.description.content}".casefold()
        ]
    if constraints.pet_type is not None:
        candidates = [
            product
            for product in candidates
            if product.pet_type in {constraints.pet_type, "all"}
        ]

    chosen: List[SellerProductSummary] = []
    chosen_ids: set[str] = set()
    missing: List[ProductCategory] = []

    if constraints.requested_items:
        age_term = constraints.pet_age if constraints.pet_age in {"puppy", "kitten", "senior"} else None
        for req in constraints.requested_items:
            slot_candidates = [p for p in candidates if p.category == req.category and p.id not in chosen_ids]
            if req.keywords:
                kw_matches = [p for p in slot_candidates if _matches_keywords(p, req.keywords)]
                if not kw_matches:
                    # Also check across all categories if the keyword uniquely identifies a product
                    # (e.g. "puppy" or "orthopedic bed").
                    kw_matches = [
                        p for p in candidates if p.id not in chosen_ids and _matches_keywords(p, req.keywords)
                    ]
                slot_candidates = kw_matches
            # Prefer life-stage matches (e.g. "kitten wet food" -> Kitten Gravy Pouches) when present.
            if age_term and req.category in {"food", "health"}:
                age_matches = [p for p in slot_candidates if _matches_keywords(p, [age_term])]
                if age_matches:
                    slot_candidates = age_matches
            # Prefer items NOT already in cart when building a fresh proposal.
            fresh_candidates = [p for p in slot_candidates if p.id not in excluded_ids]
            prefer_meals = req.label == "food"
            best = _best_product(
                fresh_candidates or slot_candidates,
                constraints.pet_type,
                req.keywords,
                prefer_meals=prefer_meals,
            )
            if best is None:
                if req.category not in missing:
                    missing.append(req.category)
            else:
                chosen.append(best)
                chosen_ids.add(best.id)
    elif constraints.categories:
        for category in constraints.categories:
            category_candidates = [
                product for product in candidates if product.category == category and product.id not in chosen_ids
            ]
            fresh_candidates = [p for p in category_candidates if p.id not in excluded_ids]
            best = _best_product(fresh_candidates or category_candidates, constraints.pet_type)
            if best is None:
                missing.append(category)
            else:
                chosen.append(best)
                chosen_ids.add(best.id)
    else:
        fresh_candidates = [p for p in candidates if p.id not in excluded_ids]
        best = _best_product(fresh_candidates or candidates, constraints.pet_type)
        if best is not None:
            chosen.append(best)

    outcome.selected = _deduplicate_products(chosen)
    outcome.missing_categories = missing
    if outcome.selected:
        outcome.cheapest_total = round_money(
            sum(
                (product.effective_price or Decimal("0")) * constraints.quantity_per_item
                for product in outcome.selected
            )
        )
    if not outcome.selected:
        outcome.failure_reason = "No safe in-stock products matched the stated needs."
    elif missing:
        outcome.failure_reason = "Some requested product categories had no safe in-stock matches."
    return outcome


def resolve_explicit_product(
    products: Sequence[SellerProductSummary],
    constraints: ShoppingConstraints,
) -> Tuple[Optional[SellerProductSummary], Optional[str], List[SellerProductSummary]]:
    """Resolve explicit id/name and return product, ambiguity error, and safe candidates."""

    filtered = filter_purchasable_products(products, constraints)
    candidates = filtered.selected
    if constraints.explicit_product_id:
        for product in candidates:
            if product.id == constraints.explicit_product_id:
                return product, None, candidates
        return None, "That product is missing, out of stock, unsafe for the stated allergy constraint, or not purchasable.", candidates

    search = (constraints.explicit_product_search or "").casefold().strip()
    if not search:
        return None, "Tell me which product to include.", candidates
    exact = [product for product in candidates if product.name.content.casefold() == search]
    if len(exact) == 1:
        return exact[0], None, candidates
    partial = [product for product in candidates if search in product.name.content.casefold()]
    if len(partial) == 1:
        return partial[0], None, candidates
    if len(exact) > 1 or len(partial) > 1:
        return None, "That product name matches multiple purchasable products. Please use the exact product name or product id.", candidates
    return None, "I could not find that product as a safe in-stock catalog match.", candidates


def ingredient_status_for_product(
    product: SellerProductSummary,
    constraints: ShoppingConstraints,
) -> IngredientSafetyStatus:
    status, _ = assess_ingredient_safety(product, constraints.allergens)
    return status


def _assess_one_allergen(text: str, allergen: str) -> IngredientAssessment:
    allergen = _normalize_text(allergen)
    term = _flexible_term_pattern(allergen)
    negative_patterns = [
        rf"\b(?:contains\s+)?no\s+{term}\b",
        rf"\b{term}\s*[- ]\s*free\b",
        rf"\bfree\s+of\s+{term}\b",
        rf"\bwithout\s+{term}\b",
    ]

    masked = text
    explicit_negative = False
    for pattern in negative_patterns:
        for match in list(re.finditer(pattern, masked)):
            prefix = masked[max(0, match.start() - 16) : match.start()]
            if re.search(r"\b(?:not|never|isn't|isnt)\s*$", prefix):
                continue
            explicit_negative = True
            masked = masked[: match.start()] + " " + masked[match.end() :]
            break

    if re.search(rf"\b{term}\b", masked):
        return IngredientAssessment(
            allergen=allergen,
            status=IngredientSafetyStatus.CONFLICT,
            evidence="allergen term appears in catalog text",
        )

    has_ingredient_evidence = _has_positive_ingredient_evidence(text)
    if explicit_negative:
        return IngredientAssessment(
            allergen=allergen,
            status=IngredientSafetyStatus.SAFE_TEXT_DERIVED,
            evidence="catalog text explicitly claims the allergen is absent",
        )
    if has_ingredient_evidence:
        return IngredientAssessment(
            allergen=allergen,
            status=IngredientSafetyStatus.SAFE_TEXT_DERIVED,
            evidence="ingredient text is present and the allergen was not found",
        )
    return IngredientAssessment(
        allergen=allergen,
        status=IngredientSafetyStatus.UNKNOWN,
        evidence="catalog text does not provide enough ingredient information",
    )


def _has_positive_ingredient_evidence(text: str) -> bool:
    explicitly_missing = bool(
        re.search(r"\b(?:no|without|missing)\s+(?:an?\s+)?ingredient\s+(?:list|information)\b", text)
        or re.search(r"\bingredient\s+(?:list|information)\s+(?:is\s+)?(?:not\s+provided|unavailable|missing)\b", text)
        or re.search(r"\b(?:does|did)\s+not\s+(?:provide|list)\s+ingredients?\b", text)
        or re.search(r"\bingredients?\s*:\s*(?:not\s+provided|unavailable|unknown)\b", text)
    )
    if explicitly_missing:
        return False
    return bool(
        re.search(r"\bingredients?\s*:\s*", text)
        or re.search(r"\bingredients?\s+(?:include|includes|contain|contains)\b", text)
        or re.search(r"\bingredient\s+list\s+(?:includes|contains|lists|shows)\b", text)
        or re.search(r"\bmade\s+with\b", text)
    )


def _is_purchasable_product(product: SellerProductSummary) -> bool:
    return (
        product.stock is not None
        and product.stock > 0
        and product.effective_price is not None
        and product.effective_price > 0
        and product.sale_state in _VALID_PRICE_STATES
        and product.category is not None
        and product.pet_type is not None
    )


def _matches_keywords(product: SellerProductSummary, keywords: Sequence[str]) -> bool:
    name_text = product.name.content.casefold()
    full_text = f"{product.name.content} {product.description.content}".casefold()
    return any(kw.casefold() in name_text or kw.casefold() in full_text for kw in keywords if kw)


def _best_product(
    products: Sequence[SellerProductSummary],
    pet_type,
    keywords: Optional[Sequence[str]] = None,
    *,
    prefer_meals: bool = False,
) -> Optional[SellerProductSummary]:
    if not products:
        return None

    def sort_key(product: SellerProductSummary):
        name_text = product.name.content.casefold()
        kw_in_name = 0 if (keywords and any(kw.casefold() in name_text for kw in keywords if kw)) else 1
        # When the customer asked for generic "food" (not treats/biscuits), prefer full meals/kibble/wet food.
        is_treat = (
            1
            if (prefer_meals and any(w in name_text for w in ("treat", "biscuit", "cookie", "snack")))
            else 0
        )
        exact_pet = 0 if pet_type is not None and product.pet_type == pet_type else 1
        rating = product.average_rating or Decimal("0")
        return (
            kw_in_name,
            is_treat,
            exact_pet,
            product.effective_price or Decimal("999999999"),
            -rating,
            product.id,
        )

    return sorted(products, key=sort_key)[0]


def _deduplicate_products(products: Sequence[SellerProductSummary]) -> List[SellerProductSummary]:
    result = []
    seen = set()
    for product in products:
        if product.id in seen:
            continue
        seen.add(product.id)
        result.append(product)
    return result


def _normalize_text(value: str) -> str:
    return " ".join(value.casefold().split())


def _flexible_term_pattern(term: str) -> str:
    words = [re.escape(word) for word in term.split() if word]
    return r"\s+".join(words)

