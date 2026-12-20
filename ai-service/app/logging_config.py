import json
import logging
import re
from typing import Any, Pattern

_BEARER_PATTERN: Pattern[str] = re.compile(r"Bearer\s+[A-Za-z0-9._~+/=-]+", re.IGNORECASE)
_AUTH_HEADER_PATTERN: Pattern[str] = re.compile(
    r"(authorization[\"'\s:=]+)([^\s,;\"'}]+)",
    re.IGNORECASE,
)
_TOKEN_VALUE_PATTERN: Pattern[str] = re.compile(
    r"((?:access_)?token[\"'\s:=]+)([^\s,;\"'}]+)",
    re.IGNORECASE,
)
_SENSITIVE_FIELD_NAMES = {
    "authorization",
    "token",
    "access_token",
    "bearer",
    "bearer_token",
    "api_key",
    "llm_api_key",
    "password",
    "secret",
}


def redact_sensitive_text(value: str) -> str:
    value = _BEARER_PATTERN.sub("Bearer [REDACTED]", value)
    value = _AUTH_HEADER_PATTERN.sub(r"\1[REDACTED]", value)
    value = _TOKEN_VALUE_PATTERN.sub(r"\1[REDACTED]", value)
    return value


def _sanitize_value(value: Any) -> Any:
    if isinstance(value, str):
        return redact_sensitive_text(value)
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    return redact_sensitive_text(str(value))


def log_event(logger: logging.Logger, event: str, *, level: int = logging.INFO, **fields: Any) -> None:
    """Emit a single-line structured log event with sensitive keys/values redacted."""

    payload = {"event": event}
    for key, value in fields.items():
        if key.lower() in _SENSITIVE_FIELD_NAMES:
            payload[key] = "[REDACTED]"
        else:
            payload[key] = _sanitize_value(value)
    logger.log(level, json.dumps(payload, sort_keys=True, ensure_ascii=False))


class RedactingFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        return redact_sensitive_text(super().format(record))


def configure_logging(level: str = "INFO") -> None:
    root = logging.getLogger()
    root.setLevel(level.upper())

    for handler in root.handlers:
        root.removeHandler(handler)

    handler = logging.StreamHandler()
    handler.setFormatter(
        RedactingFormatter("%(asctime)s %(levelname)s [%(name)s] %(message)s")
    )
    root.addHandler(handler)
    logging.getLogger("aiosqlite").setLevel(logging.INFO)
    logging.getLogger("httpx").setLevel(logging.INFO)
