"""Attach a delegated runtime's fork patch to a branch prepare result.

Exact retries (a receipt with no snapshot) are left alone. A fork error never
fails the branch. The child id passed to the runtime is the id the receipt
transaction will publish.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from typing import Any, Optional

logger = logging.getLogger(__name__)


async def attach_delegated_fork(authority, ref, live, store, params, prepared, prepare_only):
    """Return ``prepared``, plus fork ids and ``child_model_config`` when a runtime forks."""
    spec = _spec_for_live(authority, live)
    fork = getattr(spec, "fork_session", None) if spec is not None else None
    if not callable(fork):
        return prepared
    # ``None`` means the branch has not been prepared yet. That is not an exact
    # retry: a receipt is a dict without a snapshot, and only that may return early.
    if prepared is None:
        prepared = await prepare_only()
    if not isinstance(prepared, dict) or "snapshot" not in prepared:
        return prepared
    return await _invoke(authority, ref, live, store, params, prepared, fork)


def _spec_for_live(authority, live):
    if live is None:
        return None
    resolve = getattr(getattr(authority, "runner", None), "_resolve_session_agent_runtime", None)
    if not callable(resolve):
        return None
    try:
        _model, runtime = resolve(source=live.source, session_key=live.route)
    except Exception:
        logger.warning("delegated fork runtime resolution failed", exc_info=True)
        return None
    from agent.delegated_runtime import get_delegated_runtime

    return get_delegated_runtime((runtime or {}).get("api_mode"))


async def _invoke(authority, ref, live, store, params, prepared, fork):
    request_id, child = await _child_identity(store, ref, prepared)
    snapshot = prepared["snapshot"]

    def run():
        return _call_fork(authority, live, store, params, snapshot, fork, child)

    try:
        patch = await asyncio.to_thread(run)
    except Exception:
        logger.warning("delegated runtime fork_session failed", exc_info=True)
        patch = None
    updated = dict(prepared, request_id=request_id, child=child)
    if isinstance(patch, dict) and patch:
        updated["child_model_config"] = dict(patch)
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


def _call_fork(authority, live, store, params, snapshot, fork, child) -> Optional[dict]:
    from gateway.session_policy import policy_scope, restore_policy

    policy = restore_policy(snapshot["receipt"]["policy"])
    cached = getattr(authority.runner, "_cached_agent_for", None)
    resident = cached(live.route) if callable(cached) else None
    payload = params.get("payload") if isinstance(params, dict) else None
    through = payload.get("through_message_id") if isinstance(payload, dict) else None
    with policy_scope(policy, authority=authority):
        return _scoped_fork(fork, snapshot, store, resident, policy, child, through)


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
