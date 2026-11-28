"""SRL-08: workers and forks get no role text and cannot mutate assignments."""

from __future__ import annotations

import json

from agent.delegation_context import delegated_child_context
from agent.turn_facade import bind_detached_fork_origin
from persistence.conversation.sessions import SessionLineageKind

from hermes_plugins.session_roles.resolver import render_section
from hermes_plugins.session_roles.service import assign_role, write_role_and_refresh
from hermes_plugins.session_roles.store import OPERATOR_ONLY, get_assignment
from hermes_plugins.session_roles.tool import (
    handle_session_role,
    install,
    require_operator,
)

from helpers import create_session


class Boom:
    def __getattribute__(self, name):
        raise AssertionError(name)


class Ctx:
    def __init__(self, **overrides):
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


def _write(session_id):
    return json.loads(
        handle_session_role(
            {
                "action": "write",
                "name": "reviewer",
                "content": "New text.",
                "auto_icon": False,
            },
            session_id=session_id,
        )
    )


def test_foreground_agent_receives_the_role_and_may_write(db):
    write_role_and_refresh("reviewer", "Look closely.")
    session_id = create_session(db, "chat")
    assign_role(session_id, "reviewer")
    info = {
        "session_id": session_id,
        "conversation_id": session_id,
        "platform": "cli",
        "fork_origin": "background_review",
    }
    text = render_section(info, ctx=Ctx())
    assert "Look closely." in text
    with bind_detached_fork_origin(""):
        written = _write(session_id)
    assert written["ok"] is True


def test_fork_and_delegate_fast_path_skip_the_database(db):
    write_role_and_refresh("reviewer", "secret")
    session_id = create_session(db, "chat")
    assign_role(session_id, "reviewer")
    info = {"session_id": session_id, "conversation_id": session_id, "platform": "cli"}
    with bind_detached_fork_origin("background_review"):
        assert render_section(info, persistence=Boom()) == ""
    with delegated_child_context(session_id):
        assert render_section(info, persistence=Boom()) == ""
    assert (
        render_section(
            info, ctx=Ctx(fork_origin="background_review"), persistence=Boom()
        )
        == ""
    )
    assert (
        render_section(info, ctx=Ctx(in_delegated_child=True), persistence=Boom()) == ""
    )


def test_structural_delegate_is_excluded_even_with_parent_assignment(db):
    write_role_and_refresh("reviewer", "secret")
    create_session(db, "parent")
    assign_role("parent", "reviewer")
    create_session(
        db,
        "child",
        parent_session_id="parent",
        lineage_kind=SessionLineageKind.DELEGATE,
    )
    create_session(
        db,
        "marked",
        parent_session_id="parent",
        model_config={"_delegate_from": "parent"},
    )
    create_session(db, "worker", source="subagent")
    info = {"conversation_id": "parent", "platform": "cli"}
    assert render_section({**info, "session_id": "child"}) == ""
    assert render_section({**info, "session_id": "marked"}) == ""
    assert render_section({**info, "session_id": "worker"}) == ""
    assert "secret" in render_section({**info, "session_id": "parent"})


def test_mutating_tool_actions_are_refused_for_non_operator_callers(db):
    write_role_and_refresh("reviewer", "Look closely.")
    parent = create_session(db, "parent")
    child = create_session(
        db, "child", parent_session_id=parent, lineage_kind=SessionLineageKind.DELEGATE
    )
    group = create_session(db, "group", chat_type="group")
    channel = create_session(db, "channel", chat_type="channel")
    direct = create_session(db, "dm", chat_type="dm")
    private = create_session(db, "private", chat_type="private")
    cron = create_session(db, "cron", source="cron")
    kanban = create_session(db, "kanban", source="kanban")
    tool = create_session(db, "tool", source="tool")
    oneshot = create_session(db, "oneshot", source="oneshot")
    peer = create_session(db, "peer", source="a2a")
    hook = create_session(db, "hook", source="webhook")
    assign_role(parent, "reviewer")

    install(None)
    with bind_detached_fork_origin("background_review"):
        assert _write(parent)["error"] == OPERATOR_ONLY
    with delegated_child_context(child):
        assert _write(parent)["error"] == OPERATOR_ONLY
    for session_id in (child, group, channel, cron, kanban, tool, oneshot, peer, hook):
        assert require_operator(session_id) == OPERATOR_ONLY
        cleared = json.loads(
            handle_session_role(
                {"action": "clear", "session_id": parent}, session_id=session_id
            )
        )
        assert cleared["error"] == OPERATOR_ONLY
    assert get_assignment(parent)["role"] == "reviewer"
    assert require_operator(direct) is None
    assert require_operator(private) is None
    listed = json.loads(handle_session_role({"action": "list"}, session_id=child))
    assert listed["ok"] is True

    install(Ctx(current_cron_execution={"id": "job"}))
    assert _write(direct)["error"] == OPERATOR_ONLY
    install(Ctx(turn_origin="process_notification"))
    assert _write(direct)["error"] == OPERATOR_ONLY
    install(Ctx(session_source="kanban"))
    assert _write(direct)["error"] == OPERATOR_ONLY
    install(Ctx())
    with bind_detached_fork_origin("background_review"):
        assert _write(direct)["ok"] is True
