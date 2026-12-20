import json
import logging

from fastapi.testclient import TestClient

from app.logging_config import log_event
from app.main import app


def test_log_event_redacts_sensitive_keys_and_bearer_values(caplog) -> None:
    test_logger = logging.getLogger("test.observability")
    with caplog.at_level(logging.INFO, logger="test.observability"):
        log_event(
            test_logger,
            "sample_event",
            request_id="req123",
            authorization="Bearer super-secret-jwt",
            note="header was Bearer another-secret",
            api_key="sk-secret",
        )

    assert len(caplog.records) == 1
    payload = json.loads(caplog.records[0].getMessage())
    assert payload["event"] == "sample_event"
    assert payload["request_id"] == "req123"
    assert payload["authorization"] == "[REDACTED]"
    assert payload["api_key"] == "[REDACTED]"
    assert "super-secret-jwt" not in payload["note"]
    assert "another-secret" not in payload["note"]


def test_request_logging_middleware_sets_request_id_without_logging_auth(capsys) -> None:
    with TestClient(app) as client:
        response = client.get(
            "/health",
            headers={"Authorization": "Bearer do-not-log-this-jwt"},
        )

    assert response.status_code == 200
    assert response.headers.get("X-Request-ID")
    captured = capsys.readouterr()
    combined = captured.out + "\n" + captured.err
    assert "do-not-log-this-jwt" not in combined
    assert '"event": "http_request"' in combined
    assert '"path": "/health"' in combined
