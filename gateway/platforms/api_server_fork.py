"""POST /api/sessions/{id}/fork: optional delegated ``fork_session`` before the child row."""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Optional

logger = logging.getLogger(__name__)


async def create_forked_session(adapter, sessions, store, source, source_id, fork_id) -> None:
    """Create the child row, merging a runtime fork patch when the source is delegated.

    Callers validate ``fork_id`` before this runs. The child row is created
    before the source is ended, so a failed create never leaves the source
    ended with no fork. The branch marker is written on the child row; a
    timestamp fallback is not enough to keep the fork listable.
    """
    from persistence.conversation.sessions import NewSession, SessionLineageKind

    patch = await fork_patch_for_source(source, source_id, fork_id, store)
    config = None
    if isinstance(patch, dict) and patch:
        config = {key: value for key, value in patch.items() if key != "_branched_from"}
    await sessions.create(NewSession(
        session_id=fork_id, source="api_server", model=source.get("model"),
        system_prompt=source.get("system_prompt"), parent_session_id=source_id,
        lineage_kind=SessionLineageKind.BRANCH, model_config=config))


async def fork_patch_for_source(source, source_id, fork_id, store) -> Optional[dict[str, Any]]:
    """The runtime's model_config patch, or None. A fork error does not fail the HTTP fork."""
    from agent.delegated_runtime import branch_runtime_spec, route_hints_from_model_config
    from agent.delegated_runtime_fork import (
        _parse_parent_model_config,
        branch_config_with_parent_projection,
        fork_patch,
        parent_model_config_async,
    )
    from persistence.core.errors import AuthorityRefusal

    source_mc_present = (
        isinstance(source, dict) and "model_config" in source and source.get("model_config") is not None
    )
    if source_mc_present:
        parent_mc = _parse_parent_model_config(source)
        if parent_mc is None:
            parent_mc = await parent_model_config_async(store, source_id)
    else:
        parent_mc = await parent_model_config_async(store, source_id)
    source_config = (
        source.get("model_config")
        if isinstance(source, dict) and isinstance(source.get("model_config"), dict)
        else {}
    )
    hint_config = source_config if source_config else (parent_mc if isinstance(parent_mc, dict) else {})
    hints = route_hints_from_model_config(hint_config)
    source_provider = source.get("provider") if isinstance(source, dict) else None
    model = source.get("model") if isinstance(source, dict) else None
    spec = branch_runtime_spec(
        provider=source_provider, model=model, parent_model_config=hint_config,
    )
    if spec is None and not hints.get("provider") and not hints.get("api_mode"):
        # Legacy/model-only source: resolve the profile default runtime; a failed resolver
        # cannot prove the route is non-delegated, so an unreadable parent fails closed.
        try:
            resolved = _api_mode(source, hint_config=hint_config)
        except Exception:  # health: allow BLE001 -- provider resolver is an extension boundary; any failure must fail closed or fall back to the parent-row route
            if parent_mc is None:
                raise AuthorityRefusal(
                    "route_assignment_unavailable", field="branch",
                    detail="The parent session's runtime could not be resolved.",
                ) from None
            resolved = None
        if resolved:
            spec = branch_runtime_spec(
                api_mode=resolved, provider=source_provider, model=model,
                parent_model_config=hint_config,
            )
    if spec is None:
        return None
    key = getattr(spec, "route_assignment_key", None)
    has_key = isinstance(key, str) and key.strip()
    if spec.fork_session is None and not has_key:
        return None
    patch = None
    if spec.fork_session is not None:
        def run():
            return fork_patch(
                spec, parent_session_id=source_id, child_session_id=fork_id, persistence=store,
            )

        try:
            patch = await asyncio.to_thread(run)
        except Exception:
            logger.warning("delegated runtime fork_session failed", exc_info=True)
            patch = None
    if has_key:
        patch = branch_config_with_parent_projection(spec, patch, parent_mc)
    return patch


def _api_mode(source: Any, *, hint_config: Any = None) -> Optional[str]:
    from agent.delegated_runtime import route_hints_from_model_config

    config = source.get("model_config") if isinstance(source, dict) else None
    if not isinstance(config, dict):
        config = hint_config if isinstance(hint_config, dict) else {}
    hints = route_hints_from_model_config(config)
    mode = hints.get("api_mode", "")
    if mode:
        return mode
    provider = hints.get("provider", "")
    model = source.get("model") if isinstance(source, dict) else None
    if not provider and not model:
        return None
    from gateway.platforms.api_server import _resolve_request_runtime_agent_kwargs

    runtime = _resolve_request_runtime_agent_kwargs(provider or "", model)
    resolved = runtime.get("api_mode") if isinstance(runtime, dict) else None
    return resolved.strip() if isinstance(resolved, str) and resolved.strip() else None
