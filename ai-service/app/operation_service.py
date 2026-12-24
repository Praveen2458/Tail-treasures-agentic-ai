import asyncio
import logging
from datetime import datetime, timezone
from typing import ClassVar, Dict

from fastapi import HTTPException

from app.backend_client import BackendClient
from app.logging_config import log_event
from app.schemas.auth import CurrentUser
from app.schemas.storage import OperationLedgerEntry, OperationStatus
from app.seller_executor import SellerOperationExecutor
from app.shopping_executor import ShoppingOperationExecutor
from app.storage import SQLiteStorage

logger = logging.getLogger(__name__)

_TERMINAL_STATUSES = {
    OperationStatus.REJECTED,
    OperationStatus.EXPIRED,
    OperationStatus.COMMITTED,
    OperationStatus.PARTIALLY_COMMITTED,
    OperationStatus.FAILED,
}


class OperationService:
    """Ownership-checked approval lifecycle service.

    Approve/reject requests contain no executable payload. Execution uses only the
    server-side operation ledger and the fresh request bearer token.
    """

    _user_locks: ClassVar[Dict[str, asyncio.Lock]] = {}

    def __init__(self, storage: SQLiteStorage, backend_client: BackendClient) -> None:
        self._storage = storage
        self._backend_client = backend_client

    async def get_operation(self, operation_id: str, user: CurrentUser) -> OperationLedgerEntry:
        entry = await self._owned_operation(operation_id, user)
        return await self._expire_if_needed(entry)

    async def approve_operation(self, operation_id: str, user: CurrentUser, token: str) -> OperationLedgerEntry:
        await self._owned_operation(operation_id, user)
        lock = self._lock_for_user(user.id)
        async with lock:
            entry = await self._owned_operation(operation_id, user)
            entry = await self._expire_if_needed(entry)
            status = entry.operation.status

            if status == OperationStatus.REJECTED:
                raise HTTPException(status_code=409, detail="Operation was already rejected")
            if status == OperationStatus.EXPIRED:
                raise HTTPException(status_code=410, detail="Operation approval has expired")
            if status == OperationStatus.COMMITTING and entry.operation.operation_type == "cart_fill":
                executor = self._executor_for_operation(entry, user)
                final_entry = await executor.recover_interrupted(entry, token=token, user=user)
                await self._annotate_operation_outcome(final_entry, approved=True)
                return final_entry
            if status != OperationStatus.AWAITING_APPROVAL:
                # Duplicate/concurrent approval is a safe no-op and returns current state.
                return entry
            executor = self._executor_for_operation(entry, user)

            started = await self._storage.transition_operation_status(
                operation_id,
                expected_status=OperationStatus.AWAITING_APPROVAL,
                new_status=OperationStatus.COMMITTING,
                result={
                    "approved_at": datetime.now(timezone.utc).isoformat(),
                    "message": "Approval accepted; execution started.",
                },
            )
            if not started:
                current = await self._owned_operation(operation_id, user)
                return current

            entry = await self._owned_operation(operation_id, user)
            log_event(
                logger,
                "operation_approved",
                operation_id=operation_id,
                operation_type=entry.operation.operation_type,
                role=user.role,
            )
            final_entry = await executor.execute(entry, token=token, user=user)
            result = final_entry.operation.result or {}
            log_event(
                logger,
                "operation_finished",
                operation_id=operation_id,
                operation_type=final_entry.operation.operation_type,
                status=final_entry.operation.status.value,
                applied=result.get("applied"),
                failed=result.get("failed"),
                conflicted=result.get("conflicted"),
                skipped=result.get("skipped"),
            )
            await self._annotate_operation_outcome(final_entry, approved=True)
            return final_entry

    async def reject_operation(self, operation_id: str, user: CurrentUser) -> OperationLedgerEntry:
        entry = await self._owned_operation(operation_id, user)
        entry = await self._expire_if_needed(entry)
        status = entry.operation.status

        if status == OperationStatus.REJECTED:
            return entry
        if status == OperationStatus.EXPIRED:
            raise HTTPException(status_code=410, detail="Operation approval has expired")
        if status != OperationStatus.AWAITING_APPROVAL:
            raise HTTPException(status_code=409, detail="Operation can no longer be rejected")

        transitioned = await self._storage.transition_operation_status(
            operation_id,
            expected_status=OperationStatus.AWAITING_APPROVAL,
            new_status=OperationStatus.REJECTED,
            result={
                "rejected_at": datetime.now(timezone.utc).isoformat(),
                "message": "Operation rejected; no changes were applied.",
            },
        )
        if not transitioned:
            current = await self._owned_operation(operation_id, user)
            if current.operation.status == OperationStatus.REJECTED:
                return current
            raise HTTPException(status_code=409, detail="Operation can no longer be rejected")

        rejected = await self._owned_operation(operation_id, user)
        log_event(
            logger,
            "operation_rejected",
            operation_id=operation_id,
            operation_type=rejected.operation.operation_type,
            role=user.role,
        )
        await self._annotate_operation_outcome(rejected, approved=False)
        return rejected

    def _executor_for_operation(self, entry: OperationLedgerEntry, user: CurrentUser):
        operation = entry.operation
        if operation.role != user.role:
            raise HTTPException(status_code=403, detail="Operation account role no longer matches the authenticated user")
        if operation.operation_type.startswith("seller_"):
            if user.role != "seller" or not user.is_approved:
                raise HTTPException(status_code=403, detail="Only approved sellers can approve catalog operations")
            return SellerOperationExecutor(self._storage, self._backend_client)
        if operation.operation_type == "cart_fill":
            if user.role != "customer":
                raise HTTPException(status_code=403, detail="Only customers can approve cart operations")
            return ShoppingOperationExecutor(self._storage, self._backend_client)
        raise HTTPException(status_code=422, detail="Unsupported operation type for approval execution")

    async def _owned_operation(self, operation_id: str, user: CurrentUser) -> OperationLedgerEntry:
        entry = await self._storage.get_operation_for_user(operation_id, user.id)
        if entry is None:
            raise HTTPException(status_code=404, detail="Operation not found")
        return entry

    async def _expire_if_needed(self, entry: OperationLedgerEntry) -> OperationLedgerEntry:
        operation = entry.operation
        if operation.status != OperationStatus.AWAITING_APPROVAL:
            return entry
        if operation.expires_at > datetime.now(timezone.utc):
            return entry

        await self._storage.transition_operation_status(
            operation.id,
            expected_status=OperationStatus.AWAITING_APPROVAL,
            new_status=OperationStatus.EXPIRED,
            result={
                "expired_at": datetime.now(timezone.utc).isoformat(),
                "message": "Operation approval expired before a decision was made.",
            },
        )
        expired = await self._storage.get_operation(operation.id)
        log_event(
            logger,
            "operation_expired",
            operation_id=operation.id,
            operation_type=operation.operation_type,
        )
        return expired or entry

    async def _annotate_operation_outcome(self, entry: OperationLedgerEntry, *, approved: bool) -> None:
        operation = entry.operation
        if approved:
            result = operation.result or {}
            message = result.get("message") or f"Operation finished with status {operation.status.value}."
            if operation.operation_type == "cart_fill":
                label = "Cart operation"
            elif operation.operation_type == "seller_order_update":
                label = "Order operation"
            else:
                label = "Catalog operation"
            text = f"{label} {operation.id}: {message}"
            counts = []
            for key in ("applied", "failed", "conflicted", "skipped"):
                if key in result:
                    counts.append(f"{key}={result[key]}")
            if counts:
                text += " (" + ", ".join(counts) + ")"
        else:
            if operation.operation_type == "cart_fill":
                text = f"Cart operation {operation.id} was rejected. No cart changes were applied."
            elif operation.operation_type == "seller_order_update":
                text = f"Order operation {operation.id} was rejected. No order status changes were applied."
            else:
                text = f"Catalog operation {operation.id} was rejected. No catalog changes were applied."

        try:
            await self._storage.add_message(
                operation.thread_id,
                operation.user_id,
                "assistant",
                text,
            )
        except Exception:
            logger.warning("Could not annotate operation outcome in conversation", exc_info=True)

    @classmethod
    def _lock_for_user(cls, user_id: str) -> asyncio.Lock:
        lock = cls._user_locks.get(user_id)
        if lock is None:
            lock = asyncio.Lock()
            cls._user_locks[user_id] = lock
        return lock
