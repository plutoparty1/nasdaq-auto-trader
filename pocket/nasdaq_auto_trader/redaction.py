"""Shared redaction for broker errors and persisted diagnostic messages."""
from __future__ import annotations

import re


_SECRET_PARTS = (
    "accesstoken", "apikey", "appkey", "appsecret", "authorization",
    "accountno", "accountnumber", "cookie", "password", "secret", "token",
)
_NAMES = (
    r"(?:kis[_-])?(?:access[_-]?token|api[_-]?key|app[_-]?key|app[_-]?secret|"
    r"authorization|account[_-]?(?:no|number)|cookie|password|secret|token)|"
    r"apca[_-]api[_-](?:secret[_-]key|key[_-]id)|cano"
)
_ASSIGNMENT = re.compile(
    rf"(?i)(?<![\w-])[\"']?(?:{_NAMES})[\"']?\s*[:=]\s*"
    r'''(?:"(?:\\.|[^"\\])*(?:"|$)|'(?:\\.|[^'\\])*(?:'|$)|(?:Bearer\s+)?[^\s,;}\]]+)'''
)
_COOKIE_HEADER = re.compile(r"(?i)\b(?:Cookie|Set-Cookie)\s*:\s*[^\r\n,]+")


def is_secret_key(key: str) -> bool:
    normalized = re.sub(r"[^a-z0-9]", "", key.lower())
    return normalized == "cano" or any(part in normalized for part in _SECRET_PARTS)


def redact_text(value: str) -> str:
    # Consume whole quoted values (including escaped quotes) before token redaction.
    return _ASSIGNMENT.sub("[REDACTED]", _COOKIE_HEADER.sub("[REDACTED]", value))
