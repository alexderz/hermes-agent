"""Round-2 review fixes: warm branch prompts, corrupt JSON, and lock safety."""

from __future__ import annotations

import argparse
import json
import os
import re
import stat
from types import SimpleNamespace

import pytest

from agent.delegation_context import delegated_child_context
from agent.turn_facade import bind_detached_fork_origin
from hermes_cli.plugins_dispatch import (
    RenderedPluginSystemPromptSection,
    format_system_prompt_sections,
)
from persistence.conversation.sessions import SessionLineageKind

from hermes_plugins.session_roles import lifecycle, resolver
from hermes_plugins.session_roles.commands import (
    handle_role_command,
    run_cli,
    setup_cli,
)
from hermes_plugins.session_roles.lifecycle import on_session_open, on_session_reset
from hermes_plugins.session_roles.resolver import (
    _copy_explicit,
    _parent_marker,
    maybe_materialize_carryover,
)
from hermes_plugins.session_roles.service import assign_role, write_role_and_refresh
from hermes_plugins.session_roles.store import (
    assignments_path,
    get_assignment,
    plugin_root,
    put_assignment,
    read_role,
    render_role_section,
    write_role_file,
)
from hermes_plugins.session_roles.tool import handle_session_role

from helpers import create_session

START = "<!-- hermes-plugin-sections:start -->"
END = "<!-- hermes-plugin-sections:end -->"
_PLUGIN_HEADING = re.compile(
    r"^## Plugin Context: (?P<id>[a-z0-9][a-z0-9._-]{0,127})\n\n(?P<body>.*)\Z",
    re.DOTALL,
)


def _section_pair(text: str) -> tuple[str, str]:
    """Map a fixture body to ``(section_id, content)`` for the core frame."""
    match = _PLUGIN_HEADING.match(text)
    if match:
        return match.group("id"), match.group("body")
    return "session-roles.role", text


def canonical_container(*sections: str) -> str:
    """Core's length-framed plugin container (``format_system_prompt_sections``)."""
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
    """Prompt whose plugin block is the real canonical container.

    The tail matches a persisted prompt: the active-profile line, then
    ``Conversation started:``.
    """
    container = canonical_container(*sections)
    return (
        "You are Hermes.\n\n"
        f"{container}\n\n"
        "Active Hermes profile: default. Other profiles live under "
        "profiles/<name>/.\n\n"
        "Conversation started: Monday, January 01, 2026\n"
    )


def _legacy_pair(body: str) -> str:
    """An earlier start/end pair that is not a length-framed container."""
    return f"{START}\n{body}\n{END}"


def _branch(db, parent, child, prompt, *, kind=SessionLineageKind.BRANCH):
    create_session(db, parent, source="cli")
    create_session(
        db,
        child,
        source="gateway",
        parent_session_id=parent,
        lineage_kind=kind,
        system_prompt=prompt,
    )
    return parent, child


def _require(module, name):
    found = getattr(module, name, None)
    if found is None:
        pytest.fail(f"{module.__name__}.{name} is missing")
    return found


class _Ctx:
    def __init__(self):
        self.hooks = []

    def register_system_prompt_section(self, *args, **kwargs):
        return None

    def register_command(self, *args, **kwargs):
        return None

    def register_cli_command(self, *args, **kwargs):
        return None

    def register_tool(self, *args, **kwargs):
        return None

    def register_rpc(self, *args, **kwargs):
        return None

    def register_hook(self, name, fn):
        self.hooks.append(name)


class _Lineage:
    def lineage(self, session_id):
        return (session_id,)

    def tool_rotation_root(self, session_id):
        return None

    def tip(self, session_id):
        return session_id


class _Sessions:
    def __init__(self, record):
        self.record = record
        self.refreshed = []

    def get(self, session_id):
        return self.record

    def request_prompt_refresh(self, session_id):
        self.refreshed.append(str(session_id))
        return 1


def _fake_db(record):
    sessions = _Sessions(record)
    return SimpleNamespace(sessions=sessions, lineage=_Lineage()), sessions


def test_parent_marker_falls_back_to_parent_session_id_for_branch_and_reset():
    branch = SimpleNamespace(
        branched_from=None,
        reset_from=None,
        model_config={},
        parent_session_id="parent-branch",
        lineage_kind=SessionLineageKind.BRANCH,
    )
    reset = SimpleNamespace(
        branched_from="",
        reset_from=None,
        model_config={"_delegate_from": None},
        parent_session_id="parent-reset",
        lineage_kind=SessionLineageKind.RESET,
    )
    assert _parent_marker(branch) == "parent-branch"
    assert _parent_marker(reset) == "parent-reset"


def test_parent_marker_ignores_compression_and_delegate_parents():
    compression = SimpleNamespace(
        branched_from=None,
        reset_from=None,
        model_config={},
        parent_session_id="compressed-root",
        lineage_kind=SessionLineageKind.NONE,
    )
    delegate = SimpleNamespace(
        branched_from=None,
        reset_from=None,
        model_config={"_delegate_from": "leader"},
        parent_session_id="leader",
        lineage_kind=SessionLineageKind.DELEGATE,
    )
    assert _parent_marker(compression) == ""
    assert _parent_marker(delegate) == ""
    marked = SimpleNamespace(
        branched_from="explicit-parent",
        reset_from=None,
        model_config={},
        parent_session_id="other",
        lineage_kind=SessionLineageKind.BRANCH,
    )
    assert _parent_marker(marked) == "explicit-parent"


def test_carryover_follows_gateway_parent_session_id_without_marker_attrs(db):
    write_role_and_refresh("project-owner", "Own the outcome.")
    create_session(db, "parent-id")
    assign_role("parent-id", "project-owner")
    record = SimpleNamespace(
        branched_from=None,
        reset_from=None,
        model_config={},
        parent_session_id="parent-id",
        lineage_kind=SessionLineageKind.BRANCH,
        system_prompt=stored_prompt("# Session Role: orchestrator\n\nOld plan."),
        source="gateway",
    )
    fake, _sessions = _fake_db(record)
    copied = maybe_materialize_carryover("child-id", persistence=fake)
    assert copied is not None
    assert copied["role"] == "project-owner"
    assert copied["source"] == "explicit"
    assert get_assignment("child-id")["role"] == "project-owner"
    assert get_assignment("parent-id")["role"] == "project-owner"


def test_open_refreshes_stale_copied_system_prompt(db):
    write_role_and_refresh("project-owner", "Own the outcome.")
    prompt = stored_prompt(render_role_section("orchestrator", "Drive the old plan."))
    _branch(db, "parent", "child", prompt)
    assign_role("parent", "project-owner")
    assert db.sessions.prompt_refresh_epoch("child") == 0
    on_session_open(session_id="child", platform="tui", reason="attach")
    assert get_assignment("child")["role"] == "project-owner"
    assert get_assignment("child")["source"] == "explicit"
    assert db.sessions.prompt_refresh_epoch("child") > 0


def test_open_refreshes_when_effective_role_is_cleared(db):
    write_role_and_refresh("project-owner", "Own the outcome.")
    prompt = stored_prompt(render_role_section("project-owner", "Own the outcome."))
    _branch(db, "parent", "child", prompt)
    assign_role("parent", "project-owner")
    put_assignment("child", {"role": None, "source": "cleared", "updated_at": 1})
    on_session_open(session_id="child", platform="desktop")
    tombstone = get_assignment("child")
    assert tombstone["role"] is None
    assert tombstone["source"] == "cleared"
    assert get_assignment("parent")["role"] == "project-owner"
    assert db.sessions.prompt_refresh_epoch("child") > 0


def test_open_refreshes_when_prompt_has_a_different_role_header(db):
    write_role_and_refresh("project-owner", "Own the outcome.")
    rendered = read_role("project-owner").rendered
    prompt = stored_prompt(
        rendered,
        "# Session Role: orchestrator\n\nDrive a second plan.",
    )
    _branch(db, "parent", "child", prompt)
    assign_role("parent", "project-owner")
    on_session_open(session_id="child")
    assert get_assignment("child")["role"] == "project-owner"
    assert db.sessions.prompt_refresh_epoch("child") > 0


def test_open_refreshes_when_stored_body_is_a_longer_prefix_match(db):
    write_role_and_refresh("project-owner", "Own")
    prompt = stored_prompt(
        "# Session Role: project-owner\n\nOwn the outcome in detail."
    )
    _branch(db, "parent", "child", prompt)
    assign_role("parent", "project-owner")
    on_session_open(session_id="child")
    assert db.sessions.prompt_refresh_epoch("child") > 0


def test_open_refreshes_when_role_text_is_outside_the_plugin_block(db):
    write_role_and_refresh("project-owner", "Own the outcome.")
    rendered = read_role("project-owner").rendered
    prompt = (
        f"You are Hermes.\n{rendered}\n\n{START}\n"
        "## Plugin Context: memory\n\nRemember the workspace.\n"
        f"{END}\n"
    )
    _branch(db, "parent", "child", prompt)
    assign_role("parent", "project-owner")
    on_session_open(session_id="child")
    assert db.sessions.prompt_refresh_epoch("child") > 0


def test_open_keeps_warm_cache_when_prompt_matches(db):
    write_role_and_refresh("project-owner", "Own the outcome.")
    rendered = read_role("project-owner").rendered
    _branch(db, "parent", "child", stored_prompt(rendered))
    assign_role("parent", "project-owner")
    on_session_open(session_id="child", platform="web")
    assert get_assignment("child")["role"] == "project-owner"
    assert db.sessions.prompt_refresh_epoch("child") == 0


def test_open_skips_refresh_when_system_prompt_is_empty(db):
    write_role_and_refresh("project-owner", "Own the outcome.")
    _branch(db, "parent", "child", None)
    assign_role("parent", "project-owner")
    on_session_open(session_id="child")
    assert get_assignment("child")["role"] == "project-owner"
    assert db.sessions.prompt_refresh_epoch("child") == 0


def test_open_skips_refresh_when_unassigned_prompt_has_no_role_section(db):
    prompt = stored_prompt("## Plugin Context: memory\n\nRemember the workspace.")
    _branch(db, "parent", "child", prompt)
    on_session_open(session_id="child")
    assert get_assignment("child") is None
    assert db.sessions.prompt_refresh_epoch("child") == 0


def test_open_refreshes_invalid_role_when_prompt_still_names_one(db):
    write_role_file("project-owner", "Own the outcome.")
    prompt = stored_prompt(render_role_section("project-owner", "Own the outcome."))
    _branch(db, "parent", "child", prompt)
    put_assignment(
        "parent", {"role": "project-owner", "source": "explicit", "updated_at": 1}
    )
    (plugin_root() / "roles" / "project-owner.md").write_text("", encoding="utf-8")
    on_session_open(session_id="child")
    copied = get_assignment("child")
    assert copied["role"] == "project-owner"
    assert db.sessions.prompt_refresh_epoch("child") > 0


def test_session_end_materializes_stale_branch_once(db):
    end = _require(lifecycle, "on_session_end")
    write_role_and_refresh("project-owner", "Own the outcome.")
    prompt = stored_prompt(render_role_section("orchestrator", "Old plan."))
    _branch(db, "parent", "child", prompt)
    assign_role("parent", "project-owner")
    end(
        session_id="child",
        platform="cli",
        completed=True,
        failed=False,
        interrupted=False,
    )
    assert get_assignment("child")["role"] == "project-owner"
    epoch = db.sessions.prompt_refresh_epoch("child")
    assert epoch > 0
    end(session_id="child", platform="cli", completed=True)
    assert db.sessions.prompt_refresh_epoch("child") == epoch
    assert get_assignment("parent")["role"] == "project-owner"


def test_session_end_skips_fast_excluded_and_empty_ids(db):
    end = _require(lifecycle, "on_session_end")
    write_role_and_refresh("project-owner", "Own the outcome.")
    prompt = stored_prompt(render_role_section("orchestrator", "Old plan."))
    _branch(db, "parent", "child", prompt)
    assign_role("parent", "project-owner")
    end(session_id=None, platform="cli")
    end(session_id="", platform="cli")
    end(session_id="child", platform="subagent")
    with delegated_child_context("child"):
        end(session_id="child", platform="cli")
    with bind_detached_fork_origin("background_review"):
        end(session_id="child", platform="cli")
    assert get_assignment("child") is None
    assert db.sessions.prompt_refresh_epoch("child") == 0
    end(session_id="child", platform="cli", completed=True)
    assert get_assignment("child")["role"] == "project-owner"
    assert db.sessions.prompt_refresh_epoch("child") > 0


def test_session_end_checked_set_is_bounded(db, monkeypatch):
    end = _require(lifecycle, "on_session_end")
    checked = _require(lifecycle, "_CHECKED_SESSIONS")
    limit = _require(lifecycle, "_CHECKED_LIMIT")
    assert limit == 4096
    calls = []

    def _sync(session_id, persistence=None):
        calls.append(session_id)
        return True

    monkeypatch.setattr(lifecycle, "sync_branch_carryover_and_refresh", _sync)
    checked.clear()
    checked.update({("pad", str(index)) for index in range(limit)})
    try:
        end(session_id="fresh-session", platform="cli")
        assert calls == ["fresh-session"]
        assert len(checked) == 1
        assert ("pad", "0") not in checked
        end(session_id="fresh-session", platform="cli")
        assert calls == ["fresh-session"]
    finally:
        checked.clear()


def test_manifest_and_register_include_on_session_end():
    manifest = plugin_root().parents[3] / "plugins" / "session-roles" / "plugin.yaml"
    # plugin_root() follows HERMES_HOME. Read the source manifest beside this test.
    from pathlib import Path

    source = Path(__file__).resolve().parents[1] / "plugin.yaml"
    text = source.read_text(encoding="utf-8-sig")
    assert "on_session_end" in text
    assert manifest.exists() or source.is_file()
    from hermes_plugins.session_roles import register

    ctx = _Ctx()
    register(ctx)
    assert "on_session_end" in ctx.hooks
    assert "on_session_branch" not in ctx.hooks


def test_corrupt_assignments_are_not_overwritten(db):
    from hermes_plugins.session_roles import store

    store_error = _require(store, "StoreError")
    write_role_file("reviewer", "Look closely.")
    put_assignment(
        "keep-me", {"role": "reviewer", "source": "explicit", "updated_at": 1}
    )
    path = assignments_path()
    path.write_text("{", encoding="utf-8")
    os.chmod(path, 0o600)
    with pytest.raises(store_error, match="assignments.json"):
        put_assignment(
            "other", {"role": "reviewer", "source": "explicit", "updated_at": 2}
        )
    assert path.read_text(encoding="utf-8-sig") == "{"


def test_wrong_root_type_is_not_overwritten(db):
    from hermes_plugins.session_roles import store

    store_error = _require(store, "StoreError")
    write_role_file("reviewer", "Look closely.")
    path = assignments_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("[]", encoding="utf-8")
    os.chmod(path, 0o600)
    with pytest.raises(store_error, match="assignments.json"):
        put_assignment(
            "other", {"role": "reviewer", "source": "explicit", "updated_at": 2}
        )
    assert path.read_text(encoding="utf-8-sig") == "[]"
    path.write_text("null", encoding="utf-8")
    with pytest.raises(store_error, match="assignments.json"):
        put_assignment(
            "other", {"role": "reviewer", "source": "explicit", "updated_at": 3}
        )
    assert path.read_text(encoding="utf-8-sig") == "null"


def test_corrupt_role_meta_is_not_overwritten():
    from hermes_plugins.session_roles.icons import meta_path, save_icon
    from hermes_plugins.session_roles.store import StoreError

    write_role_file("reviewer", "Look closely.")
    path = meta_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{", encoding="utf-8")
    os.chmod(path, 0o600)
    spec = {"paths": ["M1 1h4"], "circles": [], "color": "sapphire"}
    with pytest.raises(StoreError, match="role-meta.json"):
        save_icon("reviewer", spec)
    assert path.read_text(encoding="utf-8-sig") == "{"


def test_commands_and_tool_report_corrupt_assignments(db, capsys):
    write_role_file("reviewer", "Look closely.")
    session_id = create_session(db, "chat")
    path = assignments_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{", encoding="utf-8")
    os.chmod(path, 0o600)
    message = handle_role_command("reviewer", session_id=session_id)
    assert "assignments.json" in message
    assert "not overwritten" in message
    assert path.read_text(encoding="utf-8-sig") == "{"
    payload = json.loads(
        handle_session_role(
            {"action": "set", "name": "reviewer", "session_id": session_id},
            session_id=session_id,
        )
    )
    assert payload["ok"] is False
    assert "assignments.json" in payload["error"]
    assert path.read_text(encoding="utf-8-sig") == "{"
    parser = argparse.ArgumentParser()
    setup_cli(parser)
    code = run_cli(parser.parse_args(["set", session_id, "reviewer"]))
    captured = capsys.readouterr()
    assert code == 1
    assert "assignments.json" in captured.out
    assert path.read_text(encoding="utf-8-sig") == "{"


def test_icon_command_reports_corrupt_role_meta():
    write_role_file("reviewer", "Look closely.")
    path = plugin_root() / "role-meta.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("[]", encoding="utf-8")
    os.chmod(path, 0o600)
    message = handle_role_command("icon reviewer path M1 1h4")
    assert "role-meta.json" in message
    assert path.read_text(encoding="utf-8-sig") == "[]"
    payload = json.loads(
        handle_session_role(
            {
                "action": "write",
                "name": "scribe",
                "content": "Take notes.",
                "auto_icon": False,
                "icon": {"paths": ["M1 1h4"], "circles": [], "color": "sapphire"},
            },
            session_id="chat",
        )
    )
    # The markdown write is separate. The icon sidecar must stay corrupt.
    assert payload["ok"] is False
    assert "role-meta.json" in payload["error"]
    assert path.read_text(encoding="utf-8-sig") == "[]"


def test_read_paths_fail_open_on_corrupt_assignments(db):
    from hermes_plugins.session_roles.resolver import render_section
    from hermes_plugins.session_roles.service import build_state
    from hermes_plugins.session_roles.store import assignment_map

    write_role_file("reviewer", "Look closely.")
    session_id = create_session(db, "chat")
    path = assignments_path()
    path.write_text("{", encoding="utf-8")
    os.chmod(path, 0o600)
    assert assignment_map() == {}
    assert get_assignment(session_id) is None
    rendered = render_section({"session_id": session_id, "conversation_id": session_id})
    assert rendered == ""
    assert build_state()["assignments"] == {}
    assert path.read_text(encoding="utf-8-sig") == "{"


def test_reset_hook_does_not_wipe_corrupt_assignments(db):
    write_role_and_refresh("project-owner", "Own the outcome.")
    _branch(db, "parent", "child", None, kind=SessionLineageKind.RESET)
    assign_role("parent", "project-owner")
    path = assignments_path()
    path.write_text("{", encoding="utf-8")
    os.chmod(path, 0o600)
    on_session_reset(
        old_session_id="parent",
        new_session_id="child",
        reason="new_session",
    )
    assert path.read_text(encoding="utf-8-sig") == "{"


def test_stale_read_cannot_clobber_child_tombstone(db, monkeypatch):
    write_role_and_refresh("project-owner", "Own the outcome.")
    parent, child = _branch(db, "parent", "child", None)
    assign_role(parent, "project-owner")
    put_assignment(child, {"role": None, "source": "cleared", "updated_at": 1})
    real_get = resolver.get_assignment

    def stale(key):
        if key == child:
            return None
        return real_get(key)

    monkeypatch.setattr(resolver, "get_assignment", stale)
    copied = _copy_explicit(real_get(parent), child)
    assert copied["source"] == "cleared"
    assert copied["role"] is None
    monkeypatch.undo()
    kept = get_assignment(child)
    assert kept["source"] == "cleared"
    assert kept["role"] is None
    assert get_assignment(parent)["role"] == "project-owner"


def test_put_assignment_if_absent_is_atomic(db):
    from hermes_plugins.session_roles import store

    put_if_absent = _require(store, "put_assignment_if_absent")
    write_role_file("project-owner", "Own the outcome.")
    write_role_file("orchestrator", "Drive the workstream.")
    first, wrote = put_if_absent(
        "child", {"role": "project-owner", "source": "explicit", "updated_at": 1}
    )
    assert wrote is True
    assert first["role"] == "project-owner"
    second, wrote_again = put_if_absent(
        "child", {"role": "orchestrator", "source": "explicit", "updated_at": 2}
    )
    assert wrote_again is False
    assert second["role"] == "project-owner"
    assert get_assignment("child")["role"] == "project-owner"


def test_carryover_emits_only_when_the_copy_is_new(db, monkeypatch):
    write_role_and_refresh("project-owner", "Own the outcome.")
    events = []
    monkeypatch.setattr(
        resolver, "emit_assignments", lambda cid, role: events.append((cid, role))
    )
    parent_entry = {"role": "project-owner", "source": "explicit", "updated_at": 1}
    copied = _copy_explicit(parent_entry, "child")
    assert copied["role"] == "project-owner"
    assert events == [("child", "project-owner")]
    events.clear()
    again = _copy_explicit(parent_entry, "child")
    assert again["role"] == "project-owner"
    assert events == []


def test_lock_files_are_mode_0600(db):
    from hermes_plugins.session_roles.icons import meta_path, save_icon

    previous = os.umask(0o022)
    try:
        write_role_file("reviewer", "Look closely.")
        put_assignment(
            "chat", {"role": "reviewer", "source": "explicit", "updated_at": 1}
        )
        save_icon("reviewer", {"paths": ["M1 1h4"], "circles": [], "color": "sapphire"})
        assignment_lock = assignments_path().with_name(".assignments.json.lock")
        meta_lock = meta_path().with_name(".role-meta.json.lock")
        assert stat.S_IMODE(assignment_lock.stat().st_mode) == 0o600
        assert stat.S_IMODE(meta_lock.stat().st_mode) == 0o600
        assert assignment_lock.is_symlink() is False
        assert meta_lock.is_symlink() is False
    finally:
        os.umask(previous)


def test_lock_file_symlink_is_not_followed(db, tmp_path):
    from hermes_plugins.session_roles.store import RoleError

    write_role_file("reviewer", "Look closely.")
    put_assignment("chat", {"role": "reviewer", "source": "explicit", "updated_at": 1})
    lock = assignments_path().with_name(".assignments.json.lock")
    outside = tmp_path / "lock-outside"
    outside.write_text("secret", encoding="utf-8")
    outside_mode = stat.S_IMODE(outside.stat().st_mode)
    lock.unlink()
    lock.symlink_to(outside)
    with pytest.raises(RoleError, match="lock"):
        put_assignment(
            "other", {"role": "reviewer", "source": "explicit", "updated_at": 2}
        )
    assert lock.is_symlink()
    assert outside.read_text(encoding="utf-8-sig") == "secret"
    assert stat.S_IMODE(outside.stat().st_mode) == outside_mode
    assert get_assignment("chat")["role"] == "reviewer"
    assert get_assignment("other") is None


def test_plugin_data_symlink_is_rejected(hermes_home, tmp_path):
    from hermes_plugins.session_roles.store import RoleError

    outside = tmp_path / "elsewhere"
    outside.mkdir()
    link = hermes_home / "plugin-data"
    link.symlink_to(outside, target_is_directory=True)
    with pytest.raises(RoleError, match="plugin-data"):
        write_role_file("reviewer", "nope")
    assert list(outside.iterdir()) == []
    assert link.is_symlink()


def test_plugin_data_is_created_mode_0700(hermes_home):
    previous = os.umask(0o022)
    try:
        assert not (hermes_home / "plugin-data").exists()
        write_role_file("reviewer", "Look closely.")
        plugin_data = hermes_home / "plugin-data"
        assert plugin_data.is_dir()
        assert plugin_data.is_symlink() is False
        assert stat.S_IMODE(plugin_data.stat().st_mode) == 0o700
        assert stat.S_IMODE(plugin_root().stat().st_mode) == 0o700
    finally:
        os.umask(previous)


def test_open_refreshes_shortened_role_above_markdown_heading(db):
    """A role shortened above ``## `` must not stay warm inside the length frame."""
    long_body = "Intro.\n\n## Core Posture\nDetails."
    write_role_and_refresh("project-owner", long_body)
    rendered = read_role("project-owner").rendered
    assert rendered == f"# Session Role: project-owner\n\n{long_body}"
    prompt = stored_prompt(rendered)
    assert f"<!-- hermes-plugin-section-chars:{len(rendered)} -->" in prompt
    _branch(db, "parent", "child", prompt)
    assign_role("parent", "project-owner")
    write_role_file("project-owner", "Intro.")
    assert (
        read_role("project-owner").rendered == "# Session Role: project-owner\n\nIntro."
    )
    assert db.sessions.prompt_refresh_epoch("child") == 0
    on_session_open(session_id="child")
    assert get_assignment("child")["role"] == "project-owner"
    assert db.sessions.prompt_refresh_epoch("child") > 0


def test_open_keeps_warm_cache_beside_another_plugin_section(db):
    """An exact ``session-roles.role`` match ignores a sibling plugin section."""
    body = "Intro.\n\n## Core Posture\nDetails."
    write_role_and_refresh("project-owner", body)
    rendered = read_role("project-owner").rendered
    container = canonical_container(
        rendered,
        "## Plugin Context: other.section\n\nKeep this other plugin.",
    )
    # End the prompt at the container. Live prompts also continue into the
    # profile line; ``stored_prompt`` covers that tail.
    prompt = f"You are Hermes.\n\n{container}"
    assert prompt.endswith(END)
    _branch(db, "parent", "child", prompt)
    assign_role("parent", "project-owner")
    on_session_open(session_id="child", platform="web")
    assert get_assignment("child")["role"] == "project-owner"
    assert db.sessions.prompt_refresh_epoch("child") == 0


def test_last_canonical_container_ignores_an_earlier_decoy(db):
    """Memory may quote an earlier marker pair. The last container decides."""
    write_role_and_refresh("project-owner", "Own the outcome.")
    current = read_role("project-owner").rendered
    stale = render_role_section("project-owner", "Old copied plan.")

    def prompt_with_decoy(decoy_body: str, real_body: str) -> str:
        return (
            "You are Hermes.\n\n"
            "Workspace context quotes a marker pair:\n"
            f"{_legacy_pair(decoy_body)}\n\n"
            f"{canonical_container(real_body)}\n\n"
            "Conversation started: Monday, January 01, 2026\n"
        )

    stale_prompt = prompt_with_decoy(current, stale)
    _branch(db, "parent", "child-stale", stale_prompt)
    assign_role("parent", "project-owner")
    on_session_open(session_id="child-stale")
    assert get_assignment("child-stale")["role"] == "project-owner"
    assert db.sessions.prompt_refresh_epoch("child-stale") > 0

    warm_prompt = prompt_with_decoy(stale, current)
    _branch(db, "parent-warm", "child-warm", warm_prompt)
    assign_role("parent-warm", "project-owner")
    on_session_open(session_id="child-warm")
    assert get_assignment("child-warm")["role"] == "project-owner"
    assert db.sessions.prompt_refresh_epoch("child-warm") == 0

    cleared_prompt = prompt_with_decoy(
        "## Plugin Context: memory\n\nRemember the workspace.",
        current,
    )
    _branch(db, "parent-clear", "child-clear", cleared_prompt)
    assign_role("parent-clear", "project-owner")
    put_assignment(
        "child-clear",
        {"role": None, "source": "cleared", "updated_at": 1},
    )
    on_session_open(session_id="child-clear")
    tombstone = get_assignment("child-clear")
    assert tombstone["role"] is None
    assert tombstone["source"] == "cleared"
    assert db.sessions.prompt_refresh_epoch("child-clear") > 0


def test_session_end_retries_after_transient_persistence_failure(db, monkeypatch):
    """A failed persistence open must not consume the one-check slot."""
    end = _require(lifecycle, "on_session_end")
    checked = _require(lifecycle, "_CHECKED_SESSIONS")
    checked.clear()
    write_role_and_refresh("project-owner", "Own the outcome.")
    prompt = stored_prompt(render_role_section("orchestrator", "Old plan."))
    _branch(db, "parent", "child", prompt)
    assign_role("parent", "project-owner")

    from hermes_plugins.session_roles import lineage

    real_open = lineage.open_profile_persistence
    opens = {"n": 0}

    def flaky_open():
        opens["n"] += 1
        if opens["n"] == 1:
            raise OSError("temporary persistence outage")
        return real_open()

    monkeypatch.setattr(lineage, "open_profile_persistence", flaky_open)
    key = (str(plugin_root()), "child")
    try:
        end(session_id="child", platform="cli", completed=True, failed=False)
        assert opens["n"] == 1
        assert key not in checked
        assert get_assignment("child") is None
        end(session_id="child", platform="cli", completed=True)
        assert key in checked
        assert get_assignment("child")["role"] == "project-owner"
        epoch = db.sessions.prompt_refresh_epoch("child")
        assert epoch > 0
        end(session_id="child", platform="cli", completed=True)
        assert opens["n"] == 2
        assert db.sessions.prompt_refresh_epoch("child") == epoch
    finally:
        checked.clear()


def test_sync_returns_false_when_session_lookup_fails():
    record = SimpleNamespace(
        branched_from="parent",
        reset_from=None,
        model_config={},
        parent_session_id="parent",
        lineage_kind=SessionLineageKind.BRANCH,
        system_prompt="You are Hermes.",
        source="cli",
    )
    fake, sessions = _fake_db(record)

    def get(session_id):
        raise RuntimeError("session lookup failed")

    sessions.get = get
    assert (
        resolver.sync_branch_carryover_and_refresh("child", persistence=fake) is False
    )


def test_session_end_does_not_cache_when_sync_returns_false(db, monkeypatch):
    end = _require(lifecycle, "on_session_end")
    checked = _require(lifecycle, "_CHECKED_SESSIONS")
    checked.clear()
    calls = {"n": 0}

    def flaky(session_id, persistence=None):
        calls["n"] += 1
        if calls["n"] == 1:
            return False
        return True

    monkeypatch.setattr(lifecycle, "sync_branch_carryover_and_refresh", flaky)
    key = (str(plugin_root()), "child")
    try:
        end(session_id="child", platform="cli", completed=True)
        assert calls["n"] == 1
        assert key not in checked
        end(session_id="child", platform="cli", completed=True)
        assert calls["n"] == 2
        assert key in checked
    finally:
        checked.clear()
