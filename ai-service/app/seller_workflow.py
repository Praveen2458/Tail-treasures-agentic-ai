import logging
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
from app.schemas.products import SellerProductSummary
from app.schemas.seller import SellerIntentType, SellerInterpretation, SellerWriteSpec
from app.schemas.storage import ChatMessageRecord, OperationItemInput, ThreadRecord
from app.seller_advice import build_price_sanity_advice, format_inventory_response
from app.seller_interpreter import SellerRequestInterpreter
from app.seller_preview import PreparedSellerOperation, prepare_seller_operation
from app.tools.seller_products import SellerProductAccessError, SellerProductReadTools

logger = logging.getLogger(__name__)


class SellerGraphState(TypedDict, total=False):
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
class SellerWorkflowResult:
    outcome: str
    assistant_text: str
    clarification_question: Optional[str] = None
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

        def route_interpretation(state: SellerGraphState) -> str:
            interpretation = SellerInterpretation.model_validate(state["interpretation"])
            if interpretation.kind == SellerIntentType.READ_INVENTORY:
                return "read_inventory"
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
            return {"outcome": "general", "assistant_text": ""}

        builder = StateGraph(SellerGraphState)
        builder.add_node("interpret", interpret_node)
        builder.add_node("read_inventory", read_node)
        builder.add_node("price_advice", advice_node)
        builder.add_node("prepare_write", prepare_write_node)
        builder.add_node("finish", finish_node)
        builder.add_edge(START, "interpret")
        builder.add_conditional_edges(
            "interpret",
            route_interpretation,
            {
                "read_inventory": "read_inventory",
                "price_advice": "price_advice",
                "prepare_write": "prepare_write",
                "finish": "finish",
            },
        )
        builder.add_edge("read_inventory", END)
        builder.add_edge("price_advice", END)
        builder.add_edge("prepare_write", END)
        builder.add_edge("finish", END)
        return builder.compile(checkpointer=self._checkpointer)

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
                matched = [
                    product
                    for product in matched
                    if search in product.name.content.casefold()
                ]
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
        for record in list(history[:-1])[-10:]:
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
            prepared_operation=prepared,
        )
