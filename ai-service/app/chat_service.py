import logging
from dataclasses import dataclass
from typing import Annotated, AsyncIterator, List, Optional

from fastapi import Depends, HTTPException
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

from app.auth_bridge import AuthContextDep
from app.backend_client import BackendClient
from app.config import Settings
from app.dependencies import LLMProviderDep, StorageDep
from app.llm.base import LLMMessage, LLMProvider, LLMProviderError, LLMRequest
from app.logging_config import log_event
from app.policies.roles import assistant_type_for_identity, unsupported_role_message
from app.policies.validation import truncate_untrusted_text
from app.schemas.auth import CurrentUser
from app.schemas.chat import ChatRequest, ChatStreamEvent
from app.schemas.storage import ChatMessageRecord, ThreadRecord
from app.seller_workflow import SellerCopilotWorkflow
from app.shopping_workflow import ShoppingConciergeWorkflow
from app.storage import SQLiteStorage

logger = logging.getLogger(__name__)


@dataclass
class PreparedChat:
    identity: CurrentUser
    thread: ThreadRecord
    user_message: ChatMessageRecord
    history: List[ChatMessageRecord]
    bearer_token: str


async def prepare_chat(
    chat_request: ChatRequest,
    auth: AuthContextDep,
    storage: StorageDep,
) -> PreparedChat:
    identity = auth.user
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
        bearer_token=auth.bearer_token,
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
        purpose="general_chat",
        user_role=prepared.identity.role,
        user_message=prepared.user_message.content,
        conversation=conversation,
        max_output_tokens=350,
    )


async def _stream_general_chat(
    prepared: PreparedChat,
    llm_provider: LLMProvider,
    label: str,
) -> AsyncIterator[tuple[Optional[ChatStreamEvent], str]]:
    try:
        async for chunk in llm_provider.stream_text(build_llm_request(prepared)):
            if not chunk:
                continue
            yield ChatStreamEvent(type="token", content=chunk), chunk
    except LLMProviderError:
        logger.warning("LLM provider failed during %s stream", label, exc_info=True)
        yield (
            ChatStreamEvent(
                type="error",
                thread_id=prepared.thread.id,
                message="Assistant provider is unavailable. Please try again later.",
            ),
            "",
        )


async def stream_chat_events(
    prepared: PreparedChat,
    llm_provider: LLMProvider,
    storage: SQLiteStorage,
    backend_client: BackendClient,
    settings: Settings,
    graph_checkpointer: AsyncSqliteSaver,
) -> AsyncIterator[ChatStreamEvent]:
    assistant_type = assistant_type_for_identity(
        prepared.identity.role,
        is_approved=prepared.identity.is_approved,
    )
    full_response = ""
    outcome = "unsupported" if assistant_type is None else "pending"
    operation_id: Optional[str] = None

    log_event(
        logger,
        "chat_routed",
        thread_id=prepared.thread.id,
        role=prepared.identity.role,
        assistant=assistant_type or "unsupported",
    )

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
        elif assistant_type in {"seller_copilot", "shopping_concierge"}:
            workflow_cls = (
                SellerCopilotWorkflow
                if assistant_type == "seller_copilot"
                else ShoppingConciergeWorkflow
            )
            label = "seller general chat" if assistant_type == "seller_copilot" else "customer general chat"
            workflow = workflow_cls(
                backend_client=backend_client,
                llm_provider=llm_provider,
                settings=settings,
                checkpointer=graph_checkpointer,
            )
            result = await workflow.run(
                token=prepared.bearer_token,
                user=prepared.identity,
                thread=prepared.thread,
                user_message=prepared.user_message,
                history=prepared.history,
            )
            outcome = result.outcome
            if result.outcome == "general":
                async for event, chunk in _stream_general_chat(prepared, llm_provider, label):
                    if event is None:
                        continue
                    full_response += chunk
                    yield event
                    if event.type == "error":
                        log_event(
                            logger,
                            "chat_completed",
                            level=logging.WARNING,
                            thread_id=prepared.thread.id,
                            assistant=assistant_type,
                            outcome="provider_error",
                        )
                        return
            elif result.outcome == "error":
                log_event(
                    logger,
                    "chat_completed",
                    level=logging.WARNING,
                    thread_id=prepared.thread.id,
                    assistant=assistant_type,
                    outcome="error",
                )
                yield ChatStreamEvent(
                    type="error",
                    thread_id=prepared.thread.id,
                    message=result.assistant_text,
                )
                return
            else:
                for start in range(0, len(result.assistant_text), 32):
                    chunk = result.assistant_text[start : start + 32]
                    full_response += chunk
                    yield ChatStreamEvent(type="token", content=chunk)

                if result.outcome == "clarification":
                    yield ChatStreamEvent(
                        type="clarification_required",
                        thread_id=prepared.thread.id,
                        question=result.clarification_question or result.assistant_text,
                    )
                elif result.outcome == "approval_ready":
                    if result.prepared_operation is None:
                        yield ChatStreamEvent(
                            type="error",
                            thread_id=prepared.thread.id,
                            message="Assistant could not prepare a valid operation preview.",
                        )
                        return
                    prepared_operation = result.prepared_operation
                    preview = prepared_operation.preview.model_dump(mode="json")
                    operation = await storage.create_operation(
                        thread_id=prepared.thread.id,
                        user_id=prepared.identity.id,
                        role=prepared.identity.role,
                        operation_type=prepared_operation.operation_type,
                        preview=preview,
                        action=prepared_operation.action_payload,
                        items=prepared_operation.items,
                        approval_ttl_hours=settings.approval_ttl_hours,
                    )
                    operation_id = operation.id
                    yield ChatStreamEvent(
                        type="approval_required",
                        thread_id=prepared.thread.id,
                        operation_id=operation.id,
                        preview=preview,
                        operation={
                            "status": operation.status.value,
                            "operation_type": operation.operation_type,
                            "expires_at": operation.expires_at.isoformat(),
                        },
                    )
        else:
            outcome = "general"
            async for event, chunk in _stream_general_chat(prepared, llm_provider, "general chat"):
                if event is None:
                    continue
                full_response += chunk
                yield event
                if event.type == "error":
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
        log_event(
            logger,
            "chat_completed",
            thread_id=prepared.thread.id,
            assistant=assistant_type or "unsupported",
            outcome=outcome,
            operation_id=operation_id,
        )
        yield ChatStreamEvent(
            type="done",
            thread_id=prepared.thread.id,
            persisted=True,
        )
    except Exception:
        logger.exception("Unexpected chat stream failure")
        log_event(
            logger,
            "chat_completed",
            level=logging.ERROR,
            thread_id=prepared.thread.id,
            assistant=assistant_type or "unsupported",
            outcome="unexpected_error",
        )
        yield ChatStreamEvent(
            type="error",
            thread_id=prepared.thread.id,
            message="Unexpected assistant error. Please try again.",
        )
