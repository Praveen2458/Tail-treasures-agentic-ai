import asyncio
import json

import pytest
from fastapi.testclient import TestClient

from app.auth_bridge import get_current_identity
from app.dependencies import get_llm_provider, get_storage
from app.llm.fake import FakeLLMProvider
from app.main import app
from app.schemas.auth import CurrentUser
from app.schemas.chat import ChatStreamEvent
from app.storage import SQLiteStorage


@pytest.fixture
def storage(tmp_path):
    store = SQLiteStorage(str(tmp_path / "chat-test.sqlite3"))
    asyncio.run(store.initialize())
    return store


@pytest.fixture
def chat_dependencies(storage):
    fake_provider = FakeLLMProvider()

    def install(role="seller", user_id="user-1", is_approved=True):
        async def override_identity() -> CurrentUser:
            return CurrentUser(id=user_id, role=role, isApproved=is_approved)

        app.dependency_overrides[get_current_identity] = override_identity
        app.dependency_overrides[get_storage] = lambda: storage
        app.dependency_overrides[get_llm_provider] = lambda: fake_provider
        return fake_provider

    yield install, storage, fake_provider
    app.dependency_overrides.clear()


def parse_events(response):
    return [json.loads(line) for line in response.text.splitlines() if line.strip()]


def post_chat(client, message, thread_id=None):
    body = {"message": message}
    if thread_id is not None:
        body["thread_id"] = thread_id
    return client.post(
        "/v1/chat/stream",
        json=body,
        headers={"Authorization": "Bearer test-token"},
    )


def test_chat_stream_creates_thread_streams_tokens_and_persists_messages(chat_dependencies) -> None:
    install, storage, _ = chat_dependencies
    install(role="seller", user_id="seller-1")

    with TestClient(app) as client:
        response = post_chat(client, "hello seller assistant")

    assert response.status_code == 200
    assert response.headers["content-type"].split(";")[0] in {
        "application/jsonl",
        "application/x-ndjson",
    }

    events = parse_events(response)
    assert events[0]["type"] == "meta"
    assert events[0]["role"] == "seller"
    assert events[0]["assistant"] == "seller_copilot"
    assert events[-1]["type"] == "done"
    assert events[-1]["persisted"] is True

    token_text = "".join(event.get("content") or "" for event in events if event["type"] == "token")
    assert "hello seller assistant" in token_text
    assert "seller" in token_text

    thread_id = events[0]["thread_id"]
    messages = asyncio.run(storage.list_messages(thread_id))
    assert [message.author for message in messages] == ["user", "assistant"]
    assert messages[0].content == "hello seller assistant"
    assert messages[1].content == token_text

    with open(storage.database_path, "rb") as database_file:
        assert b"test-token" not in database_file.read()


def test_existing_thread_can_resume_after_storage_object_restart(chat_dependencies) -> None:
    install, storage, fake_provider = chat_dependencies
    install(role="customer", user_id="customer-1")

    with TestClient(app) as client:
        first = post_chat(client, "first question")
        assert first.status_code == 200
        thread_id = parse_events(first)[0]["thread_id"]

        restarted_storage = SQLiteStorage(storage.database_path)
        asyncio.run(restarted_storage.initialize())
        app.dependency_overrides[get_storage] = lambda: restarted_storage

        second = post_chat(client, "second question", thread_id=thread_id)

    assert second.status_code == 200
    assert parse_events(second)[0]["thread_id"] == thread_id
    messages = asyncio.run(restarted_storage.list_messages(thread_id))
    assert [message.author for message in messages] == ["user", "assistant", "user", "assistant"]

    assert len(fake_provider.requests) == 2
    prior_context = fake_provider.requests[1].conversation
    assert [message.role for message in prior_context] == ["user", "assistant"]
    assert prior_context[0].content == "first question"


def test_thread_id_cannot_be_used_by_another_user(chat_dependencies) -> None:
    install, storage, _ = chat_dependencies
    thread = asyncio.run(storage.create_thread("seller-1", "seller"))
    install(role="seller", user_id="seller-2")

    with TestClient(app) as client:
        response = post_chat(client, "trying to continue", thread_id=thread.id)

    assert response.status_code == 404
    assert response.json()["success"] is False


def test_unsupported_role_gets_polite_stream_without_agent_tools(chat_dependencies) -> None:
    install, _, _ = chat_dependencies
    install(role="veterinary", user_id="vet-1")

    with TestClient(app) as client:
        response = post_chat(client, "can you help?")

    assert response.status_code == 200
    events = parse_events(response)
    assert events[0]["assistant"] == "unsupported"
    token_text = "".join(event.get("content") or "" for event in events if event["type"] == "token")
    assert "available only for seller and customer accounts" in token_text
    assert events[-1]["type"] == "done"


def test_unapproved_seller_does_not_get_seller_assistant_identity(chat_dependencies) -> None:
    install, _, _ = chat_dependencies
    install(role="seller", user_id="seller-pending", is_approved=False)

    with TestClient(app) as client:
        response = post_chat(client, "can I edit inventory?")

    assert response.status_code == 200
    events = parse_events(response)
    assert events[0]["assistant"] == "unsupported"
    token_text = "".join(event.get("content") or "" for event in events if event["type"] == "token")
    assert "seller account is pending approval" in token_text
    assert events[-1]["type"] == "done"


def test_chat_stream_requires_authentication() -> None:
    with TestClient(app) as client:
        response = client.post("/v1/chat/stream", json={"message": "hello"})

    assert response.status_code == 401
    assert response.json()["success"] is False


def test_chat_stream_rejects_malformed_or_blank_input(chat_dependencies) -> None:
    install, _, _ = chat_dependencies
    install(role="seller", user_id="seller-1")

    with TestClient(app) as client:
        blank = client.post(
            "/v1/chat/stream",
            json={"message": "   "},
            headers={"Authorization": "Bearer test-token"},
        )
        malformed_thread = client.post(
            "/v1/chat/stream",
            json={"thread_id": "../etc/passwd", "message": "hello"},
            headers={"Authorization": "Bearer test-token"},
        )

    assert blank.status_code == 422
    assert malformed_thread.status_code == 422


def test_standalone_demo_harness_is_served_by_ai_service() -> None:
    with TestClient(app) as client:
        root_response = client.get("/")
        demo_response = client.get("/demo")

    assert root_response.status_code == 200
    assert demo_response.status_code == 200
    assert "Tail Treasures AI Demo Harness" in root_response.text
    assert "localStorage" not in root_response.text
    assert "/v1/chat/stream" in root_response.text
    assert "approval_required" in root_response.text
    assert "operation_status" in root_response.text
    assert "appendApprovalCard" in root_response.text
    assert "Approve exactly as previewed" in root_response.text
    assert "/v1/operations/${operationId}/${decision}" in root_response.text
    assert "Review the exact server-side preview" in root_response.text
    assert 'byId("password").value = "";' in root_response.text


def test_stream_schema_accepts_future_agent_event_types() -> None:
    clarification = ChatStreamEvent.model_validate(
        {"type": "clarification_required", "question": "Base price or sale price?"}
    )
    approval = ChatStreamEvent.model_validate(
        {
            "type": "approval_required",
            "operation_id": "op_123",
            "preview": {"items": []},
        }
    )
    status = ChatStreamEvent.model_validate(
        {
            "type": "operation_status",
            "operation_id": "op_123",
            "status": "committed",
            "operation": {"applied": 2},
        }
    )

    assert clarification.type == "clarification_required"
    assert approval.preview == {"items": []}
    assert status.operation == {"applied": 2}
