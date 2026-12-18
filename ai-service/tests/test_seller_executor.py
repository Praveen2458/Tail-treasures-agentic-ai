from decimal import Decimal

import pytest

from app.policies.seller_actions import validate_seller_action_batch
from app.policies.validation import label_untrusted_text
from app.schemas.auth import CurrentUser
from app.schemas.products import ProductSaleState, SellerProductSummary
from app.schemas.storage import OperationItemStatus, OperationStatus
from app.seller_executor import SellerOperationExecutor
from app.seller_preview import prepare_seller_operation
from app.storage import SQLiteStorage


def oid(number: int) -> str:
    return f"65f{number:021x}"


SELLER_ID = oid(1)
PRODUCT_ID = oid(10)
SECOND_PRODUCT_ID = oid(11)


def seller_user() -> CurrentUser:
    return CurrentUser(id=SELLER_ID, role="seller", isApproved=True)


def raw_product(product_id=PRODUCT_ID, seller_id=SELLER_ID, **overrides):
    product = {
        "_id": product_id,
        "seller": {"_id": seller_id},
        "name": "Cat Feather Toy",
        "description": "Durable feather wand toy for cats.",
        "category": "toys",
        "petType": "cat",
        "price": 450,
        "salePrice": None,
        "onSale": False,
        "stock": 8,
        "reviews": [],
    }
    product.update(overrides)
    return product


def sanitized_product(product_id=PRODUCT_ID, **overrides) -> SellerProductSummary:
    values = {
        "id": product_id,
        "seller_id": SELLER_ID,
        "name": label_untrusted_text("Cat Feather Toy", source="test"),
        "description": label_untrusted_text("Durable feather wand toy for cats.", source="test"),
        "category": "toys",
        "pet_type": "cat",
        "price": Decimal("450"),
        "sale_price": None,
        "on_sale": False,
        "stock": 8,
        "sale_state": ProductSaleState.NOT_ON_SALE,
    }
    values.update(overrides)
    return SellerProductSummary(**values)


class FakeExecutorBackend:
    def __init__(self, products, *, fail_writes=False):
        self.products = dict(products)
        self.fail_writes = fail_writes
        self.updates = []
        self.stock_updates = []
        self.creates = []
        self.detail_reads = []

    async def get_product(self, token, product_id):
        self.detail_reads.append((token, product_id))
        row = self.products.get(product_id)
        return dict(row) if row is not None else None

    async def update_product_fields(self, token, product_id, fields):
        self.updates.append({"token": token, "product_id": product_id, "fields": dict(fields)})
        if self.fail_writes:
            from app.errors import BackendWriteError

            raise BackendWriteError("Backend rejected product update with status 400")
        row = self.products[product_id]
        row.update(fields)
        return {"success": True, "data": {**row, "updatedAt": "2026-12-17T00:00:00Z"}}

    async def update_product_stock(self, token, product_id, stock):
        self.stock_updates.append({"token": token, "product_id": product_id, "stock": stock})
        self.updates.append({"token": token, "product_id": product_id, "fields": {"stock": stock}})
        if self.fail_writes:
            from app.errors import BackendWriteError

            raise BackendWriteError("Backend rejected stock update with status 400")
        row = self.products[product_id]
        row["stock"] = stock
        return {"success": True, "data": {**row, "updatedAt": "2026-12-17T00:00:00Z"}}

    async def create_product(self, token, payload):
        self.creates.append({"token": token, "payload": dict(payload)})
        if self.fail_writes:
            from app.errors import BackendWriteError

            raise BackendWriteError("Backend rejected product creation with status 400")
        return {"success": True, "data": {"_id": oid(99), **payload}}


@pytest.fixture
async def storage(tmp_path):
    store = SQLiteStorage(str(tmp_path / "executor.sqlite3"))
    await store.initialize()
    return store


async def create_operation(storage, actions, products, operation_type="seller_bulk_update"):
    user = seller_user()
    validation = validate_seller_action_batch(
        user=user,
        actions=actions,
        products=products,
        max_batch_size=25,
    )
    prepared = prepare_seller_operation(validation, products=products)
    thread = await storage.create_thread(user.id, "seller")
    operation = await storage.create_operation(
        thread_id=thread.id,
        user_id=user.id,
        role="seller",
        operation_type=operation_type,
        preview=prepared.preview.model_dump(mode="json"),
        action=prepared.action_payload,
        items=prepared.items,
    )
    await storage.transition_operation_status(
        operation.id,
        expected_status=OperationStatus.AWAITING_APPROVAL,
        new_status=OperationStatus.COMMITTING,
    )
    entry = await storage.get_operation(operation.id)
    assert entry is not None
    return entry


async def test_executor_applies_exact_previewed_stock_once(storage) -> None:
    backend = FakeExecutorBackend({PRODUCT_ID: raw_product()})
    executor = SellerOperationExecutor(storage, backend)
    entry = await create_operation(
        storage,
        [{"type": "adjust_stock", "product_id": PRODUCT_ID, "delta": 4}],
        [sanitized_product()],
    )

    result = await executor.execute(entry, token="fresh-token", user=seller_user())

    assert result.operation.status == OperationStatus.COMMITTED
    assert result.operation.result["applied"] == 1
    assert result.items[0].status == OperationItemStatus.APPLIED
    assert backend.updates == [
        {"token": "fresh-token", "product_id": PRODUCT_ID, "fields": {"stock": 12}}
    ]
    assert backend.products[PRODUCT_ID]["stock"] == 12
    assert len(backend.updates) == 1


async def test_executor_conflicts_stale_stock_and_writes_nothing(storage) -> None:
    backend = FakeExecutorBackend({PRODUCT_ID: raw_product(stock=9)})
    executor = SellerOperationExecutor(storage, backend)
    entry = await create_operation(
        storage,
        [{"type": "adjust_stock", "product_id": PRODUCT_ID, "delta": 4}],
        [sanitized_product()],
    )

    result = await executor.execute(entry, token="fresh-token", user=seller_user())

    assert result.operation.status == OperationStatus.FAILED
    assert result.items[0].status == OperationItemStatus.CONFLICTED
    assert "stock changed" in result.items[0].error
    assert backend.updates == []
    assert backend.products[PRODUCT_ID]["stock"] == 9


async def test_executor_does_not_retry_failed_backend_write(storage) -> None:
    backend = FakeExecutorBackend({PRODUCT_ID: raw_product()}, fail_writes=True)
    executor = SellerOperationExecutor(storage, backend)
    entry = await create_operation(
        storage,
        [{"type": "set_base_price", "product_id": PRODUCT_ID, "price": "475"}],
        [sanitized_product()],
    )

    result = await executor.execute(entry, token="fresh-token", user=seller_user())

    assert result.operation.status == OperationStatus.FAILED
    assert result.items[0].status == OperationItemStatus.FAILED
    assert len(backend.updates) == 1
    assert backend.products[PRODUCT_ID]["price"] == 450


async def test_dependent_action_is_skipped_after_same_product_conflict(storage) -> None:
    backend = FakeExecutorBackend({PRODUCT_ID: raw_product(price=455)})
    executor = SellerOperationExecutor(storage, backend)
    product = sanitized_product()
    entry = await create_operation(
        storage,
        [
            {"type": "set_base_price", "product_id": PRODUCT_ID, "price": "475"},
            {"type": "set_stock", "product_id": PRODUCT_ID, "quantity": 10},
        ],
        [product],
    )

    result = await executor.execute(entry, token="fresh-token", user=seller_user())

    assert result.operation.status == OperationStatus.FAILED
    assert result.items[0].status == OperationItemStatus.CONFLICTED
    assert result.items[1].status == OperationItemStatus.SKIPPED
    assert backend.updates == []


async def test_executor_creates_product_with_exact_allowlisted_payload(storage) -> None:
    backend = FakeExecutorBackend({})
    executor = SellerOperationExecutor(storage, backend)
    action = {
        "type": "create_product",
        "name": "Catnip Mouse",
        "description": "A catnip mouse toy for cats.",
        "category": "toys",
        "petType": "cat",
        "price": "199.50",
        "stock": 20,
    }
    entry = await create_operation(storage, [action], [], operation_type="seller_create_product")

    result = await executor.execute(entry, token="fresh-token", user=seller_user())

    assert result.operation.status == OperationStatus.COMMITTED
    assert result.items[0].status == OperationItemStatus.APPLIED
    assert backend.creates == [
        {
            "token": "fresh-token",
            "payload": {
                "name": "Catnip Mouse",
                "description": "A catnip mouse toy for cats.",
                "category": "toys",
                "petType": "cat",
                "price": 199.5,
                "stock": 20,
            },
        }
    ]


async def test_unapproved_seller_cannot_execute_stored_operation(storage) -> None:
    backend = FakeExecutorBackend({PRODUCT_ID: raw_product()})
    executor = SellerOperationExecutor(storage, backend)
    entry = await create_operation(
        storage,
        [{"type": "set_stock", "product_id": PRODUCT_ID, "quantity": 5}],
        [sanitized_product()],
    )
    unapproved = CurrentUser(id=SELLER_ID, role="seller", isApproved=False)

    result = await executor.execute(entry, token="fresh-token", user=unapproved)

    assert result.operation.status == OperationStatus.FAILED
    assert result.items[0].status == OperationItemStatus.FAILED
    assert backend.updates == []


async def test_sequential_actions_for_same_product_apply_in_preview_order(storage) -> None:
    backend = FakeExecutorBackend({PRODUCT_ID: raw_product()})
    executor = SellerOperationExecutor(storage, backend)
    product = sanitized_product()
    entry = await create_operation(
        storage,
        [
            {"type": "set_base_price", "product_id": PRODUCT_ID, "price": "475"},
            {"type": "adjust_base_price_percent", "product_id": PRODUCT_ID, "percent": "10"},
        ],
        [product],
    )

    result = await executor.execute(entry, token="fresh-token", user=seller_user())

    assert result.operation.status == OperationStatus.COMMITTED
    assert [item.status for item in result.items] == [
        OperationItemStatus.APPLIED,
        OperationItemStatus.APPLIED,
    ]
    assert backend.updates == [
        {"token": "fresh-token", "product_id": PRODUCT_ID, "fields": {"price": 475.0}},
        {"token": "fresh-token", "product_id": PRODUCT_ID, "fields": {"price": 522.5}},
    ]
    assert backend.products[PRODUCT_ID]["price"] == 522.5
