import asyncio
import json

import httpx
from fastapi.testclient import TestClient

from app.auth_bridge import get_backend_client, get_current_identity
from app.backend_client import BackendClient
from app.dependencies import get_graph_checkpointer, get_llm_provider, get_storage
from app.llm.fake import FakeLLMProvider
from app.main import app
from app.operation_service import OperationService
from app.schemas.auth import CurrentUser
from app.storage import SQLiteStorage

SELLER_ID = "65f000000000000000000001"
OTHER_SELLER_ID = "65f000000000000000000002"
ORDER_1 = "65f000000000000000000701"
ORDER_2 = "65f000000000000000000702"
ORDER_OTHER = "65f000000000000000000799"


class FakeSellerOrderBackend:
    def __init__(self):
        self.orders = {
            ORDER_1: {
                "_id": ORDER_1,
                "orderNumber": "ORD-1001-AAA",
                "customer": {"_id": "65f000000000000000000501", "name": "Private Buyer", "email": "buyer@secret.test", "phoneNumber": "9999999999"},
                "status": "pending",
                "paymentStatus": "pending",
                "total": 699,
                "createdAt": "2026-12-26T10:00:00.000Z",
                "shippingAddress": {"street": "Secret Lane 42"},
                "items": [
                    {"product": "65f000000000000000000101", "seller": SELLER_ID, "name": "Dog Shampoo", "price": 399, "quantity": 1},
                    {"product": "65f000000000000000000202", "seller": OTHER_SELLER_ID, "name": "Competitor Item", "price": 300, "quantity": 1},
                ],
            },
            ORDER_2: {
                "_id": ORDER_2,
                "orderNumber": "ORD-1002-BBB",
                "customer": {"_id": "65f000000000000000000502", "email": "buyer2@secret.test"},
                "status": "delivered",
                "paymentStatus": "paid",
                "total": 499,
                "createdAt": "2026-12-25T10:00:00.000Z",
                "items": [
                    {"product": "65f000000000000000000102", "seller": SELLER_ID, "name": "Cat Toy", "price": 499, "quantity": 1},
                ],
            },
            ORDER_OTHER: {
                "_id": ORDER_OTHER,
                "orderNumber": "ORD-9999-OTHER",
                "customer": {"_id": "65f000000000000000000503"},
                "status": "pending",
                "paymentStatus": "pending",
                "total": 200,
                "items": [
                    {"product": "65f000000000000000000203", "seller": OTHER_SELLER_ID, "name": "Not Yours", "price": 200, "quantity": 1},
                ],
            },
        }
        self.status_updates = []

    async def list_seller_orders(self, token, *, page=1, limit=50, status=None):
        rows = []
        for o in self.orders.values():
            if not any(i["seller"] == SELLER_ID for i in o["items"]):
                continue
            if status and o["status"] != status:
                continue
            rows.append(dict(o))
        return {"success": True, "data": rows, "pagination": {"totalOrders": len(rows)}}

    async def get_order(self, token, order_id):
        row = self.orders.get(order_id)
        return dict(row) if row else None

    async def update_order_status(self, token, order_id, status):
        self.status_updates.append((order_id, status))
        self.orders[order_id]["status"] = status
        return {"success": True, "data": dict(self.orders[order_id])}

    async def list_products(self, token, params):
        return {"success": True, "data": [], "pagination": {"totalProducts": 0}}


def _parse(response):
    return [json.loads(line) for line in response.text.splitlines() if line.strip()]


def test_seller_guided_order_status_button_flow_and_pii_strip(tmp_path) -> None:
    storage = SQLiteStorage(str(tmp_path / "seller-orders.sqlite3"))
    asyncio.run(storage.initialize())
    backend = FakeSellerOrderBackend()

    async def override_identity():
        return CurrentUser(id=SELLER_ID, role="seller", isApproved=True)

    app.dependency_overrides[get_current_identity] = override_identity
    app.dependency_overrides[get_storage] = lambda: storage
    app.dependency_overrides[get_llm_provider] = lambda: FakeLLMProvider()
    app.dependency_overrides[get_backend_client] = lambda: backend
    app.dependency_overrides[get_graph_checkpointer] = lambda: None
    OperationService._user_locks.clear()

    try:
        with TestClient(app) as client:
            headers = {"Authorization": "Bearer seller-token"}

            # 1. Seller asks for orders -> strips PII and competitor items/orders
            r_list = _parse(client.post("/v1/chat/stream", json={"message": "did i get any orders"}, headers=headers))
            list_text = "".join(e.get("content", "") for e in r_list if e["type"] == "token")
            assert "ORD-1001-AAA" in list_text
            assert "ORD-1002-BBB" in list_text
            assert "ORD-9999-OTHER" not in list_text
            assert "Competitor Item" not in list_text
            assert "buyer@secret.test" not in list_text
            assert "Secret Lane 42" not in list_text

            # 2. Guided step 1: "i want to update the order status" -> returns ONLY active orders as clickable options
            r_step1 = _parse(client.post("/v1/chat/stream", json={"message": "i want to update the order status"}, headers=headers))
            clar1 = next(e for e in r_step1 if e["type"] == "clarification_required")
            assert clar1["options"]
            assert len(clar1["options"]) == 1  # ORDER_2 is delivered, ORDER_OTHER belongs to competitor
            assert "#AAA" in clar1["options"][0]["label"]
            select_val = clar1["options"][0]["value"]

            # 3. Guided step 2: click order option -> returns clickable valid next status buttons
            r_step2 = _parse(client.post("/v1/chat/stream", json={"message": select_val}, headers=headers))
            clar2 = next(e for e in r_step2 if e["type"] == "clarification_required")
            labels = [o["label"] for o in clar2["options"]]
            assert "Processing" in labels and "Shipped" in labels and "Delivered" in labels and "Cancel order" in labels
            ship_opt = next(o for o in clar2["options"] if o["label"] == "Shipped")

            # 4. Guided step 3: click "Shipped" -> emits real approval_required preview
            r_step3 = _parse(client.post("/v1/chat/stream", json={"message": ship_opt["value"]}, headers=headers))
            approval = next(e for e in r_step3 if e["type"] == "approval_required")
            assert approval["operation"]["operation_type"] == "seller_order_update"
            assert approval["preview"]["changes"][0]["old_value"] == "pending"
            assert approval["preview"]["changes"][0]["new_value"] == "shipped"
            assert backend.status_updates == []

            # 5. Approve -> executes once via PATCH /api/orders/:id/status
            op_res = client.post(f"/v1/operations/{approval['operation_id']}/approve", headers=headers)
            assert op_res.status_code == 200
            assert op_res.json()["operation"]["status"] == "committed"
            assert backend.status_updates == [(ORDER_1, "shipped")]
            assert backend.orders[ORDER_1]["status"] == "shipped"

            # 6. Cross-seller order blocked
            r_cross = _parse(client.post("/v1/chat/stream", json={"message": f"set order {ORDER_OTHER} status to shipped"}, headers=headers))
            assert not any(e["type"] == "approval_required" for e in r_cross)

            # 7. Already-delivered order cannot be updated
            r_done = _parse(client.post("/v1/chat/stream", json={"message": "ORD-1002-BBB to cancelled"}, headers=headers))
            assert not any(e["type"] == "approval_required" for e in r_done)
            done_text = "".join(e.get("content", "") for e in r_done if e["type"] == "token")
            assert "delivered" in done_text.lower()
    finally:
        app.dependency_overrides.clear()
        OperationService._user_locks.clear()
