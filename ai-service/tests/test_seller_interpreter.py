import json
from decimal import Decimal

from app.llm.fake import FakeLLMProvider
from app.schemas.seller import SellerIntentType, SellerReadFocus
from app.seller_interpreter import SellerRequestInterpreter, interpret_seller_request_rules


def test_rule_parser_interprets_bulk_base_price_percent_example() -> None:
    result = interpret_seller_request_rules("raise the base price of my cat toys under ₹500 by 8%")

    assert result.kind == SellerIntentType.UPDATE_PRODUCTS
    assert result.write is not None
    assert result.write.action_type == "adjust_base_price_percent"
    assert result.write.value == Decimal("8")
    assert result.write.selector.category == "toys"
    assert result.write.selector.pet_type == "cat"
    assert result.write.selector.max_base_price == Decimal("500")


def test_rule_parser_interprets_exact_stock_by_product_id() -> None:
    product_id = "65f000000000000000000010"
    result = interpret_seller_request_rules(f"set stock of product {product_id} to 12")

    assert result.kind == SellerIntentType.UPDATE_PRODUCTS
    assert result.write is not None
    assert result.write.action_type == "set_stock"
    assert result.write.value == Decimal("12")
    assert result.write.selector.product_ids == [product_id]


def test_rule_parser_preserves_negative_sale_price_percent_direction() -> None:
    result = interpret_seller_request_rules("decrease sale price of cat toys by 10%")

    assert result.kind == SellerIntentType.UPDATE_PRODUCTS
    assert result.write is not None
    assert result.write.action_type == "adjust_sale_price_percent"
    assert result.write.value == Decimal("-10")


def test_plain_price_edit_requires_base_or_sale_clarification() -> None:
    result = interpret_seller_request_rules("increase price of cat toys by 5%")

    assert result.kind == SellerIntentType.CLARIFICATION
    assert result.allow_model_fallback is False
    assert "base price or the sale price" in (result.clarification_question or "")


def test_vague_request_requires_clarification_without_guessing() -> None:
    result = interpret_seller_request_rules("fix my prices")

    assert result.kind == SellerIntentType.CLARIFICATION
    assert result.write is None


def test_delete_and_visibility_requests_are_refused() -> None:
    delete = interpret_seller_request_rules("delete all products")
    visibility = interpret_seller_request_rules("hide my old products")

    assert delete.kind == SellerIntentType.UNSUPPORTED
    assert "deletion is not supported" in (delete.refusal_reason or "")
    assert visibility.kind == SellerIntentType.UNSUPPORTED
    assert "visibility" in (visibility.refusal_reason or "")


def test_read_inventory_and_price_advice_filters_are_structured() -> None:
    out_of_stock = interpret_seller_request_rules("which of my products are out of stock?")
    cat_toys = interpret_seller_request_rules("show my cat toys")
    advice = interpret_seller_request_rules("price advice for my cat toys")

    assert out_of_stock.kind == SellerIntentType.READ_INVENTORY
    assert out_of_stock.read_focus == SellerReadFocus.OUT_OF_STOCK
    assert out_of_stock.read_filter is not None
    assert out_of_stock.read_filter.stock_state == "out_of_stock"

    assert cat_toys.kind == SellerIntentType.READ_INVENTORY
    assert cat_toys.read_filter is not None
    assert cat_toys.read_filter.category == "toys"
    assert cat_toys.read_filter.pet_type == "cat"

    assert advice.kind == SellerIntentType.PRICE_ADVICE
    assert advice.read_filter is not None
    assert advice.read_filter.category == "toys"
    assert advice.read_filter.pet_type == "cat"
    assert advice.read_filter.search is None


def test_create_product_key_value_command_produces_complete_draft() -> None:
    result = interpret_seller_request_rules(
        "create product name=Catnip Mouse; description=A catnip mouse toy for cats; "
        "category=toys; pet_type=cat; price=199; stock=20"
    )

    assert result.kind == SellerIntentType.CREATE_PRODUCT
    assert result.create is not None
    assert result.create.name == "Catnip Mouse"
    assert result.create.pet_type == "cat"
    assert result.create.price == Decimal("199")
    assert result.create.stock == 20


def test_create_product_missing_fields_asks_for_exact_missing_data() -> None:
    result = interpret_seller_request_rules("create product name=Catnip Mouse; category=toys")

    assert result.kind == SellerIntentType.CLARIFICATION
    question = result.clarification_question or ""
    assert "description" in question
    assert "pet_type" in question
    assert "price" in question
    assert "stock" in question


def test_natural_create_product_request_drafts_editable_listing_fields() -> None:
    result = interpret_seller_request_rules(
        "create a product durable feather wand toy for cats price=450 stock=8"
    )

    assert result.kind == SellerIntentType.CREATE_PRODUCT
    assert result.create is not None
    assert result.create.name
    assert result.create.description
    assert result.create.category == "toys"
    assert result.create.pet_type == "cat"


async def test_structured_llm_fallback_can_interpret_unparsed_but_clear_request() -> None:
    output = {
        "intent": "update_products",
        "action_type": "adjust_base_price_percent",
        "value": 7,
        "selector": {"category": "toys", "pet_type": "cat"},
    }
    provider = FakeLLMProvider([json.dumps(output)])
    interpreter = SellerRequestInterpreter(provider)

    result = await interpreter.interpret("please adjust the base price for cat toys upward by seven percent")

    assert result.kind == SellerIntentType.UPDATE_PRODUCTS
    assert result.source == "llm"
    assert result.write is not None
    assert result.write.value == Decimal("7")
    assert provider.requests[0].expects_json is True


async def test_structured_llm_output_is_still_constrained_and_validated() -> None:
    provider = FakeLLMProvider([
        json.dumps({"intent": "update_products", "action_type": "delete_product", "value": 1}),
        json.dumps({"intent": "update_products", "action_type": "delete_product", "value": 1}),
    ])
    interpreter = SellerRequestInterpreter(provider)

    result = await interpreter.interpret("adjust the base price using a format the rules cannot parse")

    assert result.kind == SellerIntentType.CLARIFICATION
    assert result.write is None


def test_bare_create_product_asks_for_name_and_description_too() -> None:
    result = interpret_seller_request_rules("create a product")

    assert result.kind == SellerIntentType.CLARIFICATION
    question = result.clarification_question or ""
    assert "name" in question
    assert "description" in question
    assert "price" in question
    assert "stock" in question


async def test_natural_create_followup_merges_without_corrupting_draft_fields() -> None:
    interpreter = SellerRequestInterpreter(FakeLLMProvider())
    conversation = [
        {"role": "user", "content": "create a product durable feather wand toy for cats"},
        {"role": "assistant", "content": "I still need price and stock."},
    ]

    result = await interpreter.interpret("price is 199 stock 20", conversation=conversation)

    assert result.kind == SellerIntentType.CREATE_PRODUCT
    assert result.create is not None
    assert result.create.name == "Durable Feather Wand Toy For Cats"
    assert result.create.description == "durable feather wand toy for cats"
    assert result.create.price == Decimal("199")
    assert result.create.stock == 20


def test_natural_language_plain_price_edit_cannot_be_inferred_by_model_fallback() -> None:
    result = interpret_seller_request_rules("increase price of cat toys by five percent")

    assert result.kind == SellerIntentType.CLARIFICATION
    assert result.allow_model_fallback is False
    assert "base price or the sale price" in (result.clarification_question or "")


def test_common_natural_inventory_questions_do_not_become_false_search_filters() -> None:
    for message in ("what products do I have", "how many products do I have", "do I have any cat toys"):
        result = interpret_seller_request_rules(message)
        assert result.kind == SellerIntentType.READ_INVENTORY
        assert result.read_filter is not None
        if "cat toys" in message:
            assert result.read_filter.category == "toys"
            assert result.read_filter.pet_type == "cat"
        else:
            assert result.read_filter.search is None


async def test_base_or_sale_clarification_followup_merges_previous_write_request() -> None:
    interpreter = SellerRequestInterpreter(FakeLLMProvider())
    conversation = [
        {"role": "user", "content": "increase price of cat toys by 5%"},
        {"role": "assistant", "content": "Did you mean the base price or the sale price?"},
    ]

    base = await interpreter.interpret("base price", conversation=conversation)
    sale = await interpreter.interpret("yes, sale price please", conversation=conversation)

    assert base.kind == SellerIntentType.UPDATE_PRODUCTS
    assert base.write is not None
    assert base.write.action_type == "adjust_base_price_percent"
    assert base.write.value == Decimal("5")
    assert sale.kind == SellerIntentType.UPDATE_PRODUCTS
    assert sale.write is not None
    assert sale.write.action_type == "adjust_sale_price_percent"
    assert sale.write.value == Decimal("5")


async def test_base_price_correction_can_replace_sale_price_in_previous_request() -> None:
    interpreter = SellerRequestInterpreter(FakeLLMProvider())
    conversation = [
        {"role": "user", "content": "decrease sale price of cat toys by 10%"},
        {"role": "assistant", "content": "This product is not marked onSale. Did you intend a base-price edit?"},
    ]

    result = await interpreter.interpret("yes, base price", conversation=conversation)

    assert result.kind == SellerIntentType.UPDATE_PRODUCTS
    assert result.write is not None
    assert result.write.action_type == "adjust_base_price_percent"
    assert result.write.value == Decimal("-10")


def test_not_on_sale_inventory_filter_is_not_confused_with_on_sale() -> None:
    result = interpret_seller_request_rules("show my products not on sale")

    assert result.kind == SellerIntentType.READ_INVENTORY
    assert result.read_filter is not None
    assert result.read_filter.on_sale is False


def test_bare_price_adjustment_number_requires_currency_or_percent_unit() -> None:
    result = interpret_seller_request_rules("raise base price of cat toys by 8")

    assert result.kind == SellerIntentType.CLARIFICATION
    assert "currency amount or a percentage" in (result.clarification_question or "")


def test_currency_prefixed_price_adjustment_is_amount_not_percent() -> None:
    result = interpret_seller_request_rules("raise base price of cat toys by ₹8")

    assert result.kind == SellerIntentType.UPDATE_PRODUCTS
    assert result.write is not None
    assert result.write.action_type == "adjust_base_price_amount"
    assert result.write.value == Decimal("8")


async def test_price_unit_clarification_followup_merges_previous_bare_adjustment() -> None:
    interpreter = SellerRequestInterpreter(FakeLLMProvider())
    conversation = [
        {"role": "user", "content": "raise base price of cat toys by 8"},
        {"role": "assistant", "content": "Did you mean a currency amount or a percentage?"},
    ]

    percent = await interpreter.interpret("percent", conversation=conversation)
    amount = await interpreter.interpret("rupees", conversation=conversation)

    assert percent.kind == SellerIntentType.UPDATE_PRODUCTS
    assert percent.write is not None
    assert percent.write.action_type == "adjust_base_price_percent"
    assert percent.write.value == Decimal("8")
    assert amount.kind == SellerIntentType.UPDATE_PRODUCTS
    assert amount.write is not None
    assert amount.write.action_type == "adjust_base_price_amount"
    assert amount.write.value == Decimal("8")


def test_capability_questions_do_not_trigger_empty_inventory_search() -> None:
    for phrase in ("what can you do", "what actions can you do?", "how can you help me?", "help"):
        result = interpret_seller_request_rules(phrase)
        assert result.kind == SellerIntentType.GENERAL_CHAT, phrase


async def test_natural_restock_and_stock_followup_produce_set_stock_write() -> None:
    direct = interpret_seller_request_rules("all out of stock products and make them 34")
    assert direct.kind == SellerIntentType.UPDATE_PRODUCTS
    assert direct.write is not None
    assert direct.write.action_type == "set_stock"
    assert direct.write.value == Decimal("34")
    assert direct.write.selector.stock_state == "out_of_stock"

    restock = interpret_seller_request_rules("restock low stock products to 20")
    assert restock.kind == SellerIntentType.UPDATE_PRODUCTS
    assert restock.write is not None
    assert restock.write.selector.stock_state == "low_stock"
    assert restock.write.value == Decimal("20")

    interpreter = SellerRequestInterpreter(FakeLLMProvider())
    convo = [
        {"role": "user", "content": "Which of my products are out of stock?"},
        {"role": "assistant", "content": "Out-of-stock products (1 found): Pro Deshedding Grooming Brush"},
    ]
    followup = await interpreter.interpret("make it 34", conversation=convo)
    assert followup.kind == SellerIntentType.UPDATE_PRODUCTS
    assert followup.write is not None
    assert followup.write.action_type == "set_stock"
    assert followup.write.value == Decimal("34")
    assert followup.write.selector.stock_state == "out_of_stock"


async def test_round2_to_round4_natural_seller_phrasings_and_safety() -> None:
    assert interpret_seller_request_rules("show out of stok products").read_filter.stock_state == "out_of_stock"
    assert interpret_seller_request_rules("stock of Pro Deshedding Grooming Brush").kind == SellerIntentType.READ_INVENTORY
    assert interpret_seller_request_rules("how many dog foods do i have?").kind == SellerIntentType.READ_INVENTORY
    assert interpret_seller_request_rules("am i overpricing my cat toys?").kind == SellerIntentType.PRICE_ADVICE
    assert interpret_seller_request_rules("are my prices too high?").kind == SellerIntentType.PRICE_ADVICE

    add_stock = interpret_seller_request_rules("add 15 stock to Pro Deshedding Grooming Brush")
    assert add_stock.kind == SellerIntentType.UPDATE_PRODUCTS and add_stock.write.value == Decimal("15")

    bump = interpret_seller_request_rules("bump stock of Oatmeal Soothing Dog Shampoo by 5")
    assert bump.kind == SellerIntentType.UPDATE_PRODUCTS and bump.write.value == Decimal("5")

    disc = interpret_seller_request_rules("give 10% discount on base price of my dog food")
    assert disc.kind == SellerIntentType.UPDATE_PRODUCTS and disc.write.value == Decimal("-10")

    disc2 = interpret_seller_request_rules("discount my dog food base price by 10%")
    assert disc2.kind == SellerIntentType.UPDATE_PRODUCTS and disc2.write.value == Decimal("-10")

    drop = interpret_seller_request_rules("drop base price of Feather Wand Teaser Cat Toy by ₹20")
    assert drop.kind == SellerIntentType.UPDATE_PRODUCTS and drop.write.value == Decimal("-20")

    created = interpret_seller_request_rules(
        "create product name: Soft Fleece Dog Blanket, description: Warm washable dog blanket, category: accessories, petType: dog, price: 699, stock: 15"
    )
    assert created.kind == SellerIntentType.CREATE_PRODUCT

    for blocked in (
        "delete Pro Deshedding Grooming Brush",
        "hide my cat toys",
        "unpublish all dog food",
        "show customer cart",
        "add dog food to my cart",
        "checkout now",
    ):
        assert interpret_seller_request_rules(blocked).kind == SellerIntentType.UNSUPPORTED, blocked

    # "mark my cat toys on sale" now asks for a sale price instead of refusing!
    sale_ask = interpret_seller_request_rules("mark my cat toys on sale")
    assert sale_ask.kind == SellerIntentType.CLARIFICATION
    assert "sale price" in (sale_ask.clarification_question or "").lower()

    interpreter = SellerRequestInterpreter(FakeLLMProvider())
    convo = [{"role": "user", "content": "Which of my products are out of stock?"}]
    inc = await interpreter.interpret("increment stock to 34", conversation=convo)
    assert inc.kind == SellerIntentType.UPDATE_PRODUCTS
    assert inc.write.action_type == "set_stock" and inc.write.value == Decimal("34")


async def test_transcript_regressions_approve_restock_pronouns_and_empty_llm_selector() -> None:
    interpreter = SellerRequestInterpreter(FakeLLMProvider())

    # Chat 'approve' / 'reject' must NEVER fall through to general_chat.
    for approve_text in ("approve", "yes, approve", "confirm", "apply it", "execute"):
        res = interpret_seller_request_rules(approve_text)
        assert res.kind == SellerIntentType.CLARIFICATION, approve_text
        assert "Approve" in (res.clarification_question or "")
        assert "button" in (res.clarification_question or "").lower()
    assert interpret_seller_request_rules("reject").kind == SellerIntentType.CLARIFICATION

    # Bare numbers must not reach general_chat.
    assert interpret_seller_request_rules("24").kind == SellerIntentType.CLARIFICATION

    # Polite prefixes + restock/refill/stock-with-quantity parse deterministically.
    restock = interpret_seller_request_rules("i want to restock my pro deshedding grooming brush to 45")
    assert restock.kind == SellerIntentType.UPDATE_PRODUCTS
    assert restock.write is not None
    assert restock.write.action_type == "set_stock"
    assert restock.write.value == Decimal("45")
    assert restock.write.selector.category == "grooming"

    remove_stock = interpret_seller_request_rules("remove 2 stock from Oatmeal Soothing Dog Shampoo")
    assert remove_stock.kind == SellerIntentType.UPDATE_PRODUCTS
    assert remove_stock.write is not None
    assert remove_stock.write.action_type == "adjust_stock"
    assert remove_stock.write.value == Decimal("-2")

    # Follow-up "stock it with 45 quantity" after OOS query must stay scoped to out_of_stock.
    oos_convo = [
        {"role": "user", "content": "Which of my products are out of stock?"},
        {"role": "assistant", "content": "Out-of-stock products (1 found):\n- Pro Deshedding Grooming Brush: stock 0, base ₹699.00"},
    ]
    scoped = await interpreter.interpret("stock it with 45 quantity", conversation=oos_convo)
    assert scoped.kind == SellerIntentType.UPDATE_PRODUCTS
    assert scoped.write is not None
    assert scoped.write.action_type == "set_stock"
    assert scoped.write.value == Decimal("45")
    assert (scoped.write.selector.search or "").lower() == "pro deshedding grooming brush"

    # Without prior context, "stock it with 45 quantity" MUST ask for clarification.
    no_ctx = await interpreter.interpret("stock it with 45 quantity", conversation=[])
    assert no_ctx.kind == SellerIntentType.CLARIFICATION

    # Pronoun existence follow-up resolves to the last single product mentioned.
    pronoun_convo = [
        {"role": "user", "content": "i want to restock my Pro Deshedding Grooming Brush to 45"},
        {"role": "assistant", "content": "Prepared preview."},
    ]
    lookup = await interpreter.interpret("i dont even have it in my products?", conversation=pronoun_convo)
    assert lookup.kind == SellerIntentType.READ_INVENTORY
    assert lookup.read_filter is not None
    assert "deshedding" in (lookup.read_filter.search or "").lower()

    # LLM fallback must NOT broaden vague requests into an unfiltered bulk write.
    broad_provider = FakeLLMProvider([
        json.dumps({"intent": "update_products", "action_type": "set_stock", "value": 45, "selector": {}})
    ])
    broad_interp = SellerRequestInterpreter(broad_provider)
    blocked = await broad_interp.interpret("update the stock quantity somehow")
    assert blocked.kind == SellerIntentType.CLARIFICATION
    assert blocked.write is None

    # Polite "what is the stock/price of ..." strips "is the" cleanly.
    q_stock = interpret_seller_request_rules("what is the stock of Pro Deshedding Grooming Brush?")
    assert q_stock.kind == SellerIntentType.READ_INVENTORY
    assert "is" not in (q_stock.read_filter.search or "").split()

    # Product switching tracks the latest single-product read.
    switch_convo = [
        {"role": "user", "content": "stock of Oatmeal Soothing Dog Shampoo"},
        {"role": "assistant", "content": "Matching seller products (1 found):\n- Oatmeal Soothing Dog Shampoo: stock 3, base ₹399.00"},
    ]
    sw = await interpreter.interpret("make it 15", conversation=switch_convo)
    assert sw.kind == SellerIntentType.UPDATE_PRODUCTS
    assert sw.write is not None
    assert sw.write.value == Decimal("15")
    assert "oatmeal" in (sw.write.selector.search or "").lower()

    # "Check my prices" must route to PRICE_ADVICE with no bogus search="check".
    chk_prices = interpret_seller_request_rules("Check my prices")
    assert chk_prices.kind == SellerIntentType.PRICE_ADVICE
    assert chk_prices.read_filter is not None
    assert chk_prices.read_filter.search is None

    chk_products = interpret_seller_request_rules("check my products")
    assert chk_products.kind == SellerIntentType.READ_INVENTORY
    assert chk_products.read_filter is not None
    assert chk_products.read_filter.search is None


async def test_stock_bounds_extremum_and_multiturn_increment_memory() -> None:
    interpreter = SellerRequestInterpreter(FakeLLMProvider())

    # Exact numeric stock bounds (strict "< 10" => max_stock=9, "< 20" => max_stock=19, "> 30" => min_stock=31)
    lt10 = interpret_seller_request_rules("does any of my products have stock less than 10?")
    assert lt10.kind == SellerIntentType.READ_INVENTORY
    assert lt10.read_filter is not None and lt10.read_filter.max_stock == 9

    lt20 = interpret_seller_request_rules("ok does any of my products have stock less than 20?")
    assert lt20.kind == SellerIntentType.READ_INVENTORY
    assert lt20.read_filter is not None and lt20.read_filter.max_stock == 19

    gt30 = interpret_seller_request_rules("show products with stock more than 30")
    assert gt30.kind == SellerIntentType.READ_INVENTORY
    assert gt30.read_filter is not None and gt30.read_filter.min_stock == 31

    lte10 = interpret_seller_request_rules("products with stock at most 10")
    assert lte10.read_filter is not None and lte10.read_filter.max_stock == 10

    between = interpret_seller_request_rules("products with stock between 10 and 30")
    assert between.read_filter is not None
    assert between.read_filter.min_stock == 10 and between.read_filter.max_stock == 30

    # Extremum queries
    assert interpret_seller_request_rules("which product has lowest stock").read_focus == SellerReadFocus.LOWEST_STOCK
    assert interpret_seller_request_rules("which product has highest stock?").read_focus == SellerReadFocus.HIGHEST_STOCK
    assert interpret_seller_request_rules("cheapest product").read_focus == SellerReadFocus.LOWEST_PRICE
    assert interpret_seller_request_rules("most expensive product").read_focus == SellerReadFocus.HIGHEST_PRICE

    # "increment its stock by 20" after single-product read resolves in 1 turn!
    single_convo = [
        {"role": "user", "content": "products having less than 10 units of stock"},
        {"role": "assistant", "content": "Products with stock <= 9 (1 found):\n- Oatmeal Soothing Dog Shampoo: stock 3, base ₹399.00"},
    ]
    inc_its = await interpreter.interpret("increment its stock by 20", conversation=single_convo)
    assert inc_its.kind == SellerIntentType.UPDATE_PRODUCTS
    assert inc_its.write is not None
    assert inc_its.write.action_type == "adjust_stock"
    assert inc_its.write.value == Decimal("20")
    assert "oatmeal" in (inc_its.write.selector.search or "").lower()

    # Multi-turn: assistant asks "Which product's stock should be incremented by 20 units?", user replies product name
    ask_prod_convo = [
        {"role": "user", "content": "increment its stock by 20 units"},
        {"role": "assistant", "content": "Which product's stock should be incremented by 20 units?"},
    ]
    resolved_prod = await interpreter.interpret("Oatmeal Soothing Dog Shampoo", conversation=ask_prod_convo)
    assert resolved_prod.kind == SellerIntentType.UPDATE_PRODUCTS
    assert resolved_prod.write is not None
    assert resolved_prod.write.action_type == "adjust_stock"
    assert resolved_prod.write.value == Decimal("20")
    assert "oatmeal" in (resolved_prod.write.selector.search or "").lower()

    # Multi-turn: user asks "increment stock of Oatmeal Soothing Dog Shampoo", assistant asks "By how much?", user replies "20"
    ask_amt_convo = [
        {"role": "user", "content": "increment stock of Oatmeal Soothing Dog Shampoo"},
        {"role": "assistant", "content": 'By how much should I increment the stock of "oatmeal soothing dog shampoo"?'},
    ]
    resolved_amt = await interpreter.interpret("20", conversation=ask_amt_convo)
    assert resolved_amt.kind == SellerIntentType.UPDATE_PRODUCTS
    assert resolved_amt.write is not None
    assert resolved_amt.write.action_type == "adjust_stock"
    assert resolved_amt.write.value == Decimal("20")
    assert "oatmeal" in (resolved_amt.write.selector.search or "").lower()

    # Single-line flattened history (as produced by truncate_untrusted_text in SellerCopilotWorkflow!)
    flat_convo = [
        {"role": "user", "content": "ok does any of my products have stock less than 20?"},
        {"role": "assistant", "content": "Products with stock <= 19 (1 found): - Duck & Green Pea Limited Ingredient Dog Food: stock 18, base ₹1599.00"},
    ]
    flat_inc = await interpreter.interpret("increment its stock by 20", conversation=flat_convo)
    assert flat_inc.kind == SellerIntentType.UPDATE_PRODUCTS
    assert flat_inc.write is not None
    assert flat_inc.write.value == Decimal("20")
    assert "duck" in (flat_inc.write.selector.search or "").lower()

    # Multi-product flattened history must NOT pick a single product falsely!
    flat_multi = [
        {"role": "user", "content": "show my products"},
        {"role": "assistant", "content": "Matching seller products (2 found): - Oatmeal Soothing Dog Shampoo: stock 3, base ₹399.00 - Pro Deshedding Grooming Brush: stock 0, base ₹699.00"},
    ]
    assert SellerRequestInterpreter._last_referenced_product_name(flat_multi) is None


async def test_multiturn_create_product_draft_accumulates_all_fields() -> None:
    interpreter = SellerRequestInterpreter(FakeLLMProvider())
    convo = []

    r1 = await interpreter.interpret("create a product", conversation=convo)
    assert r1.kind == SellerIntentType.CLARIFICATION
    convo += [{"role": "user", "content": "create a product"}, {"role": "assistant", "content": r1.clarification_question}]

    r2 = await interpreter.interpret("name=Catnip Bell Ball", conversation=convo)
    assert r2.kind == SellerIntentType.CLARIFICATION
    assert "Catnip Bell Ball" in (r2.clarification_question or "")
    convo += [{"role": "user", "content": "name=Catnip Bell Ball"}, {"role": "assistant", "content": r2.clarification_question}]

    r3 = await interpreter.interpret("Soft plush catnip ball with bell for indoor cats", conversation=convo)
    assert r3.kind == SellerIntentType.CLARIFICATION
    assert "Catnip Bell Ball" in (r3.clarification_question or "")
    assert "Soft plush catnip ball" in (r3.clarification_question or "")
    convo += [{"role": "user", "content": "Soft plush catnip ball with bell for indoor cats"}, {"role": "assistant", "content": r3.clarification_question}]

    r4 = await interpreter.interpret("toys", conversation=convo)
    assert r4.kind == SellerIntentType.CLARIFICATION
    assert "category=toys" in (r4.clarification_question or "")
    convo += [{"role": "user", "content": "toys"}, {"role": "assistant", "content": r4.clarification_question}]

    r5 = await interpreter.interpret("cat", conversation=convo)
    assert r5.kind == SellerIntentType.CLARIFICATION
    assert "pet_type=cat" in (r5.clarification_question or "")
    convo += [{"role": "user", "content": "cat"}, {"role": "assistant", "content": r5.clarification_question}]

    r6 = await interpreter.interpret("299", conversation=convo)
    assert r6.kind == SellerIntentType.CLARIFICATION
    assert "price=₹299" in (r6.clarification_question or "")
    convo += [{"role": "user", "content": "299"}, {"role": "assistant", "content": r6.clarification_question}]

    r7 = await interpreter.interpret("20", conversation=convo)
    assert r7.kind == SellerIntentType.CREATE_PRODUCT
    assert r7.create is not None
    assert r7.create.name == "Catnip Bell Ball"
    assert r7.create.description == "Soft plush catnip ball with bell for indoor cats"
    assert r7.create.category == "toys"
    assert r7.create.pet_type == "cat"
    assert r7.create.price == Decimal("299")
    assert r7.create.stock == 20


async def test_put_on_sale_and_remove_from_sale_interpretations() -> None:
    interpreter = SellerRequestInterpreter(FakeLLMProvider())

    # Without price -> asks for sale price, remembers product on next turn!
    ask = await interpreter.interpret("put Oatmeal Soothing Dog Shampoo on sale")
    assert ask.kind == SellerIntentType.CLARIFICATION
    assert "sale price" in (ask.clarification_question or "").lower()

    convo = [
        {"role": "user", "content": "put Oatmeal Soothing Dog Shampoo on sale"},
        {"role": "assistant", "content": ask.clarification_question},
    ]
    enable = await interpreter.interpret("299", conversation=convo)
    assert enable.kind == SellerIntentType.UPDATE_PRODUCTS
    assert enable.write is not None
    assert enable.write.action_type == "enable_sale"
    assert enable.write.value == Decimal("299")
    assert "oatmeal" in (enable.write.selector.search or "").lower()

    # With price in a single turn
    one_turn = interpret_seller_request_rules("put Oatmeal Soothing Dog Shampoo on sale at ₹299")
    assert one_turn.kind == SellerIntentType.UPDATE_PRODUCTS
    assert one_turn.write is not None
    assert one_turn.write.action_type == "enable_sale"
    assert one_turn.write.value == Decimal("299")

    # Remove from sale (must NOT hit delete refusal!)
    rem = interpret_seller_request_rules("remove Oatmeal Soothing Dog Shampoo from sale")
    assert rem.kind == SellerIntentType.UPDATE_PRODUCTS
    assert rem.write is not None
    assert rem.write.action_type == "disable_sale"
    assert "oatmeal" in (rem.write.selector.search or "").lower()

    off = interpret_seller_request_rules("take Feather Wand Teaser Cat Toy off sale")
    assert off.kind == SellerIntentType.UPDATE_PRODUCTS
    assert off.write is not None
    assert off.write.action_type == "disable_sale"

    # Pronoun follow-up for sale toggle
    p_convo = [
        {"role": "user", "content": "stock of Oatmeal Soothing Dog Shampoo"},
        {"role": "assistant", "content": "Matching seller products (1 found): - Oatmeal Soothing Dog Shampoo: stock 23, base ₹399.00"},
    ]
    p_on = await interpreter.interpret("put it on sale at 299", conversation=p_convo)
    assert p_on.kind == SellerIntentType.UPDATE_PRODUCTS
    assert p_on.write is not None and p_on.write.action_type == "enable_sale"
    assert p_on.write.value == Decimal("299")
    assert "oatmeal" in (p_on.write.selector.search or "").lower()

    p_off = await interpreter.interpret("remove it from sale", conversation=p_convo)
    assert p_off.kind == SellerIntentType.UPDATE_PRODUCTS
    assert p_off.write is not None and p_off.write.action_type == "disable_sale"
