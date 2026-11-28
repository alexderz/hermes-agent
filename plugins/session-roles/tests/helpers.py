"""Shared session fixtures for session-roles behavior tests."""

from __future__ import annotations

from persistence.conversation.messages import NewMessage
from persistence.conversation.sessions import NewSession, SessionLineageKind


def create_session(db, session_id, **kwargs):
    source = kwargs.pop("source", "cli")
    db.sessions.create(NewSession(session_id=session_id, source=source, **kwargs))
    return session_id


def add_user_message(db, session_id, content="hello"):
    db.messages.append(session_id, NewMessage(role="user", content=content))


def compression_pair(db, root="root", tip="tip", prompt="FROZEN"):
    create_session(db, root, system_prompt=prompt)
    db.sessions.end(root, "compression")
    create_session(db, tip, parent_session_id=root, system_prompt=prompt)
    return root, tip


def branch_child(db, parent, child, kind=SessionLineageKind.BRANCH):
    create_session(db, parent)
    create_session(db, child, parent_session_id=parent, lineage_kind=kind)
    return parent, child
