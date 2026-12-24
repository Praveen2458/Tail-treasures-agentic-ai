import logging
import re
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Sequence, TypedDict

from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from langgraph.graph import END, START, StateGraph

from app.backend_client import BackendClient
from app.config import Settings
from app.errors import BackendClientError
from app.llm.base import LLMMessage, LLMProvider
from app.policies.actions import OperationPreview
from app.policies.seller_actions import validate_seller_action_batch
from app.policies.validation import PolicyViolationError, truncate_untrusted_text
from app.schemas.auth import CurrentUser
from app.schemas.products import SellerProductFilter, SellerProductSummary
from app.schemas.seller import SellerIntentType, SellerInterpretation, SellerReadFocus, SellerWriteSpec
from app.schemas.storage import ChatMessageRecord, OperationItemInput, ThreadRecord
from app.seller_advice import build_price_sanity_advice, format_inventory_response
from app.seller_interpreter import SellerRequestInterpreter, is_safe_seller_general_chat
from app.seller_preview import PreparedSellerOperation, prepare_seller_operation
from app.tools.seller_orders import (
    SellerOrderAccessError,
    SellerOrderInputError,
    SellerOrderReadTools,
    SellerOrderSummary,
    allowed_next_order_statuses,
)
from app.tools.seller_products import SellerProductAccessError, SellerProductReadTools

logger = logging.getLogger(__name__)


class SellerGraphState(TypedDict, total=False):
    user_message: str
    conversation: List[Dict[str, str]]
    interpretation: Dict[str, Any]
    outcome: str
    assistant_text: str
    clarification_question: Optional[str]
    options: Optional[List[Dict[str, str]]]
    refusal_reason: Optional[str]
    preview: Optional[Dict[str, Any]]
    operation_action: Optional[Dict[str, Any]]
    operation_items: List[Dict[str, Any]]
    operation_type: Optional[str]


@dataclass
class SellerWorkflowResult:
    outcome: str
    assistant_text: str
    clarification_question: Optional[str] = None
    options: Optional[List[Dict[str, str]]] = None
    prepared_operation: Optional[PreparedSellerOperation] = None


class SellerCopilotWorkflow:
    """Checkpointed seller turn workflow.

    The bearer token is captured only in request-scoped node closures. It is never
    placed in graph state, checkpoints, operation records, or conversation storage.
    """

    def __init__(
        self,
        *,
        backend_client: BackendClient,
        llm_provider: LLMProvider,
        settings: Settings,
        checkpointer: Optional[AsyncSqliteSaver] = None,
    ) -> None:
        self._read_tools = SellerProductReadTools(backend_client)
        self._seller_order_tools = SellerOrderReadTools(backend_client)
        self._interpreter = SellerRequestInterpreter(llm_provider)
        self._settings = settings
        self._checkpointer = checkpointer

    async def run(
        self,
        *,
        token: str,
        user: CurrentUser,
        thread: ThreadRecord,
        user_message: ChatMessageRecord,
        history: Sequence[ChatMessageRecord],
    ) -> SellerWorkflowResult:
        conversation = self._conversation_history(history)
        initial_state: SellerGraphState = {
            "user_message": user_message.content,
            "conversation": conversation,
            "operation_items": [],
        }
        graph = self._build_graph(token=token, user=user)
        config = {
            "configurable": {
                "thread_id": f"seller-{thread.id}-{user_message.id}",
            }
        }
        try:
            if self._checkpointer is not None:
                state = await graph.ainvoke(initial_state, config)
            else:
                state = await graph.ainvoke(initial_state)
        except BackendClientError as exc:
            logger.warning("Backend failure during seller workflow", exc_info=True)
            return SellerWorkflowResult(
                outcome="error",
                assistant_text=exc.message,
            )
        except Exception:
            logger.exception("Unexpected seller workflow failure")
            return SellerWorkflowResult(
                outcome="error",
                assistant_text="I could not safely process that seller catalog request. Please try again.",
            )

        return self._result_from_state(state)

    def _build_graph(self, *, token: str, user: CurrentUser):
        async def interpret_node(state: SellerGraphState) -> Dict[str, Any]:
            interpretation = await self._interpreter.interpret(
                state["user_message"],
                conversation=state.get("conversation", []),
            )
            return {
                "interpretation": interpretation.model_dump(mode="json"),
                "outcome": "",
                "assistant_text": "",
                "clarification_question": None,
                "refusal_reason": None,
                "preview": None,
                "operation_action": None,
                "operation_items": [],
                "operation_type": None,
            }

        async def read_node(state: SellerGraphState) -> Dict[str, Any]:
            interpretation = SellerInterpretation.model_validate(state["interpretation"])
            scan = await self._read_tools.list_seller_products(
                token,
                user,
                interpretation.read_filter,
                scan_cap=self._settings.max_scan_results,
            )
            text = format_inventory_response(
                scan.products,
                focus=interpretation.read_focus,
                scanned_count=scan.scanned_count,
                truncated=scan.truncated,
                scan_cap=scan.scan_cap,
                read_filter=interpretation.read_filter,
            )
            return {"outcome": "assistant", "assistant_text": text}

        async def advice_node(state: SellerGraphState) -> Dict[str, Any]:
            interpretation = SellerInterpretation.model_validate(state["interpretation"])
            text = await build_price_sanity_advice(
                self._read_tools,
                token=token,
                user=user,
                filters=interpretation.read_filter,
                scan_cap=self._settings.max_scan_results,
            )
            return {"outcome": "assistant", "assistant_text": text}

        async def prepare_write_node(state: SellerGraphState) -> Dict[str, Any]:
            interpretation = SellerInterpretation.model_validate(state["interpretation"])
            if interpretation.kind == SellerIntentType.UPDATE_PRODUCTS:
                return await self._prepare_update(token=token, user=user, interpretation=interpretation)
            if interpretation.kind == SellerIntentType.CREATE_PRODUCT:
                return self._prepare_create(user=user, interpretation=interpretation)
            return {
                "outcome": "error",
                "assistant_text": "I could not determine a safe seller catalog operation.",
            }

        async def read_orders_node(state: SellerGraphState) -> Dict[str, Any]:
            interpretation = SellerInterpretation.model_validate(state["interpretation"])
            return await self._read_orders(token=token, user=user, interpretation=interpretation)

        async def update_order_node(state: SellerGraphState) -> Dict[str, Any]:
            interpretation = SellerInterpretation.model_validate(state["interpretation"])
            return await self._prepare_order_status_update(token=token, user=user, interpretation=interpretation)

        def route_interpretation(state: SellerGraphState) -> str:
            interpretation = SellerInterpretation.model_validate(state["interpretation"])
            if interpretation.kind == SellerIntentType.READ_INVENTORY:
                return "read_inventory"
            if interpretation.kind == SellerIntentType.READ_ORDERS:
                return "read_orders"
            if interpretation.kind == SellerIntentType.UPDATE_ORDER_STATUS:
                return "update_order"
            if interpretation.kind == SellerIntentType.PRICE_ADVICE:
                return "price_advice"
            if interpretation.kind in {SellerIntentType.UPDATE_PRODUCTS, SellerIntentType.CREATE_PRODUCT}:
                return "prepare_write"
            return "finish"

        async def finish_node(state: SellerGraphState) -> Dict[str, Any]:
            interpretation = SellerInterpretation.model_validate(state["interpretation"])
            if interpretation.kind == SellerIntentType.CLARIFICATION:
                question = interpretation.clarification_question or "Please clarify the exact seller catalog request."
                return {
                    "outcome": "clarification",
                    "assistant_text": question,
                    "clarification_question": question,
                }
            if interpretation.kind == SellerIntentType.UNSUPPORTED:
                reason = interpretation.refusal_reason or "That seller catalog operation is not supported."
                return {"outcome": "unsupported", "assistant_text": reason, "refusal_reason": reason}
            user_message = state.get("user_message", "")
            if not is_safe_seller_general_chat(user_message):
                lookup_result = await self._try_catalog_lookup(token=token, user=user, query=user_message)
                if lookup_result is not None:
                    return lookup_result
            return {"outcome": "general", "assistant_text": ""}

        builder = StateGraph(SellerGraphState)
        builder.add_node("interpret", interpret_node)
        builder.add_node("read_inventory", read_node)
        builder.add_node("read_orders", read_orders_node)
        builder.add_node("update_order", update_order_node)
        builder.add_node("price_advice", advice_node)
        builder.add_node("prepare_write", prepare_write_node)
        builder.add_node("finish", finish_node)
        builder.add_edge(START, "interpret")
        builder.add_conditional_edges(
            "interpret",
            route_interpretation,
            {
                "read_inventory": "read_inventory",
                "read_orders": "read_orders",
                "update_order": "update_order",
                "price_advice": "price_advice",
                "prepare_write": "prepare_write",
                "finish": "finish",
            },
        )
        builder.add_edge("read_inventory", END)
        builder.add_edge("read_orders", END)
        builder.add_edge("update_order", END)
        builder.add_edge("price_advice", END)
        builder.add_edge("prepare_write", END)
        builder.add_edge("finish", END)
        return builder.compile(checkpointer=self._checkpointer)

    async def _read_orders(
        self,
        *,
        token: str,
        user: CurrentUser,
        interpretation: SellerInterpretation,
    ) -> Dict[str, Any]:
        try:
            if interpretation.order_ref:
                order = await self._seller_order_tools.find_seller_order_by_ref(
                    token,
                    user,
                    interpretation.order_ref,
                )
                if order is None:
                    return {
                        "outcome": "assistant",
                        "assistant_text": f"I could not find order {interpretation.order_ref} containing your products.",
                    }
                return {"outcome": "assistant", "assistant_text": _format_seller_order_detail(order)}

            snapshot = await self._seller_order_tools.list_seller_orders(
                token,
                user,
                limit=50,
                status=interpretation.order_status_filter,
            )
        except (SellerOrderAccessError, SellerOrderInputError) as exc:
            return {"outcome": "unsupported", "assistant_text": str(exc), "refusal_reason": str(exc)}

        if not snapshot.orders:
            label = f" {interpretation.order_status_filter}" if interpretation.order_status_filter else ""
            return {
                "outcome": "assistant",
                "assistant_text": f"You have no{label} orders containing your products right now.",
            }
        lines = [f"Your seller orders ({len(snapshot.orders)} of {snapshot.total_orders}):"]
        for order in snapshot.orders[:20]:
            ref = order.order_number or order.id[-8:]
            items_summary = ", ".join(f"{it.name.content} (x{it.quantity})" for it in order.items[:3])
            if len(order.items) > 3:
                items_summary += f" +{len(order.items) - 3} more"
            date_part = f" on {order.created_at[:10]}" if order.created_at else ""
            lines.append(
                f"- {ref}: {order.status} (payment: {order.payment_status or 'unknown'}) — {items_summary}{date_part}"
            )
        active = [o for o in snapshot.orders if o.is_active]
        if active:
            lines.append("\nTip: Say 'i want to update the order status' to pick an active order with buttons.")
        return {"outcome": "assistant", "assistant_text": "\n".join(lines)}

    async def _prepare_order_status_update(
        self,
        *,
        token: str,
        user: CurrentUser,
        interpretation: SellerInterpretation,
    ) -> Dict[str, Any]:
        try:
            # Step 1: No order selected yet -> list active (non-completed) orders as clickable buttons!
            if not interpretation.order_ref:
                snapshot = await self._seller_order_tools.list_seller_orders(
                    token,
                    user,
                    limit=50,
                    active_only=True,
                )
                if not snapshot.orders:
                    msg = "You have no active (non-completed) orders to update right now."
                    return {"outcome": "assistant", "assistant_text": msg}
                desired = interpretation.target_order_status
                options = []
                for order in snapshot.orders[:15]:
                    ref = order.order_number or order.id[-8:]
                    short_ref = f"#{ref.split('-')[-1]}" if ref.startswith("ORD-") and "-" in ref else ref[-10:]
                    label = f"{short_ref} · {order.status} ({order.item_count} item{'s' if order.item_count != 1 else ''})"
                    value = (
                        f"set order {order.id} status to {desired}"
                        if desired
                        else f"select order {order.id}"
                    )
                    options.append({"label": label, "value": value, "variant": "secondary"})
                question = (
                    f"Which active order would you like to mark as **{desired}**? Click an order below:"
                    if desired
                    else "Which order would you like to update? Click one of your active orders below:"
                )
                return {
                    "outcome": "clarification",
                    "assistant_text": question,
                    "clarification_question": question,
                    "options": options,
                }

            # Look up the chosen order inside seller scope.
            order = await self._seller_order_tools.find_seller_order_by_ref(
                token,
                user,
                interpretation.order_ref,
            )
            if order is None:
                return {
                    "outcome": "assistant",
                    "assistant_text": f"I could not find order {interpretation.order_ref} containing your products.",
                }
            ref = order.order_number or order.id[-8:]
            if not order.is_active:
                return {
                    "outcome": "assistant",
                    "assistant_text": f"Order {ref} is already **{order.status}** and cannot be updated further.",
                }

            next_statuses = allowed_next_order_statuses(order.status)
            # Step 2: Order selected, no new status yet -> show clickable status buttons!
            if not interpretation.target_order_status:
                items_txt = ", ".join(f"{it.name.content} (x{it.quantity})" for it in order.items[:3])
                options = [
                    {
                        "label": "Cancel order" if st == "cancelled" else st.capitalize(),
                        "value": f"set order {order.id} status to {st}",
                        "variant": "danger" if st == "cancelled" else "primary",
                    }
                    for st in next_statuses
                ]
                question = (
                    f"Order **{ref}** ({items_txt}) is currently **{order.status}**. "
                    "Click the new status below:"
                )
                return {
                    "outcome": "clarification",
                    "assistant_text": question,
                    "clarification_question": question,
                    "options": options,
                }

            # Step 3: Both order and target status chosen -> validate and emit approval preview!
            new_status = interpretation.target_order_status
            if new_status == order.status:
                return {
                    "outcome": "assistant",
                    "assistant_text": f"Order {ref} is already **{order.status}**.",
                }
            if new_status not in next_statuses:
                options = [
                    {
                        "label": "Cancel order" if st == "cancelled" else st.capitalize(),
                        "value": f"set order {order.id} status to {st}",
                        "variant": "danger" if st == "cancelled" else "primary",
                    }
                    for st in next_statuses
                ]
                question = (
                    f"Cannot move order **{ref}** from **{order.status}** to **{new_status}**. "
                    "Choose one of the valid next statuses below:"
                )
                return {
                    "outcome": "clarification",
                    "assistant_text": question,
                    "clarification_question": question,
                    "options": options,
                }

            action = {"type": "set_order_status", "order_id": order.id, "status": new_status}
            before = {"status": order.status, "order_number": order.order_number}
            warnings = []
            if new_status == "cancelled":
                warnings.append("Cancelling this order will restore product stock (and refund if already paid).")
            elif new_status == "delivered":
                warnings.append("Marking as delivered marks payment as paid and records seller revenue.")
            preview = OperationPreview(
                summary=f"Update order {ref} status from {order.status} to {new_status}.",
                changes=[
                    {
                        "target_id": order.id,
                        "target_name": ref,
                        "field": "order_status",
                        "old_value": order.status,
                        "new_value": new_status,
                        "warning": warnings[0] if warnings else None,
                    }
                ],
                warnings=warnings,
                metadata={
                    "action_count": 1,
                    "order_count": 1,
                    "validation": "seller_order_policy_v1",
                    "execution": "exact_previewed_values_only",
                },
            )
            item = OperationItemInput(
                target_id=order.id,
                action=action,
                before=before,
            )
            assistant_text = (
                f"I prepared a preview to update order **{ref}** from **{order.status}** to **{new_status}**. "
                "Click **Approve** below to apply it."
            )
            return {
                "outcome": "approval_ready",
                "assistant_text": assistant_text,
                "preview": preview.model_dump(mode="json"),
                "operation_action": {"schema_version": 1, "actions": [action]},
                "operation_items": [item.model_dump(mode="json")],
                "operation_type": "seller_order_update",
            }
        except (SellerOrderAccessError, SellerOrderInputError) as exc:
            return {"outcome": "unsupported", "assistant_text": str(exc), "refusal_reason": str(exc)}

    async def _prepare_update(
        self,
        *,
        token: str,
        user: CurrentUser,
        interpretation: SellerInterpretation,
    ) -> Dict[str, Any]:
        spec = interpretation.write
        if spec is None:
            return {
                "outcome": "clarification",
                "assistant_text": "Tell me the exact products, field, and value to change.",
                "clarification_question": "Tell me the exact products, field, and value to change.",
            }

        try:
            scan = await self._read_tools.list_seller_products(
                token,
                user,
                spec.selector.to_product_filter(),
                scan_cap=self._settings.max_scan_results,
            )
        except SellerProductAccessError as exc:
            return {"outcome": "unsupported", "assistant_text": str(exc), "refusal_reason": str(exc)}

        if scan.truncated:
            question = (
                "That selection may exceed the safe catalog scan cap. Narrow the product selection by name, category, pet type, or price before I create a write preview."
            )
            return {"outcome": "clarification", "assistant_text": question, "clarification_question": question}

        products = self._select_products(scan.products, spec)
        if not products:
            text = "I could not find any products in your seller catalog matching that selection. No preview was created."
            return {"outcome": "assistant", "assistant_text": text}
        if len(products) > self._settings.max_batch_size:
            question = (
                f"That selection matches {len(products)} products, above the safe batch limit of {self._settings.max_batch_size}. "
                "Please narrow it before I create a preview."
            )
            return {"outcome": "clarification", "assistant_text": question, "clarification_question": question}

        actions = [self._action_payload_for_product(spec, product.id) for product in products]
        try:
            validation = validate_seller_action_batch(
                user=user,
                actions=actions,
                products=scan.products,
                max_batch_size=self._settings.max_batch_size,
            )
        except PolicyViolationError as exc:
            text = "I cannot create that catalog preview: " + "; ".join(exc.reasons)
            return {"outcome": "unsupported", "assistant_text": text, "refusal_reason": text}

        if validation.requires_clarification:
            question = self._first_issue_message(validation.evaluations, "clarification_issues") or (
                "The selected catalog edit needs clarification before preview."
            )
            return {"outcome": "clarification", "assistant_text": question, "clarification_question": question}
        if validation.has_blocked_items:
            text = "I cannot safely create that preview. " + (
                self._first_issue_message(validation.evaluations, "blocking_issues")
                or "At least one selected action is blocked."
            )
            return {"outcome": "unsupported", "assistant_text": text, "refusal_reason": text}

        prepared = prepare_seller_operation(validation, products=scan.products)
        return self._approval_ready_result(prepared, products)

    def _prepare_create(self, *, user: CurrentUser, interpretation: SellerInterpretation) -> Dict[str, Any]:
        draft = interpretation.create
        if draft is None:
            question = "Tell me the product name, description, category, pet type, price, and stock."
            return {"outcome": "clarification", "assistant_text": question, "clarification_question": question}
        missing = draft.missing_required_fields()
        if missing:
            question = "I can draft that product, but I still need: " + ", ".join(missing) + "."
            return {"outcome": "clarification", "assistant_text": question, "clarification_question": question}

        action = {
            "type": "create_product",
            "name": draft.name,
            "description": draft.description,
            "category": draft.category,
            "petType": draft.pet_type,
            "price": str(draft.price),
            "stock": draft.stock,
        }
        try:
            validation = validate_seller_action_batch(
                user=user,
                actions=[action],
                products=[],
                max_batch_size=self._settings.max_batch_size,
            )
        except PolicyViolationError as exc:
            text = "I cannot create that product preview: " + "; ".join(exc.reasons)
            return {"outcome": "unsupported", "assistant_text": text, "refusal_reason": text}
        if not validation.has_previewable_actions or validation.has_blocked_items or validation.requires_clarification:
            text = "I cannot safely create that product preview."
            return {"outcome": "unsupported", "assistant_text": text, "refusal_reason": text}

        prepared = prepare_seller_operation(validation, products=[])
        return self._approval_ready_result(prepared, [])

    @staticmethod
    def _approval_ready_result(
        prepared: PreparedSellerOperation,
        products: Sequence[SellerProductSummary],
    ) -> Dict[str, Any]:
        product_count = prepared.preview.metadata.get("product_count", 0)
        create_count = prepared.preview.metadata.get("create_count", 0)
        if create_count:
            assistant_text = (
                "I prepared the product listing preview below. Review every field carefully; nothing will be created unless you approve it."
            )
        elif any(c.field == "disable_sale" for c in prepared.preview.changes):
            assistant_text = (
                f"I prepared a preview to remove {product_count} product(s) from sale and restore the original base price. "
                "Review it carefully; nothing will be changed unless you approve it."
            )
        elif any(c.field == "enable_sale" for c in prepared.preview.changes):
            assistant_text = (
                f"I prepared a preview to put {product_count} product(s) on sale. "
                "Review the base and sale prices carefully; nothing will be changed unless you approve it."
            )
        else:
            assistant_text = (
                f"I prepared an exact before/after preview for {len(prepared.items)} change(s) across {product_count} product(s). "
                "Review it carefully; nothing will be written unless you approve it."
            )
        return {
            "outcome": "approval_ready",
            "assistant_text": assistant_text,
            "preview": prepared.preview.model_dump(mode="json"),
            "operation_action": prepared.action_payload,
            "operation_items": [item.model_dump(mode="json") for item in prepared.items],
            "operation_type": prepared.operation_type,
        }

    async def _try_catalog_lookup(
        self,
        *,
        token: str,
        user: CurrentUser,
        query: str,
    ) -> Optional[Dict[str, Any]]:
        """Check the seller's real DB catalog before ever allowing freeform LLM fallback."""
        cleaned = " ".join(query.strip().split())
        if len(cleaned) < 2:
            return None
        try:
            scan = await self._read_tools.list_seller_products(
                token,
                user,
                SellerProductFilter(),
                scan_cap=self._settings.max_scan_results,
            )
        except SellerProductAccessError:
            return None

        needle = cleaned.casefold()
        exact = [p for p in scan.products if p.name.content.casefold() == needle]
        if exact:
            return {
                "outcome": "assistant",
                "assistant_text": format_inventory_response(
                    exact,
                    focus=SellerReadFocus.ALL,
                    scanned_count=scan.scanned_count,
                    truncated=scan.truncated,
                    scan_cap=scan.scan_cap,
                ),
            }

        substring = [p for p in scan.products if needle in p.name.content.casefold()]
        if substring:
            return {
                "outcome": "assistant",
                "assistant_text": format_inventory_response(
                    substring,
                    focus=SellerReadFocus.ALL,
                    scanned_count=scan.scanned_count,
                    truncated=scan.truncated,
                    scan_cap=scan.scan_cap,
                ),
            }

        stopwords = {
            "the", "and", "for", "with", "that", "this", "have", "dont", "don", "even",
            "products", "product", "items", "item", "catalog", "inventory", "seller",
            "about", "what", "which", "where", "there", "please", "want", "need", "can",
            "you", "your", "are", "is", "in", "on", "of", "to", "my", "me", "do",
        }
        query_tokens = [
            tok
            for tok in re.findall(r"[a-z0-9]+", needle)
            if len(tok) >= 3 and tok not in stopwords
        ]
        if query_tokens:
            token_matches = []
            for product in scan.products:
                name_tokens = set(re.findall(r"[a-z0-9]+", product.name.content.casefold()))
                overlap = sum(1 for tok in query_tokens if tok in name_tokens)
                if overlap >= 2 or (len(query_tokens) == 1 and overlap == 1):
                    token_matches.append((overlap, product))
            if token_matches:
                best = max(score for score, _ in token_matches)
                matched = [p for score, p in token_matches if score == best]
                return {
                    "outcome": "assistant",
                    "assistant_text": format_inventory_response(
                        matched,
                        focus=SellerReadFocus.ALL,
                        scanned_count=scan.scanned_count,
                        truncated=scan.truncated,
                        scan_cap=scan.scan_cap,
                    ),
                }

        catalog_hint = re.search(
            r"\b(product|products|item|items|listing|listings|stock|restock|price|prices|catalog|inventory|approve|reject|confirm|brush|food|meal|kibble|treats?|biscuits?|hay|pellets?|seeds?|pouch(?:es)?|gravy|toys?|wand|scratcher|scratching|chews?|rope|shampoo|grooming|comb|clippers?|wipes?|spray|collar|leash|harness|bed|matt?ress|bowl|feeder|rack|litter|crate|cage|carrier|blanket|training|agility|hurdle|puzzle|clicker|health|supplements?|vitamins?|oil|kit|set|accessories)\b",
            needle,
        )
        if catalog_hint:
            text = (
                f"I checked your seller catalog ({len(scan.products)} product(s)) and found no matching products for \"{cleaned}\". "
                "Try asking 'list all my products' or give the exact product name."
            )
            return {"outcome": "assistant", "assistant_text": text}
        return None

    @staticmethod
    def _select_products(
        products: Sequence[SellerProductSummary],
        spec: SellerWriteSpec,
    ) -> List[SellerProductSummary]:
        matched = list(products)
        if spec.selector.product_ids:
            wanted = set(spec.selector.product_ids)
            matched = [product for product in matched if product.id.lower() in wanted]
        if spec.selector.search:
            search = spec.selector.search.casefold()
            exact = [
                product
                for product in matched
                if product.name.content.casefold() == search
            ]
            if exact:
                matched = exact
            else:
                substring = [
                    product
                    for product in matched
                    if search in product.name.content.casefold()
                ]
                if substring:
                    matched = substring
                else:
                    tokens = [tok for tok in re.findall(r"[a-z0-9]+", search) if len(tok) >= 2]
                    if len(tokens) >= 2:
                        matched = [
                            product
                            for product in matched
                            if all(tok in product.name.content.casefold() for tok in tokens)
                        ]
                    else:
                        matched = []
        return matched

    @staticmethod
    def _action_payload_for_product(spec: SellerWriteSpec, product_id: str) -> Dict[str, Any]:
        action_type = spec.action_type
        value = spec.value
        payload: Dict[str, Any] = {"type": action_type, "product_id": product_id}
        if action_type == "set_stock":
            payload["quantity"] = int(value)
        elif action_type == "adjust_stock":
            payload["delta"] = int(value)
        elif action_type in {"set_base_price", "set_sale_price"}:
            payload["price"] = str(value)
        elif action_type == "enable_sale":
            payload["sale_price"] = str(value)
        elif action_type == "disable_sale":
            pass
        elif action_type in {"adjust_base_price_amount", "adjust_sale_price_amount"}:
            payload["amount"] = str(value)
        else:
            payload["percent"] = str(value)
        return payload

    @staticmethod
    def _first_issue_message(evaluations, field_name: str) -> Optional[str]:
        for evaluation in evaluations:
            issues = getattr(evaluation, field_name)
            if issues:
                return issues[0].message
        return None

    @staticmethod
    def _conversation_history(history: Sequence[ChatMessageRecord]) -> List[Dict[str, str]]:
        conversation: List[Dict[str, str]] = []
        for record in list(history[:-1])[-20:]:
            if record.author not in {"user", "assistant"}:
                continue
            content, _ = truncate_untrusted_text(record.content, max_length=1000)
            if content:
                conversation.append({"role": record.author, "content": content})
        return conversation

    @staticmethod
    def _result_from_state(state: SellerGraphState) -> SellerWorkflowResult:
        prepared = None
        if state.get("operation_action") and state.get("preview"):
            prepared = PreparedSellerOperation(
                preview=OperationPreview.model_validate(state["preview"]),
                action_payload=state["operation_action"],
                items=[OperationItemInput.model_validate(item) for item in state.get("operation_items", [])],
                operation_type=state.get("operation_type") or "seller_bulk_update",
            )
        return SellerWorkflowResult(
            outcome=state.get("outcome") or "error",
            assistant_text=state.get("assistant_text") or "I could not safely process that seller request.",
            clarification_question=state.get("clarification_question"),
            options=state.get("options"),
            prepared_operation=prepared,
        )


def _format_seller_order_detail(order: SellerOrderSummary) -> str:
    ref = order.order_number or order.id[-8:]
    lines = [
        f"Order {ref}: **{order.status}** (payment: {order.payment_status or 'unknown'})",
    ]
    if order.created_at:
        lines.append(f"Date: {order.created_at[:10]}")
    for item in order.items:
        price = f"₹{item.unit_price}" if item.unit_price is not None else "price unknown"
        lines.append(f"- {item.name.content} × {item.quantity} ({price})")
    if order.is_active:
        lines.append(f"Say 'update order {ref}' to change its status.")
    return "\n".join(lines)
