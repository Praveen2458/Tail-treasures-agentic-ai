import re
from decimal import ROUND_HALF_UP, Decimal
from typing import Iterable, List, TypeVar

from pydantic import BaseModel, Field

ActionT = TypeVar("ActionT")

_CONTROL_CHARACTERS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_MONEY_QUANTUM = Decimal("0.01")


class PolicyViolationError(ValueError):
    """Deterministic policy failure safe to show as a validation summary."""

    def __init__(self, reasons: Iterable[str]) -> None:
        self.reasons = list(reasons)
        super().__init__("; ".join(self.reasons))


class UntrustedText(BaseModel):
    source: str = Field(min_length=1, max_length=80)
    content: str
    truncated: bool
    untrusted: bool = True


def round_money(value: Decimal) -> Decimal:
    return value.quantize(_MONEY_QUANTUM, rounding=ROUND_HALF_UP)


def validate_action_batch(actions: List[ActionT], *, max_batch_size: int) -> List[ActionT]:
    reasons = []
    if not actions:
        reasons.append("at least one action is required")
    if len(actions) > max_batch_size:
        reasons.append(f"batch size {len(actions)} exceeds limit {max_batch_size}")
    if reasons:
        raise PolicyViolationError(reasons)
    return actions


def truncate_untrusted_text(value: str, *, max_length: int = 500) -> tuple[str, bool]:
    cleaned = _CONTROL_CHARACTERS.sub(" ", value)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if len(cleaned) <= max_length:
        return cleaned, False
    return cleaned[: max_length - 1].rstrip() + "…", True


def label_untrusted_text(value: str, *, source: str, max_length: int = 500) -> UntrustedText:
    content, truncated = truncate_untrusted_text(value, max_length=max_length)
    return UntrustedText(source=source, content=content, truncated=truncated)
