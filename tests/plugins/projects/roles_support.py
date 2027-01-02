"""Shared helpers for the ported session-role behavior tests."""

from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Iterator

from hermes_sdk import CreatedSession
from persistence.conversation.messages import NewMessage
from persistence.conversation.sessions import NewSession, SessionLineageKind

from plugins.projects.roles_store import role_scope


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


def open_profile_persistence(home: Path):
    from persistence_assembly import open_persistence, profile_scope

    return open_persistence(profile_scope(home=Path(home)), eager=True)


class DbSessions:
    """SessionReader adapter over a test's real persistence handle."""

    def __init__(self, db: Any) -> None:
        self.db = db
        self.created_result: dict[str, Any] | None = None
        self.refresh_calls: list[str] = []

    def get_meta(self, session_id: str) -> Any:
        from persistence.core.identity import SessionId

        target = SessionId(session_id)
        record = self.db.sessions.get(target)
        if record is None:
            return None
        try:
            chain = self.db.lineage.lineage(target)
        except Exception:
            chain = ()
        root = str(chain[0]) if chain else str(target)
        if root == str(target):
            try:
                rotated = self.db.lineage.tool_rotation_root(target)
            except Exception:
                rotated = None
            if rotated and str(rotated) != str(target):
                root = str(rotated)
        try:
            tip_value = self.db.lineage.tip(target)
            tip = str(tip_value) if tip_value else str(target)
        except Exception:
            tip = str(target)
        kind = getattr(record, "lineage_kind", None)
        config = getattr(record, "model_config", None) or {}
        return SimpleNamespace(
            session_id=str(record.session_id),
            source=str(getattr(record, "source", "") or ""),
            title=getattr(record, "title", None),
            cwd=getattr(record, "cwd", None),
            chat_type=getattr(record, "chat_type", None),
            system_prompt=getattr(record, "system_prompt", None),
            branched_from=(
                str(record.branched_from) if getattr(record, "branched_from", None) else None
            ),
            reset_from=(
                str(record.reset_from) if getattr(record, "reset_from", None) else None
            ),
            parent_session_id=(
                str(record.parent_session_id)
                if getattr(record, "parent_session_id", None)
                else None
            ),
            lineage_kind=str(getattr(kind, "value", None) or kind or "none"),
            model_config=dict(config) if isinstance(config, dict) else {},
            lineage_root=root,
            tip=tip,
            message_count=int(getattr(record, "message_count", 0) or 0),
        )

    def lineage(self, session_id: str) -> tuple[str, ...]:
        from persistence.core.identity import SessionId

        return tuple(str(sid) for sid in self.db.lineage.rotation_lineage(SessionId(session_id)))

    def chain(self, session_id: str) -> tuple[str, ...]:
        from persistence.core.identity import SessionId

        return tuple(str(sid) for sid in self.db.lineage.chain(SessionId(session_id)))

    def sibling_chains(self, profile_home: str, session_ids: list[str]) -> dict[str, str]:
        from hermes_cli.plugin_sdk.sessions import sibling_chains

        return dict(sibling_chains(profile_home, session_ids))

    def request_prompt_refresh(self, session_id: str) -> int:
        from persistence.core.identity import SessionId

        self.refresh_calls.append(session_id)
        return int(self.db.sessions.request_prompt_refresh(SessionId(session_id)))

    def resolve_session(self, token: str) -> str | None:
        found = self.db.sessions.resolve_id(token)
        if found is None:
            found = self.db.sessions.resolve_by_title(token)
        return str(found) if found is not None else None

    def create_session(
        self, *, title: str, cwd=None, model=None, provider=None, request_id=None
    ) -> CreatedSession:
        if self.created_result is not None:
            return CreatedSession(
                session_id=str(self.created_result.get("session_id") or ""),
                stored_session_id=self.created_result.get("stored_session_id"),
                available=bool(
                    self.created_result.get("available", True)
                    and (self.created_result.get("session_id") or self.created_result.get("stored_session_id"))
                ),
            )
        return CreatedSession(session_id="", stored_session_id=None, available=False)


class FakeProbe:
    def __init__(self, **overrides: Any):
        self._values = {
            "in_delegated_child": False,
            "fork_origin": "",
            "current_cron_execution": None,
            "turn_origin": None,
            "session_source": "",
        }
        self._values.update(overrides)

    def in_delegated_child(self):
        return self._values["in_delegated_child"]

    def fork_origin(self):
        return self._values["fork_origin"]

    def current_cron_execution(self):
        return self._values["current_cron_execution"]

    def turn_origin(self):
        return self._values["turn_origin"]

    def session_source(self):
        return self._values["session_source"]


@contextmanager
def home_scope(home: Path) -> Iterator[DbSessions]:
    """Bind role storage and a persistence handle to one profile home."""
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override

    token = set_hermes_home_override(Path(home))
    handle = open_profile_persistence(Path(home))
    sessions = DbSessions(handle)
    try:
        with role_scope(
            Path(home) / "plugin-data" / "projects",
            Path(home),
            sessions=sessions,
            emit=lambda _event, _payload: None,
        ):
            yield sessions
    finally:
        handle.close()
        reset_hermes_home_override(token)
