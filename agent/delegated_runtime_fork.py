"""Fail-soft ``fork_session`` helpers shared by branch surfaces.

A returned patch is merged into the child ``model_config``. ``_branched_from``
always names the parent, never a value the runtime tried to set.
"""

from __future__ import annotations

import json
import logging
import math
from typing import Any, Optional

logger = logging.getLogger(__name__)

# Well under Python's recursion limit. A deeper callback result is dropped
# instead of failing the local branch.
MAX_FORK_PATCH_DEPTH = 32
_RESERVED_FORK_KEYS = frozenset({
    "_branched_from",
    "_fork_after_row_id",
    "_reset_from",
    "_delegate_from",
    "_delegated_compact_pending",
    "_delegated_compact_reservations",
})


def merge_fork_model_config(
    base: Optional[dict[str, Any]], patch: Any, parent_session_id: str,
) -> dict[str, Any]:
    """``base`` plus a runtime patch, with ``_branched_from`` winning."""
    merged = dict(base or {})
    if isinstance(patch, dict):
        for key, value in patch.items():
            if key not in _RESERVED_FORK_KEYS:
                merged[key] = value
    merged["_branched_from"] = parent_session_id
    return merged


def fork_patch(spec: Any, **kwargs: Any) -> Optional[dict[str, Any]]:
    """Call ``spec.fork_session`` if set. Errors are logged and become ``None``."""
    fork = getattr(spec, "fork_session", None) if spec is not None else None
    if not callable(fork):
        return None
    try:
        return accept_fork_patch(fork(**kwargs))
    except Exception:
        logger.warning("delegated runtime fork_session failed", exc_info=True)
        return None


def accept_fork_patch(patch: Any) -> Optional[dict[str, Any]]:
    """A fork patch safe to persist, or ``None``.

    Every dict key must be a string, every number must be finite, and every
    value must be strict JSON. Excessive nesting is dropped here so it never
    reaches Python's recursion limit. ``_branched_from`` is never taken from
    the runtime. A bad patch is a warning and ``None``, never a failed branch.
    """
    try:
        return _accept_fork_patch(patch)
    except Exception:
        logger.warning(
            "delegated runtime fork_session returned a non-serializable patch",
            exc_info=True,
        )
        return None


def _accept_fork_patch(patch: Any) -> Optional[dict[str, Any]]:
    if not isinstance(patch, dict) or not patch:
        return None
    cleaned: dict[str, Any] = {}
    for key, value in patch.items():
        if not isinstance(key, str):
            logger.warning("delegated runtime fork_session returned a non-string key")
            return None
        if key not in _RESERVED_FORK_KEYS:
            cleaned[key] = value
    if not cleaned:
        return None
    if not _strict_json_value(cleaned):
        logger.warning("delegated runtime fork_session returned a non-serializable patch")
        return None
    try:
        encoded = json.dumps(cleaned, allow_nan=False)
        decoded = json.loads(encoded)
    except (TypeError, ValueError, RecursionError):
        logger.warning("delegated runtime fork_session returned a non-serializable patch")
        return None
    if (
        not isinstance(decoded, dict)
        or not all(isinstance(key, str) for key in decoded)
        or decoded != cleaned
    ):
        logger.warning("delegated runtime fork_session returned a non-serializable patch")
        return None
    return decoded


def _strict_json_value(value: Any) -> bool:
    """True when *value* is finite strict JSON no deeper than the cap.

    Dict keys are not stringified. ``NaN`` and infinities are rejected. The
    walk is iterative so a deep callback result cannot raise ``RecursionError``.
    """
    stack = [(value, 1)]
    while stack:
        current, depth = stack.pop()
        if depth > MAX_FORK_PATCH_DEPTH:
            return False
        if current is None or isinstance(current, (str, bool)):
            continue
        if isinstance(current, int):
            continue
        if isinstance(current, float):
            if not math.isfinite(current):
                return False
            continue
        if isinstance(current, list):
            stack.extend((item, depth + 1) for item in current)
            continue
        if isinstance(current, dict):
            for key, item in current.items():
                if not isinstance(key, str):
                    return False
                stack.append((item, depth + 1))
            continue
        return False
    return True


def runtime_spec(api_mode: Any):
    from agent.delegated_runtime import get_delegated_runtime

    return get_delegated_runtime(api_mode)


def _parse_parent_model_config(row: Any) -> Optional[dict[str, Any]]:
    """Parent row's model_config as a dict; None when the row cannot be read honestly."""
    if row is None:
        return None
    if isinstance(row, dict):
        if row.get("model_config_corrupt") is True:
            return None
        value = row.get("model_config")
    else:
        if getattr(row, "model_config_corrupt", False) is True:
            return None
        value = getattr(row, "model_config", None)
    if value is None:
        return {}
    if isinstance(value, str):
        if not value.strip():
            return {}
        try:
            decoded = json.loads(value)
        except (TypeError, ValueError):
            return None
        return decoded if isinstance(decoded, dict) else None
    return dict(value) if isinstance(value, dict) else None


def parent_model_config_sync(store: Any, session_id: Any) -> Optional[dict[str, Any]]:
    """Read a parent session row's model_config through common sync store shapes."""
    if store is None or not isinstance(session_id, str) or not session_id:
        return None
    getter = getattr(store, "get_session", None)
    if not callable(getter):
        sessions = getattr(store, "sessions", None)
        getter = getattr(sessions, "get_session", None) if sessions is not None else None
    if callable(getter):
        try:
            row = getter(session_id)
        except Exception:  # health: allow BLE001 -- arbitrary sync store adapter boundary; unreadable parent fails closed to None
            return None
        return _parse_parent_model_config(row)
    persistence = getattr(store, "persistence", None)
    if persistence is not None and persistence is not store:
        return parent_model_config_sync(persistence, session_id)
    return None


async def parent_model_config_async(store: Any, session_id: Any) -> Optional[dict[str, Any]]:
    """Read a parent session row's model_config through async or sync store shapes."""
    if store is None or not isinstance(session_id, str) or not session_id:
        return None
    aio = getattr(store, "aio", None)
    sessions = getattr(aio, "sessions", None) if aio is not None else None
    getter = getattr(sessions, "get", None) if sessions is not None else None
    if callable(getter):
        try:
            row = await getter(session_id)
        except Exception:  # health: allow BLE001 -- arbitrary async store adapter boundary; unreadable parent fails closed to None
            return None
        return _parse_parent_model_config(row)
    return parent_model_config_sync(store, session_id)


def branch_config_with_parent_projection(
    spec: Any, patch: Any, parent_model_config: Optional[dict[str, Any]],
) -> Optional[dict[str, Any]]:
    """Attach verified parent projection when the runtime declares an assignment key."""
    from agent.delegated_runtime import verified_branch_patch

    key = getattr(spec, "route_assignment_key", None) if spec is not None else None
    if not isinstance(key, str) or not key.strip():
        return patch if isinstance(patch, dict) and patch else None
    if parent_model_config is None:
        from persistence.core.errors import AuthorityRefusal

        raise AuthorityRefusal(
            "route_assignment_unavailable", field="branch",
            detail="The parent session's runtime assignment could not be read.",
        )
    return verified_branch_patch(spec, patch, parent_model_config)


def cli_branch_config(cli, parent_session_id, child_session_id) -> dict[str, Any]:
    """Model config for a standalone CLI branch, including a fail-soft runtime patch."""
    from agent.delegated_runtime import branch_runtime_spec

    config = {
        "max_iterations": cli.max_turns,
        "reasoning_config": cli.reasoning_config,
        "_branched_from": parent_session_id,
    }
    agent = getattr(cli, "agent", None)
    db = getattr(cli, "_session_db", None)
    parent_mc = parent_model_config_sync(db, parent_session_id)
    spec = branch_runtime_spec(
        api_mode=getattr(agent, "api_mode", None) or getattr(cli, "api_mode", None),
        provider=getattr(cli, "provider", None) or getattr(agent, "provider", None),
        base_url=getattr(cli, "base_url", None) or getattr(agent, "base_url", None) or "",
        model=getattr(cli, "model", None),
        parent_model_config=parent_mc,
    )
    if spec is None:
        return merge_fork_model_config(config, None, parent_session_id)
    patch = fork_patch(
        spec, parent_session_id=parent_session_id, child_session_id=child_session_id,
        persistence=db, agent=agent,
    )
    key = getattr(spec, "route_assignment_key", None) if spec is not None else None
    if isinstance(key, str) and key.strip():
        patch = branch_config_with_parent_projection(spec, patch, parent_mc)
    return merge_fork_model_config(config, patch, parent_session_id)
