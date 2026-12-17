import logging
from dataclasses import dataclass
from typing import Annotated, AsyncIterator, List

from fastapi import Depends, HTTPException

from app.auth_bridge import CurrentIdentityDep
from app.dependencies import LLMProviderDep, StorageDep
from app.llm.base import LLMMessage, LLMProvider, LLMProviderError, LLMRequest
from app.policies.roles import assistant_type_for_identity, unsupported_role_message
from app.policies.validation import truncate_untrusted_text
from app.schemas.auth import CurrentUser
from app.schemas.chat import ChatRequest, ChatStreamEvent
from app.schemas.storage import ChatMessageRecord, ThreadRecord
from app.storage import SQLiteStorage

logger = logging.getLogger(__name__)


@dataclass
class PreparedChat:
    identity: CurrentUser
    thread: ThreadRecord
    user_message: ChatMessageRecord
    history: List[ChatMessageRecord]


async def prepare_chat(
    chat_request: ChatRequest,
    identity: CurrentIdentityDep,
    storage: StorageDep,
) -> PreparedChat:
    if chat_request.thread_id is None:
        thread = await storage.create_thread(identity.id, identity.role)
    else:
        thread = await storage.get_thread_for_user(chat_request.thread_id, identity.id)
        if thread is None:
            raise HTTPException(status_code=404, detail="Conversation not found")

    user_message = await storage.add_message(
        thread.id,
        identity.id,
        "user",
        chat_request.message,
    )
    history = await storage.list_messages(thread.id, limit=30)
    return PreparedChat(
        identity=identity,
        thread=thread,
        user_message=user_message,
        history=history,
    )


PreparedChatDep = Annotated[PreparedChat, Depends(prepare_chat)]


def build_llm_request(prepared: PreparedChat) -> LLMRequest:
    prior_messages = prepared.history[:-1][-10:]
    conversation: List[LLMMessage] = []

    for record in prior_messages:
        if record.author == "user":
            message_role = "user"
        elif record.author == "assistant":
            message_role = "assistant"
        else:
            continue
        content, _ = truncate_untrusted_text(record.content, max_length=1000)
        if content:
            conversation.append(LLMMessage(role=message_role, content=content))

    return LLMRequest(
        purpose="foundation_placeholder",
        user_role=prepared.identity.role,
        user_message=prepared.user_message.content,
        conversation=conversation,
        max_output_tokens=350,
    )


async def stream_chat_events(
    prepared: PreparedChat,
    llm_provider: LLMProvider,
    storage: SQLiteStorage,
) -> AsyncIterator[ChatStreamEvent]:
    assistant_type = assistant_type_for_identity(
        prepared.identity.role,
        is_approved=prepared.identity.is_approved,
    )
    full_response = ""

    try:
        yield ChatStreamEvent(
            type="meta",
            thread_id=prepared.thread.id,
            role=prepared.identity.role,
            assistant=assistant_type or "unsupported",
        )

        if assistant_type is None:
            message = unsupported_role_message(
                prepared.identity.role,
                is_approved=prepared.identity.is_approved,
            )
            for start in range(0, len(message), 32):
                chunk = message[start : start + 32]
                full_response += chunk
                yield ChatStreamEvent(type="token", content=chunk)
        else:
            try:
                async for chunk in llm_provider.stream_text(build_llm_request(prepared)):
                    if not chunk:
                        continue
                    full_response += chunk
                    yield ChatStreamEvent(type="token", content=chunk)
            except LLMProviderError:
                logger.warning("LLM provider failed during foundation chat stream", exc_info=True)
                yield ChatStreamEvent(
                    type="error",
                    thread_id=prepared.thread.id,
                    message="Assistant provider is unavailable. Please try again later.",
                )
                return

        if not full_response.strip():
            yield ChatStreamEvent(
                type="error",
                thread_id=prepared.thread.id,
                message="Assistant returned an empty response.",
            )
            return

        await storage.add_message(
            prepared.thread.id,
            prepared.identity.id,
            "assistant",
            full_response,
        )
        yield ChatStreamEvent(
            type="done",
            thread_id=prepared.thread.id,
            persisted=True,
        )
    except Exception:
        logger.exception("Unexpected chat stream failure")
        yield ChatStreamEvent(
            type="error",
            thread_id=prepared.thread.id,
            message="Unexpected assistant error. Please try again.",
        )
