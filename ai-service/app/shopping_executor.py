import logging
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Dict, List, Optional, Tuple

from app.backend_client import BackendClient
from app.errors import BackendClientError, BackendUnavailableError
from app.policies.actions import CartFillAction, CartMergeItemAction
from app.schemas.auth import CurrentUser
from app.schemas.products import ProductSaleState
from app.schemas.shopping import CartSnapshot, IngredientSafetyStatus, ShoppingConstraints
from app.schemas.storage import (
    OperationItemRecord,
    OperationItemStatus,
    OperationLedgerEntry,
    OperationStatus,
)
from app.shopping_selection import assess_ingredient_safety
from app.storage import SQLiteStorage
from app.tools.customer_cart import CustomerCartReadTools
from app.tools.customer_products import CustomerProductReadTools

logger = logging.getLogger(__name__)

_VALID_PRICE_STATES = {ProductSaleState.NOT_ON_SALE, ProductSaleState.VALID_SALE}


class ShoppingOperationExecutor:
    """Execute only server-side stored cart quantity deltas.

    Every affected cart row and product is preflighted before the first write.
    Additive cart calls are never blindly retried, and execution stops after a
    write failure rather than pretending the bundle is atomic.
    """

    def __init__(self, storage: SQLiteStorage, backend_client: BackendClient) -> None:
        self._storage = storage
        self._backend_client = backend_client
        self._cart_tools = CustomerCartReadTools(backend_client)
        self._product_tools = CustomerProductReadTools(backend_client)

    async def execute(
        self,
        entry: OperationLedgerEntry,
        *,
        token: str,
        user: CurrentUser,
    ) -> OperationLedgerEntry:
        operation = entry.operation
        fill_action, parse_error = self._parse_stored_action(operation.action)
        if parse_error is not None or fill_action is None or len(fill_action.items) != len(entry.items):
            return await self._fail_before_execution(
                entry,
                parse_error or "Stored cart operation items do not match the stored action payload.",
            )

        serialized_actions = [item.model_dump(mode="json") for item in fill_action.items]
        if any(item.action != action_data for item, action_data in zip(entry.items, serialized_actions)):
            return await self._fail_before_execution(
                entry,
                "Stored cart item actions do not exactly match the operation action payload.",
            )
        if user.role != "customer":
            return await self._fail_before_execution(entry, "Cart operations require a customer account.")

        preflight = await self._preflight_items(
            entry,
            fill_action,
            token=token,
            user=user,
        )
        if any(status is not None for status, _ in preflight):
            for item, (status, error) in zip(entry.items, preflight):
                if item.status != OperationItemStatus.PENDING:
                    continue
                if status is not None:
                    await self._record_item(item, status, error=error)
                else:
                    await self._record_item(
                        item,
                        OperationItemStatus.SKIPPED,
                        error="Another cart item failed preflight, so no part of the bundled proposal was written.",
                    )
            return await self._finish_execution(entry, no_writes=True)

        await self._write_pending_items(
            list(zip(entry.items, fill_action.items)),
            token=token,
        )
        return await self._finish_execution(entry, no_writes=False)

    async def recover_interrupted(
        self,
        entry: OperationLedgerEntry,
        *,
        token: str,
        user: CurrentUser,
    ) -> OperationLedgerEntry:
        """Resume an interrupted cart commit with a fresh token and no blind retry."""

        operation = entry.operation
        fill_action, parse_error = self._parse_stored_action(operation.action)
        invalid_shape = (
            parse_error is not None
            or fill_action is None
            or len(fill_action.items) != len(entry.items)
        )
        if not invalid_shape:
            serialized_actions = [item.model_dump(mode="json") for item in fill_action.items]
            invalid_shape = any(
                item.action != action_data
                for item, action_data in zip(entry.items, serialized_actions)
            )
        if invalid_shape or user.role != "customer":
            if invalid_shape:
                reason = parse_error or "Stored cart operation items do not match the stored action payload."
            else:
                reason = "Cart operations require a customer account."
            for item in entry.items:
                if item.status == OperationItemStatus.PENDING:
                    await self._record_item(item, OperationItemStatus.FAILED, error=reason)
            return await self._finish_execution(entry, no_writes=True)

        try:
            cart = await self._cart_tools.get_cart(token, user)
        except BackendClientError as exc:
            for item in entry.items:
                if item.status == OperationItemStatus.PENDING:
                    await self._record_item(item, OperationItemStatus.FAILED, error=exc.message)
            return await self._finish_execution(entry, no_writes=True)
        except Exception:
            logger.exception("Unexpected cart recovery read failure")
            for item in entry.items:
                if item.status == OperationItemStatus.PENDING:
                    await self._record_item(
                        item,
                        OperationItemStatus.FAILED,
                        error="Unexpected error while re-reading the cart for recovery.",
                    )
            return await self._finish_execution(entry, no_writes=True)

        constraints = self._allergy_constraints_from_preview(operation.preview)
        terminal_bad = any(
            item.status in {OperationItemStatus.FAILED, OperationItemStatus.CONFLICTED, OperationItemStatus.SKIPPED}
            for item in entry.items
        )
        write_pairs: List[Tuple[OperationItemRecord, CartMergeItemAction]] = []
        blocked = False

        for item, action in zip(entry.items, fill_action.items):
            if item.status != OperationItemStatus.PENDING:
                continue
            if terminal_bad:
                await self._record_item(
                    item,
                    OperationItemStatus.SKIPPED,
                    error="Another item in the interrupted operation already failed or conflicted; this item was not retried.",
                )
                continue

            status, error = self._validate_stored_item_shape(item, action)
            if status is not None:
                await self._record_item(item, status, error=error)
                blocked = True
                continue

            recovery_state, status, error, result = self._recovery_cart_state(cart, item, action)
            if status is not None:
                await self._record_item(item, status, error=error)
                blocked = True
                continue
            if recovery_state == "already_applied":
                await self._record_item(item, OperationItemStatus.APPLIED, result=result)
                continue

            status, error = await self._validate_product_for_item(
                token,
                user,
                constraints,
                item,
                action,
            )
            if status is not None:
                await self._record_item(item, status, error=error)
                blocked = True
                continue
            write_pairs.append((item, action))

        if blocked:
            for item, _ in write_pairs:
                await self._record_item(
                    item,
                    OperationItemStatus.SKIPPED,
                    error="Another cart item failed recovery preflight, so no additional part of the bundled proposal was written.",
                )
            return await self._finish_execution(entry, no_writes=True)

        await self._write_pending_items(write_pairs, token=token)
        return await self._finish_execution(entry, no_writes=not bool(write_pairs))

    @staticmethod
    def _recovery_cart_state(
        cart: CartSnapshot,
        item: OperationItemRecord,
        action: CartMergeItemAction,
    ) -> Tuple[str, Optional[OperationItemStatus], Optional[str], Optional[Dict[str, Any]]]:
        before = item.before or {}
        baseline = before.get("cart_quantity")
        matches = cart.valid_items_for_product(action.product_id)
        if len(matches) > 1:
            return (
                "blocked",
                OperationItemStatus.CONFLICTED,
                "Current cart has duplicate rows for the target product.",
                None,
            )
        current = matches[0] if matches else None

        if (
            current is not None
            and current.quantity == action.target_quantity
            and _decimal_values_equal(current.unit_price, action.expected_unit_price)
        ):
            return (
                "already_applied",
                None,
                None,
                {
                    "added_quantity": action.delta_quantity,
                    "target_quantity": action.target_quantity,
                    "expected_unit_price": str(action.expected_unit_price),
                    "observed_quantity": current.quantity,
                    "observed_unit_price": str(current.unit_price) if current.unit_price is not None else None,
                    "recovered_without_write": True,
                },
            )

        if baseline == 0:
            if current is None:
                return "needs_write", None, None, None
            return (
                "blocked",
                OperationItemStatus.CONFLICTED,
                "Target product cart state changed after the interrupted commit and does not exactly match the approved result.",
                None,
            )

        if current is None:
            return (
                "blocked",
                OperationItemStatus.CONFLICTED,
                "Target product was removed from the cart after the interrupted commit.",
                None,
            )
        if current.quantity != baseline:
            return (
                "blocked",
                OperationItemStatus.CONFLICTED,
                "Target product cart quantity changed after the interrupted commit.",
                None,
            )
        if not _decimal_values_equal(current.unit_price, before.get("cart_unit_price")):
            return (
                "blocked",
                OperationItemStatus.CONFLICTED,
                "Target product stored cart unit price changed after the interrupted commit.",
                None,
            )
        return "needs_write", None, None, None

    async def _write_pending_items(
        self,
        pairs: List[Tuple[OperationItemRecord, CartMergeItemAction]],
        *,
        token: str,
    ) -> None:
        stopped = False
        for item, action in pairs:
            if item.status != OperationItemStatus.PENDING:
                continue
            if stopped:
                await self._record_item(
                    item,
                    OperationItemStatus.SKIPPED,
                    error="Execution stopped after an earlier cart write failure; this additive item was not retried.",
                )
                continue

            try:
                response = await self._backend_client.add_cart_item(
                    token,
                    product_id=action.product_id,
                    quantity=action.delta_quantity,
                )
                observed = self._observed_cart_item(response, action.product_id)
                result: Dict[str, Any] = {
                    "added_quantity": action.delta_quantity,
                    "target_quantity": action.target_quantity,
                    "expected_unit_price": str(action.expected_unit_price),
                }
                if observed is not None:
                    result["observed_quantity"] = observed.get("quantity")
                    result["observed_unit_price"] = observed.get("unit_price")
                    if observed.get("quantity") != action.target_quantity:
                        result["warning"] = "Backend cart quantity differed from the approved target after the write; inspect the cart before checkout."
                await self._record_item(item, OperationItemStatus.APPLIED, result=result)
            except BackendUnavailableError as exc:
                await self._record_item(
                    item,
                    OperationItemStatus.FAILED,
                    error=exc.message + " The cart write outcome is uncertain; inspect the cart before retrying manually.",
                )
                stopped = True
            except BackendClientError as exc:
                await self._record_item(item, OperationItemStatus.FAILED, error=exc.message)
                stopped = True
            except Exception:
                logger.exception("Unexpected shopping cart executor failure")
                await self._record_item(
                    item,
                    OperationItemStatus.FAILED,
                    error="Unexpected executor error while adding the cart item.",
                )
                stopped = True

    @staticmethod
    def _parse_stored_action(payload: Dict[str, Any]) -> Tuple[Optional[CartFillAction], Optional[str]]:
        try:
            action = CartFillAction.model_validate(payload)
            return action, None
        except Exception as exc:
            return None, f"Stored cart operation action payload is invalid: {exc}"

    async def _preflight_items(
        self,
        entry: OperationLedgerEntry,
        fill_action: CartFillAction,
        *,
        token: str,
        user: CurrentUser,
    ) -> List[Tuple[Optional[OperationItemStatus], Optional[str]]]:
        try:
            cart = await self._cart_tools.get_cart(token, user)
        except BackendClientError as exc:
            return [(OperationItemStatus.FAILED, exc.message) for _ in entry.items]
        except Exception:
            logger.exception("Unexpected cart preflight read failure")
            return [(OperationItemStatus.FAILED, "Unexpected error while re-reading the cart.") for _ in entry.items]

        constraints = self._allergy_constraints_from_preview(entry.operation.preview)
        results: List[Tuple[Optional[OperationItemStatus], Optional[str]]] = []
        proposed_subtotal = Decimal("0")

        for item, action in zip(entry.items, fill_action.items):
            status, error = self._validate_stored_item_shape(item, action)
            if status is not None:
                results.append((status, error))
                continue

            status, error = self._validate_cart_baseline(cart, item, action)
            if status is not None:
                results.append((status, error))
                continue

            status, error = await self._validate_product_for_item(
                token,
                user,
                constraints,
                item,
                action,
            )
            if status is not None:
                results.append((status, error))
                continue

            proposed_subtotal += action.expected_unit_price * action.delta_quantity
            results.append((None, None))

        if fill_action.budget is not None and proposed_subtotal > fill_action.budget:
            return [
                (
                    OperationItemStatus.CONFLICTED,
                    "Stored proposal subtotal no longer satisfies the approved budget.",
                )
                for _ in entry.items
            ]
        return results

    async def _validate_product_for_item(
        self,
        token: str,
        user: CurrentUser,
        constraints: ShoppingConstraints,
        item: OperationItemRecord,
        action: CartMergeItemAction,
    ) -> Tuple[Optional[OperationItemStatus], Optional[str]]:
        try:
            product = await self._product_tools.get_catalog_product_details(
                token,
                user,
                action.product_id,
            )
        except BackendClientError as exc:
            return OperationItemStatus.FAILED, exc.message
        except Exception:
            logger.exception("Unexpected product preflight read failure")
            return OperationItemStatus.FAILED, "Unexpected error while re-reading product state."

        if product is None:
            return OperationItemStatus.CONFLICTED, "Product is missing or malformed in the current catalog."
        status, error = self._validate_product_state(product, item, action)
        if status is not None:
            return status, error

        if constraints.allergens:
            ingredient_status, _ = assess_ingredient_safety(product, constraints.allergens)
            if ingredient_status == IngredientSafetyStatus.CONFLICT:
                return OperationItemStatus.CONFLICTED, "Product catalog text now conflicts with the approved allergy constraint."
            if ingredient_status == IngredientSafetyStatus.UNKNOWN and not constraints.allow_unknown_ingredients:
                return OperationItemStatus.CONFLICTED, "Product ingredient information is no longer certain enough for the approved allergy constraint."
        return None, None

    @staticmethod
    def _validate_stored_item_shape(
        item: OperationItemRecord,
        action: CartMergeItemAction,
    ) -> Tuple[Optional[OperationItemStatus], Optional[str]]:
        before = item.before
        if not isinstance(before, dict):
            return OperationItemStatus.CONFLICTED, "Stored cart before-state is missing."
        expected_baseline = action.target_quantity - action.delta_quantity
        if before.get("cart_quantity") != expected_baseline:
            return OperationItemStatus.CONFLICTED, "Stored cart baseline does not match the approved delta and target quantity."
        if not _decimal_values_equal(before.get("effective_price"), action.expected_unit_price):
            return OperationItemStatus.CONFLICTED, "Stored expected product price does not match the approved action."
        return None, None

    @staticmethod
    def _validate_cart_baseline(
        cart: CartSnapshot,
        item: OperationItemRecord,
        action: CartMergeItemAction,
    ) -> Tuple[Optional[OperationItemStatus], Optional[str]]:
        before = item.before or {}
        baseline = before.get("cart_quantity")
        matches = cart.valid_items_for_product(action.product_id)
        if len(matches) > 1:
            return OperationItemStatus.CONFLICTED, "Current cart has duplicate rows for the target product."
        if baseline == 0:
            if matches:
                return OperationItemStatus.CONFLICTED, "Target product was added to the cart after the preview was created."
            return None, None
        if not matches:
            return OperationItemStatus.CONFLICTED, "Target product was removed from the cart after the preview was created."

        current = matches[0]
        if current.quantity != baseline:
            return OperationItemStatus.CONFLICTED, "Target product cart quantity changed after the preview was created."
        if not _decimal_values_equal(current.unit_price, before.get("cart_unit_price")):
            return OperationItemStatus.CONFLICTED, "Target product stored cart unit price changed after the preview was created."
        return None, None

    @staticmethod
    def _validate_product_state(
        product,
        item: OperationItemRecord,
        action: CartMergeItemAction,
    ) -> Tuple[Optional[OperationItemStatus], Optional[str]]:
        before = item.before or {}
        if product.sale_state not in _VALID_PRICE_STATES:
            return OperationItemStatus.CONFLICTED, "Product sale/price data is currently malformed."
        if product.effective_price is None or not _decimal_values_equal(product.effective_price, action.expected_unit_price):
            return OperationItemStatus.CONFLICTED, "Product effective price changed after the preview was created."
        if product.stock is None or product.stock < action.target_quantity:
            return OperationItemStatus.FAILED, "Current product stock cannot satisfy the approved target cart quantity."
        if product.on_sale != before.get("product_on_sale"):
            return OperationItemStatus.CONFLICTED, "Product sale state changed after the preview was created."
        if not _decimal_values_equal(product.price, before.get("product_price")):
            return OperationItemStatus.CONFLICTED, "Product base price changed after the preview was created."
        if not _decimal_values_equal(product.sale_price, before.get("product_sale_price")):
            return OperationItemStatus.CONFLICTED, "Product sale price changed after the preview was created."
        if product.category != before.get("product_category"):
            return OperationItemStatus.CONFLICTED, "Product category changed after the preview was created."
        if product.pet_type != before.get("product_pet_type"):
            return OperationItemStatus.CONFLICTED, "Product pet type changed after the preview was created."
        return None, None

    @staticmethod
    def _allergy_constraints_from_preview(preview: Dict[str, Any]) -> ShoppingConstraints:
        metadata = preview.get("metadata") if isinstance(preview, dict) else None
        if not isinstance(metadata, dict):
            return ShoppingConstraints()
        allergens = metadata.get("allergens")
        if not isinstance(allergens, list) or not all(isinstance(value, str) for value in allergens):
            allergens = []
        try:
            return ShoppingConstraints(
                allergens=allergens,
                allow_unknown_ingredients=metadata.get("allow_unknown_ingredients") is True,
            )
        except Exception:
            return ShoppingConstraints()

    @staticmethod
    def _observed_cart_item(response: Dict[str, Any], product_id: str) -> Optional[Dict[str, Any]]:
        cart = CustomerCartReadTools.sanitize_cart(response.get("data"))
        matches = cart.valid_items_for_product(product_id)
        if len(matches) != 1:
            return None
        item = matches[0]
        return {
            "quantity": item.quantity,
            "unit_price": str(item.unit_price) if item.unit_price is not None else None,
        }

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
            "pending": 0,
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
            raise RuntimeError("operation disappeared during shopping execution failure handling")
        return refreshed

    async def _finish_execution(
        self,
        entry: OperationLedgerEntry,
        *,
        no_writes: bool,
    ) -> OperationLedgerEntry:
        refreshed = await self._storage.get_operation(entry.operation.id)
        if refreshed is None:
            raise RuntimeError("operation disappeared during shopping execution")
        final_status, result = self._final_operation_result(refreshed, no_writes=no_writes)
        await self._storage.transition_operation_status(
            entry.operation.id,
            expected_status=OperationStatus.COMMITTING,
            new_status=final_status,
            result=result,
        )
        final_entry = await self._storage.get_operation(entry.operation.id)
        return final_entry or refreshed

    @staticmethod
    def _final_operation_result(
        entry: OperationLedgerEntry,
        *,
        no_writes: bool,
    ) -> Tuple[OperationStatus, Dict[str, Any]]:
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
            message = f"Applied all {applied} approved cart addition(s). Continue checkout manually when ready."
        elif applied:
            final_status = OperationStatus.PARTIALLY_COMMITTED
            message = f"Applied {applied} of {total} approved cart addition(s); remaining items failed or were not retried."
        else:
            final_status = OperationStatus.FAILED
            message = "No approved cart additions were applied."
            if no_writes and (conflicted or skipped):
                message = "Cart preflight changed or failed, so no part of the proposal was written."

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


def _decimal_values_equal(current: Any, expected: Any) -> bool:
    if current is None or expected is None:
        return current is None and expected is None
    try:
        current_decimal = Decimal(str(current))
        expected_decimal = Decimal(str(expected))
    except (InvalidOperation, ValueError):
        return False
    return current_decimal == expected_decimal
