"""Async Effect-RPC v2 (RpcSerialization.layerJson) WebSocket client for T3 Code.

Implements:
- Strict transport security validation (loopback/Tailscale-only plain HTTP/WS;
  mandatory HTTPS/WSS with full TLS verification for all other hosts).
- OAuth token exchange (`POST /oauth/token`) for pairing codes and peer bootstrap credentials.
- Short-lived WebSocket ticket minting (`POST /api/auth/websocket-ticket/rpc`) with
  loopback/HTTPS-only Bearer header fallback.
- Effect-RPC v2 framing (`Request`/`Chunk`/`Ack`/`Exit`/`Ping`/`Pong`/`Interrupt`),
  automatic `Pong` and `Ack` replies, and bounded reconnect.
- Typed T3 orchestration and peer-link RPC methods including serialized,
  in-memory-only `peerLinks.pairClient` with URL-pinned `0600` peer token persistence.
"""

from __future__ import annotations

import asyncio
import inspect
import ipaddress
import json
import logging
import os
import re
import time
import uuid
from collections.abc import AsyncGenerator, Callable, Mapping, Sequence
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

import httpx
import websockets
from websockets.exceptions import ConnectionClosed, InvalidStatus

try:
    from .config import (
        DEFAULT_CONNECT_TIMEOUT_S,
        DEFAULT_RECONNECT_MAX_ATTEMPTS,
        DEFAULT_RECONNECT_WINDOW_S,
        T3ClientTokenStore,
        T3TokenExpiredError,
        T3TokenPinMismatchError,
        T3TokenRecord,
        T3TokenStorePermissionError,
    )
except ImportError:  # pragma: no cover - direct / standalone import
    from config import (  # type: ignore[no-redef]
        DEFAULT_CONNECT_TIMEOUT_S,
        DEFAULT_RECONNECT_MAX_ATTEMPTS,
        DEFAULT_RECONNECT_WINDOW_S,
        T3ClientTokenStore,
        T3TokenExpiredError,
        T3TokenPinMismatchError,
        T3TokenRecord,
        T3TokenStorePermissionError,
    )

try:
    from .project_sync import (
        MAX_TRACKED_FOLDERS,
        _hostname_is_loopback,
        _invalid_path_error,
        _normalize_model_selection,
        _skip_reason,
        _thread_not_found,
        candidate_project_roots,
        folder_contains_workspace,
        is_within_root,
        path_forms,
    )
except ImportError:  # pragma: no cover - direct / standalone import
    from project_sync import (  # type: ignore[no-redef]
        MAX_TRACKED_FOLDERS,
        _hostname_is_loopback,
        _invalid_path_error,
        _normalize_model_selection,
        _skip_reason,
        _thread_not_found,
        candidate_project_roots,
        folder_contains_workspace,
        is_within_root,
        path_forms,
    )

__all__ = [
    "OAUTH_GRANT_TYPE",
    "OAUTH_REQUESTED_TOKEN_TYPE",
    "OAUTH_SUBJECT_TOKEN_TYPE",
    "T3AuthError",
    "T3ConnectionError",
    "T3RpcCallError",
    "T3RpcClient",
    "T3RpcError",
    "T3TransportSecurityError",
    "exchange_pairing_code",
    "http_to_ws_url",
    "mint_ws_ticket",
    "validate_t3_base_url",
]

logger = logging.getLogger(__name__)

OAUTH_GRANT_TYPE = "urn:ietf:params:oauth:grant-type:token-exchange"
OAUTH_SUBJECT_TOKEN_TYPE = "urn:t3:params:oauth:token-type:environment-bootstrap"
OAUTH_REQUESTED_TOKEN_TYPE = "urn:ietf:params:oauth:token-type:access_token"

_TAILSCALE_CGNAT = ipaddress.ip_network("100.64.0.0/10")
_PROJECT_CONFLICT_RE = re.compile(r"already belongs to project\s+([^\s.\"']+)(?:\.|\"|'|$)")
_AUTH_ERROR_KEYWORDS = (
    "unauthorized",
    "unauthenticated",
    "auth_invalid",
    "invalid_grant",
    "invalid token",
    "token expired",
    "expired token",
    "authentication failed",
)
_AUTH_HTTP_STATUS_RE = re.compile(r"(?i)\bhttp\s+(?:401|403)\b")


class T3RpcError(RuntimeError):
    """Base error raised by the T3 RPC client."""


class T3TransportSecurityError(ValueError):
    """Raised when a T3 base URL violates transport security rules."""


class T3AuthError(T3RpcError):
    """Raised on 401/expired credentials; includes actionable `hermes t3 pair` guidance."""


class T3ConnectionError(T3RpcError):
    """Raised when WebSocket connection or bounded reconnect fails."""


class T3RpcCallError(T3RpcError):
    """Raised when a T3 Effect-RPC call exits with Failure."""

    def __init__(
        self,
        method: str,
        message: str,
        *,
        error_tag: str | None = None,
        error_data: dict[str, Any] | None = None,
        exit_payload: Any = None,
    ) -> None:
        super().__init__(message)
        self.method = method
        self.error_tag = error_tag
        self.error_data = error_data or {}
        self.exit_payload = exit_payload


def _classify_host(hostname: str) -> tuple[bool, bool]:
    """Return ``(is_loopback, is_tailscale)`` for a normalized hostname/IP."""
    host = hostname.strip().lower().rstrip(".")
    if not host:
        return False, False
    if host == "localhost":
        return True, False
    if host.endswith(".ts.net") and len(host) > len(".ts.net"):
        return False, True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False, False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if ip.is_loopback:
        return True, False
    if isinstance(ip, ipaddress.IPv4Address) and ip in _TAILSCALE_CGNAT:
        return False, True
    return False, False


def validate_t3_base_url(url: str) -> str:
    """Validate transport security for a T3 HTTP/WebSocket base URL.

    - Accepts ``https://`` and ``wss://`` for any valid host (always with TLS
      verification enabled).
    - Allows ``http://`` and ``ws://`` ONLY for loopback (``127.0.0.1``, ``::1``,
      ``localhost``) or Tailscale CGNAT (``100.64.0.0/10``) / ``.ts.net`` hosts.
    - Rejects credentials embedded in URLs, fragments, and unsupported schemes.
    """
    if not isinstance(url, str) or not url.strip():
        raise T3TransportSecurityError("T3 base URL must be a non-empty string")
    raw = url.strip()
    parsed = urlsplit(raw)
    scheme = parsed.scheme.lower()
    if scheme not in {"http", "https", "ws", "wss"}:
        raise T3TransportSecurityError(
            f"Unsupported T3 URL scheme {scheme!r}: expected http(s) or ws(s)"
        )
    if parsed.username is not None or parsed.password is not None:
        raise T3TransportSecurityError("T3 base URL must not contain embedded credentials")
    if parsed.fragment:
        raise T3TransportSecurityError("T3 base URL must not contain a URL fragment")
    hostname = parsed.hostname
    if not hostname:
        raise T3TransportSecurityError(f"T3 base URL is missing a hostname: {raw!r}")
    # Validate port range if present.
    try:
        _ = parsed.port
    except ValueError as exc:
        raise T3TransportSecurityError(f"Invalid port in T3 base URL: {raw!r}") from exc

    is_loopback, is_tailscale = _classify_host(hostname)
    if scheme in {"http", "ws"} and not (is_loopback or is_tailscale):
        raise T3TransportSecurityError(
            f"Refusing insecure {scheme}:// URL for non-loopback/non-tailnet host {hostname!r}; "
            "use https:// (or wss://) or a Tailscale/loopback address"
        )
    return raw.rstrip("/")


def _is_loopback_or_tls(url: str) -> bool:
    parsed = urlsplit(url)
    scheme = parsed.scheme.lower()
    if scheme in {"https", "wss"}:
        return True
    is_loopback, _ = _classify_host(parsed.hostname or "")
    return is_loopback


def http_to_ws_url(base_url: str) -> str:
    """Convert a validated HTTP(S) or WS(S) base URL to its WS(S) form."""
    clean = validate_t3_base_url(base_url)
    parsed = urlsplit(clean)
    scheme = parsed.scheme.lower()
    if scheme == "http":
        return "ws" + clean[4:]
    if scheme == "https":
        return "wss" + clean[5:]
    return clean


def _ws_to_http_url(base_url: str) -> str:
    clean = validate_t3_base_url(base_url)
    parsed = urlsplit(clean)
    scheme = parsed.scheme.lower()
    if scheme == "ws":
        return "http" + clean[2:]
    if scheme == "wss":
        return "https" + clean[3:]
    return clean


def _auth_error(detail: str) -> T3AuthError:
    return T3AuthError(f"{detail}. Re-authenticate with `hermes t3 pair`.")


async def exchange_pairing_code(
    base_url: str,
    code: str,
    client_label: str = "hermes",
    *,
    timeout_s: float = 20.0,
    http_client: httpx.AsyncClient | None = None,
) -> dict[str, Any]:
    """Exchange a T3 one-time pairing or bootstrap code at ``POST /oauth/token``.

    Never logs ``code`` or the returned ``access_token`` and never disables TLS verification.
    """
    clean_url = _ws_to_http_url(base_url)
    if not isinstance(code, str) or not code.strip():
        raise _auth_error("T3 pairing code must be non-empty")

    endpoint = f"{clean_url}/oauth/token"
    form_data = {
        "grant_type": OAUTH_GRANT_TYPE,
        "subject_token": code.strip(),
        "subject_token_type": OAUTH_SUBJECT_TOKEN_TYPE,
        "requested_token_type": OAUTH_REQUESTED_TOKEN_TYPE,
        "client_label": client_label or "hermes",
    }

    owns_client = http_client is None
    client = http_client if http_client is not None else httpx.AsyncClient(timeout=timeout_s, verify=True)
    try:
        resp = await client.post(
            endpoint,
            data=form_data,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
    except httpx.HTTPError as exc:
        raise T3ConnectionError(f"Failed to reach T3 pairing endpoint at {clean_url}: {type(exc).__name__}") from exc
    finally:
        if owns_client:
            await client.aclose()

    if resp.status_code in {401, 403}:
        raise _auth_error(f"T3 pairing exchange rejected (HTTP {resp.status_code})")
    if resp.status_code >= 400:
        raise T3RpcError(f"T3 pairing exchange failed with HTTP {resp.status_code}")

    try:
        payload = resp.json()
    except ValueError as exc:
        raise T3RpcError("T3 pairing endpoint returned invalid JSON") from exc

    if not isinstance(payload, dict) or not isinstance(payload.get("access_token"), str) or not payload["access_token"].strip():
        raise T3RpcError("T3 pairing response missing access_token")

    result = dict(payload)
    expires_in = result.get("expires_in")
    if isinstance(expires_in, (int, float)) and not isinstance(expires_in, bool) and "expires_at" not in result:
        result["expires_at"] = time.time() + float(expires_in)
    return result


async def mint_ws_ticket(
    base_url: str,
    access_token: str,
    *,
    timeout_s: float = 20.0,
    http_client: httpx.AsyncClient | None = None,
) -> str:
    """Mint a short-lived single-use RPC WebSocket ticket via ``POST /api/auth/websocket-ticket/rpc``."""
    clean_url = _ws_to_http_url(base_url)
    if not isinstance(access_token, str) or not access_token.strip():
        raise _auth_error("Missing T3 access token")

    endpoint = f"{clean_url}/api/auth/websocket-ticket/rpc"
    owns_client = http_client is None
    client = http_client if http_client is not None else httpx.AsyncClient(timeout=timeout_s, verify=True)
    try:
        resp = await client.post(
            endpoint,
            headers={"Authorization": f"Bearer {access_token.strip()}"},
        )
    except httpx.HTTPError as exc:
        raise T3ConnectionError(f"Failed to mint T3 WebSocket ticket at {clean_url}: {type(exc).__name__}") from exc
    finally:
        if owns_client:
            await client.aclose()

    if resp.status_code in {401, 403}:
        raise _auth_error(f"T3 access token rejected (HTTP {resp.status_code})")
    if resp.status_code >= 400:
        raise T3RpcError(f"T3 WebSocket ticket mint failed with HTTP {resp.status_code}")

    try:
        payload = resp.json()
    except ValueError as exc:
        raise T3RpcError("T3 WebSocket ticket endpoint returned invalid JSON") from exc

    ticket = payload.get("ticket") if isinstance(payload, dict) else None
    if not isinstance(ticket, str) or not ticket.strip():
        raise T3RpcError("T3 WebSocket ticket response missing ticket")
    return ticket.strip()


def _extract_effect_failure(exit_obj: Any) -> tuple[str | None, str, dict[str, Any]]:
    """Walk an Effect-RPC Exit Failure cause tree to extract ``(error_tag, message, error_dict)``."""
    if not isinstance(exit_obj, Mapping):
        return None, str(exit_obj), {}

    def _walk(node: Any) -> tuple[str | None, str | None, dict[str, Any]]:
        if not isinstance(node, Mapping):
            return None, str(node) if node is not None else None, {}
        tag = node.get("_tag")
        if tag == "Fail":
            err = node.get("error")
            if isinstance(err, Mapping):
                etag = err.get("_tag") or err.get("name") or err.get("code")
                emsg = err.get("message") or err.get("reason") or json.dumps(dict(err), ensure_ascii=False)
                return (str(etag) if etag else None), str(emsg), dict(err)
            return None, str(err), {}
        if tag == "Die":
            defect = node.get("defect")
            if isinstance(defect, Mapping):
                etag = defect.get("_tag") or defect.get("name")
                emsg = defect.get("message") or json.dumps(dict(defect), ensure_ascii=False)
                return (str(etag) if etag else None), str(emsg), dict(defect)
            return "Die", str(defect), {}
        if tag == "Interrupt":
            return "Interrupt", "RPC interrupted", {}
        if tag in {"Sequential", "Parallel"}:
            for branch in ("left", "right"):
                if branch in node:
                    res = _walk(node[branch])
                    if res[0] or res[1]:
                        return res
        if "cause" in node:
            return _walk(node["cause"])
        if "error" in node:
            return _walk({"_tag": "Fail", "error": node["error"]})
        etag = node.get("_tag")
        emsg = node.get("message")
        return (str(etag) if etag else None), (str(emsg) if emsg else None), dict(node)

    etag, emsg, edata = _walk(exit_obj.get("cause", exit_obj))
    return etag, (emsg or json.dumps(exit_obj, ensure_ascii=False)[:400]), edata


def _is_auth_failure(error_tag: str | None, message: str, error_data: Mapping[str, Any]) -> bool:
    status = error_data.get("status") or error_data.get("statusCode")
    if status in {401, 403}:
        return True
    combined = f"{error_tag or ''} {message}"
    combined_lower = combined.lower()
    if any(kw in combined_lower for kw in _AUTH_ERROR_KEYWORDS):
        return True
    return bool(_AUTH_HTTP_STATUS_RE.search(combined))


def _extract_ws_status_code(exc: BaseException) -> int | None:
    if isinstance(exc, InvalidStatus):
        resp = getattr(exc, "response", None)
        code = getattr(resp, "status_code", None)
        if isinstance(code, int):
            return code
    code = getattr(exc, "status_code", None)
    if isinstance(code, int):
        return code
    return None


def _normalize_workspace_path(path: str) -> str:
    return os.path.normpath(path).rstrip("/") or "/"


def _project_record_id(proj: Mapping[str, Any]) -> str | None:
    for key in ("id", "projectId"):
        val = proj.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return None


def _project_root_norm(proj: Mapping[str, Any]) -> str:
    raw = proj.get("workspaceRoot")
    if not isinstance(raw, str) or not raw.strip():
        raw = proj.get("workspace_root")
    if not isinstance(raw, str) or not raw.strip():
        return ""
    return _normalize_workspace_path(raw)


def _is_loopback_base_url(url: str) -> bool:
    try:
        hostname = urlsplit(url.strip()).hostname or ""
    except ValueError:
        return False
    return _hostname_is_loopback(hostname)


def _path_form_set(path: str, *, resolve_symlinks: bool) -> set[str]:
    if not isinstance(path, str) or not path.strip():
        return set()
    if resolve_symlinks:
        return set(path_forms(path))
    norm = _normalize_workspace_path(path)
    return {norm} if norm else set()


def _paths_equivalent(left: str, right: str, *, resolve_symlinks: bool = False) -> bool:
    if _normalize_workspace_path(left) == _normalize_workspace_path(right):
        return True
    if not resolve_symlinks:
        return False
    return bool(set(path_forms(left)) & set(path_forms(right)))


def _folder_contains(folder: str, workspace_root: str, *, resolve_symlinks: bool = False) -> bool:
    if resolve_symlinks:
        return folder_contains_workspace(folder, workspace_root)
    return is_within_root(_normalize_workspace_path(workspace_root), _normalize_workspace_path(folder))


def _explicit_tracked_forms(proj: Mapping[str, Any], *, resolve_symlinks: bool = False) -> set[str]:
    """Path forms of tracked folders the user (or Hermes) added explicitly.

    ``discovered: true`` entries are automatic child-repo discoveries and must
    not hijack a more specific project.
    """
    raw = proj.get("trackedFolders")
    if raw is None:
        raw = proj.get("tracked_folders")
    if not isinstance(raw, list):
        return set()
    forms: set[str] = set()
    for entry in raw:
        if not isinstance(entry, Mapping):
            continue
        if entry.get("discovered") is True:
            continue
        path = entry.get("path")
        if isinstance(path, str) and path.strip():
            forms.update(_path_form_set(path, resolve_symlinks=resolve_symlinks))
    return forms


def _all_tracked_paths(proj: Mapping[str, Any]) -> list[str]:
    raw = proj.get("trackedFolders")
    if raw is None:
        raw = proj.get("tracked_folders")
    if not isinstance(raw, list):
        return []
    paths: list[str] = []
    for entry in raw:
        if not isinstance(entry, Mapping):
            continue
        path = entry.get("path")
        if isinstance(path, str) and path.strip():
            paths.append(path)
    return paths


def _prefer_active(matches: Sequence[Mapping[str, Any]]) -> Mapping[str, Any] | None:
    if not matches:
        return None
    for proj in matches:
        if proj.get("archivedAt") is None:
            return proj
    return matches[0]


def _match_listed_project(
    projects: Sequence[Mapping[str, Any]],
    norm_root: str,
    match_paths: Sequence[str] | None,
    *,
    resolve_symlinks: bool = False,
) -> dict[str, Any] | None:
    """Find a reusable T3 project for ``norm_root``.

    Soft-deleted rows are ignored. Active projects (``archivedAt is None``)
    win over archived ones within each criterion. Criteria, in order:

    1. ``workspaceRoot`` equals ``norm_root`` (or symlink-equivalent when ``resolve_symlinks``).
    2. ``workspaceRoot`` equals a ``match_paths`` entry.
    3. An explicit (not ``discovered``) tracked folder equals ``norm_root``,
       then any ``match_paths`` entry.
    """
    candidates: list[Mapping[str, Any]] = []
    for proj in projects:
        if not isinstance(proj, Mapping):
            continue
        if proj.get("deletedAt") is not None:
            continue
        if _project_record_id(proj) is None:
            continue
        candidates.append(proj)

    def pick(matches: list[Mapping[str, Any]]) -> dict[str, Any] | None:
        chosen = _prefer_active(matches)
        return dict(chosen) if chosen is not None else None

    root_forms = _path_form_set(norm_root, resolve_symlinks=resolve_symlinks)
    proj_root_forms = [
        (proj, _path_form_set(_project_root_norm(proj), resolve_symlinks=resolve_symlinks))
        for proj in candidates
    ]

    hit = pick([proj for proj, forms in proj_root_forms if forms & root_forms])
    if hit is not None:
        return hit

    ordered_forms: list[set[str]] = []
    seen: set[str] = set(root_forms)
    for raw in match_paths or ():
        if not isinstance(raw, str) or not raw.strip():
            continue
        forms = _path_form_set(raw, resolve_symlinks=resolve_symlinks)
        if not forms or forms <= seen:
            continue
        seen.update(forms)
        ordered_forms.append(forms)

    for target_forms in ordered_forms:
        hit = pick([proj for proj, forms in proj_root_forms if forms & target_forms])
        if hit is not None:
            return hit

    proj_tracked_forms = [
        (proj, _explicit_tracked_forms(proj, resolve_symlinks=resolve_symlinks))
        for proj in candidates
    ]
    hit = pick([proj for proj, forms in proj_tracked_forms if forms & root_forms])
    if hit is not None:
        return hit
    for target_forms in ordered_forms:
        hit = pick([proj for proj, forms in proj_tracked_forms if forms & target_forms])
        if hit is not None:
            return hit
    return None


def _coerce_track_entry(entry: Mapping[str, Any]) -> dict[str, str] | None:
    if not isinstance(entry, Mapping):
        return None
    raw = entry.get("path")
    if not isinstance(raw, str) or not raw.strip():
        return None
    expanded = os.path.expanduser(raw.strip())
    if not os.path.isabs(expanded):
        return None
    norm = _normalize_workspace_path(expanded)
    if not norm or not os.path.isabs(norm):
        return None
    name_raw = entry.get("name")
    if isinstance(name_raw, str) and name_raw.strip():
        name = name_raw.strip()
    else:
        label = entry.get("label")
        name = label.strip() if isinstance(label, str) and label.strip() else (Path(norm).name or norm)
    if not name.strip():
        name = norm
    return {"path": norm, "name": name.strip()}


def _select_track_folders(
    entries: Sequence[Mapping[str, Any]] | None,
    *,
    root: str,
    already: Sequence[str] = (),
    limit: int = MAX_TRACKED_FOLDERS,
    resolve_symlinks: bool = False,
) -> list[dict[str, str]]:
    """Absolute tracked folders that T3 can attach to ``root``.

    Drops the root itself, ancestors of the root, paths already tracked, and
    duplicate paths. Caps the result at ``limit`` (returning ``[]`` when
    ``limit <= 0``).
    """
    if limit <= 0:
        return []
    already_forms: set[str] = set()
    for path in already:
        if isinstance(path, str) and path.strip():
            already_forms.update(_path_form_set(path, resolve_symlinks=resolve_symlinks))
    seen: set[str] = set()
    selected: list[dict[str, str]] = []
    for entry in entries or ():
        coerced = _coerce_track_entry(entry)
        if coerced is None:
            continue
        path = coerced["path"]
        if _folder_contains(path, root, resolve_symlinks=resolve_symlinks):
            continue
        forms = _path_form_set(path, resolve_symlinks=resolve_symlinks)
        if forms & already_forms or forms & seen:
            continue
        seen.update(forms)
        selected.append(coerced)
        if len(selected) >= limit:
            break
    return selected


def _workspace_track_entry(workspace_root: str) -> dict[str, str]:
    norm = _normalize_workspace_path(os.path.expanduser(workspace_root.strip()))
    return {"path": norm, "name": Path(norm).name or norm}


def _missing_track_folders(
    tracked_folders: Sequence[Mapping[str, str]] | None,
    workspace_root: str,
    matched: Mapping[str, Any] | None,
    *,
    resolve_symlinks: bool = False,
) -> list[dict[str, str]]:
    """Folders to add onto an existing T3 project without clobbering manual ones."""
    if matched is not None:
        matched_root = _project_root_norm(matched) or _normalize_workspace_path(workspace_root)
        already = _all_tracked_paths(matched)
    else:
        matched_root = _normalize_workspace_path(workspace_root)
        already = []
    remaining = max(0, MAX_TRACKED_FOLDERS - len(already))
    if remaining <= 0:
        return []
    desired: list[Mapping[str, Any]] = []
    # The Hermes primary root becomes a tracked folder when this T3 project was
    # registered under a different directory, unless that primary contains the
    # T3 root (T3 rejects ancestors of workspaceRoot).
    if not _paths_equivalent(workspace_root, matched_root, resolve_symlinks=resolve_symlinks) and not _folder_contains(
        workspace_root, matched_root, resolve_symlinks=resolve_symlinks
    ):
        desired.append(_workspace_track_entry(workspace_root))
    if tracked_folders:
        desired.extend(tracked_folders)
    return _select_track_folders(
        desired,
        root=matched_root,
        already=already,
        limit=remaining,
        resolve_symlinks=resolve_symlinks,
    )


def _is_project_conflict(exc: T3RpcCallError) -> bool:
    return (
        exc.error_tag == "ProjectConflictError"
        or "ProjectConflictError" in str(exc)
        or "already belongs to project" in str(exc)
    )


def _normalize_projects_payload(payload: Any) -> list[dict[str, Any]]:
    if isinstance(payload, list):
        return [item for item in payload if isinstance(item, dict)]
    if isinstance(payload, Mapping):
        projects = payload.get("projects")
        if isinstance(projects, list):
            return [item for item in projects if isinstance(item, dict)]
    return []


def _select_peer_url(link: Mapping[str, Any]) -> str:
    candidates: list[str] = []
    raw_urls = link.get("urls")
    if isinstance(raw_urls, list):
        candidates.extend(u for u in raw_urls if isinstance(u, str) and u.strip())
    single = link.get("url")
    if isinstance(single, str) and single.strip():
        candidates.append(single)
    if not candidates:
        raise T3TransportSecurityError(
            f"Peer link {link.get('environmentId')!r} has no URLs"
        )
    last_err: Exception | None = None
    for candidate in candidates:
        try:
            return validate_t3_base_url(candidate)
        except T3TransportSecurityError as exc:
            last_err = exc
    assert last_err is not None
    raise last_err


class T3RpcClient:
    """Async Effect-RPC v2 (JSON) WebSocket client for T3 Code."""

    def __init__(
        self,
        base_url: str,
        access_token: str | None = None,
        *,
        connect_timeout_s: float = DEFAULT_CONNECT_TIMEOUT_S,
        request_timeout_s: float = 30.0,
        reconnect_max_attempts: int = DEFAULT_RECONNECT_MAX_ATTEMPTS,
        reconnect_window_s: float = DEFAULT_RECONNECT_WINDOW_S,
        reconnect_base_delay_s: float = 0.5,
        max_message_size: int = 32 * 1024 * 1024,
        token_store: T3ClientTokenStore | None = None,
        client_label: str = "hermes",
        http_client: httpx.AsyncClient | None = None,
        ws_connect: Callable[..., Any] | None = None,
        use_ws_ticket: bool = True,
    ) -> None:
        self.base_url = validate_t3_base_url(base_url)
        self._http_base = _ws_to_http_url(self.base_url)
        self._ws_base = http_to_ws_url(self.base_url)
        self._access_token = access_token
        self.connect_timeout_s = float(connect_timeout_s)
        self.request_timeout_s = float(request_timeout_s)
        self.reconnect_max_attempts = int(reconnect_max_attempts)
        self.reconnect_window_s = float(reconnect_window_s)
        self.reconnect_base_delay_s = float(reconnect_base_delay_s)
        self.max_message_size = int(max_message_size)
        self._token_store = token_store
        self.client_label = client_label
        self._http_client = http_client
        self._ws_connect = ws_connect or websockets.connect
        self.use_ws_ticket = use_ws_ticket

        self._ws: Any = None
        self._reader_task: asyncio.Task[None] | None = None
        self._send_lock = asyncio.Lock()
        self._connect_lock = asyncio.Lock()
        self._peer_pair_locks: dict[str, asyncio.Lock] = {}
        self._next_id = 1
        self._unary: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self._streams: dict[str, asyncio.Queue[dict[str, Any]]] = {}
        self._closed = False
        self.last_connect_url_redacted: str | None = None

    @property
    def is_connected(self) -> bool:
        return self._ws is not None and not self._closed

    async def __aenter__(self) -> T3RpcClient:
        await self.connect()
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.close()

    async def _build_ws_target(self) -> tuple[str, dict[str, str]]:
        """Build WS upgrade URL and headers, preferring short-lived ``wsTicket``."""
        token = (self._access_token or "").strip()
        if not token:
            raise _auth_error("Missing T3 access token")

        if self.use_ws_ticket:
            try:
                ticket = await mint_ws_ticket(
                    self._http_base,
                    token,
                    timeout_s=self.connect_timeout_s,
                    http_client=self._http_client,
                )
                ws_url = f"{self._ws_base}/ws?orchestrationProtocol=2&wsTicket={quote(ticket, safe='')}"
                self.last_connect_url_redacted = f"{self._ws_base}/ws?orchestrationProtocol=2&wsTicket=<redacted>"
                return ws_url, {}
            except T3AuthError:
                raise
            except T3RpcError as exc:
                # Fallback to Authorization: Bearer header ONLY over loopback or HTTPS/WSS.
                if not _is_loopback_or_tls(self.base_url):
                    raise T3TransportSecurityError(
                        "WebSocket ticket mint failed and Bearer header fallback is forbidden "
                        f"over non-loopback non-TLS transport ({self.base_url})"
                    ) from exc
                logger.debug("wsTicket mint failed (%s); falling back to Bearer header over safe transport", exc)

        if not _is_loopback_or_tls(self.base_url):
            raise T3TransportSecurityError(
                "Authorization: Bearer WebSocket header fallback is only allowed over loopback or HTTPS/WSS"
            )
        ws_url = f"{self._ws_base}/ws?orchestrationProtocol=2"
        self.last_connect_url_redacted = ws_url
        return ws_url, {"Authorization": f"Bearer {token}"}

    async def connect(self) -> None:
        """Establish the WebSocket connection and start the Effect-RPC v2 reader loop.

        Refuses to reconnect after an explicit ``close()`` call; create a new
        ``T3RpcClient`` instance instead.
        """
        async with self._connect_lock:
            if self._closed:
                raise T3ConnectionError("T3 RPC client has been closed and cannot be reconnected")
            if self._ws is not None:
                return
            ws_url, headers = await self._build_ws_target()
            try:
                connect_kwargs: dict[str, Any] = {
                    "max_size": self.max_message_size,
                    "open_timeout": self.connect_timeout_s,
                }
                if headers:
                    connect_kwargs["additional_headers"] = headers
                conn = self._ws_connect(ws_url, **connect_kwargs)
                self._ws = await conn if inspect.isawaitable(conn) else conn
            except T3AuthError:
                raise
            except Exception as exc:
                status_code = _extract_ws_status_code(exc)
                if status_code in {401, 403}:
                    raise _auth_error(f"T3 WebSocket upgrade rejected (HTTP {status_code})") from exc
                raise T3ConnectionError(
                    f"Failed to connect to T3 WebSocket at {self._ws_base}: {type(exc).__name__}: {exc}"
                ) from exc
            self._reader_task = asyncio.create_task(self._read_loop())

    async def _teardown_ws(self, *, fail_reason: Exception | None = None) -> None:
        reader = self._reader_task
        self._reader_task = None
        if reader is not None and reader is not asyncio.current_task():
            reader.cancel()
            try:
                await reader
            except asyncio.CancelledError:
                pass
        ws = self._ws
        self._ws = None
        if ws is not None:
            try:
                await ws.close()
            except Exception:
                pass
        if fail_reason is not None:
            self._notify_disconnected(fail_reason)

    async def close(self) -> None:
        """Close the WebSocket connection and cancel pending operations."""
        self._closed = True
        await self._teardown_ws(fail_reason=T3ConnectionError("T3 RPC client closed"))

    def _notify_disconnected(self, exc: Exception) -> None:
        pending_unary = list(self._unary.values())
        self._unary.clear()
        for fut in pending_unary:
            if not fut.done():
                fut.set_exception(T3ConnectionError(f"T3 WebSocket disconnected: {exc}"))
        for q in list(self._streams.values()):
            q.put_nowait({"_tag": "_Disconnected", "error": exc})
        self._streams.clear()

    async def _send_frame(self, frame: dict[str, Any]) -> None:
        ws = self._ws
        if ws is None:
            raise T3ConnectionError("T3 WebSocket is not connected")
        encoded = json.dumps(frame, ensure_ascii=False)
        async with self._send_lock:
            try:
                await ws.send(encoded)
            except Exception as exc:
                raise T3ConnectionError(f"Failed to send RPC frame: {exc}") from exc

    async def _read_loop(self) -> None:
        ws = self._ws
        if ws is None:
            return
        disconnect_err: Exception | None = None
        try:
            async for raw in ws:
                if isinstance(raw, bytes):
                    raw = raw.decode("utf-8", errors="replace")
                try:
                    msg = json.loads(raw)
                except json.JSONDecodeError:
                    logger.debug("Ignoring malformed non-JSON frame from T3 WebSocket")
                    continue
                if not isinstance(msg, dict):
                    continue
                tag = msg.get("_tag")
                if tag == "Ping":
                    await self._send_frame({"_tag": "Pong"})
                    continue
                if tag == "Pong":
                    continue
                req_id = str(msg.get("requestId", ""))
                if req_id in self._unary:
                    if tag == "Exit":
                        fut = self._unary.pop(req_id)
                        if not fut.done():
                            fut.set_result(msg)
                    elif tag == "Chunk":
                        # Unexpected chunk for unary call; acknowledge and keep waiting for Exit.
                        await self._send_frame({"_tag": "Ack", "requestId": msg.get("requestId")})
                    continue
                if req_id in self._streams:
                    q = self._streams[req_id]
                    await q.put(msg)
                    if tag == "Chunk":
                        await self._send_frame({"_tag": "Ack", "requestId": msg.get("requestId")})
                    elif tag == "Exit":
                        self._streams.pop(req_id, None)
                    continue
                logger.debug("Ignoring untracked/unknown Effect-RPC frame tag=%r", tag)
        except asyncio.CancelledError:
            raise
        except ConnectionClosed as exc:
            disconnect_err = exc
        except Exception as exc:
            disconnect_err = exc
        finally:
            if self._ws is ws:
                self._ws = None
            self._notify_disconnected(disconnect_err or T3ConnectionError("T3 WebSocket closed"))

    async def _reconnect_bounded(self) -> None:
        """Attempt bounded reconnect (max ``reconnect_max_attempts`` within ``reconnect_window_s``)."""
        if self._closed:
            raise T3ConnectionError("T3 RPC client is closed")
        started = time.monotonic()
        deadline = started + self.reconnect_window_s
        last_err: Exception | None = None
        for attempt in range(1, self.reconnect_max_attempts + 1):
            await self._teardown_ws()
            try:
                await self.connect()
                return
            except T3AuthError:
                raise
            except T3TransportSecurityError:
                raise
            except Exception as exc:
                last_err = exc
                if attempt >= self.reconnect_max_attempts:
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                delay = min(self.reconnect_base_delay_s * (2 ** (attempt - 1)), remaining)
                if delay > 0:
                    await asyncio.sleep(delay)
                if time.monotonic() >= deadline:
                    break
        raise T3ConnectionError(
            f"T3 WebSocket reconnect exhausted ({self.reconnect_max_attempts} attempts / "
            f"{self.reconnect_window_s:.1f}s): {last_err}"
        ) from last_err

    def _alloc_id(self) -> str:
        rid = str(self._next_id)
        self._next_id += 1
        return rid

    async def request(
        self,
        method: str,
        payload: Mapping[str, Any] | None = None,
        *,
        timeout: float | None = None,
        allow_reconnect: bool = True,
    ) -> Any:
        """Execute a unary Effect-RPC v2 request and return its Success value."""
        eff_timeout = self.request_timeout_s if timeout is None else float(timeout)
        if self._ws is None:
            await self.connect()

        retried = False
        while True:
            rid = self._alloc_id()
            fut: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
            self._unary[rid] = fut
            frame = {
                "_tag": "Request",
                "id": rid,
                "tag": method,
                "payload": dict(payload) if payload is not None else {},
                "headers": [],
            }
            try:
                await self._send_frame(frame)
                msg = await asyncio.wait_for(fut, timeout=eff_timeout)
            except TimeoutError as exc:
                self._unary.pop(rid, None)
                try:
                    await self._send_frame({"_tag": "Interrupt", "requestId": rid})
                except Exception:
                    pass
                raise T3ConnectionError(f"RPC {method} timed out after {eff_timeout:.1f}s") from exc
            except T3ConnectionError:
                self._unary.pop(rid, None)
                if not allow_reconnect or retried or self._closed:
                    raise
                retried = True
                await self._reconnect_bounded()
                continue
            except Exception:
                self._unary.pop(rid, None)
                raise

            if msg.get("_tag") != "Exit":
                raise T3RpcError(f"RPC {method} received unexpected frame tag {msg.get('_tag')!r}")

            ex = msg.get("exit") or {}
            if isinstance(ex, Mapping) and ex.get("_tag") == "Success":
                return ex.get("value")

            etag, emsg, edata = _extract_effect_failure(ex)
            if _is_auth_failure(etag, emsg, edata):
                raise _auth_error(f"T3 RPC {method} unauthorized: {emsg}")
            raise T3RpcCallError(
                method,
                f"RPC {method} failed ({etag or 'Failure'}): {emsg}",
                error_tag=etag,
                error_data=edata,
                exit_payload=ex,
            )

    async def _subscribe_stream(
        self,
        method: str,
        payload: Mapping[str, Any],
    ) -> AsyncGenerator[dict[str, Any], None]:
        """Stream items from an Effect-RPC v2 subscription with Ack, Interrupt, and bounded reconnect."""
        if self._ws is None:
            await self.connect()

        reconnect_timestamps: list[float] = []
        while True:
            rid = self._alloc_id()
            q: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
            self._streams[rid] = q
            frame = {
                "_tag": "Request",
                "id": rid,
                "tag": method,
                "payload": dict(payload),
                "headers": [],
            }
            disconnected = False
            exited_normally = False
            try:
                try:
                    await self._send_frame(frame)
                except T3ConnectionError:
                    self._streams.pop(rid, None)
                    disconnected = True
                while not disconnected:
                    msg = await q.get()
                    tag = msg.get("_tag")
                    if tag == "Chunk":
                        for item in msg.get("values") or []:
                            if isinstance(item, dict):
                                yield item
                    elif tag == "Exit":
                        exited_normally = True
                        ex = msg.get("exit") or {}
                        if isinstance(ex, Mapping) and ex.get("_tag") == "Success":
                            return
                        etag, emsg, edata = _extract_effect_failure(ex)
                        if _is_auth_failure(etag, emsg, edata):
                            raise _auth_error(f"T3 stream {method} unauthorized: {emsg}")
                        raise T3RpcCallError(
                            method,
                            f"Stream {method} exited with failure ({etag or 'Failure'}): {emsg}",
                            error_tag=etag,
                            error_data=edata,
                            exit_payload=ex,
                        )
                    elif tag == "_Disconnected":
                        disconnected = True
                        break
            finally:
                was_active = self._streams.pop(rid, None) is not None
                if was_active and not exited_normally and not disconnected and self._ws is not None:
                    try:
                        await self._send_frame({"_tag": "Interrupt", "requestId": rid})
                    except Exception:
                        pass

            if disconnected:
                if self._closed:
                    return
                now = time.monotonic()
                cutoff = now - self.reconnect_window_s
                reconnect_timestamps = [ts for ts in reconnect_timestamps if ts >= cutoff]
                if len(reconnect_timestamps) >= self.reconnect_max_attempts:
                    raise T3ConnectionError(
                        f"T3 stream {method} reconnect ceiling exceeded "
                        f"({self.reconnect_max_attempts} disconnects within {self.reconnect_window_s:.1f}s)"
                    )
                reconnect_timestamps.append(now)
                await self._reconnect_bounded()
                continue
            return

    # ------------------------------------------------------------------ #
    # Typed T3 RPC methods                                               #
    # ------------------------------------------------------------------ #

    async def server_get_settings(self, *, timeout: float | None = None) -> dict[str, Any]:
        """Call ``server.getSettings``."""
        result = await self.request("server.getSettings", {}, timeout=timeout)
        return result if isinstance(result, dict) else {}

    async def server_get_config(self, *, timeout: float | None = None) -> dict[str, Any]:
        """Call ``server.getConfig`` (server capabilities, providers, and live model lists)."""
        result = await self.request("server.getConfig", {}, timeout=timeout)
        return result if isinstance(result, dict) else {}

    async def projects_list(self, *, timeout: float | None = None) -> list[dict[str, Any]]:
        """List project snapshots via ``GET /api/projects``.

        T3 Code does not serve ``projects.list`` over Effect-RPC (that tag fails
        with ``Unknown request tag``). The bearer token is sent only when the
        base URL is loopback or TLS. Both ``{"projects": [...]}`` and a bare
        list are normalized to a list of dicts.
        """
        if not _is_loopback_or_tls(self.base_url):
            raise T3TransportSecurityError(
                "Refusing to send a T3 bearer token to GET /api/projects over a "
                "non-loopback non-TLS transport"
            )
        token = (self._access_token or "").strip()
        if not token:
            raise _auth_error("Missing T3 access token")

        endpoint = f"{self._http_base}/api/projects"
        eff_timeout = self.request_timeout_s if timeout is None else float(timeout)
        owns_client = self._http_client is None
        client = (
            self._http_client
            if self._http_client is not None
            else httpx.AsyncClient(timeout=eff_timeout, verify=True)
        )
        try:
            try:
                resp = await client.get(
                    endpoint,
                    headers={
                        "Authorization": f"Bearer {token}",
                        "Accept": "application/json",
                    },
                    timeout=eff_timeout,
                )
            except httpx.HTTPError as exc:
                raise T3ConnectionError(
                    f"Failed to list T3 projects at {self._http_base}: {type(exc).__name__}"
                ) from exc

            if resp.status_code in {401, 403}:
                raise _auth_error(f"T3 project list rejected (HTTP {resp.status_code})")
            if resp.status_code >= 400:
                raise T3RpcError(f"T3 project list failed with HTTP {resp.status_code}")
            try:
                payload = resp.json()
            except ValueError as exc:
                raise T3RpcError("T3 project list returned invalid JSON") from exc
        finally:
            if owns_client:
                await client.aclose()
        return _normalize_projects_payload(payload)

    async def update_project(
        self,
        project_id: str,
        *,
        title: str | None = None,
        workspace_root: str | None = None,
        tracked_folders: Sequence[Mapping[str, str]] | None = None,
        track_folders: Sequence[Mapping[str, str]] | None = None,
        untrack_folders: Sequence[Mapping[str, str]] | None = None,
        timeout: float | None = None,
    ) -> Any:
        """Apply ``project.update`` via ``projects.mutate``.

        ``track_folders`` is additive: folders the user already tracked in T3
        stay in place while missing Hermes directories are added.
        """
        if not isinstance(project_id, str) or not project_id.strip():
            raise ValueError("project_id must be a non-empty string")
        payload: dict[str, Any] = {
            "type": "project.update",
            "commandId": str(uuid.uuid4()),
            "projectId": project_id.strip(),
        }
        if title is not None:
            payload["title"] = title
        if workspace_root is not None:
            payload["workspaceRoot"] = workspace_root
        if tracked_folders is not None:
            payload["trackedFolders"] = [dict(entry) for entry in tracked_folders if isinstance(entry, Mapping)]
        if track_folders is not None:
            payload["trackFolders"] = [dict(entry) for entry in track_folders if isinstance(entry, Mapping)]
        if untrack_folders is not None:
            payload["untrackFolders"] = [dict(entry) for entry in untrack_folders if isinstance(entry, Mapping)]
        return await self.request("projects.mutate", payload, timeout=timeout)

    async def _create_project_record(
        self,
        candidate_id: str,
        proj_title: str,
        workspace_root: str,
        tracked: Sequence[Mapping[str, str]],
        *,
        timeout: float | None,
    ) -> str:
        payload: dict[str, Any] = {
            "type": "project.create",
            "commandId": str(uuid.uuid4()),
            "projectId": candidate_id,
            "title": proj_title,
            "workspaceRoot": workspace_root,
        }
        if tracked:
            payload["trackedFolders"] = [dict(entry) for entry in tracked]
        res = await self.request("projects.mutate", payload, timeout=timeout)
        if isinstance(res, Mapping) and isinstance(res.get("projectId"), str) and res["projectId"].strip():
            return res["projectId"].strip()
        return candidate_id

    async def _lookup_project_snapshot(
        self,
        project_id: str,
        *,
        timeout: float | None,
    ) -> dict[str, Any] | None:
        try:
            projects = await self.projects_list(timeout=timeout)
        except (T3AuthError, T3TransportSecurityError):
            raise
        except (T3RpcError, T3ConnectionError) as exc:
            logger.debug(
                "T3 project listing failed while syncing folders (%s)",
                type(exc).__name__,
            )
            return None
        for proj in projects:
            if proj.get("deletedAt") is not None:
                continue
            if _project_record_id(proj) == project_id:
                return proj
        return None

    async def _resolve_conflict_project(
        self,
        exc: T3RpcCallError,
        norm_root: str,
        match_paths: Sequence[str] | None,
        *,
        resolve_symlinks: bool,
        timeout: float | None,
    ) -> tuple[str | None, dict[str, Any] | None]:
        for key in ("existingProjectId", "projectId", "existing_project_id"):
            val = exc.error_data.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip(), None
        match = _PROJECT_CONFLICT_RE.search(str(exc))
        if match:
            return match.group(1), None
        try:
            projects = await self.projects_list(timeout=timeout)
        except (T3AuthError, T3TransportSecurityError):
            raise
        except (T3RpcError, T3ConnectionError):
            return None, None
        found = _match_listed_project(
            projects, norm_root, match_paths, resolve_symlinks=resolve_symlinks
        )
        if found is None:
            return None, None
        return _project_record_id(found), found

    async def _track_folders_best_effort(
        self,
        project_id: str,
        folders: Sequence[Mapping[str, str]],
        *,
        timeout: float | None,
    ) -> None:
        """Add folders additively. A rejected directory does not abort the turn."""
        pending = [dict(folder) for folder in folders if isinstance(folder, Mapping)]
        if not pending:
            return
        try:
            await self.update_project(project_id, track_folders=pending, timeout=timeout)
            return
        except (T3AuthError, T3TransportSecurityError):
            raise
        except T3RpcCallError as exc:
            logger.warning(
                "T3 project.update trackFolders failed for %s (%s); adding folders one by one",
                project_id,
                exc.error_tag or type(exc).__name__,
            )
        except (T3RpcError, T3ConnectionError) as exc:
            logger.warning(
                "T3 project.update trackFolders failed for %s (%s); adding folders one by one",
                project_id,
                type(exc).__name__,
            )
        for folder in pending:
            try:
                await self.update_project(project_id, track_folders=[folder], timeout=timeout)
            except (T3AuthError, T3TransportSecurityError):
                raise
            except (T3RpcError, T3ConnectionError) as exc:
                logger.warning(
                    "T3 rejected tracked folder %s for project %s (%s)",
                    folder.get("path"),
                    project_id,
                    getattr(exc, "error_tag", None) or type(exc).__name__,
                )

    async def _sync_conflict_folders(
        self,
        existing_id: str,
        snapshot: dict[str, Any] | None,
        workspace_root: str,
        tracked_folders: Sequence[Mapping[str, str]] | None,
        *,
        resolve_symlinks: bool,
        timeout: float | None,
    ) -> None:
        if snapshot is None:
            snapshot = await self._lookup_project_snapshot(existing_id, timeout=timeout)
        if snapshot is None:
            logger.debug(
                "Deferring additive tracked-folder sync for conflict project %s because "
                "existing project snapshot is unavailable",
                existing_id,
            )
            return
        missing = _missing_track_folders(
            tracked_folders,
            workspace_root,
            snapshot,
            resolve_symlinks=resolve_symlinks,
        )
        if missing:
            await self._track_folders_best_effort(existing_id, missing, timeout=timeout)

    async def ensure_project(
        self,
        workspace_root: str,
        *,
        title: str | None = None,
        tracked_folders: Sequence[Mapping[str, str]] | None = None,
        match_paths: Sequence[str] | None = None,
        project_id: str | None = None,
        resolve_symlinks: bool | None = None,
        timeout: float | None = None,
    ) -> str:
        """Reuse or create a T3 project for ``workspace_root``.

        Existing projects are matched by normalized ``workspaceRoot``, then by
        ``match_paths``, then by explicit tracked folders (``discovered`` rows
        are ignored). When ``resolve_symlinks`` is true (default for loopback
        targets), symlink-equivalent local directories also match; remote
        targets compare normalized paths only without consulting the local
        filesystem. A match gets any missing Hermes directories via additive
        ``trackFolders`` within remaining 128-folder capacity.
        """
        if not isinstance(workspace_root, str) or not workspace_root.strip():
            raise ValueError("workspace_root must be a non-empty string")
        use_symlinks = (
            _is_loopback_base_url(self.base_url)
            if resolve_symlinks is None
            else bool(resolve_symlinks)
        )
        norm_root = _normalize_workspace_path(workspace_root)
        try:
            listed: list[dict[str, Any]] | None = await self.projects_list(timeout=timeout)
        except (T3AuthError, T3TransportSecurityError):
            raise
        except (T3RpcError, T3ConnectionError) as exc:
            logger.debug(
                "T3 project listing failed (%s); falling through to project.create",
                type(exc).__name__,
            )
            listed = None

        if listed is not None:
            matched = _match_listed_project(
                listed, norm_root, match_paths, resolve_symlinks=use_symlinks
            )
            if matched is not None:
                existing_id = _project_record_id(matched)
                if existing_id is None:
                    raise T3RpcError("Matched T3 project is missing an id")
                missing = _missing_track_folders(
                    tracked_folders,
                    workspace_root,
                    matched,
                    resolve_symlinks=use_symlinks,
                )
                if missing:
                    await self._track_folders_best_effort(existing_id, missing, timeout=timeout)
                return existing_id

        filtered = _select_track_folders(
            tracked_folders,
            root=workspace_root,
            resolve_symlinks=use_symlinks,
        )
        candidate_id = project_id or f"proj-hermes-{uuid.uuid4().hex[:8]}"
        proj_title = title or Path(norm_root).name or "Hermes Workspace"
        try:
            return await self._create_project_record(
                candidate_id,
                proj_title,
                workspace_root,
                filtered,
                timeout=timeout,
            )
        except T3RpcCallError as exc:
            if _is_project_conflict(exc):
                existing_id, snapshot = await self._resolve_conflict_project(
                    exc,
                    norm_root,
                    match_paths,
                    resolve_symlinks=use_symlinks,
                    timeout=timeout,
                )
                if existing_id is None:
                    raise
                await self._sync_conflict_folders(
                    existing_id,
                    snapshot,
                    workspace_root,
                    tracked_folders,
                    resolve_symlinks=use_symlinks,
                    timeout=timeout,
                )
                return existing_id
            if not filtered:
                raise
            logger.warning(
                "T3 project.create with tracked folders failed (%s); retrying without tracked folders",
                exc.error_tag or type(exc).__name__,
            )
            try:
                created = await self._create_project_record(
                    candidate_id,
                    proj_title,
                    workspace_root,
                    [],
                    timeout=timeout,
                )
            except T3RpcCallError as retry_exc:
                if not _is_project_conflict(retry_exc):
                    raise
                existing_id, snapshot = await self._resolve_conflict_project(
                    retry_exc,
                    norm_root,
                    match_paths,
                    resolve_symlinks=use_symlinks,
                    timeout=timeout,
                )
                if existing_id is None:
                    raise
                await self._sync_conflict_folders(
                    existing_id,
                    snapshot,
                    workspace_root,
                    tracked_folders,
                    resolve_symlinks=use_symlinks,
                    timeout=timeout,
                )
                return existing_id
            await self._track_folders_best_effort(created, filtered, timeout=timeout)
            return created

    async def _track_folders_detailed(
        self,
        project_id: str,
        folders: Sequence[Mapping[str, str]],
        *,
        timeout: float | None,
    ) -> tuple[list[str], list[dict[str, str]]]:
        """Add folders additively and report every added or skipped path."""
        pending = [dict(folder) for folder in folders if isinstance(folder, Mapping)]
        if not pending:
            return [], []
        try:
            await self.update_project(project_id, track_folders=pending, timeout=timeout)
            return [str(f.get("path", "")) for f in pending if f.get("path")], []
        except (T3AuthError, T3TransportSecurityError, T3ConnectionError):
            raise
        except T3RpcCallError as exc:
            if len(pending) == 1:
                return [], [{"path": str(pending[0].get("path", "")), "reason": _skip_reason(exc)}]
            logger.debug("T3 batch trackFolders failed for %s (%s); retrying per folder", project_id, _skip_reason(exc))
        added: list[str] = []
        skipped: list[dict[str, str]] = []
        for folder in pending:
            path = str(folder.get("path", ""))
            try:
                await self.update_project(project_id, track_folders=[folder], timeout=timeout)
                if path:
                    added.append(path)
            except (T3AuthError, T3TransportSecurityError, T3ConnectionError):
                raise
            except T3RpcCallError as exc:
                skipped.append({"path": path, "reason": _skip_reason(exc)})
            except T3RpcError as exc:
                skipped.append({"path": path, "reason": type(exc).__name__})
        return added, skipped

    async def _create_detailed_at_root(
        self, candidate_root: str, candidate_id: str, proj_title: str,
        tracked_folders: Sequence[Mapping[str, str]] | None,
        *, resolve_symlinks: bool, timeout: float | None,
    ) -> tuple[str, list[str], list[dict[str, str]]]:
        """Create a project at ``candidate_root``; retry without folders if rejected."""
        filtered = _select_track_folders(tracked_folders, root=candidate_root, resolve_symlinks=resolve_symlinks)
        try:
            created = await self._create_project_record(candidate_id, proj_title, candidate_root, filtered, timeout=timeout)
            return created, [str(f.get("path", "")) for f in filtered if f.get("path")], []
        except T3RpcCallError as exc:
            if _is_project_conflict(exc) or not filtered:
                raise
            logger.warning("T3 project.create with tracked folders failed (%s); retrying without folders", _skip_reason(exc))
        created = await self._create_project_record(candidate_id, proj_title, candidate_root, [], timeout=timeout)
        added, skipped = await self._track_folders_detailed(created, filtered, timeout=timeout)
        return created, added, skipped

    async def _existing_detailed(
        self,
        existing_id: str,
        snapshot: Mapping[str, Any] | None,
        workspace_root: str,
        tracked_folders: Sequence[Mapping[str, str]] | None,
        title: str | None,
        *,
        resolve_symlinks: bool,
        timeout: float | None,
    ) -> dict[str, Any]:
        added: list[str] = []
        skipped: list[dict[str, str]] = []
        existing_title = None
        if snapshot is not None:
            missing = _missing_track_folders(tracked_folders, workspace_root, snapshot, resolve_symlinks=resolve_symlinks)
            if missing:
                added, skipped = await self._track_folders_detailed(existing_id, missing, timeout=timeout)
            effective_root = _project_root_norm(snapshot) or _normalize_workspace_path(workspace_root)
            raw_title = snapshot.get("title")
            existing_title = raw_title if isinstance(raw_title, str) else None
        else:
            effective_root = _normalize_workspace_path(workspace_root)
        if title and title != existing_title:
            await self.update_project(existing_id, title=title, timeout=timeout)
            existing_title = title
        return {
            "project_id": existing_id, "created": False, "workspace_root": effective_root,
            "tracked_folders_added": added, "skipped_folders": skipped,
            "title": existing_title or title or Path(effective_root).name or "Hermes Workspace",
        }

    async def ensure_project_detailed(
        self,
        workspace_root: str,
        *,
        title: str | None = None,
        tracked_folders: Sequence[Mapping[str, str]] | None = None,
        match_paths: Sequence[str] | None = None,
        project_id: str | None = None,
        resolve_symlinks: bool | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        """Reuse or create a T3 project and report folders added and skipped.
        Unreadable workspaceRoot candidates are skipped with a reason and the
        next candidate folder is promoted. Folders rejected by T3 are reported
        in ``skipped_folders`` instead of aborting the sync.
        """
        if not isinstance(workspace_root, str) or not workspace_root.strip():
            raise ValueError("workspace_root must be a non-empty string")
        use_symlinks = _is_loopback_base_url(self.base_url) if resolve_symlinks is None else bool(resolve_symlinks)
        norm_root = _normalize_workspace_path(workspace_root)
        try:
            listed: list[dict[str, Any]] | None = await self.projects_list(timeout=timeout)
        except (T3AuthError, T3TransportSecurityError):
            raise
        except (T3RpcError, T3ConnectionError) as exc:
            logger.debug("T3 project listing failed (%s); trying create", type(exc).__name__)
            listed = None
        if listed is not None:
            matched = _match_listed_project(listed, norm_root, match_paths, resolve_symlinks=use_symlinks)
            if matched is not None:
                existing_id = _project_record_id(matched)
                if existing_id is None:
                    raise T3RpcError("Matched T3 project is missing an id")
                return await self._existing_detailed(
                    existing_id, matched, workspace_root, tracked_folders, title,
                    resolve_symlinks=use_symlinks, timeout=timeout,
                )
        candidates = candidate_project_roots(workspace_root, tracked_folders, match_paths) or [norm_root]
        candidate_id = project_id or f"proj-hermes-{uuid.uuid4().hex[:8]}"
        skipped_roots: list[dict[str, str]] = []
        for candidate_root in candidates:
            proj_title = title or Path(candidate_root).name or "Hermes Workspace"
            try:
                created_id, added, folder_skips = await self._create_detailed_at_root(
                    candidate_root, candidate_id, proj_title, tracked_folders,
                    resolve_symlinks=use_symlinks, timeout=timeout,
                )
            except T3RpcCallError as exc:
                if _is_project_conflict(exc):
                    existing_id, snapshot = await self._resolve_conflict_project(
                        exc, candidate_root, match_paths, resolve_symlinks=use_symlinks, timeout=timeout,
                    )
                    if existing_id is None:
                        raise
                    result = await self._existing_detailed(
                        existing_id, snapshot, candidate_root, tracked_folders, title,
                        resolve_symlinks=use_symlinks, timeout=timeout,
                    )
                    result["skipped_folders"] = skipped_roots + list(result["skipped_folders"])
                    return result
                if _invalid_path_error(exc):
                    skipped_roots.append({"path": candidate_root, "reason": _skip_reason(exc)})
                    continue
                raise
            return {
                "project_id": created_id, "created": True, "workspace_root": candidate_root,
                "tracked_folders_added": added, "skipped_folders": skipped_roots + folder_skips,
                "title": proj_title,
            }
        paths = ", ".join(skip["path"] for skip in skipped_roots)
        raise T3RpcError(
            f"T3 rejected every candidate workspace root ({paths}); "
            f"skipped folders: {json.dumps(skipped_roots, ensure_ascii=False)}"
        )

    async def create_idle_thread(
        self,
        *,
        project_id: str,
        title: str,
        model_selection: Mapping[str, Any],
        thread_id: str | None = None,
        runtime_mode: str = "full-access",
        interaction_mode: str = "default",
        branch: str | None = None,
        worktree_path: str | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        """Create a visible idle thread with zero messages and zero runs."""
        if not isinstance(project_id, str) or not project_id.strip():
            raise ValueError("project_id must be a non-empty string")
        if not isinstance(title, str) or not title.strip():
            raise ValueError("title must be a non-empty string")
        selection = _normalize_model_selection(model_selection)
        if selection is None:
            raise ValueError("model_selection must contain instanceId and model")
        tid = thread_id or f"thr-hermes-{uuid.uuid4().hex[:12]}"
        payload = {
            "type": "thread.create", "commandId": str(uuid.uuid4()), "threadId": tid,
            "createdBy": "user", "creationSource": "web", "projectId": project_id.strip(),
            "title": title, "modelSelection": selection, "runtimeMode": runtime_mode,
            "interactionMode": interaction_mode, "branch": branch, "worktreePath": worktree_path,
        }
        result = await self.request("orchestration.dispatchCommand", payload, timeout=timeout)
        out = dict(result) if isinstance(result, Mapping) else {"result": result}
        out.setdefault("threadId", tid)
        return out

    async def thread_exists_and_active(
        self, thread_id: str, *, timeout: float | None = None,
    ) -> dict[str, Any] | None:
        """Return the thread projection when alive and not deleted or archived."""
        if not isinstance(thread_id, str) or not thread_id.strip():
            return None
        try:
            projection = await self.get_thread_projection(thread_id, timeout=timeout)
        except T3RpcCallError as exc:
            if _thread_not_found(exc):
                return None
            raise
        thread = projection.get("thread") if isinstance(projection, Mapping) else None
        if isinstance(thread, Mapping):
            record = dict(thread)
        elif isinstance(projection, Mapping) and isinstance(projection.get("id"), str):
            record = dict(projection)
        else:
            return None
        if record.get("deletedAt") is not None or record.get("archivedAt") is not None:
            return None
        return record


    async def launch_thread(
        self,
        *,
        project_id: str,
        instance_id: str,
        model: str,
        text: str,
        thread_id: str | None = None,
        title: str = "Hermes Task",
        runtime_mode: str = "full-access",
        interaction_mode: str = "default",
        workspace_strategy: Mapping[str, Any] | None = None,
        attachments: list[dict[str, Any]] | None = None,
        message_id: str | None = None,
        command_id: str | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        """Call ``orchestration.launchThread``."""
        tid = thread_id or f"thr-hermes-{uuid.uuid4().hex[:12]}"
        payload = {
            "commandId": command_id or str(uuid.uuid4()),
            "threadId": tid,
            "projectId": project_id,
            "title": title,
            "modelSelection": {"instanceId": instance_id, "model": model},
            "runtimeMode": runtime_mode,
            "interactionMode": interaction_mode,
            "workspaceStrategy": dict(workspace_strategy) if workspace_strategy is not None else {"type": "root"},
            "initialMessage": {
                "messageId": message_id or str(uuid.uuid4()),
                "text": text,
                "attachments": list(attachments) if attachments is not None else [],
            },
        }
        result = await self.request("orchestration.launchThread", payload, timeout=timeout)
        if isinstance(result, Mapping):
            out = dict(result)
            out.setdefault("threadId", tid)
            return out
        return {"threadId": tid, "result": result}

    async def dispatch_command(
        self,
        command_type: str,
        thread_id: str,
        *,
        command_id: str | None = None,
        timeout: float | None = None,
        **fields: Any,
    ) -> Any:
        """Call ``orchestration.dispatchCommand`` (`thread.tag.set`, `thread.stop`, `run.interrupt`, `message.dispatch`)."""
        payload: dict[str, Any] = {
            "type": command_type,
            "commandId": command_id or str(uuid.uuid4()),
            "threadId": thread_id,
            **fields,
        }
        return await self.request("orchestration.dispatchCommand", payload, timeout=timeout)

    async def tag_thread(
        self,
        thread_id: str,
        tag: str = "hermes-managed",
        *,
        tagged: bool = True,
        timeout: float | None = None,
    ) -> Any:
        """Set or clear a thread tag via ``thread.tag.set``."""
        return await self.dispatch_command(
            "thread.tag.set", thread_id, tag=tag, tagged=tagged, timeout=timeout
        )

    async def stop_thread(
        self,
        thread_id: str,
        *,
        reason: str = "hermes_interrupt",
        timeout: float | None = None,
    ) -> Any:
        """Stop an active thread via ``thread.stop``."""
        return await self.dispatch_command(
            "thread.stop", thread_id, reason=reason, timeout=timeout
        )

    async def interrupt_run(
        self,
        thread_id: str,
        run_id: str,
        *,
        reason: str = "hermes_interrupt",
        timeout: float | None = None,
    ) -> Any:
        """Interrupt a specific active run via ``run.interrupt``."""
        return await self.dispatch_command(
            "run.interrupt", thread_id, runId=run_id, reason=reason, timeout=timeout
        )

    async def dispatch_message(
        self,
        thread_id: str,
        text: str,
        *,
        target_run_id: str | None = None,
        attachments: list[dict[str, Any]] | None = None,
        message_id: str | None = None,
        timeout: float | None = None,
    ) -> Any:
        """Dispatch a follow-up or steer message via ``message.dispatch``."""
        dispatch_mode: dict[str, Any] = (
            {"type": "steer_active", "targetRunId": target_run_id}
            if target_run_id
            else {"type": "start_immediately"}
        )
        return await self.dispatch_command(
            "message.dispatch",
            thread_id,
            messageId=message_id or str(uuid.uuid4()),
            createdBy="user",
            creationSource="web",
            dispatchMode=dispatch_mode,
            text=text,
            attachments=list(attachments) if attachments is not None else [],
            timeout=timeout,
        )

    def subscribe_thread(self, thread_id: str) -> AsyncGenerator[dict[str, Any], None]:
        """Subscribe to live ``OrchestrationV2ThreadStreamItem`` updates for ``thread_id``."""
        return self._subscribe_stream("orchestration.subscribeThread", {"threadId": thread_id})

    async def get_thread_projection(self, thread_id: str, *, timeout: float | None = None) -> dict[str, Any]:
        """Fetch the authoritative thread projection via ``orchestration.getThreadProjection``."""
        result = await self.request("orchestration.getThreadProjection", {"threadId": thread_id}, timeout=timeout)
        return result if isinstance(result, dict) else {}

    async def peer_links_list(self, *, timeout: float | None = None) -> list[dict[str, Any]]:
        """List peer links from the primary T3 server via ``peerLinks.list``."""
        raw = await self.request("peerLinks.list", {}, timeout=timeout)
        if isinstance(raw, list):
            return [item for item in raw if isinstance(item, dict)]
        if isinstance(raw, Mapping):
            links = raw.get("links")
            if isinstance(links, list):
                return [item for item in links if isinstance(item, dict)]
        return []

    def _peer_lock(self, environment_id: str) -> asyncio.Lock:
        lock = self._peer_pair_locks.get(environment_id)
        if lock is None:
            lock = asyncio.Lock()
            self._peer_pair_locks[environment_id] = lock
        return lock

    async def peer_links_pair_client(
        self,
        environment_id: str,
        *,
        peer_base_url: str | None = None,
        host_alias: str | None = None,
        token_store: T3ClientTokenStore | None = None,
        client_label: str | None = None,
        timeout: float | None = None,
    ) -> T3TokenRecord:
        """Bootstrap a direct peer client token via ``peerLinks.pairClient``.

        - Serialized per ``environment_id`` with an ``asyncio.Lock`` so concurrent
          callers do not race and waste one-time bootstrap credentials.
        - Validates the peer URL against transport security rules before exchanging.
        - Reuses a valid, non-expired, URL-pinned cached token when available.
        - Holds the 3-minute bootstrap credential in memory only (never logged or persisted).
        - Exchanges at the peer's ``/oauth/token`` and persists a ``0600`` URL-pinned token.
        """
        if not isinstance(environment_id, str) or not environment_id.strip():
            raise ValueError("environment_id must be a non-empty string")
        store = token_store if token_store is not None else self._token_store
        save_alias = host_alias

        async with self._peer_lock(environment_id):
            target_url: str
            if peer_base_url is not None:
                target_url = validate_t3_base_url(peer_base_url)
            else:
                links = await self.peer_links_list(timeout=timeout)
                matched = next(
                    (lnk for lnk in links if lnk.get("environmentId") == environment_id),
                    None,
                )
                if matched is None:
                    raise T3RpcError(f"Peer link not found for environmentId={environment_id!r}")
                target_url = _select_peer_url(matched)
                if save_alias is None and isinstance(matched.get("label"), str):
                    candidate = re.sub(r"[^a-z0-9-]+", "-", matched["label"].strip().lower()).strip("-")
                    if candidate:
                        save_alias = candidate[:64]

            if store is not None and save_alias:
                try:
                    cached = store.load(
                        save_alias,
                        expected_environment_id=environment_id,
                        expected_base_url=target_url,
                        check_expiry=True,
                    )
                    if cached is not None:
                        return cached
                except T3TokenPinMismatchError:
                    logger.warning(
                        "Cached T3 peer token pin mismatch for host=%s environment_id=%s; re-pairing against %s",
                        save_alias,
                        environment_id,
                        target_url,
                    )
                except T3TokenExpiredError:
                    # Token expired -> re-pair below.
                    pass
                except T3TokenStorePermissionError:
                    raise

            paired = await self.request(
                "peerLinks.pairClient",
                {"environmentId": environment_id},
                timeout=timeout,
            )
            if not isinstance(paired, Mapping):
                raise T3RpcError("peerLinks.pairClient returned invalid response")
            bootstrap_credential = paired.get("credential") or paired.get("pairingCode")
            if not isinstance(bootstrap_credential, str) or not bootstrap_credential.strip():
                raise _auth_error(
                    f"peerLinks.pairClient did not return a bootstrap credential for {environment_id!r}"
                )
            try:
                tok_info = await exchange_pairing_code(
                    target_url,
                    bootstrap_credential,
                    client_label=client_label or f"{self.client_label}-peer",
                    timeout_s=self.connect_timeout_s,
                    http_client=self._http_client,
                )
            finally:
                # Ensure bootstrap credential is never retained beyond the exchange.
                bootstrap_credential = ""

            expires_at = float(tok_info.get("expires_at") or (time.time() + 30 * 86400))
            record = T3TokenRecord(
                access_token=str(tok_info["access_token"]),
                expires_at=expires_at,
                environment_id=environment_id,
                base_url=target_url,
            )
            if store is not None and save_alias:
                store.save(save_alias, record)
            return record

    def peer_links_subscribe_thread(
        self,
        environment_id: str,
        thread_id: str,
    ) -> AsyncGenerator[dict[str, Any], None]:
        """Read-only stream relay fallback via ``peerLinks.subscribeThread``."""
        return self._subscribe_stream(
            "peerLinks.subscribeThread",
            {"environmentId": environment_id, "threadId": thread_id},
        )
