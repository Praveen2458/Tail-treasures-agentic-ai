from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, AsyncIterable, AsyncIterator

import httpx
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse

from app.auth_bridge import CurrentIdentityDep
from app.checkpointing import GraphCheckpointManager
from app.chat_service import PreparedChatDep, stream_chat_events
from app.config import Settings, get_settings
from app.dependencies import LLMProviderDep, StorageDep
from app.errors import BackendClientError
from app.llm.factory import create_llm_provider
from app.logging_config import configure_logging
from app.schemas.chat import ChatStreamEvent
from app.schemas.errors import ErrorResponse
from app.schemas.health import HealthChecks, HealthResponse
from app.schemas.responses import WhoamiResponse
from app.storage import SQLiteStorage

SERVICE_NAME = "tail-treasures-ai-service"
SERVICE_VERSION = "0.1.0"
SERVICE_ROOT = Path(__file__).resolve().parent.parent
DEMO_FILE = Path(__file__).resolve().parent / "static" / "demo.html"

SettingsDep = Annotated[Settings, Depends(get_settings)]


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
)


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


@app.post("/v1/chat/stream", response_model_exclude_none=True)
async def stream_chat(
    prepared: PreparedChatDep,
    llm_provider: LLMProviderDep,
    storage: StorageDep,
) -> AsyncIterable[ChatStreamEvent]:
    async for event in stream_chat_events(prepared, llm_provider, storage):
        yield event


@app.get("/", include_in_schema=False)
async def root_demo() -> FileResponse:
    return FileResponse(DEMO_FILE)


@app.get("/demo", include_in_schema=False)
async def demo() -> FileResponse:
    return FileResponse(DEMO_FILE)
