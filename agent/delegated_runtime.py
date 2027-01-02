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

import copy
import json
import logging
import threading
from contextvars import ContextVar
from dataclasses import dataclass, field, fields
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
        route_assignment: Optional pure callback invoked when a session's route
            is created or explicitly changed, outside any store write:
            ``(*, event, active, session_id, profile_id, model, provider,
            base_url, api_mode, previous_model, previous_provider,
            previous_base_url, previous_api_mode,
            existing_model_config) -> dict | None``.  It must not write the
            store; it returns ``{route_assignment_key: value}`` (value None
            removes the key, a mapping replaces it) or None.  The host merges
            the returned patch in the same persistence transaction as the route
            commit.  ``active`` is False for a previous runtime leaving the
            route and True for the runtime the new route belongs to.  Callback
            exceptions refuse the create/change before commit.
        route_assignment_key: The ``model_config`` key the runtime's
            ``route_assignment`` callback may return (required with it).  No
            host-owned key can be patched through this seam.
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
    route_assignment: Optional[Callable[..., Optional[dict[str, Any]]]] = field(
        default=None, kw_only=True,
    )
    route_assignment_key: Optional[str] = field(default=None, kw_only=True)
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
        if self.route_assignment is not None and not callable(self.route_assignment):
            raise TypeError("DelegatedRuntimeSpec.route_assignment must be callable or None")
        if self.route_assignment_key is not None:
            if not isinstance(self.route_assignment_key, str) or not self.route_assignment_key.strip():
                raise ValueError("DelegatedRuntimeSpec.route_assignment_key must be a non-empty string or None")
            if self.route_assignment_key != self.route_assignment_key.strip():
                raise ValueError("DelegatedRuntimeSpec.route_assignment_key must not have surrounding whitespace")
            if _host_owned_model_config_key(self.route_assignment_key):
                raise ValueError(
                    "DelegatedRuntimeSpec.route_assignment_key cannot name a host-owned model_config key"
                )
        if self.route_assignment is not None and self.route_assignment_key is None:
            raise ValueError("DelegatedRuntimeSpec.route_assignment requires route_assignment_key")


_LOCK = threading.RLock()
_REGISTRY: dict[str, DelegatedRuntimeSpec] = {}
# Host-owned ``sessions.model_config`` keys and reserved markers: a runtime's
# route_assignment patch may never declare or touch one of these.
_HOST_MODEL_CONFIG_KEYS: frozenset[str] = frozenset({
    "provider", "base_url", "default", "model", "context_length", "reasoning_config",
    "service_tier", "yolo_mode", "composer_override_profile", "follow_profile_config",
    "browser_model_lock", "room_plumbing",
})


def _host_owned_model_config_key(key: str) -> bool:
    return key.startswith("_") or key in _HOST_MODEL_CONFIG_KEYS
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


def _route_mode(provider: Any, base_url: Any, model: Any, api_mode: Any) -> str:
    """Resolve a route's delegated-runtime api_mode without credentials or network."""
    mode = str(api_mode or "").strip().lower()
    if mode:
        return mode
    name = str(provider or "").strip()
    if not name:
        return ""
    try:
        from providers import get_provider_profile

        profile = get_provider_profile(name)
    except Exception:  # health: allow BLE001 -- provider profiles are plugin registry entries; any lookup failure means no delegated mode
        profile = None
    if profile is not None:
        mode = str(getattr(profile, "api_mode", "") or "").strip().lower()
        if mode:
            return mode
    try:
        from hermes_cli.providers import determine_api_mode

        return str(determine_api_mode(name, str(base_url or "").strip(), model=str(model or "").strip()) or "").strip().lower()
    except Exception:  # health: allow BLE001 -- determine_api_mode reads plugin provider profiles; unknown mode falls back to empty
        return ""


def _route_assignment_spec(provider: Any, base_url: Any, model: Any, api_mode: Any):
    spec = get_delegated_runtime(_route_mode(provider, base_url, model, api_mode))
    if spec is None or getattr(spec, "route_assignment", None) is None:
        return None
    return spec


def _accept_route_patch(patch: Any, spec: DelegatedRuntimeSpec) -> Optional[dict[str, Any]]:
    """Validate a runtime's route_assignment patch: only its declared model_config key, strict JSON."""
    if patch is None:
        return None
    if not isinstance(patch, dict):
        raise ValueError("route_assignment callback must return a dict or None")
    key = spec.route_assignment_key
    if _host_owned_model_config_key(key):
        raise ValueError("route_assignment patch cannot touch a host-owned model_config key")
    if set(patch) - {key}:
        raise ValueError(
            f"route_assignment patch may only set runtime model_config key {key!r}"
        )
    accepted: dict[str, Any] = {}
    for name, value in patch.items():
        if value is None:
            accepted[name] = None
            continue
        try:
            encoded = json.dumps(value, allow_nan=False)
            decoded = json.loads(encoded)
        except (TypeError, ValueError, RecursionError) as exc:
            raise ValueError("route_assignment patch value must be strict JSON") from exc
        if decoded != value:
            raise ValueError("route_assignment patch value must be strict JSON")
        accepted[name] = decoded
    return accepted


class _profile_scope:
    """Bind an absolute profile home for the callback's local config/meter reads."""

    def __init__(self, profile_id: Any) -> None:
        self.profile_id = str(profile_id or "")
        self._scope_cm: Any = None

    def __enter__(self):
        if not self.profile_id:
            return self
        from pathlib import Path

        if not Path(self.profile_id).is_absolute():
            return self
        from agent.runtime_scope import bind_profile_scope

        self._scope_cm = bind_profile_scope(
            self.profile_id, hydrate_secrets=False, defer_terminal=True,
        )
        self._scope_cm.__enter__()
        return self

    def __exit__(self, *exc_info):
        scope_cm, self._scope_cm = self._scope_cm, None
        if scope_cm is not None:
            return scope_cm.__exit__(*exc_info)
        return False


def _route_assignment_refusal(exc: Exception):
    """Translate any pure callback failure into a bounded, actionable host refusal.

    The host never names a runtime or vendor here: it is the callback's own
    single-line message (or a generic repair sentence) that reaches the operator
    at the refusal's ``field``.
    """
    from persistence.core.errors import AuthorityRefusal

    if isinstance(exc, AuthorityRefusal):
        return exc
    detail = str(exc).strip() or (
        "The runtime for this model cannot accept this route right now. "
        "Refresh its usage data or choose another model."
    )
    return AuthorityRefusal("route_assignment_unavailable", field="model", detail=detail)


def _callback_declares_creation_identity(callback: Any) -> bool:
    """Whether *callback* explicitly declares the optional creation_identity parameter."""
    try:
        import inspect

        parameters = inspect.signature(callback).parameters
    except (TypeError, ValueError):
        return False
    parameter = parameters.get("creation_identity")
    if parameter is None:
        return False
    import inspect

    return parameter.kind in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)


def _sanitized_creation_identity(raw: Any, *, session_id: str) -> Optional[dict[str, Any]]:
    """Strict optional creation-identity mapping, or None when untrusted/malformed."""
    if not isinstance(raw, dict) or set(raw) != {"verified", "profile_id", "session_id", "project_id"}:
        return None
    if raw.get("verified") is not True:
        return None
    profile_id = raw.get("profile_id")
    ident_session = raw.get("session_id")
    project_id = raw.get("project_id")
    if not isinstance(profile_id, str) or not profile_id.strip():
        return None
    if not isinstance(ident_session, str) or not ident_session.strip():
        return None
    if ident_session.strip() != session_id:
        return None
    if project_id is not None:
        if not isinstance(project_id, str) or not project_id.strip():
            return None
        project_id = project_id.strip()
    return {
        "verified": True,
        "profile_id": profile_id.strip(),
        "session_id": ident_session.strip(),
        "project_id": project_id,
    }


def _call_route_assignment(
    spec: DelegatedRuntimeSpec,
    *,
    event: str,
    active: bool,
    session_id: str,
    profile_id: str,
    model: str,
    provider: str,
    base_url: str,
    api_mode: str,
    previous_model: Optional[str],
    previous_provider: Optional[str],
    previous_base_url: Optional[str],
    previous_api_mode: Optional[str],
    existing_model_config: dict[str, Any],
    creation_identity: Optional[dict[str, Any]] = None,
) -> Optional[dict[str, Any]]:
    import copy

    callback = spec.route_assignment
    if callback is None:
        return None
    kwargs: dict[str, Any] = dict(
        event=event,
        active=active,
        session_id=session_id,
        profile_id=profile_id,
        model=model,
        provider=provider,
        base_url=base_url,
        api_mode=api_mode,
        previous_model=previous_model,
        previous_provider=previous_provider,
        previous_base_url=previous_base_url,
        previous_api_mode=previous_api_mode,
        existing_model_config=copy.deepcopy(existing_model_config),
    )
    if (event == "session_created" and active is True
            and _callback_declares_creation_identity(callback)):
        kwargs["creation_identity"] = _sanitized_creation_identity(
            creation_identity, session_id=session_id,
        )
    try:
        patch = callback(**kwargs)
    except Exception as exc:
        refusal = _route_assignment_refusal(exc)
        if refusal is exc:
            raise
        raise refusal from exc
    return _accept_route_patch(patch, spec)


def compute_route_assignment(
    *,
    event: str,
    active: bool,
    session_id: str,
    profile_id: str,
    model: str,
    provider: str,
    base_url: str,
    api_mode: str,
    previous_model: Optional[str] = None,
    previous_provider: Optional[str] = None,
    previous_base_url: Optional[str] = None,
    previous_api_mode: Optional[str] = None,
    existing_model_config: Optional[dict[str, Any]] = None,
    creation_identity: Optional[dict[str, Any]] = None,
) -> Optional[dict[str, Any]]:
    """Compute the pure ``model_config`` patch for a route commit without touching the store.

    Called before the create/mutation transaction: the old route's runtime (when it
    differs from the new one) is deactivated, then the new route's runtime is
    activated. Both patches merge into one dict so the persistence layer applies
    them together with the route commit, or neither on refusal. Returns None when
    no runtime owns the route or both callbacks decline.
    """
    if event not in {"session_created", "model_changed"}:
        raise ValueError("route_assignment event must be 'session_created' or 'model_changed'")
    existing = copy.deepcopy(dict(existing_model_config or {}))
    previous = None
    if event == "model_changed" and any(
        value not in (None, "") for value in (previous_provider, previous_base_url, previous_model, previous_api_mode)
    ):
        previous = {
            "model": previous_model or "",
            "provider": previous_provider or "",
            "base_url": previous_base_url or "",
            "api_mode": previous_api_mode or "",
        }
    old_spec = _route_assignment_spec(
        previous["provider"], previous["base_url"], previous["model"], previous["api_mode"]
    ) if previous is not None else None
    new_spec = _route_assignment_spec(provider, base_url, model, api_mode)
    if old_spec is None and new_spec is None:
        return None
    resolved_api_mode = _route_mode(provider, base_url, model, api_mode)
    resolved_previous_api_mode = (
        _route_mode(previous["provider"], previous["base_url"], previous["model"], previous["api_mode"])
        if previous is not None else previous_api_mode
    )
    combined: dict[str, Any] = {}
    with _profile_scope(profile_id):
        if old_spec is not None and old_spec is not new_spec:
            patch = _call_route_assignment(
                old_spec,
                event=event,
                active=False,
                session_id=session_id,
                profile_id=profile_id,
                model=model,
                provider=provider,
                base_url=base_url,
                api_mode=resolved_api_mode,
                previous_model=previous_model,
                previous_provider=previous_provider,
                previous_base_url=previous_base_url,
                previous_api_mode=resolved_previous_api_mode,
                existing_model_config=existing,
                creation_identity=creation_identity,
            )
            if patch:
                combined.update(patch)
                for name, value in patch.items():
                    if value is None:
                        existing.pop(name, None)
                    else:
                        existing[name] = value
        if new_spec is not None:
            patch = _call_route_assignment(
                new_spec,
                event=event,
                active=active,
                session_id=session_id,
                profile_id=profile_id,
                model=model,
                provider=provider,
                base_url=base_url,
                api_mode=resolved_api_mode,
                previous_model=previous_model,
                previous_provider=previous_provider,
                previous_base_url=previous_base_url,
                previous_api_mode=resolved_previous_api_mode,
                existing_model_config=existing,
                creation_identity=creation_identity,
            )
            if patch:
                combined.update(patch)
    return combined or None


ROUTE_ASSIGNMENT_PIN_KEYS: tuple[str, ...] = ("login_id", "login_root_id", "login_model")
ROUTE_ASSIGNMENT_RESTRICTION_KEYS: tuple[str, ...] = ("login_history_crossed",)
_TEMPORARY_OVERRIDE_KEY = "login_override"
_TEMPORARY_OVERRIDE_SOURCES = frozenset({"grant", "fallback"})


def _branch_assignment_refusal(detail: str):
    from persistence.core.errors import AuthorityRefusal

    return AuthorityRefusal("route_assignment_unavailable", field="branch", detail=detail)


def _clean_route_value(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    text = value.strip()
    return "" if not text or text.lower() == "auto" else text


def route_hints_from_model_config(model_config: Any) -> dict[str, str]:
    """Authoritative provider/mode/base hints from a stored parent model_config.

    Nested ``gateway_runtime.provider`` wins whole (``persistence.gateway.routing.gateway_runtime``);
    otherwise direct provider/api_mode/base_url, then departing ``_context_route``.
    Empty/``auto`` values fall through.
    """
    if not isinstance(model_config, dict):
        return {}
    nested = model_config.get("gateway_runtime")
    if isinstance(nested, dict):
        nested_provider = _clean_route_value(nested.get("provider"))
        if nested_provider:
            return {
                "provider": nested_provider,
                "api_mode": _clean_route_value(nested.get("api_mode")),
                "base_url": _clean_route_value(nested.get("base_url")),
            }
    provider = _clean_route_value(model_config.get("provider"))
    api_mode = _clean_route_value(model_config.get("api_mode"))
    base_url = _clean_route_value(model_config.get("base_url"))
    context = model_config.get("_context_route")
    if isinstance(context, dict):
        if not provider:
            provider = _clean_route_value(context.get("provider"))
            if not api_mode:
                api_mode = _clean_route_value(context.get("api_mode"))
            if not base_url:
                base_url = _clean_route_value(context.get("base_url"))
    if not provider and not api_mode and isinstance(nested, dict):
        api_mode = _clean_route_value(nested.get("api_mode"))
        base_url = base_url or _clean_route_value(nested.get("base_url"))
    return {"provider": provider, "api_mode": api_mode, "base_url": base_url}


def _registered_transport_modes() -> set[str]:
    try:
        from agent.transports import registered_api_modes

        return {
            str(item).strip().lower()
            for item in registered_api_modes()
            if isinstance(item, str) and item.strip()
        }
    except Exception:  # health: allow BLE001 -- plugin transport discovery is an extension boundary; unavailable registry means no transport modes
        return set()


def branch_runtime_spec(
    *,
    api_mode: Any = None,
    provider: Any = None,
    base_url: Any = "",
    model: Any = "",
    parent_model_config: Any = None,
) -> Optional[DelegatedRuntimeSpec]:
    """Resolve an inline branch surface's delegated runtime without guessing.

    Returns None only for an empty or known non-delegated route. An explicit
    non-core api_mode without a registered delegated runtime, or an unknown
    provider, fails closed with ``AuthorityRefusal('route_assignment_unavailable')``.
    """
    hints = route_hints_from_model_config(parent_model_config)
    mode = _clean_route_value(api_mode).lower()
    prov = _clean_route_value(provider) or hints.get("provider", "")
    if not mode:
        if prov:
            profile = None
            try:
                from providers import get_provider_profile

                profile = get_provider_profile(prov)
            except Exception:  # health: allow BLE001 -- provider profile lookup is a plugin extension boundary; missing profile falls through to known-provider check
                profile = None
            profile_mode = (
                str(getattr(profile, "api_mode", "") or "").strip().lower() if profile is not None else ""
            )
            if profile_mode:
                mode = profile_mode
            elif not _provider_is_known(prov, profile):
                raise _branch_assignment_refusal(
                    "The parent session's runtime assignment owner is unavailable."
                )
            else:
                mode = _mode_for_known_provider(
                    prov, base_url or hints.get("base_url", ""), str(model or "")
                )
        elif hints.get("api_mode"):
            mode = hints["api_mode"].lower()
    if not mode:
        return None
    spec = get_delegated_runtime(mode)
    if spec is not None:
        return spec
    if mode in _CORE_NON_DELEGATED_API_MODES:
        return None
    if mode in _registered_transport_modes():
        return None
    raise _branch_assignment_refusal(
        "The parent session's runtime assignment owner is unavailable."
    )


def _temporary_assignment(value: Any) -> bool:
    """Whether an authoritative runtime record carries a valid temporary override."""
    if not isinstance(value, dict) or _TEMPORARY_OVERRIDE_KEY not in value:
        return False
    raw = value.get(_TEMPORARY_OVERRIDE_KEY)
    if raw is None:
        return False
    if not isinstance(raw, dict):
        raise _branch_assignment_refusal(
            "The parent session's runtime assignment is malformed."
        )
    login_id = raw.get("login_id")
    root_id = raw.get("login_root_id")
    source = raw.get("source")
    if not all(isinstance(item, str) and item.strip() for item in (login_id, root_id, source)):
        raise _branch_assignment_refusal(
            "The parent session's runtime assignment is malformed."
        )
    if source.strip() not in _TEMPORARY_OVERRIDE_SOURCES:
        raise _branch_assignment_refusal(
            "The parent session's runtime assignment is malformed."
        )
    return True


def temporary_assignment_for_key(key: Any, parent_model_config: Any) -> bool:
    """True when the authoritative parent runtime record is a temporary override."""
    if not isinstance(key, str) or not key.strip() or not isinstance(parent_model_config, dict):
        return False
    if key not in parent_model_config:
        return False
    return _temporary_assignment(parent_model_config.get(key))


def _assignment_projection(value: Any) -> Optional[dict[str, Any]]:
    """Trusted pin + restriction subset of a verified runtime-owned assignment record.

    Returns ``None`` for an absent/legacy record with nothing to inherit. Partial or
    malformed identity/restriction values fail closed instead of yielding a child that
    silently re-ranks or drops a restriction.
    """
    if value is None:
        raise _branch_assignment_refusal(
            "The parent session's runtime assignment is malformed."
        )
    if not isinstance(value, dict):
        raise _branch_assignment_refusal(
            "The parent session's runtime assignment is malformed."
        )
    temporary = _temporary_assignment(value)
    projected: dict[str, Any] = {}
    if any(name in value for name in ROUTE_ASSIGNMENT_PIN_KEYS):
        for name in ROUTE_ASSIGNMENT_PIN_KEYS:
            item = value.get(name)
            if not isinstance(item, str) or not item.strip():
                raise _branch_assignment_refusal(
                    "The parent session's runtime assignment is incomplete or ambiguous."
                )
            projected[name] = item
    for name in ROUTE_ASSIGNMENT_RESTRICTION_KEYS:
        if name not in value:
            continue
        item = value[name]
        if item is False:
            continue
        if item is True:
            projected[name] = True
            continue
        raise _branch_assignment_refusal(
            "The parent session's runtime assignment restriction is malformed."
        )
    if temporary:
        projected["login_history_crossed"] = True
    return projected or None


def _policy_model_block(policy: Any) -> dict[str, Any]:
    raw = policy.get("config_json") if isinstance(policy, dict) else getattr(policy, "config_json", None)
    if isinstance(raw, str) and raw.strip():
        try:
            raw = json.loads(raw)
        except (TypeError, ValueError):
            raw = None
    if not isinstance(raw, dict):
        return {}
    block = raw.get("model")
    return block if isinstance(block, dict) else {}


def _provider_is_known(provider: str, profile: Any) -> bool:
    if profile is not None:
        return True
    name = provider.strip()
    lowered = name.lower()
    if not name or lowered == "auto":
        return True
    if lowered == "custom" or lowered.startswith("custom:"):
        return True
    try:
        from hermes_cli.providers import get_provider, is_actual_route

        if is_actual_route(name):
            return True
        return get_provider(name, allow_network=False) is not None
    except Exception:  # health: allow BLE001 -- provider registry lookup may execute plugin discovery; unknown provider fails closed
        return False


def _mode_for_known_provider(provider: str, base_url: str, model_id: str) -> str:
    name = provider.strip()
    lowered = name.lower()
    if lowered == "custom" or lowered.startswith("custom:"):
        return "chat_completions"
    try:
        from hermes_cli.providers import TRANSPORT_TO_API_MODE, get_provider

        pdef = get_provider(name, allow_network=False)
    except Exception:  # health: allow BLE001 -- get_provider may execute plugin provider discovery; fall through to determine_api_mode
        pdef = None
    if pdef is not None:
        transport = str(getattr(pdef, "transport", "") or "").strip()
        mapped = TRANSPORT_TO_API_MODE.get(transport) if transport else None
        if mapped:
            return mapped.strip().lower()
        if transport:
            try:
                from agent.transports import registered_api_modes

                transports = {
                    str(mode).strip().lower()
                    for mode in registered_api_modes()
                    if isinstance(mode, str) and mode.strip()
                }
            except Exception:  # health: allow BLE001 -- registered_api_modes executes plugin transport discovery; unavailable registry means no plugin transport
                transports = set()
            mode = transport.lower()
            if mode in transports or get_delegated_runtime(mode) is not None:
                return mode
        return "chat_completions"
    try:
        from hermes_cli.providers import determine_api_mode

        return str(determine_api_mode(name, base_url, model=model_id) or "").strip().lower()
    except Exception:  # health: allow BLE001 -- determine_api_mode reads plugin provider profiles; unknown provider falls back to chat_completions
        return "chat_completions"


def _policy_route_seed(
    policy: Any, model: Any, parent_model_config: Any,
) -> tuple[str, str, str, str]:
    """Policy route values, filling auto/empty provider fields from parent hints."""
    block = _policy_model_block(policy)
    policy_model = policy.get("model") if isinstance(policy, dict) else getattr(policy, "model", None)
    model_id = str(model or policy_model or block.get("default") or "").strip()
    provider = _clean_route_value(block.get("provider"))
    base_url = str(block.get("base_url") or "").strip()
    explicit_mode = str(block.get("api_mode") or "").strip().lower()
    if not provider or provider.lower() == "auto":
        hints = route_hints_from_model_config(parent_model_config)
        if hints.get("provider"):
            provider = hints["provider"]
        if not explicit_mode and hints.get("api_mode"):
            explicit_mode = hints["api_mode"].lower()
        if not base_url and hints.get("base_url"):
            base_url = hints["base_url"]
    if not provider or provider.lower() == "auto":
        provider = ""
    return model_id, provider, base_url, explicit_mode


def route_assignment_key_for_policy(
    policy: Any, *, model: Any = None, parent_model_config: Any = None,
) -> Optional[str]:
    """The verified runtime-owned route-assignment key for the parent route.

    Resolves the runtime from the parent's own frozen policy/route and only trusts its
    declared ``route_assignment_key``. Never scans arbitrary model_config fields; a
    runtime route whose owner is unregistered or unknown fails closed.
    """
    model_id, provider, base_url, explicit_mode = _policy_route_seed(
        policy, model, parent_model_config,
    )
    profile = None
    if provider:
        try:
            from providers import get_provider_profile

            profile = get_provider_profile(provider)
        except Exception:  # health: allow BLE001 -- provider profile lookup is a plugin extension boundary; missing profile falls through to mode resolution
            profile = None
    profile_mode = (
        str(getattr(profile, "api_mode", "") or "").strip().lower() if profile is not None else ""
    )
    if explicit_mode:
        mode = explicit_mode
    elif profile_mode:
        mode = profile_mode
    elif not provider:
        mode = ""
    else:
        if not _provider_is_known(provider, profile):
            raise _branch_assignment_refusal(
                "The parent session's runtime assignment owner is unavailable."
            )
        mode = _mode_for_known_provider(provider, base_url, model_id)
    if not mode:
        return None
    spec = get_delegated_runtime(mode)
    declared = getattr(spec, "route_assignment_key", None) if spec is not None else None
    if isinstance(declared, str) and declared.strip():
        if declared != declared.strip() or _host_owned_model_config_key(declared):
            raise _branch_assignment_refusal(
                "The parent session's runtime assignment owner is invalid."
            )
        if explicit_mode and profile_mode and explicit_mode != profile_mode:
            alternate = get_delegated_runtime(profile_mode)
            alternate_key = (
                getattr(alternate, "route_assignment_key", None) if alternate is not None else None
            )
            if (isinstance(alternate_key, str) and alternate_key.strip()
                    and alternate_key.strip() != declared):
                raise _branch_assignment_refusal(
                    "The parent session's runtime assignment owner is ambiguous."
                )
        return declared
    if spec is not None:
        return None
    if mode in _CORE_NON_DELEGATED_API_MODES:
        return None
    try:
        from agent.transports import registered_api_modes

        transports = {
            str(item).strip().lower()
            for item in registered_api_modes()
            if isinstance(item, str) and item.strip()
        }
    except Exception:  # health: allow BLE001 -- registered_api_modes executes plugin transport discovery; unavailable registry means no plugin transport
        transports = set()
    if mode in transports:
        return None
    raise _branch_assignment_refusal(
        "The parent session's runtime assignment owner is unavailable."
    )


def branch_projection_for_key(key: Any, parent_model_config: Any) -> dict[str, Any]:
    """Verified pin + restriction projection for one runtime-declared key."""
    if not isinstance(key, str) or not key.strip() or not isinstance(parent_model_config, dict):
        return {}
    if key not in parent_model_config:
        return {}
    projected = _assignment_projection(parent_model_config.get(key))
    return {key: projected} if projected else {}


def branch_pin_model_config(
    parent_model_config: Any, policy: Any, *, model: Any = None,
) -> dict[str, Any]:
    """Verified pin + restriction projection inherited by a branch.

    Copies only the runtime-declared model_config record's pin fields and trusted
    restriction bit from the authoritative parent row; never ACP/session handles,
    paths, fingerprints, decoys or unrelated model_config keys.
    """
    key = route_assignment_key_for_policy(policy, model=model, parent_model_config=parent_model_config)
    return branch_projection_for_key(key, parent_model_config)


def verified_branch_patch(
    spec: Any, patch: Any, parent_model_config: Any,
) -> Optional[dict[str, Any]]:
    """Normalize an inline branch runtime patch with the verified parent projection.

    Keeps a fresh native patch's own thread only when its pin identity still matches and
    merges the parent's true restriction back in; a stale patch is replaced by the
    verified projection alone. A runtime without a declared assignment key is unchanged.
    """
    key = getattr(spec, "route_assignment_key", None) if spec is not None else None
    if not isinstance(key, str) or not key.strip():
        return patch if isinstance(patch, dict) and patch else None
    temporary = temporary_assignment_for_key(key, parent_model_config)
    projection = branch_projection_for_key(key, parent_model_config)
    if temporary:
        return dict(projection) if projection else None
    if not projection:
        return patch if isinstance(patch, dict) and patch else None
    candidate = patch if isinstance(patch, dict) else {}
    if not prepared_branch_patch_is_current(candidate, projection):
        return dict(projection)
    return merge_branch_projection(candidate, projection) or None


def prepared_branch_patch_is_current(child_model_config: Any, projection: Any) -> bool:
    """False when a prepared native fork patch contradicts the verified parent projection.

    A patch without the runtime-owned key is allowed (the projection merges beneath it).
    A patch carrying the key must keep the same pin values and cannot carry a malformed
    restriction; a missing/cleared parent restriction is re-applied by the merge.
    """
    if not isinstance(projection, dict) or not projection:
        return True
    if not isinstance(child_model_config, dict):
        return False
    for key, record in projection.items():
        if key not in child_model_config:
            continue
        value = child_model_config.get(key)
        if not isinstance(value, dict) or not isinstance(record, dict):
            return False
        if not any(name in record for name in ROUTE_ASSIGNMENT_PIN_KEYS):
            return False
        if _TEMPORARY_OVERRIDE_KEY in value and value.get(_TEMPORARY_OVERRIDE_KEY) is not None:
            return False
        for name in ROUTE_ASSIGNMENT_PIN_KEYS:
            if name in record and value.get(name) != record[name]:
                return False
        for name in ROUTE_ASSIGNMENT_RESTRICTION_KEYS:
            if name not in value:
                continue
            item = value.get(name)
            if item is not False and item is not True:
                return False
    return True


def merge_branch_projection(child_model_config: dict[str, Any], projection: dict[str, Any]) -> dict[str, Any]:
    """Merge the verified parent projection into a child model_config, preserving restrictions."""
    merged = dict(child_model_config)
    for key, record in projection.items():
        current = merged.get(key)
        if not isinstance(record, dict) or not any(
            name in record for name in ROUTE_ASSIGNMENT_PIN_KEYS
        ):
            merged[key] = dict(record) if isinstance(record, dict) else record
            continue
        if not isinstance(current, dict):
            merged[key] = dict(record)
            continue
        value = dict(current)
        value.pop(_TEMPORARY_OVERRIDE_KEY, None)
        for name in ROUTE_ASSIGNMENT_PIN_KEYS:
            if name in record and name not in value:
                value[name] = record[name]
        for name in ROUTE_ASSIGNMENT_RESTRICTION_KEYS:
            if record.get(name) is True:
                value[name] = True
        merged[key] = value
    return merged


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
    "ROUTE_ASSIGNMENT_PIN_KEYS",
    "DelegatedRuntimeSpec",
    "branch_pin_model_config",
    "close_delegated_runtime_sessions",
    "compute_route_assignment",
    "get_delegated_runtime",
    "is_builtin_delegated_runtime",
    "is_delegated_runtime",
    "register_delegated_runtime",
    "registered_delegated_api_modes",
    "temporary_assignment_for_key",
    "unregister_delegated_runtime",
]
