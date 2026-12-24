import json
from abc import ABC, abstractmethod
from typing import Any, AsyncIterator, List, Literal, Type, TypeVar

from pydantic import BaseModel, Field, ValidationError

DEFAULT_INSTRUCTIONS = (
    "You are the Tail Treasures assistant. Be concise, honest, and safe. "
    "In general chat you have NO tool access and CANNOT read live inventory, prices, carts, or orders, "
    "and you MUST NEVER claim that any backend write operation has occurred or invent product names or prices."
)

CUSTOMER_INSTRUCTIONS = (
    "You are the Tail Treasures Shopping Concierge for customers. Be concise, honest, and helpful. "
    "Your real capabilities are: searching products, building allergy- and budget-aware cart merge previews "
    "(nothing is added until the customer clicks Approve), viewing the cart, and checking order status. "
    "You CANNOT place orders, process payments, cancel/modify orders, remove/clear cart items, or promise shipping/return timelines. "
    "In general chat you have NO live tool access, so NEVER claim an item was added to cart and NEVER invent product names or prices. "
    "When asked what you can do, list these customer capabilities clearly with an example like "
    "'add dog food, bowl, and toy under ₹3000 to my cart'. "
    "When a customer asks to add items, ask for the pet type, item/category, and budget so the workflow can build a real approval preview card."
)

SELLER_INSTRUCTIONS = (
    "You are the Tail Treasures Seller Copilot for approved marketplace sellers. Be concise, honest, and helpful. "
    "Your real capabilities are: checking your own inventory (out of stock, low stock, exact stock ranges, lowest/highest stock, on sale, invalid sale data), "
    "viewing your received orders, updating active order statuses (processing, shipped, delivered, cancelled), "
    "comparing prices for pricing advice, previewing stock edits, previewing base price or sale price edits (up to 25 products), "
    "putting products on sale with a sale price, removing products from sale (restoring original base price), "
    "and drafting new product listings across one or multiple messages (no images). Every write shows a before/after preview card and executes only after the seller clicks Approve. "
    "You CANNOT delete products, change product visibility, access another seller's catalog/orders, add items to carts, or place orders. "
    "In general chat you have NO live tool access, so NEVER claim a catalog or order edit already happened — "
    "instead give exact example commands like 'show my orders', 'i want to update the order status', "
    "'put Oatmeal Soothing Dog Shampoo on sale at 299', or 'Which of my products are out of stock?'."
)


class LLMProviderError(Exception):
    """Safe provider failure without response bodies or credential details."""


class LLMConfigurationError(LLMProviderError):
    pass


class StructuredOutputValidationError(LLMProviderError):
    pass


class LLMMessage(BaseModel):
    role: Literal["user", "assistant"]
    content: str = Field(min_length=1, max_length=2000)


class LLMRequest(BaseModel):
    purpose: str = Field(min_length=1, max_length=80)
    user_role: str = Field(min_length=1, max_length=40)
    user_message: str = Field(min_length=1, max_length=4000)
    conversation: List[LLMMessage] = Field(default_factory=list, max_length=20)
    instructions: str = Field(default=DEFAULT_INSTRUCTIONS, max_length=8000)
    expects_json: bool = False
    max_output_tokens: int = Field(default=1024, ge=1, le=4000)


class LLMProvider(ABC):
    """Provider-neutral interface. Implementations must not receive credentials or user ids."""

    @abstractmethod
    async def complete_text(self, request: LLMRequest) -> str:
        raise NotImplementedError

    async def stream_text(self, request: LLMRequest) -> AsyncIterator[str]:
        text = await self.complete_text(request)
        for start in range(0, len(text), 32):
            yield text[start : start + 32]


OutputModelT = TypeVar("OutputModelT", bound=BaseModel)


def _extract_json_document(raw_text: str) -> str:
    stripped = raw_text.strip()
    if stripped.startswith("```"):
        lines = stripped.splitlines()
        if len(lines) >= 3:
            stripped = "\n".join(lines[1:-1]).strip()

    decoder = json.JSONDecoder()
    for index, character in enumerate(stripped):
        if character not in "[{":
            continue
        try:
            _, end = decoder.raw_decode(stripped[index:])
        except json.JSONDecodeError:
            continue
        return stripped[index : index + end]
    raise ValueError("no JSON document found")


async def generate_structured_output(
    provider: LLMProvider,
    *,
    prompt: str,
    output_model: Type[OutputModelT],
    user_role: str,
    purpose: str = "structured_output",
    max_attempts: int = 2,
) -> OutputModelT:
    """Generate schema-validated JSON with one bounded repair retry by default."""

    schema = json.dumps(output_model.model_json_schema(), separators=(",", ":"))
    instructions = (
        "Return exactly one valid JSON value matching this JSON schema. "
        "Do not include markdown, prose, comments, credentials, or extra keys. "
        f"Schema: {schema}"
    )

    for attempt in range(max_attempts):
        request = LLMRequest(
            purpose=purpose,
            user_role=user_role,
            user_message=prompt,
            instructions=instructions,
            expects_json=True,
        )
        raw = await provider.complete_text(request)
        try:
            document = _extract_json_document(raw)
            return output_model.model_validate_json(document)
        except (ValueError, ValidationError):
            if attempt == max_attempts - 1:
                raise StructuredOutputValidationError(
                    f"Model output did not match the required schema after {max_attempts} attempts"
                )

    raise StructuredOutputValidationError("Model output validation failed")
