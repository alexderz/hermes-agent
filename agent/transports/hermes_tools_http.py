"""Authenticated Streamable HTTP MCP server for Hermes read-only tools.

Exposes a frozen, stateless subset of ``agent.transports.hermes_tools_mcp_server.EXPOSED_TOOLS``
over Streamable HTTP with defense-in-depth controls:

- Strict literal private/loopback IP bind validation (plus local interface check)
- DNS rebinding protection via ``TransportSecuritySettings`` + outer Host/Origin enforcement (421)
- Per-host 256-bit Bearer tokens stored exclusively as SHA-256 hex digests (``0600`` / dir ``0700``)
- Constant-time full-scan verification across all non-revoked hashes with mtime and ``SIGHUP`` reload
- Per-source auth-failure throttling (429), per-token rate/concurrency caps (429)
- Streamed request body cap (1 MiB -> 413), header size cap (16 KiB -> 431), response size cap
  (256 KiB), and per-call execution timeout (60s)
- Per-tool parameter whitelisting and SSRF/local-file-read guards
- Structured redacted audit logging (never logging tokens, hashes, or tool argument contents)

Standalone CLI: ``python -m agent.transports.hermes_tools_http --host 127.0.0.1 --port 8765 --token-store ...``
"""

from __future__ import annotations

if __name__ == "__main__":
    try:
        import hermes_bootstrap
    except ModuleNotFoundError:
        pass

import argparse
import asyncio
import contextlib
import contextvars
import hashlib
import hmac
import inspect
import ipaddress
import json
import logging
import os
import re
import secrets
import signal
import socket
import stat
import sys
import threading
import time
from collections import defaultdict, deque
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, MutableMapping, Optional, Sequence
from urllib.parse import urlsplit, urlunsplit

try:
    import fcntl as _fcntl
except ImportError:  # pragma: no cover - non-POSIX platforms
    _fcntl = None

from agent.transports.hermes_tools_mcp_server import (
    EXPOSED_TOOLS,
    HERMES_TOOLS_MCP_SERVER_NAME,
)
from utils.files import atomic_json_write, warn_if_credential_file_broadly_readable

logger = logging.getLogger(__name__)
DEFAULT_AUDIT_LOGGER_NAME = "hermes.tools_http.audit"

# Frozen Slice 1 read-only / stateless allowlist.
HTTP_EXPOSED_TOOLS: frozenset[str] = frozenset(
    {
        "skills_list",
        "skill_view",
        "web_search",
        "web_extract",
        "vision_analyze",
    }
)

# Deterministic ordering derived strictly by filtering EXPOSED_TOOLS.
HTTP_EXPOSED_TOOLS_ORDERED: tuple[str, ...] = tuple(
    name for name in EXPOSED_TOOLS if name in HTTP_EXPOSED_TOOLS
)

# Per-tool strictly whitelisted parameter names.
HTTP_TOOL_ALLOWED_PARAMS: dict[str, frozenset[str]] = {
    "skills_list": frozenset({"category"}),
    "skill_view": frozenset({"name", "file_path"}),
    "web_search": frozenset({"query", "limit"}),
    "web_extract": frozenset({"urls", "char_limit"}),
    "vision_analyze": frozenset({"image_url", "question", "region"}),
}

# Canonical session-tool order. Names here are never members of HTTP_EXPOSED_TOOLS.
SESSION_TOOL_ORDER: tuple[str, ...] = (
    "intercom",
    "memory",
    "session_context",
    "session_question_register",
    "session_question_resolve",
    "session_question_withdraw",
    "session_search",
    "delegate_task",
    "session_role", "model_policy",
    "cronjob_manage",
    "todo_list",
)
_SESSION_CONTEXT_URI = "hermes://session/context"
_SESSION_SENTENCE = (
    "Session tools are turn-leased, and file and shell work stays on the harness."
)
_PUBLIC_SESSION_CODES = frozenset(
    {
        "lease_required",
        "lease_rejected",
        "lease_revoked",
        "session_mismatch",
        "invalid_arguments",
        "caller_forbidden",
        "secret_refused",
    }
)
_MISSING = object()

# Dedicated HTTP-specific server instructions (never reuse stdio instructions).
HTTP_SERVER_INSTRUCTIONS: str = (
    "Hermes Agent authenticated read-only HTTP tool surface. "
    "Provides stateless lookup tools: skill catalog browsing (skills_list, skill_view), "
    "web search and page extraction (web_search, web_extract), and remote/data-URL "
    "image analysis (vision_analyze)."
)

# Default resource & security limits.
DEFAULT_PORT = 8765
DEFAULT_MAX_BODY_BYTES = 1 * 1024 * 1024  # 1 MiB
DEFAULT_MAX_HEADER_BYTES = 16 * 1024  # 16 KiB
DEFAULT_MAX_HEADER_COUNT = 128
DEFAULT_MAX_RESPONSE_BYTES = 256 * 1024  # 256 KiB
DEFAULT_CALL_TIMEOUT_S = 60.0
DEFAULT_AUTH_FAILURE_MAX = 20
DEFAULT_AUTH_FAILURE_WINDOW_S = 60.0
DEFAULT_RATE_LIMIT_MAX = 60
DEFAULT_RATE_LIMIT_WINDOW_S = 60.0
DEFAULT_MAX_CONCURRENCY_PER_TOKEN = 4
DEFAULT_UVICORN_LIMIT_CONCURRENCY = 32
MAX_AUDIT_TOOL_NAME_LEN = 64
MAX_AUDIT_METHOD_LEN = 64

# Explicitly permitted literal bind address ranges (loopback, RFC 1918, CGNAT, IPv6 ULA).
_ALLOWED_BIND_NETWORKS: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...] = (
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("100.64.0.0/10"),
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("fc00::/7"),
)
_IPV4_TRANSLATED_NETWORK = ipaddress.ip_network("::ffff:0:0:0/96")
_HOST_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
_SHA256_HEX_RE = re.compile(r"[0-9a-f]{64}")
_DUMMY_SHA256 = "0" * 64
_STORE_MUTATION_LOCK = threading.Lock()
_AUDIT_LOGGER_LOCK = threading.Lock()

# Per-request authenticated token record for tools/list filtering and tools/call authz.
_CURRENT_AUTH_RECORD: contextvars.ContextVar[Optional[HostTokenRecord]] = contextvars.ContextVar(
    "hermes_tools_http_auth_record",
    default=None,
)
_CURRENT_LEASE_HEADER: contextvars.ContextVar[str] = contextvars.ContextVar(
    "hermes_tools_http_lease_header",
    default="",
)
_CURRENT_LEASE_OVERLONG: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "hermes_tools_http_lease_overlong",
    default=False,
)
_CURRENT_BEARER: contextvars.ContextVar[str] = contextvars.ContextVar(
    "hermes_tools_http_bearer",
    default="",
)


class HostTokenExistsError(ValueError):
    """Raised when creating a token for a host_id with an active token without force=True."""


def _utc_now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _validate_host_id(host_id: str) -> str:
    if not isinstance(host_id, str) or not _HOST_ID_RE.fullmatch(host_id):
        raise ValueError(
            "Invalid host_id: must be 1-64 characters matching [A-Za-z0-9][A-Za-z0-9._-]*"
        )
    return host_id


def _validate_allowed_tools(allowed_tools: Optional[Iterable[str]]) -> list[str]:
    if allowed_tools is None:
        return sorted(HTTP_EXPOSED_TOOLS)
    if isinstance(allowed_tools, (str, bytes)):
        raise ValueError("allowed_tools must be an iterable of tool names, not a string")
    normalized: set[str] = set()
    for item in allowed_tools:
        if not isinstance(item, str) or not item:
            raise ValueError(f"Invalid tool name in allowed_tools: {item!r}")
        normalized.add(item)
    if not normalized:
        raise ValueError("allowed_tools must contain at least one permitted tool")
    disallowed = sorted(normalized - HTTP_EXPOSED_TOOLS)
    if disallowed:
        raise ValueError(
            f"Disallowed tool(s) not in HTTP_EXPOSED_TOOLS: {', '.join(disallowed)}"
        )
    return sorted(normalized)


def _json_bool(value: Any) -> bool:
    """JSON booleans only. String "true", 1, and a missing key are false."""
    return value is True


def _reject_reserved_stdio(host_id: str) -> None:
    if host_id == "stdio":
        raise ValueError("host_id 'stdio' is reserved")


def _validate_session_subset(session_allowed_tools: Iterable[str]) -> list[str]:
    if isinstance(session_allowed_tools, (str, bytes)):
        raise ValueError(
            "session_allowed_tools must be an iterable of tool names, not a string"
        )
    chosen: set[str] = set()
    for item in session_allowed_tools:
        if not isinstance(item, str) or item not in SESSION_TOOL_ORDER:
            raise ValueError(
                "session_allowed_tools must be a non-empty subset of the "
                f"session tools, got {item!r}"
            )
        chosen.add(item)
    if not chosen:
        raise ValueError(
            "session_allowed_tools must contain at least one session tool"
        )
    return [name for name in SESSION_TOOL_ORDER if name in chosen]


def _load_t3_file(filename: str, mod_name: str) -> Any:
    """Load one t3-provider module by file path. The package name is hyphenated."""
    import importlib.util
    import sys

    plugin_dir = Path(__file__).resolve().parents[2] / "plugins" / "t3-provider"
    spec = importlib.util.spec_from_file_location(
        mod_name,
        plugin_dir / filename,
        submodule_search_locations=[str(plugin_dir)],
    )
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load t3-provider/{filename}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = module
    spec.loader.exec_module(module)
    return module


_T3_SYNC_MODULE: Any = None
_T3_CONFIG_MODULE: Any = None


def _t3_sync_module() -> Any:
    global _T3_SYNC_MODULE
    if _T3_SYNC_MODULE is None:
        _T3_SYNC_MODULE = _load_t3_file("project_sync.py", "_hermes_t3_project_sync")
    return _T3_SYNC_MODULE


def _t3_config_module() -> Any:
    global _T3_CONFIG_MODULE
    if _T3_CONFIG_MODULE is None:
        import sys

        model_route = _load_t3_file("model_route.py", "_hermes_t3_model_route")
        sys.modules.setdefault("model_route", model_route)
        _T3_CONFIG_MODULE = _load_t3_file("config.py", "_hermes_t3_provider_config")
    return _T3_CONFIG_MODULE


def _live_t3_config() -> Any | None:
    """Return the live t3 provider config, or None when it cannot be loaded."""
    try:
        from hermes_cli.config import load_config

        return _t3_config_module().load_t3_provider_config(load_config())
    except Exception:
        logger.debug("t3 provider config is unavailable")
        return None


def live_is_local_t3_target(host_id: str) -> bool:
    """True when the live host config names this id as the local t3 target."""
    config = _live_t3_config()
    if config is None or not isinstance(host_id, str) or not host_id:
        return False
    try:
        hosts = getattr(config, "hosts", None) or {}
        host_cfg = hosts.get(host_id)
        explicit_local = bool(host_cfg is not None and host_cfg.local is True)
        return bool(
            _t3_sync_module().is_local_t3_target(
                host_alias=host_id,
                local_host_alias=getattr(config, "local_host_alias", ""),
                base_url=config.url_for_host(host_id),
                explicit_local=explicit_local,
            )
        )
    except Exception:
        logger.debug("t3 locality check failed")
        return False


def _record_field(record: HostTokenRecord | Mapping[str, Any], name: str) -> Any:
    if isinstance(record, Mapping):
        return record.get(name, False)
    return getattr(record, name, False)


def session_leases_enabled(
    host_id: str, record: HostTokenRecord | Mapping[str, Any]
) -> bool:
    """Shared opt-in predicate for tools/list, session tools/call, and token updates."""
    return (
        _json_bool(_record_field(record, "local"))
        and _json_bool(_record_field(record, "allow_session_leases"))
        and live_is_local_t3_target(host_id)
    )


def effective_session_tools(record: HostTokenRecord) -> tuple[str, ...]:
    """Session tools for this record.

    An omitted list means the full set when the record is opted in.
    """
    if not session_leases_enabled(record.host_id, record):
        return ()
    stored = record.session_allowed_tools
    if stored is None:
        return SESSION_TOOL_ORDER
    allowed = {item for item in stored if isinstance(item, str)}
    return tuple(name for name in SESSION_TOOL_ORDER if name in allowed)


def _stored_session_names(value: Any) -> list[str]:
    if isinstance(value, list) and all(isinstance(item, str) for item in value):
        chosen = set(value)
        return [name for name in SESSION_TOOL_ORDER if name in chosen]
    return []


def _scrub_public_text(text: str) -> str:
    """Redact like HERMES_REDACT_SECRETS, then drop presented credentials."""
    cleaned = text
    try:
        from agent.redact import redact_sensitive_text

        redacted = redact_sensitive_text(text)
        if isinstance(redacted, str):
            cleaned = redacted
    except Exception:
        logger.debug("hermes-tools HTTP redaction failed")
    header = _CURRENT_LEASE_HEADER.get()
    bearer = _CURRENT_BEARER.get()
    if header:
        cleaned = cleaned.replace(header, "")
    if bearer:
        cleaned = cleaned.replace(bearer, "")
    return cleaned


def _session_error(tool: str, code: str) -> str:
    return json.dumps({"error": code, "tool": tool}, ensure_ascii=False)


def _is_public_session_error(text: str) -> bool:
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        return False
    return isinstance(parsed, dict) and parsed.get("error") in _PUBLIC_SESSION_CODES


class _DynamicStderrHandler(logging.StreamHandler):
    """StreamHandler that always targets the current ``sys.stderr``."""

    _hermes_tools_http_fallback = True

    def __init__(self) -> None:
        super().__init__()
        self.setFormatter(logging.Formatter("%(message)s"))

    @property
    def stream(self) -> Any:
        return sys.stderr

    @stream.setter
    def stream(self, _value: Any) -> None:
        pass


class _PrivateAuditFileHandler(logging.FileHandler):
    """Append-only audit FileHandler created with owner-only (0600) permissions."""

    _hermes_tools_http_file_handler = True

    def __init__(self, path: Path) -> None:
        self._audit_path = path.resolve()
        _ensure_secure_parent_dir(path)
        if os.name == "posix":
            fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            os.close(fd)
            with contextlib.suppress(OSError):
                os.chmod(path, 0o600)
        super().__init__(str(path), mode="a", encoding="utf-8")
        self.setFormatter(logging.Formatter("%(message)s"))


def _ensure_audit_logger(
    audit_logger: Optional[logging.Logger] = None,
    *,
    audit_log_path: Optional[str | Path] = None,
) -> logging.Logger:
    """Return an audit logger guaranteed to emit INFO records even when root is WARNING.

    - If *audit_logger* is explicitly supplied, it is returned untouched.
    - Otherwise configures ``hermes.tools_http.audit`` at ``logging.INFO``:
      - If *audit_log_path* is given, attaches an owner-only (``0600``) file handler
        (replacing any fallback stderr handler) with ``propagate=False``.
      - Else if no handler is attached yet, attaches a stderr fallback handler with
        ``propagate=False``.
      - If the caller already attached a handler (e.g., centralized logging or test
        capture), preserves those handlers and ``propagate`` setting.
    """
    if audit_logger is not None:
        return audit_logger
    with _AUDIT_LOGGER_LOCK:
        target = logging.getLogger(DEFAULT_AUDIT_LOGGER_NAME)
        target.setLevel(logging.INFO)
        if audit_log_path is not None:
            resolved = Path(audit_log_path).expanduser().resolve()
            existing = next(
                (
                    h
                    for h in target.handlers
                    if getattr(h, "_hermes_tools_http_file_handler", False)
                    and getattr(h, "_audit_path", None) == resolved
                ),
                None,
            )
            if existing is None:
                for h in list(target.handlers):
                    if getattr(h, "_hermes_tools_http_fallback", False):
                        target.removeHandler(h)
                target.addHandler(_PrivateAuditFileHandler(Path(audit_log_path).expanduser()))
            target.propagate = False
        elif not target.handlers:
            target.addHandler(_DynamicStderrHandler())
            target.propagate = False
        return target


def _emit_audit_event(
    audit_logger: Optional[logging.Logger],
    payload: dict[str, Any],
    *,
    audit_log_path: Optional[str | Path] = None,
) -> None:
    target = _ensure_audit_logger(audit_logger, audit_log_path=audit_log_path)
    target.info(json.dumps(payload, separators=(",", ":"), sort_keys=True))


# ---------------------------------------------------------------------------
# Bind validation & Host allowlist helpers
# ---------------------------------------------------------------------------


def _get_local_interface_ips() -> frozenset[ipaddress.IPv4Address | ipaddress.IPv6Address]:
    """Return IP addresses currently assigned to local network interfaces."""
    ips: set[ipaddress.IPv4Address | ipaddress.IPv6Address] = set()
    try:
        import psutil

        for addrs in psutil.net_if_addrs().values():
            for addr in addrs:
                if addr.family not in (socket.AF_INET, socket.AF_INET6):
                    continue
                raw = (addr.address or "").split("%", 1)[0].strip()
                if not raw:
                    continue
                try:
                    ips.add(ipaddress.ip_address(raw))
                except ValueError:
                    continue
    except Exception:
        logger.debug("psutil interface enumeration unavailable; falling back to socket bind check")
    return frozenset(ips)


def _can_bind_literal_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    family = socket.AF_INET6 if isinstance(ip, ipaddress.IPv6Address) else socket.AF_INET
    sock = socket.socket(family, socket.SOCK_STREAM)
    try:
        sock.bind((str(ip), 0))
        return True
    except OSError:
        return False
    finally:
        sock.close()


def validate_bind_host(host: str, *, check_local_interface: bool = True) -> str:
    """Validate that *host* is a literal private/loopback IP assigned to this host.

    Rejects hostnames, ``0.0.0.0``, ``::``, IPv4-mapped ``::ffff:...``, IPv4-translated
    ``::ffff:0:...``, link-local, documentation/public IPs, zone-qualified addresses, and
    (when ``check_local_interface=True``) any IP not assigned to a local network interface.
    Returns the canonical literal IP string.
    """
    if not isinstance(host, str) or not host or host != host.strip():
        raise ValueError("Bind host must be a non-empty literal IP address without whitespace")
    if "%" in host or "[" in host or "]" in host:
        raise ValueError(f"Bind host must be a bare literal IP address (got {host!r})")
    try:
        ip = ipaddress.ip_address(host)
    except ValueError as exc:
        raise ValueError(f"Bind host must be a literal IP address, not a hostname: {host!r}") from exc

    if ip.is_unspecified:
        raise ValueError(f"Refusing to bind wildcard/unspecified address: {host!r}")
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None or ip in _IPV4_TRANSLATED_NETWORK:
            raise ValueError(f"Refusing IPv4-mapped/translated IPv6 bind address: {host!r}")
    if not any(ip in net for net in _ALLOWED_BIND_NETWORKS):
        raise ValueError(
            f"Refusing non-private/non-loopback bind address: {host!r} "
            "(allowed: loopback, RFC1918, CGNAT 100.64.0.0/10, IPv6 ULA fc00::/7)"
        )

    if check_local_interface:
        local_ips = _get_local_interface_ips()
        if local_ips:
            if ip not in local_ips:
                raise ValueError(
                    f"Bind address {str(ip)!r} is not assigned to any local network interface"
                )
        elif not _can_bind_literal_ip(ip):
            raise ValueError(
                f"Bind address {str(ip)!r} is not bindable on any local network interface"
            )

    return str(ip)


def _format_host_for_header(host: str) -> str:
    ip = ipaddress.ip_address(host)
    if isinstance(ip, ipaddress.IPv6Address):
        return f"[{ip}]"
    return str(ip)


def build_allowed_hosts(host: str, port: int) -> list[str]:
    """Return exact allowed ``Host`` header values for *host* and *port*."""
    host_part = _format_host_for_header(host)
    return [host_part, f"{host_part}:{port}"]


# ---------------------------------------------------------------------------
# Per-host hashed Bearer token store
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class HostTokenRecord:
    host_id: str
    sha256: str
    allowed_tools: frozenset[str]
    created_at: str
    revoked: bool = False
    revoked_at: Optional[str] = None
    local: bool = False
    allow_session_leases: bool = False
    # None means the key was absent. () means present but not a list of strings.
    session_allowed_tools: tuple[str, ...] | None = None


def _ensure_secure_parent_dir(file_path: Path, *, label: str = "token store") -> None:
    """Ensure *file_path*'s parent exists; chmod 0700 ONLY newly created directories.

    Never modifies permissions on pre-existing directories (such as ``/tmp``); instead
    emits a warning when an existing directory is group- or world-accessible.
    """
    parent = file_path.parent
    if parent.exists():
        if os.name == "posix":
            try:
                mode = stat.S_IMODE(parent.stat().st_mode)
            except OSError:
                return
            if mode & (stat.S_IRWXG | stat.S_IRWXO):
                logger.warning(
                    "%s directory %s already exists with permissive mode 0%o; "
                    "use a dedicated 0700 directory for private credentials",
                    label,
                    parent,
                    mode,
                )
        return

    to_create: list[Path] = []
    cur = parent
    while not cur.exists() and cur != cur.parent:
        to_create.append(cur)
        cur = cur.parent
    parent.mkdir(parents=True, exist_ok=True)
    if os.name == "posix":
        for created_dir in reversed(to_create):
            with contextlib.suppress(OSError):
                os.chmod(created_dir, 0o700)


def _ensure_secure_store_dir(store_path: Path) -> None:
    _ensure_secure_parent_dir(store_path, label="hermes-tools token store")


@contextlib.contextmanager
def _token_store_lock(store_path: Path) -> Iterator[None]:
    """Serialize concurrent create/revoke mutations across threads and processes."""
    _ensure_secure_store_dir(store_path)
    lock_path = store_path.with_name(f"{store_path.name}.lock")
    with _STORE_MUTATION_LOCK:
        if os.name == "posix" and _fcntl is not None:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
            try:
                with contextlib.suppress(OSError):
                    os.chmod(lock_path, 0o600)
                _fcntl.flock(fd, _fcntl.LOCK_EX)
                try:
                    yield
                finally:
                    _fcntl.flock(fd, _fcntl.LOCK_UN)
            finally:
                os.close(fd)
        else:  # pragma: no cover - non-POSIX fallback
            yield


def _read_raw_token_store(store_path: Path) -> dict[str, dict[str, Any]]:
    if not store_path.exists():
        return {}
    text = store_path.read_text(encoding="utf-8-sig")
    if not text.strip():
        return {}
    data = json.loads(text)
    if not isinstance(data, dict):
        raise ValueError("Token store JSON must be an object")
    if isinstance(data.get("hosts"), dict) and "sha256" not in data.get("hosts", {}):
        hosts_obj = data["hosts"]
    else:
        hosts_obj = data
    result: dict[str, dict[str, Any]] = {}
    for hid, entry in hosts_obj.items():
        if isinstance(hid, str) and isinstance(entry, dict):
            result[hid] = dict(entry)
    return result


def _write_token_store(store_path: Path, records: dict[str, dict[str, Any]]) -> None:
    _ensure_secure_store_dir(store_path)
    atomic_json_write(store_path, records, indent=2, mode=0o600, fsync_dir=True)
    if os.name == "posix":
        try:
            os.chmod(store_path, 0o600)
        except OSError:
            pass


def create_host_token(
    store_path: str | Path,
    host_id: str,
    *,
    allowed_tools: Optional[Iterable[str]] = None,
    force: bool = False,
    audit_logger: Optional[logging.Logger] = None,
    allow_session_leases: bool = False,
    session_allowed_tools: Optional[Iterable[str]] = None,
) -> dict[str, Any]:
    """Create (or atomically rotate with ``force=True``) a per-host Bearer token.

    Generates a 256-bit random token (``secrets.token_urlsafe(32)``), persists ONLY its
    SHA-256 hex digest into ``store_path`` with mode ``0600`` (parent ``0700``), and emits
    a redacted audit log entry. ``local`` is written from the live host check. There is
    no local switch. Returns the one-time plaintext ``token`` plus non-secret metadata.
    """
    path = Path(store_path)
    hid = _validate_host_id(host_id)
    _reject_reserved_stdio(hid)
    tools = _validate_allowed_tools(allowed_tools)
    local_bit = live_is_local_t3_target(hid)
    flag = allow_session_leases is True
    if flag and not local_bit:
        raise ValueError("session leases require a local host")
    if session_allowed_tools is None:
        session_tools = list(SESSION_TOOL_ORDER) if flag else []
    else:
        session_tools = _validate_session_subset(session_allowed_tools)
    with _token_store_lock(path):
        records = _read_raw_token_store(path)
        existing = records.get(hid)
        replaced = False
        if existing is not None and not bool(existing.get("revoked", False)):
            if not force:
                raise HostTokenExistsError(
                    f"Active token already exists for host_id={hid!r}; pass force=True to rotate"
                )
            replaced = True

        plaintext = secrets.token_urlsafe(32)
        digest = _hash_token(plaintext)
        created_at = _utc_now_iso()
        records[hid] = {
            "sha256": digest,
            "allowed_tools": tools,
            "created_at": created_at,
            "revoked": False,
            "local": local_bit,
            "allow_session_leases": flag,
            "session_allowed_tools": session_tools,
        }
        _write_token_store(path, records)
    _emit_audit_event(
        audit_logger,
        {
            "action": "token_create",
            "allowed_tools": tools,
            "host_id": hid,
            "replaced": replaced,
            "timestamp": created_at,
        },
    )
    return {
        "token": plaintext,
        "host_id": hid,
        "allowed_tools": list(tools),
        "created_at": created_at,
        "revoked": False,
        "replaced": replaced,
        "local": local_bit,
        "allow_session_leases": flag,
        "session_allowed_tools": list(session_tools),
    }


def update_host_token(
    store_path: str | Path,
    host_id: str,
    *,
    allow_session_leases: bool | None = None,
    session_allowed_tools: Optional[Iterable[str]] = None,
    audit_logger: Optional[logging.Logger] = None,
) -> dict[str, Any]:
    """Update session-lease fields for an active row. Does not rotate the secret."""
    del audit_logger  # reserved for callers; the secret and hash are never logged here
    path = Path(store_path)
    hid = _validate_host_id(host_id)
    _reject_reserved_stdio(hid)
    local_bit = live_is_local_t3_target(hid)
    with _token_store_lock(path):
        records = _read_raw_token_store(path)
        if hid not in records:
            raise KeyError(f"No token entry found for host_id={hid!r}")
        entry = dict(records[hid])
        if bool(entry.get("revoked", False)):
            raise ValueError(f"Token for host_id={hid!r} is revoked")
        if allow_session_leases is None:
            flag = entry.get("allow_session_leases") is True
        else:
            flag = allow_session_leases is True
        if flag and not local_bit:
            raise ValueError("session leases require a local host")
        if session_allowed_tools is not None:
            chosen: Any = _validate_session_subset(session_allowed_tools)
        else:
            stored = entry.get("session_allowed_tools", _MISSING)
            stored_is_list = isinstance(stored, list) and all(
                isinstance(item, str) for item in stored
            )
            if flag and not stored_is_list:
                chosen = list(SESSION_TOOL_ORDER)
            elif "session_allowed_tools" in entry:
                chosen = entry["session_allowed_tools"]
            else:
                chosen = []
        entry["local"] = bool(local_bit)
        entry["allow_session_leases"] = flag
        entry["session_allowed_tools"] = chosen
        records[hid] = entry
        _write_token_store(path, records)
    return {
        "host_id": hid,
        "created_at": entry.get("created_at"),
        "allowed_tools": list(entry.get("allowed_tools") or []),
        "revoked": False,
        "local": bool(local_bit),
        "allow_session_leases": flag,
        "session_allowed_tools": _stored_session_names(chosen),
    }


def revoke_host_token(
    store_path: str | Path,
    host_id: str,
    *,
    audit_logger: Optional[logging.Logger] = None,
) -> dict[str, Any]:
    """Mark *host_id*'s token entry ``revoked: true`` atomically, preserving audit history."""
    path = Path(store_path)
    hid = _validate_host_id(host_id)
    with _token_store_lock(path):
        records = _read_raw_token_store(path)
        if hid not in records:
            raise KeyError(f"No token entry found for host_id={hid!r}")
        entry = dict(records[hid])
        revoked_at = _utc_now_iso()
        entry["revoked"] = True
        entry["revoked_at"] = revoked_at
        records[hid] = entry
        _write_token_store(path, records)
    _emit_audit_event(
        audit_logger,
        {
            "action": "token_revoke",
            "host_id": hid,
            "timestamp": revoked_at,
        },
    )
    return {
        "host_id": hid,
        "created_at": entry.get("created_at"),
        "allowed_tools": list(entry.get("allowed_tools") or []),
        "revoked": True,
        "revoked_at": revoked_at,
    }


def list_host_tokens(store_path: str | Path) -> list[dict[str, Any]]:
    """Return non-secret metadata for all host token entries (never hashes or plaintext tokens)."""
    path = Path(store_path)
    records = _read_raw_token_store(path)
    items: list[dict[str, Any]] = []
    for hid in sorted(records):
        entry = records[hid]
        items.append(
            {
                "host_id": hid,
                "created_at": entry.get("created_at"),
                "allowed_tools": list(entry.get("allowed_tools") or []),
                "revoked": bool(entry.get("revoked", False)),
                "revoked_at": entry.get("revoked_at"),
                "local": _json_bool(entry.get("local")),
                "allow_session_leases": _json_bool(entry.get("allow_session_leases")),
                "session_allowed_tools": _stored_session_names(
                    entry.get("session_allowed_tools")
                ),
            }
        )
    return items


class HostTokenStore:
    """Thread-safe, hot-reloading store of hashed per-host Bearer tokens.

    Reloads automatically when the backing file's ``(mtime_ns, size, ino)`` changes or
    when ``SIGHUP`` / ``mark_reload_needed()`` triggers an explicit reload.
    """

    def __init__(self, store_path: str | Path) -> None:
        self.store_path = Path(store_path)
        self._lock = threading.RLock()
        self._active_records: tuple[HostTokenRecord, ...] = ()
        self._last_stat: Optional[tuple[int, int, int]] = None
        self._force_reload: bool = True
        self._reload_count: int = 0
        self._sighup_count: int = 0
        self._prev_sighup_handler: Any = None
        self._sighup_installed: bool = False
        self.reload()

    @property
    def reload_count(self) -> int:
        with self._lock:
            return self._reload_count

    @property
    def sighup_count(self) -> int:
        with self._lock:
            return self._sighup_count

    def mark_reload_needed(self) -> None:
        self._force_reload = True

    def _handle_sighup(self, signum: int, frame: Any) -> None:
        self._sighup_count += 1
        self._force_reload = True
        prev = self._prev_sighup_handler
        if callable(prev):
            try:
                prev(signum, frame)
            except Exception:
                pass

    def install_sighup_handler(self) -> bool:
        """Install a POSIX ``SIGHUP`` handler that triggers immediate store reload."""
        if not hasattr(signal, "SIGHUP"):
            return False
        if threading.current_thread() is not threading.main_thread():
            return False
        with self._lock:
            if self._sighup_installed:
                return True
            self._prev_sighup_handler = signal.getsignal(signal.SIGHUP)
            signal.signal(signal.SIGHUP, self._handle_sighup)
            self._sighup_installed = True
            return True

    def uninstall_sighup_handler(self) -> None:
        if not hasattr(signal, "SIGHUP"):
            return
        if threading.current_thread() is not threading.main_thread():
            return
        with self._lock:
            if not self._sighup_installed:
                return
            signal.signal(signal.SIGHUP, self._prev_sighup_handler)
            self._prev_sighup_handler = None
            self._sighup_installed = False

    def _stat_key(self) -> Optional[tuple[int, int, int]]:
        try:
            st = self.store_path.stat()
        except OSError:
            return None
        return (st.st_mtime_ns, st.st_size, st.st_ino)

    def reload(self) -> int:
        """Unconditionally reload active token hashes from disk. Fail closed on error."""
        with self._lock:
            self._force_reload = False
            stat_key = self._stat_key()
            self._last_stat = stat_key
            self._reload_count += 1
            if stat_key is None:
                self._active_records = ()
                return 0
            warn_if_credential_file_broadly_readable(
                self.store_path, label="hermes-tools token store", log=logger
            )
            try:
                raw = _read_raw_token_store(self.store_path)
            except Exception:
                logger.warning(
                    "Failed to parse hermes-tools token store at %s; failing closed",
                    self.store_path,
                )
                self._active_records = ()
                return 0

            active: list[HostTokenRecord] = []
            for hid, entry in sorted(raw.items()):
                if bool(entry.get("revoked", False)):
                    continue
                digest = entry.get("sha256")
                if not isinstance(digest, str) or not _SHA256_HEX_RE.fullmatch(digest.lower()):
                    logger.warning("Ignoring malformed token hash for host_id=%s", hid)
                    continue
                raw_tools = entry.get("allowed_tools")
                if isinstance(raw_tools, list):
                    allowed = frozenset(t for t in raw_tools if isinstance(t, str) and t in HTTP_EXPOSED_TOOLS)
                else:
                    allowed = HTTP_EXPOSED_TOOLS
                if not allowed:
                    continue
                if "session_allowed_tools" not in entry:
                    session_tools: tuple[str, ...] | None = None
                else:
                    raw_session = entry.get("session_allowed_tools")
                    if isinstance(raw_session, list) and all(
                        isinstance(item, str) for item in raw_session
                    ):
                        session_tools = tuple(raw_session)
                    else:
                        session_tools = ()
                active.append(
                    HostTokenRecord(
                        host_id=hid,
                        sha256=digest.lower(),
                        allowed_tools=allowed,
                        created_at=str(entry.get("created_at") or ""),
                        revoked=False,
                        local=_json_bool(entry.get("local")),
                        allow_session_leases=_json_bool(
                            entry.get("allow_session_leases")
                        ),
                        session_allowed_tools=session_tools,
                    )
                )
            self._active_records = tuple(active)
            return len(self._active_records)

    def maybe_reload(self) -> bool:
        """Reload from disk if ``SIGHUP`` fired or file stat changed."""
        if self._force_reload or self._stat_key() != self._last_stat:
            self.reload()
            return True
        return False

    def verify(self, token: str) -> Optional[HostTokenRecord]:
        """Verify *token* via constant-time full scan across all non-revoked hashes.

        Never exits early on a match so timing does not reveal record position or host_id.
        """
        self.maybe_reload()
        if not isinstance(token, str) or not token:
            hmac.compare_digest(_DUMMY_SHA256, _DUMMY_SHA256)
            return None
        candidate = _hash_token(token)
        with self._lock:
            records = self._active_records
        if not records:
            hmac.compare_digest(candidate, _DUMMY_SHA256)
            return None
        matched: Optional[HostTokenRecord] = None
        for record in records:
            if hmac.compare_digest(candidate, record.sha256):
                matched = record
        return matched


# ---------------------------------------------------------------------------
# Sliding-window rate limiter & per-token concurrency tracker
# ---------------------------------------------------------------------------


class _SlidingWindowCounter:
    """Per-key sliding-window event tracker."""

    def __init__(self, limit: int, window_s: float, *, clock: Callable[[], float] = time.monotonic) -> None:
        self.limit = max(1, int(limit))
        self.window_s = max(0.001, float(window_s))
        self._clock = clock
        self._events: dict[str, deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()

    def _prune(self, dq: deque[float], now: float) -> None:
        cutoff = now - self.window_s
        while dq and dq[0] <= cutoff:
            dq.popleft()

    def is_limited(self, key: str) -> tuple[bool, float]:
        now = self._clock()
        with self._lock:
            dq = self._events.get(key)
            if not dq:
                return False, 0.0
            self._prune(dq, now)
            if not dq:
                self._events.pop(key, None)
                return False, 0.0
            if len(dq) >= self.limit:
                retry_after = max(0.0, (dq[0] + self.window_s) - now)
                return True, retry_after
            return False, 0.0

    def record(self, key: str) -> int:
        now = self._clock()
        with self._lock:
            dq = self._events[key]
            self._prune(dq, now)
            dq.append(now)
            return len(dq)

    def check_and_record(self, key: str) -> tuple[bool, float]:
        """Return ``(allowed, retry_after_s)`` atomically."""
        now = self._clock()
        with self._lock:
            dq = self._events[key]
            self._prune(dq, now)
            if len(dq) >= self.limit:
                retry_after = max(0.0, (dq[0] + self.window_s) - now)
                return False, retry_after
            dq.append(now)
            return True, 0.0


# ---------------------------------------------------------------------------
# Per-tool parameter guards & vision_analyze / web_extract SSRF protection
# ---------------------------------------------------------------------------


def _normalize_and_check_tool_params(tool_name: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
    """Enforce frozen per-tool parameter whitelist and strip unset ``None`` values."""
    allowed = HTTP_TOOL_ALLOWED_PARAMS.get(tool_name)
    if allowed is None or tool_name not in HTTP_EXPOSED_TOOLS:
        raise ValueError(f"Tool {tool_name!r} is not permitted on the HTTP surface")
    extra = sorted(k for k in arguments.keys() if k not in allowed)
    if extra:
        raise ValueError(
            f"Disallowed parameter(s) for {tool_name}: {', '.join(extra)}"
        )
    return {k: v for k, v in arguments.items() if v is not None}


async def validate_http_vision_image_url(image_url: Any) -> str:
    """Validate ``vision_analyze.image_url`` for the authenticated HTTP surface.

    Parses the URL case-insensitively with ``urllib.parse.urlsplit`` and accepts ONLY
    ``http``, ``https``, or ``data`` schemes (blocking ``file://``, absolute paths, ``~``,
    and relative paths). For ``http`` / ``https`` targets, validates destination safety
    through ``tools.web_tools.async_is_safe_url``.
    """
    if not isinstance(image_url, str) or not image_url.strip():
        raise ValueError("image_url must be a non-empty http, https, or data URL")
    raw = image_url.strip()
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in raw):
        raise ValueError("image_url contains disallowed control characters")
    try:
        parsed = urlsplit(raw)
    except ValueError as exc:
        raise ValueError("Invalid image_url syntax") from exc

    scheme = (parsed.scheme or "").lower()
    if scheme not in {"http", "https", "data"}:
        raise ValueError(
            "image_url scheme must be http, https, or data (local paths and file:// URIs are blocked)"
        )

    if scheme == "data":
        rest = raw[len(parsed.scheme) + 1 :]
        if "," not in rest:
            raise ValueError("Invalid data: URL (missing comma separator)")
        return "data:" + rest

    if not parsed.hostname:
        raise ValueError("image_url must include a valid host")
    normalized = urlunsplit((scheme, parsed.netloc, parsed.path, parsed.query, parsed.fragment))
    from tools.web_tools import async_is_safe_url

    if not await async_is_safe_url(normalized):
        raise ValueError("Blocked image_url targeting a private, internal, or unsafe address")
    return normalized


def _validate_skill_view_args(cleaned: dict[str, Any]) -> dict[str, Any]:
    file_path = cleaned.get("file_path")
    if file_path is None:
        return cleaned
    if not isinstance(file_path, str) or "\x00" in file_path:
        raise ValueError("Invalid skill_view file_path")
    from utils.path_safety import has_traversal_component

    if (
        file_path.startswith(("/", "\\", "~"))
        or has_traversal_component(file_path)
        or (len(file_path) >= 2 and file_path[1] == ":")
    ):
        raise ValueError("Path traversal or absolute file_path is not allowed in skill_view")
    return cleaned


async def _validate_web_extract_args(cleaned: dict[str, Any]) -> dict[str, Any]:
    urls = cleaned.get("urls")
    if not isinstance(urls, list) or not urls:
        raise ValueError("web_extract requires a non-empty list of URLs")
    from tools.web_tools import async_is_safe_url

    for entry in urls:
        if not isinstance(entry, str) or not entry.strip():
            raise ValueError("web_extract URLs must be non-empty strings")
        parsed = urlsplit(entry.strip())
        if (parsed.scheme or "").lower() not in {"http", "https"} or not parsed.hostname:
            raise ValueError("web_extract URLs must use http or https with a valid host")
        if not await async_is_safe_url(entry.strip()):
            raise ValueError("Blocked web_extract URL targeting a private, internal, or unsafe address")
    return cleaned


# ---------------------------------------------------------------------------
# MCP Server builder (strictly filtered to HTTP_EXPOSED_TOOLS)
# ---------------------------------------------------------------------------


def _filter_schema_properties(tool_name: str, params_schema: Optional[dict[str, Any]]) -> dict[str, Any]:
    allowed = HTTP_TOOL_ALLOWED_PARAMS[tool_name]
    raw_props = (params_schema or {}).get("properties") or {}
    props: dict[str, Any] = {}
    for pname, pspec in raw_props.items():
        if pname not in allowed:
            continue
        spec_copy = dict(pspec) if isinstance(pspec, dict) else {}
        if tool_name == "vision_analyze" and pname == "image_url":
            spec_copy["description"] = "Image URL (http/https) or data: URL to load."
        props[pname] = spec_copy
    raw_required = (params_schema or {}).get("required") or []
    required = [r for r in raw_required if r in allowed]
    return {"type": "object", "properties": props, "required": required}


def _default_tool_defs() -> dict[str, dict[str, Any]]:
    from model_tools import get_tool_definitions
    from tools.registry import registry

    all_defs: dict[str, dict[str, Any]] = {}
    for td in get_tool_definitions(quiet_mode=True) or []:
        if isinstance(td, dict) and td.get("type") == "function":
            fn = td["function"]
            name = fn.get("name")
            if isinstance(name, str) and name in HTTP_EXPOSED_TOOLS:
                all_defs[name] = fn
    # Ensure every tool in the frozen allowlist keeps a deterministic schema even if
    # an optional provider credential is not yet configured in the host environment.
    for name in HTTP_EXPOSED_TOOLS_ORDERED:
        if name not in all_defs:
            entry = registry._tools.get(name)
            if entry is not None and isinstance(getattr(entry, "schema", None), dict):
                all_defs[name] = entry.schema
    return all_defs


def build_http_mcp_server(
    *,
    call_timeout_s: float = DEFAULT_CALL_TIMEOUT_S,
    max_response_bytes: int = DEFAULT_MAX_RESPONSE_BYTES,
    tool_dispatcher: Optional[Callable[[str, dict[str, Any]], Any]] = None,
    tool_defs: Optional[Mapping[str, dict[str, Any]]] = None,
    broker: Any = None,
) -> Any:
    """Create the Streamable HTTP MCP server.

    Slice 1 tools are always registered. Session tools and the session context
    resource are registered only when an in-process broker is attached.
    """
    try:
        from mcp.server import MCPServer
        from mcp.server.mcpserver.exceptions import ToolError
        from mcp.types import CallToolResult, TextContent
    except ImportError as exc:  # pragma: no cover - install hint
        raise ImportError(f"hermes-tools HTTP server requires the 'mcp' package: {exc}") from exc

    if tool_dispatcher is None:
        from model_tools import handle_function_call

        def _default_dispatch(name: str, args: dict[str, Any]) -> Any:
            return handle_function_call(name, args)

        dispatch_fn = _default_dispatch
    else:
        dispatch_fn = tool_dispatcher

    resolved_defs = dict(tool_defs) if tool_defs is not None else _default_tool_defs()

    def _dispatch_lock(agent: Any) -> threading.Lock:
        current = getattr(agent, "_delegated_mcp_dispatch_lock", None)
        if type(current) is threading.Lock:
            return current
        created = threading.Lock()
        try:
            stored = agent.__dict__.setdefault("_delegated_mcp_dispatch_lock", created)
        except Exception:
            agent._delegated_mcp_dispatch_lock = created
            return created
        if type(stored) is threading.Lock:
            return stored
        return created

    async def _session_call_text(name: str, arguments: dict[str, Any]) -> str:
        record = _CURRENT_AUTH_RECORD.get()
        if record is None or name not in effective_session_tools(record):
            return _session_error(name, "lease_rejected")
        if _CURRENT_LEASE_OVERLONG.get():
            return _session_error(name, "lease_rejected")
        header = _CURRENT_LEASE_HEADER.get()
        if not header:
            return _session_error(name, "lease_required")
        if len(header) > 128:
            return _session_error(name, "lease_rejected")
        try:
            lease = broker.validate_lease(header, expected_host_id=record.host_id)
        except Exception:
            return _session_error(name, "lease_rejected")
        agent = lease.agent_ref()
        if agent is None:
            return _session_error(name, "lease_revoked")
        lock = _dispatch_lock(agent)

        def _under_lock() -> str:
            from agent.transports.delegated_mcp_tools import invoke_session_tool

            lock.acquire()
            try:
                try:
                    broker.validate_lease(header, expected_host_id=record.host_id)
                except Exception:
                    return _session_error(name, "lease_revoked")
                produced = invoke_session_tool(name, arguments, lease)
            finally:
                lock.release()
            if isinstance(produced, str):
                return produced
            return json.dumps(produced, ensure_ascii=False)

        text = await asyncio.wait_for(
            asyncio.to_thread(_under_lock), timeout=call_timeout_s
        )
        return _scrub_public_text(text)

    class _FilteredHTTPMCPServer(MCPServer):
        async def list_tools(self) -> list[Any]:
            tools = await super().list_tools()
            by_name = {tool.name: tool for tool in tools}
            record = _CURRENT_AUTH_RECORD.get()
            if record is None:
                return []
            names = [
                name
                for name in HTTP_EXPOSED_TOOLS_ORDERED
                if name in record.allowed_tools and name in by_name
            ]
            if broker is not None and session_leases_enabled(record.host_id, record):
                names.extend(
                    name
                    for name in effective_session_tools(record)
                    if name in by_name
                )
            return [by_name[name] for name in names]

        async def list_resources(self) -> list[Any]:
            resources = await super().list_resources()
            record = _CURRENT_AUTH_RECORD.get()
            visible = (
                broker is not None
                and record is not None
                and session_leases_enabled(record.host_id, record)
            )
            if visible:
                return resources
            return [
                item
                for item in resources
                if str(item.uri) != _SESSION_CONTEXT_URI
            ]

        async def call_tool(
            self, name: str, arguments: dict[str, Any], context: Any = None
        ) -> Any:
            record = _CURRENT_AUTH_RECORD.get()
            if record is None:
                raise ToolError("Unauthorized")
            if name in HTTP_EXPOSED_TOOLS:
                if name not in record.allowed_tools:
                    raise ToolError(f"Tool {name!r} is not permitted for this token")
                try:
                    _normalize_and_check_tool_params(name, arguments or {})
                except ValueError as exc:
                    raise ToolError(_scrub_public_text(str(exc))) from exc
                return await super().call_tool(name, arguments, context)
            if broker is not None and name in SESSION_TOOL_ORDER:
                try:
                    text = await _session_call_text(name, arguments or {})
                except TimeoutError as exc:
                    raise ToolError(
                        f"Tool {name} timed out after {call_timeout_s:g}s"
                    ) from exc
                encoded = text.encode("utf-8")
                if len(encoded) > max_response_bytes:
                    raise ToolError(
                        f"Tool {name} response exceeded {max_response_bytes} byte limit"
                    )
                if _is_public_session_error(text):
                    raise ToolError(text)
                return CallToolResult(
                    content=[TextContent(type="text", text=text)],
                    is_error=False,
                )
            raise ToolError(f"Tool {name!r} is not permitted for this token")

    mcp = _FilteredHTTPMCPServer(
        HERMES_TOOLS_MCP_SERVER_NAME,
        instructions=HTTP_SERVER_INSTRUCTIONS,
    )

    def _make_handler(tool_name: str, description: str):
        async def _dispatch(**kwargs: Any) -> str:
            record = _CURRENT_AUTH_RECORD.get()
            if record is None or tool_name not in HTTP_EXPOSED_TOOLS or tool_name not in record.allowed_tools:
                raise ToolError(f"Tool {tool_name!r} is not permitted for this token")
            try:
                cleaned = _normalize_and_check_tool_params(tool_name, kwargs)
                if tool_name == "vision_analyze":
                    cleaned["image_url"] = await validate_http_vision_image_url(
                        cleaned.get("image_url")
                    )
                elif tool_name == "web_extract":
                    cleaned = await _validate_web_extract_args(cleaned)
                elif tool_name == "skill_view":
                    cleaned = _validate_skill_view_args(cleaned)
            except ValueError as exc:
                raise ToolError(_scrub_public_text(str(exc))) from exc

            async def _invoke() -> Any:
                if inspect.iscoroutinefunction(dispatch_fn):
                    return await dispatch_fn(tool_name, cleaned)
                res = await asyncio.to_thread(dispatch_fn, tool_name, cleaned)
                if inspect.isawaitable(res):
                    return await res
                return res

            try:
                result = await asyncio.wait_for(_invoke(), timeout=call_timeout_s)
            except TimeoutError as exc:
                raise ToolError(f"Tool {tool_name} timed out after {call_timeout_s:g}s") from exc
            except ToolError:
                raise
            except Exception as exc:
                logger.warning("HTTP tool %s raised %s", tool_name, type(exc).__name__)
                raise ToolError(
                    _scrub_public_text(f"Tool {tool_name} execution failed")
                ) from exc

            text = result if isinstance(result, str) else json.dumps(result, ensure_ascii=False)
            encoded = text.encode("utf-8")
            if len(encoded) > max_response_bytes:
                raise ToolError(
                    f"Tool {tool_name} response exceeded {max_response_bytes} byte limit"
                )
            return text

        _dispatch.__name__ = tool_name
        _dispatch.__doc__ = description
        return _dispatch

    from agent.transports.mcp_schema import register_passthrough_tool

    registered: list[str] = []
    for name in HTTP_EXPOSED_TOOLS_ORDERED:
        spec = resolved_defs.get(name)
        if spec is None:
            logger.warning("HTTP allowlisted tool %s missing from tool definitions", name)
            continue
        description = spec.get("description") or f"Hermes {name} tool"
        filtered_schema = _filter_schema_properties(name, spec.get("parameters"))
        handler = _make_handler(name, description)
        register_passthrough_tool(
            mcp,
            name=name,
            description=description,
            parameters=filtered_schema,
            handler=handler,
        )
        mcp._tool_manager._tools[name].is_async = True
        registered.append(name)

    if broker is not None:
        from agent.transports.delegated_mcp_tools import register_session_tools

        scratch = MCPServer("hermes-session-spec")
        register_session_tools(scratch)

        for session_name in SESSION_TOOL_ORDER:
            spec_tool = scratch._tool_manager._tools[session_name]
            parameters = spec_tool.parameters
            if not isinstance(parameters, dict):
                parameters = dict(parameters)

            async def _session_stub(
                _name: str = session_name, **_kwargs: Any
            ) -> str:
                raise ToolError(f"Tool {_name!r} is not permitted for this token")

            register_passthrough_tool(
                mcp,
                name=session_name,
                description=spec_tool.description or session_name,
                parameters=parameters,
                handler=_session_stub,
            )
            mcp._tool_manager._tools[session_name].is_async = True

        @mcp.resource(_SESSION_CONTEXT_URI, mime_type="application/json")
        async def read_session_context() -> str:
            return await _session_call_text("session_context", {})

    _lowlevel = mcp._lowlevel_server
    _original_init = _lowlevel.create_initialization_options

    def _create_initialization_options(*args: Any, **kwargs: Any) -> Any:
        opts = _original_init(*args, **kwargs)
        record = _CURRENT_AUTH_RECORD.get()
        instructions = HTTP_SERVER_INSTRUCTIONS
        if (
            broker is not None
            and record is not None
            and session_leases_enabled(record.host_id, record)
        ):
            instructions = f"{HTTP_SERVER_INSTRUCTIONS} {_SESSION_SENTENCE}"
        return opts.model_copy(update={"instructions": instructions})

    _lowlevel.create_initialization_options = _create_initialization_options

    logger.info(
        "hermes-tools HTTP MCP server registered %d/%d tools: %s",
        len(registered),
        len(HTTP_EXPOSED_TOOLS),
        ", ".join(registered),
    )
    return mcp


# ---------------------------------------------------------------------------
# ASGI security middleware (header/body/Host/Origin/auth/rate/concurrency/audit)
# ---------------------------------------------------------------------------


def _is_loopback_ip(raw_ip: str) -> bool:
    try:
        return ipaddress.ip_address(raw_ip).is_loopback
    except ValueError:
        return False


def resolve_source_ip(
    scope: Mapping[str, Any],
    headers: Mapping[str, str],
    *,
    trusted_proxy_loopback: bool = False,
) -> str:
    """Resolve client source IP for throttling and audit logs.

    Uses the socket peer IP unless ``trusted_proxy_loopback=True`` AND the socket peer is
    loopback, in which case returns the rightmost untrusted (non-loopback) IP in
    ``X-Forwarded-For``.
    """
    client = scope.get("client")
    peer_ip = str(client[0]) if client and client[0] else "unknown"
    if not trusted_proxy_loopback or not _is_loopback_ip(peer_ip):
        return peer_ip
    xff = headers.get("x-forwarded-for", "")
    if not xff:
        return peer_ip
    parts = [p.strip() for p in xff.split(",") if p.strip()]
    for candidate in reversed(parts):
        try:
            ip = ipaddress.ip_address(candidate)
        except ValueError:
            continue
        if not ip.is_loopback:
            return str(ip)
    return peer_ip


def _extract_rpc_audit_metadata(body: bytes) -> tuple[Optional[str], Optional[str], int]:
    """Extract ONLY non-secret metadata ``(method, tool_name, arg_bytes)`` from JSON-RPC body."""
    if not body:
        return None, None, 0
    try:
        parsed = json.loads(body.decode("utf-8"))
    except Exception:
        return None, None, 0
    if not isinstance(parsed, dict):
        return None, None, 0
    method = parsed.get("method")
    method_str = method[:MAX_AUDIT_METHOD_LEN] if isinstance(method, str) else None
    tool_name: Optional[str] = None
    arg_bytes = 0
    params = parsed.get("params")
    if isinstance(params, dict):
        if method_str == "tools/call":
            raw_name = params.get("name")
            if isinstance(raw_name, str):
                tool_name = raw_name[:MAX_AUDIT_TOOL_NAME_LEN]
            if "arguments" in params and params["arguments"] is not None:
                try:
                    arg_bytes = len(
                        json.dumps(params["arguments"], separators=(",", ":")).encode("utf-8")
                    )
                except Exception:
                    arg_bytes = 0
    return method_str, tool_name, arg_bytes


def _response_has_mcp_error(body: bytes) -> bool:
    if not body:
        return False
    try:
        parsed = json.loads(body.decode("utf-8"))
    except Exception:
        return False
    if not isinstance(parsed, dict):
        return False
    if "error" in parsed and parsed["error"] is not None:
        return True
    result = parsed.get("result")
    if isinstance(result, dict) and bool(result.get("isError", False)):
        return True
    return False


class HermesToolsHTTPASGI:
    """Defense-in-depth ASGI wrapper for the stateless Streamable HTTP MCP app."""

    def __init__(
        self,
        app: Any,
        *,
        token_store: HostTokenStore,
        allowed_hosts: Sequence[str],
        max_body_bytes: int = DEFAULT_MAX_BODY_BYTES,
        max_header_bytes: int = DEFAULT_MAX_HEADER_BYTES,
        max_header_count: int = DEFAULT_MAX_HEADER_COUNT,
        max_response_bytes: int = DEFAULT_MAX_RESPONSE_BYTES,
        auth_failure_max: int = DEFAULT_AUTH_FAILURE_MAX,
        auth_failure_window_s: float = DEFAULT_AUTH_FAILURE_WINDOW_S,
        rate_limit_max: int = DEFAULT_RATE_LIMIT_MAX,
        rate_limit_window_s: float = DEFAULT_RATE_LIMIT_WINDOW_S,
        max_concurrency_per_token: int = DEFAULT_MAX_CONCURRENCY_PER_TOKEN,
        trusted_proxy_loopback: bool = False,
        audit_logger: Optional[logging.Logger] = None,
        audit_log_path: Optional[str | Path] = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.app = app
        self.token_store = token_store
        self.allowed_hosts = frozenset(h.lower() for h in allowed_hosts)
        self.max_body_bytes = max(1, int(max_body_bytes))
        self.max_header_bytes = max(1, int(max_header_bytes))
        self.max_header_count = max(1, int(max_header_count))
        self.max_response_bytes = max(1, int(max_response_bytes))
        self.max_concurrency_per_token = max(1, int(max_concurrency_per_token))
        self.trusted_proxy_loopback = bool(trusted_proxy_loopback)
        self.audit_logger = _ensure_audit_logger(audit_logger, audit_log_path=audit_log_path)
        self._clock = clock
        self._auth_failures = _SlidingWindowCounter(
            auth_failure_max, auth_failure_window_s, clock=clock
        )
        self._token_rate = _SlidingWindowCounter(
            rate_limit_max, rate_limit_window_s, clock=clock
        )
        self._in_flight: dict[str, int] = defaultdict(int)
        self._in_flight_lock = threading.Lock()

    async def _send_json(
        self,
        scope: MutableMapping[str, Any],
        receive: Any,
        send: Any,
        payload: dict[str, Any],
        status_code: int,
        headers: Optional[dict[str, str]] = None,
    ) -> None:
        from starlette.responses import JSONResponse

        resp = JSONResponse(payload, status_code=status_code, headers=headers)
        await resp(scope, receive, send)

    def _audit(
        self,
        *,
        source_ip: str,
        host_id: Optional[str],
        method: Optional[str],
        tool_name: Optional[str],
        arg_bytes: int,
        ok: bool,
        status_code: int,
        started: float,
        correlation: Optional[str] = None,
    ) -> None:
        duration_ms = round((self._clock() - started) * 1000.0, 2)
        bounded_method = method[:MAX_AUDIT_METHOD_LEN] if isinstance(method, str) else method
        bounded_tool = tool_name[:MAX_AUDIT_TOOL_NAME_LEN] if isinstance(tool_name, str) else tool_name
        event = {
            "arg_bytes": arg_bytes,
            "duration_ms": duration_ms,
            "host_id": host_id,
            "method": bounded_method,
            "ok": ok,
            "source_ip": source_ip,
            "status_code": status_code,
            "timestamp": _utc_now_iso(),
            "tool_name": bounded_tool,
        }
        if correlation:
            event["correlation"] = correlation
        _emit_audit_event(self.audit_logger, event)

    async def __call__(self, scope: MutableMapping[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        started = self._clock()
        correlation: Optional[str] = None
        http_method = str(scope.get("method") or "HTTP")
        raw_headers = scope.get("headers") or []
        client = scope.get("client")
        peer_ip = str(client[0]) if client and client[0] else "unknown"

        # 1. Header size & count cap (431) before parsing headers.
        total_header_bytes = sum(len(k) + len(v) + 4 for k, v in raw_headers)
        if len(raw_headers) > self.max_header_count or total_header_bytes > self.max_header_bytes:
            await self._send_json(
                scope, receive, send, {"error": "request_header_fields_too_large"}, 431
            )
            self._audit(
                source_ip=peer_ip,
                host_id=None,
                method=http_method,
                tool_name=None,
                arg_bytes=0,
                ok=False,
                status_code=431,
                correlation=correlation, started=started,
            )
            return

        headers: dict[str, str] = {}
        for raw_k, raw_v in raw_headers:
            k = raw_k.decode("latin-1").lower()
            v = raw_v.decode("latin-1")
            if k in headers:
                headers[k] = f"{headers[k]}, {v}"
            else:
                headers[k] = v

        source_ip = resolve_source_ip(
            scope, headers, trusted_proxy_loopback=self.trusted_proxy_loopback
        )
        lease_raw = headers.get("x-hermes-turn-lease", "")
        lease_overlong = bool(lease_raw) and len(lease_raw) > 128
        lease_value = "" if lease_overlong or not lease_raw else lease_raw
        if lease_value:
            correlation = hashlib.sha256(lease_value.encode("utf-8")).hexdigest()[:8]

        # 2. DNS rebinding defense: Host allowlist + empty Origin allowlist (421).
        host_hdr = headers.get("host", "").strip().lower()
        origin_hdr = headers.get("origin", "").strip()
        if not host_hdr or host_hdr not in self.allowed_hosts or origin_hdr:
            await self._send_json(
                scope, receive, send, {"error": "misdirected_request"}, 421
            )
            self._audit(
                source_ip=source_ip,
                host_id=None,
                method=http_method,
                tool_name=None,
                arg_bytes=0,
                ok=False,
                status_code=421,
                correlation=correlation, started=started,
            )
            return

        # 3. Per-source auth-failure throttle (429) before credential check.
        throttled, retry_after = self._auth_failures.is_limited(source_ip)
        if throttled:
            await self._send_json(
                scope,
                receive,
                send,
                {"error": "too_many_requests"},
                429,
                headers={"Retry-After": str(max(1, int(retry_after + 0.999)))},
            )
            self._audit(
                source_ip=source_ip,
                host_id=None,
                method=http_method,
                tool_name=None,
                arg_bytes=0,
                ok=False,
                status_code=429,
                correlation=correlation, started=started,
            )
            return

        # 4. Mandatory Authorization: Bearer <token> on ALL MCP methods before routing.
        auth_hdr = headers.get("authorization", "")
        presented_token = ""
        if auth_hdr.startswith("Bearer "):
            candidate = auth_hdr[len("Bearer ") :]
            if candidate and not any(ch.isspace() for ch in candidate):
                presented_token = candidate
        record = self.token_store.verify(presented_token)
        if record is None:
            self._auth_failures.record(source_ip)
            await self._send_json(scope, receive, send, {"error": "unauthorized"}, 401)
            self._audit(
                source_ip=source_ip,
                host_id=None,
                method=http_method,
                tool_name=None,
                arg_bytes=0,
                ok=False,
                status_code=401,
                correlation=correlation, started=started,
            )
            return

        # 5. Per-token sliding-window rate limit (429).
        rate_ok, rate_retry = self._token_rate.check_and_record(record.host_id)
        if not rate_ok:
            await self._send_json(
                scope,
                receive,
                send,
                {"error": "rate_limit_exceeded"},
                429,
                headers={"Retry-After": str(max(1, int(rate_retry + 0.999)))},
            )
            self._audit(
                source_ip=source_ip,
                host_id=record.host_id,
                method=http_method,
                tool_name=None,
                arg_bytes=0,
                ok=False,
                status_code=429,
                correlation=correlation, started=started,
            )
            return

        # 6. Streamed request body cap (413) — enforced on actual body chunks, not just Content-Length.
        cl_raw = headers.get("content-length")
        if cl_raw is not None:
            try:
                if int(cl_raw.strip()) > self.max_body_bytes:
                    await self._send_json(
                        scope, receive, send, {"error": "payload_too_large"}, 413
                    )
                    self._audit(
                        source_ip=source_ip,
                        host_id=record.host_id,
                        method=http_method,
                        tool_name=None,
                        arg_bytes=0,
                        ok=False,
                        status_code=413,
                        correlation=correlation, started=started,
                    )
                    return
            except ValueError:
                pass

        body_chunks = bytearray()
        received_http_request = False
        body_complete = False
        trailing_message: Optional[dict[str, Any]] = None
        while True:
            message = await receive()
            if message["type"] != "http.request":
                trailing_message = message
                break
            received_http_request = True
            chunk = message.get("body", b"")
            if len(body_chunks) + len(chunk) > self.max_body_bytes:
                await self._send_json(
                    scope, receive, send, {"error": "payload_too_large"}, 413
                )
                self._audit(
                    source_ip=source_ip,
                    host_id=record.host_id,
                    method=http_method,
                    tool_name=None,
                    arg_bytes=0,
                    ok=False,
                    status_code=413,
                    correlation=correlation, started=started,
                )
                return
            body_chunks.extend(chunk)
            if not message.get("more_body", False):
                body_complete = True
                break

        raw_body = bytes(body_chunks)
        rpc_method, tool_name, arg_bytes = _extract_rpc_audit_metadata(raw_body)
        audit_method = rpc_method or http_method

        # 7. Per-token concurrency cap (429).
        with self._in_flight_lock:
            current = self._in_flight[record.host_id]
            if current >= self.max_concurrency_per_token:
                concurrency_acquired = False
            else:
                self._in_flight[record.host_id] = current + 1
                concurrency_acquired = True

        if not concurrency_acquired:
            await self._send_json(
                scope, receive, send, {"error": "concurrency_limit_exceeded"}, 429
            )
            self._audit(
                source_ip=source_ip,
                host_id=record.host_id,
                method=audit_method,
                tool_name=tool_name,
                arg_bytes=arg_bytes,
                ok=False,
                status_code=429,
                correlation=correlation, started=started,
            )
            return

        # Replay buffered body to inner ASGI app & enforce response size cap.
        cached_messages: deque[dict[str, Any]] = deque()
        if received_http_request:
            cached_messages.append(
                {"type": "http.request", "body": raw_body, "more_body": not body_complete}
            )
        if trailing_message is not None:
            cached_messages.append(trailing_message)

        async def _replay_receive() -> dict[str, Any]:
            if cached_messages:
                return cached_messages.popleft()
            return await receive()

        response_start: Optional[dict[str, Any]] = None
        response_body = bytearray()
        response_overflow = False
        final_status = 500

        async def _capped_send(message: dict[str, Any]) -> None:
            nonlocal response_start, response_overflow, final_status
            msg_type = message["type"]
            if msg_type == "http.response.start":
                response_start = dict(message)
                final_status = int(message.get("status", 200))
                return
            if msg_type == "http.response.body":
                if response_overflow:
                    return
                chunk = message.get("body", b"")
                if len(response_body) + len(chunk) > self.max_response_bytes:
                    response_overflow = True
                    return
                response_body.extend(chunk)
                if not message.get("more_body", False):
                    assert response_start is not None
                    await send(response_start)
                    await send({"type": "http.response.body", "body": bytes(response_body), "more_body": False})
                return
            await send(message)

        ctx_token = _CURRENT_AUTH_RECORD.set(record)
        lease_ctx = _CURRENT_LEASE_HEADER.set(lease_value)
        over_ctx = _CURRENT_LEASE_OVERLONG.set(lease_overlong)
        bearer_ctx = _CURRENT_BEARER.set(presented_token)
        try:
            await self.app(scope, _replay_receive, _capped_send)
            if response_overflow:
                final_status = 502
                await self._send_json(
                    scope, _replay_receive, send, {"error": "response_too_large"}, 502
                )
        finally:
            _CURRENT_AUTH_RECORD.reset(ctx_token)
            _CURRENT_LEASE_HEADER.reset(lease_ctx)
            _CURRENT_LEASE_OVERLONG.reset(over_ctx)
            _CURRENT_BEARER.reset(bearer_ctx)
            with self._in_flight_lock:
                remaining = self._in_flight.get(record.host_id, 1) - 1
                if remaining <= 0:
                    self._in_flight.pop(record.host_id, None)
                else:
                    self._in_flight[record.host_id] = remaining

        ok = (200 <= final_status < 300) and not response_overflow and not _response_has_mcp_error(
            bytes(response_body)
        )
        self._audit(
            source_ip=source_ip,
            host_id=record.host_id,
            method=audit_method,
            tool_name=tool_name,
            arg_bytes=arg_bytes,
            ok=ok,
            status_code=final_status,
            correlation=correlation, started=started,
        )


def create_hermes_tools_http_app(
    *,
    host: str,
    port: int,
    token_store: HostTokenStore | str | Path,
    check_local_interface: bool = True,
    streamable_http_path: str = "/mcp",
    max_body_bytes: int = DEFAULT_MAX_BODY_BYTES,
    max_header_bytes: int = DEFAULT_MAX_HEADER_BYTES,
    max_header_count: int = DEFAULT_MAX_HEADER_COUNT,
    max_response_bytes: int = DEFAULT_MAX_RESPONSE_BYTES,
    call_timeout_s: float = DEFAULT_CALL_TIMEOUT_S,
    auth_failure_max: int = DEFAULT_AUTH_FAILURE_MAX,
    auth_failure_window_s: float = DEFAULT_AUTH_FAILURE_WINDOW_S,
    rate_limit_max: int = DEFAULT_RATE_LIMIT_MAX,
    rate_limit_window_s: float = DEFAULT_RATE_LIMIT_WINDOW_S,
    max_concurrency_per_token: int = DEFAULT_MAX_CONCURRENCY_PER_TOKEN,
    trusted_proxy_loopback: bool = False,
    audit_logger: Optional[logging.Logger] = None,
    audit_log_path: Optional[str | Path] = None,
    tool_dispatcher: Optional[Callable[[str, dict[str, Any]], Any]] = None,
    tool_defs: Optional[Mapping[str, dict[str, Any]]] = None,
    clock: Callable[[], float] = time.monotonic,
    broker: Any = None,
) -> tuple[HermesToolsHTTPASGI, Any, HostTokenStore]:
    """Validate bind settings and assemble the complete ASGI application.

    Returns ``(asgi_app, mcp_server, token_store)``.
    """
    canonical_host = validate_bind_host(host, check_local_interface=check_local_interface)
    if not isinstance(port, int) or isinstance(port, bool) or not (1 <= port <= 65535):
        raise ValueError(f"Invalid port: {port!r} (expected integer 1..65535)")

    from mcp.server.transport_security import TransportSecuritySettings

    store = token_store if isinstance(token_store, HostTokenStore) else HostTokenStore(token_store)
    allowed_hosts = build_allowed_hosts(canonical_host, port)
    transport_security = TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=allowed_hosts,
        allowed_origins=[],
    )
    mcp_server = build_http_mcp_server(
        call_timeout_s=call_timeout_s,
        max_response_bytes=max_response_bytes,
        tool_dispatcher=tool_dispatcher,
        tool_defs=tool_defs,
        broker=broker,
    )
    inner_app = mcp_server.streamable_http_app(
        streamable_http_path=streamable_http_path,
        json_response=True,
        stateless_http=True,
        max_request_body_size=max_body_bytes,
        transport_security=transport_security,
        host=canonical_host,
    )
    asgi_app = HermesToolsHTTPASGI(
        inner_app,
        token_store=store,
        allowed_hosts=allowed_hosts,
        max_body_bytes=max_body_bytes,
        max_header_bytes=max_header_bytes,
        max_header_count=max_header_count,
        max_response_bytes=max_response_bytes,
        auth_failure_max=auth_failure_max,
        auth_failure_window_s=auth_failure_window_s,
        rate_limit_max=rate_limit_max,
        rate_limit_window_s=rate_limit_window_s,
        max_concurrency_per_token=max_concurrency_per_token,
        trusted_proxy_loopback=trusted_proxy_loopback,
        audit_logger=audit_logger,
        audit_log_path=audit_log_path,
        clock=clock,
    )
    return asgi_app, mcp_server, store


def build_uvicorn_config(
    app: Any,
    *,
    host: str,
    port: int,
    limit_concurrency: int = DEFAULT_UVICORN_LIMIT_CONCURRENCY,
    max_header_bytes: int = DEFAULT_MAX_HEADER_BYTES,
    log_level: str = "warning",
) -> Any:
    """Create a hardened ``uvicorn.Config`` for the HTTP MCP server."""
    import uvicorn

    return uvicorn.Config(
        app,
        host=host,
        port=port,
        limit_concurrency=max(1, int(limit_concurrency)),
        log_level=log_level,
        access_log=False,
        proxy_headers=False,
        server_header=False,
        h11_max_incomplete_event_size=max(1024, int(max_header_bytes)),
    )


# ---------------------------------------------------------------------------
# Standalone CLI entry point
# ---------------------------------------------------------------------------


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m agent.transports.hermes_tools_http",
        description="Run the authenticated Hermes read-only tools Streamable HTTP MCP server.",
    )
    parser.add_argument("--host", required=True, help="Literal private/loopback IP to bind")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help=f"TCP port (default {DEFAULT_PORT})")
    parser.add_argument("--token-store", required=True, help="Path to hermes-tools-tokens.json (0600)")
    parser.add_argument("--path", default="/mcp", help="Streamable HTTP path (default /mcp)")
    parser.add_argument(
        "--trusted-proxy-loopback",
        action="store_true",
        help="Trust X-Forwarded-For only when socket peer is loopback",
    )
    parser.add_argument(
        "--limit-concurrency",
        type=int,
        default=DEFAULT_UVICORN_LIMIT_CONCURRENCY,
        help=f"Uvicorn max concurrent connections (default {DEFAULT_UVICORN_LIMIT_CONCURRENCY})",
    )
    parser.add_argument(
        "--max-concurrency-per-token",
        type=int,
        default=DEFAULT_MAX_CONCURRENCY_PER_TOKEN,
        help=f"Max concurrent calls per host token (default {DEFAULT_MAX_CONCURRENCY_PER_TOKEN})",
    )
    parser.add_argument(
        "--rate-limit-max",
        type=int,
        default=DEFAULT_RATE_LIMIT_MAX,
        help=f"Max requests per token per window (default {DEFAULT_RATE_LIMIT_MAX})",
    )
    parser.add_argument(
        "--call-timeout",
        type=float,
        default=DEFAULT_CALL_TIMEOUT_S,
        help=f"Per-tool-call timeout in seconds (default {DEFAULT_CALL_TIMEOUT_S})",
    )
    parser.add_argument(
        "--audit-log",
        default=None,
        help="Optional path to 0600 structured JSON audit log file (defaults to stderr)",
    )
    parser.add_argument("--verbose", "-v", action="store_true", help="Enable INFO logging")
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    """Entry point for ``python -m agent.transports.hermes_tools_http``."""
    parser = _build_arg_parser()
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.INFO if args.verbose else logging.WARNING,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    # Always guarantee INFO audit logging regardless of root log level / -v.
    audit_log = _ensure_audit_logger(audit_log_path=args.audit_log)
    os.environ.setdefault("HERMES_QUIET", "1")
    os.environ.setdefault("HERMES_REDACT_SECRETS", "true")

    try:
        canonical_host = validate_bind_host(args.host, check_local_interface=True)
        asgi_app, _mcp, store = create_hermes_tools_http_app(
            host=canonical_host,
            port=args.port,
            token_store=args.token_store,
            check_local_interface=True,
            streamable_http_path=args.path,
            call_timeout_s=args.call_timeout,
            rate_limit_max=args.rate_limit_max,
            max_concurrency_per_token=args.max_concurrency_per_token,
            trusted_proxy_loopback=args.trusted_proxy_loopback,
            audit_logger=audit_log,
            audit_log_path=args.audit_log,
        )
    except ImportError as exc:
        sys.stderr.write(f"hermes-tools HTTP server cannot start: {exc}\n")
        return 2
    except ValueError as exc:
        sys.stderr.write(f"hermes-tools HTTP configuration error: {exc}\n")
        return 2

    store.install_sighup_handler()
    try:
        import uvicorn

        config = build_uvicorn_config(
            asgi_app,
            host=canonical_host,
            port=args.port,
            limit_concurrency=args.limit_concurrency,
            log_level="info" if args.verbose else "warning",
        )
        server = uvicorn.Server(config)
        server.run()
    except KeyboardInterrupt:
        pass
    except Exception as exc:
        logger.exception("hermes-tools HTTP server crashed")
        sys.stderr.write(f"hermes-tools HTTP server error: {exc}\n")
        return 1
    finally:
        store.uninstall_sighup_handler()
    return 0


__all__ = [
    "DEFAULT_AUDIT_LOGGER_NAME",
    "DEFAULT_AUTH_FAILURE_MAX",
    "DEFAULT_AUTH_FAILURE_WINDOW_S",
    "DEFAULT_CALL_TIMEOUT_S",
    "DEFAULT_MAX_BODY_BYTES",
    "DEFAULT_MAX_CONCURRENCY_PER_TOKEN",
    "DEFAULT_MAX_HEADER_BYTES",
    "DEFAULT_MAX_HEADER_COUNT",
    "DEFAULT_MAX_RESPONSE_BYTES",
    "DEFAULT_PORT",
    "DEFAULT_RATE_LIMIT_MAX",
    "DEFAULT_RATE_LIMIT_WINDOW_S",
    "DEFAULT_UVICORN_LIMIT_CONCURRENCY",
    "HTTP_EXPOSED_TOOLS",
    "HTTP_EXPOSED_TOOLS_ORDERED",
    "HTTP_SERVER_INSTRUCTIONS",
    "HTTP_TOOL_ALLOWED_PARAMS",
    "MAX_AUDIT_METHOD_LEN",
    "MAX_AUDIT_TOOL_NAME_LEN",
    "SESSION_TOOL_ORDER",
    "HermesToolsHTTPASGI",
    "HostTokenExistsError",
    "HostTokenRecord",
    "HostTokenStore",
    "build_allowed_hosts",
    "build_http_mcp_server",
    "build_uvicorn_config",
    "create_hermes_tools_http_app",
    "create_host_token",
    "list_host_tokens",
    "live_is_local_t3_target",
    "main",
    "resolve_source_ip",
    "revoke_host_token",
    "session_leases_enabled",
    "update_host_token",
    "validate_bind_host",
    "validate_http_vision_image_url",
]


if __name__ == "__main__":
    sys.exit(main())
