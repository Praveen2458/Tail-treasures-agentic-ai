from fastapi.testclient import TestClient

from app.main import app


def test_health_endpoint_returns_service_status() -> None:
    with TestClient(app) as client:
        response = client.get("/health")

    assert response.status_code == 200
    payload = response.json()
    assert payload["success"] is True
    assert payload["status"] == "ok"
    assert payload["service"] == "tail-treasures-ai-service"
    assert payload["checks"]["configuration"] == "ok"
    assert "llmApiKey" not in str(payload)
