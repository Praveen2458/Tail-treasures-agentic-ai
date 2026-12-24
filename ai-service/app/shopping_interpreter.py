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
    ShoppingItemRequest,
    ShoppingLLMOutput,
)

_OBJECT_ID = re.compile(r"\b[a-fA-F0-9]{24}\b")
_MONEY = r"(?:₹|rs\.?|inr)?\s*(\d+(?:\.\d{1,2})?)"
_NUMBER = r"(\d+(?:\.\d{1,2})?)"

_CATEGORY_PATTERNS = (
    (r"\b(?:accessor(?:y|ies)|collars?|leashes?|leads?|harness(?:es)?|beds?|matt?ress(?:es)?|bowls?|feeders?|litters?|crates?|carriers?|cages?)\b", "accessories"),
    (r"\b(?:toys?|chews?|scratchers?|scratching\s+posts?|ropes?|plush|wands?|ball\s+tracks?|balls?)\b", "toys"),
    (r"\b(?:foods?|meals?|treats?|biscuits?|kibble|feed|hay|pellets?|seeds?|wet\s+food|dry\s+food|gravy|pouch(?:es)?)\b", "food"),
    (r"\b(?:grooming|shampoos?|brushes?|combs?|cleaners?|wipes?|clippers?)\b", "grooming"),
    (r"\b(?:health|supplements?|vitamins?|medicine|first[\s-]aid|tick)\b", "health"),
    (r"\b(?:training|trainers?|clickers?|agility|hurdles?)\b", "training"),
)
# Specific item patterns preserve the user's exact requested noun even when multiple
# items share one coarse category (e.g. "bed", "bowl", and "collar" are all accessories).
_ITEM_SLOT_PATTERNS = (
    (r"\b(?:orthopedic\s+)?(?:beds?|matt?ress(?:es)?)\b", "accessories", ["bed", "mattress"], "bed"),
    (r"\b(?:slow\s+feeder\s+)?bowls?\b", "accessories", ["bowl"], "bowl"),
    (r"\bcollars?\b", "accessories", ["collar"], "collar"),
    (r"\bharness(?:es)?\b", "accessories", ["harness"], "harness"),
    (r"\b(?:leash(?:es)?|leads?)\b", "accessories", ["leash", "lead"], "leash"),
    (r"\blitters?\b", "accessories", ["litter"], "litter"),
    (r"\b(?:hay\s+)?(?:feeder\s+)?racks?\b", "accessories", ["rack", "feeder"], "feeder"),
    (r"\bscratching\s+posts?|scratchers?\b", "toys", ["scratch"], "scratching post"),
    (r"\bropes?\b", "toys", ["rope"], "rope toy"),
    (r"\bwands?|feathers?\b", "toys", ["wand", "feather"], "wand toy"),
    (r"\b(?:ball\s+track|chaser|mouse|mice|catnip)\b", "toys", ["track", "chaser", "mouse", "catnip"], "cat toy"),
    (r"\b(?:plush|hedgehog|squeaky)\b", "toys", ["plush", "hedgehog", "squeaky"], "plush toy"),
    (r"\b(?:rubber\s+)?chews?\s+toy\b|\bchews?\b", "toys", ["chew", "rubber"], "chew toy"),
    (r"\btoys?\b", "toys", [], "toy"),
    (r"\bshampoos?\b", "grooming", ["shampoo"], "shampoo"),
    (r"\b(?:deshedding\s+|slicker\s+)?brush(?:es)?\b|\bcombs?\b", "grooming", ["brush", "comb"], "brush"),
    (r"\bpaw\s+cleaner\b|\bwipes?\b", "grooming", ["cleaner", "paw"], "paw cleaner"),
    (r"\bgrooming\b", "grooming", [], "grooming"),
    (r"\b(?:salmon|fish)\b.*?\b(?:food|kibble|meal)\b|\bsalmon\b", "food", ["salmon"], "salmon food"),
    (r"\blamb\b", "food", ["lamb"], "lamb food"),
    (r"\bturkey\b", "food", ["turkey"], "turkey food"),
    (r"\bbeef\b", "food", ["beef"], "beef food"),
    (r"\bduck\b", "food", ["duck"], "duck food"),
    (r"\btuna\b", "food", ["tuna"], "tuna food"),
    (r"\b(?:wet\s+food|pouch(?:es)?|gravy|pate)\b", "food", ["wet", "pouch", "gravy", "pate"], "wet food"),
    (r"\bpuppy\s+food\b|\bpuppy\s+kibble\b", "food", ["puppy"], "puppy food"),
    (r"\bkitten\s+food\b|\bkitten\s+gravy\b", "food", ["kitten"], "kitten food"),
    (r"\bbiscuits?\b|\bpeanut\s+butter\b", "food", ["biscuit", "peanut"], "biscuits"),
    (r"\btreats?\b", "food", ["treat", "biscuit"], "treats"),
    (r"\bhay\b", "food", ["hay"], "hay"),
    (r"\bpellets?\b", "food", ["pellet"], "pellets"),
    (r"\bseeds?\b|\bmillet\b|\bparrot\s+food\b", "food", ["seed", "millet", "parrot"], "bird food"),
    (r"\b(?:foods?|meals?|kibble|feed)\b", "food", [], "food"),
    (r"\b(?:first[\s-]aid|tick)\b", "health", ["first-aid", "first aid", "tick"], "first-aid kit"),
    (r"\bjoint\b|\bmobility\b", "health", ["joint", "mobility"], "joint supplement"),
    (r"\b(?:supplements?|vitamins?|health|oil)\b", "health", [], "health supplement"),
    (r"\bclickers?\b", "training", ["clicker"], "clicker"),
    (r"\bpuzzle\b", "training", ["puzzle"], "puzzle feeder"),
    (r"\bagility\b|\bhurdles?\b", "training", ["agility", "hurdle"], "agility set"),
    (r"\btraining\b", "training", [], "training"),
)
_COMMITTED_MARKER = re.compile(r"\bcart\s+operation\s+op_|op\s+committed\b", re.IGNORECASE)
_PET_PATTERNS = (
    (r"\b(?:dog|dogs|doggie|doggy|pooch|pup|pups|puppy|puppies|beagle|beagles|labrador|labradors)\b", "dog"),
    (r"\b(?:cat|cats|kitty|kitties|kitten|kittens)\b", "cat"),
    (r"\b(?:bird|birds|parrot|parrots|budgie|cockatiel)\b", "bird"),
    (r"\b(?:rabbit|rabbits|bunny|bunnies)\b", "rabbit"),
)
_SHOPPING_WORDS = re.compile(
    r"\b(cart|shop|shopping|buy|purchase|product|food|toy|accessory|accessories|bed|matt?ress|bowl|collar|harness|leash|litter|brush|shampoo|grooming|health|training|scratch|rope|biscuit|hay|seed|pellet|budget|allerg)\b",
    re.IGNORECASE,
)
_DETAIL_FOLLOWUP_START = re.compile(
    r"^\s*(?:₹|rs\.?|inr|budget\b|under\b|below\b|withing?\b|up\s+to\b|i\s+mean\b|no[,\s]+i\s+mean(?:t)?\b|actually\b|instead\b|(?:(?:i\s+have|it'?s|for)\s+)?(?:a\s+|an\s+|my\s+)?(?:dog|cat|bird|rabbit|puppy|kitten)s?\b|food\b|toys?\b|beds?\b|bowls?\b|collars?\b|harness(?:es)?\b|accessories\b|grooming\b|health\b|training\b|i\s+accept\b|include\s+unknown\b|\d+(?:\.\d{1,2})?\s*$)",
    re.IGNORECASE,
)
_BARE_BUDGET_MESSAGE = re.compile(
    r"^\s*(?:₹|rs\.?|inr)?\s*(\d+(?:\.\d{1,2})?)\s*$",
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
    "shipping",
    "delivery",
    "tax",
    "cost",
    "risk",
    "hassle",
    "stress",
    "care",
    "trial",
    "return",
    "dust",
    "bpa",
    "soap",
    "odor",
    "odour",
}


def interpret_shopping_request_rules(message: str) -> ShoppingInterpretation:
    """Deterministically interpret clear customer shopping requests."""

    text = " ".join(message.strip().split())
    lowered = text.lower()
    if not lowered:
        return ShoppingInterpretation(kind=ShoppingIntentType.GENERAL_CHAT)

    if re.fullmatch(
        r"(?:yes[,.\s]+|ok(?:ay)?[,.\s]+|please[,.\s]+)*(?:approve|approved|confirm|confirmed|apply(?:\s+it|\s+changes)?|execute|proceed)(?:\s+please|\s+now)?[.!]*",
        lowered,
    ):
        return _clarification(
            "I cannot approve or execute cart changes from a chat message. Click the **Approve** button on the preview card to add those items to your cart (or ask me to build a new cart preview if none is showing)."
        )
    if re.fullmatch(
        r"(?:no[,.\s]+|please[,.\s]+)*(?:reject|rejected|deny|decline|cancel\s+(?:the\s+)?preview|do\s+not\s+apply|don'?t\s+apply)[.!]*",
        lowered,
    ):
        return _clarification(
            "I cannot reject pending operations from a chat message. Click the **Reject** button on the preview card to discard it."
        )

    if re.search(r"\b(cancel|modify|change|edit|refund)\s+(my\s+)?orders?\b", lowered):
        return _unsupported(
            "I can check your order status, but I cannot cancel, modify, or refund orders."
        )
    if re.search(r"\b(checkout|place\s+(an\s+)?order|buy\s+(now|everything|all|my\s+cart)|pay\s+for\s+(everything|my\s+cart)|pay|payment|cash\s+on\s+delivery)\b", lowered):
        return _unsupported(
            "I can help fill your cart after approval, but I cannot place orders or handle payment. Please continue through the normal checkout yourself."
        )
    if re.search(r"\b(clear|empty)\s+(my\s+)?cart\b|\bremove\b.+\bfrom\s+(my\s+)?cart\b", lowered):
        return _unsupported(
            "Removing or clearing cart items is not supported in this concierge version. I can only propose approved additions."
        )
    if re.search(r"\b(delete|remove)\b.+\b(products?|listings?)\b", lowered):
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
        or re.match(r"^(?:(?:ok(?:ay)?|sure|yes|great|no)[,\s]+)?(?:please\s+)?(?:i\s+)?(?:mean|meant|need|want|add|put)\b", lowered)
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
    ord_num_match = re.search(r"\bORD-[A-Z0-9-]+\b", text, re.IGNORECASE)
    mentions_order = bool(
        ord_num_match
        or re.search(r"\b(where\s+(is|are)\s+my\s+orders?|my\s+orders?|order\s+status|status\s+(?:of|for)\s+(?:my\s+)?order|track\s+(my\s+)?order)\b", lowered)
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
        order_number=ord_num_match.group(0).upper() if ord_num_match else None,
        order_status=status_match.group(1) if status_match and not ord_num_match and not id_match else None,
    )


def parse_shopping_constraints(text: str) -> ShoppingConstraints:
    lowered = text.lower()
    pet_type = _extract_pet_type(lowered)
    pet_age = _extract_pet_age(lowered)
    categories = _extract_categories(lowered)
    requested_items = _extract_requested_items(lowered)
    budget = _extract_budget(lowered)
    allergens = _extract_allergens(lowered)
    quantity, quantity_out_of_range = _extract_quantity(lowered)
    allow_unknown = bool(
        re.search(r"\b(accept|accepting|okay\s+with|include)\s+unknown\s+ingredients?\b", lowered)
        or re.search(r"\bi\s+understand\s+the\s+ingredients?\s+(?:are|may\s+be)\s+unknown\b", lowered)
    )
    if allergens and not categories and not _extract_need_search(text):
        categories = ["food"]
    for item in requested_items:
        if item.category not in categories and len(categories) < 3:
            categories.append(item.category)
    product_ids = [match.group(0).lower() for match in _OBJECT_ID.finditer(text)]
    search = None if requested_items else _extract_need_search(text)

    try:
        return ShoppingConstraints(
            pet_type=pet_type,
            pet_age=pet_age,
            categories=categories,
            requested_items=requested_items,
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
    if target.casefold() in {
        "product",
        "product id",
        "item",
        "item id",
        "listing",
        "listing id",
        "them",
        "those",
        "these",
        "it",
        "something",
        "anything",
        "alternative",
        "alternatives",
        "alteranative",
        "alteranatives",
        "any alternative",
        "any alternatives",
        "any alteranative",
        "any alteranatives",
        "option",
        "options",
    }:
        target = ""
    if target and len(target) < 2:
        target = ""

    # If the user wrote a natural category/keyword request (with NO quoted exact title and
    # NO 24-hex ObjectId), delegate to the smart item-slot/keyword selector so e.g.
    # "add dog harness under 3000 to my cart" matches "Reflective Nylon Dog Harness",
    # while explicit full product titles (e.g. "add AI FIXTURE Cat Chicken Free Food") stay exact.
    word_count = len(target.split())
    if not constraints.explicit_product_id and not quoted and (
        constraints.budget is not None
        or (target and _is_generic_category_target(target))
        or (constraints.requested_items and word_count <= 2)
    ):
        return None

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
        if target == "" and raw_target.strip().lower() in {
            "them",
            "those",
            "these",
            "it",
            "alternative",
            "alternatives",
            "alteranative",
            "alteranatives",
            "any alternative",
            "any alternatives",
            "any alteranative",
            "any alteranatives",
        }:
            return _clarification(
                "Please name the product (or say the pet type, category, and budget — for example: 'add dog food, bowl, and toy under ₹5000') so I can build a real cart preview."
            )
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


def _extract_requested_items(text: str) -> list[ShoppingItemRequest]:
    """Extract ordered, non-overlapping specific item slots (e.g. bed, bowl, collar)."""

    hits: list[tuple[int, int, str, list[str], str]] = []
    for pattern, category, keywords, label in _ITEM_SLOT_PATTERNS:
        for match in re.finditer(pattern, text):
            start, end = match.span()
            hits.append((start, end, category, list(keywords), label))

    # Prefer earlier and longer/more-specific matches when spans overlap.
    hits.sort(key=lambda item: (item[0], -(item[1] - item[0])))
    selected: list[ShoppingItemRequest] = []
    selected_spans: list[tuple[int, int]] = []
    occupied: list[tuple[int, int]] = []
    seen_labels: set[str] = set()
    for start, end, category, keywords, label in hits:
        if any(not (end <= s or start >= e) for s, e in occupied):
            continue
        if not keywords and any(existing.category == category for existing in selected):
            occupied.append((start, end))
            continue
        if label in seen_labels:
            occupied.append((start, end))
            continue
        # If separated strictly by "or" (e.g. "leash or harness"), merge into one slot so either
        # available match satisfies the customer's choice.
        if selected and keywords and selected[-1].keywords and selected[-1].category == category:
            between = text[selected_spans[-1][1] : start]
            if re.fullmatch(r"\s*,?\s*or\s+", between):
                merged_kw = list(dict.fromkeys(selected[-1].keywords + keywords))[:5]
                selected[-1] = ShoppingItemRequest(
                    category=category,
                    keywords=merged_kw,
                    label=f"{selected[-1].label} or {label}",
                )
                selected_spans[-1] = (selected_spans[-1][0], end)
                occupied.append((start, end))
                continue
        occupied.append((start, end))
        seen_labels.add(label)
        selected.append(ShoppingItemRequest(category=category, keywords=keywords, label=label))
        selected_spans.append((start, end))
        if len(selected) >= 6:
            break

    # Remove generic slot if a specific slot in the exact same category appeared later
    # (e.g. "food ... salmon food").
    specific_categories = {item.category for item in selected if item.keywords}
    selected = [
        item for item in selected if item.keywords or item.category not in specific_categories
    ]
    return selected


def _extract_budget(text: str) -> Optional[Decimal]:
    patterns = (
        rf"\bbudget\s*(?:of|is|to|=|:)?\s*{_MONEY}",
        rf"\b(?:increase|raise|set|change|update|bump)\s+(?:my\s+|the\s+)?budget\s*(?:to|is|=|:)?\s*{_MONEY}",
        rf"\b(?:under|below|withing?|up\s+to|less\s+than|maximum\s+of)\s+{_MONEY}",
        r"\b(\d+(?:\.\d{1,2})?)\s*(?:rupees?|rs\.?|inr)\b",
    )
    matches: list[tuple[int, str]] = []
    for pattern in patterns:
        for match in re.finditer(pattern, text):
            matches.append((match.start(), match.group(1)))
    if matches:
        # Use the latest stated budget so follow-ups like "increase budget to 4500" override earlier ones.
        matches.sort(key=lambda item: item[0])
        return _decimal_or_none(matches[-1][1])
    bare_matches = list(
        re.finditer(
            r"(?:^|[,;\s])(₹\s*\d+(?:\.\d{1,2})?|rs\.?\s*\d+(?:\.\d{1,2})?|inr\s*\d+(?:\.\d{1,2})?)(?:\s|$|,|;)",
            text,
        )
    )
    if bare_matches:
        digits = re.search(r"\d+(?:\.\d{1,2})?", bare_matches[-1].group(1))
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

    for match in re.finditer(r"\b([a-z][a-z-]{1,25})\s*(?:-|\s+)\s*free\b", text):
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
        r"\b(my|cart|for|with|and|or|a|an|the|under|below|withing?|budget|of|is|to|up\s+to|in|into|from)\b",
        r"\b(rupees?|rs|inr|least|atleast|atleat|at)\b",
        r"\b(ask|add|put|ok|okay|sure|yes|yep|hey|hi|hello|some|any|have|got|too|also|will|i|it|its|that|this|them|me|you|can|could|would|just|actually|increase|raise|set|change|update|bump|give|get|buy|order|about|around|more|else|here|there|am|be|are|has|had|do|does|did|our|your|his|her|their|all|stuff|things|one)\b",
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


def _is_generic_category_target(target: str) -> bool:
    """Return True when an 'add ... to cart' target describes only a category/filler phrase."""
    cleaned = _extract_need_search(target)
    has_category = bool(_extract_categories(target.lower()))
    return has_category and cleaned is None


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
        rule_result = self._carry_forward_context(rule_result, effective_message, list(conversation))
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
        bare_match = _BARE_BUDGET_MESSAGE.match(message)
        followup = f"budget {bare_match.group(1)}" if bare_match else message
        is_refinement = bool(re.match(r"^\s*(?:i\s+mean|no[,\s]+i\s+mean(?:t)?|actually|instead)\b", message, re.IGNORECASE))

        records = list(conversation)
        # Find the most recent unfulfilled user request; stop at any committed cart operation
        # so follow-ups like "add a bed" -> "for a dog under 5000" NEVER re-merge onto an old
        # already-completed "add food, bowl, toy" request.
        for idx in range(len(records) - 1, -1, -1):
            rec = records[idx]
            role = rec.role if isinstance(rec, LLMMessage) else rec.get("role")
            content = rec.content if isinstance(rec, LLMMessage) else rec.get("content")
            if role == "assistant" and content and _COMMITTED_MARKER.search(content):
                break
            if role == "user" and content:
                if is_refinement:
                    return message
                if _looks_like_shopping_text(content.lower()) or _looks_like_structured_need(
                    content.lower(), parse_shopping_constraints(content)
                ):
                    # If the new message itself specifies a new item slot, prefer the new slot
                    # instead of resurrecting older items from the previous message.
                    new_items = _extract_requested_items(followup.lower())
                    if new_items and not bare_match:
                        return message
                    return f"{content}; {followup}"
        return message

    @classmethod
    def _carry_forward_context(
        cls,
        result: ShoppingInterpretation,
        effective_message: str,
        conversation: Iterable[LLMMessage | Mapping[str, str]],
    ) -> ShoppingInterpretation:
        if result.kind not in {ShoppingIntentType.CART_PROPOSAL, ShoppingIntentType.CLARIFICATION}:
            return result
        base_constraints = result.constraints
        if result.kind == ShoppingIntentType.CLARIFICATION:
            parsed_current = parse_shopping_constraints(effective_message)
            if parsed_current.explicit_product_id or parsed_current.explicit_product_search:
                return result
            if parsed_current.has_shopping_direction() or parsed_current.budget is not None:
                base_constraints = parsed_current
        if base_constraints.explicit_product_id or base_constraints.explicit_product_search:
            return result
        prior_pet = base_constraints.pet_type
        prior_budget = base_constraints.budget
        if prior_pet is not None and prior_budget is not None and result.kind == ShoppingIntentType.CART_PROPOSAL:
            return result

        for previous in reversed(cls._conversation_user_messages(conversation)):
            parsed = parse_shopping_constraints(previous)
            if prior_pet is None and parsed.pet_type is not None:
                prior_pet = parsed.pet_type
            if prior_budget is None and parsed.budget is not None:
                prior_budget = parsed.budget
            if prior_pet is not None and prior_budget is not None:
                break

        updated = base_constraints.model_copy(
            update={"pet_type": prior_pet, "budget": prior_budget}
        )
        if result.kind == ShoppingIntentType.CLARIFICATION and not _missing_proposal_fields(updated):
            if not updated.quantity_out_of_range:
                return ShoppingInterpretation(kind=ShoppingIntentType.CART_PROPOSAL, constraints=updated)
        if updated == result.constraints:
            return result
        return result.model_copy(update={"constraints": updated})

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
