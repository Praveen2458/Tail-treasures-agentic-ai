import re
from decimal import Decimal, InvalidOperation
from typing import Iterable, Mapping, Optional, Tuple

from pydantic import ValidationError

from app.llm.base import LLMMessage, LLMProvider, LLMProviderError, generate_structured_output
from app.policies.validation import truncate_untrusted_text
from app.schemas.seller import (
    SellerCreateProductDraft,
    SellerIntentType,
    SellerInterpretation,
    SellerLLMOutput,
    SellerProductSelector,
    SellerReadFocus,
    SellerWriteSpec,
)

_OBJECT_ID = re.compile(r"\b[a-fA-F0-9]{24}\b")
_NUMBER = r"(?P<value>\d+(?:\.\d{1,4})?)"
_PERCENT_UNIT = r"(?P<unit>%|percent|percentage)?"
_PRICE_NUMBER = r"(\d+(?:\.\d{1,2})?)"
_MONEY_PREFIX = r"(?:₹|rs\.?|inr)?\s*"

_CATEGORIES = (
    (r"\baccessor(?:y|ies)\b", "accessories"),
    (r"\btoys?\b", "toys"),
    (r"\bfoods?\b", "food"),
    (r"\bgrooming\b", "grooming"),
    (r"\bhealth\b", "health"),
    (r"\btraining\b", "training"),
    (r"\bother\b", "other"),
)
_PET_TYPES = (
    (r"\bdogs?\b", "dog"),
    (r"\bcats?\b", "cat"),
    (r"\bbirds?\b", "bird"),
    (r"\brabbits?\b", "rabbit"),
)
_STOPWORDS = re.compile(
    r"\b(my|mine|the|a|an|all|any|products?|items?|catalog|inventory|of|for|priced|price|prices|pricing|advice|compare|comparison|please|me|to|in|on|do|i|have|how|many|what|which|are|check|review|audit|inspect|see|show|list)\b"
)
_PRODUCT_KEYWORDS = re.compile(
    r"\b(product|products|item|items|inventory|catalog|stock|restock|refill|replenish|qty|quantity|units?|price|prices|pricing|discount|margin|sale|listing|listings|sku|approve|approved|reject|rejected|confirm|confirmed|preview|update|change|edit)\b",
    re.IGNORECASE,
)
_GREETING_OR_HELP_RE = re.compile(
    r"^(?:hi|hello|hey|good\s+(?:morning|afternoon|evening)|thanks?(?:\s+you)?|thank\s+you|bye|goodbye|help|what\s+(?:can|actions?\s+can|do)\s+you\s+(?:do|help)|how\s+can\s+you\s+help|who\s+are\s+you|capabilities)\b",
    re.IGNORECASE,
)
_APPROVAL_TEXT_RE = re.compile(
    r"^(?:yes[,.\s]+|ok(?:ay)?[,.\s]+|please[,.\s]+)*(?:approve|approved|confirm|confirmed|apply(?:\s+it|\s+changes)?|execute|proceed)(?:\s+please|\s+now)?[.!]*$",
    re.IGNORECASE,
)
_REJECTION_TEXT_RE = re.compile(
    r"^(?:no[,.\s]+|please[,.\s]+)*(?:reject|rejected|deny|decline|cancel\s+(?:the\s+)?preview|do\s+not\s+apply|don'?t\s+apply)[.!]*$",
    re.IGNORECASE,
)
_CONVERSATIONAL_PREFIX_RE = re.compile(
    r"^(?:(?:hi|hey|hello|ok(?:ay)?|sure|yes|well)[,\s]+)*(?:(?:please|kindly|i\s+want\s+to|i'?d\s+like\s+to|i\s+would\s+like\s+to|i\s+need\s+to|i\s+wanna|can\s+you|could\s+you|would\s+you|will\s+you|help\s+me|let'?s|go\s+ahead\s+and|just)\s+)+",
    re.IGNORECASE,
)
_STOCK_UNIT_SUFFIX = r"(?:\s+(?:units?|qty|quantity|pieces?|pcs|in\s+stock|items?|please|now))*"
_PRONOUN_TARGETS = {"it", "its", "them", "they", "this", "that", "this product", "that product", "this item", "that item", "those"}
_EXISTENCE_QUESTION_RE = re.compile(
    r"\b(?:do\s+i\s+(?:even\s+)?have|i\s+don'?t\s+(?:even\s+)?have|does\s+.+\s+exist|is\s+.+\s+in\s+my\s+(?:products?|catalog|inventory)|where\s+is|check\s+(?:my\s+)?(?:stock|price|catalog|product)|find\s+(?:my\s+)?)\b",
    re.IGNORECASE,
)
_EXPLICIT_ALL_RE = re.compile(r"\b(?:all|every|entire|whole)\b", re.IGNORECASE)
_PRODUCT_BULLET_RE = re.compile(r"(?:^|\s)-\s+([^:\n]+?):\s+stock\s+(?:\d+|unknown)", re.IGNORECASE)
_OUT_OF_STOCK_HEADING_RE = re.compile(r"out-of-stock products\s*\(\d+\s*found\):\s*\n?\s*-\s+([^:\n]+)", re.IGNORECASE)
_CREATE_DETAIL_START = re.compile(
    r"^\s*(?:(?:name|description|category|pet[\s_]*type)\s*(?:is\s+)?[:=]|(?:price|stock)\s*(?:is\s+)?[:=]?\s*\d)",
    re.IGNORECASE,
)


def is_safe_seller_general_chat(message: str) -> bool:
    """True only for greetings/capability/help/thanks turns safe for freeform LLM chat."""
    text = " ".join(message.strip().split()).lower()
    if not text:
        return True
    if _APPROVAL_TEXT_RE.fullmatch(text) or _REJECTION_TEXT_RE.fullmatch(text):
        return False
    return bool(_GREETING_OR_HELP_RE.search(text))


def interpret_seller_request_rules(message: str) -> SellerInterpretation:
    """Deterministically interpret clear seller commands before any model fallback."""

    text = " ".join(message.strip().split())
    lowered = text.lower()
    if not lowered:
        return SellerInterpretation(kind=SellerIntentType.GENERAL_CHAT)

    if _APPROVAL_TEXT_RE.fullmatch(lowered):
        return _clarification(
            "I cannot approve or execute catalog changes from a chat message. Click the **Approve** button on the preview card to apply a pending change (or ask me to create a new preview if none is showing)."
        )
    if _REJECTION_TEXT_RE.fullmatch(lowered):
        return _clarification(
            "I cannot reject pending operations from a chat message. Click the **Reject** button on the preview card to discard it."
        )

    if _GREETING_OR_HELP_RE.search(lowered):
        return SellerInterpretation(kind=SellerIntentType.GENERAL_CHAT)

    if re.fullmatch(r"\d+(?:\.\d{1,2})?", lowered):
        return _clarification(
            f"Please clarify what `{text}` refers to — for example: 'set stock of Pro Deshedding Grooming Brush to {text}' or 'raise the base price of my cat toys under ₹500 by 8%'."
        )

    if (
        re.search(r"\b(delete|remove|erase|destroy|wipe)\b", lowered)
        and not re.search(r"\b(cart|account|profile|message|notification)\b", lowered)
        and not re.search(r"\bremove\s+\d+\s+(?:units?\s+(?:of\s+)?)?stock\b", lowered)
    ):
        return _unsupported(
            "Product deletion is not supported. Seller Copilot can only preview stock, price, and create-product changes after approval."
        )
    if re.search(r"\b(hide|hidden|unpublish|publish|visibility)\b", lowered) and (
        _PRODUCT_KEYWORDS.search(lowered)
        or re.search(r"\b(all|everything|toys?|foods?|accessories|grooming|health|training|dogs?|cats?|birds?|rabbits?)\b", lowered)
    ):
        return _unsupported(
            "Product visibility editing is not supported because the backend catalog has no visibility state."
        )
    if re.search(r"\b(mark|put|enable|turn\s+on|toggle)\b.+\bon\s+sale\b", lowered):
        return _unsupported(
            "Enabling or toggling sale state is not supported in v1. Seller Copilot can edit base prices, or sale prices on products already marked on sale."
        )
    if re.search(
        r"\b(cart|place\s+(?:an\s+)?order|checkout\b|buy\s+now|cash\s+on\s+delivery|cancel\s+(?:my\s+)?order)\b",
        lowered,
    ):
        return _unsupported(
            "Shopping cart and order checkout tools are not available to seller accounts."
        )

    cmd_text = _strip_conversational_prefix(text)
    cmd_lowered = cmd_text.lower()

    if re.match(r"^(create|add)\b", cmd_lowered) and re.search(r"\b(product|listing|item)\b", cmd_lowered):
        return _interpret_create_product(cmd_text)

    write_result = _interpret_write_command(cmd_text)
    if write_result is not None:
        return write_result

    if re.search(
        r"\b(price advice|pricing advice|pricing sanity|compare (my )?prices?|price comparison|compared to competitors|check (my )?prices?|review (my )?prices?|audit (my )?prices?|overpric(?:ed|ing)|underpric(?:ed|ing)|too expensive|too cheap|priced too high|priced too low|prices?\s+(?:are\s+)?(?:too high|too low|competitive|fair))\b",
        cmd_lowered,
    ):
        selector = parse_product_selector(_strip_command_prefix(cmd_lowered))
        return SellerInterpretation(
            kind=SellerIntentType.PRICE_ADVICE,
            read_filter=selector.to_product_filter(),
        )

    stock_bound = _parse_stock_bound_query(cmd_lowered)
    if stock_bound is not None:
        return stock_bound

    extremum = _parse_extremum_query(cmd_lowered)
    if extremum is not None:
        return extremum

    if re.search(r"\b(invalid|inconsistent|broken)\b.*\bsale\b|\bsale\b.*\b(data|state|price)\b", cmd_lowered):
        return SellerInterpretation(
            kind=SellerIntentType.READ_INVENTORY,
            read_focus=SellerReadFocus.INVALID_SALE_DATA,
        )

    if re.search(r"\bout[- ]of[- ]stoc?k\b", cmd_lowered):
        selector = SellerProductSelector(stock_state="out_of_stock")
        return SellerInterpretation(
            kind=SellerIntentType.READ_INVENTORY,
            read_focus=SellerReadFocus.OUT_OF_STOCK,
            read_filter=selector.to_product_filter(),
        )

    if "low stock" in cmd_lowered or "low-stock" in cmd_lowered:
        selector = SellerProductSelector(stock_state="low_stock")
        return SellerInterpretation(
            kind=SellerIntentType.READ_INVENTORY,
            read_focus=SellerReadFocus.LOW_STOCK,
            read_filter=selector.to_product_filter(),
        )

    if (
        not re.search(r"\bnot on sale\b|\bnon[- ]sale\b", cmd_lowered)
        and re.search(r"\b(on sale|sale items|sale products)\b", cmd_lowered)
        and re.search(
            r"\b(show|list|which|what|display|see|view)\b",
            cmd_lowered,
        )
    ):
        selector = SellerProductSelector(on_sale=True)
        return SellerInterpretation(
            kind=SellerIntentType.READ_INVENTORY,
            read_focus=SellerReadFocus.ON_SALE,
            read_filter=selector.to_product_filter(),
        )

    if re.match(r"^(?:all\s+)?(?:my\s+)?(?:products?|listings?|inventory|catalog)\s*\??$", cmd_lowered):
        return SellerInterpretation(
            kind=SellerIntentType.READ_INVENTORY,
            read_filter=SellerProductSelector().to_product_filter(),
        )

    stock_or_price_query = re.match(
        r"^(?:(?:what(?:'?s|\s+is|\s+are)|tell\s+me|give\s+me)\s+(?:the\s+)?)?(?:stock|price|base\s+price|sale\s+price|quantity)\s+(?:of|for)\s+(.+?)\s*\??$",
        cmd_lowered,
    )
    if stock_or_price_query:
        target = stock_or_price_query.group(1).strip(" ?.")
        if target in _PRONOUN_TARGETS:
            return _clarification(
                "Which product would you like me to check? Tell me the product name or ask 'list all my products'."
            )
        selector = parse_product_selector(target)
        return SellerInterpretation(
            kind=SellerIntentType.READ_INVENTORY,
            read_filter=selector.to_product_filter(),
        )

    if re.match(r"^(?:do i (?:even )?have|how many\b|what products do i have|check(?: (?:the )?(?:stock|price) of)?|find)\b", cmd_lowered):
        target = re.sub(
            r"^(?:do i (?:even )?have|check(?:\s+(?:the\s+)?(?:stock|price)\s+of)?|find)\s+",
            "",
            cmd_lowered,
        ).strip(" ?.")
        if target in _PRONOUN_TARGETS:
            return _clarification(
                "Which product would you like me to check in your catalog? Tell me the product name or ask 'list all my products'."
            )
        selector = parse_product_selector(target if cmd_lowered.startswith(("check ", "find ", "do i ")) else cmd_lowered)
        return SellerInterpretation(
            kind=SellerIntentType.READ_INVENTORY,
            read_filter=selector.to_product_filter(),
        )

    if re.match(r"^(show|list|display|view|get|give me|what are|which are|which|what)\b", cmd_lowered):
        selector = parse_product_selector(_strip_command_prefix(cmd_lowered))
        if _PRODUCT_KEYWORDS.search(cmd_lowered) or _selector_has_selection(selector):
            return SellerInterpretation(
                kind=SellerIntentType.READ_INVENTORY,
                read_filter=selector.to_product_filter(),
            )

    if _is_vague_catalog_request(cmd_lowered):
        return _clarification(
            "I need a specific catalog change before creating a preview. Tell me the product selection, whether you mean stock, base price, or sale price, and the exact amount or percentage."
        )

    return SellerInterpretation(kind=SellerIntentType.GENERAL_CHAT)


def _parse_stock_bound_query(cmd_lowered: str) -> Optional[SellerInterpretation]:
    if not re.search(r"\b(stock|units?|qty|quantity|inventory)\b", cmd_lowered):
        return None
    # Do not hijack write commands (e.g. "raise base price of products with stock under 10 by 5%").
    if re.search(
        r"\b(set|update|change|raise|increase|increment|decrease|decrement|reduce|lower|drop|cut|discount|restock|refill|replenish|add|subtract|remove)\b",
        cmd_lowered,
    ):
        return None

    min_stock: Optional[int] = None
    max_stock: Optional[int] = None

    between = re.search(r"\bbetween\s+(\d+)\s+(?:and|to|-)\s+(\d+)\b", cmd_lowered)
    if between:
        lo, hi = int(between.group(1)), int(between.group(2))
        if lo <= hi:
            min_stock, max_stock = lo, hi

    if max_stock is None:
        lte = re.search(
            r"\b(?:at\s+most|no\s+more\s+than|up\s+to|<=)\s*(\d+)\b|\b(\d+)\s+or\s+(?:less|fewer)\b",
            cmd_lowered,
        )
        if lte:
            max_stock = int(lte.group(1) or lte.group(2))
        else:
            lt = re.search(
                r"\b(?:less\s+than|fewer\s+than|below|under|lower\s+than)\s+(\d+)\b|stock\s*<\s*(\d+)\b",
                cmd_lowered,
            )
            if lt:
                bound = int(lt.group(1) or lt.group(2))
                max_stock = max(0, bound - 1) if bound > 0 else 0

    if min_stock is None:
        gte = re.search(
            r"\b(?:at\s+least|no\s+less\s+than|>=)\s*(\d+)\b|\b(\d+)\s+or\s+more\b",
            cmd_lowered,
        )
        if gte:
            min_stock = int(gte.group(1) or gte.group(2))
        else:
            gt = re.search(
                r"\b(?:more\s+than|greater\s+than|above|over|higher\s+than)\s+(\d+)\b|stock\s*>\s*(\d+)\b",
                cmd_lowered,
            )
            if gt:
                min_stock = int(gt.group(1) or gt.group(2)) + 1

    if min_stock is None and max_stock is None:
        return None
    if min_stock is not None and max_stock is not None and min_stock > max_stock:
        return _clarification("That stock range is inverted (minimum exceeds maximum). Please restate it.")

    selector = SellerProductSelector(min_stock=min_stock, max_stock=max_stock)
    return SellerInterpretation(
        kind=SellerIntentType.READ_INVENTORY,
        read_focus=SellerReadFocus.ALL,
        read_filter=selector.to_product_filter(),
    )


def _parse_extremum_query(cmd_lowered: str) -> Optional[SellerInterpretation]:
    if re.search(r"\b(?:lowest|least|minimum|min|smallest)\s+(?:in\s+)?stock\b|\bstock\s+is\s+(?:the\s+)?lowest\b", cmd_lowered):
        return SellerInterpretation(
            kind=SellerIntentType.READ_INVENTORY,
            read_focus=SellerReadFocus.LOWEST_STOCK,
            read_filter=SellerProductSelector().to_product_filter(),
        )
    if re.search(r"\b(?:highest|most|maximum|max|largest|biggest)\s+(?:in\s+)?stock\b|\bstock\s+is\s+(?:the\s+)?highest\b", cmd_lowered):
        return SellerInterpretation(
            kind=SellerIntentType.READ_INVENTORY,
            read_focus=SellerReadFocus.HIGHEST_STOCK,
            read_filter=SellerProductSelector().to_product_filter(),
        )
    if re.search(r"\b(?:cheapest|least\s+expensive|lowest\s+(?:base\s+|effective\s+)?price)\b", cmd_lowered):
        return SellerInterpretation(
            kind=SellerIntentType.READ_INVENTORY,
            read_focus=SellerReadFocus.LOWEST_PRICE,
            read_filter=SellerProductSelector().to_product_filter(),
        )
    if re.search(r"\b(?:most\s+expensive|priciest|highest\s+(?:base\s+|effective\s+)?price)\b", cmd_lowered):
        return SellerInterpretation(
            kind=SellerIntentType.READ_INVENTORY,
            read_focus=SellerReadFocus.HIGHEST_PRICE,
            read_filter=SellerProductSelector().to_product_filter(),
        )
    return None


def _selector_has_selection(selector: SellerProductSelector) -> bool:
    return bool(
        selector.product_ids
        or selector.search
        or selector.category is not None
        or selector.pet_type is not None
        or selector.on_sale is not None
        or selector.stock_state != "any"
        or selector.min_stock is not None
        or selector.max_stock is not None
        or selector.min_base_price is not None
        or selector.max_base_price is not None
        or selector.min_effective_price is not None
        or selector.max_effective_price is not None
    )


def parse_product_selector(target_text: str) -> SellerProductSelector:
    working = f" {target_text.lower().strip()} "
    product_ids = [match.group(0).lower() for match in _OBJECT_ID.finditer(working)]
    working = _OBJECT_ID.sub(" ", working)

    minimum, working = _extract_price_constraint(
        working,
        rf"\b(?:above|over|more than)\s+{_MONEY_PREFIX}{_PRICE_NUMBER}",
    )
    maximum, working = _extract_price_constraint(
        working,
        rf"\b(?:under|below|less than)\s+{_MONEY_PREFIX}{_PRICE_NUMBER}",
    )

    on_sale: Optional[bool] = None
    if re.search(r"\bnot on sale\b|\bnon[- ]sale\b", working):
        on_sale = False
        working = re.sub(r"\bnot on sale\b|\bnon[- ]sale\b", " ", working)
    elif re.search(r"\bon sale\b|\bsale items\b|\bsale products\b", working):
        on_sale = True
        working = re.sub(r"\bon sale\b|\bsale items\b|\bsale products\b", " ", working)

    stock_state = "any"
    if re.search(r"\bout[- ]of[- ]stoc?k\b", working):
        stock_state = "out_of_stock"
        working = re.sub(r"\bout[- ]of[- ]stoc?k\b", " ", working)
    elif re.search(r"\blow[- ]stock\b", working):
        stock_state = "low_stock"
        working = re.sub(r"\blow[- ]stock\b", " ", working)
    elif re.search(r"\bin[- ]stock\b", working):
        stock_state = "in_stock"
        working = re.sub(r"\bin[- ]stock\b", " ", working)

    explicit_search = _extract_explicit_product_name(target_text)
    category = None
    pet_type = None

    if explicit_search is None:
        for pattern, value in _CATEGORIES:
            if re.search(pattern, working):
                category = value
                working = re.sub(pattern, " ", working)
                break
        if re.search(r"\ball pets?\b", working):
            pet_type = "all"
            working = re.sub(r"\ball pets?\b", " ", working)
        else:
            for pattern, value in _PET_TYPES:
                if re.search(pattern, working):
                    pet_type = value
                    working = re.sub(pattern, " ", working)
                    break

    search = explicit_search
    if search is None:
        residual = _STOPWORDS.sub(" ", working)
        residual = re.sub(r"[^a-z0-9\s]", " ", residual)
        residual = " ".join(residual.split())
        if len(residual) >= 2 and residual not in {"sale", "base", "stock"}:
            search, _ = truncate_untrusted_text(residual, max_length=100)

    return SellerProductSelector(
        product_ids=product_ids,
        search=search or None,
        category=category,
        pet_type=pet_type,
        on_sale=on_sale,
        stock_state=stock_state,
        min_base_price=minimum,
        max_base_price=maximum,
    )


def _interpret_write_command(text: str) -> Optional[SellerInterpretation]:
    lowered = text.lower()

    adjust_price = re.match(
        rf"^(?P<direction>raise|increase|decrease|reduce|lower|drop|cut)\s+(?:the\s+)?(?P<field>base\s+price|sale\s+price|price)\s+(?:of|for)\s+(?P<target>.+?)\s+by\s+{_MONEY_PREFIX}{_NUMBER}\s*{_PERCENT_UNIT}$",
        lowered,
    )
    if adjust_price:
        return _build_adjustment_interpretation(adjust_price, price=True)

    direct_discount = re.match(
        rf"^(?:please\s+)?discount\s+(?:(?:the\s+)?(?P<field1>base\s+price|sale\s+price)\s+(?:of|for)\s+(?P<target1>.+?)|(?P<target2>.+?)\s+(?P<field2>base\s+price|sale\s+price))\s+by\s+{_MONEY_PREFIX}{_NUMBER}\s*{_PERCENT_UNIT}$",
        lowered,
    )
    if direct_discount:
        field = _normalize_field(direct_discount.group("field1") or direct_discount.group("field2"))
        target = direct_discount.group("target1") or direct_discount.group("target2")
        percent = (direct_discount.group("unit") or "").lower() in {"%", "percent", "percentage"}
        if not percent and not _has_explicit_money_prefix(direct_discount):
            return _clarification("Did you mean a percent discount or a rupee amount? Try '10%' or '₹50'.")
        val = -Decimal(direct_discount.group("value"))
        if percent:
            action_type = "adjust_base_price_percent" if field == "base_price" else "adjust_sale_price_percent"
        else:
            action_type = "adjust_base_price_amount" if field == "base_price" else "adjust_sale_price_amount"
        return _build_write_interpretation(action_type=action_type, value=val, target=target)

    adjust_stock = re.match(
        rf"^(?P<direction>increase|increment|bump|decrease|decrement|reduce|raise|add|subtract)\s+(?:the\s+)?stock\s+(?:of|for)\s+(?P<target>.+?)\s+by\s+(?P<value>\d+){_STOCK_UNIT_SUFFIX}\s*[.!?]?$",
        lowered,
    )
    if adjust_stock:
        direction = adjust_stock.group("direction")
        sign = Decimal("-1") if direction in {"decrease", "decrement", "reduce", "subtract"} else Decimal("1")
        return _build_write_interpretation(
            action_type="adjust_stock",
            value=sign * Decimal(adjust_stock.group("value")),
            target=adjust_stock.group("target"),
        )

    add_stock_short = re.match(
        rf"^(?:please\s+)?(?P<direction>add|subtract|remove)\s+(?P<value>\d+)\s+(?:units?\s+(?:of\s+)?)?stock\s+(?:to|for|from)\s+(?P<target>.+?)\s*[.!?]?$",
        lowered,
    )
    if add_stock_short:
        direction = add_stock_short.group("direction")
        sign = Decimal("-1") if direction in {"subtract", "remove"} else Decimal("1")
        return _build_write_interpretation(
            action_type="adjust_stock",
            value=sign * Decimal(add_stock_short.group("value")),
            target=add_stock_short.group("target"),
        )

    discount_cmd = re.match(
        rf"^(?:please\s+)?(?:give|apply|offer|set)\s+(?:a\s+)?{_MONEY_PREFIX}{_NUMBER}\s*{_PERCENT_UNIT}\s+discount\s+on\s+(?:the\s+)?(?P<field>base\s+price|sale\s+price|price)\s+(?:of|for)\s+(?P<target>.+?)\s*$",
        lowered,
    )
    if discount_cmd:
        field = _normalize_field(discount_cmd.group("field"))
        if field == "price":
            return _price_kind_clarification()
        unit = (discount_cmd.group("unit") or "").lower()
        percent = unit in {"%", "percent", "percentage"}
        if not percent and not _has_explicit_money_prefix(discount_cmd):
            return _clarification("Did you mean a percent discount or a rupee amount? Try '10%' or '₹50'.")
        val = -Decimal(discount_cmd.group("value"))
        if percent:
            action_type = "adjust_base_price_percent" if field == "base_price" else "adjust_sale_price_percent"
        else:
            action_type = "adjust_base_price_amount" if field == "base_price" else "adjust_sale_price_amount"
        return _build_write_interpretation(
            action_type=action_type,
            value=val,
            target=discount_cmd.group("target"),
        )

    set_command = re.match(
        rf"^(?:set|update|change)\s+(?:the\s+)?(?P<field>base\s+price|sale\s+price|price|stock)\s+(?:of|for)\s+(?P<target>.+?)\s+(?:to|with|at)\s+{_MONEY_PREFIX}{_NUMBER}{_STOCK_UNIT_SUFFIX}\s*[.!?]?$",
        lowered,
    )
    if set_command:
        field = _normalize_field(set_command.group("field"))
        if field == "price":
            return _price_kind_clarification()
        action_type = {
            "stock": "set_stock",
            "base_price": "set_base_price",
            "sale_price": "set_sale_price",
        }[field]
        return _build_write_interpretation(
            action_type=action_type,
            value=Decimal(set_command.group("value")),
            target=set_command.group("target"),
        )

    target_first_set = re.match(
        rf"^(?:set|update|change)\s+(?P<target>.+?)\s+(?P<field>base\s+price|sale\s+price|price|stock)\s+(?:to|with|at)\s+{_MONEY_PREFIX}{_NUMBER}{_STOCK_UNIT_SUFFIX}\s*[.!?]?$",
        lowered,
    )
    if target_first_set:
        field = _normalize_field(target_first_set.group("field"))
        if field == "price":
            return _price_kind_clarification()
        action_type = {
            "stock": "set_stock",
            "base_price": "set_base_price",
            "sale_price": "set_sale_price",
        }[field]
        return _build_write_interpretation(
            action_type=action_type,
            value=Decimal(target_first_set.group("value")),
            target=target_first_set.group("target"),
        )

    # Natural stock phrasing like:
    # - "all out of stock products and make them 34"
    # - "restock my pro deshedding grooming brush to 45"
    # - "stock Pro Deshedding Grooming Brush with 45 quantity"
    # - "refill Oatmeal Soothing Dog Shampoo to 20 units"
    natural_stock_set = re.match(
        rf"^(?:(?:take|find|get)\s+(?P<target>(?:all\s+|my\s+)?(?:out[- ]of[- ]stoc?k|low[- ]stock)\s+(?:products?|items?))\s+(?:and\s+)?(?:make|set|update|change)\s+(?:them|it|their\s+stock)\s+(?:to\s+|with\s+)?|(?P<target2>(?:all\s+|my\s+)?(?:out[- ]of[- ]stoc?k|low[- ]stock)\s+(?:products?|items?))\s+(?:and\s+)?(?:make|set|update|change)\s+(?:them|it|their\s+stock)\s+(?:to\s+|with\s+)?|(?:restock|refill|replenish|stock|fill)\s+(?P<restock_target>.+?)\s+(?:to|with|at)\s+)(?P<value>\d+){_STOCK_UNIT_SUFFIX}\s*[.!?]?$",
        lowered,
    )
    if natural_stock_set:
        raw_target = (
            natural_stock_set.group("target")
            or natural_stock_set.group("target2")
            or natural_stock_set.group("restock_target")
        ).strip()
        if raw_target.lower() in _PRONOUN_TARGETS:
            return _clarification(
                "Which product should I restock? Please name the product or specify a filter (like 'out of stock products')."
            )
        return _build_write_interpretation(
            action_type="set_stock",
            value=Decimal(natural_stock_set.group("value")),
            target=raw_target,
        )

    # Clear incomplete stock edit commands (missing amount) instead of vague LLM fallback.
    incomplete_adj = re.match(
        r"^(?P<verb>increase|increment|bump|decrease|decrement|reduce|raise|add|subtract)\s+(?:the\s+|its\s+|their\s+)?stock(?:\s+(?:of|for)\s+(?P<target>.+?))?\s*[.!?]?$",
        lowered,
    )
    if incomplete_adj:
        target = (incomplete_adj.group("target") or "").strip()
        if target and target not in _PRONOUN_TARGETS:
            return _clarification(f'By how much should I {incomplete_adj.group("verb")} the stock of "{target}"?')
        return _clarification(f'Which product\'s stock should I {incomplete_adj.group("verb")}, and by how much?')

    write_verb = re.search(
        r"\b(set|raise|increase|increment|decrease|reduce|lower|change|update|adjust|restock|refill|replenish|fill)\b",
        lowered,
    )
    explicit_price_kind = re.search(r"\b(base|sale)\s+price\b", lowered)
    if write_verb and re.search(r"\bprice\b", lowered) and not explicit_price_kind:
        return _price_kind_clarification()

    if re.search(r"\b(base\s+price|sale\s+price|price|stock)\b", lowered) and write_verb:
        return SellerInterpretation(
            kind=SellerIntentType.CLARIFICATION,
            clarification_question=(
                "I could not parse that catalog edit exactly. Use a form such as: 'raise the base price of my cat toys under ₹500 by 8%' or 'set stock of <product> to 12'."
            ),
            allow_model_fallback=True,
        )
    return None


def _has_explicit_money_prefix(match: re.Match) -> bool:
    value_start = match.start("value")
    preceding = match.string[max(0, value_start - 8) : value_start].lower()
    return bool(re.search(r"(?:₹|rs\.?|inr)\s*$", preceding))


def _build_adjustment_interpretation(match: re.Match, *, price: bool) -> SellerInterpretation:
    field = _normalize_field(match.group("field"))
    if field == "price":
        return _price_kind_clarification()

    direction = match.group("direction")
    sign = Decimal("-1") if direction in {"decrease", "reduce", "lower", "drop", "cut"} else Decimal("1")
    value = sign * Decimal(match.group("value"))
    percent = (match.group("unit") or "").lower() in {"%", "percent", "percentage"}
    if not percent and not _has_explicit_money_prefix(match):
        return _clarification(
            "Did you mean a currency amount or a percentage? Please restate using a form such as 'by ₹8' or 'by 8%'."
        )

    if percent:
        action_type = "adjust_base_price_percent" if field == "base_price" else "adjust_sale_price_percent"
    else:
        action_type = "adjust_base_price_amount" if field == "base_price" else "adjust_sale_price_amount"
    return _build_write_interpretation(
        action_type=action_type,
        value=value,
        target=match.group("target"),
    )


def _build_write_interpretation(action_type: str, value: Decimal, target: str) -> SellerInterpretation:
    try:
        selector = parse_product_selector(target)
        spec = SellerWriteSpec(action_type=action_type, value=value, selector=selector)
    except (ValueError, ValidationError, InvalidOperation):
        return _clarification(
            "I could not understand that product selection or numeric value exactly. Please narrow the selection and restate the value."
        )
    return SellerInterpretation(kind=SellerIntentType.UPDATE_PRODUCTS, write=spec)


def _interpret_create_product(text: str) -> SellerInterpretation:
    lowered = text.lower()
    name = _extract_text_field(text, "name") or _extract_quoted_after(text, ("named", "called"))
    description = _extract_text_field(text, "description")
    category = _extract_enum_field(lowered, "category", [value for _, value in _CATEGORIES])
    pet_type = _extract_pet_type_field(lowered)
    price = _extract_money_field(lowered)
    stock = _extract_stock_field(lowered)

    concept = None
    if name is None or description is None or category is None or pet_type is None:
        concept = _extract_creation_concept(text)
        if concept:
            inferred = parse_product_selector(concept)
            category = category or inferred.category
            pet_type = pet_type or inferred.pet_type

    if name is None and concept:
        cleaned = re.sub(r"\s+", " ", concept).strip(" .;-")
        words = cleaned.split()[:8]
        if words:
            name = " ".join(words).title()[:100].strip()

    if description is None and concept:
        cleaned = " ".join(concept.strip(" .;-").split())
        if len(cleaned) >= 10:
            description = cleaned[0:500]
        elif name:
            description = f"{name} catalog listing draft for pets."

    try:
        draft = SellerCreateProductDraft(
            name=name,
            description=description,
            category=category,
            pet_type=pet_type,
            price=price,
            stock=stock,
        )
    except ValidationError:
        return _clarification(
            "The product draft has an invalid field. Check the name, description, category, pet type, positive price, and nonnegative stock."
        )

    missing = draft.missing_required_fields()
    if missing:
        return _clarification(
            "I can draft that product, but I still need: "
            + ", ".join(missing)
            + ". You can reply as: name=...; description=...; category=...; pet_type=...; price=...; stock=..."
        )
    return SellerInterpretation(kind=SellerIntentType.CREATE_PRODUCT, create=draft)


def _extract_text_field(text: str, field_name: str) -> Optional[str]:
    match = re.search(
        rf"\b{re.escape(field_name)}\s*[:=]\s*(\"[^\"]+\"|'[^']+'|.+?)(?=\s*[,;|]\s*(?:name|description|category|pet[\s_]*type|price|stock)\s*[:=]|\s*[;|]|$)",
        text,
        re.IGNORECASE,
    )
    if not match:
        return None
    value = match.group(1).strip().strip('"\'').strip(" ,;|")
    return value or None


def _extract_quoted_after(text: str, markers: Iterable[str]) -> Optional[str]:
    for marker in markers:
        match = re.search(rf"\b{marker}\s+[\"']([^\"']{{2,100}})[\"']", text, re.IGNORECASE)
        if match:
            return match.group(1).strip()
    return None


def _extract_enum_field(text: str, field_name: str, values: Iterable[str]) -> Optional[str]:
    for value in values:
        if re.search(rf"\b{re.escape(field_name)}\s*(?:is\s*)?[:=]?\s*{re.escape(value)}\b", text):
            return value
    return None


def _extract_pet_type_field(text: str) -> Optional[str]:
    match = re.search(
        r"\bpet[\s_]*type\s*(?:is\s*)?[:=]?\s*(dog|cat|bird|rabbit|all|other)\b",
        text,
    )
    return match.group(1) if match else None


def _extract_money_field(text: str) -> Optional[Decimal]:
    match = re.search(
        rf"\b(?:price\s*(?:is\s*|of\s*)?[:=]?|priced\s+at)\s*{_MONEY_PREFIX}{_PRICE_NUMBER}\b",
        text,
    )
    if not match:
        return None
    return Decimal(match.group(1))


def _extract_stock_field(text: str) -> Optional[int]:
    match = re.search(r"\bstock\s*(?:is\s*)?[:=]?\s*(\d+)\b", text)
    if not match:
        match = re.search(r"\bwith\s+(\d+)\s+(?:in\s+)?stock\b", text)
    return int(match.group(1)) if match else None


def _extract_creation_concept(text: str) -> Optional[str]:
    match = re.search(
        rf"^(?:create|add)\s+(?:a\s+)?(?:new\s+)?(?:product|listing|item)?\s*(?:for\s+)?(?P<concept>.+?)(?=\s+(?:price\s*(?:[:=]|is\b)|priced\s+at|stock\s*(?:[:=]|is\b)|with\s+\d+\s+(?:in\s+)?stock)\b|$)",
        text,
        re.IGNORECASE,
    )
    if not match:
        return None
    concept = match.group("concept").strip(" ,;")
    generic_concepts = {"a product", "an item", "item", "listing", "new product", "product"}
    if (
        not concept
        or concept.lower() in generic_concepts
        or re.fullmatch(r"(name|description|category|pet\s*type).*", concept, re.IGNORECASE)
    ):
        return None
    return concept


def _extract_price_constraint(text: str, pattern: str) -> Tuple[Optional[Decimal], str]:
    match = re.search(pattern, text)
    if not match:
        return None, text
    value = Decimal(match.group(1))
    cleaned = text[: match.start()] + " " + text[match.end() :]
    return value, cleaned


def _extract_explicit_product_name(target_text: str) -> Optional[str]:
    quoted = re.search(r"[\"']([^\"']{2,100})[\"']", target_text)
    if quoted:
        return " ".join(quoted.group(1).strip().split()) or None
    named = re.search(r"\b(?:named|called)\s+([^,;|]+)", target_text, re.IGNORECASE)
    if named:
        candidate = named.group(1).strip().strip(".")
        candidate = re.split(r"\s+(?:under|below|above|over|less than|more than)\s+", candidate, maxsplit=1)[0]
        candidate = " ".join(candidate.split())
        if len(candidate) >= 2:
            return candidate[:100]
    return None


def _normalize_field(field: str) -> str:
    return re.sub(r"\s+", "_", field.lower().strip())


def _strip_conversational_prefix(text: str) -> str:
    return _CONVERSATIONAL_PREFIX_RE.sub("", text).strip()


def _strip_command_prefix(text: str) -> str:
    return re.sub(
        r"^(please\s+)?(show|list|display|view|get|what are|which are|which|what|compare|give me|tell me about)\s+",
        "",
        text,
    ).strip()


def _is_vague_catalog_request(lowered: str) -> bool:
    vague_patterns = (
        r"^(fix|update|change|adjust)\s+(my\s+)?(prices?|products?|inventory|catalog)\.?!?$",
        r"^(help\s+)?(fix|update|change|adjust)\s+(my\s+)?(prices?|products?|inventory|catalog)\.?!?$",
        r"^update\s+my\s+products?\b(?:(?!\b(?:stock|base\s+price|sale\s+price)\b).)*$",
    )
    return any(re.match(pattern, lowered) for pattern in vague_patterns)


def _price_kind_clarification() -> SellerInterpretation:
    return _clarification(
        "Did you mean the base price or the sale price? Please restate the request using 'base price' or 'sale price'."
    )


def _clarification(question: str) -> SellerInterpretation:
    return SellerInterpretation(
        kind=SellerIntentType.CLARIFICATION,
        clarification_question=question,
    )


def _unsupported(reason: str) -> SellerInterpretation:
    return SellerInterpretation(
        kind=SellerIntentType.UNSUPPORTED,
        refusal_reason=reason,
    )


class SellerRequestInterpreter:
    """Rule-first interpreter with a constrained structured-model fallback."""

    def __init__(self, llm_provider: LLMProvider):
        self._llm_provider = llm_provider

    async def interpret(
        self,
        message: str,
        *,
        conversation: Iterable[LLMMessage | Mapping[str, str]] = (),
    ) -> SellerInterpretation:
        conversation = list(conversation)
        effective_message = self._merge_price_unit_followup(message, conversation)
        effective_message = self._merge_price_kind_followup(effective_message, conversation)
        effective_message = self._merge_create_followup(effective_message, conversation)
        effective_message = self._merge_stock_followup(effective_message, conversation)
        effective_message = self._merge_product_pronoun_followup(effective_message, conversation)
        pending_result = self._merge_pending_write_followup(effective_message, conversation)
        if pending_result is not None:
            if isinstance(pending_result, SellerInterpretation):
                return pending_result
            effective_message = pending_result
        rule_result = interpret_seller_request_rules(effective_message)
        should_try_model = (
            rule_result.kind == SellerIntentType.GENERAL_CHAT
            or (
                rule_result.kind == SellerIntentType.CLARIFICATION
                and rule_result.allow_model_fallback
            )
        )
        if not should_try_model:
            return rule_result
        if rule_result.kind == SellerIntentType.GENERAL_CHAT and not _PRODUCT_KEYWORDS.search(effective_message):
            return rule_result
        if rule_result.kind == SellerIntentType.GENERAL_CHAT and is_safe_seller_general_chat(effective_message):
            return rule_result

        try:
            model_output = await generate_structured_output(
                self._llm_provider,
                prompt=self._model_prompt(effective_message),
                output_model=SellerLLMOutput,
                user_role="seller",
                purpose="seller_request_interpretation",
            )
            converted = self._convert_model_output(model_output)
            # Never allow an LLM fallback to silently broaden a vague request into
            # an unfiltered bulk write across the seller's entire catalog.
            if (
                converted.kind == SellerIntentType.UPDATE_PRODUCTS
                and converted.write is not None
                and not _selector_has_selection(converted.write.selector)
                and not _EXPLICIT_ALL_RE.search(effective_message)
            ):
                return _clarification(
                    "Which product(s) should I update? Please name the product or specify a filter (like 'out of stock products' or 'cat toys under ₹500')."
                )
            return converted
        except (LLMProviderError, ValidationError, ValueError):
            return _clarification(
                "I can help with seller inventory and catalog edits, but I need the exact products, field, and value. For example: 'raise the base price of my cat toys under ₹500 by 8%'."
            )

    @staticmethod
    def _conversation_messages(
        conversation: Iterable[LLMMessage | Mapping[str, str]],
    ) -> list[tuple[str, str]]:
        messages: list[tuple[str, str]] = []
        for record in conversation:
            if isinstance(record, LLMMessage):
                role, content = record.role, record.content
            else:
                role, content = record.get("role"), record.get("content")
            if role in {"user", "assistant"} and content:
                messages.append((role, content))
        return messages

    @staticmethod
    def _conversation_user_messages(
        conversation: Iterable[LLMMessage | Mapping[str, str]],
    ) -> list[str]:
        return [
            content
            for role, content in SellerRequestInterpreter._conversation_messages(conversation)
            if role == "user"
        ]

    @classmethod
    def _last_referenced_product_name(
        cls,
        conversation: Iterable[LLMMessage | Mapping[str, str]],
    ) -> Optional[str]:
        for role, content in reversed(cls._conversation_messages(conversation)):
            if role == "assistant":
                bullets = _PRODUCT_BULLET_RE.findall(content)
                if len(bullets) == 1:
                    return bullets[0].strip()
                oos_match = _OUT_OF_STOCK_HEADING_RE.search(content)
                if oos_match:
                    return oos_match.group(1).strip()
            else:
                # Check explicit product lookups/restocks in prior user turn.
                m = re.search(
                    r"\b(?:stock|price)\s+of\s+([^?.!]+?)(?:\s+to\s+\d+|\s+with\s+\d+|\s+by\s+\d+|$|[?.!])",
                    content,
                    re.IGNORECASE,
                )
                if m and m.group(1).strip().lower() not in _PRONOUN_TARGETS:
                    return m.group(1).strip()
                m2 = re.search(
                    r"\b(?:restock|refill|replenish|stock|fill)\s+(?:my\s+)?([^?.!]+?)\s+(?:to|with|at)\s+\d+",
                    content,
                    re.IGNORECASE,
                )
                if m2 and m2.group(1).strip().lower() not in _PRONOUN_TARGETS:
                    return m2.group(1).strip()
        return None

    @classmethod
    def _merge_product_pronoun_followup(
        cls,
        message: str,
        conversation: Iterable[LLMMessage | Mapping[str, str]],
    ) -> str:
        low = message.lower().strip()
        if not re.search(
            r"\b(?:i\s+don'?t\s+(?:even\s+)?have\s+(?:it|that|this)|do\s+i\s+(?:even\s+)?have\s+(?:it|that|this)|is\s+(?:it|that|this)\s+(?:in\s+my\s+(?:products?|catalog|inventory)|out\s+of\s+stock|low\s+stock|on\s+sale)|what(?:'?s|\s+is)\s+its\s+(?:stock|price)|check\s+(?:it|that|this))\b",
            low,
        ):
            return message
        product_name = cls._last_referenced_product_name(conversation)
        if not product_name:
            return message
        if "price" in low:
            return f'price of "{product_name}"'
        return f'stock of "{product_name}"'

    @classmethod
    def _merge_pending_write_followup(
        cls,
        message: str,
        conversation: Iterable[LLMMessage | Mapping[str, str]],
    ) -> Optional[str | SellerInterpretation]:
        """Resolve multi-turn clarifications for pending stock edits.

        Handles:
        - Assistant asked 'Which product...' (with or without an amount), user replied with a product name.
        - Assistant asked 'By how much...' / 'What stock...', user replied with a number.
        Stops at any completed/rejected operation message so old edits never revive.
        """
        msgs = cls._conversation_messages(conversation)
        if not msgs:
            return None

        last_role, last_content = msgs[-1]
        if last_role != "assistant":
            return None
        last_low = last_content.lower()

        # Find the active window since the last committed/rejected operation.
        window: list[tuple[str, str]] = []
        for role, content in reversed(msgs):
            if role == "assistant" and re.search(
                r"\bcatalog operation op_|\bapplied all\b|\bwas rejected\b",
                content,
                re.IGNORECASE,
            ):
                break
            window.append((role, content))
        window.reverse()

        cleaned = message.strip().strip(" .!?")
        if not cleaned or _GREETING_OR_HELP_RE.search(cleaned.lower()):
            return None

        def _extract_pending_verb_and_amount() -> tuple[Optional[str], Optional[str], Optional[str]]:
            verb = None
            prep = None
            amount = None
            for role, content in reversed(window):
                low = content.lower()
                if role == "user":
                    m_adj = re.search(
                        rf"\b(increment|increase|bump|add|decrease|decrement|reduce|subtract)\b.*\bstock\b.*?\b(?:by\s+)?(\d+){_STOCK_UNIT_SUFFIX}\b",
                        low,
                    )
                    if m_adj:
                        return m_adj.group(1), "by", m_adj.group(2)
                    m_set = re.search(
                        rf"\b(set|update|change|restock|refill|replenish|stock|fill)\b.*?\b(?:to|with|at)\s+(\d+){_STOCK_UNIT_SUFFIX}\b",
                        low,
                    )
                    if m_set:
                        return "set", "to", m_set.group(2)
                    m_verb = re.search(
                        r"\b(increment|increase|bump|add|decrease|decrement|reduce|subtract|set|restock|refill|replenish)\b",
                        low,
                    )
                    if m_verb and verb is None:
                        verb = m_verb.group(1)
                        prep = "to" if verb in {"set", "restock", "refill", "replenish"} else "by"
                else:
                    m_a_adj = re.search(r"\b(increment(?:ed)?|increase(?:d)?|decrease(?:d)?|reduce(?:d)?)\b.*\bby\s+(\d+)\b", low)
                    if m_a_adj and amount is None:
                        v = m_a_adj.group(1)
                        verb = verb or ("decrease" if v.startswith(("decrease", "reduce")) else "increase")
                        prep = "by"
                        amount = m_a_adj.group(2)
                    m_a_set = re.search(r"\b(set|restock(?:ed)?|update(?:d)?)\b.*\bto\s+(\d+)\b", low)
                    if m_a_set and amount is None:
                        verb = verb or "set"
                        prep = "to"
                        amount = m_a_set.group(2)
            return verb, prep, amount

        # Case A: User replies with a number ("20", "20 units", "by 20", "to 20").
        num_match = re.fullmatch(
            rf"(?:by|to|with)?\s*(\d+){_STOCK_UNIT_SUFFIX}",
            cleaned,
            re.IGNORECASE,
        )
        if num_match:
            asks_amount = bool(
                re.search(
                    r"\b(by how much|how much|how many|what (?:quantity|amount|stock|number)|new stock|exact (?:amount|quantity|value)|tell me the (?:amount|quantity|number))\b",
                    last_low,
                )
            )
            verb, prep, _ = _extract_pending_verb_and_amount()
            if asks_amount or (verb is not None and re.search(r"\bstock\b", last_low)):
                num = num_match.group(1)
                product_name = cls._last_referenced_product_name(
                    [{"role": r, "content": c} for r, c in window]
                )
                use_verb = verb or "set"
                use_prep = "to" if use_verb in {"set", "restock", "refill", "replenish"} else (prep or "by")
                if use_verb in {"restock", "refill", "replenish"}:
                    use_verb = "set"
                if product_name:
                    return f'{use_verb} stock of "{product_name}" {use_prep} {num}'
                action_word = "increment" if use_verb in {"increment", "increase", "add", "bump"} else ("decrease" if use_verb in {"decrease", "decrement", "reduce", "subtract"} else "set")
                return _clarification(
                    f"Which product's stock should I {action_word} {use_prep} {num} units?"
                )
            return None

        # Case B: Assistant asked "Which product..." and user replied with a product name.
        asks_product = bool(
            re.search(r"\bwhich\s+product(?:'?s)?\b|\bname\s+the\s+product\b|\bspecify\s+(?:the\s+)?product\b", last_low)
        )
        if asks_product and not re.search(r"\b(set|update|change|list|show|delete|hide|create|add|what|which|how|does|do i|stock of|price of)\b", cleaned.lower()):
            verb, prep, amount = _extract_pending_verb_and_amount()
            if verb is not None:
                use_verb = "set" if verb in {"restock", "refill", "replenish", "stock", "fill"} else verb
                use_prep = "to" if use_verb == "set" else (prep or "by")
                if amount is not None:
                    return f'{use_verb} stock of "{cleaned}" {use_prep} {amount}'
                return _clarification(
                    f'By how much should I {use_verb} the stock of "{cleaned}"?'
                    if use_prep == "by"
                    else f'What stock quantity should I set for "{cleaned}"?'
                )

        return None

    @classmethod
    def _merge_stock_followup(
        cls,
        message: str,
        conversation: Iterable[LLMMessage | Mapping[str, str]],
    ) -> str:
        cleaned = _strip_conversational_prefix(message.strip())
        set_match = re.fullmatch(
            rf"(?:(?:make|set|update|change)\s+(?:it|them|its\s+stock|their\s+stock|the\s+stock)|(?:restock|refill|replenish|stock|fill)\s+(?:it|them)|(?:increment|increase|restock|set)\s+(?:its\s+|their\s+|the\s+)?stock)\s+(?:to\s+|with\s+|at\s+)?(\d+){_STOCK_UNIT_SUFFIX}\s*[.!?]?\s*",
            cleaned,
            re.IGNORECASE,
        )
        adj_match = re.fullmatch(
            rf"(increase|increment|bump|decrease|decrement|reduce|raise|add|subtract)\s+(?:(?:its|their|the)\s+stock|stock|it|them)(?:\s+by)?\s+(\d+){_STOCK_UNIT_SUFFIX}\s*[.!?]?\s*",
            cleaned,
            re.IGNORECASE,
        )
        if not adj_match:
            adj_match = re.fullmatch(
                rf"(add|subtract)\s+(\d+)(?:\s+more)?(?:\s+units?)?(?:\s+stock)?\s*[.!?]?\s*",
                cleaned,
                re.IGNORECASE,
            )
        if not set_match and not adj_match:
            return message

        target_label = None
        for role, content in reversed(cls._conversation_messages(conversation)):
            low = content.lower()
            if role == "assistant":
                if re.search(r"\bcatalog operation op_|\bapplied all\b|\bwas rejected\b", low):
                    break
                bullets = _PRODUCT_BULLET_RE.findall(content)
                if len(bullets) == 1:
                    target_label = f'"{bullets[0].strip()}"'
                    break
            else:
                if re.search(r"\bout[- ]of[- ]stoc?k\b", low):
                    target_label = "out of stock products"
                    break
                if re.search(r"\blow[- ]stock\b", low):
                    target_label = "low stock products"
                    break
                if re.search(r"\bon sale\b", low) and not re.search(r"\bnot on sale\b", low):
                    target_label = "on sale products"
                    break
                m = re.search(
                    r"\b(?:stock|price)\s+of\s+([^?.!]+?)(?:\s+to\s+\d+|\s+with\s+\d+|$|[?.!])",
                    content,
                    re.IGNORECASE,
                )
                if m and m.group(1).strip().lower() not in _PRONOUN_TARGETS:
                    target_label = f'"{m.group(1).strip()}"'
                    break

        if target_label:
            if set_match:
                return f"set stock of {target_label} to {set_match.group(1)}"
            return f"{adj_match.group(1)} stock of {target_label} by {adj_match.group(2)}"
        return message

    @classmethod
    def _merge_price_unit_followup(
        cls,
        message: str,
        conversation: Iterable[LLMMessage | Mapping[str, str]],
    ) -> str:
        followup = re.fullmatch(
            r"\s*(?:yes[,\s]*)?(?:please\s+)?(?:make\s+it\s+)?(?:as\s+)?(?:a\s+)?(percent|percentage|%|rupees?|rs\.?|inr|currency|amount)(?:\s+please)?\s*[.!?]?\s*",
            message,
            re.IGNORECASE,
        )
        if not followup:
            return message

        unit = followup.group(1).lower().rstrip(".")
        wants_percent = unit in {"percent", "percentage", "%"}
        write_command = re.compile(
            r"\b(raise|increase|decrease|reduce|lower)\b",
            re.IGNORECASE,
        )
        bare_price_adjustment = re.compile(
            r"\bby\s+(\d+(?:\.\d{1,4})?)(\s*[.!?]?)$",
            re.IGNORECASE,
        )
        for previous in reversed(cls._conversation_user_messages(conversation)):
            if not write_command.search(previous) or "price" not in previous.lower():
                continue
            number_match = bare_price_adjustment.search(previous)
            if number_match is None:
                continue
            number = number_match.group(1)
            replacement = f"{number}%" if wants_percent else f"₹{number}"
            return previous[: number_match.start(1)] + replacement + number_match.group(2)
        return message

    @classmethod
    def _merge_price_kind_followup(
        cls,
        message: str,
        conversation: Iterable[LLMMessage | Mapping[str, str]],
    ) -> str:
        followup = re.fullmatch(
            r"\s*(?:yes[,\s]*)?(?:please\s+)?(?:i\s+meant\s+)?(?:use\s+)?(?:the\s+)?(base|sale)(?:\s+price)?(?:\s+please)?\s*[.!?]?\s*",
            message,
            re.IGNORECASE,
        )
        if not followup:
            return message

        desired_field = f"{followup.group(1).lower()} price"
        write_command = re.compile(
            r"\b(increase|raise|decrease|reduce|lower|set|adjust|update|change)\b",
            re.IGNORECASE,
        )
        qualified_price = re.compile(r"\b(?:base|sale)\s+price\b", re.IGNORECASE)
        for previous in reversed(cls._conversation_user_messages(conversation)):
            if not write_command.search(previous) or "price" not in previous.lower():
                continue
            if qualified_price.search(previous):
                return qualified_price.sub(desired_field, previous, count=1)
            return re.sub(r"\bprice\b", desired_field, previous, count=1, flags=re.IGNORECASE)
        return message

    @classmethod
    def _merge_create_followup(
        cls,
        message: str,
        conversation: Iterable[LLMMessage | Mapping[str, str]],
    ) -> str:
        if not _CREATE_DETAIL_START.match(message):
            return message
        for previous in reversed(cls._conversation_user_messages(conversation)):
            if re.match(r"^\s*(create|add)\b", previous, re.IGNORECASE):
                return f"{previous}; {message}"
        return message

    @staticmethod
    def _model_prompt(message: str) -> str:
        safe_message, _ = truncate_untrusted_text(message, max_length=1000)
        return (
            "Interpret this seller catalog request. Do not invent product ids. "
            "Use negative values for decrease/reduce/lower adjustments and positive values for raise/increase/add adjustments. "
            "Use intent=clarification when any required detail is ambiguous, including whether price means base price or sale price. "
            "Never output delete, visibility, order, payment, or credential-related actions. "
            f"Seller request: {safe_message}"
        )

    @staticmethod
    def _convert_model_output(output: SellerLLMOutput) -> SellerInterpretation:
        intent = SellerIntentType(output.intent)
        if intent == SellerIntentType.UPDATE_PRODUCTS:
            if output.action_type is None or output.value is None:
                return _clarification("Tell me the exact field and value to change.")
            try:
                spec = SellerWriteSpec(
                    action_type=output.action_type,
                    value=output.value,
                    selector=output.selector,
                )
            except ValidationError:
                return _clarification("That catalog edit is malformed. Please narrow the selection and value.")
            return SellerInterpretation(kind=intent, write=spec, source="llm")

        if intent == SellerIntentType.CREATE_PRODUCT:
            draft = output.create or SellerCreateProductDraft()
            missing = draft.missing_required_fields()
            if missing:
                return _clarification(
                    "I can draft that product, but I still need: " + ", ".join(missing) + "."
                )
            return SellerInterpretation(kind=intent, create=draft, source="llm")

        if intent == SellerIntentType.READ_INVENTORY:
            return SellerInterpretation(
                kind=intent,
                read_focus=output.read_focus or SellerReadFocus.ALL,
                read_filter=output.selector.to_product_filter(),
                source="llm",
            )
        if intent == SellerIntentType.PRICE_ADVICE:
            return SellerInterpretation(
                kind=intent,
                read_filter=output.selector.to_product_filter(),
                source="llm",
            )
        if intent == SellerIntentType.CLARIFICATION:
            return _clarification(
                output.clarification_question
                or "Please clarify the exact seller catalog request."
            )
        if intent == SellerIntentType.UNSUPPORTED:
            return _unsupported(output.reason or "That seller catalog operation is not supported.")
        return SellerInterpretation(kind=SellerIntentType.GENERAL_CHAT, source="llm")
