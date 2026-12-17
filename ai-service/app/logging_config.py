import logging
import re
from typing import Pattern

_BEARER_PATTERN: Pattern[str] = re.compile(r"Bearer\s+[A-Za-z0-9._~+/=-]+", re.IGNORECASE)
_AUTH_HEADER_PATTERN: Pattern[str] = re.compile(
    r"(authorization[\"'\s:=]+)([^\s,;\"'}]+)",
    re.IGNORECASE,
)
_TOKEN_VALUE_PATTERN: Pattern[str] = re.compile(
    r"((?:access_)?token[\"'\s:=]+)([^\s,;\"'}]+)",
    re.IGNORECASE,
)


def redact_sensitive_text(value: str) -> str:
    value = _BEARER_PATTERN.sub("Bearer [REDACTED]", value)
    value = _AUTH_HEADER_PATTERN.sub(r"\1[REDACTED]", value)
    value = _TOKEN_VALUE_PATTERN.sub(r"\1[REDACTED]", value)
    return value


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
