"""Session reset, open, end, and delete hooks. Branch has no core hook."""

from __future__ import annotations

import logging
import threading
from typing import Any

from .events import emit_assignments
from .lineage import call_with_persistence, resolve_lineage_root
from .resolver import (
    _copy_explicit,
    is_fast_excluded,
    sync_branch_carryover_and_refresh,
)
from .store import get_assignment, plugin_root, prune_assignments

logger = logging.getLogger(__name__)

_CHECKED_SESSIONS: set[tuple[str, str]] = set()
_CHECKED_GUARD = threading.Lock()
_CHECKED_LIMIT = 4096


def _checked_key(session_id: str) -> tuple[str, str]:
    return (str(plugin_root()), session_id)


def _end_already_checked(session_id: str) -> bool:
    """True when this profile already finished an end check for ``session_id``."""
    with _CHECKED_GUARD:
        return _checked_key(session_id) in _CHECKED_SESSIONS


def _record_checked(session_id: str) -> None:
    """Remember a session whose end-of-turn sync completed."""
    key = _checked_key(session_id)
    with _CHECKED_GUARD:
        if key in _CHECKED_SESSIONS:
            return
        if len(_CHECKED_SESSIONS) >= _CHECKED_LIMIT:
            _CHECKED_SESSIONS.clear()
        _CHECKED_SESSIONS.add(key)


def on_session_reset(
    session_id: str | None = None,
    old_session_id: str | None = None,
    new_session_id: str | None = None,
    logical_session_id: str | None = None,
    **kwargs: Any,
) -> None:
    """Carry an explicit role onto the new root only. Viewer close is a no-op."""
    old_sid = old_session_id
    new_sid = new_session_id or session_id
    if not old_sid or not new_sid or old_sid == new_sid:
        return

    def work(db: Any) -> None:
        old_root = resolve_lineage_root(str(old_sid), persistence=db)
        new_root = resolve_lineage_root(str(new_sid), persistence=db)
        entry = get_assignment(old_root)
        if entry is None and logical_session_id:
            entry = get_assignment(str(logical_session_id))
        if entry is not None:
            _copy_explicit(entry, new_root)

    try:
        call_with_persistence(work, None)
    except Exception:
        logger.error("session-roles reset carryover failed", exc_info=True)


def on_session_open(session_id: str | None = None, **kwargs: Any) -> None:
    """Materialize branch carryover and refresh a stale copied prompt before Turn 1."""
    if not session_id:
        return
    try:
        sync_branch_carryover_and_refresh(str(session_id))
    except Exception:
        logger.error("session-roles open carryover failed", exc_info=True)


def on_session_end(session_id: str | None = None, **kwargs: Any) -> None:
    """One cheap check per session for warm branches that never saw ``on_session_open``.

    CLI, messaging, and API ``/branch`` replay the parent's copied system prompt
    on Turn 1. This hook materializes the child assignment and, when that copy
    is stale, schedules a rebuild for Turn 2+. The session is recorded only
    after that sync succeeds, so a transient persistence failure retries next
    turn. Repeat turns after a success do no database work.
    """
    sid = str(session_id or "").strip()
    if not sid:
        return
    if is_fast_excluded({"platform": kwargs.get("platform"), "session_id": sid}):
        return
    if _end_already_checked(sid):
        return
    try:
        synced = sync_branch_carryover_and_refresh(sid)
    except Exception:
        logger.error("session-roles end carryover failed", exc_info=True)
        return
    if synced:
        _record_checked(sid)


def on_session_delete(
    session_id: str | None = None,
    deleted_ids: list[str] | None = None,
    reason: str | None = None,
    **kwargs: Any,
) -> None:
    if reason == "archive":
        return
    ids = [str(item) for item in deleted_ids] if deleted_ids else []
    if not ids and session_id:
        ids = [str(session_id)]
    try:
        removed = prune_assignments(ids)
    except Exception:
        logger.error("session-roles delete prune failed", exc_info=True)
        return
    if removed:
        emit_assignments(removed[0], None)
