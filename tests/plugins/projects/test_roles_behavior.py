"""Ported session-role parity: lifecycle, prompt refresh, exclusions, policy and creation."""

from __future__ import annotations

import json
import re

import pytest

from plugins.projects import roles_lifecycle, roles_resolver, roles_store
from plugins.projects.roles_commands import handle_role_command
from plugins.projects.roles_lifecycle import (
    on_session_delete,
    on_session_end,
    on_session_open,
    on_session_reset,
)
from plugins.projects.roles_service import (
    assign_role,
    build_state,
    seed_starter_roles,
    write_role_and_refresh,
)
from plugins.projects.roles_specialist import build_create_payload, create_tagged_session
from plugins.projects.roles_store import (
    GATEWAY_DOWN,
    OPERATOR_ONLY,
    assignment_map,
    get_assignment,
    put_assignment,
    read_role,
    render_role_section,
    role_scope,
    roles_dir,
    write_role_file,
)
from plugins.projects.roles_tool import handle_session_role, require_operator

from tests.plugins.projects.roles_support import (
    DbSessions,
    FakeProbe,
    add_user_message,
    branch_child,
    compression_pair,
    create_session,
)

START = "<!-- hermes-plugin-sections:start -->"
END = "<!-- hermes-plugin-sections:end -->"
_PLUGIN_HEADING = re.compile(
    r"^## Plugin Context: (?P<id>[a-z0-9][a-z0-9._-]{0,127})\n\n(?P<body>.*)\Z",
    re.DOTALL,
)


def _section_pair(text: str) -> tuple[str, str]:
    match = _PLUGIN_HEADING.match(text)
    if match:
        return match.group("id"), match.group("body")
    return "session-roles.role", text


def canonical_container(*sections: str) -> str:
    from hermes_cli.plugins_dispatch import (
        RenderedPluginSystemPromptSection,
        format_system_prompt_sections,
    )

    framed = [
        RenderedPluginSystemPromptSection(
            id=section_id,
            content=content,
            position="after_memory",
            plugin="persisted-prompt",
        )
        for section_id, content in (_section_pair(text) for text in sections)
    ]
    return format_system_prompt_sections(framed)


def stored_prompt(*sections: str) -> str:
    container = canonical_container(*sections)
    return (
        "You are Hermes.\n\n"
        f"{container}\n\n"
        "Active Hermes profile: default. Other profiles live under profiles/<name>/.\n\n"
        "Conversation started: Monday, January 01, 2026\n"
    )


def _branch(db, parent, child, prompt, *, kind=None):
    from persistence.conversation.sessions import SessionLineageKind

    create_session(db, parent, source="cli")
    create_session(
        db,
        child,
        source="gateway",
        parent_session_id=parent,
        lineage_kind=kind or SessionLineageKind.BRANCH,
        system_prompt=prompt,
    )
    return parent, child


def test_turn_one_materializes_branch_before_any_hook(hermes_home, db):
    write_role_and_refresh("project-owner", "Own the outcome.")
    parent, child = branch_child(db, "parent", "child")
    assign_role(parent, "project-owner")
    text = roles_resolver.render_section({"session_id": child, "conversation_id": ""})
    assert "Own the outcome." in text
    copied = get_assignment(child)
    assert copied["role"] == "project-owner"
    assert copied["source"] == "explicit"
    assert get_assignment(parent)["role"] == "project-owner"


def test_slice2_roles_do_not_cross_a_branch(hermes_home, db):
    write_role_and_refresh("project-owner", "Derived elsewhere.")
    parent, child = branch_child(db, "parent", "child")
    put_assignment(parent, {"role": "project-owner", "source": "project-owner", "updated_at": 1})
    assert roles_resolver.render_section({"session_id": child, "conversation_id": ""}) == ""
    assert get_assignment(child) is None
    on_session_open(session_id=child)
    assert get_assignment(child) is None


def test_reset_writes_only_the_new_root(hermes_home, db):
    from persistence.conversation.sessions import SessionLineageKind

    write_role_and_refresh("orchestrator", "Drive the workstream.")
    parent, child = branch_child(db, "parent", "child", kind=SessionLineageKind.RESET)
    assign_role(parent, "orchestrator")
    on_session_reset(
        old_session_id=parent,
        new_session_id=child,
        logical_session_id="logical-other",
        reason="new_session",
    )
    assert get_assignment(child)["role"] == "orchestrator"
    assert get_assignment("logical-other") is None
    assert get_assignment(parent)["role"] == "orchestrator"


def test_viewer_close_reset_is_a_noop(hermes_home, db):
    write_role_and_refresh("orchestrator", "Stay put.")
    session_id = create_session(db, "parent")
    assign_role(session_id, "orchestrator")
    on_session_reset(session_id=None, old_session_id=session_id, new_session_id=None)
    on_session_reset(old_session_id=session_id, new_session_id=session_id)
    assert get_assignment(session_id)["role"] == "orchestrator"


def test_clear_on_a_branch_is_a_tombstone(hermes_home, db):
    write_role_and_refresh("project-owner", "Own it.")
    parent, child = branch_child(db, "parent", "child")
    assign_role(parent, "project-owner")
    roles_resolver.render_section({"session_id": child, "conversation_id": ""})
    cleared = roles_lifecycle.clear_role(child) if hasattr(roles_lifecycle, "clear_role") else None
    from plugins.projects.roles_service import clear_role

    cleared = clear_role(child)
    assert cleared["message"] == "Role cleared (explicit; active on Turn 1)."
    tombstone = get_assignment(child)
    assert tombstone["role"] is None
    assert tombstone["source"] == "cleared"
    assert get_assignment(parent)["role"] == "project-owner"

    assert (
        roles_resolver.resolve_effective_role(
            {"session_id": child, "conversation_id": ""},
            project_owner_resolver=lambda key: "project-owner",
        )
        is None
    )
    assert roles_resolver.render_section({"session_id": child, "conversation_id": ""}) == ""
    root_clear = clear_role(parent)
    assert "Role cleared" in root_clear["message"]
    assert get_assignment(parent) is None


def test_delete_prunes_and_archive_keeps(hermes_home, db):
    write_role_and_refresh("project-owner", "Keep me.")
    for sid in ("gone", "kept", "also"):
        create_session(db, sid)
        put_assignment(sid, {"role": "project-owner", "source": "explicit", "updated_at": 1})
    on_session_delete(session_id="kept", reason="archive")
    assert get_assignment("kept")["role"] == "project-owner"
    on_session_delete(session_id="gone")
    assert get_assignment("gone") is None
    on_session_delete(session_id="ignored", deleted_ids=["also"])
    assert get_assignment("also") is None
    assert get_assignment("kept") is not None


def test_open_refreshes_stale_copied_system_prompt(hermes_home, db):
    write_role_and_refresh("project-owner", "Own the outcome.")
    prompt = stored_prompt(render_role_section("orchestrator", "Drive the old plan."))
    _branch(db, "parent", "child", prompt)
    assign_role("parent", "project-owner")
    assert db.sessions.prompt_refresh_epoch("child") == 0
    on_session_open(session_id="child")
    assert get_assignment("child")["role"] == "project-owner"
    assert db.sessions.prompt_refresh_epoch("child") > 0


def test_open_refreshes_when_effective_role_is_cleared(hermes_home, db):
    write_role_and_refresh("project-owner", "Own the outcome.")
    prompt = stored_prompt(render_role_section("project-owner", "Own the outcome."))
    _branch(db, "parent", "child", prompt)
    assign_role("parent", "project-owner")
    put_assignment("child", {"role": None, "source": "cleared", "updated_at": 1})
    on_session_open(session_id="child")
    tombstone = get_assignment("child")
    assert tombstone["role"] is None and tombstone["source"] == "cleared"
    assert db.sessions.prompt_refresh_epoch("child") > 0


def test_open_keeps_warm_cache_when_prompt_matches(hermes_home, db):
    write_role_and_refresh("project-owner", "Own the outcome.")
    rendered = read_role("project-owner").rendered
    _branch(db, "parent", "child", stored_prompt(rendered))
    assign_role("parent", "project-owner")
    on_session_open(session_id="child")
    assert get_assignment("child")["role"] == "project-owner"
    assert db.sessions.prompt_refresh_epoch("child") == 0


def test_open_skips_refresh_when_system_prompt_is_empty(hermes_home, db):
    write_role_and_refresh("project-owner", "Own the outcome.")
    _branch(db, "parent", "child", None)
    assign_role("parent", "project-owner")
    on_session_open(session_id="child")
    assert get_assignment("child")["role"] == "project-owner"
    assert db.sessions.prompt_refresh_epoch("child") == 0


def test_open_refreshes_when_effective_role_changed_above_heading(hermes_home, db):
    long_body = "Intro.\n\n## Core Posture\nDetails."
    write_role_and_refresh("project-owner", long_body)
    rendered = read_role("project-owner").rendered
    _branch(db, "parent", "child", stored_prompt(rendered))
    assign_role("parent", "project-owner")
    write_role_file("project-owner", "Intro.")
    assert db.sessions.prompt_refresh_epoch("child") == 0
    on_session_open(session_id="child")
    assert db.sessions.prompt_refresh_epoch("child") > 0


def test_last_canonical_container_ignores_an_earlier_decoy(hermes_home, db):
    write_role_and_refresh("project-owner", "Own the outcome.")
    current = read_role("project-owner").rendered
    stale = render_role_section("project-owner", "Old copied plan.")

    def prompt_with_decoy(decoy_body: str, real_body: str) -> str:
        return (
            "You are Hermes.\n\n"
            "Workspace context quotes a marker pair:\n"
            f"{START}\n{decoy_body}\n{END}\n\n"
            f"{canonical_container(real_body)}\n\n"
            "Conversation started: Monday, January 01, 2026\n"
        )

    _branch(db, "parent", "child-stale", prompt_with_decoy(current, stale))
    assign_role("parent", "project-owner")
    on_session_open(session_id="child-stale")
    assert db.sessions.prompt_refresh_epoch("child-stale") > 0

    _branch(db, "parent-warm", "child-warm", prompt_with_decoy(stale, current))
    assign_role("parent-warm", "project-owner")
    on_session_open(session_id="child-warm")
    assert db.sessions.prompt_refresh_epoch("child-warm") == 0


def test_session_end_materializes_stale_branch_once(hermes_home, db):
    write_role_and_refresh("project-owner", "Own the outcome.")
    prompt = stored_prompt(render_role_section("orchestrator", "Old plan."))
    _branch(db, "parent", "child", prompt)
    assign_role("parent", "project-owner")
    on_session_end(session_id="child", platform="cli", completed=True)
    assert get_assignment("child")["role"] == "project-owner"
    epoch = db.sessions.prompt_refresh_epoch("child")
    assert epoch > 0
    on_session_end(session_id="child", platform="cli", completed=True)
    assert db.sessions.prompt_refresh_epoch("child") == epoch


def test_session_end_skips_fast_excluded_and_empty_ids(hermes_home, db):
    write_role_and_refresh("project-owner", "Own the outcome.")
    prompt = stored_prompt(render_role_section("orchestrator", "Old plan."))
    _branch(db, "parent", "child", prompt)
    assign_role("parent", "project-owner")
    on_session_end(session_id=None, platform="cli")
    on_session_end(session_id="", platform="cli")
    on_session_end(session_id="child", platform="subagent")
    on_session_end(session_id="child", platform="cli", probe=FakeProbe(in_delegated_child=True))
    on_session_end(session_id="child", platform="cli", probe=FakeProbe(fork_origin="background_review"))
    assert get_assignment("child") is None
    assert db.sessions.prompt_refresh_epoch("child") == 0
    on_session_end(session_id="child", platform="cli", completed=True)
    assert get_assignment("child")["role"] == "project-owner"
    assert db.sessions.prompt_refresh_epoch("child") > 0


def test_session_end_checked_set_is_bounded(hermes_home, db, monkeypatch):
    checked = roles_lifecycle._CHECKED_SESSIONS
    limit = roles_lifecycle._CHECKED_LIMIT
    assert limit == 4096
    calls = []

    def _sync(session_id, sessions=None):
        calls.append(session_id)
        return True

    monkeypatch.setattr(roles_lifecycle, "sync_branch_carryover_and_refresh", _sync)
    checked.clear()
    checked.update({("pad", str(index)) for index in range(limit)})
    try:
        on_session_end(session_id="fresh-session", platform="cli")
        assert calls == ["fresh-session"]
        assert len(checked) == 1
        on_session_end(session_id="fresh-session", platform="cli")
        assert calls == ["fresh-session"]
    finally:
        checked.clear()


def test_write_refreshes_holder_tips_only(hermes_home, db):
    from plugins.projects.roles_service import format_write_message

    root, tip = compression_pair(db)
    other = create_session(db, "other", system_prompt="FROZEN")
    third = create_session(db, "third", system_prompt="FROZEN")
    idle = create_session(db, "idle", system_prompt="FROZEN")
    write_role_and_refresh("orchestrator", "seed")
    assign_role(root, "orchestrator")
    assign_role(other, "orchestrator")
    assign_role(third, "orchestrator")
    before = {
        "root": db.sessions.prompt_refresh_epoch(root),
        "tip": db.sessions.prompt_refresh_epoch(tip),
        "idle": db.sessions.prompt_refresh_epoch(idle),
    }
    info = write_role_and_refresh("orchestrator", "x" * 100)
    assert info["refreshed_sessions"] == 3
    assert info["message"] == (
        "Updated orchestrator (100 / 3,970 body chars; 130 / 4,000 rendered chars including "
        "30-char header). Queued next-turn prompt refresh for 3 active sessions holding this "
        "role; in-flight turns are untouched."
    )
    assert info["message"] == format_write_message(info)
    assert db.sessions.get(root).system_prompt == "FROZEN"
    assert db.sessions.prompt_refresh_epoch(tip) > before["tip"]
    assert db.sessions.prompt_refresh_epoch(root) == before["root"] == 0
    assert db.sessions.prompt_refresh_epoch(idle) == before["idle"] == 0


# ── worker/fork exclusion and operator gate ─────────────────────────────────


def test_foreground_agent_receives_the_role_and_may_write(hermes_home, db):
    write_role_and_refresh("reviewer", "Look closely.")
    session_id = create_session(db, "chat")
    assign_role(session_id, "reviewer")
    info = {
        "session_id": session_id,
        "conversation_id": session_id,
        "platform": "cli",
    }
    text = roles_resolver.render_section(info, ctx=FakeProbe())
    assert "Look closely." in text
    written = json.loads(
        handle_session_role(
            {"action": "write", "name": "reviewer", "content": "New text.", "auto_icon": False},
            session_id=session_id,
            probe=FakeProbe(),
        )
    )
    assert written["ok"] is True


def test_fork_and_delegate_fast_path_skip_the_database(hermes_home, db):
    write_role_and_refresh("reviewer", "secret")
    session_id = create_session(db, "chat")
    assign_role(session_id, "reviewer")
    info = {"session_id": session_id, "conversation_id": session_id, "platform": "cli"}
    assert roles_resolver.render_section(info, ctx=FakeProbe(fork_origin="background_review")) == ""
    assert roles_resolver.render_section(info, ctx=FakeProbe(in_delegated_child=True)) == ""


def test_structural_delegate_is_excluded_even_with_parent_assignment(hermes_home, db):
    from persistence.conversation.sessions import SessionLineageKind

    write_role_and_refresh("reviewer", "secret")
    create_session(db, "parent")
    assign_role("parent", "reviewer")
    create_session(
        db, "child", parent_session_id="parent", lineage_kind=SessionLineageKind.DELEGATE
    )
    create_session(db, "marked", parent_session_id="parent", model_config={"_delegate_from": "parent"})
    create_session(db, "worker", source="subagent")
    info = {"conversation_id": "parent", "platform": "cli"}
    assert roles_resolver.render_section({**info, "session_id": "child"}) == ""
    assert roles_resolver.render_section({**info, "session_id": "marked"}) == ""
    assert roles_resolver.render_section({**info, "session_id": "worker"}) == ""
    assert "secret" in roles_resolver.render_section({**info, "session_id": "parent"})


def test_mutating_tool_actions_are_refused_for_non_operator_callers(hermes_home, db):
    from persistence.conversation.sessions import SessionLineageKind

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

    for session_id in (child, group, channel, cron, kanban, tool, oneshot, peer, hook):
        assert require_operator(session_id) == OPERATOR_ONLY
        cleared = json.loads(
            handle_session_role({"action": "clear", "session_id": parent}, session_id=session_id)
        )
        assert cleared["error"] == OPERATOR_ONLY
    assert get_assignment(parent)["role"] == "reviewer"
    assert require_operator(direct) is None
    assert require_operator(private) is None
    listed = json.loads(handle_session_role({"action": "list"}, session_id=child))
    assert listed["ok"] is True

    assert require_operator(direct, probe=FakeProbe(current_cron_execution={"id": "job"})) == OPERATOR_ONLY
    assert require_operator(direct, probe=FakeProbe(turn_origin="process_notification")) == OPERATOR_ONLY
    assert require_operator(direct, probe=FakeProbe(session_source="kanban")) == OPERATOR_ONLY
    assert require_operator(direct, probe=FakeProbe(fork_origin="background_review")) == OPERATOR_ONLY
    assert require_operator(direct, probe=FakeProbe()) is None


def test_delegation_result_create_fails_closed_without_direct_row(hermes_home, db, monkeypatch):
    import plugins.projects.roles_tool as tool_mod

    created = []

    def _create(name, title, **kwargs):
        created.append({"name": name, "title": title, **kwargs})
        return {"ok": True, "session_id": "opened", "title": title, "role": name}

    monkeypatch.setattr(tool_mod, "create_tagged_session", _create)
    write_role_and_refresh("reviewer", "Look closely.")
    unset = create_session(db, "unset")
    blank = create_session(db, "blank", chat_type="")
    group = create_session(db, "grouped", chat_type="group")
    direct = create_session(db, "dm", chat_type="dm")
    private = create_session(db, "private", chat_type="private")

    probe = FakeProbe()
    assert require_operator("missing-row", probe=probe) is None
    delegated = FakeProbe(turn_origin="delegation_result")
    assert require_operator(direct, allow_delegation_result=True, probe=delegated) is None
    assert require_operator(private, allow_delegation_result=True, probe=delegated) is None
    for session_id in ("missing-row", unset, blank, group):
        assert require_operator(session_id, allow_delegation_result=True, probe=delegated) == OPERATOR_ONLY
        refused = json.loads(
            handle_session_role(
                {"action": "create_session", "name": "reviewer", "title": "Specialist"},
                session_id=session_id,
                probe=delegated,
            )
        )
        assert refused["error"] == OPERATOR_ONLY
    opened = json.loads(
        handle_session_role(
            {"action": "create_session", "name": "reviewer", "title": "Specialist"},
            session_id=direct,
            probe=delegated,
        )
    )
    assert opened["ok"] is True
    assert len(created) == 1


def test_delegation_result_refuses_non_operator_sessions(hermes_home, db, monkeypatch):
    import plugins.projects.roles_tool as tool_mod

    monkeypatch.setattr(
        tool_mod,
        "create_tagged_session",
        lambda name, title, **kwargs: {"ok": True, "session_id": "opened", "title": title, "role": name},
    )
    from persistence.conversation.sessions import SessionLineageKind

    write_role_and_refresh("reviewer", "Look closely.")
    parent = create_session(db, "parent", chat_type="dm")
    blocked = [
        create_session(
            db, "child", parent_session_id=parent, lineage_kind=SessionLineageKind.DELEGATE, chat_type="dm"
        ),
        create_session(db, "worker", source="subagent", chat_type="dm"),
        create_session(db, "group", chat_type="group"),
        create_session(db, "cron", source="cron", chat_type="dm"),
        create_session(db, "hook", source="webhook", chat_type="dm"),
    ]
    delegated = FakeProbe(turn_origin="delegation_result")
    for session_id in blocked:
        assert require_operator(session_id, allow_delegation_result=True, probe=delegated) == OPERATOR_ONLY
        refused = json.loads(
            handle_session_role(
                {"action": "create_session", "name": "reviewer", "title": "T"},
                session_id=session_id,
                probe=delegated,
            )
        )
        assert refused["error"] == OPERATOR_ONLY


# ── specialist creation and policy defaults ─────────────────────────────────


POLICY = """\
version: 1
roles:
  reviewer:
    provider: hermes-agy
    model: gemini-4-neon
    pool: agy-gemini
pools:
  agy-gemini:
    status: normal
    substitute:
      provider: hermes-agy
      model: claude-opus-5-5
"""


def _write_policy(home, text=POLICY):
    (home / "model-policy.yaml").write_text(text, encoding="utf-8")


def _capture_session():
    seen = {}

    def session_create(payload):
        seen.update(payload)
        return {"session_id": "spec-policy"}

    return seen, session_create


def test_payload_omits_source_and_requires_a_real_cwd(hermes_home, tmp_path):
    payload = build_create_payload("Review", cwd=str(tmp_path), model=" m ", provider=" p ")
    assert "source" not in payload
    assert payload["title"] == "Review"
    assert payload["request_id"].startswith("session-role-")
    assert payload["cwd_explicit"] is True
    assert payload["model"] == "m"
    assert payload["provider"] == "p"
    bare = build_create_payload("Review", model=" ", provider="")
    assert "cwd" not in bare and "model" not in bare and "provider" not in bare
    write_role_file("reviewer", "Look closely.")
    missing = create_tagged_session("reviewer", "Review", cwd=str(tmp_path / "nope"))
    assert missing["ok"] is False
    assert "existing directory" in missing["error"]


def test_unknown_or_invalid_role_creates_nothing(hermes_home):
    calls = []
    unknown = create_tagged_session(
        "nope", "Title", session_create=lambda payload: calls.append(payload) or {}
    )
    assert unknown == {"ok": False, "error": "Unknown role 'nope'. No session was created."}
    write_role_file("reviewer", "ok")
    (roles_dir() / "reviewer.md").write_text("x" * 5000, encoding="utf-8")
    invalid = create_tagged_session(
        "reviewer", "Title", session_create=lambda payload: calls.append(payload) or {}
    )
    assert invalid["ok"] is False
    assert "No session was created." in invalid["error"]
    assert calls == []
    assert assignment_map() == {}


def test_injected_create_tags_the_stored_id_and_lists_it(hermes_home, db):
    from persistence.conversation.sessions import NewSession

    write_role_file("reviewer", "Review the diff.")
    seen = {}

    def session_create(payload):
        seen.update(payload)
        db.sessions.create(NewSession(session_id="spec-1", source="cli"))
        db.sessions.set_title("spec-1", payload["title"])
        return {"stored_session_id": "spec-1", "session_id": "ephemeral"}

    result = create_tagged_session("Reviewer", "Specialist", session_create=session_create)
    assert result["ok"] is True
    assert result["session_id"] == "spec-1"
    assert seen["title"] == "Specialist"
    assert "source" not in seen
    state = build_state()
    assert state["assignments"]["spec-1"]["role"] == "reviewer"
    assert state["active_segment_to_root"]["spec-1"] == "spec-1"


def test_discover_reports_gateway_down_without_creating(hermes_home, db, sessions):
    seed_starter_roles()
    result = create_tagged_session("owner", "Owner chat")
    assert result == {"ok": False, "error": GATEWAY_DOWN}
    assert assignment_map() == {}


def test_omitted_model_and_provider_use_the_live_policy(hermes_home):
    write_role_file("reviewer", "Review the diff.")
    _write_policy(hermes_home)
    seen, session_create = _capture_session()
    result = create_tagged_session("reviewer", "Review", session_create=session_create)
    assert result["ok"] is True
    assert seen["provider"] == "hermes-agy"
    assert seen["model"] == "gemini-4-neon"


def test_explicit_pins_win_even_when_the_pool_is_paused(hermes_home):
    write_role_file("reviewer", "Review the diff.")
    _write_policy(hermes_home, POLICY.replace("    status: normal", "    status: pause"))
    seen, session_create = _capture_session()
    result = create_tagged_session(
        "reviewer", "Review", model="explicit-model", provider="explicit-provider",
        session_create=session_create,
    )
    assert result["ok"] is True
    assert seen["model"] == "explicit-model"


def test_a_paused_pool_holds_instead_of_downgrading(hermes_home):
    write_role_file("reviewer", "Review the diff.")
    _write_policy(hermes_home, POLICY.replace("    status: normal", "    status: pause"))
    seen, create2 = _capture_session()
    held = create_tagged_session("reviewer", "Review", session_create=create2)
    assert held["ok"] is False
    assert held["error"].startswith("pool_paused: ")
    assert seen == {}
    assert assignment_map() == {}


def test_substitute_pool_routes_to_backup(hermes_home):
    write_role_file("reviewer", "Review the diff.")
    _write_policy(hermes_home, POLICY.replace("    status: normal", "    status: substitute"))
    seen, session_create = _capture_session()
    result = create_tagged_session("reviewer", "Review", session_create=session_create)
    assert result["ok"] is True
    assert seen["model"] == "claude-opus-5-5"
