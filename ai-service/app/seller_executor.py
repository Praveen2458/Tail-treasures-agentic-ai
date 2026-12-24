import logging
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Dict, List, Optional, Tuple

from app.backend_client import BackendClient
from app.errors import BackendClientError
from app.policies.actions import (
    AdjustBasePriceAmountAction,
    AdjustBasePricePercentAction,
    AdjustSalePriceAmountAction,
    AdjustSalePricePercentAction,
    AdjustStockAction,
    CreateProductAction,
    DisableSaleAction,
    EnableSaleAction,
    SellerAction,
    SetBasePriceAction,
    SetOrderStatusAction,
    SetSalePriceAction,
    SetStockAction,
)
from app.policies.seller_actions import (
    SellerActionEvaluation,
    SellerActionEvaluationStatus,
    parse_seller_actions,
    validate_seller_action_batch,
)
from app.policies.validation import PolicyViolationError
from app.schemas.auth import CurrentUser
from app.schemas.products import SellerProductDetails
from app.schemas.storage import (
    OperationItemRecord,
    OperationItemStatus,
    OperationLedgerEntry,
    OperationStatus,
)
from app.storage import SQLiteStorage
from app.tools.seller_orders import SellerOrderAccessError, SellerOrderInputError, SellerOrderReadTools
from app.tools.seller_products import (
    SellerProductAccessError,
    SellerProductInputError,
    SellerProductReadTools,
)

logger = logging.getLogger(__name__)


class SellerOperationExecutor:
    """Execute only server-side stored, exact seller preview actions.

    The executor never regenerates actions from user text and never retries a failed
    write blindly. Each item is re-read, conflict-checked, revalidated, written once,
    and recorded immediately.
    """

    def __init__(self, storage: SQLiteStorage, backend_client: BackendClient) -> None:
        self._storage = storage
        self._backend_client = backend_client
        self._read_tools = SellerProductReadTools(backend_client)
        self._order_read_tools = SellerOrderReadTools(backend_client)

    async def execute(
        self,
        entry: OperationLedgerEntry,
        *,
        token: str,
        user: CurrentUser,
    ) -> OperationLedgerEntry:
        operation = entry.operation
        if operation.operation_type == "seller_order_update":
            await self._execute_order_status_operation(entry, token=token, user=user)
            refreshed = await self._storage.get_operation(operation.id)
            if refreshed is None:
                raise RuntimeError("operation disappeared during seller order execution")
            final_status, result = self._final_operation_result(refreshed)
            await self._storage.transition_operation_status(
                operation.id,
                expected_status=OperationStatus.COMMITTING,
                new_status=final_status,
                result=result,
            )
            final_entry = await self._storage.get_operation(operation.id)
            return final_entry or refreshed

        actions, parse_error = self._parse_stored_actions(operation.action)
        if parse_error is not None or actions is None or len(actions) != len(entry.items):
            return await self._fail_before_execution(
                entry,
                parse_error or "Stored operation items do not match the stored action payload.",
            )
        serialized_actions = [
            action.model_dump(mode="json", by_alias=True, exclude_none=True)
            for action in actions
        ]
        if any(item.action != action_data for item, action_data in zip(entry.items, serialized_actions)):
            return await self._fail_before_execution(
                entry,
                "Stored operation item actions do not exactly match the operation action payload.",
            )

        if user.role != "seller" or not user.is_approved:
            return await self._fail_before_execution(
                entry,
                "Seller account is no longer approved for catalog writes.",
            )

        blocked_product_ids = set()
        for item, action in zip(entry.items, actions):
            if item.status != OperationItemStatus.PENDING:
                continue

            if isinstance(action, CreateProductAction):
                await self._execute_create_item(item, action, token)
                continue

            product_id = action.product_id.lower()
            if product_id in blocked_product_ids:
                await self._record_item(
                    item,
                    OperationItemStatus.SKIPPED,
                    error="An earlier action for the same product did not apply, so this dependent action was skipped.",
                )
                continue

            applied = await self._execute_update_item(item, action, token=token, user=user)
            if not applied:
                blocked_product_ids.add(product_id)

        refreshed = await self._storage.get_operation(operation.id)
        if refreshed is None:
            raise RuntimeError("operation disappeared during seller execution")
        final_status, result = self._final_operation_result(refreshed)
        await self._storage.transition_operation_status(
            operation.id,
            expected_status=OperationStatus.COMMITTING,
            new_status=final_status,
            result=result,
        )
        final_entry = await self._storage.get_operation(operation.id)
        return final_entry or refreshed

    async def _execute_order_status_operation(
        self,
        entry: OperationLedgerEntry,
        *,
        token: str,
        user: CurrentUser,
    ) -> None:
        if user.role != "seller" or not user.is_approved:
            for item in entry.items:
                if item.status == OperationItemStatus.PENDING:
                    await self._record_item(
                        item,
                        OperationItemStatus.FAILED,
                        error="Seller account is no longer approved for order updates.",
                    )
            return

        for item in entry.items:
            if item.status != OperationItemStatus.PENDING:
                continue
            try:
                action = SetOrderStatusAction.model_validate(item.action)
            except Exception as exc:
                await self._record_item(item, OperationItemStatus.FAILED, error=f"Invalid stored order action: {exc}")
                continue
            try:
                order = await self._order_read_tools.get_seller_order_details(token, user, action.order_id)
                if order is None:
                    await self._record_item(
                        item,
                        OperationItemStatus.CONFLICTED,
                        error="Order was not found or does not contain your products.",
                    )
                    continue
                expected_status = (item.before or {}).get("status")
                if expected_status is not None and order.status != expected_status:
                    await self._record_item(
                        item,
                        OperationItemStatus.CONFLICTED,
                        error=f"Order status changed after preview (expected {expected_status}, found {order.status}).",
                    )
                    continue
                if order.status in {"delivered", "cancelled"}:
                    await self._record_item(
                        item,
                        OperationItemStatus.CONFLICTED,
                        error=f"Cannot update order that is already {order.status}.",
                    )
                    continue
                await self._backend_client.update_order_status(token, action.order_id, action.status)
                await self._record_item(
                    item,
                    OperationItemStatus.APPLIED,
                    result={
                        "order_id": action.order_id,
                        "order_number": order.order_number,
                        "old_status": order.status,
                        "new_status": action.status,
                    },
                )
            except (SellerOrderAccessError, SellerOrderInputError) as exc:
                await self._record_item(item, OperationItemStatus.CONFLICTED, error=str(exc))
            except BackendClientError as exc:
                await self._record_item(item, OperationItemStatus.FAILED, error=exc.message)
            except Exception:
                logger.exception("Unexpected seller order update executor failure")
                await self._record_item(
                    item,
                    OperationItemStatus.FAILED,
                    error="Unexpected executor error while updating the order status.",
                )

    def _parse_stored_actions(self, payload: Dict[str, Any]) -> Tuple[Optional[List[SellerAction]], Optional[str]]:
        try:
            actions_payload = payload.get("actions")
            actions = parse_seller_actions(actions_payload)
            if not actions:
                return None, "Stored operation did not contain any actions."
            return actions, None
        except (PolicyViolationError, TypeError, AttributeError) as exc:
            return None, f"Stored operation action payload is invalid: {exc}"

    async def _execute_create_item(
        self,
        item: OperationItemRecord,
        action: CreateProductAction,
        token: str,
    ) -> bool:
        payload = {
            "name": action.name,
            "description": action.description,
            "category": action.category,
            "petType": action.pet_type,
            "price": float(action.price),
            "stock": action.stock,
        }
        try:
            response = await self._backend_client.create_product(token, payload)
            product = response.get("data", {})
            await self._record_item(
                item,
                OperationItemStatus.APPLIED,
                result={
                    "created_product_id": product.get("_id") or product.get("id"),
                    "fields": payload,
                },
            )
            return True
        except BackendClientError as exc:
            await self._record_item(item, OperationItemStatus.FAILED, error=exc.message)
            return False
        except Exception:
            logger.exception("Unexpected seller product creation executor failure")
            await self._record_item(
                item,
                OperationItemStatus.FAILED,
                error="Unexpected executor error while creating the product.",
            )
            return False

    async def _execute_update_item(
        self,
        item: OperationItemRecord,
        action: SellerAction,
        *,
        token: str,
        user: CurrentUser,
    ) -> bool:
        product_id = action.product_id.lower()
        try:
            product = await self._read_tools.get_seller_product_details(token, user, product_id)
            if product is None:
                await self._record_item(
                    item,
                    OperationItemStatus.CONFLICTED,
                    error="Product is missing or malformed in the current seller catalog.",
                )
                return False

            matches, conflict_reason = self._matches_before_snapshot(product, item.before, action)
            if not matches:
                await self._record_item(item, OperationItemStatus.CONFLICTED, error=conflict_reason)
                return False

            validation = validate_seller_action_batch(
                user=user,
                actions=[action],
                products=[product],
                max_batch_size=1,
            )
            evaluation = validation.evaluations[0]
            if evaluation.status != SellerActionEvaluationStatus.VALID:
                await self._record_item(
                    item,
                    OperationItemStatus.CONFLICTED,
                    error="Current product state no longer passes the approved action validation.",
                )
                return False

            fields = self._write_fields(action, evaluation)
            if isinstance(action, (SetStockAction, AdjustStockAction)):
                response = await self._backend_client.update_product_stock(
                    token,
                    product_id,
                    fields["stock"],
                )
            else:
                response = await self._backend_client.update_product_fields(token, product_id, fields)
            updated_product = response.get("data", {})
            await self._record_item(
                item,
                OperationItemStatus.APPLIED,
                result={
                    "updated_fields": fields,
                    "backend_product_updated_at": updated_product.get("updatedAt"),
                },
            )
            return True
        except (SellerProductAccessError, SellerProductInputError, PolicyViolationError) as exc:
            await self._record_item(item, OperationItemStatus.CONFLICTED, error=str(exc))
            return False
        except BackendClientError as exc:
            await self._record_item(item, OperationItemStatus.FAILED, error=exc.message)
            return False
        except Exception:
            logger.exception("Unexpected seller update executor failure")
            await self._record_item(
                item,
                OperationItemStatus.FAILED,
                error="Unexpected executor error while updating the product.",
            )
            return False

    def _matches_before_snapshot(
        self,
        product: SellerProductDetails,
        before: Optional[Dict[str, Any]],
        action: SellerAction,
    ) -> Tuple[bool, str]:
        if before is None:
            return False, "Stored before-state is missing, so the product cannot be updated safely."

        keys: List[str]
        if isinstance(action, (SetStockAction, AdjustStockAction)):
            keys = ["stock"]
        else:
            keys = ["price", "salePrice", "onSale"]

        for key in keys:
            if key not in before:
                return False, "Stored before-state is incomplete, so the product cannot be updated safely."
            expected = before.get(key)
            if key == "stock":
                current: Any = product.stock
                if current != expected:
                    return False, "Product stock changed after the preview was created."
            elif key == "price":
                if not _decimal_values_equal(product.price, expected):
                    return False, "Product base price changed after the preview was created."
            elif key == "salePrice":
                if not _decimal_values_equal(product.sale_price, expected):
                    return False, "Product sale price changed after the preview was created."
            elif key == "onSale":
                if product.on_sale != expected:
                    return False, "Product sale state changed after the preview was created."
        return True, ""

    @staticmethod
    def _write_fields(
        action: SellerAction,
        evaluation: SellerActionEvaluation,
    ) -> Dict[str, Any]:
        if isinstance(action, (SetStockAction, AdjustStockAction)):
            if evaluation.new_stock is None:
                raise PolicyViolationError(["validated stock action did not produce a new stock value"])
            return {"stock": evaluation.new_stock}
        if isinstance(action, (SetBasePriceAction, AdjustBasePriceAmountAction, AdjustBasePricePercentAction)):
            if evaluation.new_base_price is None:
                raise PolicyViolationError(["validated base-price action did not produce a new price"])
            return {"price": float(evaluation.new_base_price)}
        if isinstance(action, (SetSalePriceAction, AdjustSalePriceAmountAction, AdjustSalePricePercentAction)):
            if evaluation.new_sale_price is None:
                raise PolicyViolationError(["validated sale-price action did not produce a new sale price"])
            return {"salePrice": float(evaluation.new_sale_price)}
        if isinstance(action, EnableSaleAction):
            if evaluation.new_sale_price is None:
                raise PolicyViolationError(["validated enable-sale action did not produce a sale price"])
            return {"onSale": True, "salePrice": float(evaluation.new_sale_price)}
        if isinstance(action, DisableSaleAction):
            return {"onSale": False, "salePrice": None}
        raise PolicyViolationError(["unsupported stored seller action type"])

    async def _record_item(
        self,
        item: OperationItemRecord,
        status: OperationItemStatus,
        *,
        result: Optional[Dict[str, Any]] = None,
        error: Optional[str] = None,
    ) -> None:
        await self._storage.update_operation_item(
            item.id,
            status=status,
            result=result,
            error=error,
        )

    async def _fail_before_execution(
        self,
        entry: OperationLedgerEntry,
        reason: str,
    ) -> OperationLedgerEntry:
        for item in entry.items:
            if item.status == OperationItemStatus.PENDING:
                await self._storage.update_operation_item(
                    item.id,
                    status=OperationItemStatus.FAILED,
                    error=reason,
                )
        result = {
            "applied": 0,
            "failed": len(entry.items),
            "conflicted": 0,
            "skipped": 0,
            "message": reason,
            "executed_at": datetime.now(timezone.utc).isoformat(),
        }
        await self._storage.transition_operation_status(
            entry.operation.id,
            expected_status=OperationStatus.COMMITTING,
            new_status=OperationStatus.FAILED,
            result=result,
        )
        refreshed = await self._storage.get_operation(entry.operation.id)
        if refreshed is None:
            raise RuntimeError("operation disappeared during seller execution failure handling")
        return refreshed

    @staticmethod
    def _final_operation_result(entry: OperationLedgerEntry) -> Tuple[OperationStatus, Dict[str, Any]]:
        counts = {status: 0 for status in OperationItemStatus}
        for item in entry.items:
            counts[item.status] += 1

        applied = counts[OperationItemStatus.APPLIED]
        failed = counts[OperationItemStatus.FAILED]
        conflicted = counts[OperationItemStatus.CONFLICTED]
        skipped = counts[OperationItemStatus.SKIPPED]
        pending = counts[OperationItemStatus.PENDING]

        total = len(entry.items)
        if applied == total:
            final_status = OperationStatus.COMMITTED
            message = f"Applied all {applied} previewed catalog change(s)."
        elif applied:
            final_status = OperationStatus.PARTIALLY_COMMITTED
            message = f"Applied {applied} of {total} previewed catalog change(s); remaining items failed, conflicted, or were skipped."
        else:
            final_status = OperationStatus.FAILED
            message = "No previewed catalog changes were applied."

        return final_status, {
            "applied": applied,
            "failed": failed,
            "conflicted": conflicted,
            "skipped": skipped,
            "pending": pending,
            "total": total,
            "message": message,
            "executed_at": datetime.now(timezone.utc).isoformat(),
        }


def _decimal_values_equal(current: Optional[Decimal], expected: Any) -> bool:
    if current is None or expected is None:
        return current is None and expected is None
    try:
        expected_decimal = Decimal(str(expected))
    except (InvalidOperation, ValueError):
        return False
    return current == expected_decimal
