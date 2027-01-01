"""Attribute allowlisting, secret/PII scrubbing, hashing, and cardinality guards."""

from __future__ import annotations

import hashlib
import math
import re
from collections.abc import Mapping, Sequence
from typing import Any
from urllib.parse import urlsplit, urlunsplit

ALLOWED_ATTR_PREFIXES: tuple[str, ...] = (
    "service.",
    "otel.",
    "http.",
    "db.",
    "rpc.",
    "messaging.",
    "error.",
    "exception.",
    "code.",
    "net.",
    "network.",
    "url.",
    "server.",
    "client.",
    "process.",
    "host.",
    "gen_ai.",
    "hermes.",
    "him.",
)

ALLOWED_RESOURCE_ATTR_PREFIXES: tuple[str, ...] = ALLOWED_ATTR_PREFIXES + ("deployment.",)

FORBIDDEN_METRIC_LABEL_KEYS: frozenset[str] = frozenset({
    "session_id",
    "hermes.session.hash",
    "hermes.turn.id",
    "task_id",
    "api_request_id",
    "tool_call_id",
    "prompt_id",
    "error.message",
    "hermes.subagent.child_session_hash",
    "child_session_id",
    "parent_session_id",
})

ALLOWED_METRIC_LABEL_KEYS: frozenset[str] = frozenset({
    "hermes.platform",
    "gen_ai.request.model",
    "gen_ai.provider.name",
    "gen_ai.token.type",
    "hermes.turn.outcome",
    "hermes.turn.delegated",
    "hermes.turn.stop_reason",
    "hermes.outcome",
    "error.type",
    "http.response.status_code_class",
    "hermes.fallback.from_provider",
    "hermes.fallback.to_provider",
    "hermes.fallback.reason",
    "hermes.aux.task",
    "hermes.tool.name",
    "hermes.tool.is_mcp",
    "hermes.tool.status",
    "hermes.subagent.role",
    "hermes.subagent.status",
    "hermes.compaction.kind",
    "hermes.compaction.reason",
    "hermes.prompt.kind",
    "hermes.prompt.settle_reason",
})

TURN_OUTCOMES: frozenset[str] = frozenset({"completed", "failed", "interrupted"})
API_OUTCOMES: frozenset[str] = frozenset({"ok", "error"})
TOOL_STATUSES: frozenset[str] = frozenset({"ok", "error", "cancelled", "blocked", "timeout"})

_AUTH_RE = re.compile(r"\b(Bearer|Basic)\s+[A-Za-z0-9._~+/=-]+", re.IGNORECASE)
_SECRET_RE = re.compile(
    r"(?:"
    r"sk-[A-Za-z0-9_-]{8,}"
    r"|gh[pousr]_[A-Za-z0-9]{12,}"
    r"|xox[abprs]-[A-Za-z0-9-]{8,}"
    r"|AIza[A-Za-z0-9_-]{12,}"
    r"|eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+"
    r"|[0-9a-fA-F]{32,}"
    r")"
)
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_URL_RE = re.compile(r"https?://[^\s,;]+", re.IGNORECASE)
_UNIX_PATH_RE = re.compile(r"(?<![A-Za-z0-9_:])/(?:home|Users|var|tmp|etc|opt|srv|root|mnt|media)/[^\s,;]+")
_WIN_PATH_RE = re.compile(r"\b[A-Za-z]:\\[^\s,;]+")
_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]+")
_LABEL_UNSAFE_RE = re.compile(r"[^A-Za-z0-9._:/+\-\[\]]+")
_REPEAT_US_RE = re.compile(r"_+")
_REASON_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")
_EXC_TYPE_RE = re.compile(r"^[A-Za-z0-9_.]{1,64}$")


def _scrub_url(match: re.Match[str]) -> str:
    raw = match.group(0)
    try:
        parts = urlsplit(raw)
    except ValueError:
        return "[REDACTED_URL]"
    netloc = parts.netloc
    if "@" in netloc:
        _, host = netloc.rsplit("@", 1)
        netloc = f"[REDACTED]@{host}"
    query = "[REDACTED]" if parts.query else ""
    fragment = ""
    return urlunsplit((parts.scheme, netloc, parts.path, query, fragment))


def scrub_text(value: Any, *, max_len: int = 128) -> str:
    """Scrub secrets, emails, URL credentials/queries, and local paths; cap length."""
    text = _CTRL_RE.sub(" ", str(value)).strip()
    if not text:
        return ""
    text = _URL_RE.sub(_scrub_url, text)
    text = _AUTH_RE.sub(lambda m: f"{m.group(1)} [REDACTED]", text)
    text = _SECRET_RE.sub("[REDACTED]", text)
    text = _EMAIL_RE.sub("[REDACTED_EMAIL]", text)
    text = _UNIX_PATH_RE.sub("[REDACTED_PATH]", text)
    text = _WIN_PATH_RE.sub("[REDACTED_PATH]", text)
    if len(text) > max_len:
        text = text[:max_len]
    return text


def hash_opaque_id(value: Any) -> str:
    """Return a deterministic short SHA-256 tag for an opaque identifier, or empty string."""
    raw = str(value or "").strip()
    if not raw:
        return ""
    digest = hashlib.sha256(raw.encode("utf-8", "replace")).hexdigest()[:16]
    return f"sha256:{digest}"


def normalize_label(raw: Any, *, default: str = "unknown", max_len: int = 64) -> str:
    """Normalize a value into a bounded, scrubbed label token."""
    if raw is None:
        return default
    text = scrub_text(raw, max_len=max_len * 2)
    if not text:
        return default
    text = _LABEL_UNSAFE_RE.sub("_", text)
    text = _REPEAT_US_RE.sub("_", text).strip("_")
    if not text:
        return default
    return text[:max_len]


def normalize_enum(raw: Any, allowed: frozenset[str], *, default: str = "unknown") -> str:
    """Return *raw* lowercased if it is in *allowed*, otherwise *default*."""
    if raw is None:
        return default
    token = _CTRL_RE.sub("", str(raw)).strip().lower()
    return token if token in allowed else default


def status_code_class(status_code: Any) -> str:
    """Map an HTTP status code to ``2xx``/``3xx``/``4xx``/``5xx`` or ``none``."""
    if isinstance(status_code, bool) or status_code is None:
        return "none"
    try:
        code = int(status_code)
    except (TypeError, ValueError):
        return "none"
    if 200 <= code < 600:
        return f"{code // 100}xx"
    return "none"


def parse_mcp_tool(tool_name: Any) -> tuple[bool, str | None]:
    """Return ``(True, server)`` for ``mcp__<server>__<tool>``, else ``(False, None)``."""
    raw = str(tool_name or "")
    if not raw.startswith("mcp__"):
        return False, None
    parts = raw.split("__", 2)
    if len(parts) < 3 or not parts[1]:
        return False, None
    return True, normalize_label(parts[1], default="unknown", max_len=64)


def _contains_secret(text: str) -> bool:
    return bool(_AUTH_RE.search(text) or _SECRET_RE.search(text) or _EMAIL_RE.search(text))


def sanitize_error_type(raw_reason: Any = None, raw_exc_type: Any = None) -> str:
    """Return a closed reason token or short exception class name; never raw prose."""
    if raw_reason is not None:
        reason = _CTRL_RE.sub("", str(raw_reason)).strip()
        if reason and reason.lower() != "none" and _REASON_RE.match(reason) and not _contains_secret(reason):
            return reason.lower()
    if raw_exc_type is not None:
        exc_type = _CTRL_RE.sub("", str(raw_exc_type)).strip()
        if exc_type and exc_type.lower() != "none" and _EXC_TYPE_RE.match(exc_type) and not _contains_secret(exc_type):
            return exc_type
    return "error"


def _is_allowed_attr_key(key: str, prefixes: tuple[str, ...] = ALLOWED_ATTR_PREFIXES) -> bool:
    return isinstance(key, str) and key.startswith(prefixes)


def _sanitize_scalar(value: Any, max_str_len: int) -> str | bool | int | float | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, int):
        return value
    scrubbed = scrub_text(value, max_len=max_str_len)
    return scrubbed if scrubbed else None


def _sanitize_attr_value(value: Any, max_str_len: int) -> Any:
    if isinstance(value, (str, bool, int, float)):
        return _sanitize_scalar(value, max_str_len)
    if isinstance(value, Sequence) and not isinstance(value, (bytes, bytearray)):
        items = [_sanitize_scalar(item, max_str_len) for item in value]
        cleaned = [item for item in items if item is not None]
        if not cleaned:
            return None
        first_type = type(cleaned[0])
        if all(type(item) is first_type for item in cleaned):
            return cleaned
    return None


def _filter_attributes(
    attrs: Mapping[str, Any],
    *,
    prefixes: tuple[str, ...],
    max_str_len: int,
) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, raw_value in attrs.items():
        if not _is_allowed_attr_key(key, prefixes) or raw_value is None:
            continue
        cleaned = _sanitize_attr_value(raw_value, max_str_len)
        if cleaned is not None:
            result[key] = cleaned
    return result


def sanitize_attributes(attrs: Mapping[str, Any], *, max_str_len: int = 128) -> dict[str, Any]:
    """Filter span attributes to allowed prefixes and scrub every string value."""
    return _filter_attributes(attrs, prefixes=ALLOWED_ATTR_PREFIXES, max_str_len=max_str_len)


def sanitize_resource_attributes(attrs: Mapping[str, Any], *, max_str_len: int = 128) -> dict[str, Any]:
    """Filter resource attributes (including ``deployment.*``) and scrub every string value."""
    return _filter_attributes(attrs, prefixes=ALLOWED_RESOURCE_ATTR_PREFIXES, max_str_len=max_str_len)


def sanitize_metric_labels(labels: Mapping[str, Any]) -> dict[str, str | bool]:
    """Enforce prefix allowlist and strict low-cardinality label keys for metrics."""
    result: dict[str, str | bool] = {}
    for key, raw_value in labels.items():
        if key in FORBIDDEN_METRIC_LABEL_KEYS or key not in ALLOWED_METRIC_LABEL_KEYS:
            continue
        if not _is_allowed_attr_key(key) or raw_value is None:
            continue
        if isinstance(raw_value, bool):
            result[key] = raw_value
        else:
            result[key] = normalize_label(raw_value, default="unknown", max_len=64)
    return result
