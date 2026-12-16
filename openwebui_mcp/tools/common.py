from __future__ import annotations

import base64
import binascii
import re
from typing import Any

_SECRET_WORDS = {"key", "token", "secret", "password", "passwd", "credential", "credentials", "authorization"}

_B64_WHITESPACE = re.compile(r"\s+")
DATA_URL_PREFIX = re.compile(r"^data:[^,]*?;base64,", re.IGNORECASE)


def decode_base64_payload(value: str | None, *, field_name: str = "content_base64") -> bytes:
    """Decode base64 passed inline by a remote agent.

    Tolerates a leading ``data:<mime>;base64,`` prefix, line breaks / spaces (common when
    agents wrap base64 at 76 chars) and missing ``=`` padding. Raises ValueError with a
    clear message when the payload is missing or not base64.
    """
    raw = (value or "").strip()
    if not raw:
        raise ValueError(f"{field_name} is required (base64 of the raw bytes)")
    raw = DATA_URL_PREFIX.sub("", raw, count=1)
    raw = _B64_WHITESPACE.sub("", raw)
    raw += "=" * (-len(raw) % 4)
    try:
        data = base64.b64decode(raw, validate=True)
    except (binascii.Error, ValueError):
        raise ValueError(f"{field_name} is not valid base64") from None
    if not data:
        raise ValueError("decoded content is empty")
    return data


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
