"""Shared validation for explicit project-owner session designation commands."""
from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path

from hermes_constants import get_hermes_home

OWNER_DIRECT_CHATS = frozenset({"dm", "private"})


@contextmanager
def session_reader(home):
    from persistence_assembly import open_persistence_reader, profile_scope, store_exists

    scope = profile_scope(home=Path(home))
    if not store_exists(scope):
        yield None
        return
    with open_persistence_reader(home) as reader:
        yield reader


def owner_session_facts(session_id: str, home=None):
    """Return ``(row, error)`` for an active original own-root host-owner session."""
    from gateway.owner_identity import host_owner_subject, same_owner

    sid = str(session_id or "").strip()
    if not sid:
        return None, "a session id is required"
    home = get_hermes_home() if home is None else Path(home)
    with session_reader(home) as reader:
        if reader is None:
            return None, "the session store is unavailable"
        if not reader.sessions.owns_session(sid):
            return None, "this session is not an active member of this profile"
        row = reader.sessions.get(sid)
        if row is None:
            return None, "this session is not an active member of this profile"
        if row.ended_at is not None:
            return None, "this session has ended"
        if not same_owner(row.user_id, host_owner_subject()):
            return None, "this session is not owned by the host owner"
        source = str(row.source or "").strip().lower()
        from gateway.command_identity import is_disallowed_identity_source
        if is_disallowed_identity_source(source, getattr(row, "created_source", None)):
            return None, "automation, worker and cron sessions cannot be project owner"
        if str(row.chat_type or "").strip().lower() not in OWNER_DIRECT_CHATS:
            return None, "project owner must be a direct session"
        kind = getattr(row.lineage_kind, "value", str(row.lineage_kind or "none"))
        config = row.model_config if isinstance(row.model_config, dict) else {}
        if (kind != "none" or row.branched_from or row.reset_from
                or config.get("_delegate_from")):
            return None, "a branch, reset or delegated session cannot be project owner"
    return row, ""


def owner_project_membership_error(home, row, project_id: str) -> str:
    """The session must be explicitly assigned to the active project of this profile."""
    from hermes_cli import projects_db as pdb

    if not pdb.is_active_project_id(home, project_id):
        return "unknown or archived project for this profile"
    raw_project = getattr(row, "project_id", None)
    if raw_project is None:
        return "this session has no explicit project membership (auto)"
    if raw_project == "":
        return "this session's project membership is detached"
    if raw_project != project_id:
        return "this session is not explicitly assigned to this project"
    return ""
