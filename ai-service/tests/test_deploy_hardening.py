import asyncio

from fastapi.testclient import TestClient

from app.auth_bridge import get_current_identity
from app.config import get_settings
from app.dependencies import get_llm_provider, get_storage
from app.llm.fake import FakeLLMProvider
from app.main import app, chat_rate_limiter
from app.schemas.auth import CurrentUser
from app.storage import SQLiteStorage


def test_demo_harness_is_disabled_in_production(monkeypatch) -> None:
    monkeypatch.setenv("ENVIRONMENT", "production")
    get_settings.cache_clear()
    with TestClient(app) as client:
        root = client.get("/")
        demo = client.get("/demo")
    assert root.status_code == 200
    assert root.json()["status"] == "ok"
    assert demo.status_code == 404


def test_chat_stream_enforces_per_user_rate_limit(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("CHAT_RATE_LIMIT_PER_MINUTE", "2")
    get_settings.cache_clear()
    chat_rate_limiter.reset()

    storage = SQLiteStorage(str(tmp_path / "rate-limit.sqlite3"))
    asyncio.run(storage.initialize())

    async def override_identity():
        return CurrentUser(id="65f000000000000000000999", role="customer", isApproved=True)

    app.dependency_overrides[get_current_identity] = override_identity
    app.dependency_overrides[get_storage] = lambda: storage
    app.dependency_overrides[get_llm_provider] = lambda: FakeLLMProvider(["Hello!"])
    try:
        with TestClient(app) as client:
            headers = {"Authorization": "Bearer test-token"}
            assert client.post("/v1/chat/stream", json={"message": "hi"}, headers=headers).status_code == 200
            assert client.post("/v1/chat/stream", json={"message": "hi"}, headers=headers).status_code == 200
            blocked = client.post("/v1/chat/stream", json={"message": "hi"}, headers=headers)
            assert blocked.status_code == 429
    finally:
        app.dependency_overrides.clear()
        chat_rate_limiter.reset()
