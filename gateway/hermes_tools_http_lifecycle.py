"""Opt-in gateway lifecycle helper for the authenticated hermes-tools Streamable HTTP server.

Disabled by default. Starts ONLY when ``hermes_tools_http.enabled: true`` AND an explicit
private/loopback literal IP (``host``) plus ``token_store_path`` are configured.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import signal
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping, Optional

from utils import is_truthy_value

logger = logging.getLogger(__name__)

_DEFAULT_PORT = 8765
_DEFAULT_START_TIMEOUT_S = 10.0
_DEFAULT_STOP_TIMEOUT_S = 10.0
_DEFAULT_BROKER = object()


@dataclass(frozen=True)
class HermesToolsHTTPConfig:
    host: str
    port: int
    token_store_path: Path
    path: str = "/mcp"
    trusted_proxy_loopback: bool = False
    limit_concurrency: int = 32
    max_concurrency_per_token: int = 4
    rate_limit_max: int = 60
    rate_limit_window_s: float = 60.0
    auth_failure_max: int = 20
    auth_failure_window_s: float = 60.0
    max_body_bytes: int = 1 * 1024 * 1024
    max_header_bytes: int = 16 * 1024
    max_response_bytes: int = 256 * 1024
    call_timeout_s: float = 60.0
    audit_log_path: Optional[Path] = None


def _positive_int(value: Any, name: str, default: int) -> int:
    if value is None:
        return default
    if isinstance(value, bool):
        raise ValueError(f"hermes_tools_http.{name} must be a positive integer")
    try:
        parsed = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"hermes_tools_http.{name} must be a positive integer") from exc
    if parsed <= 0:
        raise ValueError(f"hermes_tools_http.{name} must be > 0")
    return parsed


def _positive_float(value: Any, name: str, default: float) -> float:
    if value is None:
        return default
    if isinstance(value, bool):
        raise ValueError(f"hermes_tools_http.{name} must be a positive number")
    try:
        parsed = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"hermes_tools_http.{name} must be a positive number") from exc
    if parsed <= 0:
        raise ValueError(f"hermes_tools_http.{name} must be > 0")
    return parsed


def load_hermes_tools_http_config(
    raw_config: Optional[Mapping[str, Any]] = None,
    *,
    check_local_interface: bool = True,
) -> Optional[HermesToolsHTTPConfig]:
    """Parse ``hermes_tools_http`` config section; returns ``None`` when disabled.

    Raises ``ValueError`` if ``enabled: true`` is set without a valid explicit literal
    private/loopback ``host`` and explicit ``token_store_path``.
    """
    if raw_config is None:
        from hermes_cli.config import load_config_readonly

        raw_config = load_config_readonly()
    if not isinstance(raw_config, Mapping):
        return None
    section = raw_config.get("hermes_tools_http")
    if not isinstance(section, Mapping):
        return None
    if not is_truthy_value(section.get("enabled"), default=False):
        return None

    raw_host = section.get("host")
    if not isinstance(raw_host, str) or not raw_host.strip():
        raise ValueError(
            "hermes_tools_http.enabled is true, but hermes_tools_http.host is not configured"
        )
    raw_store = section.get("token_store_path")
    if not isinstance(raw_store, str) or not raw_store.strip():
        raise ValueError(
            "hermes_tools_http.enabled is true, but hermes_tools_http.token_store_path is not configured"
        )

    from agent.transports.hermes_tools_http import validate_bind_host

    canonical_host = validate_bind_host(raw_host, check_local_interface=check_local_interface)
    port = _positive_int(section.get("port"), "port", _DEFAULT_PORT)
    if port > 65535:
        raise ValueError("hermes_tools_http.port must be between 1 and 65535")

    path_val = str(section.get("path") or "/mcp").strip()
    if not path_val.startswith("/"):
        raise ValueError("hermes_tools_http.path must start with '/'")

    raw_audit_log = section.get("audit_log_path")
    audit_log_path: Optional[Path] = None
    if isinstance(raw_audit_log, str) and raw_audit_log.strip():
        audit_log_path = Path(raw_audit_log.strip()).expanduser()

    return HermesToolsHTTPConfig(
        host=canonical_host,
        port=port,
        token_store_path=Path(raw_store.strip()).expanduser(),
        path=path_val,
        trusted_proxy_loopback=is_truthy_value(
            section.get("trusted_proxy_loopback"), default=False
        ),
        limit_concurrency=_positive_int(section.get("limit_concurrency"), "limit_concurrency", 32),
        max_concurrency_per_token=_positive_int(
            section.get("max_concurrency_per_token"), "max_concurrency_per_token", 4
        ),
        rate_limit_max=_positive_int(section.get("rate_limit_max"), "rate_limit_max", 60),
        rate_limit_window_s=_positive_float(
            section.get("rate_limit_window_s"), "rate_limit_window_s", 60.0
        ),
        auth_failure_max=_positive_int(section.get("auth_failure_max"), "auth_failure_max", 20),
        auth_failure_window_s=_positive_float(
            section.get("auth_failure_window_s"), "auth_failure_window_s", 60.0
        ),
        max_body_bytes=_positive_int(
            section.get("max_body_bytes"), "max_body_bytes", 1 * 1024 * 1024
        ),
        max_header_bytes=_positive_int(
            section.get("max_header_bytes"), "max_header_bytes", 16 * 1024
        ),
        max_response_bytes=_positive_int(
            section.get("max_response_bytes"), "max_response_bytes", 256 * 1024
        ),
        call_timeout_s=_positive_float(section.get("call_timeout_s"), "call_timeout_s", 60.0),
        audit_log_path=audit_log_path,
    )


class HermesToolsHTTPLifecycle:
    """Manages an in-process Uvicorn task for the hermes-tools Streamable HTTP endpoint."""

    def __init__(
        self,
        config: HermesToolsHTTPConfig,
        *,
        server: Any,
        task: asyncio.Task[Any],
        token_store: Any,
        sighup_installed: bool = False,
    ) -> None:
        self.config = config
        self.server = server
        self.task = task
        self.token_store = token_store
        self._sighup_installed = sighup_installed
        self._stopped = False

    @property
    def is_running(self) -> bool:
        return not self._stopped and not self.task.done()

    async def stop(self, *, timeout_s: float = _DEFAULT_STOP_TIMEOUT_S) -> None:
        if self._stopped:
            return
        self._stopped = True
        if self._sighup_installed:
            with contextlib.suppress(RuntimeError, ValueError):
                self.token_store.uninstall_sighup_handler()
            self._sighup_installed = False
        self.server.should_exit = True
        try:
            await asyncio.wait_for(self.task, timeout=timeout_s)
        except TimeoutError:
            self.task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self.task
        except asyncio.CancelledError:
            pass
        except Exception:
            logger.debug("hermes-tools HTTP server exited with error during stop", exc_info=True)
        logger.info(
            "Stopped hermes-tools Streamable HTTP server on %s:%d",
            self.config.host,
            self.config.port,
        )


async def start_hermes_tools_http_if_enabled(
    raw_config: Optional[Mapping[str, Any]] = None,
    *,
    check_local_interface: bool = True,
    start_timeout_s: float = _DEFAULT_START_TIMEOUT_S,
    audit_logger: Optional[logging.Logger] = None,
    tool_dispatcher: Optional[Callable[[str, dict[str, Any]], Any]] = None,
    tool_defs: Optional[Mapping[str, dict[str, Any]]] = None,
    broker: Any = _DEFAULT_BROKER,
) -> Optional[HermesToolsHTTPLifecycle]:
    """Start the in-process Streamable HTTP server when explicitly enabled in config.

    Returns ``None`` immediately (without importing ``uvicorn`` or ``mcp``) when disabled.
    """
    cfg = load_hermes_tools_http_config(
        raw_config, check_local_interface=check_local_interface
    )
    if cfg is None:
        return None

    import uvicorn
    from agent.transports.hermes_tools_http import (
        _ensure_audit_logger,
        build_uvicorn_config,
        create_hermes_tools_http_app,
    )

    if broker is _DEFAULT_BROKER:
        import agent.delegated_mcp_scope as scope_broker

        broker = scope_broker

    resolved_audit_logger = _ensure_audit_logger(
        audit_logger, audit_log_path=cfg.audit_log_path
    )
    asgi_app, _mcp, store = create_hermes_tools_http_app(
        host=cfg.host,
        port=cfg.port,
        token_store=cfg.token_store_path,
        check_local_interface=check_local_interface,
        streamable_http_path=cfg.path,
        max_body_bytes=cfg.max_body_bytes,
        max_header_bytes=cfg.max_header_bytes,
        max_response_bytes=cfg.max_response_bytes,
        call_timeout_s=cfg.call_timeout_s,
        auth_failure_max=cfg.auth_failure_max,
        auth_failure_window_s=cfg.auth_failure_window_s,
        rate_limit_max=cfg.rate_limit_max,
        rate_limit_window_s=cfg.rate_limit_window_s,
        max_concurrency_per_token=cfg.max_concurrency_per_token,
        trusted_proxy_loopback=cfg.trusted_proxy_loopback,
        audit_logger=resolved_audit_logger,
        audit_log_path=cfg.audit_log_path,
        tool_dispatcher=tool_dispatcher,
        tool_defs=tool_defs,
        broker=broker,
    )

    class _EmbeddedUvicornServer(uvicorn.Server):
        # Never overwrite the host gateway's SIGINT/SIGTERM handlers.
        def install_signal_handlers(self) -> None:
            return None

    uv_config = build_uvicorn_config(
        asgi_app,
        host=cfg.host,
        port=cfg.port,
        limit_concurrency=cfg.limit_concurrency,
        max_header_bytes=cfg.max_header_bytes,
    )
    server = _EmbeddedUvicornServer(uv_config)
    loop = asyncio.get_running_loop()
    task = loop.create_task(server.serve(), name="hermes-tools-http-server")

    deadline = loop.time() + start_timeout_s
    while not getattr(server, "started", False):
        if task.done():
            exc = task.exception() if not task.cancelled() else RuntimeError("Server task cancelled")
            raise RuntimeError(f"hermes-tools HTTP server failed to start: {exc}") from exc
        if loop.time() >= deadline:
            server.should_exit = True
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
            raise TimeoutError(
                f"hermes-tools HTTP server did not become ready within {start_timeout_s:g}s"
            )
        await asyncio.sleep(0.02)

    sighup_installed = False
    if hasattr(signal, "SIGHUP") and threading.current_thread() is threading.main_thread():
        with contextlib.suppress(RuntimeError, ValueError):
            sighup_installed = store.install_sighup_handler()

    logger.info(
        "Started hermes-tools Streamable HTTP server on http://%s:%d%s",
        cfg.host,
        cfg.port,
        cfg.path,
    )
    return HermesToolsHTTPLifecycle(
        cfg,
        server=server,
        task=task,
        token_store=store,
        sighup_installed=sighup_installed,
    )


async def stop_hermes_tools_http(handle: Optional[HermesToolsHTTPLifecycle]) -> None:
    """Gracefully stop a running :class:`HermesToolsHTTPLifecycle` handle (no-op if None)."""
    if handle is not None:
        await handle.stop()


__all__ = [
    "HermesToolsHTTPConfig",
    "HermesToolsHTTPLifecycle",
    "load_hermes_tools_http_config",
    "start_hermes_tools_http_if_enabled",
    "stop_hermes_tools_http",
]
