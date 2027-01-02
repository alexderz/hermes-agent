"""Parent binding snapshot helpers for detached background-review forks.

Read-only extraction of the parent row's delegated-runtime binding for a fork that has no
store or parent pointer. Kept out of ``agent.background_review`` so that module stays under its
file-length cap.
"""
from __future__ import annotations

import copy
from typing import Any, Optional


def _delegated_parent_binding_key(agent: Any) -> Optional[str]:
    """The model_config key the parent's delegated runtime owns, or None for other routes."""
    from agent.delegated_runtime import get_delegated_runtime

    mode = getattr(agent, "api_mode", None)
    if not mode:
        try:
            from providers import get_provider_profile

            profile = get_provider_profile(str(getattr(agent, "provider", "") or ""))
            mode = getattr(profile, "api_mode", None) if profile is not None else None
        except Exception:  # health: allow BLE001 -- provider profile lookup is a plugin extension boundary; unknown provider means no delegated key
            mode = None
    spec = get_delegated_runtime(mode)
    key = getattr(spec, "route_assignment_key", None) if spec is not None else None
    return key if isinstance(key, str) and key else None


def read_parent_model_config_snapshot(
    agent: Any, key: str,
) -> tuple[dict[str, Any], bool]:
    """Read the parent row's binding for *key*; ``(snapshot, read_failed)``.

    Only the named runtime key is copied (unrelated private model_config fields stay out).
    A failed or corrupt lookup reports ``read_failed=True`` so the delegated path can refuse
    instead of silently treating an unreadable binding as a legacy unbound parent.
    """
    sid = getattr(agent, "session_id", None)
    if not isinstance(sid, str) or not sid.strip():
        return {}, True
    from persistence.conversation.sessions import is_corrupt_model_config, parse_model_config

    def selected(model_config: Any) -> dict[str, Any]:
        if isinstance(model_config, dict) and key in model_config:
            return {key: copy.deepcopy(model_config[key])}
        return {}

    persistence = getattr(agent, "persistence", None)
    sessions = getattr(persistence, "sessions", None)
    if sessions is not None and callable(getattr(sessions, "get", None)):
        try:
            record = sessions.get(sid)
        except Exception:  # health: allow BLE001 -- arbitrary parent store adapter boundary; failed read marks the snapshot unreadable
            return {}, True
        if record is None:
            return {}, False
        if getattr(record, "model_config_corrupt", False) is True:
            return {}, True
        value = getattr(record, "model_config", None)
        if isinstance(value, dict):
            return selected(value), False
        if value is None:
            return {}, False
        return {}, True
    db = getattr(agent, "_session_db", None)
    if db is not None and callable(getattr(db, "get_session", None)):
        try:
            row = db.get_session(sid)
        except Exception:  # health: allow BLE001 -- arbitrary legacy session-db boundary; failed read marks the snapshot unreadable
            return {}, True
        if row is None:
            return {}, False
        if not isinstance(row, dict):
            return {}, True
        raw = row.get("model_config")
        if is_corrupt_model_config(raw):
            return {}, True
        return selected(parse_model_config(raw)), False
    return {}, True
