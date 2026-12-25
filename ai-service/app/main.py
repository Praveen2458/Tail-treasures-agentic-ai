from collections import defaultdict, deque
from contextlib import asynccontextmanager
import logging
from pathlib import Path
import time
from typing import Annotated, AsyncIterable, AsyncIterator, Deque, Dict
from uuid import uuid4

import httpx
from fastapi import Depends, FastAPI, HTTPException, Path as ApiPath, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse

from app.auth_bridge import AuthContextDep, BackendClientDep, CurrentIdentityDep
from app.checkpointing import GraphCheckpointManager
from app.chat_service import PreparedChatDep, stream_chat_events
from app.config import Settings, get_settings
from app.dependencies import GraphCheckpointerDep, LLMProviderDep, StorageDep
from app.errors import BackendClientError
from app.llm.factory import create_llm_provider
from app.logging_config import configure_logging, log_event
from app.operation_service import OperationService
from app.schemas.chat import ChatStreamEvent
from app.schemas.errors import ErrorResponse
from app.schemas.health import HealthChecks, HealthResponse
from app.schemas.responses import OperationResponse, WhoamiResponse
from app.storage import SQLiteStorage

SERVICE_NAME = "tail-treasures-ai-service"
SERVICE_VERSION = "0.1.0"
SERVICE_ROOT = Path(__file__).resolve().parent.parent
DEMO_FILE = Path(__file__).resolve().parent / "static" / "demo.html"
logger = logging.getLogger(__name__)

SettingsDep = Annotated[Settings, Depends(get_settings)]
OperationIdPath = Annotated[str, ApiPath(pattern=r"^op_[a-f0-9]{32}$")]


class _SlidingWindowRateLimiter:
    """Lightweight per-user/per-IP sliding-window limiter for chat endpoints."""

    def __init__(self, window_seconds: float = 60.0) -> None:
        self._window_seconds = window_seconds
        self._hits: Dict[str, Deque[float]] = defaultdict(deque)

    def allow(self, key: str, *, limit: int) -> bool:
        now = time.monotonic()
        cutoff = now - self._window_seconds
        bucket = self._hits[key]
        while bucket and bucket[0] <= cutoff:
            bucket.popleft()
        if len(bucket) >= limit:
            return False
        bucket.append(now)
        return True

    def reset(self) -> None:
        self._hits.clear()


chat_rate_limiter = _SlidingWindowRateLimiter(window_seconds=60.0)


async def require_empty_decision_body(request: Request) -> None:
    body = await request.body()
    if body.strip():
        raise HTTPException(
            status_code=422,
            detail="Approval and rejection endpoints do not accept executable payloads",
        )


def resolve_sqlite_path(configured_path: str) -> str:
    path = Path(configured_path)
    if path.is_absolute() or configured_path == ":memory:":
        return configured_path
    return str(SERVICE_ROOT / path)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings = get_settings()
    configure_logging("DEBUG" if settings.environment == "development" else "INFO")

    timeout = httpx.Timeout(settings.backend_timeout_seconds)
    http_client = httpx.AsyncClient(timeout=timeout)
    checkpoint_manager = None

    try:
        sqlite_path = resolve_sqlite_path(settings.sqlite_path)
        storage = SQLiteStorage(sqlite_path)
        await storage.initialize()
        await storage.recover_interrupted_committing_operations(reason="service_restart_before_completion")

        checkpoint_manager = GraphCheckpointManager(sqlite_path)
        graph_checkpointer = await checkpoint_manager.start()
        llm_provider = create_llm_provider(settings, client=http_client)

        app.state.settings = settings
        app.state.http_client = http_client
        app.state.storage = storage
        app.state.graph_checkpointer = graph_checkpointer
        app.state.graph_checkpoint_manager = checkpoint_manager
        app.state.llm_provider = llm_provider

        yield
    finally:
        if checkpoint_manager is not None:
            await checkpoint_manager.close()
        await http_client.aclose()


app = FastAPI(
    title="Tail Treasures Agentic AI Service",
    version=SERVICE_VERSION,
    lifespan=lifespan,
    telemetry={
        "tracing": False,
        "metrics": False,
        "logs": False,
        "operation_spans": False,
    },
)

settings_for_cors = get_settings()
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings_for_cors.allowed_origins_list,
    allow_credentials=False,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type"],
    expose_headers=["X-Request-ID"],
)


@app.middleware("http")
async def request_logging_middleware(request: Request, call_next):
    request_id = request.headers.get("X-Request-ID") or uuid4().hex
    if len(request_id) > 64 or not request_id.replace("-", "").isalnum():
        request_id = uuid4().hex
    started = time.perf_counter()
    try:
        response = await call_next(request)
    except Exception:
        duration_ms = round((time.perf_counter() - started) * 1000, 2)
        log_event(
            logger,
            "http_request",
            level=logging.ERROR,
            request_id=request_id,
            method=request.method,
            path=request.url.path,
            status_code=500,
            duration_ms=duration_ms,
        )
        raise

    duration_ms = round((time.perf_counter() - started) * 1000, 2)
    response.headers["X-Request-ID"] = request_id
    log_event(
        logger,
        "http_request",
        request_id=request_id,
        method=request.method,
        path=request.url.path,
        status_code=response.status_code,
        duration_ms=duration_ms,
    )
    return response


@app.exception_handler(HTTPException)
async def http_exception_handler(request: Request, exc: HTTPException) -> JSONResponse:
    error = ErrorResponse(message=str(exc.detail))
    return JSONResponse(status_code=exc.status_code, content=error.model_dump(exclude_none=True))


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
    error = ErrorResponse(message="Invalid request", code="request_invalid")
    return JSONResponse(status_code=422, content=error.model_dump(exclude_none=True))


@app.exception_handler(BackendClientError)
async def backend_exception_handler(request: Request, exc: BackendClientError) -> JSONResponse:
    error = ErrorResponse(message=exc.message, code=exc.error_code)
    return JSONResponse(status_code=exc.status_code, content=error.model_dump(exclude_none=True))


@app.get("/health")
async def health(settings: SettingsDep) -> HealthResponse:
    return HealthResponse(
        success=True,
        status="ok",
        service=SERVICE_NAME,
        version=SERVICE_VERSION,
        checks=HealthChecks(
            configuration="ok",
            max_batch_size=settings.max_batch_size,
            approval_ttl_hours=settings.approval_ttl_hours,
        ),
    )


@app.get("/v1/auth/whoami")
async def whoami(identity: CurrentIdentityDep) -> WhoamiResponse:
    return WhoamiResponse(success=True, user=identity)


async def enforce_chat_rate_limit(
    request: Request,
    auth: AuthContextDep,
    settings: SettingsDep,
) -> None:
    client_host = request.client.host if request.client else "unknown"
    rate_key = f"user:{auth.user.id}" if auth.user.id else f"ip:{client_host}"
    if not chat_rate_limiter.allow(rate_key, limit=settings.chat_rate_limit_per_minute):
        raise HTTPException(
            status_code=429,
            detail="Too many chat requests. Please wait a minute and try again.",
        )


@app.post(
    "/v1/chat/stream",
    response_model_exclude_none=True,
    dependencies=[Depends(enforce_chat_rate_limit)],
)
async def stream_chat(
    prepared: PreparedChatDep,
    llm_provider: LLMProviderDep,
    storage: StorageDep,
    backend_client: BackendClientDep,
    settings: SettingsDep,
    graph_checkpointer: GraphCheckpointerDep,
) -> AsyncIterable[ChatStreamEvent]:
    async for event in stream_chat_events(
        prepared,
        llm_provider,
        storage,
        backend_client,
        settings,
        graph_checkpointer,
    ):
        yield event


@app.get("/v1/operations/{operation_id}", response_model=OperationResponse)
async def get_operation(
    operation_id: OperationIdPath,
    auth: AuthContextDep,
    storage: StorageDep,
    backend_client: BackendClientDep,
) -> OperationResponse:
    service = OperationService(storage, backend_client)
    entry = await service.get_operation(operation_id, auth.user)
    return OperationResponse(success=True, operation=entry.operation, items=entry.items)


@app.post("/v1/operations/{operation_id}/approve", response_model=OperationResponse)
async def approve_operation(
    operation_id: OperationIdPath,
    request: Request,
    auth: AuthContextDep,
    storage: StorageDep,
    backend_client: BackendClientDep,
) -> OperationResponse:
    await require_empty_decision_body(request)
    service = OperationService(storage, backend_client)
    entry = await service.approve_operation(operation_id, auth.user, auth.bearer_token)
    return OperationResponse(success=True, operation=entry.operation, items=entry.items)


@app.post("/v1/operations/{operation_id}/reject", response_model=OperationResponse)
async def reject_operation(
    operation_id: OperationIdPath,
    request: Request,
    auth: AuthContextDep,
    storage: StorageDep,
    backend_client: BackendClientDep,
) -> OperationResponse:
    await require_empty_decision_body(request)
    service = OperationService(storage, backend_client)
    entry = await service.reject_operation(operation_id, auth.user)
    return OperationResponse(success=True, operation=entry.operation, items=entry.items)


@app.get("/", include_in_schema=False)
async def root_demo(settings: SettingsDep):
    if not settings.demo_harness_enabled:
        return JSONResponse(
            status_code=200,
            content={"success": True, "service": SERVICE_NAME, "status": "ok"},
        )
    return FileResponse(DEMO_FILE)


@app.get("/demo", include_in_schema=False)
async def demo(settings: SettingsDep):
    if not settings.demo_harness_enabled:
        raise HTTPException(status_code=404, detail="Demo harness is disabled in production")
    return FileResponse(DEMO_FILE)
