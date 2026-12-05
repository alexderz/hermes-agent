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
    from agent.delegated_runtime_fork import fork_patch, runtime_spec

    spec = runtime_spec(_api_mode(source))
    if spec is None or spec.fork_session is None:
        return None

    def run():
        return fork_patch(
            spec, parent_session_id=source_id, child_session_id=fork_id, persistence=store,
        )

    try:
        return await asyncio.to_thread(run)
    except Exception:
        logger.warning("delegated runtime fork_session failed", exc_info=True)
        return None


def _api_mode(source: Any) -> Optional[str]:
    config = source.get("model_config") if isinstance(source, dict) else None
    if not isinstance(config, dict):
        config = {}
    mode = config.get("api_mode")
    if isinstance(mode, str) and mode.strip():
        return mode.strip()
    provider = config.get("provider") if isinstance(config.get("provider"), str) else ""
    model = source.get("model") if isinstance(source, dict) else None
    if not provider and not model:
        return None
    try:
        from gateway.platforms.api_server import _resolve_request_runtime_agent_kwargs

        runtime = _resolve_request_runtime_agent_kwargs(provider or "", model)
    except Exception:
        logger.warning("fork runtime resolution failed", exc_info=True)
        return None
    resolved = runtime.get("api_mode") if isinstance(runtime, dict) else None
    return resolved.strip() if isinstance(resolved, str) and resolved.strip() else None
