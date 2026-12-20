import pytest

from app.config import get_settings


@pytest.fixture(autouse=True)
def isolate_default_sqlite_path(tmp_path, monkeypatch):
    """Prevent tests that spin up FastAPI lifespan from writing into data/ai-service.sqlite3."""

    monkeypatch.setenv("SQLITE_PATH", str(tmp_path / "test-lifespan.sqlite3"))
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()
