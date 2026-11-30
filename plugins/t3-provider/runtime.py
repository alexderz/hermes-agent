"""Delegated-loop turn runtime for the T3 Code provider plugin.

Implements ``run_t3_delegated_turn`` and ``close_t3_session`` adhering to
:class:`agent.delegated_runtime.DelegatedRuntimeSpec`.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextlib
import inspect
import logging
import os
import re
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from agent.interrupt_control import register_delegated_interrupt_hooks
from agent.runtime_cwd import resolve_agent_cwd
from hermes_cli.config import load_config
from hermes_constants import get_hermes_home

try:
    from .config import (
        T3ClientTokenStore,
        T3ConfigError,
        T3ProviderConfig,
        T3TokenExpiredError,
        T3TokenPinMismatchError,
        T3TokenStoreError,
        LEASE_AWARE_INSTANCE_IDS,
        load_t3_provider_config,
    )
    from .history_seed import build_t3_initial_message
    from .model_route import T3ModelRoute, T3RouteError, parse_t3_model_route
    from .projector import T3EventProjector, T3TurnResult
    from .project_sync import is_local_t3_target, is_within_root, path_forms, resolve_hermes_project_context
    from .rpc_client import (
        T3AuthError,
        T3ConnectionError,
        T3RpcCallError,
        T3RpcClient,
        T3RpcError,
        T3TransportSecurityError,
        validate_t3_base_url,
    )
except ImportError:  # pragma: no cover - direct / standalone import
    from config import (  # type: ignore[no-redef]
        T3ClientTokenStore,
        T3ConfigError,
        T3ProviderConfig,
        T3TokenExpiredError,
        T3TokenPinMismatchError,
        T3TokenStoreError,
        LEASE_AWARE_INSTANCE_IDS,
        load_t3_provider_config,
    )
    from history_seed import build_t3_initial_message  # type: ignore[no-redef]
    from model_route import T3ModelRoute, T3RouteError, parse_t3_model_route  # type: ignore[no-redef]
    from projector import T3EventProjector, T3TurnResult  # type: ignore[no-redef]
    from project_sync import is_local_t3_target, is_within_root, path_forms, resolve_hermes_project_context  # type: ignore[no-redef]
    from rpc_client import (  # type: ignore[no-redef]
        T3AuthError,
        T3ConnectionError,
        T3RpcCallError,
        T3RpcClient,
        T3RpcError,
        T3TransportSecurityError,
        validate_t3_base_url,
    )

__all__ = [
    "LEASE_AWARE_INSTANCE_IDS",
    "T3_BINDING_KEY",
    "close_t3_session",
    "run_t3_delegated_turn",
    "strip_lease_marker",
    "t3_lease_host_id",
]

logger = logging.getLogger(__name__)

T3_BINDING_KEY = "t3_binding"
_LEADING = re.compile(r"^<!-- hermes-turn-lease:v1:([A-Za-z0-9_-]{43}) -->$")
_ANY = re.compile(r"<!-- hermes-turn-lease:v1:[A-Za-z0-9_-]{43} -->")
_PREFIX = "<!-- hermes-turn-lease:v1:"
_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{43}$")
_INTERRUPT_GRACE_TIMEOUT_S = 5.0
_CLOSE_SESSION_STOP_WAIT_S = 2.0
_THREAD_MISSING_KEYWORDS = (
    "not found",
    "notfound",
    "does not exist",
    "unknown thread",
    "thread missing",
    "deleted",
    "no such thread",
)
_STEER_SETTLED_PHRASES = (
    "already completed",
    "already settled",
    "already finished",
    "already ended",
    "already terminated",
    "already stopped",
    "already interrupted",
    "already cancelled",
    "already canceled",
    "not active",
    "not running",
    "no active run",
    "run ended",
    "run completed",
    "run finished",
    "run settled",
    "run terminated",
    "run stopped",
    "run not found",
)

_SESSION_LOCKS_GUARD = threading.Lock()
_SESSION_LOCKS: dict[str, threading.RLock] = {}


def _session_lock_key(agent: Any) -> str:
    sid = getattr(agent, "session_id", None)
    if isinstance(sid, str) and sid.strip():
        return f"session:{sid.strip()}"
    return f"agent:{id(agent)}"


def _get_session_lock(agent: Any) -> threading.RLock:
    key = _session_lock_key(agent)
    with _SESSION_LOCKS_GUARD:
        lock = _SESSION_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _SESSION_LOCKS[key] = lock
        return lock


def _normalize_cwd(raw_cwd: str) -> str:
    try:
        return os.path.realpath(os.path.abspath(raw_cwd))
    except OSError:
        return os.path.abspath(raw_cwd)


def _resolve_cwd(agent: Any) -> str:
    session_cwd = getattr(agent, "session_cwd", None)
    if isinstance(session_cwd, str) and session_cwd.strip():
        return _normalize_cwd(session_cwd.strip())
    return _normalize_cwd(str(resolve_agent_cwd()))


def _slugify_peer_label(label: str) -> str:
    return re.sub(r"[^a-z0-9-]+", "-", label.strip().lower()).strip("-")[:64]


def _select_peer_url_from_link(link: Mapping[str, Any]) -> str:
    candidates: list[str] = []
    raw_urls = link.get("urls")
    if isinstance(raw_urls, list):
        for entry in raw_urls:
            if isinstance(entry, str) and entry.strip():
                candidates.append(entry.strip())
            elif isinstance(entry, Mapping):
                val = entry.get("url") or entry.get("baseUrl") or entry.get("href")
                if isinstance(val, str) and val.strip():
                    candidates.append(val.strip())
    for key in ("baseUrl", "url"):
        val = link.get(key)
        if isinstance(val, str) and val.strip():
            candidates.append(val.strip())
    if not candidates:
        raise T3RpcError(f"Peer link {link.get('environmentId')!r} has no URLs")

    first_err: Exception | None = None
    for cand in candidates:
        try:
            return validate_t3_base_url(cand)
        except T3TransportSecurityError as exc:
            if first_err is None:
                first_err = exc
    assert first_err is not None
    raise first_err


def strip_lease_marker(text: str) -> tuple[str | None, str]:
    """Store only an exact leading lease line, then strip every other marker."""
    text = "" if text is None else (text if isinstance(text, str) else str(text))
    stored = None
    first, sep, rest = text.partition("\n")
    line = first[:-1] if first.endswith("\r") else first
    if line.startswith(_PREFIX):
        m = _LEADING.fullmatch(line)
        stored = m.group(1) if m else None
        text = rest if sep else ""
    return stored, _ANY.sub("", text)


def _with_leading_lease(body: str, token: str | None) -> str:
    if not token:
        return body
    return f"<!-- hermes-turn-lease:v1:{token} -->\n{body}"


def _messages_for_seed(messages: list[dict[str, Any]], user_message: str) -> list[dict[str, Any]]:
    """Give the seeder a stripped copy of the current user row without mutating ``messages``."""
    if not messages:
        return messages
    last = messages[-1]
    if not isinstance(last, Mapping) or last.get("role") != "user":
        return messages
    content = last.get("content")
    if content == user_message:
        return messages
    _ignored, stripped = strip_lease_marker("" if content is None else content if isinstance(content, str) else str(content))
    if stripped.strip() != user_message.strip():
        return messages
    copied = dict(last)
    copied["content"] = user_message
    return [*messages[:-1], copied]


def _tools_row(host_id: str) -> dict[str, Any] | None:
    """Read one host row through the public token-store listing. Never opens the file itself."""
    try:
        try:
            from .cli import default_tools_token_store_path
        except ImportError:
            from cli import default_tools_token_store_path  # type: ignore[no-redef]
        from agent.transports.hermes_tools_http import list_host_tokens

        path = default_tools_token_store_path({}, hermes_home=get_hermes_home())
        for row in list_host_tokens(path):
            if isinstance(row, Mapping) and row.get("host_id") == host_id:
                return dict(row)
    except Exception:
        logger.debug("T3 tools-token row is unavailable for %s", host_id, exc_info=True)
        return None
    return None


def _live_host_is_local(host_id: str) -> bool:
    """Re-read disk config. The agent route config does not satisfy this check."""
    try:
        raw = load_config()
    except Exception:
        return False
    if not isinstance(raw, Mapping):
        return False
    try:
        cfg = load_t3_provider_config(raw)
        hosts = getattr(cfg, "hosts", None) or {}
        host_cfg = hosts.get(host_id) if isinstance(hosts, Mapping) else None
        explicit_local = bool(host_cfg is not None and host_cfg.local is True)
        return bool(
            is_local_t3_target(
                host_alias=host_id,
                local_host_alias=cfg.local_host_alias,
                base_url=cfg.url_for_host(host_id),
                explicit_local=explicit_local,
            )
        )
    except Exception:
        logger.debug("T3 live locality check failed for %s", host_id, exc_info=True)
        return False


def _turn_lease_token(agent: Any, route: T3ModelRoute, turn_id: Any, is_local_target: bool) -> str | None:
    """Broker token to prepend, or None when this turn must go out unmarked."""
    if not is_local_target:
        return None
    if route.instance_id not in LEASE_AWARE_INSTANCE_IDS:
        return None
    if turn_id is None:
        return None
    lease = getattr(agent, "_delegated_mcp_lease", None)
    if lease is None:
        return None
    token = getattr(lease, "token", None)
    if not isinstance(token, str) or _TOKEN_RE.fullmatch(token) is None:
        return None
    if str(getattr(lease, "turn_id", None)) != str(turn_id):
        return None
    row = _tools_row(route.host)
    if not isinstance(row, Mapping):
        return None
    if row.get("revoked") is True:
        return None
    if row.get("local") is not True or row.get("allow_session_leases") is not True:
        return None
    if not _live_host_is_local(route.host):
        return None
    return token


def t3_lease_host_id(agent: Any) -> str:
    """Return the resolved T3 route host. Does not open a socket."""
    config = _load_runtime_config(agent)
    raw_model = str(getattr(agent, "model", "") or "").strip()
    return _resolve_route(raw_model, config).host


def _load_runtime_config(agent: Any) -> T3ProviderConfig:
    override = getattr(agent, "_t3_config", None)
    if isinstance(override, T3ProviderConfig):
        return override
    if isinstance(override, Mapping):
        return load_t3_provider_config(override)
    try:
        raw_cfg = load_config()
    except Exception:
        raw_cfg = {}
    return load_t3_provider_config(raw_cfg if isinstance(raw_cfg, Mapping) else {})


def _get_token_store(agent: Any) -> T3ClientTokenStore:
    override = getattr(agent, "_t3_token_store", None)
    if isinstance(override, T3ClientTokenStore):
        return override
    return T3ClientTokenStore(hermes_home=get_hermes_home())


def _session_model_config_getter(agent: Any) -> Callable[[str, str], Any] | None:
    persistence = getattr(agent, "_persistence", None) or getattr(agent, "persistence", None)
    sessions = getattr(persistence, "sessions", None) if persistence is not None else None
    getter = getattr(sessions, "get_model_config_value", None)
    if callable(getter):
        return getter
    db = getattr(agent, "_session_db", None)
    getter = getattr(db, "get_session_model_config_value", None)
    return getter if callable(getter) else None


def _session_model_config_patcher(agent: Any) -> Callable[[str, dict[str, Any]], Any] | None:
    persistence = getattr(agent, "_persistence", None) or getattr(agent, "persistence", None)
    sessions = getattr(persistence, "sessions", None) if persistence is not None else None
    patcher = getattr(sessions, "patch_model_config", None)
    if callable(patcher):
        return patcher
    db = getattr(agent, "_session_db", None)
    patcher = getattr(db, "patch_session_model_config", None)
    return patcher if callable(patcher) else None


def _load_t3_binding(agent: Any) -> dict[str, Any] | None:
    session_id = getattr(agent, "session_id", None)
    getter = _session_model_config_getter(agent)
    if getter is not None and isinstance(session_id, str) and session_id:
        try:
            value = getter(session_id, T3_BINDING_KEY)
            if isinstance(value, Mapping):
                return dict(value)
            if value is None:
                return None
        except Exception:
            logger.debug("Failed to read %s from session model_config", T3_BINDING_KEY, exc_info=True)
    cached = getattr(agent, "_t3_binding", None)
    return dict(cached) if isinstance(cached, Mapping) else None


def _store_t3_binding(agent: Any, binding: dict[str, Any] | None) -> None:
    agent._t3_binding = dict(binding) if isinstance(binding, Mapping) else None
    session_id = getattr(agent, "session_id", None)
    patcher = _session_model_config_patcher(agent)
    if patcher is not None and isinstance(session_id, str) and session_id:
        try:
            patcher(session_id, {T3_BINDING_KEY: binding})
        except Exception:
            logger.warning("Failed to persist %s on session %s", T3_BINDING_KEY, session_id, exc_info=True)


def _emit_status_notice(agent: Any, message: str) -> None:
    for attr in ("_emit_diagnostic_status", "_emit_warning"):
        fn = getattr(agent, attr, None)
        if callable(fn):
            with contextlib.suppress(Exception):
                fn(message)
                return
    status_cb = getattr(agent, "status_callback", None)
    if callable(status_cb):
        with contextlib.suppress(Exception):
            status_cb("t3_notice", {"message": message})


def _consume_user_interrupt(agent: Any, active: bool = True) -> tuple[bool, Any]:
    interrupted = bool(active and getattr(agent, "_interrupt_requested", False))
    message = getattr(agent, "_interrupt_message", None) if interrupted else None
    if interrupted:
        clear_fn = getattr(agent, "clear_interrupt", None)
        if callable(clear_fn):
            with contextlib.suppress(Exception):
                clear_fn()
        else:
            agent._interrupt_requested = False
            agent._interrupt_message = None
    return interrupted, message


def _resolve_route(raw_model: str, config: T3ProviderConfig) -> T3ModelRoute:
    try:
        route = parse_t3_model_route(
            raw_model,
            local_host_alias=config.local_host_alias,
            known_hosts=config.known_hosts(),
            instance_map=config.instance_map,
        )
    except T3RouteError as exc:
        if "Unknown T3 host" not in str(exc):
            raise
        # Allow dynamically discovered peer aliases (resolved against peerLinks.list).
        route = parse_t3_model_route(
            raw_model,
            local_host_alias=config.local_host_alias,
            known_hosts=(),
            instance_map=config.instance_map,
        )
    host_imap = config.instance_map_for_host(route.host)
    if host_imap != config.instance_map:
        route = parse_t3_model_route(
            raw_model,
            local_host_alias=config.local_host_alias,
            known_hosts=(*config.known_hosts(), route.host),
            instance_map=host_imap,
        )
    return route


def _is_thread_missing_error(exc: T3RpcCallError) -> bool:
    tag = (exc.error_tag or "").lower()
    if any(k in tag for k in ("notfound", "not_found", "missing", "unknownthread")):
        return True
    text = str(exc).lower()
    return any(k in text for k in _THREAD_MISSING_KEYWORDS)


def _is_steer_settled_error(exc: T3RpcCallError, projector: T3EventProjector) -> bool:
    if projector.is_terminal:
        return True
    haystack = f"{exc.error_tag or ''} {exc}".lower()
    return any(phrase in haystack for phrase in _STEER_SETTLED_PHRASES)


def _cwd_within_paths(cwd: str, allowed_roots: Sequence[str]) -> bool:
    cwd_forms = path_forms(cwd)
    if not cwd_forms:
        return False
    for root in allowed_roots:
        if not isinstance(root, str) or not root.strip():
            continue
        for root_form in path_forms(root):
            for cwd_form in cwd_forms:
                if is_within_root(cwd_form, root_form):
                    return True
    return False


def _binding_matches(
    binding: Mapping[str, Any],
    *,
    route: T3ModelRoute,
    environment_id: str,
    project_id: str,
    cwd: str,
    project_match_paths: Sequence[str] = (),
) -> bool:
    thread_id = binding.get("thread_id")
    if not isinstance(thread_id, str) or not thread_id.strip():
        return False
    if binding.get("host") != route.host:
        return False
    if binding.get("environment_id") != environment_id:
        return False
    if binding.get("project_id") != project_id:
        return False
    if binding.get("instance_id") != route.instance_id:
        return False
    if binding.get("model") != route.model:
        return False
    stored_cwd = binding.get("cwd")
    if isinstance(stored_cwd, str) and stored_cwd.strip():
        if project_match_paths:
            if _normalize_cwd(stored_cwd) != cwd and not _cwd_within_paths(stored_cwd, project_match_paths):
                return False
        elif _normalize_cwd(stored_cwd) != cwd:
            return False
    return True


def _extract_prior_run_ids(projection: Mapping[str, Any]) -> list[str]:
    runs = projection.get("runs")
    if not isinstance(runs, list):
        return []
    out: list[str] = []
    for r in runs:
        if isinstance(r, Mapping):
            rid = r.get("id")
            if isinstance(rid, str) and rid:
                out.append(rid)
    return out


@dataclass
class _TurnControl:
    """Thread-safe control bridge for interrupt and mid-turn steer hooks."""

    loop: asyncio.AbstractEventLoop
    client: Any
    projector_ref: list[T3EventProjector | None] = field(default_factory=lambda: [None])
    lock: threading.Lock = field(default_factory=threading.Lock)
    thread_id: str | None = None
    interrupt_requested: bool = False
    interrupt_sent: bool = False
    interrupt_sent_at: float | None = None
    receive_loop_exited: bool = False
    pending_steers: list[str] = field(default_factory=list)
    wake_event: asyncio.Event = field(default_factory=asyncio.Event)
    background_tasks: set[asyncio.Task[Any]] = field(default_factory=set)
    _stop_task: asyncio.Task[Any] | None = None

    def _spawn(self, coro: Any) -> asyncio.Task[Any]:
        task = self.loop.create_task(coro)
        self.background_tasks.add(task)
        task.add_done_callback(self.background_tasks.discard)
        return task

    def mark_receive_loop_exited(self) -> None:
        with self.lock:
            self.receive_loop_exited = True
            self.pending_steers.clear()

    def set_thread_id(self, thread_id: str) -> None:
        steers_to_flush: list[str] = []
        should_stop = False
        with self.lock:
            self.thread_id = thread_id
            if self.interrupt_requested:
                self.pending_steers.clear()
                if not self.interrupt_sent:
                    self.interrupt_sent = True
                    self.interrupt_sent_at = time.monotonic()
                    should_stop = True
            elif self.receive_loop_exited:
                self.pending_steers.clear()
            elif self.pending_steers:
                steers_to_flush = list(self.pending_steers)
                self.pending_steers.clear()
        if should_stop:
            self._stop_task = self._spawn(self._send_stop(thread_id))
        for text in steers_to_flush:
            self._spawn(self._send_steer(thread_id, text))

    def request_interrupt(self) -> None:
        thread_to_stop: str | None = None
        with self.lock:
            self.interrupt_requested = True
            self.pending_steers.clear()
            if self.thread_id is not None and not self.interrupt_sent:
                self.interrupt_sent = True
                self.interrupt_sent_at = time.monotonic()
                thread_to_stop = self.thread_id
        if not self.loop.is_closed():
            def _notify() -> None:
                self.wake_event.set()
                if thread_to_stop is not None:
                    self._stop_task = self._spawn(self._send_stop(thread_to_stop))

            with contextlib.suppress(RuntimeError):
                self.loop.call_soon_threadsafe(_notify)

    async def stop_from_close(self) -> None:
        """Request interrupt, wake the turn loop, and await stop on the owning loop."""
        thread_to_stop: str | None = None
        with self.lock:
            self.interrupt_requested = True
            self.pending_steers.clear()
            if self.thread_id is not None and not self.interrupt_sent:
                self.interrupt_sent = True
                self.interrupt_sent_at = time.monotonic()
                thread_to_stop = self.thread_id
        self.wake_event.set()
        if thread_to_stop is not None:
            self._stop_task = self._spawn(self._send_stop(thread_to_stop))
        stop_task = self._stop_task
        if stop_task is not None and not stop_task.done():
            with contextlib.suppress(Exception):
                await stop_task

    def request_steer(self, text: str) -> bool:
        cleaned = str(text or "").strip()
        if not cleaned:
            return False
        thread_to_steer: str | None = None
        with self.lock:
            if self.interrupt_requested or self.receive_loop_exited:
                # Drop steer once an interrupt has been requested or the turn stream has ended.
                return False
            if self.thread_id is None:
                self.pending_steers.append(cleaned)
                return True
            thread_to_steer = self.thread_id
        if self.loop.is_closed():
            return False
        try:
            self.loop.call_soon_threadsafe(
                lambda: self._spawn(self._send_steer(thread_to_steer, cleaned))
            )
            return True
        except RuntimeError:
            return False

    async def _send_stop(self, thread_id: str) -> None:
        try:
            await self.client.stop_thread(thread_id, reason="hermes_interrupt")
        except Exception:
            logger.debug("T3 thread.stop failed for %s", thread_id, exc_info=True)
        finally:
            self.wake_event.set()

    async def _send_steer(self, thread_id: str, text: str) -> None:
        _ignored, text = strip_lease_marker(text)
        with self.lock:
            if self.interrupt_requested or self.receive_loop_exited:
                return
        projector = self.projector_ref[0]
        target_run_id = projector.active_run_id if projector is not None else None
        if target_run_id and projector is not None and not projector.is_terminal:
            try:
                await self.client.dispatch_message(thread_id, text, target_run_id=target_run_id)
                return
            except T3RpcCallError as exc:
                if not _is_steer_settled_error(exc, projector):
                    logger.warning("T3 mid-turn steer rejected for thread %s: %s", thread_id, exc)
                    return
                # Target run already settled — fall back to start_immediately unless interrupted/exited.
                with self.lock:
                    if self.interrupt_requested or self.receive_loop_exited:
                        return
            except Exception:
                logger.debug("T3 steer_active dispatch failed for %s", thread_id, exc_info=True)
                return

        with self.lock:
            if self.interrupt_requested or self.receive_loop_exited:
                return
            # Never overwrite projector.run_status after the main receive loop has exited.
            if projector is not None and projector.is_terminal and projector.active_run_id:
                projector._ignore_run_ids.add(projector.active_run_id)
                projector.run_status = None
        try:
            await self.client.dispatch_message(thread_id, text, target_run_id=None)
        except Exception:
            logger.warning("T3 fallback start_immediately steer failed for thread %s", thread_id, exc_info=True)

    async def drain_tasks(self) -> None:
        if not self.background_tasks:
            return
        pending = list(self.background_tasks)
        with contextlib.suppress(Exception):
            await asyncio.wait_for(asyncio.gather(*pending, return_exceptions=True), timeout=2.0)


async def _best_effort_stop_thread(client: Any, thread_id: str, *, reason: str) -> None:
    """Send best-effort thread.stop on timeout/stream error without masking the original error."""
    try:
        await asyncio.wait_for(
            client.stop_thread(thread_id, reason=reason),
            timeout=_INTERRUPT_GRACE_TIMEOUT_S,
        )
    except Exception:
        logger.warning(
            "Best-effort T3 thread.stop failed for %s (reason=%s)",
            thread_id,
            reason,
            exc_info=True,
        )


def _make_projector(
    agent: Any,
    *,
    initial_sequence: int = 0,
    ignore_run_ids: list[str] | tuple[str, ...] = (),
) -> T3EventProjector:
    stream_cb = (
        getattr(agent, "_fire_stream_delta", None)
        or getattr(agent, "stream_delta_callback", None)
        or getattr(agent, "stream_callback", None)
    )
    return T3EventProjector(
        stream_callback=stream_cb if callable(stream_cb) else None,
        reasoning_callback=getattr(agent, "reasoning_callback", None),
        tool_progress_callback=getattr(agent, "tool_progress_callback", None),
        tool_start_callback=getattr(agent, "tool_start_callback", None),
        tool_complete_callback=getattr(agent, "tool_complete_callback", None),
        status_callback=getattr(agent, "status_callback", None),
        warning_callback=getattr(agent, "_emit_warning", None),
        initial_sequence=initial_sequence,
        ignore_run_ids=ignore_run_ids,
    )


def _build_client_instance(
    client_factory: Callable[..., Any],
    base_url: str,
    access_token: str,
    config: T3ProviderConfig,
    token_store: T3ClientTokenStore,
) -> Any:
    return client_factory(
        base_url,
        access_token=access_token,
        connect_timeout_s=config.connect_timeout_s,
        reconnect_max_attempts=config.reconnect_max_attempts,
        reconnect_window_s=config.reconnect_window_s,
        token_store=token_store,
    )


async def _open_target_client(
    route: T3ModelRoute,
    config: T3ProviderConfig,
    token_store: T3ClientTokenStore,
    client_factory: Callable[..., Any],
) -> tuple[Any, str, str]:
    """Open and connect a ``T3RpcClient`` to the local primary or remote peer host.

    Returns ``(client, environment_id, base_url)``.
    """
    local_alias = config.local_host_alias
    primary_url = validate_t3_base_url(config.url_for_host(local_alias) or config.primary_url)

    try:
        primary_record = token_store.load(
            local_alias,
            expected_base_url=primary_url,
            check_expiry=True,
        )
    except (T3TokenExpiredError, T3TokenPinMismatchError) as exc:
        raise T3AuthError(f"{exc}. Re-authenticate with `hermes t3 pair`.") from exc

    if primary_record is None:
        raise T3AuthError(
            f"No paired T3 client token found for host {local_alias!r} ({primary_url}). "
            "Run `hermes t3 pair` to pair this Hermes profile with T3."
        )

    if route.host == local_alias:
        client = _build_client_instance(client_factory, primary_url, primary_record.access_token, config, token_store)
        await client.connect()
        return client, primary_record.environment_id, primary_url

    # Remote peer execution: discover peer link via primary T3 and bootstrap direct peer token.
    primary_client = _build_client_instance(
        client_factory, primary_url, primary_record.access_token, config, token_store
    )
    try:
        await primary_client.connect()
        links = await primary_client.peer_links_list()
        host_cfg = config.hosts.get(route.host)
        matched = None
        if host_cfg and host_cfg.environment_id:
            matched = next((lnk for lnk in links if lnk.get("environmentId") == host_cfg.environment_id), None)
        if matched is None:
            for lnk in links:
                env_id = str(lnk.get("environmentId") or "").strip()
                label = str(lnk.get("label") or "").strip()
                if env_id == route.host or (label and _slugify_peer_label(label) == route.host):
                    matched = lnk
                    break
        if matched is None:
            raise T3RpcError(
                f"T3 peer host {route.host!r} not found in primary peerLinks.list; "
                "check `hermes t3 status` or configure t3_provider.hosts."
            )
        peer_env_id = str(matched.get("environmentId") or "").strip()
        if not peer_env_id:
            raise T3RpcError(f"Peer link for host {route.host!r} is missing environmentId")

        peer_url = (
            validate_t3_base_url(host_cfg.url)
            if (host_cfg and host_cfg.url)
            else _select_peer_url_from_link(matched)
        )
        peer_record = await primary_client.peer_links_pair_client(
            peer_env_id,
            peer_base_url=peer_url,
            host_alias=route.host,
            token_store=token_store,
        )
    finally:
        with contextlib.suppress(Exception):
            await primary_client.close()

    peer_client = _build_client_instance(
        client_factory, peer_record.base_url, peer_record.access_token, config, token_store
    )
    await peer_client.connect()
    return peer_client, peer_record.environment_id, peer_record.base_url


async def _ensure_turn_project(
    client: Any,
    cwd: str,
    project_ctx: Any,
    *,
    is_local: bool = False,
) -> str:
    """Call ``ensure_project``, passing multi-directory kwargs when the client accepts them.

    Stub clients in tests sometimes take only ``workspace_root``. A local Hermes
    project supplies its primary root and tracked folders; a missing project or
    a remote host keeps ``cwd`` as the workspace root while explicitly forwarding
    ``resolve_symlinks=is_local`` to clients that declare it.
    """
    fn = client.ensure_project
    try:
        signature = inspect.signature(fn)
    except (TypeError, ValueError):
        signature = None

    explicit_params: set[str] = set()
    has_var_kw = False
    if signature is not None:
        has_var_kw = any(
            param.kind == inspect.Parameter.VAR_KEYWORD
            for param in signature.parameters.values()
        )
        explicit_params = {
            param.name
            for param in signature.parameters.values()
            if param.kind
            in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)
        }

    if project_ctx is None:
        if "resolve_symlinks" in explicit_params:
            return await fn(cwd, resolve_symlinks=is_local)
        return await fn(cwd)

    kwargs: dict[str, Any] = {
        "title": project_ctx.name,
        "tracked_folders": project_ctx.tracked_folders,
        "match_paths": project_ctx.match_paths,
    }
    if "resolve_symlinks" in explicit_params:
        kwargs["resolve_symlinks"] = is_local
    if signature is None or has_var_kw:
        return await fn(project_ctx.workspace_root, **kwargs)
    filtered = {key: value for key, value in kwargs.items() if key in explicit_params}
    return await fn(project_ctx.workspace_root, **filtered)


async def _run_turn_async(
    agent: Any,
    *,
    user_message: str,
    original_user_message: Any,
    messages: list[dict[str, Any]],
    effective_task_id: str,
    should_review_memory: bool,
    turn_id: Any,
) -> dict[str, Any]:
    del original_user_message, effective_task_id, should_review_memory
    loop = asyncio.get_running_loop()
    config = _load_runtime_config(agent)
    token_store = _get_token_store(agent)
    client_factory = getattr(agent, "_t3_client_factory", None) or T3RpcClient
    raw_model = str(getattr(agent, "model", "") or "").strip()
    route = _resolve_route(raw_model, config)
    cwd = _resolve_cwd(agent)
    managed_tag = getattr(config, "managed_tag", None) or config.hidden_tag

    client: Any = None
    ctrl: _TurnControl | None = None
    dispose_hooks: Callable[[], None] | None = None
    pump_task: asyncio.Task[None] | None = None

    try:
        client, environment_id, _base_url = await _open_target_client(
            route, config, token_store, client_factory
        )
        agent._t3_client = client

        # Local targets (primary local host or a sibling configured with local: true)
        # reuse the Hermes project (every tracked directory). Remote peers (even over
        # a loopback forward) must not see this profile's projects.db or folder list.
        host_cfg = config.hosts.get(route.host)
        is_local_target = is_local_t3_target(
            host_alias=route.host,
            local_host_alias=config.local_host_alias,
            base_url=_base_url,
            explicit_local=bool(host_cfg is not None and host_cfg.local is True),
        )
        project_ctx = (
            resolve_hermes_project_context(cwd, hermes_home=get_hermes_home())
            if is_local_target
            else None
        )
        _ignored_marker, user_message = strip_lease_marker(user_message)
        lease_token = _turn_lease_token(agent, route, turn_id, is_local_target)

        ctrl = _TurnControl(loop=loop, client=client)
        agent._t3_active_control = ctrl
        if getattr(agent, "_interrupt_requested", False):
            ctrl.interrupt_requested = True

        dispose_hooks = register_delegated_interrupt_hooks(
            agent,
            request_interrupt=ctrl.request_interrupt,
            request_steer=ctrl.request_steer,
        )

        if ctrl.interrupt_requested:
            _consume_user_interrupt(agent, active=True)
            return {
                "final_response": "",
                "messages": messages,
                "completed": False,
                "partial": True,
                "interrupted": True,
                "api_calls": 0,
                "error": None,
                "exit_reason": "interrupted",
            }

        project_id = await _ensure_turn_project(client, cwd, project_ctx, is_local=is_local_target)
        stored_binding = _load_t3_binding(agent)

        resuming = False
        bound_thread_id: str | None = None
        initial_sequence = 0
        prior_run_ids: list[str] = []

        if stored_binding is not None:
            if _binding_matches(
                stored_binding,
                route=route,
                environment_id=environment_id,
                project_id=project_id,
                cwd=cwd,
                project_match_paths=project_ctx.match_paths if project_ctx is not None else (),
            ):
                candidate_tid = str(stored_binding["thread_id"])
                try:
                    prior_proj = await client.get_thread_projection(candidate_tid)
                    prior_run_ids = _extract_prior_run_ids(prior_proj)
                    initial_sequence = int(stored_binding.get("last_sequence") or 0)
                    bound_thread_id = candidate_tid
                    resuming = True
                except T3RpcCallError as exc:
                    if not _is_thread_missing_error(exc):
                        raise
                    logger.warning(
                        "Bound T3 thread %s missing on host %s; clearing binding and launching fresh thread",
                        candidate_tid,
                        route.host,
                    )
                    _store_t3_binding(agent, None)
                    _emit_status_notice(
                        agent,
                        "Previous T3 thread was not found on the server; starting a fresh T3 thread.",
                    )
            else:
                logger.info(
                    "Stored T3 binding no longer matches route/workspace; clearing stale binding"
                )
                _store_t3_binding(agent, None)
                _emit_status_notice(
                    agent,
                    "T3 thread binding changed (host/workspace/model); starting a fresh T3 thread.",
                )

        item_queue: asyncio.Queue[tuple[str, Any]] = asyncio.Queue()

        async def _pump_stream(stream_gen: Any) -> None:
            try:
                async for item in stream_gen:
                    await item_queue.put(("item", item))
                await item_queue.put(("eof", None))
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                await item_queue.put(("error", exc))
            finally:
                aclose: Any = getattr(stream_gen, "aclose", None)
                if callable(aclose):
                    with contextlib.suppress(Exception):
                        await aclose()

        thread_id: str = ""
        projector: T3EventProjector | None = None

        def _persist_binding(tid: str, last_seq: int) -> None:
            _store_t3_binding(
                agent,
                {
                    "host": route.host,
                    "environment_id": environment_id,
                    "project_id": project_id,
                    "thread_id": tid,
                    "instance_id": route.instance_id,
                    "model": route.model,
                    "cwd": cwd,
                    "last_sequence": int(last_seq),
                },
            )

        if resuming and bound_thread_id is not None:
            projector = _make_projector(
                agent,
                initial_sequence=initial_sequence,
                ignore_run_ids=prior_run_ids,
            )
            ctrl.projector_ref[0] = projector
            stream = client.subscribe_thread(bound_thread_id)
            pump_task = asyncio.create_task(_pump_stream(stream))
            # Yield once so subscribeThread sends its Request frame before message.dispatch.
            await asyncio.sleep(0)
            try:
                await client.dispatch_message(
                    bound_thread_id, _with_leading_lease(user_message, lease_token)
                )
                thread_id = bound_thread_id
                ctrl.set_thread_id(thread_id)
            except T3RpcCallError as exc:
                if not _is_thread_missing_error(exc):
                    raise
                pump_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await pump_task
                pump_task = None
                while not item_queue.empty():
                    with contextlib.suppress(asyncio.QueueEmpty):
                        item_queue.get_nowait()
                _store_t3_binding(agent, None)
                _emit_status_notice(
                    agent,
                    "Previous T3 thread was not found on dispatch; starting a fresh T3 thread.",
                )
                resuming = False

        if not resuming:
            if ctrl.interrupt_requested:
                _consume_user_interrupt(agent, active=True)
                return {
                    "final_response": "",
                    "messages": messages,
                    "completed": False,
                    "partial": True,
                    "interrupted": True,
                    "api_calls": 0,
                    "error": None,
                    "exit_reason": "interrupted",
                }
            projector = _make_projector(agent, initial_sequence=0)
            ctrl.projector_ref[0] = projector
            # Seed prior Hermes turns only when launching a fresh T3 thread.
            # ``messages`` stays the real transcript; follow-up turns send the
            # raw user message through ``dispatch_message``.
            launch_text = build_t3_initial_message(
                user_message,
                _messages_for_seed(messages, user_message),
                session_id=getattr(agent, "session_id", None),
                cwd=cwd,
                project_name=project_ctx.name if project_ctx else None,
                project_folders=project_ctx.match_paths if project_ctx else (),
            )
            _ignored_history, launch_text = strip_lease_marker(launch_text)
            launch_text = _with_leading_lease(launch_text, lease_token)
            launched = await client.launch_thread(
                project_id=project_id,
                instance_id=route.instance_id,
                model=route.model,
                text=launch_text,
                runtime_mode=config.runtime_mode_for_host(route.host),
                interaction_mode="default",
                workspace_strategy={"type": "root"},
            )
            thread_id = str(launched.get("threadId") or "").strip()
            if not thread_id:
                raise T3RpcError("orchestration.launchThread response missing threadId")

            # Ordered sequence: launchThread -> subscribeThread -> thread.tag.set.
            stream = client.subscribe_thread(thread_id)
            pump_task = asyncio.create_task(_pump_stream(stream))
            await asyncio.sleep(0)

            try:
                await client.tag_thread(thread_id, managed_tag)
            except T3AuthError:
                raise
            except Exception as exc:
                logger.warning(
                    "Failed to apply managed tag %r to T3 thread %s: %s",
                    managed_tag,
                    thread_id,
                    exc,
                )

            # Persist t3_binding as soon as thread_id is known so a subsequent turn can
            # resume or ignore an unfinished run via prior_run_ids.
            _persist_binding(thread_id, projector.last_sequence)

            # Publish thread_id to interrupt/steer controller (flushes any buffered pre-run interrupt).
            ctrl.set_thread_id(thread_id)

        assert projector is not None and thread_id

        # Stream events until terminal run state, interrupt grace expiry, or (only when configured) the
        # turn deadline. An unset ``turn_timeout_s`` means no wall-clock bound: a long delegated build
        # waits as long as it needs to, and only an interrupt still gets the grace window.
        turn_deadline = (
            None if config.turn_timeout_s is None else time.monotonic() + config.turn_timeout_s
        )
        stream_error: Exception | None = None

        while not projector.is_terminal:
            now = time.monotonic()
            remaining = None if turn_deadline is None else turn_deadline - now
            if ctrl.interrupt_requested and ctrl.interrupt_sent_at is not None:
                grace_remaining = (ctrl.interrupt_sent_at + _INTERRUPT_GRACE_TIMEOUT_S) - now
                remaining = grace_remaining if remaining is None else min(remaining, grace_remaining)
            if remaining is not None and remaining <= 0:
                # Interrupt grace expired — end the turn cleanly. A None bound is not a deadline either:
                # formatting it (``f"{None:.1f}s"``) would raise TypeError inside the timeout path.
                if ctrl.interrupt_requested or config.turn_timeout_s is None:
                    break
                ctrl.mark_receive_loop_exited()
                _persist_binding(thread_id, projector.last_sequence)
                await _best_effort_stop_thread(client, thread_id, reason="hermes_turn_timeout")
                raise T3ConnectionError(
                    f"T3 turn timed out after {config.turn_timeout_s:.1f}s (thread={thread_id})"
                )

            get_task = asyncio.create_task(item_queue.get())
            wake_task = asyncio.create_task(ctrl.wake_event.wait())
            done, pending = await asyncio.wait(
                {get_task, wake_task},
                timeout=remaining,
                return_when=asyncio.FIRST_COMPLETED,
            )
            for p in pending:
                p.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await p

            if not done:
                # The wait ended because a wake/interrupt fired or the grace window closed, or no
                # wall-clock bound is configured: never raise, and never format a None bound.
                if ctrl.interrupt_requested or config.turn_timeout_s is None:
                    break
                ctrl.mark_receive_loop_exited()
                _persist_binding(thread_id, projector.last_sequence)
                await _best_effort_stop_thread(client, thread_id, reason="hermes_turn_timeout")
                raise T3ConnectionError(
                    f"T3 turn timed out after {config.turn_timeout_s:.1f}s (thread={thread_id})"
                )

            if wake_task in done:
                ctrl.wake_event.clear()
                if get_task not in done:
                    continue

            kind, payload = get_task.result()
            if kind == "item":
                projector.feed(payload)
                touch_fn = getattr(agent, "_touch_activity", None)
                if callable(touch_fn):
                    with contextlib.suppress(Exception):
                        touch_fn("t3:event")
            elif kind == "eof":
                break
            elif kind == "error":
                stream_error = payload
                break

        ctrl.mark_receive_loop_exited()

        if pump_task is not None:
            pump_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await pump_task
            pump_task = None

        await ctrl.drain_tasks()

        if stream_error is not None and not ctrl.interrupt_requested:
            _persist_binding(thread_id, projector.last_sequence)
            await _best_effort_stop_thread(client, thread_id, reason="hermes_stream_error")
            raise stream_error

        # Authoritative reconciliation via orchestration.getThreadProjection.
        final_projection: Mapping[str, Any] | None = None
        try:
            final_projection = await client.get_thread_projection(thread_id)
        except T3AuthError:
            raise
        except Exception:
            logger.debug(
                "T3 getThreadProjection reconciliation skipped for %s", thread_id, exc_info=True
            )

        turn_result: T3TurnResult = projector.finalize_turn(
            final_projection,
            base_messages=messages,
        )

        interrupted = bool(turn_result.interrupted or ctrl.interrupt_requested)
        completed = False if interrupted else turn_result.completed
        exit_reason = "interrupted" if interrupted else turn_result.exit_reason
        error = turn_result.error

        _user_interrupted, interrupt_message = _consume_user_interrupt(agent, active=interrupted)

        # Splice projected messages in place so callers sharing ``messages`` see updates.
        messages[:] = turn_result.messages
        agent_persisted = False
        if getattr(agent, "_session_db", None) is not None:
            flush_fn = getattr(agent, "_flush_messages_to_session_db", None)
            if callable(flush_fn):
                with contextlib.suppress(Exception):
                    agent_persisted = bool(flush_fn(messages))

        # Persist updated t3_binding for next turn resume.
        _persist_binding(thread_id, int(turn_result.last_sequence))

        result: dict[str, Any] = {
            "final_response": turn_result.final_response,
            "messages": messages,
            "completed": completed,
            "partial": not completed,
            "interrupted": interrupted,
            "api_calls": 1,
            "error": error,
            "exit_reason": exit_reason,
            "t3_thread_id": thread_id,
            "t3_run_id": turn_result.run_id,
        }
        if interrupt_message:
            result["interrupt_message"] = interrupt_message
        if agent_persisted:
            result["agent_persisted"] = True
        return result

    finally:
        if pump_task is not None:
            pump_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await pump_task
        if dispose_hooks is not None:
            with contextlib.suppress(Exception):
                dispose_hooks()
        if getattr(agent, "_t3_active_control", None) is ctrl:
            agent._t3_active_control = None
        if client is not None:
            if getattr(agent, "_t3_client", None) is client:
                agent._t3_client = None
            with contextlib.suppress(Exception):
                await client.close()


def _run_coro_sync(coro: Any) -> Any:
    """Run an async coroutine from synchronous code whether or not a loop is running."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)

    with concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix="t3-runtime") as pool:
        return pool.submit(asyncio.run, coro).result()


def _error_turn_result(
    agent: Any,
    messages: list[dict[str, Any]],
    *,
    error: str,
    final_response: str,
    exit_reason: str,
    api_calls: int = 0,
) -> dict[str, Any]:
    user_interrupted, interrupt_message = _consume_user_interrupt(agent, active=False)
    res: dict[str, Any] = {
        "final_response": final_response,
        "messages": messages,
        "completed": False,
        "partial": True,
        "interrupted": user_interrupted,
        "api_calls": api_calls,
        "error": error,
        "exit_reason": exit_reason,
    }
    if interrupt_message:
        res["interrupt_message"] = interrupt_message
    return res


def run_t3_delegated_turn(
    agent: Any,
    *,
    user_message: str,
    original_user_message: Any,
    messages: list[dict[str, Any]],
    effective_task_id: str,
    should_review_memory: bool = False,
    turn_id: Any = None,
) -> dict[str, Any]:
    """Execute one full Hermes conversation turn via T3 Code (``api_mode='t3_delegated'``)."""
    if getattr(agent, "compression_checkpoint_required", False) is True:
        raise RuntimeError(
            "t3_delegated owns the authoritative thread and does not support "
            "compression.checkpoint_required"
        )

    lock = _get_session_lock(agent)
    with lock:
        try:
            return _run_coro_sync(
                _run_turn_async(
                    agent,
                    user_message=user_message,
                    original_user_message=original_user_message,
                    messages=messages,
                    effective_task_id=effective_task_id,
                    should_review_memory=should_review_memory,
                    turn_id=turn_id,
                )
            )
        except T3AuthError as exc:
            logger.warning("T3 delegated turn auth failure: %s", exc)
            return _error_turn_result(
                agent,
                messages,
                error=str(exc),
                final_response=f"T3 authentication error: {exc}",
                exit_reason="auth_error",
            )
        except (T3RouteError, T3ConfigError, T3TransportSecurityError, T3TokenStoreError) as exc:
            logger.warning("T3 delegated turn configuration/transport error: %s", exc)
            return _error_turn_result(
                agent,
                messages,
                error=str(exc),
                final_response=f"T3 configuration error: {exc}",
                exit_reason="config_error",
            )
        except (T3ConnectionError, T3RpcCallError, T3RpcError) as exc:
            logger.warning("T3 delegated turn RPC/connection error: %s", exc)
            return _error_turn_result(
                agent,
                messages,
                error=str(exc),
                final_response=f"T3 runtime error: {exc}",
                exit_reason="rpc_error",
            )
        except Exception as exc:
            logger.exception("Unexpected T3 delegated turn failure")
            return _error_turn_result(
                agent,
                messages,
                error=str(exc),
                final_response=f"T3 runtime error: {exc}",
                exit_reason="unexpected_error",
            )


def close_t3_session(agent: Any) -> None:
    """Fast, idempotent teardown hook for ``DelegatedRuntimeSpec.close_session``."""
    ctrl = getattr(agent, "_t3_active_control", None)
    client = getattr(agent, "_t3_client", None)
    if ctrl is None and client is None:
        return

    active_loop_handled = False
    if ctrl is not None:
        ctrl_loop = getattr(ctrl, "loop", None)
        if (
            isinstance(ctrl_loop, asyncio.AbstractEventLoop)
            and not ctrl_loop.is_closed()
            and ctrl_loop.is_running()
        ):
            active_loop_handled = True
            try:
                running_loop = asyncio.get_running_loop()
            except RuntimeError:
                running_loop = None

            stop_coro_fn: Any = getattr(ctrl, "stop_from_close", None)
            if running_loop is ctrl_loop or not callable(stop_coro_fn):
                # On the owning loop (cannot block on future.result()) or custom ctrl stub:
                # schedule stop non-blockingly on ctrl.loop and let the turn's finally close client.
                with contextlib.suppress(Exception):
                    ctrl.request_interrupt()
            else:
                try:
                    stop_coro: Any = stop_coro_fn()
                    if asyncio.iscoroutine(stop_coro):
                        fut = asyncio.run_coroutine_threadsafe(stop_coro, ctrl_loop)
                        fut.result(timeout=_CLOSE_SESSION_STOP_WAIT_S)
                    else:
                        ctrl.request_interrupt()
                except Exception:
                    with contextlib.suppress(Exception):
                        ctrl.request_interrupt()
        else:
            with contextlib.suppress(Exception):
                ctrl.request_interrupt()
            with contextlib.suppress(Exception):
                agent._t3_active_control = None

    # Only close client synchronously when there is no active live turn control loop;
    # otherwise the turn's finally block closes client cleanly on its owning loop.
    if client is not None and not active_loop_handled:
        with contextlib.suppress(Exception):
            agent._t3_client = None
        close_fn = getattr(client, "close", None)
        if callable(close_fn):
            with contextlib.suppress(Exception):
                coro = close_fn()
                if asyncio.iscoroutine(coro):
                    _run_coro_sync(coro)

    # Clean up ephemeral agent-id lock entry if no session_id is attached.
    if not getattr(agent, "session_id", None):
        with _SESSION_LOCKS_GUARD:
            _SESSION_LOCKS.pop(f"agent:{id(agent)}", None)
