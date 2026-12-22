import json
from decimal import Decimal

import pytest

from app.llm.fake import FakeLLMProvider
from app.schemas.products import ProductSaleState
from app.schemas.shopping import IngredientSafetyStatus, ShoppingConstraints, ShoppingIntentType
from app.shopping_interpreter import ShoppingRequestInterpreter, interpret_shopping_request_rules, parse_shopping_constraints
from app.shopping_selection import assess_ingredient_safety, filter_purchasable_products, select_products_for_constraints
from app.tools.seller_products import SellerProductReadTools


def oid(number: int) -> str:
    return f"65f{number:021x}"


def product(
    number: int,
    *,
    name="Dog Food",
    description="Ingredients: salmon, rice, vegetables.",
    category="food",
    pet_type="dog",
    price="300",
    sale_price=None,
    on_sale=False,
    stock=5,
    rating="4.0",
):
    raw = {
        "_id": oid(number),
        "seller": {"_id": oid(1)},
        "name": name,
        "description": description,
        "category": category,
        "petType": pet_type,
        "price": float(Decimal(price)),
        "salePrice": float(Decimal(sale_price)) if sale_price is not None else None,
        "onSale": on_sale,
        "stock": stock,
        "averageRating": float(Decimal(rating)),
        "totalReviews": 1,
        "reviews": [],
    }
    sanitized = SellerProductReadTools.sanitize_product(raw)
    assert sanitized is not None
    return sanitized


def test_structured_beagle_allergy_budget_example_is_cart_proposal() -> None:
    result = interpret_shopping_request_rules("2-year-old beagle, chicken allergy, ₹3000")

    assert result.kind == ShoppingIntentType.CART_PROPOSAL
    assert result.constraints.pet_type == "dog"
    assert result.constraints.pet_age == "2-year-old"
    assert result.constraints.categories == ["food"]
    assert result.constraints.budget == Decimal("3000")
    assert result.constraints.allergens == ["chicken"]


def test_multiple_allergens_in_natural_lists_are_all_extracted() -> None:
    cases = [
        "2-year-old beagle, allergic to chicken and grain, ₹3000",
        "2-year-old beagle, allergic to chicken, grain, ₹3000",
        "2-year-old beagle, chicken and grain allergy, ₹3000",
        "i need food for my dog, no chicken or grain, budget 1000",
    ]

    for text in cases:
        constraints = parse_shopping_constraints(text)
        assert constraints.allergens == ["chicken", "grain"], text
        assert constraints.search is None


def test_single_allergy_after_with_is_still_extracted() -> None:
    constraints = parse_shopping_constraints(
        "i need food for my dog with chicken allergy and a toy under 1000"
    )

    assert constraints.allergens == ["chicken"]
    assert constraints.categories == ["food", "toys"]
    assert constraints.search is None


def test_second_allergen_is_enforced_even_when_first_is_absent() -> None:
    grain_product = product(1, description="Ingredients: salmon, rice, grain.")
    constraints = parse_shopping_constraints("dog food, allergic to chicken and grain, budget 500")

    status, _ = assess_ingredient_safety(grain_product, constraints.allergens)

    assert constraints.allergens == ["chicken", "grain"]
    assert status == IngredientSafetyStatus.CONFLICT


def test_pet_and_budget_without_any_need_still_requires_clarification() -> None:
    result = interpret_shopping_request_rules("dog, budget ₹1000")

    assert result.kind == ShoppingIntentType.CLARIFICATION
    assert "product need" in (result.clarification_question or "")


def test_search_and_proposal_intents_are_distinguished() -> None:
    search = interpret_shopping_request_rules("find dog food under ₹500")
    proposal = interpret_shopping_request_rules("propose a cart for my cat: food and toys under ₹1200")

    assert search.kind == ShoppingIntentType.PRODUCT_SEARCH
    assert search.constraints.budget == Decimal("500")
    assert proposal.kind == ShoppingIntentType.CART_PROPOSAL
    assert proposal.constraints.categories == ["food", "toys"]


def test_explicit_product_id_does_not_create_contradictory_name_selector() -> None:
    product_id = oid(42)
    result = interpret_shopping_request_rules(f"add product {product_id} to my cart")

    assert result.kind == ShoppingIntentType.CART_PROPOSAL
    assert result.constraints.explicit_product_id == product_id
    assert result.constraints.explicit_product_search is None


def test_checkout_and_removal_are_unsupported_before_model_fallback() -> None:
    checkout = interpret_shopping_request_rules("checkout and pay now")
    removal = interpret_shopping_request_rules("clear my cart")

    assert checkout.kind == ShoppingIntentType.UNSUPPORTED
    assert removal.kind == ShoppingIntentType.UNSUPPORTED
    assert "checkout" in (checkout.refusal_reason or "").lower()
    assert "additions" in (removal.refusal_reason or "")


@pytest.mark.asyncio
async def test_constraint_followup_merges_with_previous_shopping_request() -> None:
    interpreter = ShoppingRequestInterpreter(FakeLLMProvider())
    conversation = [
        {"role": "user", "content": "2-year-old beagle, chicken allergy"},
        {"role": "assistant", "content": "What budget should I use?"},
    ]

    result = await interpreter.interpret("₹3000", conversation=conversation)

    assert result.kind == ShoppingIntentType.CART_PROPOSAL
    assert result.constraints.pet_type == "dog"
    assert result.constraints.budget == Decimal("3000")
    assert result.constraints.allergens == ["chicken"]


@pytest.mark.asyncio
async def test_model_fallback_cannot_invent_explicit_product_or_additive_quantity() -> None:
    payload = {
        "intent": "cart_proposal",
        "constraints": {
            "pet_type": "dog",
            "categories": ["food"],
            "budget": 1000,
            "quantity_per_item": 2,
            "quantity_is_additive": True,
            "explicit_product_id": oid(99),
        },
    }
    interpreter = ShoppingRequestInterpreter(FakeLLMProvider([json.dumps(payload)]))

    result = await interpreter.interpret("help me shop for something suitable")

    assert result.kind == ShoppingIntentType.CART_PROPOSAL
    assert result.source == "llm"
    assert result.constraints.explicit_product_id is None
    assert result.constraints.explicit_product_search is None
    assert result.constraints.quantity_is_additive is False


def test_out_of_range_quantity_requires_clarification_instead_of_clamping() -> None:
    for quantity in (0, 11, 99):
        result = interpret_shopping_request_rules(
            f"i need food for my dog, budget 1000, allergic to chicken, quantity {quantity}"
        )
        assert result.kind == ShoppingIntentType.CLARIFICATION
        assert "between 1 and 10" in (result.clarification_question or "")

    explicit = interpret_shopping_request_rules("add Mystery Dog Food to my cart quantity 99")
    assert explicit.kind == ShoppingIntentType.CLARIFICATION
    assert "between 1 and 10" in (explicit.clarification_question or "")


def test_quantity_and_unknown_acceptance_do_not_pollute_search_constraints() -> None:
    constraints = parse_shopping_constraints(
        "i need food for my dog, budget 300, allergic to chicken, quantity 2, i accept unknown ingredients"
    )

    assert constraints.quantity_per_item == 2
    assert constraints.allow_unknown_ingredients is True
    assert constraints.search is None


def test_ingredient_assessment_is_conservative_and_text_derived() -> None:
    chicken = product(1, description="Ingredients: chicken, rice.")
    safe = product(2, description="Ingredients: salmon, rice.")
    negative = product(3, description="Chicken-free food with rice.")
    unknown = product(4, description="A complete and balanced food.")
    toy_unknown = product(5, description="No ingredient detail.", category="toys")
    explicitly_missing = product(6, description="Dry food. No ingredient list is provided.")
    positive_list = product(7, description="The ingredient list includes salmon, rice, and vitamins.")

    chicken_status, _ = assess_ingredient_safety(chicken, ["chicken"])
    safe_status, _ = assess_ingredient_safety(safe, ["chicken"])
    negative_status, _ = assess_ingredient_safety(negative, ["chicken"])
    unknown_status, _ = assess_ingredient_safety(unknown, ["chicken"])
    toy_status, _ = assess_ingredient_safety(toy_unknown, ["chicken"])
    missing_status, _ = assess_ingredient_safety(explicitly_missing, ["chicken"])
    positive_list_status, _ = assess_ingredient_safety(positive_list, ["chicken"])

    assert chicken_status == IngredientSafetyStatus.CONFLICT
    assert safe_status == IngredientSafetyStatus.SAFE_TEXT_DERIVED
    assert negative_status == IngredientSafetyStatus.SAFE_TEXT_DERIVED
    assert unknown_status == IngredientSafetyStatus.UNKNOWN
    assert toy_status == IngredientSafetyStatus.NOT_APPLICABLE
    assert missing_status == IngredientSafetyStatus.UNKNOWN
    assert positive_list_status == IngredientSafetyStatus.SAFE_TEXT_DERIVED


def test_filter_excludes_conflict_unknown_out_of_stock_and_invalid_sale_state() -> None:
    constraints = ShoppingConstraints(allergens=["chicken"])
    products = [
        product(1, name="Chicken", description="Ingredients: chicken."),
        product(2, name="Unknown", description="A complete food."),
        product(3, name="Out", stock=0),
        product(4, name="Invalid sale", on_sale=True, sale_price=None),
        product(5, name="Safe"),
    ]

    outcome = filter_purchasable_products(products, constraints)

    assert [item.name.content for item in outcome.selected] == ["Safe"]
    assert outcome.allergen_excluded_names == ["Chicken"]
    assert outcome.uncertain_excluded_names == ["Unknown"]
    assert outcome.invalid_excluded_count == 2


def test_unknown_ingredients_can_be_included_only_when_explicitly_accepted() -> None:
    unknown = product(1, name="Unknown", description="A complete food.")
    constraints = ShoppingConstraints(allergens=["chicken"], allow_unknown_ingredients=True)

    outcome = filter_purchasable_products([unknown], constraints)

    assert [item.id for item in outcome.selected] == [unknown.id]
    assert outcome.ingredient_statuses[unknown.id] == IngredientSafetyStatus.UNKNOWN


def test_selection_uses_effective_sale_price_for_budget() -> None:
    sale_product = product(
        1,
        name="Sale Food",
        price="500",
        sale_price="250",
        on_sale=True,
    )
    constraints = ShoppingConstraints(
        pet_type="dog",
        categories=["food"],
        budget=Decimal("300"),
        allergens=["chicken"],
    )

    outcome = select_products_for_constraints([sale_product], constraints)

    assert outcome.failure_reason is None
    assert outcome.selected[0].id == sale_product.id
    assert outcome.cheapest_total == Decimal("250.00")
    assert sale_product.sale_state == ProductSaleState.VALID_SALE


def test_selection_prefers_exact_pet_type_then_cheapest_price() -> None:
    exact_expensive = product(1, name="Exact", pet_type="dog", price="400")
    all_pet_cheap = product(2, name="All pet", pet_type="all", price="100")
    constraints = ShoppingConstraints(pet_type="dog", categories=["food"], budget=Decimal("500"))

    outcome = select_products_for_constraints([all_pet_cheap, exact_expensive], constraints)

    assert outcome.selected[0].id == exact_expensive.id


def test_selection_keeps_cheapest_total_informational_until_cart_deltas_are_known() -> None:
    food = product(1, name="Food", category="food", price="300")
    toy = product(2, name="Toy", category="toys", price="250")
    constraints = ShoppingConstraints(
        pet_type="dog",
        categories=["food", "toys"],
        budget=Decimal("400"),
    )

    outcome = select_products_for_constraints([food, toy], constraints)

    assert outcome.failure_reason is None
    assert len(outcome.selected) == 2
    assert outcome.cheapest_total == Decimal("550.00")


def test_selection_never_chooses_wrong_pet_product_even_if_scan_input_is_broad() -> None:
    cat_food = product(1, name="Cat food", pet_type="cat", price="100")
    constraints = ShoppingConstraints(pet_type="dog", categories=["food"], budget=Decimal("500"))

    outcome = select_products_for_constraints([cat_food], constraints)

    assert outcome.selected == []
    assert outcome.failure_reason is not None


def test_negated_free_claim_is_not_treated_as_allergy_safe() -> None:
    misleading = product(1, description="This is not chicken-free food.")
    status, _ = assess_ingredient_safety(misleading, ["chicken"])

    assert status == IngredientSafetyStatus.CONFLICT


async def test_multiturn_followup_strips_filler_and_carries_context() -> None:
    interpreter = ShoppingRequestInterpreter(FakeLLMProvider())
    convo = [
        {"role": "user", "content": "add some food to my cart"},
        {"role": "assistant", "content": "What pet type and budget?"},
    ]

    r1 = await interpreter.interpret("i have a dog and my budget is 1500", conversation=convo)
    assert r1.kind == ShoppingIntentType.CART_PROPOSAL
    assert r1.constraints.pet_type == "dog"
    assert r1.constraints.categories == ["food"]
    assert r1.constraints.budget == Decimal("1500")
    assert r1.constraints.search is None

    convo.extend([
        {"role": "user", "content": "i have a dog and my budget is 1500"},
        {"role": "assistant", "content": "..."},
    ])
    r2 = await interpreter.interpret("ok add any dog food", conversation=convo)
    assert r2.kind == ShoppingIntentType.CART_PROPOSAL
    assert r2.constraints.pet_type == "dog"
    assert r2.constraints.categories == ["food"]
    assert r2.constraints.budget == Decimal("1500")
    assert r2.constraints.search is None

    convo.extend([
        {"role": "user", "content": "ok add any dog food"},
        {"role": "assistant", "content": "..."},
    ])
    r3 = await interpreter.interpret("3000", conversation=convo)
    assert r3.kind == ShoppingIntentType.CART_PROPOSAL
    assert r3.constraints.pet_type == "dog"
    assert r3.constraints.categories == ["food"]
    assert r3.constraints.budget == Decimal("3000")

    convo.extend([
        {"role": "user", "content": "3000"},
        {"role": "assistant", "content": "..."},
    ])
    r4 = await interpreter.interpret("add a bowl and a toy too i will increase the budget to 4500", conversation=convo)
    assert r4.kind == ShoppingIntentType.CART_PROPOSAL
    assert r4.constraints.pet_type == "dog"
    assert set(r4.constraints.categories) == {"accessories", "toys"}
    assert r4.constraints.budget == Decimal("4500")
    assert r4.constraints.search is None


def test_generic_category_add_to_cart_uses_category_proposal() -> None:
    result = interpret_shopping_request_rules("add some dog food under 1500 to my cart")
    assert result.kind == ShoppingIntentType.CART_PROPOSAL
    assert result.constraints.explicit_product_search is None
    assert result.constraints.pet_type == "dog"
    assert result.constraints.categories == ["food"]
    assert result.constraints.budget == Decimal("1500")


def test_typos_currency_words_and_pronouns_do_not_poison_search() -> None:
    r1 = interpret_shopping_request_rules("add food,bowl,toy for a dog withing 5000 rupees")
    assert r1.kind == ShoppingIntentType.CART_PROPOSAL
    assert r1.constraints.pet_type == "dog"
    assert set(r1.constraints.categories) == {"food", "accessories", "toys"}
    assert r1.constraints.budget == Decimal("5000")
    assert r1.constraints.search is None

    r2 = interpret_shopping_request_rules("add them to cart")
    assert r2.kind == ShoppingIntentType.CLARIFICATION
    assert r2.constraints.explicit_product_search is None

    r3 = interpret_shopping_request_rules("add any alteranatives to cart")
    assert r3.kind == ShoppingIntentType.CLARIFICATION
    assert r3.constraints.explicit_product_search is None


def test_item_slots_separate_same_category_items_and_avoid_cart_duplicates() -> None:
    bowl = product(1, name="Stainless Steel Slow Feeder Bowl", category="accessories", pet_type="dog", price="549")
    bed = product(2, name="Orthopedic Memory Foam Pet Bed", category="accessories", pet_type="all", price="2199")
    collar = product(3, name="Bow-Tie Festive Pet Collar", category="accessories", pet_type="all", price="349")

    r = interpret_shopping_request_rules("add a bowl, bed and collar for my dog under 5000")
    assert r.kind == ShoppingIntentType.CART_PROPOSAL
    assert len(r.constraints.requested_items) == 3

    sel = select_products_for_constraints([bowl, bed, collar], r.constraints)
    assert [p.name.content for p in sel.selected] == [
        "Stainless Steel Slow Feeder Bowl",
        "Orthopedic Memory Foam Pet Bed",
        "Bow-Tie Festive Pet Collar",
    ]

    # When bowl is already in cart, asking for "add a bed" MUST pick the bed, not the bowl.
    r_bed = interpret_shopping_request_rules("add a dog bed under 5000")
    sel_bed = select_products_for_constraints([bowl, bed, collar], r_bed.constraints, excluded_product_ids=[bowl.id])
    assert [p.id for p in sel_bed.selected] == [bed.id]


def test_space_separated_allergen_and_or_item_slots() -> None:
    r_allergy = interpret_shopping_request_rules("add chicken free dog food under 2000")
    assert "chicken" in r_allergy.constraints.allergens

    r_or = interpret_shopping_request_rules("get me a dog leash or harness under 1500")
    assert r_or.kind == ShoppingIntentType.CART_PROPOSAL
    assert len(r_or.constraints.requested_items) == 1
    assert "harness" in r_or.constraints.requested_items[0].keywords

    r_meals = interpret_shopping_request_rules("add dog food under 2000")
    treats = product(1, name="Baked Peanut Butter Dog Biscuits", category="food", pet_type="dog", price="299")
    kibble = product(2, name="Lamb & Oats Puppy Kibble", category="food", pet_type="dog", price="949")
    sel = select_products_for_constraints([treats, kibble], r_meals.constraints)
    assert [p.id for p in sel.selected] == [kibble.id]


async def test_followups_do_not_merge_onto_committed_cart_operations() -> None:
    interpreter = ShoppingRequestInterpreter(FakeLLMProvider())
    convo = [
        {"role": "user", "content": "add food,bowl,toy for a dog under 5000"},
        {"role": "assistant", "content": "Cart operation op_abc123: Applied all 3 approved cart addition(s)."},
        {"role": "user", "content": "add a bed"},
        {"role": "assistant", "content": "Please clarify pet type and budget."},
    ]
    result = await interpreter.interpret("for a dog under 5000", conversation=convo)
    assert result.kind == ShoppingIntentType.CART_PROPOSAL
    assert [item.label for item in result.constraints.requested_items] == ["bed"]


def test_chat_approve_and_reject_text_require_preview_button() -> None:
    for text in ("approve", "yes, approve", "confirm", "apply it"):
        result = interpret_shopping_request_rules(text)
        assert result.kind == ShoppingIntentType.CLARIFICATION, text
        assert "Approve" in (result.clarification_question or "")
        assert "button" in (result.clarification_question or "").lower()
    reject = interpret_shopping_request_rules("reject")
    assert reject.kind == ShoppingIntentType.CLARIFICATION
    assert "Reject" in (reject.clarification_question or "")
