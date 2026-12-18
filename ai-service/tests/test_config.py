import pytest
from pydantic import ValidationError

from app.config import Settings
from app.logging_config import redact_sensitive_text


def test_allowed_origins_are_parsed_as_comma_separated_list() -> None:
    settings = Settings(allowed_origins="http://localhost:8000, http://localhost:3000")

    assert settings.allowed_origins_list == [
        "http://localhost:8000",
        "http://localhost:3000",
    ]


def test_backend_base_url_must_be_http_and_trailing_slash_is_removed() -> None:
    settings = Settings(backend_base_url="http://localhost:5000/")

    assert settings.backend_base_url == "http://localhost:5000"

    with pytest.raises(ValidationError):
        Settings(backend_base_url="ftp://localhost:5000")


def test_sensitive_authorization_text_is_redacted() -> None:
    secret = "abc.def.ghi"
    redacted = redact_sensitive_text(f"Authorization: Bearer {secret}")

    assert secret not in redacted
    assert "[REDACTED]" in redacted


def test_sensitive_token_fields_are_redacted() -> None:
    secret = "token-secret-value"
    redacted = redact_sensitive_text(f"token={secret}")

    assert secret not in redacted
    assert "token=[REDACTED]" in redacted


def test_scan_cap_configuration_cannot_exceed_read_tool_safety_limit() -> None:
    assert Settings(max_scan_results=250).max_scan_results == 250
    with pytest.raises(ValidationError):
        Settings(max_scan_results=251)
