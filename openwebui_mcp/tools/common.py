from __future__ import annotations

import re
from typing import Any

_SECRET_WORDS = {"key", "token", "secret", "password", "passwd", "credential", "credentials", "authorization"}


def _is_secret_key(key: str) -> bool:
    parts = re.split(r"[^a-z0-9]+", key.lower())
    return any(p in _SECRET_WORDS for p in parts)


def redact_secrets(value: Any) -> Any:
    """Recursively mask values whose key looks like a credential."""
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            if isinstance(k, str) and _is_secret_key(k) and not isinstance(v, (dict, list)):
                out[k] = "***" if v not in (None, "") else v
            else:
                out[k] = redact_secrets(v)
        return out
    if isinstance(value, list):
        return [redact_secrets(v) for v in value]
    return value


def trim_text(text: str | None, max_chars: int) -> tuple[str, bool]:
    if not text:
        return "", False
    if len(text) <= max_chars:
        return text, False
    return text[:max_chars], True
