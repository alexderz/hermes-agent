"""Attach a delegated runtime's fork patch to a branch prepare result.

Exact retries (a receipt with no snapshot) are left alone. A fork error never
fails the branch. The child id passed to the runtime is the id the receipt
transaction will publish.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import uuid
from contextlib import contextmanager
from typing import Any, Optional

logger = logging.getLogger(__name__)


async def attach_delegated_fork(authority, ref, live, store, params, prepared, prepare_only):
    """Return ``prepared``, plus fork ids and ``child_model_config`` when a runtime forks."""
    # Exact retries carry a receipt dict without a snapshot; never resolve or fork again.
    if isinstance(prepared, dict) and "snapshot" not in prepared:
        return prepared
    called_prepare = False
    if prepared is None:
        if not callable(prepare_only):
            return prepared
        prepared = await prepare_only()
        called_prepare = True
        if not isinstance(prepared, dict) or "snapshot" not in prepared:
            return prepared
    spec = await asyncio.to_thread(_resolve_spec_for_branch, authority, live, prepared["snapshot"])
    fork = getattr(spec, "fork_session", None) if spec is not None else None
    if not callable(fork):
        return None if called_prepare and "request_id" not in prepared else prepared
    return await _invoke(authority, ref, live, store, params, prepared, fork, getattr(spec, "api_mode", None))


def _resolve_spec_for_branch(authority, live, snapshot):
    """Resolve the parent's delegated runtime from its frozen policy and owner scope.

    Runs off the event loop with ``fallback=False`` and no fallback-notice writes.
    Duck-typed unit-test snapshots with an empty policy fall back to the runner's
    session resolver inside ``owner_scope``.
    """
    receipt = snapshot.get("receipt") if isinstance(snapshot, dict) else None
    raw_policy = receipt.get("policy") if isinstance(receipt, dict) else None
    if raw_policy:
        try:
            from agent.delegated_runtime import get_delegated_runtime
            from gateway.session_authorities import owner_scope
            from gateway.session_policy import restore_policy, route_launch_key
            from gateway.session_worker_construct import route_runtime

            policy = restore_policy(raw_policy)
            with owner_scope(authority), policy.client_env_scope():
                frozen, model = policy.effective(authority)
                runtime, _fallback = route_runtime(
                    policy, frozen, model, route_launch_key(authority, policy, frozen), fallback=False,
                )
            return get_delegated_runtime((runtime or {}).get("api_mode"))
        except Exception:
            logger.warning("delegated fork runtime resolution failed", exc_info=True)
            return None
    if live is None:
        return None
    return _spec_for_live(authority, live)


def _spec_for_live(authority, live):
    resolve = getattr(getattr(authority, "runner", None), "_resolve_session_agent_runtime", None)
    if not callable(resolve):
        return None
    try:
        from gateway.session_authorities import owner_scope

        kwargs: dict[str, Any] = {"source": live.source, "session_key": live.route}
        params = inspect.signature(resolve).parameters
        has_var_kw = any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())
        if "fallback" in params or has_var_kw:
            kwargs["fallback"] = False
        if "record_notice" in params or has_var_kw:
            kwargs["record_notice"] = False
        with owner_scope(authority):
            _model, runtime = resolve(**kwargs)
    except Exception:
        logger.warning("delegated fork runtime resolution failed", exc_info=True)
        return None
    from agent.delegated_runtime import get_delegated_runtime

    return get_delegated_runtime((runtime or {}).get("api_mode"))


def _read_boundary_state(authority, store, session_id, through):
    runtime = getattr(store, "runtime", None)
    reader = getattr(runtime, "branch_boundary", None) if runtime is not None else None
    if not callable(reader):
        return None
    return reader(authority.epoch, session_id=session_id, through_message_id=through)


async def _invoke(authority, ref, live, store, params, prepared, fork, spec_api_mode=None):
    from persistence.core.errors import MUTATION_GUARD_REFUSALS, AuthorityRefusal

    snapshot = prepared["snapshot"]
    payload = params.get("payload") if isinstance(params, dict) else None
    through = payload.get("through_message_id") if isinstance(payload, dict) else None
    try:
        state = await asyncio.to_thread(_read_boundary_state, authority, store, ref.session_id, through)
    except (AuthorityRefusal, *MUTATION_GUARD_REFUSALS):
        # Invalid boundary, busy ceiling, or compression lock: skip fork and let commit raise.
        return prepared
    if state is not None and (state.target != snapshot["target"] or state.rollback_active_turn):
        return prepared
    request_id, child = await _child_identity(store, ref, prepared)

    def run():
        return _call_fork(authority, live, store, snapshot, fork, child, through, state, spec_api_mode=spec_api_mode)

    try:
        patch = await asyncio.to_thread(run)
    except Exception:
        logger.warning("delegated runtime fork_session failed", exc_info=True)
        patch = None
    updated = dict(prepared, request_id=request_id, child=child)
    if isinstance(patch, dict) and patch:
        updated["child_model_config"] = dict(patch)
        if state is not None:
            updated["fork_boundary"] = state.to_guard()
    return updated


async def _child_identity(store, ref, prepared) -> tuple[str, str]:
    request_id = prepared.get("request_id")
    child = prepared.get("child")
    if request_id and child:
        return request_id, child
    from persistence.authority.bindings import local_session_id

    saved = await asyncio.to_thread(store.bindings.receipt, ref.session_id)
    request_id = "branch:" + uuid.uuid4().hex
    return request_id, local_session_id(saved.profile_id, saved.principal_id, request_id)


@contextmanager
def _fork_scope(authority, policy):
    """Lightweight scope for ``fork_session`` without starting parent editor MCP servers."""
    from gateway.session_authorities import owner_scope

    if not callable(getattr(policy, "client_env_scope", None)):
        from gateway.session_policy import policy_scope

        with owner_scope(authority), policy_scope(policy, authority=authority):
            yield
        return
    from agent.runtime_cwd import set_session_cwd
    from gateway.session_policy import workspace_ready
    from persistence.core.errors import AuthorityRefusal

    if not workspace_ready(policy):
        raise AuthorityRefusal("workspace_unavailable", field="cwd", detail=policy.cwd)
    with owner_scope(authority), policy.client_env_scope():
        cwd_token = set_session_cwd(policy.cwd)
        try:
            yield
        finally:
            cwd_token.var.reset(cwd_token)


def _call_fork(authority, live, store, snapshot, fork, child, through, state, *, spec_api_mode=None) -> Optional[dict]:
    from gateway.session_policy import restore_policy

    receipt = snapshot["receipt"]
    policy = restore_policy(receipt["policy"])
    route = live.route if live is not None else receipt.get("route")
    cached = getattr(authority.runner, "_cached_agent_for", None)
    resident = cached(route) if (callable(cached) and route) else None
    resident_mode = getattr(resident, "api_mode", None)
    if (isinstance(resident_mode, str) and resident_mode.strip()
            and isinstance(spec_api_mode, str) and spec_api_mode.strip()
            and resident_mode.strip().lower() != spec_api_mode.strip().lower()):
        # Ignore a stale cached agent from a different runtime (e.g., after a follow_profile switch).
        resident = None
    # Normalize an authoritative idle whole-tip selection to None before a single
    # native fork attempt so malformed, empty, reserved-only, or failed responses
    # never trigger a second fork_session call.
    effective_through = None if (state is not None and state.is_whole_tip) else through
    with _fork_scope(authority, policy):
        return _scoped_fork(fork, snapshot, store, resident, policy, child, effective_through)


def _scoped_fork(fork, snapshot, store, resident, policy, child, through):
    from agent.delegated_runtime_fork import accept_fork_patch

    return accept_fork_patch(fork(
        parent_session_id=snapshot["target"],
        child_session_id=child,
        persistence=store,
        agent=resident,
        cwd=getattr(policy, "cwd", None),
        through_message_id=through,
    ))
