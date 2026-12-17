from collections import deque
from typing import Deque, Iterable, Optional

from app.llm.base import LLMProvider, LLMRequest
from app.policies.validation import truncate_untrusted_text


class FakeLLMProvider(LLMProvider):
    """Deterministic offline provider used by tests and default local development."""

    def __init__(self, scripted_responses: Optional[Iterable[str]] = None) -> None:
        self._scripted_responses: Deque[str] = deque(scripted_responses or [])
        self.requests: list[LLMRequest] = []

    async def complete_text(self, request: LLMRequest) -> str:
        self.requests.append(request)
        if self._scripted_responses:
            return self._scripted_responses.popleft()

        echoed, _ = truncate_untrusted_text(request.user_message, max_length=180)
        return (
            f"I received your message as a {request.user_role}. "
            "Agent tools are not enabled yet, but authenticated streaming is working. "
            f"You said: {echoed}"
        )
