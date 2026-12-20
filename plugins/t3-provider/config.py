"""Typed configuration and permission-hardened client token store for the T3 provider plugin."""

from __future__ import annotations

import json
import math
import os
import re
import secrets
import stat
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone, UTC
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

try:
    from .model_route import HOST_ALIAS_RE, PROVIDER_NAME_RE
except ImportError:  # pragma: no cover - direct / standalone import
    from model_route import HOST_ALIAS_RE, PROVIDER_NAME_RE  # type: ignore[no-redef]

__all__ = [
    "DEFAULT_CONNECT_TIMEOUT_S",
    "DEFAULT_HIDDEN_TAG",
    "DEFAULT_LOCAL_HOST_ALIAS",
    "DEFAULT_PRIMARY_URL",
    "DEFAULT_RECONNECT_MAX_ATTEMPTS",
    "DEFAULT_RECONNECT_WINDOW_S",
    "DEFAULT_RUNTIME_MODE",
    "DEFAULT_TURN_TIMEOUT_S",
    "LEASE_AWARE_INSTANCE_IDS",
    "T3ClientTokenStore",
    "T3ConfigError",
    "T3HostConfig",
    "T3ProviderConfig",
    "T3TokenExpiredError",
    "T3TokenPinMismatchError",
    "T3TokenRecord",
    "T3TokenStoreError",
    "T3TokenStorePermissionError",
    "build_t3_project_url",
    "build_t3_thread_url",
    "load_t3_provider_config",
    "normalize_pin_url",
]

DEFAULT_PRIMARY_URL = "http://127.0.0.1:3773"
DEFAULT_LOCAL_HOST_ALIAS = "local"
DEFAULT_RUNTIME_MODE = "full-access"
DEFAULT_HIDDEN_TAG = "hermes-managed"
DEFAULT_CONNECT_TIMEOUT_S = 15.0
# No wall-clock turn bound by default: a long delegated build is legitimate work, not a hang. A
# positive value restores a hard deadline; interrupt grace always applies on top of either.
DEFAULT_TURN_TIMEOUT_S: float | None = None
DEFAULT_RECONNECT_MAX_ATTEMPTS = 3
DEFAULT_RECONNECT_WINDOW_S = 15.0
# Harnesses that understand a single leading turn-lease marker. Awareness is the
# resolved instance id; instance_map does not grant it to any other id.
LEASE_AWARE_INSTANCE_IDS = frozenset({"antigravity-hermes", "grok-hermes", "omp-hermes"})

_SAFE_TAG_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}$")
_DIR_PERM_MASK = 0o077  # Disallow any group/other permissions on token dir (0700).
_FILE_PERM_MASK = 0o177  # Disallow execute and any group/other permissions on token file (0600).


class T3ConfigError(ValueError):
    """Raised when T3 provider configuration is invalid."""


class T3TokenStoreError(RuntimeError):
    """Base error for T3 client token store failures."""


class T3TokenStorePermissionError(T3TokenStoreError):
    """Raised when token directory or file permissions are wider than 0700/0600 or symlinked."""


class T3TokenPinMismatchError(T3TokenStoreError):
    """Raised when a cached token's (environment_id, base_url) pin does not match expectations."""


class T3TokenExpiredError(T3TokenStoreError):
    """Raised when a cached T3 client token has expired."""


def _default_hermes_home() -> Path:
    try:
        from hermes_constants import get_hermes_home

        return Path(get_hermes_home())
    except Exception:
        env_home = os.environ.get("HERMES_HOME")
        if env_home:
            return Path(env_home).expanduser()
        return Path.home() / ".hermes"


def normalize_pin_url(url: str) -> str:
    """Canonicalize a base URL for (environment_id, base_url) pin comparison."""
    if not isinstance(url, str) or not url.strip():
        raise T3TokenStoreError("base_url must be a non-empty string")
    parsed = urlsplit(url.strip())
    scheme = parsed.scheme.lower()
    hostname = (parsed.hostname or "").lower().rstrip(".")
    if not scheme or not hostname:
        raise T3TokenStoreError(f"Invalid base_url for token pinning: {url!r}")
    port = parsed.port
    default_ports = {"http": 80, "ws": 80, "https": 443, "wss": 443}
    host_part = f"[{hostname}]" if ":" in hostname else hostname
    if port is not None and default_ports.get(scheme) != port:
        netloc = f"{host_part}:{port}"
    else:
        netloc = host_part
    path = parsed.path.rstrip("/")
    return f"{scheme}://{netloc}{path}"


def _validate_web_url(value: Any, field_name: str) -> str | None:
    """Validate an optional T3 web UI base URL and strip trailing slashes.

    Accepts http/https URLs with a hostname, optional port and path, and no
    embedded userinfo, fragment or query string.
    """
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise T3ConfigError(f"{field_name} must be a non-empty http(s) URL string")
    raw = value.strip()
    try:
        parsed = urlsplit(raw)
    except ValueError as exc:
        raise T3ConfigError(f"{field_name} is not a valid URL: {value!r}") from exc
    scheme = parsed.scheme.lower()
    if scheme not in {"http", "https"}:
        raise T3ConfigError(f"{field_name} must use http or https, got {parsed.scheme!r}")
    if parsed.username is not None or parsed.password is not None:
        raise T3ConfigError(f"{field_name} must not contain embedded credentials")
    if parsed.fragment:
        raise T3ConfigError(f"{field_name} must not contain a URL fragment")
    if parsed.query:
        raise T3ConfigError(f"{field_name} must not contain a query string")
    if not parsed.hostname:
        raise T3ConfigError(f"{field_name} is missing a hostname: {value!r}")
    try:
        _ = parsed.port
    except ValueError as exc:
        raise T3ConfigError(f"{field_name} has an invalid port: {value!r}") from exc
    return raw.rstrip("/")


def _require_url_segment(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise T3ConfigError(f"{name} must be a non-empty string")
    return value.strip()


def _quote_segment(value: str) -> str:
    from urllib.parse import quote

    return quote(value, safe="")


def build_t3_thread_url(
    web_url: str,
    environment_id: str,
    thread_id: str,
    *,
    primary_environment_id: str | None = None,
    primary_web_url: str | None = None,
) -> str:
    """Build a direct or peer-linked T3 web UI deep link for a thread.

    Direct: ``<web_url>/<env>/<thread>``.
    Peer-linked: ``<primary_web_url>/linked/<primary_env>/<env>/<thread>``.
    Each path segment is URL-encoded and embedded credentials are refused.
    """
    base = _validate_web_url(web_url, "web_url")
    if base is None:
        raise T3ConfigError("web_url must be a non-empty http(s) URL string")
    target_env = _require_url_segment(environment_id, "environment_id")
    thread = _require_url_segment(thread_id, "thread_id")
    if primary_environment_id is not None and primary_web_url is not None:
        primary_env = _require_url_segment(primary_environment_id, "primary_environment_id")
        primary_base = _validate_web_url(primary_web_url, "primary_web_url")
        if primary_base is None:
            raise T3ConfigError("primary_web_url must be a non-empty http(s) URL string")
        if primary_env != target_env:
            return (
                f"{primary_base}/linked/{_quote_segment(primary_env)}/"
                f"{_quote_segment(target_env)}/{_quote_segment(thread)}"
            )
    return f"{base}/{_quote_segment(target_env)}/{_quote_segment(thread)}"


def build_t3_project_url(
    web_url: str,
    environment_id: str,
    project_id: str,
    *,
    primary_environment_id: str | None = None,
    primary_web_url: str | None = None,
) -> str:
    """Build a T3 web UI URL that opens the Projects view.

    T3's SPA router has no per-environment project route (``/ENV/projects/ID``
    and ``/linked/.../projects/ID`` 404), so the real ``/projects`` route is
    returned on the primary web client when the target environment is
    peer-linked, and on ``web_url`` otherwise. ``environment_id`` and
    ``project_id`` are still validated for API hygiene.
    """
    base = _validate_web_url(web_url, "web_url")
    if base is None:
        raise T3ConfigError("web_url must be a non-empty http(s) URL string")
    target_env = _require_url_segment(environment_id, "environment_id")
    _require_url_segment(project_id, "project_id")
    primary_base: str | None = None
    if primary_web_url is not None:
        primary_base = _validate_web_url(primary_web_url, "primary_web_url")
        if primary_base is None:
            raise T3ConfigError("primary_web_url must be a non-empty http(s) URL string")
    primary_env: str | None = None
    if primary_environment_id is not None:
        primary_env = _require_url_segment(primary_environment_id, "primary_environment_id")
    if primary_env is not None and primary_base is not None and primary_env != target_env:
        return f"{primary_base}/projects"
    return f"{base}/projects"


def _parse_positive_float(value: Any, name: str, default: float) -> float:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise T3ConfigError(f"t3_provider.{name} must be a positive number, got {value!r}")
    result = float(value)
    if result <= 0:
        raise T3ConfigError(f"t3_provider.{name} must be > 0, got {result}")
    return result


def _parse_optional_positive_float(value: Any, name: str) -> float | None:
    """``None``/``0`` mean "no bound"; a positive finite number sets one; anything else is invalid."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise T3ConfigError(f"t3_provider.{name} must be a positive number, 0 or null, got {value!r}")
    result = float(value)
    if not math.isfinite(result):
        raise T3ConfigError(f"t3_provider.{name} must be finite, got {value!r}")
    if result < 0:
        raise T3ConfigError(f"t3_provider.{name} must be >= 0 or null, got {result}")
    return result or None


def _parse_positive_int(value: Any, name: str, default: int) -> int:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int):
        raise T3ConfigError(f"t3_provider.{name} must be a positive integer, got {value!r}")
    if value <= 0:
        raise T3ConfigError(f"t3_provider.{name} must be > 0, got {value}")
    return value


def _parse_instance_map(raw: Any, field_name: str) -> dict[str, str]:
    if raw is None:
        return {}
    if not isinstance(raw, Mapping):
        raise T3ConfigError(f"{field_name} must be a mapping")
    result: dict[str, str] = {}
    for key, val in raw.items():
        if not isinstance(key, str) or not PROVIDER_NAME_RE.fullmatch(key):
            raise T3ConfigError(f"Invalid provider key {key!r} in {field_name}")
        if not isinstance(val, str) or not val.strip():
            raise T3ConfigError(f"Invalid instance_id {val!r} for {key!r} in {field_name}")
        result[key] = val.strip()
    return result


@dataclass(frozen=True)
class T3HostConfig:
    """Per-host optional overrides in ``t3_provider.hosts.<alias>``."""

    alias: str
    url: str | None = None
    environment_id: str | None = None
    runtime_mode: str | None = None
    instance_map: dict[str, str] = field(default_factory=dict)
    local: bool = False
    web_url: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.local, bool):
            raise T3ConfigError(
                f"t3_provider.hosts.{self.alias}.local must be a boolean, got {self.local!r}"
            )
        normalized = _validate_web_url(self.web_url, f"t3_provider.hosts.{self.alias}.web_url")
        if normalized != self.web_url:
            object.__setattr__(self, "web_url", normalized)

    @classmethod
    def from_dict(cls, alias: str, raw: Any) -> T3HostConfig:
        if not isinstance(alias, str) or not HOST_ALIAS_RE.fullmatch(alias):
            raise T3ConfigError(f"Invalid host alias {alias!r}: must match {HOST_ALIAS_RE.pattern}")
        if raw is None:
            return cls(alias=alias)
        if isinstance(raw, str):
            return cls(alias=alias, url=raw.strip() or None)
        if not isinstance(raw, Mapping):
            raise T3ConfigError(f"t3_provider.hosts.{alias} must be a mapping or URL string")
        url = raw.get("url")
        if url is not None and (not isinstance(url, str) or not url.strip()):
            raise T3ConfigError(f"t3_provider.hosts.{alias}.url must be a non-empty string")
        env_id = raw.get("environment_id")
        if env_id is not None and (not isinstance(env_id, str) or not env_id.strip()):
            raise T3ConfigError(f"t3_provider.hosts.{alias}.environment_id must be a non-empty string")
        rt_mode = raw.get("runtime_mode")
        if rt_mode is not None and (not isinstance(rt_mode, str) or not rt_mode.strip()):
            raise T3ConfigError(f"t3_provider.hosts.{alias}.runtime_mode must be a non-empty string")
        web_url = _validate_web_url(raw.get("web_url"), f"t3_provider.hosts.{alias}.web_url")
        inst_map = _parse_instance_map(raw.get("instance_map"), f"t3_provider.hosts.{alias}.instance_map")
        if "local" not in raw:
            is_local = False
        else:
            raw_local = raw["local"]
            if not isinstance(raw_local, bool):
                raise T3ConfigError(
                    f"t3_provider.hosts.{alias}.local must be a boolean, got {raw_local!r}"
                )
            is_local = raw_local
        return cls(
            alias=alias,
            url=url.strip() if isinstance(url, str) else None,
            environment_id=env_id.strip() if isinstance(env_id, str) else None,
            runtime_mode=rt_mode.strip() if isinstance(rt_mode, str) else None,
            instance_map=inst_map,
            local=is_local,
            web_url=web_url,
        )


@dataclass(frozen=True)
class T3ProviderConfig:
    """Typed configuration for the bundled T3 Code delegated-loop provider."""

    primary_url: str = DEFAULT_PRIMARY_URL
    web_url: str | None = None
    local_host_alias: str = DEFAULT_LOCAL_HOST_ALIAS
    runtime_mode: str = DEFAULT_RUNTIME_MODE
    hidden_tag: str = DEFAULT_HIDDEN_TAG
    instance_map: dict[str, str] = field(default_factory=dict)
    hosts: dict[str, T3HostConfig] = field(default_factory=dict)
    connect_timeout_s: float = DEFAULT_CONNECT_TIMEOUT_S
    turn_timeout_s: float | None = DEFAULT_TURN_TIMEOUT_S
    reconnect_max_attempts: int = DEFAULT_RECONNECT_MAX_ATTEMPTS
    reconnect_window_s: float = DEFAULT_RECONNECT_WINDOW_S

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any] | None) -> T3ProviderConfig:
        if raw is None:
            return cls()
        if not isinstance(raw, Mapping):
            raise T3ConfigError("t3_provider configuration must be a mapping")

        # Allow passing either the top-level Hermes config dict or the t3_provider section.
        section: Mapping[str, Any]
        if "t3_provider" in raw and isinstance(raw["t3_provider"], Mapping):
            section = raw["t3_provider"]
        else:
            section = raw

        primary_url_raw = section.get("primary_url", DEFAULT_PRIMARY_URL)
        if not isinstance(primary_url_raw, str) or not primary_url_raw.strip():
            raise T3ConfigError("t3_provider.primary_url must be a non-empty string")
        primary_url = primary_url_raw.strip().rstrip("/")
        web_url = _validate_web_url(section.get("web_url"), "t3_provider.web_url")

        local_alias_raw = section.get("local_host_alias", DEFAULT_LOCAL_HOST_ALIAS)
        if not isinstance(local_alias_raw, str) or not HOST_ALIAS_RE.fullmatch(local_alias_raw):
            raise T3ConfigError(
                f"t3_provider.local_host_alias {local_alias_raw!r} must match {HOST_ALIAS_RE.pattern}"
            )

        runtime_mode_raw = section.get("runtime_mode", DEFAULT_RUNTIME_MODE)
        if not isinstance(runtime_mode_raw, str) or not runtime_mode_raw.strip():
            raise T3ConfigError("t3_provider.runtime_mode must be a non-empty string")
        runtime_mode = runtime_mode_raw.strip()

        hidden_tag_raw = section.get("hidden_tag", DEFAULT_HIDDEN_TAG)
        if not isinstance(hidden_tag_raw, str) or not _SAFE_TAG_RE.fullmatch(hidden_tag_raw):
            raise T3ConfigError(f"t3_provider.hidden_tag {hidden_tag_raw!r} is invalid")

        instance_map = _parse_instance_map(section.get("instance_map"), "t3_provider.instance_map")

        hosts_raw = section.get("hosts")
        hosts: dict[str, T3HostConfig] = {}
        if hosts_raw is not None:
            if not isinstance(hosts_raw, Mapping):
                raise T3ConfigError("t3_provider.hosts must be a mapping")
            for alias, host_cfg in hosts_raw.items():
                hosts[alias] = T3HostConfig.from_dict(alias, host_cfg)

        connect_timeout_s = _parse_positive_float(
            section.get("connect_timeout_s"), "connect_timeout_s", DEFAULT_CONNECT_TIMEOUT_S
        )
        turn_timeout_s = _parse_optional_positive_float(
            section.get("turn_timeout_s"), "turn_timeout_s"
        )
        reconnect_max_attempts = _parse_positive_int(
            section.get("reconnect_max_attempts"), "reconnect_max_attempts", DEFAULT_RECONNECT_MAX_ATTEMPTS
        )
        reconnect_window_s = _parse_positive_float(
            section.get("reconnect_window_s"), "reconnect_window_s", DEFAULT_RECONNECT_WINDOW_S
        )

        return cls(
            primary_url=primary_url,
            web_url=web_url,
            local_host_alias=local_alias_raw,
            runtime_mode=runtime_mode,
            hidden_tag=hidden_tag_raw,
            instance_map=instance_map,
            hosts=hosts,
            connect_timeout_s=connect_timeout_s,
            turn_timeout_s=turn_timeout_s,
            reconnect_max_attempts=reconnect_max_attempts,
            reconnect_window_s=reconnect_window_s,
        )

    def known_hosts(self) -> tuple[str, ...]:
        """Return all configured host aliases including ``local_host_alias``."""
        peers = sorted(k for k in self.hosts if k != self.local_host_alias)
        return (self.local_host_alias, *peers)

    def instance_map_for_host(self, host: str) -> dict[str, str]:
        """Return global ``instance_map`` merged with any per-host override."""
        merged = dict(self.instance_map)
        host_cfg = self.hosts.get(host)
        if host_cfg and host_cfg.instance_map:
            merged.update(host_cfg.instance_map)
        return merged

    def runtime_mode_for_host(self, host: str) -> str:
        """Return effective runtime mode for a host."""
        host_cfg = self.hosts.get(host)
        if host_cfg and host_cfg.runtime_mode:
            return host_cfg.runtime_mode
        return self.runtime_mode

    def url_for_host(self, host: str) -> str | None:
        """Return configured URL for ``host``, defaulting to ``primary_url`` for local host."""
        host_cfg = self.hosts.get(host)
        if host_cfg and host_cfg.url:
            return host_cfg.url.rstrip("/")
        if host == self.local_host_alias:
            return self.primary_url.rstrip("/")
        return None

    def web_url_for_host(self, host: str) -> str | None:
        """Return configured web UI base URL for ``host``, falling back to its HTTP endpoint."""
        host_cfg = self.hosts.get(host)
        if host_cfg and host_cfg.web_url:
            return host_cfg.web_url
        if host == self.local_host_alias and self.web_url:
            return self.web_url
        raw = self.url_for_host(host)
        if not raw:
            return None
        if raw.startswith("ws://"):
            raw = "http://" + raw[5:]
        elif raw.startswith("wss://"):
            raw = "https://" + raw[6:]
        try:
            return _validate_web_url(raw, f"t3_provider.hosts.{host}.web_url")
        except T3ConfigError:
            return None

    def has_explicit_web_url(self, host: str) -> bool:
        """True when ``host`` (or the local primary) configures an explicit web UI URL."""
        host_cfg = self.hosts.get(host)
        if host_cfg and host_cfg.web_url:
            return True
        return bool(host == self.local_host_alias and self.web_url)

    def is_host_local(self, host: str) -> bool:
        """Return True for ``local_host_alias`` or a host opted in via ``local: true``."""
        if not isinstance(host, str) or not host.strip():
            return False
        alias = host.strip()
        if alias == self.local_host_alias:
            return True
        host_cfg = self.hosts.get(alias)
        return bool(host_cfg is not None and host_cfg.local is True)


def load_t3_provider_config(config_dict: Mapping[str, Any] | None = None) -> T3ProviderConfig:
    """Load ``T3ProviderConfig`` from a ``t3_provider`` mapping or full Hermes config dict."""
    return T3ProviderConfig.from_dict(config_dict)


def _parse_expires_at(raw: Any) -> float:
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        return float(raw)
    if isinstance(raw, str) and raw.strip():
        text = raw.strip()
        try:
            return float(text)
        except ValueError:
            pass
        try:
            dt = datetime.fromisoformat(text)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=UTC)
            return dt.timestamp()
        except ValueError as exc:
            raise T3TokenStoreError(f"Invalid expires_at timestamp: {raw!r}") from exc
    raise T3TokenStoreError(f"Invalid expires_at timestamp: {raw!r}")


@dataclass(frozen=True)
class T3TokenRecord:
    """Persisted T3 client access token pinned to ``(environment_id, base_url)``."""

    access_token: str
    expires_at: float
    environment_id: str
    base_url: str

    def __post_init__(self) -> None:
        if not isinstance(self.access_token, str) or not self.access_token.strip():
            raise T3TokenStoreError("access_token must be a non-empty string")
        if not isinstance(self.environment_id, str) or not self.environment_id.strip():
            raise T3TokenStoreError("environment_id must be a non-empty string")
        if not isinstance(self.base_url, str) or not self.base_url.strip():
            raise T3TokenStoreError("base_url must be a non-empty string")
        if isinstance(self.expires_at, bool) or not isinstance(self.expires_at, (int, float)):
            raise T3TokenStoreError("expires_at must be a numeric epoch timestamp")

    def __repr__(self) -> str:
        return (
            f"T3TokenRecord(access_token='<redacted>', expires_at={self.expires_at!r}, "
            f"environment_id={self.environment_id!r}, base_url={self.base_url!r})"
        )

    def is_expired(self, *, now: float | None = None, leeway_s: float = 0.0) -> bool:
        current = time.time() if now is None else float(now)
        return (current + float(leeway_s)) >= float(self.expires_at)

    def to_dict(self) -> dict[str, Any]:
        return {
            "access_token": self.access_token,
            "expires_at": float(self.expires_at),
            "environment_id": self.environment_id,
            "base_url": self.base_url,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> T3TokenRecord:
        if not isinstance(data, Mapping):
            raise T3TokenStoreError("Token record JSON must be an object")
        missing = [k for k in ("access_token", "expires_at", "environment_id", "base_url") if k not in data]
        if missing:
            raise T3TokenStoreError(f"Token record missing required fields: {', '.join(missing)}")
        return cls(
            access_token=str(data["access_token"]),
            expires_at=_parse_expires_at(data["expires_at"]),
            environment_id=str(data["environment_id"]),
            base_url=str(data["base_url"]),
        )


class T3ClientTokenStore:
    """Permission-hardened client token store at ``<HERMES_HOME>/plugin-data/t3-provider/tokens/<host>.json``.

    Enforces ``0700`` directory permissions and ``0600`` file permissions on both
    read and write, rejects symlinks, validates token expiry, and validates
    ``(environment_id, base_url)`` URL pinning.
    """

    def __init__(
        self,
        tokens_dir: Path | str | None = None,
        *,
        hermes_home: Path | str | None = None,
    ) -> None:
        if tokens_dir is not None:
            self._tokens_dir = Path(tokens_dir)
        else:
            base_home = Path(hermes_home) if hermes_home is not None else _default_hermes_home()
            self._tokens_dir = base_home / "plugin-data" / "t3-provider" / "tokens"

    @property
    def tokens_dir(self) -> Path:
        return self._tokens_dir

    @staticmethod
    def _validate_host(host: str) -> str:
        if not isinstance(host, str) or not HOST_ALIAS_RE.fullmatch(host):
            raise T3TokenStoreError(
                f"Invalid token host alias {host!r}: must match {HOST_ALIAS_RE.pattern}"
            )
        return host

    def token_path(self, host: str) -> Path:
        safe_host = self._validate_host(host)
        return self._tokens_dir / f"{safe_host}.json"

    def _assert_dir_permissions(self) -> None:
        if self._tokens_dir.is_symlink():
            raise T3TokenStorePermissionError(
                f"Refusing symlinked token directory: {self._tokens_dir}"
            )
        st = os.lstat(self._tokens_dir)
        if not stat.S_ISDIR(st.st_mode):
            raise T3TokenStorePermissionError(
                f"Token directory path is not a directory: {self._tokens_dir}"
            )
        mode = stat.S_IMODE(st.st_mode)
        if mode & _DIR_PERM_MASK:
            raise T3TokenStorePermissionError(
                f"Token directory {self._tokens_dir} has insecure permissions {oct(mode)}; "
                "expected 0o700 (no group/other access)"
            )

    @staticmethod
    def _assert_file_permissions(path: Path) -> None:
        if path.is_symlink():
            raise T3TokenStorePermissionError(f"Refusing symlinked token file: {path}")
        st = os.lstat(path)
        if not stat.S_ISREG(st.st_mode):
            raise T3TokenStorePermissionError(f"Token path is not a regular file: {path}")
        mode = stat.S_IMODE(st.st_mode)
        if mode & _FILE_PERM_MASK:
            raise T3TokenStorePermissionError(
                f"Token file {path} has insecure permissions {oct(mode)}; "
                "expected 0o600 (owner read/write only)"
            )

    def _ensure_secure_dir(self) -> None:
        if self._tokens_dir.exists() or self._tokens_dir.is_symlink():
            # Refuse an existing directory with permissions wider than 0700
            # instead of silently loosening/mutating operator permissions.
            self._assert_dir_permissions()
        else:
            parent_existed = self._tokens_dir.parent.exists()
            self._tokens_dir.mkdir(parents=True, exist_ok=True)
            os.chmod(self._tokens_dir, 0o700)
            if not parent_existed and self._tokens_dir.parent.is_dir():
                os.chmod(self._tokens_dir.parent, 0o700)
            self._assert_dir_permissions()

    def save(self, host: str, record: T3TokenRecord) -> Path:
        """Atomically write a token record with 0700 directory and 0600 file permissions."""
        path = self.token_path(host)
        # Validate base_url canonicalization before persisting.
        normalize_pin_url(record.base_url)
        self._ensure_secure_dir()
        if path.is_symlink():
            raise T3TokenStorePermissionError(f"Refusing to overwrite symlinked token file: {path}")

        payload = json.dumps(record.to_dict(), indent=2, sort_keys=True).encode("utf-8") + b"\n"
        tmp_name = f".{path.name}.{secrets.token_hex(8)}.tmp"
        tmp_path = self._tokens_dir / tmp_name
        fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "wb") as fh:
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_path, path)
            os.chmod(path, 0o600)
        except Exception:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise
        self._assert_dir_permissions()
        self._assert_file_permissions(path)
        return path

    def load(
        self,
        host: str,
        *,
        expected_environment_id: str | None = None,
        expected_base_url: str | None = None,
        check_expiry: bool = True,
        leeway_s: float = 30.0,
        now: float | None = None,
    ) -> T3TokenRecord | None:
        """Load and verify a cached token record for ``host``.

        Returns ``None`` if no token file exists. Raises:
        - ``T3TokenStorePermissionError`` if directory/file permissions are wider than 0700/0600.
        - ``T3TokenPinMismatchError`` if ``environment_id`` or ``base_url`` pin does not match.
        - ``T3TokenExpiredError`` if ``check_expiry=True`` and the token has expired.
        """
        path = self.token_path(host)
        if self._tokens_dir.exists() or self._tokens_dir.is_symlink():
            self._assert_dir_permissions()
        if not path.exists() and not path.is_symlink():
            return None
        self._assert_file_permissions(path)

        try:
            raw_text = path.read_text(encoding="utf-8")
            parsed = json.loads(raw_text)
        except (OSError, json.JSONDecodeError) as exc:
            raise T3TokenStoreError(f"Failed to read token file {path}: {exc}") from exc

        record = T3TokenRecord.from_dict(parsed)

        if expected_environment_id is not None and record.environment_id != expected_environment_id:
            raise T3TokenPinMismatchError(
                f"Cached T3 token for host {host!r} belongs to environment_id "
                f"{record.environment_id!r}, expected {expected_environment_id!r}"
            )
        if expected_base_url is not None:
            cached_norm = normalize_pin_url(record.base_url)
            expected_norm = normalize_pin_url(expected_base_url)
            if cached_norm != expected_norm:
                raise T3TokenPinMismatchError(
                    f"Cached T3 token for host {host!r} (environment_id={record.environment_id!r}) "
                    f"is pinned to base_url {cached_norm!r}, refusing mismatch {expected_norm!r}"
                )

        if check_expiry and record.is_expired(now=now, leeway_s=leeway_s):
            raise T3TokenExpiredError(
                f"Cached T3 token for host {host!r} has expired; re-authenticate with `hermes t3 pair`"
            )
        return record

    def delete(self, host: str) -> bool:
        """Remove the cached token file for ``host`` if present."""
        path = self.token_path(host)
        if path.is_symlink():
            raise T3TokenStorePermissionError(f"Refusing to delete symlinked token file: {path}")
        if not path.exists():
            return False
        path.unlink()
        return True
