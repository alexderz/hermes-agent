"""Session reset, open, and delete hooks. Branch has no core hook."""

from __future__ import annotations

import logging
from typing import Any

from .lineage import call_with_persistence, resolve_lineage_root
from .resolver import _copy_explicit, maybe_materialize_carryover
from .store import get_assignment, prune_assignments
from .events import emit_assignments

logger = logging.getLogger(__name__)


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
    if not session_id:
        return
    try:
        maybe_materialize_carryover(str(session_id))
    except Exception:
        logger.error("session-roles open carryover failed", exc_info=True)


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
