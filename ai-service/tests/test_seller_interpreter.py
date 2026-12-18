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
