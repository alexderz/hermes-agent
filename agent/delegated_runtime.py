"""Registry for delegated-loop conversation runtimes.

A delegated-loop runtime (such as the built-in ``codex_app_server`` runtime or a
plugin-supplied runtime) executes a full conversation turn externally — owning
its own model/tool loop and projecting live events back into Hermes callbacks
and transcript rows.

This module provides the typed specification (:class:`DelegatedRuntimeSpec`) and
thread-safe registry queried by Hermes core call sites (API-mode resolution,
conversation turn dispatch, fallback recovery, compaction gates, background
review, and agent teardown) without coupling core to any specific plugin.
"""

from __future__ import annotations

import logging
import threading
from contextvars import ContextVar
from dataclasses import dataclass, fields
from typing import Any, Callable, Optional

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class DelegatedRuntimeSpec:
    """Immutable descriptor for a delegated-loop turn runtime.

    Attributes:
        api_mode: Unique ``api_mode`` identifier routed to this runtime.
        run_turn: Turn entrypoint matching ``run_codex_app_server_turn``'s
            signature: ``(agent, *, user_message, original_user_message,
            messages, effective_task_id, should_review_memory=False,
            turn_id=None) -> dict[str, Any]``.
        activate_fallback: Optional callback ``(agent, result) -> bool``.
            When it returns ``True``, the conversation loop retries the same
            turn on the fallback provider/model/api_mode.
        owns_authoritative_thread: Whether the external runtime owns the
            authoritative conversation thread (Hermes's local transcript is a
            projection).
        supports_hermes_compaction: Whether Hermes's built-in context
            compressor, preflight auto-compaction, and prepared compaction may
            summarize/rewrite messages for this runtime. Defaults to ``False``
            (Hermes compaction is skipped consistently across all compaction
            entry points).
        refuses_checkpoint_required: Whether ``compression.checkpoint_required``
            must fail closed because the runtime compacts its own thread
            without exposing a pre-compaction transcript boundary.
        background_review_fallback_mode: Optional non-delegated ``api_mode``
            used when an unrouted background-review fork inherits the parent's
            runtime (e.g. ``"codex_responses"`` for ``codex_app_server``).
            ``None`` means unrouted background reviews cannot run on this
            runtime and must either be routed via ``auxiliary.background_review``
            or skipped.
        close_session: Optional teardown callback ``(agent) -> None`` invoked
            from ``AIAgent.release_clients()`` and ``AIAgent.close()``. Because
            teardown iterates all registered runtimes, implementations MUST be
            fast, idempotent no-ops when ``agent`` does not hold a session owned
            by this runtime.
        lease_host_id: Optional callback ``(agent) -> str`` supplying the lease
            host id. ``None`` means the envelope uses host id ``"stdio"``.
            The callback must not open a socket. It is not called while the
            spec is constructed.
        compact_session: Optional callback
            ``(agent, *, session_id, persistence=None, focus_topic=None, force=True,
            approx_tokens=None, task_id="default", cwd=None, request_id=None,
            idempotency_key=None) -> dict``. Manual compaction only, and only
            when Hermes compaction is not supported. ``request_id`` and
            ``idempotency_key`` are passed when the callback accepts them, so a
            retried mutation can be reconciled if the receipt was not stored.
            The dict may include ``compacted``, ``noop``, ``aborted``,
            ``headline``, ``token_line``, ``note`` and ``error``. ``aborted``
            and a non-empty ``error`` are failures even if ``compacted`` is
            also set. ``None`` means this runtime does not expose manual compaction.
        fork_session: Optional callback
            ``(*, parent_session_id, child_session_id, persistence=None,
            agent=None, cwd=None, through_message_id=None) -> dict | None``.
            A returned dict is merged into the child session's ``model_config``.
            It must be JSON with string keys. A malformed patch is dropped.
            ``_branched_from`` is never overwritten by the patch.
        list_commands: Optional callback ``(agent) -> list[{"name", "description"}]``.
            Leading slashes are optional; callers normalize and drop collisions.
        supports_forked_background_review: Whether this delegated runtime opts
            into unrouted same-model background-review forks via the host
            handoff markers (``_delegated_review_parent`` and
            ``_delegated_review_tools``). Defaults to ``False``; does not widen
            general ``_parent_can_emit_tool_calls`` or side-question checks.

    Note:
        Delegated runtimes that install interrupt/steer hooks via
        :func:`agent.interrupt_control.register_delegated_interrupt_hooks`
        should always invoke the returned disposer in a ``finally`` block when
        the turn ends.
    """

    api_mode: str
    run_turn: Callable[..., dict[str, Any]]
    activate_fallback: Optional[Callable[[Any, dict[str, Any]], bool]] = None
    owns_authoritative_thread: bool = True
    supports_hermes_compaction: bool = False
    refuses_checkpoint_required: bool = True
    background_review_fallback_mode: Optional[str] = None
    close_session: Optional[Callable[[Any], None]] = None
    lease_host_id: Optional[Callable[[Any], str]] = None
    compact_session: Optional[Callable[..., dict[str, Any]]] = None
    fork_session: Optional[Callable[..., Optional[dict[str, Any]]]] = None
    list_commands: Optional[Callable[[Any], list[dict[str, Any]]]] = None
    supports_forked_background_review: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.api_mode, str) or not self.api_mode.strip():
            raise ValueError("DelegatedRuntimeSpec.api_mode must be a non-empty string")
        normalized = self.api_mode.strip().lower()
        if normalized != self.api_mode:
            object.__setattr__(self, "api_mode", normalized)
        if not callable(self.run_turn):
            raise TypeError("DelegatedRuntimeSpec.run_turn must be callable")
        if self.activate_fallback is not None and not callable(self.activate_fallback):
            raise TypeError("DelegatedRuntimeSpec.activate_fallback must be callable or None")
        if self.background_review_fallback_mode is not None:
            if (
                not isinstance(self.background_review_fallback_mode, str)
                or not self.background_review_fallback_mode.strip()
            ):
                raise ValueError(
                    "DelegatedRuntimeSpec.background_review_fallback_mode must be a non-empty string or None"
                )
            object.__setattr__(
                self,
                "background_review_fallback_mode",
                self.background_review_fallback_mode.strip().lower(),
            )
        if self.close_session is not None and not callable(self.close_session):
            raise TypeError("DelegatedRuntimeSpec.close_session must be callable or None")
        if self.lease_host_id is not None and not callable(self.lease_host_id):
            raise TypeError("DelegatedRuntimeSpec.lease_host_id must be callable or None")
        for name in ("compact_session", "fork_session", "list_commands"):
            callback = getattr(self, name)
            if callback is not None and not callable(callback):
                raise TypeError(f"DelegatedRuntimeSpec.{name} must be callable or None")
        if not isinstance(self.supports_forked_background_review, bool):
            raise TypeError("DelegatedRuntimeSpec.supports_forked_background_review must be a bool")


_LOCK = threading.RLock()
_REGISTRY: dict[str, DelegatedRuntimeSpec] = {}
# Object ids a failing plugin load must not unregister (another home already owns them).
_UNREGISTER_KEEP: ContextVar[frozenset | None] = ContextVar(
    "_delegated_runtime_unregister_keep", default=None
)
_BUILTIN_API_MODES: frozenset[str] = frozenset({"codex_app_server"})
_CORE_NON_DELEGATED_API_MODES: frozenset[str] = frozenset(
    {"chat_completions", "codex_responses", "anthropic_messages", "bedrock_converse"}
)


def _normalize_mode(api_mode: Any) -> Optional[str]:
    if not isinstance(api_mode, str):
        return None
    normalized = api_mode.strip().lower()
    return normalized or None


def _same_noncallable_spec(existing: DelegatedRuntimeSpec, spec: DelegatedRuntimeSpec) -> bool:
    """True when the mode and every field that is not a function match.

    A second load of the same plugin builds new function objects, so callable
    fields are not part of the identity. ``None`` is not callable: a missing
    callback differs from a function, and any other non-callable difference
    still conflicts.
    """
    for item in fields(existing):
        left = getattr(existing, item.name)
        right = getattr(spec, item.name)
        left_callable = callable(left)
        right_callable = callable(right)
        if left_callable or right_callable:
            if left_callable != right_callable:
                return False
            continue
        if left != right:
            return False
    return True


def _register_builtin_delegated_runtime(spec: DelegatedRuntimeSpec) -> None:
    """Internal helper used only at module initialization for built-in runtimes."""
    with _LOCK:
        _REGISTRY[spec.api_mode] = spec


def register_delegated_runtime(
    spec: DelegatedRuntimeSpec, *, replace: bool = False
) -> DelegatedRuntimeSpec:
    """Register a :class:`DelegatedRuntimeSpec` under ``spec.api_mode``.

    Raises ``TypeError`` if *spec* is not a :class:`DelegatedRuntimeSpec`, or
    ``ValueError`` if ``spec.api_mode`` is a built-in delegated runtime, a core
    non-delegated API mode, already registered as a transport, or already
    registered as a delegated runtime when ``replace`` is ``False``.
    """
    if not isinstance(spec, DelegatedRuntimeSpec):
        raise TypeError("spec must be a DelegatedRuntimeSpec instance")
    mode = spec.api_mode
    if mode in _BUILTIN_API_MODES:
        raise ValueError(f"Built-in delegated runtime {mode!r} cannot be registered or replaced")
    if mode in _CORE_NON_DELEGATED_API_MODES:
        raise ValueError(f"Core API mode {mode!r} cannot be registered as a delegated runtime")
    from agent.transports import registered_api_modes

    transport_modes = {
        m.strip().lower() for m in registered_api_modes() if isinstance(m, str) and m.strip()
    }
    if mode in transport_modes:
        raise ValueError(f"API mode {mode!r} is already registered as a transport")
    with _LOCK:
        existing = _REGISTRY.get(mode)
        if existing is not None and not replace:
            # Same mode and the same non-callable fields is the same runtime
            # loaded again (callables are new objects per load). Leave the
            # registered object in place. A different non-callable field still
            # conflicts. ``replace=True`` overwrites either way.
            if _same_noncallable_spec(existing, spec):
                logger.debug(
                    "Delegated runtime %s is already registered with an identical spec",
                    mode,
                )
                return existing
            raise ValueError(f"Delegated runtime {mode!r} is already registered")
        _REGISTRY[mode] = spec
    return spec


def unregister_delegated_runtime(
    api_mode: str, *, expected: Optional[DelegatedRuntimeSpec] = None
) -> bool:
    """Remove *api_mode* from the delegated-runtime registry.

    Refuses built-in delegated runtimes with ``ValueError``. When *expected* is
    given, removal only proceeds if the registered spec is that exact object
    (identity-safe plugin unload). Returns ``True`` if an entry was removed.
    """
    mode = _normalize_mode(api_mode)
    if mode is None:
        return False
    if mode in _BUILTIN_API_MODES:
        raise ValueError(f"Built-in delegated runtime {mode!r} cannot be unregistered")
    with _LOCK:
        current = _REGISTRY.get(mode)
        if current is None:
            return False
        if expected is not None and current is not expected:
            return False
        keep = _UNREGISTER_KEEP.get()
        if keep and ((expected is not None and id(expected) in keep) or id(current) in keep):
            # This runtime belonged to another home before the failing register().
            return False
        del _REGISTRY[mode]
        return True


def get_delegated_runtime(api_mode: Optional[str]) -> Optional[DelegatedRuntimeSpec]:
    """Return the registered :class:`DelegatedRuntimeSpec` for *api_mode*, or ``None``."""
    mode = _normalize_mode(api_mode)
    if mode is None:
        return None
    with _LOCK:
        return _REGISTRY.get(mode)


def is_delegated_runtime(api_mode: Optional[str]) -> bool:
    """Return ``True`` when *api_mode* names a registered delegated-loop runtime."""
    return get_delegated_runtime(api_mode) is not None


def registered_delegated_api_modes() -> frozenset[str]:
    """Return a snapshot frozenset of all registered delegated-runtime ``api_mode`` names."""
    with _LOCK:
        return frozenset(_REGISTRY.keys())


def is_builtin_delegated_runtime(api_mode: Optional[str]) -> bool:
    """Return ``True`` when *api_mode* is a built-in delegated runtime."""
    mode = _normalize_mode(api_mode)
    return mode in _BUILTIN_API_MODES if mode is not None else False


def close_delegated_runtime_sessions(agent: Any) -> None:
    """Invoke every registered runtime's ``close_session(agent)`` hook safely.

    Runs across all registered specs (not just ``agent.api_mode``) so a session
    opened before a fallback/model switch or attached to a bare agent shell is
    still released. Failures in one runtime never block cleanup of others.
    """
    with _LOCK:
        specs = tuple(_REGISTRY.values())
    for spec in specs:
        close_fn = spec.close_session
        if close_fn is None:
            continue
        try:
            close_fn(agent)
        except Exception:
            logger.debug(
                "Delegated runtime %s close_session failed", spec.api_mode, exc_info=True
            )


# ---------------------------------------------------------------------------
# Built-in registration: codex_app_server
# ---------------------------------------------------------------------------


def _run_codex_app_server_delegated_turn(
    agent: Any,
    *,
    user_message: str,
    original_user_message: Any,
    messages: list[dict[str, Any]],
    effective_task_id: str,
    should_review_memory: bool = False,
    turn_id: Any = None,
) -> dict[str, Any]:
    """Dispatch to ``agent._run_codex_app_server_turn`` (preserving patch seams)
    with direct fallback to :func:`agent.codex_runtime.run_codex_app_server_turn`."""
    method: Any = getattr(agent, "_run_codex_app_server_turn", None)
    if callable(method):
        return method(
            user_message=user_message,
            original_user_message=original_user_message,
            messages=messages,
            effective_task_id=effective_task_id,
            should_review_memory=should_review_memory,
            turn_id=turn_id,
        )
    from agent.codex_runtime import run_codex_app_server_turn

    return run_codex_app_server_turn(
        agent,
        user_message=user_message,
        original_user_message=original_user_message,
        messages=messages,
        effective_task_id=effective_task_id,
        should_review_memory=should_review_memory,
        turn_id=turn_id,
    )


def _activate_codex_app_server_delegated_fallback(
    agent: Any, result: dict[str, Any]
) -> bool:
    from agent.turn_recovery import activate_codex_app_server_fallback

    return activate_codex_app_server_fallback(agent, result)


def _close_codex_app_server_session(agent: Any) -> None:
    """Close and detach ``agent._codex_session`` (attribute cleared before close
    so a raising close never leaves a stale session attached)."""
    codex_session = getattr(agent, "_codex_session", None)
    if codex_session is not None:
        agent._codex_session = None
        codex_session.close()


_CODEX_APP_SERVER_SPEC = DelegatedRuntimeSpec(
    api_mode="codex_app_server",
    run_turn=_run_codex_app_server_delegated_turn,
    activate_fallback=_activate_codex_app_server_delegated_fallback,
    owns_authoritative_thread=True,
    supports_hermes_compaction=False,
    refuses_checkpoint_required=True,
    background_review_fallback_mode="codex_responses",
    close_session=_close_codex_app_server_session,
)

_register_builtin_delegated_runtime(_CODEX_APP_SERVER_SPEC)


__all__ = [
    "DelegatedRuntimeSpec",
    "close_delegated_runtime_sessions",
    "get_delegated_runtime",
    "is_builtin_delegated_runtime",
    "is_delegated_runtime",
    "register_delegated_runtime",
    "registered_delegated_api_modes",
    "unregister_delegated_runtime",
]
