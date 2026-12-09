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


def test_delegation_result_wake_may_create_a_session_but_not_rewrite_roles(db, monkeypatch):
    """An operator DM woken by a delegation result may open a tagged session.

    The same wake still cannot write, assign, or clear a role. The default
    ``require_operator`` call stays blocked so existing callers do not widen.
    """
    from hermes_plugins.session_roles import tool as tool_mod

    created = []

    def _create(name, title, **kwargs):
        created.append({"name": name, "title": title, **kwargs})
        return {"ok": True, "session_id": "opened", "title": title, "role": name}

    monkeypatch.setattr(tool_mod, "create_tagged_session", _create)
    write_role_and_refresh("reviewer", "Look closely.")
    direct = create_session(db, "dm", chat_type="dm")
    install(Ctx(turn_origin="delegation_result"))

    assert require_operator(direct) == OPERATOR_ONLY
    assert _write(direct)["error"] == OPERATOR_ONLY
    assigned = json.loads(
        handle_session_role(
            {"action": "set", "name": "reviewer", "session_id": direct},
            session_id=direct,
        )
    )
    cleared = json.loads(
        handle_session_role(
            {"action": "clear", "session_id": direct}, session_id=direct
        )
    )
    assert assigned["error"] == OPERATOR_ONLY
    assert cleared["error"] == OPERATOR_ONLY
    assert created == []
    assert get_assignment(direct) is None

    opened = json.loads(
        handle_session_role(
            {"action": "create_session", "name": "reviewer", "title": "Specialist"},
            session_id=direct,
        )
    )
    assert opened["ok"] is True
    assert opened["session_id"] == "opened"
    assert len(created) == 1
    assert created[0]["name"] == "reviewer"
    assert created[0]["title"] == "Specialist"


def test_delegation_result_create_fails_closed_without_a_direct_row(db, monkeypatch):
    """A delegation-result wake needs a persisted dm or private row.

    A normal interactive turn still allows a missing row or an unset chat type.
    """
    from types import SimpleNamespace

    from gateway.session_context import _SESSION_TURN_EVENT

    created = _stub_create(monkeypatch)
    unset = create_session(db, "unset")
    blank = create_session(db, "blank", chat_type="")
    group = create_session(db, "grouped", chat_type="group")
    direct = create_session(db, "dm", chat_type="dm")
    private = create_session(db, "private", chat_type="private")

    install(Ctx())
    assert require_operator("missing-row") is None
    assert require_operator(unset) is None
    assert require_operator(blank) is None
    assert _create_call("missing-row")["ok"] is True
    assert _create_call(unset)["ok"] is True
    assert _create_call(blank)["ok"] is True
    assert require_operator(group) == OPERATOR_ONLY

    install(Ctx(turn_origin="delegation_result"))
    for session_id in ("missing-row", unset, blank, group):
        assert require_operator(session_id, allow_delegation_result=True) == OPERATOR_ONLY
        refused = _create_call(session_id)
        assert refused["error"] == OPERATOR_ONLY
    assert _create_call(direct)["ok"] is True
    assert _create_call(private)["ok"] is True

    install(None)
    token = _SESSION_TURN_EVENT.set(
        SimpleNamespace(turn_origin=lambda: "delegation_result")
    )
    try:
        assert require_operator("missing-row", allow_delegation_result=True) == OPERATOR_ONLY
        assert _create_call("missing-row")["error"] == OPERATOR_ONLY
        assert _create_call(unset)["error"] == OPERATOR_ONLY
    finally:
        _SESSION_TURN_EVENT.reset(token)
    assert len(created) == 5


def _stub_create(monkeypatch):
    from hermes_plugins.session_roles import tool as tool_mod

    created = []

    def _create(name, title, **kwargs):
        created.append({"name": name, "title": title, **kwargs})
        return {"ok": True, "session_id": "opened", "title": title, "role": name}

    monkeypatch.setattr(tool_mod, "create_tagged_session", _create)
    return created


def _create_call(session_id):
    return json.loads(
        handle_session_role(
            {"action": "create_session", "name": "reviewer", "title": "Specialist"},
            session_id=session_id,
        )
    )


def test_other_wake_origins_still_refuse_create_session(db, monkeypatch):
    created = _stub_create(monkeypatch)
    direct = create_session(db, "dm", chat_type="dm")
    for origin in ("process_notification", "kanban_wake", "future_wake", "Delegation_Result"):
        install(Ctx(turn_origin=origin))
        refused = _create_call(direct)
        assert refused["error"] == OPERATOR_ONLY
        assert require_operator(direct, allow_delegation_result=True) == OPERATOR_ONLY
    assert created == []
    assert get_assignment(direct) is None


def test_delegation_result_still_refuses_non_operator_sessions(db, monkeypatch):
    created = _stub_create(monkeypatch)
    parent = create_session(db, "parent", chat_type="dm")
    blocked = {
        "child": create_session(
            db,
            "child",
            parent_session_id=parent,
            lineage_kind=SessionLineageKind.DELEGATE,
            chat_type="dm",
        ),
        "marked": create_session(
            db,
            "marked",
            parent_session_id=parent,
            model_config={"_delegate_from": "parent"},
            chat_type="dm",
        ),
        "worker": create_session(db, "worker", source="subagent", chat_type="dm"),
        "group": create_session(db, "group", chat_type="group"),
        "channel": create_session(db, "channel", chat_type="channel"),
        "cron": create_session(db, "cron", source="cron", chat_type="dm"),
        "kanban": create_session(db, "kanban", source="kanban", chat_type="dm"),
        "tool": create_session(db, "tool", source="tool", chat_type="dm"),
        "oneshot": create_session(db, "oneshot", source="oneshot", chat_type="dm"),
        "peer": create_session(db, "peer", source="a2a", chat_type="dm"),
        "hook": create_session(db, "hook", source="webhook", chat_type="dm"),
    }
    install(Ctx(turn_origin="delegation_result"))
    for session_id in blocked.values():
        assert require_operator(session_id, allow_delegation_result=True) == OPERATOR_ONLY
        assert _create_call(session_id)["error"] == OPERATOR_ONLY
    assert created == []


def test_delegation_result_context_probes_still_refuse_create_session(db, monkeypatch):
    created = _stub_create(monkeypatch)
    direct = create_session(db, "dm", chat_type="dm")
    contexts = (
        Ctx(turn_origin="delegation_result", in_delegated_child=True),
        Ctx(turn_origin="delegation_result", fork_origin="background_review"),
        Ctx(turn_origin="delegation_result", current_cron_execution={"id": "job"}),
        Ctx(turn_origin="delegation_result", session_source="kanban"),
        Ctx(turn_origin="delegation_result", session_source="tool"),
        Ctx(turn_origin="delegation_result", session_source="oneshot"),
        Ctx(turn_origin="delegation_result", session_source="a2a"),
    )
    for ctx in contexts:
        install(ctx)
        assert require_operator(direct, allow_delegation_result=True) == OPERATOR_ONLY
        assert _create_call(direct)["error"] == OPERATOR_ONLY
    assert created == []
    assert get_assignment(direct) is None


def test_delegation_result_database_error_fails_closed(db, monkeypatch):
    from hermes_plugins.session_roles import tool as tool_mod

    created = _stub_create(monkeypatch)
    direct = create_session(db, "dm", chat_type="dm")

    def _boom(*_args, **_kwargs):
        raise RuntimeError("db down")

    monkeypatch.setattr(tool_mod, "call_with_persistence", _boom)
    install(Ctx(turn_origin="delegation_result"))
    assert require_operator(direct, allow_delegation_result=True) == OPERATOR_ONLY
    assert _create_call(direct)["error"] == OPERATOR_ONLY
    assert created == []


def test_delegation_result_without_installed_ctx_uses_the_turn_contextvar(db, monkeypatch):
    from types import SimpleNamespace

    from gateway.session_context import _SESSION_TURN_EVENT

    created = _stub_create(monkeypatch)
    direct = create_session(db, "private", chat_type="private")
    bare = create_session(db, "bare")
    install(None)
    token = _SESSION_TURN_EVENT.set(
        SimpleNamespace(turn_origin=lambda: "delegation_result")
    )
    try:
        assert require_operator(direct) == OPERATOR_ONLY
        assert require_operator(direct, allow_delegation_result=True) is None
        opened = _create_call(direct)
        assert opened["ok"] is True
        assert _create_call(bare)["error"] == OPERATOR_ONLY
        _SESSION_TURN_EVENT.set(
            SimpleNamespace(turn_origin=lambda: "process_notification")
        )
        assert _create_call(direct)["error"] == OPERATOR_ONLY
    finally:
        _SESSION_TURN_EVENT.reset(token)
    assert len(created) == 1
