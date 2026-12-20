import re
from decimal import Decimal, InvalidOperation
from typing import Iterable, Mapping, Optional, Tuple

from pydantic import ValidationError

from app.llm.base import LLMMessage, LLMProvider, LLMProviderError, generate_structured_output
from app.policies.validation import truncate_untrusted_text
from app.schemas.shopping import (
    ShoppingConstraints,
    ShoppingIntentType,
    ShoppingInterpretation,
    ShoppingLLMOutput,
)

_OBJECT_ID = re.compile(r"\b[a-fA-F0-9]{24}\b")
_MONEY = r"(?:₹|rs\.?|inr)?\s*(\d+(?:\.\d{1,2})?)"
_NUMBER = r"(\d+(?:\.\d{1,2})?)"

_CATEGORY_PATTERNS = (
    (r"\b(?:accessor(?:y|ies)|collars?|leashes?|beds?|bowls?|feeders?)\b", "accessories"),
    (r"\b(?:toys?|chews?|scratchers?)\b", "toys"),
    (r"\b(?:foods?|meals?|treats?|kibble|feed)\b", "food"),
    (r"\b(?:grooming|shampoos?|brushes?)\b", "grooming"),
    (r"\b(?:health|supplements?|vitamins?|medicine)\b", "health"),
    (r"\b(?:training|trainers?|clickers?)\b", "training"),
)
_PET_PATTERNS = (
    (r"\b(?:dog|dogs|puppy|puppies|beagle|beagles|labrador|labradors)\b", "dog"),
    (r"\b(?:cat|cats|kitten|kittens)\b", "cat"),
    (r"\b(?:bird|birds|parrot|parrots)\b", "bird"),
    (r"\b(?:rabbit|rabbits|bunny|bunnies)\b", "rabbit"),
)
_SHOPPING_WORDS = re.compile(
    r"\b(cart|shop|shopping|buy|purchase|product|food|toy|accessory|grooming|health|training|budget|allerg)\b",
    re.IGNORECASE,
)
_DETAIL_FOLLOWUP_START = re.compile(
    r"^\s*(?:₹|rs\.?|inr|budget\b|under\b|within\b|up\s+to\b|dog\b|cat\b|bird\b|rabbit\b|food\b|toys?\b|accessories\b|grooming\b|health\b|training\b|i\s+accept\b|include\s+unknown\b)",
    re.IGNORECASE,
)
_ALLERGY_STRONG_END = (
    r"(?=\s*(?:;|\.|budget\b|under\b|within\b|up\s+to\b|less\s+than\b|maximum\b|quantity\b|qty\b|i\s+accept\b|include\s+unknown\b|with\b|for\b|₹|\d|rs\.?\s*\d|inr\s*\d|$))"
)
_ALLERGY_TO_PATTERN = r"\b(?:allergic|allergies|allergy)\s+to\s+([a-z][a-z\s,-]{1,80}?)" + _ALLERGY_STRONG_END
_NOUN_ALLERGY_PATTERN = r"(?:^|[,;.])\s*([a-z][a-z\s,-]{1,80}?)\s+allerg(?:y|ies)\b"
_SINGLE_NOUN_ALLERGY_PATTERN = r"\b([a-z][a-z-]{1,25})\s+allerg(?:y|ies)\b"
_NO_ALLERGEN_PATTERN = r"\b(?:no|without)\s+([a-z][a-z\s,-]{1,60}?)" + _ALLERGY_STRONG_END
_ALLERGEN_GENERIC_TERMS = {
    "food",
    "foods",
    "product",
    "products",
    "item",
    "items",
    "ingredient",
    "ingredients",
    "unknown",
    "unknown ingredients",
    "pet",
    "pets",
    "dog",
    "cat",
    "bird",
    "rabbit",
    "budget",
}


def interpret_shopping_request_rules(message: str) -> ShoppingInterpretation:
    """Deterministically interpret clear customer shopping requests."""

    text = " ".join(message.strip().split())
    lowered = text.lower()
    if not lowered:
        return ShoppingInterpretation(kind=ShoppingIntentType.GENERAL_CHAT)

    if re.search(r"\b(cancel|modify|change|edit|refund)\s+(my\s+)?orders?\b", lowered):
        return _unsupported(
            "I can check your order status, but I cannot cancel, modify, or refund orders."
        )
    if re.search(r"\b(checkout|place\s+(an\s+)?order|buy\s+now|pay|payment|cash\s+on\s+delivery)\b", lowered):
        return _unsupported(
            "I can help fill your cart after approval, but I cannot place orders or handle payment. Please continue through the normal checkout yourself."
        )
    if re.search(r"\b(clear|empty)\s+(my\s+)?cart\b|\bremove\b.+\bfrom\s+(my\s+)?cart\b", lowered):
        return _unsupported(
            "Removing or clearing cart items is not supported in this concierge version. I can only propose approved additions."
        )
    if re.search(r"\b(delete|remove)\b.+\b(product|listing)\b", lowered):
        return _unsupported("Seller catalog deletion is not available to customer accounts.")
    if re.search(r"\b(set|raise|increase|decrease|reduce|update|change)\b.+\b(stock|base\s+price|sale\s+price)\b", lowered):
        return _unsupported("Seller catalog stock and price tools are not available to customer accounts.")

    if re.search(r"\b(what('| i)s in|show|view|read|summari[sz]e)\s+(my\s+)?cart\b|^\s*my\s+cart\s*\??\s*$", lowered):
        return ShoppingInterpretation(kind=ShoppingIntentType.VIEW_CART)

    order_intent = _interpret_order_status_query(text, lowered)
    if order_intent is not None:
        return order_intent

    explicit = _interpret_explicit_add(text)
    if explicit is not None:
        return explicit

    constraints = parse_shopping_constraints(text)
    search_intent = bool(
        re.match(r"^(?:please\s+)?(?:find|search|show|list|suggest|recommend)\b", lowered)
        or re.search(r"\blooking\s+for\b", lowered)
    )
    if search_intent and "cart" not in lowered and constraints.has_shopping_direction():
        return ShoppingInterpretation(kind=ShoppingIntentType.PRODUCT_SEARCH, constraints=constraints)

    proposal_trigger = bool(
        re.search(r"\b(build|propose|fill|create|make|suggest)\b.+\bcart\b", lowered)
        or re.match(r"^(?:please\s+)?(?:i\s+)?(?:need|want)\b", lowered)
        or _looks_like_structured_need(lowered, constraints)
    )
    if proposal_trigger:
        if constraints.quantity_out_of_range:
            return _clarification("Quantity per item must be a whole number between 1 and 10. Please restate the quantity explicitly.")
        missing = _missing_proposal_fields(constraints)
        if missing:
            return _clarification(
                "I can prepare a cart proposal, but I still need: "
                + ", ".join(missing)
                + ". Budget means the subtotal of newly proposed items before tax and shipping."
            )
        return ShoppingInterpretation(kind=ShoppingIntentType.CART_PROPOSAL, constraints=constraints)

    if _looks_like_shopping_text(lowered):
        return ShoppingInterpretation(
            kind=ShoppingIntentType.CLARIFICATION,
            clarification_question=(
                "Tell me the pet type, product need or category, budget, and any allergies. For example: 'build a cart for my dog, food and toys, budget ₹1000, allergic to chicken'."
            ),
            allow_model_fallback=True,
        )

    return ShoppingInterpretation(kind=ShoppingIntentType.GENERAL_CHAT)


def _interpret_order_status_query(text: str, lowered: str) -> Optional[ShoppingInterpretation]:
    mentions_order = bool(
        re.search(r"\b(where\s+(is|are)\s+my\s+orders?|my\s+orders?|order\s+status|track\s+(my\s+)?order)\b", lowered)
        or re.search(r"\b(show|list|view|check)\s+(my\s+)?(pending|processing|shipped|delivered|cancelled)?\s*orders?\b", lowered)
        or (re.search(r"\border\b", lowered) and _OBJECT_ID.search(text))
    )
    if not mentions_order:
        return None
    id_match = _OBJECT_ID.search(text)
    status_match = re.search(r"\b(pending|processing|shipped|delivered|cancelled)\b", lowered)
    return ShoppingInterpretation(
        kind=ShoppingIntentType.VIEW_ORDERS,
        order_id=id_match.group(0).lower() if id_match else None,
        order_status=status_match.group(1) if status_match else None,
    )


def parse_shopping_constraints(text: str) -> ShoppingConstraints:
    lowered = text.lower()
    pet_type = _extract_pet_type(lowered)
    pet_age = _extract_pet_age(lowered)
    categories = _extract_categories(lowered)
    budget = _extract_budget(lowered)
    allergens = _extract_allergens(lowered)
    quantity, quantity_out_of_range = _extract_quantity(lowered)
    allow_unknown = bool(
        re.search(r"\b(accept|accepting|okay\s+with|include)\s+unknown\s+ingredients?\b", lowered)
        or re.search(r"\bi\s+understand\s+the\s+ingredients?\s+(?:are|may\s+be)\s+unknown\b", lowered)
    )
    if allergens and not categories and not _extract_need_search(text):
        categories = ["food"]
    product_ids = [match.group(0).lower() for match in _OBJECT_ID.finditer(text)]
    search = _extract_need_search(text)

    try:
        return ShoppingConstraints(
            pet_type=pet_type,
            pet_age=pet_age,
            categories=categories,
            budget=budget,
            allergens=allergens,
            search=search,
            quantity_per_item=quantity,
            quantity_out_of_range=quantity_out_of_range,
            explicit_product_id=product_ids[0] if product_ids else None,
            allow_unknown_ingredients=allow_unknown,
        )
    except ValidationError:
        return ShoppingConstraints()


def _interpret_explicit_add(text: str) -> Optional[ShoppingInterpretation]:
    match = re.match(
        r"^(?:please\s+)?(?:propose\s+)?(?:add|put)\s+(?P<target>.+?)\s+(?:to|into|in)\s+(?:my\s+)?cart\b(?P<rest>.*)$",
        text,
        re.IGNORECASE,
    )
    if match is None:
        return None

    constraints = parse_shopping_constraints(text)
    raw_target = match.group("target").strip()
    target = _OBJECT_ID.sub(" ", raw_target)
    quoted = re.search(r"[\"']([^\"']{2,100})[\"']", target)
    if quoted:
        target = quoted.group(1)
    target = re.sub(
        r"\b(?:quantity|qty)\s+\d+\b|\bx\s*\d+\b|\b\d+\s+units?\b|\b\d+\s+of\b",
        " ",
        target,
        flags=re.IGNORECASE,
    )
    target = " ".join(target.strip(" ,;.").split())
    if target.casefold() in {"product", "product id", "item", "item id", "listing", "listing id"}:
        target = ""
    if target and len(target) < 2:
        target = ""

    try:
        constraints = ShoppingConstraints(
            **{
                **constraints.model_dump(),
                "explicit_product_search": target or None,
                "quantity_is_additive": True,
                "search": None,
            }
        )
    except ValidationError:
        return _clarification("I could not understand exactly which product you want in the cart.")

    if constraints.quantity_out_of_range:
        return _clarification("Quantity per item must be a whole number between 1 and 10. Please restate the quantity explicitly.")
    if not constraints.explicit_product_id and not constraints.explicit_product_search:
        return _clarification("Tell me the exact product name or product id to include in the cart proposal.")
    return ShoppingInterpretation(kind=ShoppingIntentType.CART_PROPOSAL, constraints=constraints)


def _missing_proposal_fields(constraints: ShoppingConstraints) -> list[str]:
    if constraints.explicit_product_id or constraints.explicit_product_search:
        return []
    missing = []
    if constraints.pet_type is None:
        missing.append("pet type")
    if not constraints.categories and not constraints.search and not constraints.allergens:
        missing.append("product need or category")
    if constraints.budget is None:
        missing.append("budget for newly proposed items")
    return missing


def _extract_pet_type(text: str) -> Optional[str]:
    for pattern, pet_type in _PET_PATTERNS:
        if re.search(pattern, text):
            return pet_type
    return None


def _extract_pet_age(text: str) -> Optional[str]:
    match = re.search(
        r"\b(\d{1,2}(?:\.\d)?\s*(?:-\s*)?(?:year|years|yr|yrs|month|months|mo)(?:\s*-\s*|\s+)old)\b",
        text,
    )
    if match:
        return " ".join(match.group(1).split())
    for word in ("puppy", "kitten", "adult", "senior"):
        if re.search(rf"\b{word}\b", text):
            return word
    return None


def _extract_categories(text: str) -> list[str]:
    matches = []
    for pattern, category in _CATEGORY_PATTERNS:
        match = re.search(pattern, text)
        if match:
            matches.append((match.start(), category))
    return list(dict.fromkeys(category for _, category in sorted(matches)))


def _extract_budget(text: str) -> Optional[Decimal]:
    patterns = (
        rf"\bbudget\s*(?:of|is|=|:)?\s*{_MONEY}",
        rf"\b(?:under|below|within|up\s+to|less\s+than|maximum\s+of)\s+{_MONEY}",
    )
    for pattern in patterns:
        match = re.search(pattern, text)
        if match:
            return _decimal_or_none(match.group(1))
    bare = re.search(rf"(?:^|[,;\s])(₹\s*\d+(?:\.\d{{1,2}})?|rs\.?\s*\d+(?:\.\d{{1,2}})?|inr\s*\d+(?:\.\d{{1,2}})?)(?:\s|$|,|;)", text)
    if bare:
        digits = re.search(r"\d+(?:\.\d{1,2})?", bare.group(1))
        if digits:
            return _decimal_or_none(digits.group(0))
    return None


def _extract_allergens(text: str) -> list[str]:
    allergens: list[str] = []

    def add_phrase(raw_phrase: str) -> None:
        for part in re.split(r"\s*(?:,|\band\b|\bor\b)\s*", raw_phrase):
            value = part.strip().replace("-", " ")
            value = re.sub(r"\s+", " ", value).strip(" .,;!?")
            value = re.split(
                r"\b(?:need|want|budget|under|within|for|with)\b",
                value,
                maxsplit=1,
            )[0].strip()
            value = re.sub(r"\s+free$", "", value).strip()
            if (
                len(value) >= 2
                and len(value.split()) <= 4
                and value not in _ALLERGEN_GENERIC_TERMS
                and value not in allergens
            ):
                allergens.append(value[:40])

    for pattern in (_ALLERGY_TO_PATTERN, _NOUN_ALLERGY_PATTERN, _NO_ALLERGEN_PATTERN):
        for match in re.finditer(pattern, text):
            add_phrase(match.group(1))
    for match in re.finditer(_SINGLE_NOUN_ALLERGY_PATTERN, text):
        add_phrase(match.group(1))

    for match in re.finditer(r"\b([a-z][a-z-]{1,25})\s*-\s*free\b", text):
        add_phrase(match.group(1))
    return allergens


def _extract_quantity(text: str) -> tuple[int, bool]:
    for pattern in (
        r"\b(?:quantity|qty)\s*(\d+)\b",
        r"\bx\s*(\d+)\b",
        r"\b(\d+)\s+units?\b",
        r"\b(\d+)\s+of\b",
    ):
        match = re.search(pattern, text)
        if match:
            quantity = int(match.group(1))
            if quantity < 1 or quantity > 10:
                return 1, True
            return quantity, False
    return 1, False


def _extract_need_search(text: str) -> Optional[str]:
    working = text.lower()
    working = _OBJECT_ID.sub(" ", working)
    replacements = [
        _ALLERGY_TO_PATTERN,
        _NOUN_ALLERGY_PATTERN,
        _NO_ALLERGEN_PATTERN,
        _SINGLE_NOUN_ALLERGY_PATTERN,
        r"\b[a-z][a-z-]{1,25}\s*-\s*free\b",
        r"\b\d{1,2}(?:\.\d)?\s*(?:-\s*)?(?:year|years|yr|yrs|month|months|mo)(?:\s*-\s*|\s+)old\b",
        r"\b(?:quantity|qty)\s*\d+\b",
        r"\bx\s*\d+\b",
        r"\b\d+\s+units?(?:\s+each)?\b",
        r"\bi\s+(?:accept|accepting)\s+unknown\s+ingredients?\b",
        r"\b(?:accept|accepting|okay\s+with|include)\s+unknown\s+ingredients?\b",
        r"\bi\s+understand\s+the\s+ingredients?\s+(?:are|may\s+be)\s+unknown\b",
        r"\b(please|build|propose|fill|create|make|suggest|find|search|show|list|recommend|looking\s+for|i\s+need|i\s+want|need|want)\b",
        r"\b(my|cart|for|with|and|a|an|the|under|below|within|budget|of|is|to|up\s+to)\b",
        r"\b\d+(?:\.\d{1,2})?\b",
    ]
    for pattern in replacements:
        working = re.sub(pattern, " ", working)
    for pattern, _ in _CATEGORY_PATTERNS:
        working = re.sub(pattern, " ", working)
    for pattern, _ in _PET_PATTERNS:
        working = re.sub(pattern, " ", working)
    working = re.sub(r"[^a-z0-9\s]", " ", working)
    working = " ".join(working.split())
    generic = {"", "items", "item", "products", "product", "something", "supplies"}
    if len(working) >= 2 and working not in generic:
        cleaned, _ = truncate_untrusted_text(working, max_length=100)
        return cleaned
    return None


def _looks_like_structured_need(text: str, constraints: ShoppingConstraints) -> bool:
    structured_parts = sum(
        1
        for present in (
            constraints.pet_type is not None,
            constraints.budget is not None,
            bool(constraints.allergens),
            bool(constraints.categories),
        )
        if present
    )
    return structured_parts >= 2 and not re.search(r"\b(how\s+are|what\s+is\s+the\s+price)\b", text)


def _looks_like_shopping_text(text: str) -> bool:
    return bool(_SHOPPING_WORDS.search(text))


def _decimal_or_none(value: str) -> Optional[Decimal]:
    try:
        return Decimal(value)
    except (InvalidOperation, ValueError):
        return None


def _clarification(question: str) -> ShoppingInterpretation:
    return ShoppingInterpretation(
        kind=ShoppingIntentType.CLARIFICATION,
        clarification_question=question,
    )


def _unsupported(reason: str) -> ShoppingInterpretation:
    return ShoppingInterpretation(
        kind=ShoppingIntentType.UNSUPPORTED,
        refusal_reason=reason,
    )


class ShoppingRequestInterpreter:
    """Rule-first customer interpreter with constrained structured-model fallback."""

    def __init__(self, llm_provider: LLMProvider):
        self._llm_provider = llm_provider

    async def interpret(
        self,
        message: str,
        *,
        conversation: Iterable[LLMMessage | Mapping[str, str]] = (),
    ) -> ShoppingInterpretation:
        effective_message = self._merge_constraint_followup(message, list(conversation))
        rule_result = interpret_shopping_request_rules(effective_message)
        should_try_model = (
            rule_result.kind == ShoppingIntentType.GENERAL_CHAT
            or (
                rule_result.kind == ShoppingIntentType.CLARIFICATION
                and rule_result.allow_model_fallback
            )
        )
        if not should_try_model:
            return rule_result
        if rule_result.kind == ShoppingIntentType.GENERAL_CHAT and not _looks_like_shopping_text(effective_message):
            return rule_result

        try:
            output = await generate_structured_output(
                self._llm_provider,
                prompt=self._model_prompt(effective_message),
                output_model=ShoppingLLMOutput,
                user_role="customer",
                purpose="shopping_request_interpretation",
            )
            return self._convert_model_output(output)
        except (LLMProviderError, ValidationError, ValueError):
            return _clarification(
                "I can help search products and prepare a cart proposal, but I need the pet type, product need, budget, and allergy constraints stated clearly."
            )

    @staticmethod
    def _conversation_user_messages(
        conversation: Iterable[LLMMessage | Mapping[str, str]],
    ) -> list[str]:
        messages = []
        for record in conversation:
            if isinstance(record, LLMMessage):
                role, content = record.role, record.content
            else:
                role, content = record.get("role"), record.get("content")
            if role == "user" and content:
                messages.append(content)
        return messages

    @classmethod
    def _merge_constraint_followup(
        cls,
        message: str,
        conversation: Iterable[LLMMessage | Mapping[str, str]],
    ) -> str:
        if not _DETAIL_FOLLOWUP_START.match(message):
            return message
        for previous in reversed(cls._conversation_user_messages(conversation)):
            if _looks_like_shopping_text(previous.lower()) or _looks_like_structured_need(
                previous.lower(), parse_shopping_constraints(previous)
            ):
                return f"{previous}; {message}"
        return message

    @staticmethod
    def _model_prompt(message: str) -> str:
        safe_message, _ = truncate_untrusted_text(message, max_length=1000)
        return (
            "Interpret this customer shopping request. Do not invent product ids. "
            "Use intent=cart_proposal only when the customer wants a proposed cart; never include checkout, order, payment, cart clearing, or seller catalog actions. "
            "Budget means proposed-new-item subtotal before tax and shipping unless the customer clearly says otherwise. "
            "Use intent=clarification when pet type, product need, budget, quantity, or allergy uncertainty is critically ambiguous. "
            f"Customer request: {safe_message}"
        )

    @staticmethod
    def _convert_model_output(output: ShoppingLLMOutput) -> ShoppingInterpretation:
        intent = ShoppingIntentType(output.intent)
        if intent == ShoppingIntentType.VIEW_ORDERS:
            return ShoppingInterpretation(
                kind=ShoppingIntentType.VIEW_ORDERS,
                order_id=output.order_id.lower() if output.order_id and _OBJECT_ID.fullmatch(output.order_id) else None,
                order_status=output.order_status,
                source="llm",
            )
        if intent in {
            ShoppingIntentType.PRODUCT_SEARCH,
            ShoppingIntentType.VIEW_CART,
            ShoppingIntentType.CART_PROPOSAL,
        }:
            constraints = output.constraints.model_copy(
                update={
                    "explicit_product_id": None,
                    "explicit_product_search": None,
                    "quantity_is_additive": False,
                    "quantity_out_of_range": False,
                }
            )
            if intent == ShoppingIntentType.CART_PROPOSAL:
                missing = _missing_proposal_fields(constraints)
                if missing:
                    return _clarification(
                        "I can prepare a cart proposal, but I still need: " + ", ".join(missing) + "."
                    )
            return ShoppingInterpretation(kind=intent, constraints=constraints, source="llm")
        if intent == ShoppingIntentType.CLARIFICATION:
            return _clarification(output.clarification_question or "Please clarify the shopping request.")
        if intent == ShoppingIntentType.UNSUPPORTED:
            return _unsupported(output.reason or "That shopping operation is not supported.")
        return ShoppingInterpretation(kind=ShoppingIntentType.GENERAL_CHAT, source="llm")
