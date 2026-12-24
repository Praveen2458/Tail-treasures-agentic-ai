import logging
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Sequence, TypedDict

from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from langgraph.graph import END, START, StateGraph

from app.backend_client import BackendClient
from app.config import Settings
from app.errors import BackendClientError
from app.llm.base import LLMProvider
from app.policies.actions import OperationPreview
from app.policies.validation import round_money, truncate_untrusted_text
from app.schemas.auth import CurrentUser
from app.schemas.products import SellerProductFilter, SellerProductSummary
from app.schemas.shopping import ShoppingIntentType, ShoppingInterpretation, IngredientSafetyStatus
from app.schemas.storage import ChatMessageRecord, OperationItemInput, ThreadRecord
from app.shopping_interpreter import ShoppingRequestInterpreter
from app.shopping_preview import PreparedShoppingOperation, build_shopping_cart_proposal, format_cart_snapshot, prepare_shopping_operation
from app.shopping_selection import filter_purchasable_products, resolve_explicit_product, select_products_for_constraints
from app.tools.customer_cart import CustomerCartReadTools
from app.tools.customer_orders import CustomerOrderInputError, CustomerOrderReadTools
from app.tools.customer_products import CustomerProductReadTools

logger = logging.getLogger(__name__)


class ShoppingGraphState(TypedDict, total=False):
    user_message: str
    conversation: List[Dict[str, str]]
    interpretation: Dict[str, Any]
    outcome: str
    assistant_text: str
    clarification_question: Optional[str]
    refusal_reason: Optional[str]
    preview: Optional[Dict[str, Any]]
    operation_action: Optional[Dict[str, Any]]
    operation_items: List[Dict[str, Any]]
    operation_type: Optional[str]


@dataclass
class ShoppingWorkflowResult:
    outcome: str
    assistant_text: str
    clarification_question: Optional[str] = None
    prepared_operation: Optional[PreparedShoppingOperation] = None


class ShoppingConciergeWorkflow:
    """Checkpointed customer shopping workflow with no seller tools registered."""

    def __init__(
        self,
        *,
        backend_client: BackendClient,
        llm_provider: LLMProvider,
        settings: Settings,
        checkpointer: Optional[AsyncSqliteSaver] = None,
    ) -> None:
        self._product_tools = CustomerProductReadTools(backend_client)
        self._cart_tools = CustomerCartReadTools(backend_client)
        self._order_tools = CustomerOrderReadTools(backend_client)
        self._interpreter = ShoppingRequestInterpreter(llm_provider)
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
    ) -> ShoppingWorkflowResult:
        initial_state: ShoppingGraphState = {
            "user_message": user_message.content,
            "conversation": self._conversation_history(history),
            "operation_items": [],
        }
        graph = self._build_graph(token=token, user=user)
        config = {"configurable": {"thread_id": f"shopping-{thread.id}-{user_message.id}"}}
        try:
            if self._checkpointer is not None:
                state = await graph.ainvoke(initial_state, config)
            else:
                state = await graph.ainvoke(initial_state)
        except BackendClientError as exc:
            logger.warning("Backend failure during shopping workflow", exc_info=True)
            return ShoppingWorkflowResult(outcome="error", assistant_text=exc.message)
        except Exception:
            logger.exception("Unexpected shopping workflow failure")
            return ShoppingWorkflowResult(
                outcome="error",
                assistant_text="I could not safely process that shopping request. Please try again.",
            )
        return self._result_from_state(state)

    def _build_graph(self, *, token: str, user: CurrentUser):
        async def interpret_node(state: ShoppingGraphState) -> Dict[str, Any]:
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

        async def product_search_node(state: ShoppingGraphState) -> Dict[str, Any]:
            interpretation = ShoppingInterpretation.model_validate(state["interpretation"])
            scan = await self._product_tools.list_catalog_products(
                token,
                user,
                self._catalog_filter(interpretation, for_proposal=False),
                scan_cap=self._settings.max_scan_results,
            )
            text = self._format_product_search(
                scan.products,
                interpretation,
                truncated=scan.truncated,
                scan_cap=scan.scan_cap,
            )
            return {"outcome": "assistant", "assistant_text": text}

        async def view_cart_node(state: ShoppingGraphState) -> Dict[str, Any]:
            cart = await self._cart_tools.get_cart(token, user)
            return {"outcome": "assistant", "assistant_text": format_cart_snapshot(cart)}

        async def view_orders_node(state: ShoppingGraphState) -> Dict[str, Any]:
            interpretation = ShoppingInterpretation.model_validate(state["interpretation"])
            if interpretation.order_id:
                try:
                    order = await self._order_tools.get_my_order_details(
                        token,
                        user,
                        interpretation.order_id,
                    )
                except CustomerOrderInputError as exc:
                    return {"outcome": "assistant", "assistant_text": str(exc)}
                if order is None:
                    return {
                        "outcome": "assistant",
                        "assistant_text": "I could not find that order on your account.",
                    }
                return {"outcome": "assistant", "assistant_text": _format_order_summary(order)}

            if interpretation.order_number:
                snapshot = await self._order_tools.list_my_orders(
                    token,
                    user,
                    limit=20,
                    status=None,
                )
                target = interpretation.order_number.upper()
                match = next(
                    (o for o in snapshot.orders if (o.order_number or "").upper() == target),
                    None,
                )
                if match is None:
                    return {
                        "outcome": "assistant",
                        "assistant_text": f"I could not find order {interpretation.order_number} in your account.",
                    }
                return {"outcome": "assistant", "assistant_text": _format_order_summary(match)}
            snapshot = await self._order_tools.list_my_orders(
                token,
                user,
                limit=20,
                status=interpretation.order_status,
            )
            return {
                "outcome": "assistant",
                "assistant_text": _format_order_list(snapshot, status_filter=interpretation.order_status),
            }

        async def prepare_proposal_node(state: ShoppingGraphState) -> Dict[str, Any]:
            interpretation = ShoppingInterpretation.model_validate(state["interpretation"])
            return await self._prepare_cart_proposal(token=token, user=user, interpretation=interpretation)

        def route_interpretation(state: ShoppingGraphState) -> str:
            interpretation = ShoppingInterpretation.model_validate(state["interpretation"])
            if interpretation.kind == ShoppingIntentType.PRODUCT_SEARCH:
                return "product_search"
            if interpretation.kind == ShoppingIntentType.VIEW_CART:
                return "view_cart"
            if interpretation.kind == ShoppingIntentType.VIEW_ORDERS:
                return "view_orders"
            if interpretation.kind == ShoppingIntentType.CART_PROPOSAL:
                return "prepare_proposal"
            return "finish"

        async def finish_node(state: ShoppingGraphState) -> Dict[str, Any]:
            interpretation = ShoppingInterpretation.model_validate(state["interpretation"])
            if interpretation.kind == ShoppingIntentType.CLARIFICATION:
                question = interpretation.clarification_question or "Please clarify the shopping request."
                return {
                    "outcome": "clarification",
                    "assistant_text": question,
                    "clarification_question": question,
                }
            if interpretation.kind == ShoppingIntentType.UNSUPPORTED:
                reason = interpretation.refusal_reason or "That shopping operation is not supported."
                return {"outcome": "unsupported", "assistant_text": reason, "refusal_reason": reason}
            return {"outcome": "general", "assistant_text": ""}

        builder = StateGraph(ShoppingGraphState)
        builder.add_node("interpret", interpret_node)
        builder.add_node("product_search", product_search_node)
        builder.add_node("view_cart", view_cart_node)
        builder.add_node("view_orders", view_orders_node)
        builder.add_node("prepare_proposal", prepare_proposal_node)
        builder.add_node("finish", finish_node)
        builder.add_edge(START, "interpret")
        builder.add_conditional_edges(
            "interpret",
            route_interpretation,
            {
                "product_search": "product_search",
                "view_cart": "view_cart",
                "view_orders": "view_orders",
                "prepare_proposal": "prepare_proposal",
                "finish": "finish",
            },
        )
        builder.add_edge("product_search", END)
        builder.add_edge("view_cart", END)
        builder.add_edge("view_orders", END)
        builder.add_edge("prepare_proposal", END)
        builder.add_edge("finish", END)
        return builder.compile(checkpointer=self._checkpointer)

    async def _prepare_cart_proposal(
        self,
        *,
        token: str,
        user: CurrentUser,
        interpretation: ShoppingInterpretation,
    ) -> Dict[str, Any]:
        constraints = interpretation.constraints
        scan = await self._product_tools.list_catalog_products(
            token,
            user,
            self._catalog_filter(interpretation, for_proposal=True),
            scan_cap=self._settings.max_scan_results,
        )
        # Resilient fallback: if a category-based proposal included extra conversational words
        # or typos in `search` that matched 0 products, retry using only strict structured
        # filters (pet type, categories, allergens, stock, valid price, and budget).
        if (
            not scan.products
            and constraints.categories
            and constraints.search
            and not constraints.explicit_product_id
            and not constraints.explicit_product_search
        ):
            broadened_interpretation = interpretation.model_copy(
                update={"constraints": constraints.model_copy(update={"search": None})}
            )
            scan = await self._product_tools.list_catalog_products(
                token,
                user,
                self._catalog_filter(broadened_interpretation, for_proposal=True),
                scan_cap=self._settings.max_scan_results,
            )
            constraints = broadened_interpretation.constraints
        if scan.truncated:
            question = (
                f"The public catalog scan reached the safety cap of {scan.scan_cap} products. Please narrow the product need by pet type, category, or product name before I create a cart preview."
            )
            return {"outcome": "clarification", "assistant_text": question, "clarification_question": question}

        cart = await self._cart_tools.get_cart(token, user)
        existing_ids = [
            item.product_id
            for item in cart.items
            if item.product_id and item.quantity is not None and item.quantity > 0
        ]

        explicit = bool(constraints.explicit_product_id or constraints.explicit_product_search)
        uncertain_names: List[str] = []
        conflict_names: List[str] = []
        if explicit:
            filtered = filter_purchasable_products(scan.products, constraints)
            uncertain_names = filtered.uncertain_excluded_names
            conflict_names = filtered.allergen_excluded_names
            product, error, _ = resolve_explicit_product(scan.products, constraints)
            if product is None:
                text = (error or "I could not safely resolve that product.") + self._exclusion_suffix(
                    uncertain_names,
                    conflict_names,
                )
                return {"outcome": "assistant", "assistant_text": text}
            if (
                constraints.pet_type is not None
                and product.pet_type not in {constraints.pet_type, "all"}
            ):
                return {
                    "outcome": "assistant",
                    "assistant_text": (
                        f"{product.name.content} is labeled for {product.pet_type}, not {constraints.pet_type}, so I will not add it for that pet."
                    ),
                }
            selected = [product]
        else:
            excluded = None if constraints.quantity_is_additive else existing_ids
            selection = select_products_for_constraints(
                scan.products,
                constraints,
                excluded_product_ids=excluded,
            )
            uncertain_names = selection.uncertain_excluded_names
            conflict_names = selection.allergen_excluded_names
            if selection.failure_reason:
                text = selection.failure_reason + self._exclusion_suffix(uncertain_names, conflict_names)
                return {"outcome": "assistant", "assistant_text": text}
            selected = selection.selected

        proposal, error = build_shopping_cart_proposal(
            selected,
            constraints=constraints,
            cart=cart,
            uncertain_excluded_names=uncertain_names,
            allergen_excluded_names=conflict_names,
        )
        if proposal is None:
            return {"outcome": "assistant", "assistant_text": error or "I could not safely prepare that cart proposal."}

        prepared = prepare_shopping_operation(proposal, cart=cart)
        reasons = []
        for item in proposal.items:
            reason = item.rationale or "matches the stated shopping constraints"
            reasons.append(
                f"{item.product.name.content} — ₹{_money_text(item.expected_unit_price)} × {item.delta_quantity}; {reason}."
            )
        assistant_text = (
            "I prepared a transparent cart proposal. Nothing will be added unless you approve it.\n"
            + "\n".join(reasons)
        )
        return {
            "outcome": "approval_ready",
            "assistant_text": assistant_text,
            "preview": prepared.preview.model_dump(mode="json"),
            "operation_action": prepared.action_payload,
            "operation_items": [item.model_dump(mode="json") for item in prepared.items],
            "operation_type": prepared.operation_type,
        }

    @staticmethod
    def _catalog_filter(interpretation: ShoppingInterpretation, *, for_proposal: bool) -> SellerProductFilter:
        constraints = interpretation.constraints
        if for_proposal and (constraints.explicit_product_id or constraints.explicit_product_search):
            return SellerProductFilter(stock_state="in_stock")
        max_price = None
        if not for_proposal and constraints.budget is not None:
            max_price = constraints.budget
        return SellerProductFilter(
            search=constraints.search,
            category=constraints.categories[0] if len(constraints.categories) == 1 else None,
            pet_type=constraints.pet_type,
            stock_state="in_stock",
            max_effective_price=max_price,
        )

    def _format_product_search(
        self,
        products: Sequence[SellerProductSummary],
        interpretation: ShoppingInterpretation,
        *,
        truncated: bool,
        scan_cap: int,
    ) -> str:
        constraints = interpretation.constraints
        if constraints.categories:
            wanted = set(constraints.categories)
            products = [product for product in products if product.category in wanted]
        outcome = filter_purchasable_products(products, constraints)
        eligible = outcome.selected[:10]

        if not eligible:
            text = "I could not find any safe in-stock products matching those constraints."
        else:
            lines = [f"Matching safe in-stock products ({len(outcome.selected)} found):"]
            for product in eligible:
                status = outcome.ingredient_statuses.get(product.id, IngredientSafetyStatus.NOT_APPLICABLE)
                safety = ""
                if status == IngredientSafetyStatus.SAFE_TEXT_DERIVED:
                    safety = "; allergy check: no conflict in catalog text"
                elif status == IngredientSafetyStatus.UNKNOWN:
                    safety = "; ingredients uncertain but explicitly accepted"
                lines.append(
                    "- "
                    + product.name.content
                    + f" — ₹{_money_text(product.effective_price)} — {product.category}/{product.pet_type}; stock {product.stock}"
                    + safety
                )
            if len(outcome.selected) > len(eligible):
                lines.append(f"- … {len(outcome.selected) - len(eligible)} more matching product(s)")
            text = "\n".join(lines)

        text += self._exclusion_suffix(
            outcome.uncertain_excluded_names,
            outcome.allergen_excluded_names,
        )
        if outcome.invalid_excluded_count:
            text += f"\n{outcome.invalid_excluded_count} product(s) were excluded because stock or sale/price data was invalid."
        if truncated:
            text += f"\nCatalog scan reached the safety cap of {scan_cap}; results may be incomplete."
        return text

    @staticmethod
    def _exclusion_suffix(uncertain_names: Sequence[str], conflict_names: Sequence[str]) -> str:
        parts = []
        if uncertain_names:
            parts.append(
                "uncertain-ingredient products excluded by default: " + ", ".join(list(uncertain_names)[:4])
            )
        if conflict_names:
            parts.append(
                "known allergy conflicts excluded: " + ", ".join(list(conflict_names)[:4])
            )
        return "\n" + "\n".join(parts) if parts else ""

    @staticmethod
    def _conversation_history(history: Sequence[ChatMessageRecord]) -> List[Dict[str, str]]:
        conversation: List[Dict[str, str]] = []
        for record in list(history[:-1])[-10:]:
            if record.author not in {"user", "assistant"}:
                continue
            content, _ = truncate_untrusted_text(record.content, max_length=1000)
            if content:
                conversation.append({"role": record.author, "content": content})
        return conversation

    @staticmethod
    def _result_from_state(state: ShoppingGraphState) -> ShoppingWorkflowResult:
        prepared = None
        if state.get("operation_action") and state.get("preview"):
            prepared = PreparedShoppingOperation(
                preview=OperationPreview.model_validate(state["preview"]),
                action_payload=state["operation_action"],
                items=[OperationItemInput.model_validate(item) for item in state.get("operation_items", [])],
                operation_type=state.get("operation_type") or "cart_fill",
            )
        return ShoppingWorkflowResult(
            outcome=state.get("outcome") or "error",
            assistant_text=state.get("assistant_text") or "I could not safely process that shopping request.",
            clarification_question=state.get("clarification_question"),
            prepared_operation=prepared,
        )


def _money_text(value) -> str:
    if value is None:
        return "0.00"
    return format(round_money(value), "f")


def _format_order_summary(order) -> str:
    label = order.order_number or order.id
    lines = [
        f"Order {label} — status: {order.status}"
        + (f", payment: {order.payment_status}" if order.payment_status else "")
        + (f", total: ₹{_money_text(order.total)}" if order.total is not None else "")
        + (f" ({order.created_at[:10]})" if order.created_at else "")
    ]
    for item in order.items:
        price_text = f" — ₹{_money_text(item.unit_price)}" if item.unit_price is not None else ""
        lines.append(f"- {item.name.content} × {item.quantity}{price_text}")
    lines.append("Note: I can read order status only and cannot cancel, modify, or place orders.")
    return "\n".join(lines)


def _format_order_list(snapshot, *, status_filter: Optional[str] = None) -> str:
    if not snapshot.orders:
        suffix = f" with status '{status_filter}'" if status_filter else ""
        return f"You have no orders{suffix}."
    heading = f"Your orders ({len(snapshot.orders)} of {snapshot.total_orders}"
    if status_filter:
        heading += f", status: {status_filter}"
    heading += "):"
    lines = [heading]
    for order in snapshot.orders:
        label = order.order_number or order.id
        summary = f"- {label}: {order.status}"
        if order.payment_status:
            summary += f" (payment: {order.payment_status})"
        if order.total is not None:
            summary += f" — ₹{_money_text(order.total)}"
        summary += f", {order.item_count} item(s)"
        if order.created_at:
            summary += f" on {order.created_at[:10]}"
        lines.append(summary)
    lines.append("Note: I can read order status only and cannot cancel, modify, or place orders.")
    return "\n".join(lines)
