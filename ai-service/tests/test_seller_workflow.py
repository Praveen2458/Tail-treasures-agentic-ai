import os
import sqlite3
from datetime import datetime, timezone

from app.checkpointing import GraphCheckpointManager
from app.config import Settings
from app.llm.fake import FakeLLMProvider
from app.schemas.auth import CurrentUser
from app.schemas.storage import ChatMessageRecord, ThreadRecord
from app.seller_workflow import SellerCopilotWorkflow


def oid(number: int) -> str:
    return f"65f{number:021x}"


SELLER_ID = oid(1)
PRODUCT_ID = oid(10)


def raw_product(**overrides):
    product = {
        "_id": PRODUCT_ID,
        "seller": {"_id": SELLER_ID},
        "name": "Cat Toy",
        "description": "Durable feather wand toy.",
        "category": "toys",
        "petType": "cat",
        "price": 450,
        "stock": 8,
        "onSale": False,
        "salePrice": None,
    }
    product.update(overrides)
    return product


class WorkflowBackend:
    def __init__(self):
        self.list_calls = 0

    async def list_products(self, token, params):
        self.list_calls += 1
        rows = [raw_product()]
        if params.get("seller") is not None:
            rows = [row for row in rows if row["seller"]["_id"] == params["seller"]]
        return {"success": True, "data": rows, "pagination": {"totalProducts": len(rows)}}

    async def get_product(self, token, product_id):
        return None


def workflow_context(message: str):
    now = datetime.now(timezone.utc)
    user = CurrentUser(id=SELLER_ID, role="seller", isApproved=True)
    thread = ThreadRecord(
        id="thread_" + "0" * 32,
        user_id=SELLER_ID,
        role="seller",
        created_at=now,
        updated_at=now,
    )
    chat_message = ChatMessageRecord(
        id="msg_" + "1" * 32,
        thread_id=thread.id,
        user_id=SELLER_ID,
        author="user",
        content=message,
        created_at=now,
    )
    return user, thread, chat_message


async def test_checkpointed_seller_workflow_persists_state_without_bearer_token(tmp_path) -> None:
    database_path = str(tmp_path / "seller-graph.sqlite3")
    manager = GraphCheckpointManager(database_path)
    saver = await manager.start()
    backend = WorkflowBackend()
    workflow = SellerCopilotWorkflow(
        backend_client=backend,
        llm_provider=FakeLLMProvider(),
        settings=Settings(),
        checkpointer=saver,
    )
    user, thread, message = workflow_context("raise the base price of my cat toys under ₹500 by 8%")

    result = await workflow.run(
        token="secret-workflow-token",
        user=user,
        thread=thread,
        user_message=message,
        history=[message],
    )
    await manager.close()

    assert result.outcome == "approval_ready"
    assert result.prepared_operation is not None
    assert result.prepared_operation.preview.changes[0].new_value == "486.00"

    with sqlite3.connect(database_path) as connection:
        checkpoint_count = connection.execute("SELECT COUNT(*) FROM checkpoints").fetchone()[0]
    assert checkpoint_count > 0

    for filename in os.listdir(tmp_path):
        with open(tmp_path / filename, "rb") as artifact:
            assert b"secret-workflow-token" not in artifact.read()


async def test_vague_seller_request_produces_clarification_without_catalog_scan() -> None:
    backend = WorkflowBackend()
    workflow = SellerCopilotWorkflow(
        backend_client=backend,
        llm_provider=FakeLLMProvider(),
        settings=Settings(),
        checkpointer=None,
    )
    user, thread, message = workflow_context("fix my prices")

    result = await workflow.run(
        token="token",
        user=user,
        thread=thread,
        user_message=message,
        history=[message],
    )

    assert result.outcome == "clarification"
    assert "stock, base price, or sale price" in result.assistant_text
    assert backend.list_calls == 0


async def test_inventory_question_produces_deterministic_read_only_response() -> None:
    backend = WorkflowBackend()
    workflow = SellerCopilotWorkflow(
        backend_client=backend,
        llm_provider=FakeLLMProvider(),
        settings=Settings(),
        checkpointer=None,
    )
    user, thread, message = workflow_context("show my cat toys")

    result = await workflow.run(
        token="token",
        user=user,
        thread=thread,
        user_message=message,
        history=[message],
    )

    assert result.outcome == "assistant"
    assert "Cat Toy" in result.assistant_text
    assert "stock 8" in result.assistant_text
    assert result.prepared_operation is None


def test_write_product_search_is_refiltered_against_product_names() -> None:
    from decimal import Decimal

    from app.policies.validation import label_untrusted_text
    from app.schemas.products import ProductSaleState, SellerProductSummary
    from app.schemas.seller import SellerProductSelector, SellerWriteSpec

    def product(product_id: str, name: str) -> SellerProductSummary:
        return SellerProductSummary(
            id=product_id,
            seller_id=SELLER_ID,
            name=label_untrusted_text(name, source="test"),
            description=label_untrusted_text("feather appears only in this description", source="test"),
            category="toys",
            pet_type="cat",
            price=Decimal("100"),
            sale_price=None,
            on_sale=False,
            stock=1,
            sale_state=ProductSaleState.NOT_ON_SALE,
        )

    feather = product(oid(20), "Feather Wand")
    description_only = product(oid(21), "Cat Ball")
    spec = SellerWriteSpec(
        action_type="set_stock",
        value=Decimal("2"),
        selector=SellerProductSelector(search="feather"),
    )

    selected = SellerCopilotWorkflow._select_products([feather, description_only], spec)

    assert [item.id for item in selected] == [feather.id]
