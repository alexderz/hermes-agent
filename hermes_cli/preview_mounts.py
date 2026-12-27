"""Preview-origin mounts: isolated origin config, mount registry, and ASGI host gate.

An isolated preview origin serves mounted files from a distinct host so preview HTML
cannot read Hermes cookies or call the main API. This module holds the pure pieces:

* :class:`PreviewOriginConfig` / :func:`resolve_preview_origin_config` -- read and
  strictly validate ``webapp.preview_*`` settings.
* :class:`PreviewMount` / :class:`PreviewMountStore` -- in-memory LRU registry with an
  idle-extended TTL, credential-generation binding and revocation tombstones.
* :func:`resolve_mount_root` -- ancestor-safe mount-root floor.
* :func:`extract_html_entry_hints` -- read-only 16 KiB HTML head peek.
* :class:`PreviewOriginHostGate` / :func:`is_preview_origin_scope` -- outermost pure
  ASGI host-dispatch gate for both HTTP and WebSocket scopes.

The module is import-light (stdlib only at import time); Starlette response classes
and the heavier filesystem guards are imported lazily inside request paths.
"""
from __future__ import annotations

import asyncio
import html
import ipaddress
import logging
import os
import re
import secrets
import stat
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field, replace
from pathlib import Path, PurePath, PurePosixPath
from typing import Any, Optional
from urllib.parse import quote, urlsplit, urlunsplit

IDLE_TTL_SECONDS = 86400
MAX_MOUNTS = 256
_log = logging.getLogger(__name__)

_VCS_METADATA_COMPONENTS = frozenset({".git", ".hg", ".svn"})

_DOMAIN_RE = re.compile(
    r"^(?=.{1,253}$)(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+$"
)
_MOUNT_ID_RE = re.compile(r"^[0-9a-f]{32}$")
_HEX32_RE = re.compile(r"^[0-9A-Fa-f]{32}$")
_HOST_LABEL_RE = re.compile(r"^[A-Za-z0-9_](?:[A-Za-z0-9_-]{0,61}[A-Za-z0-9_])?$")
_BAD_ORIGIN_CHARS = frozenset({";", "'", '"', "\r", "\n", "\t", " ", "<", ">", "\\", ","})
_PUBLIC_SUFFIXES_TWO = frozenset({"co.uk", "org.uk", "com.au", "co.jp", "com.br"})

_REALIP_RANGES = tuple(ipaddress.ip_network(n) for n in (
    "0.0.0.0/8", "10.0.0.0/8", "100.64.0.0/10", "127.0.0.0/8", "169.254.0.0/16",
    "172.16.0.0/12", "192.0.0.0/24", "192.0.2.0/24", "192.168.0.0/16", "198.18.0.0/15",
    "198.51.100.0/24", "203.0.113.0/24", "224.0.0.0/4", "240.0.0.0/4",
))

_PREVIEW_MIME_TYPES = {
    ".html": "text/html", ".htm": "text/html", ".js": "text/javascript",
    ".mjs": "text/javascript", ".css": "text/css", ".wasm": "application/wasm",
    ".svg": "image/svg+xml", ".pdf": "application/pdf", ".json": "application/json",
    ".txt": "text/plain", ".md": "text/markdown", ".markdown": "text/markdown",
    ".xml": "application/xml", ".csv": "text/csv", ".png": "image/png",
    ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".gif": "image/gif",
    ".webp": "image/webp", ".bmp": "image/bmp", ".ico": "image/x-icon",
    ".avif": "image/avif", ".woff": "font/woff", ".woff2": "font/woff2",
    ".ttf": "font/ttf", ".otf": "font/otf", ".eot": "application/vnd.ms-fontobject",
    ".map": "application/json", ".webmanifest": "application/manifest+json",
    ".mp3": "audio/mpeg", ".wav": "audio/wav", ".ogg": "audio/ogg",
    ".mp4": "video/mp4", ".webm": "video/webm",
}
_CHARSET_TYPES = frozenset({"text/html", "text/javascript", "text/css", "text/plain", "text/markdown"})

_EXPIRED_BODY = (
    '<!doctype html><html lang="en"><head><meta charset="utf-8">'
    '<meta name="viewport" content="width=device-width, initial-scale=1">'
    "<title>Preview expired</title></head>"
    '<body style="margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;'
    "font-family:system-ui,sans-serif;background:#111;color:#eee;padding:24px;box-sizing:border-box\">"
    '<main style="max-width:420px;text-align:center">'
    '<h1 style="font-size:1.25rem;margin:0 0 12px">Preview expired — reopen from Hermes</h1>'
    '<p style="opacity:.8;margin:0 0 24px">This preview is no longer available.</p>'
    '<a href="{href}" style="display:inline-flex;align-items:center;justify-content:center;'
    "min-height: 44px;padding:0 20px;border-radius:10px;background:#2f6fed;color:#fff;"
    'text-decoration:none;font-weight:600">Reopen preview</a>'
    "</main></body></html>"
)


def is_vcs_metadata_path(path: str | PurePath) -> bool:
    """True when any path component is ``.git``, ``.hg`` or ``.svn`` (case-insensitive)."""
    parts = PurePosixPath(str(path).replace("\\", "/")).parts
    return any(part.lower() in _VCS_METADATA_COMPONENTS for part in parts)


@dataclass(frozen=True)
class PreviewOriginConfig:
    domain: str = ""
    mode: str = "subdomain"
    public_url: str = ""
    frame_ancestors: tuple[str, ...] = ()
    csp_extra_sources: tuple[str, ...] = ()

    @property
    def configured(self) -> bool:
        return bool(self.domain)

    def effective_frame_ancestors(self) -> tuple[str, ...]:
        if self.frame_ancestors:
            return self.frame_ancestors
        origin = _origin_from_url(self.public_url)
        return (origin,) if origin else ()

    def frame_ancestors_value(self) -> str:
        return " ".join(self.effective_frame_ancestors()) or "'none'"

    def preview_origin(self, mount_id: str) -> str:
        if self.mode == "path":
            return f"https://{self.domain}"
        return f"https://{mount_id}.{self.domain}"

    def preview_url(self, mount_id: str, entry_rel_path: str) -> str:
        rel = quote(entry_rel_path.lstrip("/"), safe="/")
        if self.mode == "path":
            return f"https://{self.domain}/m/{mount_id}/{rel}"
        return f"https://{mount_id}.{self.domain}/{rel}"


def _validate_domain(value: str) -> str:
    domain = value.strip().lower()
    if not _DOMAIN_RE.fullmatch(domain):
        raise ValueError("webapp.preview_origin_domain must be a bare DNS hostname")
    return domain


def _origin_from_url(public_url: str) -> str:
    try:
        parts = urlsplit(public_url)
    except ValueError:
        return ""
    if parts.scheme not in {"http", "https"} or not parts.hostname:
        return ""
    host = parts.hostname
    if ":" in host:
        host = f"[{host}]"
    try:
        port = parts.port
    except ValueError:
        return ""
    netloc = f"{host}:{port}" if port else host
    return f"{parts.scheme}://{netloc}"


def _validate_origin(value: Any, field_name: str) -> str:
    if not isinstance(value, str) or not value or value != value.strip():
        raise ValueError(f"{field_name} entries must be https origin strings")
    if any(c in value for c in _BAD_ORIGIN_CHARS) or "*" in value:
        raise ValueError(f"{field_name} entries may not contain whitespace, quotes or wildcards")
    if not value.lower().startswith("https://"):
        raise ValueError(f"{field_name} entries must be https:// origins")
    try:
        parts = urlsplit(value)
        port = parts.port
    except ValueError as exc:
        raise ValueError(f"{field_name} entry has a malformed port") from exc
    if parts.scheme != "https" or not parts.hostname:
        raise ValueError(f"{field_name} entries must be https:// origins")
    if parts.username or parts.password or parts.path != "" or parts.query or parts.fragment:
        raise ValueError(f"{field_name} entries must be bare origins without paths, queries or credentials")
    if "*" in parts.hostname or parts.hostname.endswith("."):
        raise ValueError(f"{field_name} entry has an invalid hostname")
    if port == 0:
        raise ValueError(f"{field_name} entry has a malformed port")
    host = parts.hostname
    if not _is_ip_literal(host) and not _DOMAIN_RE.fullmatch(host):
        raise ValueError(f"{field_name} entry has an invalid hostname")
    netloc_host = f"[{host}]" if ":" in host else host
    netloc = f"{netloc_host}:{port}" if port else netloc_host
    return urlunsplit(("https", netloc.lower(), "", "", ""))


def _is_ip_literal(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True


def _address_is_public(addr: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(addr, ipaddress.IPv6Address):
        if addr.ipv4_mapped is not None or addr.sixtofour is not None or addr.teredo is not None:
            return False
        if addr.is_site_local or addr.is_link_local or addr.is_loopback or addr.is_multicast:
            return False
        if not addr.is_global or addr.is_private or addr.is_reserved or addr.is_unspecified:
            return False
        return True
    if any(addr in net for net in _REALIP_RANGES):
        return False
    return bool(addr.is_global) and not (addr.is_private or addr.is_loopback or addr.is_reserved
                                        or addr.is_multicast or addr.is_unspecified or addr.is_link_local)


def _host_same_site(left: str, right: str) -> bool:
    a, b = left.lower().strip("."), right.lower().strip(".")
    if not a or not b:
        return False
    if a == b or a.endswith("." + b) or b.endswith("." + a):
        return True
    if _is_ip_literal(a) or _is_ip_literal(b):
        return False
    return _parent_domain(a) == _parent_domain(b)


def _parent_domain(host: str) -> str:
    labels = host.split(".")
    if len(labels) < 2:
        return host
    two = ".".join(labels[-2:])
    return ".".join(labels[-3:]) if two in _PUBLIC_SUFFIXES_TWO and len(labels) >= 3 else two


def _validate_extra_source(value: Any, config: PreviewOriginConfig) -> str:
    origin = _validate_origin(value, "webapp.preview_csp_extra_sources")
    host = urlsplit(origin).hostname or ""
    if not _is_ip_literal(host):
        if host == "localhost" or host.endswith(".localhost") or host == "local" or host.endswith(".local"):
            raise ValueError("webapp.preview_csp_extra_sources may not name localhost or *.local hosts")
        if "." not in host:
            raise ValueError("webapp.preview_csp_extra_sources must name a public host")
    else:
        if not _address_is_public(ipaddress.ip_address(host)):
            raise ValueError("webapp.preview_csp_extra_sources may not name a private or local address")
    other_hosts = []
    if config.domain:
        other_hosts.append(config.domain)
    public_host = urlsplit(config.public_url).hostname if config.public_url else None
    if public_host:
        other_hosts.append(public_host)
    for ancestor in config.effective_frame_ancestors():
        ancestor_host = urlsplit(ancestor).hostname
        if ancestor_host:
            other_hosts.append(ancestor_host)
    if any(_host_same_site(host, other) for other in other_hosts):
        raise ValueError("webapp.preview_csp_extra_sources may not overlap the public or frame-ancestor site")
    return origin


def _config_str_list(block: dict, key: str) -> list:
    value = block.get(key, [])
    if value is None:
        return []
    if not isinstance(value, (list, tuple)):
        raise ValueError(f"webapp.{key} must be a list")
    return list(value)


def resolve_preview_origin_config(
    config: Optional[dict] = None,
    *,
    public_url: Optional[str] = None,
    trusted_public_hosts: Any = (),
) -> PreviewOriginConfig:
    """Read ``webapp.preview_*`` from *config* (or the live config) and strictly validate it."""
    if config is None:
        try:
            from hermes_cli.config import load_config
            config = load_config()
        except (ImportError, OSError, ValueError) as exc:
            _log.warning("Preview config could not be loaded; previews stay unconfigured: %s", exc,
                         exc_info=True)
            config = {}
    block = config.get("webapp") if isinstance(config, dict) else None
    block = block if isinstance(block, dict) else {}
    raw_domain = block.get("preview_origin_domain", "") or ""
    if not isinstance(raw_domain, str):
        raise ValueError("webapp.preview_origin_domain must be a string")
    domain = _validate_domain(raw_domain) if raw_domain.strip() else ""
    mode = block.get("preview_origin_mode", "subdomain") or "subdomain"
    if mode not in {"subdomain", "path"}:
        raise ValueError("webapp.preview_origin_mode must be 'subdomain' or 'path'")
    if not isinstance(block.get("preview_origin_mode", "subdomain"), str):
        raise ValueError("webapp.preview_origin_mode must be 'subdomain' or 'path'")
    public = public_url if public_url is not None else str(block.get("public_url", "") or "")
    public = public.strip()
    ancestors = tuple(_validate_origin(item, "webapp.preview_frame_ancestors")
                      for item in _config_str_list(block, "preview_frame_ancestors"))
    default_origin = _origin_from_url(public)
    if not ancestors and default_origin.startswith("https://"):
        ancestors = (default_origin,)
    pending = PreviewOriginConfig(domain=domain, mode=mode, public_url=public, frame_ancestors=ancestors)
    extras = tuple(_validate_extra_source(item, pending)
                   for item in _config_str_list(block, "preview_csp_extra_sources"))
    resolved = replace(pending, csp_extra_sources=extras)
    if resolved.configured:
        for trusted in trusted_public_hosts or ():
            host = str(trusted).strip().strip(".").lower()
            if host == resolved.domain or host.endswith("." + resolved.domain):
                raise ValueError("preview domain must NEVER be added to trusted_public_hosts")
    return resolved


def preview_origin_is_safe(config: PreviewOriginConfig, request: Any = None,
                           public_url: Optional[str] = None) -> bool:
    """LLD-named alias for :func:`preview_origin_request_is_safe` with an optional URL override."""
    if public_url is not None and public_url != config.public_url:
        config = replace(config, public_url=public_url)
    return preview_origin_request_is_safe(config, request)


def preview_origin_request_is_safe(config: PreviewOriginConfig, request: Any) -> bool:
    """Unconditional HTTPS, root-path and empty-prefix gate for preview-origin minting."""
    if not config.configured:
        return False
    try:
        parts = urlsplit(config.public_url)
        port = parts.port
    except ValueError:
        return False
    if parts.scheme != "https" or not parts.hostname or port == 0:
        return False
    if parts.path not in ("", "/") or parts.query or parts.fragment:
        return False
    if request is None:
        return True
    from hermes_cli.dashboard_auth.cookies import detect_https
    from hermes_cli.dashboard_auth.prefix import prefix_from_request

    if not detect_https(request) or prefix_from_request(request):
        return False
    return not (request.headers.get("x-forwarded-prefix") or "").strip()


def build_preview_csp(config: PreviewOriginConfig, *, pdf: bool = False) -> str:
    ancestors = config.frame_ancestors_value()
    if pdf:
        return f"default-src 'none'; object-src 'self'; frame-ancestors {ancestors}"
    extra = (" " + " ".join(config.csp_extra_sources)) if config.csp_extra_sources else ""
    return (
        "default-src 'self' data: blob:; "
        f"script-src 'self' 'unsafe-inline' 'unsafe-eval' 'wasm-unsafe-eval' data: blob:{extra}; "
        f"style-src 'self' 'unsafe-inline' data: blob:{extra}; "
        f"img-src 'self' data: blob:{extra}; "
        f"font-src 'self' data: blob:{extra}; "
        "media-src 'self' data: blob:; connect-src 'self' data: blob:; "
        "worker-src 'self' blob:; frame-src 'self' data: blob:; "
        "object-src 'none'; base-uri 'self'; form-action 'self'; "
        f"frame-ancestors {ancestors}"
    )


def preview_mime_type(path: str | PurePath) -> str:
    """Base MIME type for a previewed file (explicit table, never sniffing)."""
    suffix = PurePath(str(path)).suffix.lower()
    return _PREVIEW_MIME_TYPES.get(suffix, "application/octet-stream")


def preview_content_type(path: str | PurePath) -> str:
    """Content-Type header value for a previewed file."""
    base = preview_mime_type(path)
    return f"{base}; charset=utf-8" if base in _CHARSET_TYPES else base


def extract_html_entry_hints(path: Path) -> dict[str, Any]:
    """Peek up to 16 KiB of an .html/.htm file (read-only) for viewport/canvas hints."""
    if PurePath(str(path)).suffix.lower() not in {".html", ".htm"}:
        return {}
    try:
        with open(path, "rb") as handle:
            data = handle.read(16 * 1024)
    except OSError:
        data = b""
    text = data.decode("utf-8", errors="ignore")
    has_viewport = re.search(r"<meta\b[^>]*\bname\s*=\s*[\"']?viewport\b", text, re.IGNORECASE) is not None
    widths, heights = [], []
    for tag in re.findall(r"<canvas\b[^>]*>", text, re.IGNORECASE):
        width = re.search(r"(?<![\w-])width\s*=\s*[\"']?(\d+)", tag, re.IGNORECASE)
        height = re.search(r"(?<![\w-])height\s*=\s*[\"']?(\d+)", tag, re.IGNORECASE)
        if width:
            widths.append(int(width.group(1)))
        if height:
            heights.append(int(height.group(1)))
    return {
        "has_viewport_meta": has_viewport,
        "declared_canvas_width": max(widths) if widths else None,
        "declared_canvas_height": max(heights) if heights else None,
    }


# ── mount-root floor ─────────────────────────────────────────────────────────


def _norm_path(path: str | Path) -> Path:
    return Path(os.path.normcase(os.path.realpath(str(path))))


def _protected_mount_anchors() -> list[Path]:
    homes = [Path.home()]
    try:
        from hermes_constants import get_hermes_home
        homes.append(Path(get_hermes_home()))
    except (ImportError, OSError, ValueError) as exc:
        _log.debug("Hermes home could not be resolved for mount-root floor: %s", exc)
    try:
        from agent.file_safety import hermes_credential_homes
        homes.extend(hermes_credential_homes())
    except (ImportError, OSError, ValueError) as exc:
        _log.debug("Credential homes could not be resolved for mount-root floor: %s", exc)
    resolved: list[Path] = []
    for home in homes:
        try:
            resolved.append(_norm_path(home))
        except (OSError, ValueError):
            continue
    return resolved


def _broad_forbidden_roots() -> set[str]:
    roots = {"/", "/tmp", "/var/tmp", "/etc", "/var", "/proc", "/sys", "/dev"}  # no-tmp: ok — forbidden system mount-root floor
    return {os.path.normcase(str(_norm_path(root))) for root in roots}


def is_forbidden_mount_root(root: Path) -> bool:
    """True when *root* is a filesystem/drive root, a broad system root, or an ancestor of a protected home."""
    candidate = _norm_path(root)
    if candidate == candidate.parent:
        return True
    if os.path.normcase(str(candidate)) in _broad_forbidden_roots():
        return True
    for anchor in _protected_mount_anchors():
        if candidate == anchor or candidate in anchor.parents:
            return True
    return False


def _path_is_under(root: Path, target: Path) -> bool:
    try:
        return target == root or root in target.parents
    except (OSError, ValueError):
        return False


def resolve_mount_root(target: Path, session_cwd: Optional[str] = None) -> tuple[Path, bool]:
    """Pick an ancestor-safe mount root for *target*; returns ``(root, single_file_only)``."""
    real = _norm_path(target)
    candidates: list[Path] = []
    try:
        from hermes_cli.web_routers.files import _fs_find_git_root
        git_root = _fs_find_git_root(real.parent)
    except (ImportError, OSError, ValueError) as exc:
        _log.debug("Git root lookup failed for mount root: %s", exc)
        git_root = None
    if git_root:
        candidates.append(_norm_path(git_root))
    if session_cwd:
        try:
            cwd = _norm_path(session_cwd)
            if cwd.is_dir():
                candidates.append(cwd)
        except (OSError, ValueError):
            pass
    for root in candidates:
        if _path_is_under(root, real) and not is_forbidden_mount_root(root):
            return root, False
    parent = real.parent
    if is_forbidden_mount_root(parent):
        return parent, True
    return parent, False


# ── mount registry ───────────────────────────────────────────────────────────


@dataclass
class PreviewMount:
    mount_id: str
    root: Path
    entry_rel_path: str
    single_file_only: bool
    mime_type: str
    authority: Any
    entry_hints: dict[str, Any] = field(default_factory=dict)
    idle_ttl_seconds: int = IDLE_TTL_SECONDS
    generation: Optional[str] = None
    cookie_authenticated: bool = False
    profile_key: str = ""
    reuse_key: tuple = ()
    created_at: float = 0.0
    last_accessed: float = 0.0


class PreviewMountStore:
    """Thread-safe in-memory mount registry (LRU cap, idle-extended TTL, tombstones)."""

    def __init__(self, max_mounts: int = MAX_MOUNTS, idle_ttl_seconds: int = IDLE_TTL_SECONDS,
                 max_tombstones: int = 1024) -> None:
        self.max_mounts = max(1, int(max_mounts))
        self.idle_ttl_seconds = int(idle_ttl_seconds)
        self.max_tombstones = max(1, int(max_tombstones))
        self.logout_epoch = 0
        self._lock = threading.RLock()
        self._mounts: OrderedDict[str, PreviewMount] = OrderedDict()
        self._expired: OrderedDict[str, float] = OrderedDict()

    def __len__(self) -> int:
        with self._lock:
            return len(self._mounts)

    def __bool__(self) -> bool:
        return True

    def _mark_expired_locked(self, mount_id: str, now: float) -> None:
        self._expired[mount_id] = now
        self._expired.move_to_end(mount_id)
        while len(self._expired) > self.max_tombstones:
            self._expired.popitem(last=False)

    def _purge_expired_locked(self, now: float) -> None:
        stale = [mid for mid, mount in self._mounts.items()
                 if now - mount.last_accessed > mount.idle_ttl_seconds]
        for mid in stale:
            self._mounts.pop(mid, None)
            self._mark_expired_locked(mid, now)

    def _key(self, root: Path, entry_rel_path: str, single_file_only: bool, profile_key: str,
             authority: Any, generation: Optional[str], cookie_authenticated: bool,
             logout_epoch: Optional[int]) -> tuple:
        epoch = self.logout_epoch if logout_epoch is None else logout_epoch
        return (str(root), entry_rel_path, bool(single_file_only), str(profile_key or ""),
                tuple(getattr(authority, "homes", ())), generation, bool(cookie_authenticated), epoch)

    def get_or_mint(
        self, *, root: Path, entry_rel_path: str, single_file_only: bool, mime_type: str,
        authority: Any, entry_hints: Optional[dict[str, Any]] = None, profile_key: str = "",
        generation: Optional[str] = None, cookie_authenticated: bool = False,
        logout_epoch: Optional[int] = None,
    ) -> tuple[PreviewMount, bool]:
        now = time.monotonic()
        key = self._key(root, entry_rel_path, single_file_only, profile_key, authority,
                        generation, cookie_authenticated, logout_epoch)
        with self._lock:
            self._purge_expired_locked(now)
            for mount in self._mounts.values():
                if mount.reuse_key == key:
                    mount.last_accessed = now
                    self._mounts.move_to_end(mount.mount_id)
                    return mount, False
            mount_id = secrets.token_hex(16)
            while mount_id in self._mounts or mount_id in self._expired:
                mount_id = secrets.token_hex(16)
            mount = PreviewMount(
                mount_id=mount_id, root=Path(root), entry_rel_path=entry_rel_path,
                single_file_only=bool(single_file_only), mime_type=mime_type,
                authority=authority, entry_hints=dict(entry_hints or {}),
                idle_ttl_seconds=self.idle_ttl_seconds, generation=generation,
                cookie_authenticated=bool(cookie_authenticated), profile_key=str(profile_key or ""),
                reuse_key=key, created_at=now, last_accessed=now,
            )
            self._mounts[mount_id] = mount
            while len(self._mounts) > self.max_mounts:
                old_id, _old = self._mounts.popitem(last=False)
                self._mark_expired_locked(old_id, now)
            return mount, True

    def get(self, mount_id: str) -> Optional[PreviewMount]:
        from hermes_cli import webapp_sign_in

        now = time.monotonic()
        with self._lock:
            self._purge_expired_locked(now)
            mount = self._mounts.get(mount_id)
            if mount is None:
                return None
            if mount.generation is not None and not webapp_sign_in.is_current(mount.generation):
                self._mounts.pop(mount_id, None)
                self._mark_expired_locked(mount_id, now)
                return None
            mount.last_accessed = now
            self._mounts.move_to_end(mount_id)
            return mount

    def was_expired(self, mount_id: str) -> bool:
        with self._lock:
            return mount_id in self._expired

    def expire(self, mount_id: str) -> None:
        now = time.monotonic()
        with self._lock:
            if self._mounts.pop(mount_id, None) is not None:
                self._mark_expired_locked(mount_id, now)

    def revoke(self, mount_id: str) -> bool:
        now = time.monotonic()
        with self._lock:
            present = self._mounts.pop(mount_id, None) is not None
            if present:
                self._mark_expired_locked(mount_id, now)
            return present

    def revoke_replaced(self) -> int:
        from hermes_cli import webapp_sign_in

        now = time.monotonic()
        with self._lock:
            stale = [mid for mid, mount in self._mounts.items()
                     if mount.generation is not None
                     and not webapp_sign_in.is_current(mount.generation)]
            for mid in stale:
                self._mounts.pop(mid, None)
                self._mark_expired_locked(mid, now)
            return len(stale)

    def revoke_all_cookie_mounts(self) -> int:
        now = time.monotonic()
        with self._lock:
            self.logout_epoch += 1
            stale = [mid for mid, mount in self._mounts.items() if mount.cookie_authenticated]
            for mid in stale:
                self._mounts.pop(mid, None)
                self._mark_expired_locked(mid, now)
            return len(stale)

    def clear(self) -> None:
        with self._lock:
            self._mounts.clear()
            self._expired.clear()
            self.logout_epoch = 0


PREVIEW_MOUNTS = PreviewMountStore()


def revoke_replaced() -> int:
    return PREVIEW_MOUNTS.revoke_replaced()


def revoke_all_cookie_mounts() -> int:
    return PREVIEW_MOUNTS.revoke_all_cookie_mounts()


def revoke_mount(mount_id: str) -> bool:
    return PREVIEW_MOUNTS.revoke(mount_id)


# ── host parsing / preview origin scope ─────────────────────────────────────


@dataclass(frozen=True)
class _HostInfo:
    hostname: str
    hostname_lower: str
    trailing_dot: bool = False
    is_ipv6: bool = False


def _port_is_valid(raw: str) -> bool:
    if not raw or not raw.isdigit():
        return False
    value = int(raw)
    return 1 <= value <= 65535


def _parse_host_value(value: str) -> tuple[Optional[_HostInfo], Optional[str]]:
    if not value or value != value.strip():
        return None, "Invalid Host header"
    if any(c in value for c in "\"'<> \n\r\t/?#@\\"):
        return None, "Invalid Host header"
    if value.startswith("["):
        close = value.find("]")
        if close == -1:
            return None, "Malformed IPv6 Host header"
        inside = value[1:close]
        if ":" not in inside:
            return None, "Malformed IPv6 Host header"
        try:
            ipaddress.IPv6Address(inside)
        except ValueError:
            return None, "Malformed IPv6 Host header"
        suffix = value[close + 1:]
        if suffix:
            if not suffix.startswith(":") or not _port_is_valid(suffix[1:]):
                return None, "Invalid Host port"
        return _HostInfo(hostname=inside, hostname_lower=inside.lower(), is_ipv6=True), None
    if value.count(":") > 1:
        return None, "Malformed IPv6 Host header"
    hostname, port = value, None
    if ":" in value:
        hostname, port = value.rsplit(":", 1)
        if not _port_is_valid(port):
            return None, "Invalid Host port"
    if not hostname:
        return None, "Invalid Host header"
    trailing_dot = hostname.endswith(".")
    trimmed = hostname[:-1] if trailing_dot else hostname
    if not trimmed or ".." in trimmed:
        return None, "Invalid Host header"
    labels = trimmed.split(".")
    if any(not _HOST_LABEL_RE.fullmatch(label) for label in labels):
        return None, "Invalid Host header"
    return _HostInfo(hostname=hostname, hostname_lower=trimmed.lower(), trailing_dot=trailing_dot), None


def _scope_host_headers(scope: dict) -> list[str]:
    headers = scope.get("headers") or []
    return [value.decode("latin-1") for key, value in headers if key.lower() == b"host"]


def _parse_scope_host(scope: dict) -> tuple[Optional[_HostInfo], Optional[str]]:
    values = _scope_host_headers(scope)
    if not values:
        return None, "Missing Host header"
    if len(values) > 1:
        return None, "Duplicate Host header"
    return _parse_host_value(values[0])


def _host_is_preview_suffix(host_lower: str, config: PreviewOriginConfig) -> bool:
    return host_lower == config.domain or host_lower.endswith("." + config.domain)


def _raw_host_suffix_preview(raw_host: str, config: PreviewOriginConfig) -> bool:
    value = (raw_host or "").strip()
    if not value or value.startswith("["):
        return False
    if ":" in value:
        value = value.split(":", 1)[0]
    value = value.rstrip(".").lower()
    return _host_is_preview_suffix(value, config)


def is_preview_origin_scope(scope: dict, state: Any) -> bool:
    """True when *scope*'s Host addresses the configured preview origin (or its subdomains)."""
    config = getattr(state, "preview_origin_config", None)
    if config is None or not config.configured:
        return False
    values = _scope_host_headers(scope)
    if not values:
        return False
    return any(_raw_host_suffix_preview(value, config) for value in values)


@dataclass(frozen=True)
class _PreviewTarget:
    mount_id: str
    rel_path: str


@dataclass(frozen=True)
class _Reject:
    status: int
    detail: str


def _classify_path_mode(scope: dict, config: PreviewOriginConfig) -> Any:
    path = scope.get("path", "")
    match = re.match(r"^/m/([0-9A-Fa-f]{32})(/.*)?$", path)
    if not match:
        return _Reject(404, "Not Found")
    raw_label = match.group(1)
    if not _MOUNT_ID_RE.fullmatch(raw_label):
        return _Reject(400, "Invalid preview mount id")
    rel = (match.group(2) or "").lstrip("/")
    return _PreviewTarget(mount_id=raw_label, rel_path=rel)


def _classify_subdomain_mode(info: _HostInfo, scope: dict, config: PreviewOriginConfig) -> Any:
    if info.hostname_lower == config.domain:
        return _Reject(404, "Not Found")
    suffix = info.hostname_lower[:-len(config.domain) - 1]
    if "." in suffix:
        return _Reject(400, "Invalid preview mount id")
    raw_label = info.hostname.split(".", 1)[0]
    if not _MOUNT_ID_RE.fullmatch(raw_label):
        return _Reject(400, "Invalid preview mount id")
    return _PreviewTarget(mount_id=raw_label, rel_path=scope.get("path", "").lstrip("/"))


def _classify_preview_request(info: _HostInfo, scope: dict, config: PreviewOriginConfig) -> Any:
    if info.is_ipv6 or not _host_is_preview_suffix(info.hostname_lower, config):
        return None
    if info.trailing_dot:
        return _Reject(400, "Trailing-dot preview host is not allowed")
    if config.mode == "path":
        if info.hostname_lower != config.domain:
            return _Reject(404, "Not Found")
        return _classify_path_mode(scope, config)
    return _classify_subdomain_mode(info, scope, config)


# ── file verification / response helpers ────────────────────────────────────


class _PreviewDenied(Exception):
    def __init__(self, status: int, detail: str) -> None:
        super().__init__(detail)
        self.status = status
        self.detail = detail


async def _respond(scope: dict, receive: Any, send: Any, status: int, body: str,
                   content_type: str = "text/plain; charset=utf-8",
                   headers: Optional[dict[str, str]] = None) -> None:
    from starlette.responses import Response

    merged = {
        "X-Content-Type-Options": "nosniff",
        "Referrer-Policy": "no-referrer",
        "Cache-Control": "no-store",
    }
    if headers:
        merged.update(headers)
    merged.setdefault("Content-Type", content_type)
    response = Response(content=body.encode("utf-8"), status_code=status, headers=merged)
    await response(scope, receive, send)


async def _error_response(scope: dict, receive: Any, send: Any, status: int, detail: str,
                          extra_headers: Optional[dict[str, str]] = None) -> None:
    await _respond(scope, receive, send, status, detail, headers=extra_headers)


def _verify_preview_file(mount: PreviewMount, rel_path: str) -> Path:
    if is_vcs_metadata_path(rel_path):
        raise _PreviewDenied(403, "Version control metadata is not previewable")
    candidate = mount.root / PurePosixPath(rel_path)
    try:
        from hermes_cli.web_routers.files import (
            _is_local_sensitive_path, _is_sensitive_path, _link_chain, _refuse_live_database,
        )
        hops = _link_chain(candidate)
    except Exception as exc:
        raise _PreviewDenied(403, "Preview guard unavailable") from exc
    if hops is None:
        raise _PreviewDenied(403, "Path escapes preview mount root")
    if any(is_vcs_metadata_path(hop) or _is_sensitive_path(hop) for hop in hops):
        raise _PreviewDenied(403, "Sensitive file is not previewable")
    real = Path(os.path.realpath(candidate))
    if not _path_is_under(mount.root, real) or is_vcs_metadata_path(real):
        raise _PreviewDenied(403, "Path escapes preview mount root")
    if _is_sensitive_path(PurePath(rel_path)) or _is_local_sensitive_path(real):
        raise _PreviewDenied(403, "Sensitive file is not previewable")
    try:
        from hermes_cli.web_server_files import _hosted_fs_read_guard
        from fastapi import HTTPException
        _hosted_fs_read_guard(real)
    except HTTPException as exc:
        raise _PreviewDenied(int(exc.status_code), str(exc.detail)) from exc
    except Exception as exc:
        raise _PreviewDenied(403, "Path is outside the managed read boundary") from exc
    try:
        mount.authority.check_live()
    except FileNotFoundError as exc:
        raise _PreviewDenied(410, "Preview expired") from exc
    try:
        info = os.stat(real)
    except (FileNotFoundError, NotADirectoryError) as exc:
        raise _PreviewDenied(404, "Not Found") from exc
    except PermissionError as exc:
        raise _PreviewDenied(403, "File is not readable") from exc
    except OSError as exc:
        raise _PreviewDenied(400, "Invalid preview path") from exc
    if stat.S_ISDIR(info.st_mode):
        raise _PreviewDenied(404, "Not Found")
    if not stat.S_ISREG(info.st_mode):
        raise _PreviewDenied(403, "Only regular files can be previewed")
    try:
        _refuse_live_database(real)
    except HTTPException as exc:
        raise _PreviewDenied(int(exc.status_code), str(exc.detail)) from exc
    return real


def _expired_response_headers(config: PreviewOriginConfig) -> dict[str, str]:
    return {
        "Content-Security-Policy": build_preview_csp(config, pdf=False),
        "Content-Disposition": "inline",
    }


async def _send_expired(scope: dict, receive: Any, send: Any, config: PreviewOriginConfig) -> None:
    href = html.escape(config.public_url or "/", quote=True)
    body = _EXPIRED_BODY.format(href=href)
    await _respond(scope, receive, send, 410, body, content_type="text/html; charset=utf-8",
                   headers=_expired_response_headers(config))


def _raw_path_rejected(scope: dict) -> bool:
    raw = scope.get("raw_path")
    if isinstance(raw, (bytes, bytearray)):
        text = bytes(raw).decode("latin-1")
    else:
        text = str(raw or scope.get("path", ""))
    return bool(re.search(r"%(?:2f|5c)", text, re.IGNORECASE))


def _decoded_path_rejected(path: str) -> bool:
    return "\x00" in path or "\\" in path or ".." in path.split("/")


def _resolve_rel_path(rel_path: str, mount: Optional[PreviewMount] = None) -> str:
    if rel_path:
        return rel_path
    return mount.entry_rel_path if mount is not None else ""


async def _serve_preview_file(scope: dict, receive: Any, send: Any, mount: PreviewMount,
                              rel_path: str, config: PreviewOriginConfig,
                              store: PreviewMountStore) -> None:
    try:
        real = await asyncio.to_thread(_verify_preview_file, mount, rel_path)
    except _PreviewDenied as denied:
        if denied.status == 410:
            store.expire(mount.mount_id)
            await _send_expired(scope, receive, send, config)
            return
        await _error_response(scope, receive, send, denied.status, denied.detail)
        return
    base_type = preview_mime_type(real)
    csp = build_preview_csp(config, pdf=(base_type == "application/pdf"))
    headers = {
        "Content-Disposition": "inline",
        "X-Content-Type-Options": "nosniff",
        "Referrer-Policy": "no-referrer",
        "Cache-Control": "no-store",
        "Content-Security-Policy": csp,
    }
    from starlette.responses import FileResponse

    response = FileResponse(
        path=str(real), media_type=preview_content_type(real), headers=headers,
        content_disposition_type="inline",
    )
    await response(scope, receive, send)


class PreviewOriginHostGate:
    """Outermost pure ASGI gate that dispatches preview-origin hosts to mounted files."""

    def __init__(self, app: Any, config: Optional[PreviewOriginConfig] = None,
                 store: Optional[PreviewMountStore] = None) -> None:
        self.app = app
        self._config = config
        self._store = store

    def _config_for(self, scope: dict) -> Optional[PreviewOriginConfig]:
        if self._config is not None:
            return self._config
        state = getattr(scope.get("app"), "state", None)
        return getattr(state, "preview_origin_config", None)

    def _store_for(self, scope: dict) -> PreviewMountStore:
        if self._store is not None:
            return self._store
        state = getattr(scope.get("app"), "state", None)
        store = getattr(state, "preview_mount_store", None)
        return store if store is not None else PREVIEW_MOUNTS

    async def _reject(self, scope: dict, receive: Any, send: Any, status: int, detail: str) -> None:
        if scope.get("type") == "websocket":
            await send({"type": "websocket.close", "code": 1008})
            return
        await _error_response(scope, receive, send, status, detail)

    async def __call__(self, scope: dict, receive: Any, send: Any) -> None:
        if scope.get("type") not in {"http", "websocket"}:
            return await self.app(scope, receive, send)
        info, host_error = _parse_scope_host(scope)
        if host_error is not None:
            await self._reject(scope, receive, send, 400, host_error)
            return
        config = self._config_for(scope)
        if config is None or not config.configured:
            return await self.app(scope, receive, send)
        target = _classify_preview_request(info, scope, config)
        if target is None:
            return await self.app(scope, receive, send)
        if isinstance(target, _Reject):
            await self._reject(scope, receive, send, target.status, target.detail)
            return
        await self._handle_preview(scope, receive, send, config, target)

    async def _handle_preview(self, scope: dict, receive: Any, send: Any,
                              config: PreviewOriginConfig, target: _PreviewTarget) -> None:
        if scope.get("type") == "websocket":
            await send({"type": "websocket.close", "code": 1008})
            return
        if scope.get("method") not in {"GET", "HEAD"}:
            await _error_response(scope, receive, send, 405, "Method Not Allowed",
                                  extra_headers={"Allow": "GET, HEAD"})
            return
        if _raw_path_rejected(scope):
            await _error_response(scope, receive, send, 400, "Invalid preview path")
            return
        path = scope.get("path", "")
        if _decoded_path_rejected(path):
            await _error_response(scope, receive, send, 400, "Invalid preview path")
            return
        store = self._store_for(scope)
        mount = store.get(target.mount_id)
        if mount is None:
            if store.was_expired(target.mount_id):
                await _send_expired(scope, receive, send, config)
                return
            await _error_response(scope, receive, send, 404, "Not Found")
            return
        rel_path = _resolve_rel_path(target.rel_path, mount)
        if mount.single_file_only and rel_path != mount.entry_rel_path:
            await _error_response(scope, receive, send, 404, "Not Found")
            return
        await _serve_preview_file(scope, receive, send, mount, rel_path, config, store)


# Registration hook: sign-out and browser-credential rotation revoke mounts.
from hermes_cli import browser_credential as _browser_credential

_browser_credential.on_rotate("preview mounts", revoke_replaced)
