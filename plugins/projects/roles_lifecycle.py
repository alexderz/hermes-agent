"""Session reset, open, end, and delete hooks. Branch has no core hook."""

from __future__ import annotations

import logging
import threading
from contextlib import contextmanager
from typing import Any, Iterator

from hermes_sdk import HookContext
from hermes_sdk.hooks import SessionOpened, SessionReset, SessionsDeleted, TurnEnded

from .roles_resolver import (
    _copy_explicit,
    emit_assignments,
    is_fast_excluded,
    resolve_lineage_root,
    sync_branch_carryover_and_refresh,
)
from .roles_store import (
    active_scope,
    get_assignment,
    prune_assignments,
    role_scope,
    scope_or_none,
)

logger = logging.getLogger(__name__)

_CHECKED_SESSIONS: set[tuple[str, str]] = set()
_CHECKED_GUARD = threading.Lock()
_CHECKED_LIMIT = 4096


def _checked_key(session_id: str) -> tuple[str, str]:
    scope = scope_or_none()
    root = str(scope.data_dir) if scope is not None else ""
    return (root, session_id)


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
    scope = scope_or_none()
    sessions = scope.sessions if scope is not None else None
    try:
        old_root = resolve_lineage_root(str(old_sid), sessions=sessions) or str(old_sid)
        new_root = resolve_lineage_root(str(new_sid), sessions=sessions) or str(new_sid)
        entry = get_assignment(old_root)
        if entry is None and logical_session_id:
            entry = get_assignment(str(logical_session_id))
        if entry is not None:
            _copy_explicit(entry, new_root)
    except Exception:
        logger.error("session roles reset carryover failed", exc_info=True)


def on_session_open(
    session_id: str | None = None, *, probe: Any = None, **kwargs: Any
) -> None:
    """Materialize branch carryover and refresh a stale copied prompt before Turn 1."""
    if not session_id:
        return
    scope = scope_or_none()
    sessions = scope.sessions if scope is not None else None
    try:
        sync_branch_carryover_and_refresh(str(session_id), sessions=sessions)
    except Exception:
        logger.error("session roles open carryover failed", exc_info=True)


def on_session_end(
    session_id: str | None = None, *, probe: Any = None, **kwargs: Any
) -> None:
    """One cheap check per session for warm branches that never saw ``on_session_open``."""
    sid = str(session_id or "").strip()
    if not sid:
        return
    if is_fast_excluded(
        {"platform": kwargs.get("platform"), "session_id": sid}, ctx=probe
    ):
        return
    if _end_already_checked(sid):
        return
    scope = scope_or_none()
    sessions = scope.sessions if scope is not None else None
    try:
        synced = sync_branch_carryover_and_refresh(sid, sessions=sessions)
    except Exception:
        logger.error("session roles end carryover failed", exc_info=True)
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
        logger.error("session roles delete prune failed", exc_info=True)
        return
    if removed:
        emit_assignments(removed[0], None)


# ── SDK hook adapters ───────────────────────────────────────────────────────


@contextmanager
def _hook_scope(ctx: Any) -> Iterator[Any]:
    from .roles_tool import SessionProbe

    services = ctx.services
    probe = None
    try:
        probe = SessionProbe(ctx.session)
    except Exception:  # health: allow BLE001 -- a missing session binding skips the probe
        probe = None
    with role_scope(
        services.data_dir,
        services.profile_home,
        sessions=services.sessions,
        llm=services.llm,
        emit=services.events.emit,
        probe=probe,
    ):
        yield probe


def hook_session_reset(ctx: HookContext, event: SessionReset) -> None:
    with _hook_scope(ctx):
        on_session_reset(
            session_id=getattr(event, "session_id", None),
            old_session_id=getattr(event, "old_session_id", None),
            new_session_id=getattr(event, "new_session_id", None),
            reason=getattr(event, "reason", None),
        )


def hook_session_open(ctx: HookContext, event: SessionOpened) -> None:
    with _hook_scope(ctx) as probe:
        on_session_open(
            session_id=getattr(event, "session_id", None),
            probe=probe,
            platform=getattr(event, "platform", ""),
            reason=getattr(event, "reason", ""),
        )


def hook_session_end(ctx: HookContext, event: TurnEnded) -> None:
    with _hook_scope(ctx) as probe:
        on_session_end(
            session_id=getattr(event, "session_id", None),
            probe=probe,
            platform=getattr(event, "platform", None),
            completed=getattr(event, "completed", None),
            failed=getattr(event, "failed", None),
            interrupted=getattr(event, "interrupted", None),
        )


def hook_session_delete(ctx: HookContext, event: SessionsDeleted) -> None:
    with _hook_scope(ctx):
        on_session_delete(
            session_id=getattr(event, "session_id", None),
            deleted_ids=getattr(event, "deleted_ids", None),
            reason=getattr(event, "reason", None),
        )


__all__ = [
    "hook_session_delete",
    "hook_session_end",
    "hook_session_open",
    "hook_session_reset",
    "on_session_delete",
    "on_session_end",
    "on_session_open",
    "on_session_reset",
]
