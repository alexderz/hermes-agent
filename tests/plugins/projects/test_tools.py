"""Projects SDK tool wrappers over the runtime service (including default intercom path)."""

from __future__ import annotations

import json
from types import SimpleNamespace

from plugins.projects import plugin as projects_plugin
from plugins.projects.runtime import forget_runtime
from plugins.projects.tools import project_thread, project_turn_in, project_work


class _FakeTools:
    def __init__(self):
        self.calls = []

    def call(self, name, args):
        self.calls.append((name, dict(args)))
        if args.get("action") == "send":
            return json.dumps({"ok": True, "admission_id": "adm-1", "message_id": "msg-1"})
        return json.dumps({"outcome": "proven_not_found"})


def _call(session_id, data_dir, tools, completion_sink):
    services = SimpleNamespace(
        data_dir=data_dir,
        sessions=SimpleNamespace(lineage=lambda sid: (sid,)),
        session=SimpleNamespace(inject=lambda text: True),
        tools=tools,
    )
    return SimpleNamespace(
        session_id=session_id,
        services=services,
        request_turn_completion=completion_sink,
    )


def test_plugin_declaration_exposes_projects_and_role_surface():
    declarations = projects_plugin.declarations()
    assert declarations["provides_tools"] == [
        "project_role",
        "project_thread",
        "project_turn_in",
        "project_work",
        "session_role",
    ]
    assert declarations["provides_hooks"] == [
        "on_session_delete",
        "on_session_end",
        "on_session_open",
        "on_session_reset",
        "post_llm_call",
        "pre_llm_call",
    ]
    tools = {tool.name: tool for tool in projects_plugin.tools}
    assert tools["project_turn_in"].never_parallel is True
    assert tools["project_work"].never_parallel is False
    assert tools["project_thread"].never_parallel is False
    assert tools["project_role"].deferrable is False
    assert tools["session_role"].deferrable is False


def test_tools_wire_work_turn_in_thread_actions_and_intercom_transport(tmp_path):
    data_dir = tmp_path / "plugin-data" / "projects"
    forget_runtime(data_dir)
    tools = _FakeTools()
    completions = []

    def sink(text, *, reason="tool_completed_turn"):
        completions.append((text, reason))
        return True

    owner = _call("owner", data_dir, tools, sink)
    builder = _call("builder", data_dir, tools, sink)

    assigned = project_work(
        owner, action="assign", project_id="p1", assignment_id="a1",
        assignee_root="builder", outcome="fix bug",
    )
    assert assigned["ok"] is True and assigned["attempt"] == 1

    turned = project_turn_in(builder, outcome="Fixed and verified.", idempotency_key="k1")
    assert turned["ok"] is True
    assert turned["saved"] is True and turned["submission_saved"] is True
    assert turned["delivered"] is True
    assert turned["turn_ended"] is True
    assert completions == [("Fixed and verified.", "tool_completed_turn")]
    [intercom_call] = tools.calls
    assert intercom_call[0] == "intercom"
    assert intercom_call[1]["action"] == "send"
    assert intercom_call[1]["delivery"] == "queue"
    assert intercom_call[1]["to"] == "owner"
    assert intercom_call[1]["key"] == turned["submission_id"]
    assert intercom_call[1]["unless_closed_by_user"] is True

    disposed = project_work(
        owner, action="dispose", submission_id=turned["submission_id"], disposition="accept_close",
    )
    assert disposed["ok"] is True and disposed["disposition"] == "accepted"

    status = project_work(owner, action="status")
    assert status["ok"] is True
    assert status["active_assignments"] == []
    assert status["open_submissions"] == []

    planned_folder = "planned/folder"
    opened = project_thread(
        owner, action="open", project_id="p1", thread_root="topic-a",
        title="Topic A", anchor_message_id="m1",
        suggested_folder=planned_folder,
    )
    assert opened["ok"] is True and opened["action"] == "opened"
    assert opened["thread"]["state"] == "open"
    assert opened["suggested_folder"] == planned_folder
    assert not (tmp_path / planned_folder).exists()

    updated = project_thread(
        owner, action="update", project_id="p1", target_root="topic-a",
        note_text="Decided X", file_refs=["spec.md"],
    )
    assert updated["ok"] is True and updated["action"] == "updated"
    assert updated["woken_root"] == "topic-a"
    update_call = tools.calls[-1][1]
    assert update_call["to"] == "topic-a"
    assert "Decided X" in update_call["message"]

    promoted = project_thread(
        owner, action="promote", thread_root="topic-a", project_id="p1",
        assignee_root="fresh-worker", outcome="Implement X", scope="only X",
        evidence_refs=["spec.md"],
    )
    assert promoted["ok"] is True and promoted["action"] == "promoted"
    assert promoted["assignment"]["project_id"] == "p1"
    assert promoted["assignment"]["thread_root"] == "topic-a"

    handed = project_thread(
        owner, action="handoff", project_id="p1", target_project_id="p2",
        target_owner_root="dest-owner", thread_root="topic-a",
        outcome="Ship X to project p2", authority_bounds="Only destination Owner assigns follow-up",
        evidence_refs=["spec.md"], obligations=["Keep API stable"],
    )
    assert handed["ok"] is True and handed["action"] == "handoff"
    assert handed["source_locked"] is True
    assert "dest-owner" in handed["destination_chat_link"]
    assert "p2" in handed["destination_chat_link"]
    handoff_call = tools.calls[-1][1]
    assert handoff_call["to"] == "dest-owner"
    assert "Handoff outcome only — does not move assignments or imply execution authority" in (
        handoff_call["message"]
    )
    assert "spec.md" in handoff_call["message"] and "Keep API stable" in handoff_call["message"]

    recovered = project_work(owner, action="recover")
    assert recovered["ok"] is True
    assert "recovery" in recovered
    forget_runtime(data_dir)
