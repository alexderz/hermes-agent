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


def _claim_end_check(session_id: str) -> bool:
    """Return True the first time this profile sees ``session_id`` at turn end."""
    key = (str(plugin_root()), session_id)
    with _CHECKED_GUARD:
        if key in _CHECKED_SESSIONS:
            return False
        if len(_CHECKED_SESSIONS) >= _CHECKED_LIMIT:
            _CHECKED_SESSIONS.clear()
        _CHECKED_SESSIONS.add(key)
        return True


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
    is stale, schedules a rebuild for Turn 2+. Repeat turns do no database work.
    """
    sid = str(session_id or "").strip()
    if not sid:
        return
    if is_fast_excluded({"platform": kwargs.get("platform"), "session_id": sid}):
        return
    if not _claim_end_check(sid):
        return
    try:
        sync_branch_carryover_and_refresh(sid)
    except Exception:
        logger.error("session-roles end carryover failed", exc_info=True)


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
