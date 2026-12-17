import pytest

from app.schemas.storage import OperationItemInput, OperationItemStatus, OperationStatus
from app.storage import SQLiteStorage


@pytest.fixture
async def storage(tmp_path):
    store = SQLiteStorage(str(tmp_path / "ai-service-test.sqlite3"))
    await store.initialize()
    return store


async def test_thread_and_messages_survive_storage_restart(storage, tmp_path) -> None:
    thread = await storage.create_thread("user-1", "seller")
    await storage.add_message(thread.id, "user-1", "user", "hello")
    await storage.add_message(thread.id, "user-1", "assistant", "hello back")

    restarted = SQLiteStorage(storage.database_path)
    await restarted.initialize()

    fetched = await restarted.get_thread_for_user(thread.id, "user-1")
    assert fetched is not None
    assert fetched.id == thread.id
    assert fetched.role == "seller"

    messages = await restarted.list_messages(thread.id)
    assert [message.author for message in messages] == ["user", "assistant"]
    assert [message.content for message in messages] == ["hello", "hello back"]


async def test_thread_lookup_is_bound_to_owner(storage) -> None:
    thread = await storage.create_thread("user-1", "customer")

    assert await storage.get_thread_for_user(thread.id, "user-2") is None
    assert await storage.get_thread_for_user(thread.id, "user-1") is not None


async def test_thread_ids_are_server_generated_and_unguessable(storage) -> None:
    first = await storage.create_thread("user-1", "customer")
    second = await storage.create_thread("user-1", "customer")

    assert first.id != second.id
    assert first.id.startswith("thread_")
    assert len(first.id) == len("thread_") + 32


async def test_operation_ledger_stores_items_and_expiry(storage) -> None:
    thread = await storage.create_thread("seller-1", "seller")
    operation = await storage.create_operation(
        thread_id=thread.id,
        user_id="seller-1",
        role="seller",
        operation_type="seller_bulk_update",
        preview={"summary": "update one product"},
        action={"items": [{"type": "set_stock", "quantity": 4}]},
        items=[
            OperationItemInput(
                target_id="product-1",
                action={"type": "set_stock", "quantity": 4},
                before={"stock": 9},
            )
        ],
        approval_ttl_hours=24,
    )

    restarted = SQLiteStorage(storage.database_path)
    await restarted.initialize()
    entry = await restarted.get_operation_for_user(operation.id, "seller-1")
    assert entry is not None
    assert entry.operation.status == OperationStatus.AWAITING_APPROVAL
    assert entry.operation.preview["summary"] == "update one product"
    assert entry.operation.expires_at > entry.operation.created_at
    assert len(entry.items) == 1
    assert entry.items[0].status == OperationItemStatus.PENDING
    assert entry.items[0].before == {"stock": 9}

    assert await restarted.get_operation_for_user(operation.id, "seller-2") is None


async def test_operation_status_transition_is_atomic_and_one_time(storage) -> None:
    thread = await storage.create_thread("seller-1", "seller")
    operation = await storage.create_operation(
        thread_id=thread.id,
        user_id="seller-1",
        role="seller",
        operation_type="seller_bulk_update",
        preview={"summary": "preview"},
        action={"items": []},
    )

    first = await storage.transition_operation_status(
        operation.id,
        expected_status=OperationStatus.AWAITING_APPROVAL,
        new_status=OperationStatus.APPROVED,
        result={"approval": "started"},
    )
    second = await storage.transition_operation_status(
        operation.id,
        expected_status=OperationStatus.AWAITING_APPROVAL,
        new_status=OperationStatus.APPROVED,
        result={"approval": "duplicate"},
    )

    assert first is True
    assert second is False
    entry = await storage.get_operation(operation.id)
    assert entry is not None
    assert entry.operation.status == OperationStatus.APPROVED
    assert entry.operation.result == {"approval": "started"}
