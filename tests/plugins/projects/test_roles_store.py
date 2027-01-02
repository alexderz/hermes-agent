"""Ported session-role parity: validation, icons, slash, CLI, migration and state."""

from __future__ import annotations

import argparse
import json
import os
import stat
import threading

import pytest

from plugins.projects import roles_store
from plugins.projects.roles_commands import (
    format_list,
    handle_role_command,
    run_cli,
    setup_cli,
    show_current,
)
from plugins.projects.roles_icons import (
    BUILTIN_SPECS,
    CHIEF_PATHS,
    COLOR_PALETTE,
    HEX_PATHS,
    MANAGER_PATHS,
    OWNER_PATHS,
    WORKER_PATHS,
    IconSpecError,
    clear_icon,
    generate_icon,
    meta_path,
    public_icon,
    save_icon,
    validate_icon_spec,
)
from plugins.projects.roles_service import (
    build_state,
    seed_starter_roles,
    write_role_with_icon,
)
from plugins.projects.roles_store import (
    MARKER_START,
    MAX_READ_BYTES,
    MIGRATION_KEY,
    RoleError,
    RoleTooLargeError,
    RoleValidationError,
    assignment_map,
    ensure_migration,
    get_assignment,
    inspect_role_body,
    list_role_names,
    plugin_root,
    put_assignment,
    read_role,
    role_scope,
    roles_dir,
    validate_role_name,
    write_role_file,
)
from plugins.projects.roles_tool import handle_session_role

from tests.plugins.projects.roles_support import (
    DbSessions,
    add_user_message,
    create_session,
    home_scope,
)

HEX = {"paths": ["M8 2l5.2 3v6L8 14l-5.2-3V5L8 2z"], "color": "sapphire"}


class Result:
    def __init__(self, parsed):
        self.data = parsed


class LLM:
    def __init__(self, parsed=None, boom=False):
        self.parsed = parsed
        self.boom = boom
        self.kwargs = None

    def structured(self, instructions, inputs, **kwargs):
        self.kwargs = {"instructions": instructions, "inputs": inputs, **kwargs}
        if self.boom:
            raise RuntimeError("unavailable")
        return Result(self.parsed)


def _run(argv):
    parser = argparse.ArgumentParser(prog="hermes")
    setup_cli(parser)
    return parser.parse_args(argv)


# ── validation and security ─────────────────────────────────────────────────


def test_names_are_canonical_and_reserved():
    assert validate_role_name(" FOO ") == "foo"
    with pytest.raises(RoleValidationError, match="reserved"):
        validate_role_name("icon")
    for reserved in ("remove", "clear", "none"):
        with pytest.raises(RoleValidationError, match="reserved"):
            validate_role_name(reserved)
    with pytest.raises(RoleValidationError, match="invalid"):
        validate_role_name("../etc/passwd")
    with pytest.raises(RoleValidationError):
        validate_role_name("-leading")
    assert len(validate_role_name("a" * 48)) == 48
    with pytest.raises(RoleValidationError):
        validate_role_name("a" * 49)


def test_write_refuses_empty_marker_and_ceiling_before_disk(hermes_home):
    with pytest.raises(RoleValidationError, match="empty and was not saved"):
        write_role_file("orchestrator", "   ")
    with pytest.raises(RoleValidationError, match="plugin section marker"):
        write_role_file("orchestrator", f"hello\n{MARKER_START} -->")
    body = "x" * 4156
    inspection = inspect_role_body("orchestrator", body)
    assert inspection.rendered_chars == 4186
    with pytest.raises(
        RoleTooLargeError, match="exceeding the 4,000-char ceiling by 186"
    ):
        write_role_file("orchestrator", body)
    assert not (roles_dir() / "orchestrator.md").exists()


def test_external_edit_is_invalid_and_not_injected(hermes_home, db):
    session_id = create_session(db, "chat")
    write_role_file("project-owner", "short role")
    path = roles_dir() / "project-owner.md"
    path.write_text("y" * 4155, encoding="utf-8")
    inspection = read_role("project-owner")
    assert inspection.valid is False
    assert "+186" in (inspection.invalid_reason or "")
    put_assignment(
        session_id, {"role": "project-owner", "source": "explicit", "updated_at": 1}
    )
    from plugins.projects.roles_resolver import render_section

    assert render_section({"session_id": session_id, "conversation_id": session_id}) == ""
    shown = show_current(session_id)
    assert shown.startswith(
        "Role: project-owner (source: explicit) — INVALID (not injected): rendered section is "
        "4,186 chars (body 4,155 + header 31) > 4,000 max (+186 chars)."
    )
    listing = handle_role_command("list", session_id=session_id)
    assert "INVALID:" in listing
    state = build_state()
    role = next(item for item in state["roles"] if item["name"] == "project-owner")
    assert role["valid"] is False
    assert role["invalid_reason"]
    assert state["assignments"][session_id]["invalid_reason"] == role["invalid_reason"]


def test_modes_symlink_rejection(hermes_home, tmp_path, db):
    write_role_file("reviewer", "Look closely.")
    role_file = roles_dir() / "reviewer.md"
    assert stat.S_IMODE(role_file.stat().st_mode) == 0o600
    assert stat.S_IMODE(plugin_root().stat().st_mode) == 0o700
    assert stat.S_IMODE(roles_dir().stat().st_mode) == 0o700
    outside = tmp_path / "outside.md"
    outside.write_text("stolen", encoding="utf-8")
    role_file.unlink()
    role_file.symlink_to(outside)
    linked = read_role("reviewer")
    assert linked.valid is False
    assert linked.invalid_reason == "role file is not a regular file"
    assert outside.read_text(encoding="utf-8-sig") == "stolen"

    roles = roles_dir()
    roles_target = tmp_path / "roles-elsewhere"
    roles_target.mkdir()
    for entry in list(roles.iterdir()):
        entry.unlink()
    roles.rmdir()
    roles.symlink_to(roles_target, target_is_directory=True)
    with pytest.raises(RoleError, match="real directory"):
        write_role_file("reviewer", "again")
    roles.unlink()
    roles.mkdir(mode=0o700)
    os.chmod(roles, 0o700)
    write_role_file("reviewer", "again")


def test_plugin_data_symlink_is_rejected(hermes_home, tmp_path):
    # A fresh home keeps the symlink target check independent of the open fixture home.
    other = tmp_path / "symlink-home"
    other.mkdir()
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    (other / "plugin-data").symlink_to(outside, target_is_directory=True)
    handle = roles_support_open(other)
    sessions = DbSessions(handle)
    try:
        with role_scope(
            other / "plugin-data" / "projects", other, sessions=sessions
        ):
            with pytest.raises(RoleError, match="plugin-data"):
                write_role_file("reviewer", "nope")
    finally:
        handle.close()
    assert list(outside.iterdir()) == []
    assert (other / "plugin-data").is_symlink()


def roles_support_open(home):
    from tests.plugins.projects.roles_support import open_profile_persistence

    return open_profile_persistence(home)


def test_plugin_data_is_created_mode_0700(hermes_home):
    plugin_data = hermes_home / "plugin-data"
    if plugin_data.exists():
        import shutil

        shutil.rmtree(plugin_data)
    previous = os.umask(0o022)
    try:
        write_role_file("reviewer", "Look closely.")
        assert plugin_data.is_dir()
        assert plugin_data.is_symlink() is False
        assert stat.S_IMODE(plugin_data.stat().st_mode) == 0o700
        assert stat.S_IMODE(plugin_root().stat().st_mode) == 0o700
    finally:
        os.umask(previous)


def test_corrupt_role_meta_is_not_overwritten(hermes_home):
    write_role_file("reviewer", "Look closely.")
    path = meta_path()
    path.write_text("{", encoding="utf-8")
    os.chmod(path, 0o600)
    spec = {"paths": ["M1 1h4"], "circles": [], "color": "sapphire"}
    with pytest.raises(roles_store.StoreError, match="role-meta.json"):
        save_icon("reviewer", spec)
    assert path.read_text(encoding="utf-8-sig") == "{"


def test_concurrent_writes_stay_regular_files(hermes_home):
    import contextvars

    errors = []

    def worker(index):
        try:
            write_role_file(f"role{index}", f"body {index}")
        except Exception as exc:  # pragma: no cover - failure is asserted below
            errors.append(exc)

    threads = [
        threading.Thread(target=contextvars.copy_context().run, args=(worker, index))
        for index in range(6)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert errors == []
    assert list_role_names() == [f"role{index}" for index in range(6)]


def test_oversized_read_cap(hermes_home, db):
    write_role_file("reviewer", "ok")
    path = roles_dir() / "reviewer.md"
    path.write_bytes(b"z" * (MAX_READ_BYTES + 1))
    inspection = read_role("reviewer")
    assert inspection.invalid_reason == "role file exceeds the read cap"


# ── icons ───────────────────────────────────────────────────────────────────


def test_validator_accepts_palette_geometry_and_rejects_markup():
    spec = validate_icon_spec(
        {
            "paths": ["M2 2h4", "M4 4"],
            "circles": [{"cx": 3, "cy": 8, "r": 1.6}],
            "color": None,
        }
    )
    assert spec["color"] == "sapphire"
    assert spec["circles"][0]["r"] == 1.6
    with pytest.raises(IconSpecError):
        validate_icon_spec({"paths": ["<script>alert(1)</script>"]})
    with pytest.raises(IconSpecError):
        validate_icon_spec({"paths": ["M1e2 3"]})
    with pytest.raises(IconSpecError):
        validate_icon_spec({"paths": ["M1 2"], "onclick": "no"})
    with pytest.raises(IconSpecError):
        validate_icon_spec({"paths": ["M1 2"] * 9})
    assert set(COLOR_PALETTE) == {
        "teal", "amethyst", "sapphire", "emerald", "amber", "rose",
    }
    assert OWNER_PATHS[0].startswith("M2.2 12.5")
    assert MANAGER_PATHS[0].startswith("M8 1.8")
    assert WORKER_PATHS[0].startswith("M6.8 1.8")
    assert CHIEF_PATHS == ["M8 1.8L14.2 7.2H12.4V13.8H3.6V7.2H1.8z"]
    assert BUILTIN_SPECS["chief"]["circles"] == []
    assert HEX_PATHS[0].startswith("M8 2")
    for spec in BUILTIN_SPECS.values():
        validate_icon_spec({k: spec[k] for k in ("paths", "circles", "color")})


def test_explicit_icon_is_rejected_before_the_markdown_write(hermes_home):
    with pytest.raises(IconSpecError):
        write_role_with_icon("reviewer", "Look closely.", icon={"paths": ["<bad>"]})
    assert not (roles_dir() / "reviewer.md").exists()


def test_generation_failure_keeps_the_role_and_the_hexagon(hermes_home):
    llm = LLM(boom=True)
    info = write_role_with_icon("reviewer", "Look closely.", llm=llm, auto_icon=True)
    assert info["ok"] is True
    assert "default hexagon" in info["icon_warning"]
    assert public_icon("reviewer")["source"] == "fallback"
    assert (roles_dir() / "reviewer.md").is_file()
    for role_name in ("owner", "manager", "worker", "chief"):
        llm.kwargs = None
        builtin = write_role_with_icon(role_name, "Do the job.", llm=llm, auto_icon=True)
        assert "icon_warning" not in builtin
        assert llm.kwargs is None
        assert public_icon(role_name)["source"] == "builtin"


def test_successful_generation_records_purpose_and_sidecar(hermes_home):
    parsed = {
        "paths": ["M1 1h4"],
        "circles": [{"cx": 2, "cy": 2, "r": 0.5}],
        "color": "emerald",
    }
    llm = LLM(parsed)
    info = write_role_with_icon("reviewer", "Look closely.", icon_hint="glass", llm=llm)
    assert info["icon"]["color"] == "emerald"
    assert llm.kwargs["purpose"] == "projects.role-icon"
    assert llm.kwargs["max_tokens"] == 300
    assert llm.kwargs["temperature"] == 0.2
    assert llm.kwargs["schema"] == llm.kwargs["schema"]
    assert "glass" in llm.kwargs["inputs"][0]
    path = meta_path()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert path.with_name(".role-meta.json.lock").exists()
    stored = json.loads(path.read_text(encoding="utf-8-sig"))
    assert stored["schema_version"] == 1
    body = (roles_dir() / "reviewer.md").read_text(encoding="utf-8-sig")
    assert "<svg" not in body
    state = build_state()
    icon = next(item["icon"] for item in state["roles"] if item["name"] == "reviewer")
    assert icon["source"] == "custom"
    assert icon["color"] == "emerald"
    assert clear_icon("reviewer") is True
    assert public_icon("reviewer")["source"] == "fallback"


def test_slash_icon_path_json_hint_and_reset(hermes_home, sessions):
    write_role_file("reviewer", "Look closely.")
    saved = handle_role_command("icon reviewer path M1 1h4 | M2 2h2 color emerald")
    assert saved == "Saved a custom icon for 'reviewer' (emerald)."
    rejected = handle_role_command("icon reviewer path <script>")
    assert rejected.startswith("Icon for 'reviewer' was not saved:")
    assert public_icon("reviewer")["color"] == "emerald"
    raw = json.dumps({"paths": ["M4 4h2"], "color": "rose"})
    assert handle_role_command(f"icon reviewer {raw}").endswith("(rose).")
    llm = LLM({"paths": ["M9 9"], "color": "amber"})
    with role_scope(
        hermes_home / "plugin-data" / "projects", hermes_home, sessions=sessions, llm=llm
    ):
        hinted = handle_role_command("icon reviewer magnifying glass")
    assert hinted == "Saved a custom icon for 'reviewer' (amber)."
    assert "magnifying glass" in llm.kwargs["inputs"][0]
    assert (
        handle_role_command("icon reviewer reset")
        == "Cleared the custom icon for 'reviewer'."
    )
    assert public_icon("reviewer")["source"] == "fallback"
    with role_scope(
        hermes_home / "plugin-data" / "projects",
        hermes_home,
        sessions=sessions,
        llm=LLM(boom=True),
    ):
        failed = handle_role_command("icon reviewer")
    assert "default hexagon" in failed


def test_tool_and_cli_icon_surfaces(hermes_home, db, capsys):
    raw = handle_session_role(
        {
            "action": "write",
            "name": "reviewer",
            "content": "Look closely.",
            "icon": HEX,
            "auto_icon": False,
        },
        session_id="caller",
    )
    payload = json.loads(raw)
    assert payload["ok"] is True
    assert payload["icon"]["color"] == "sapphire"
    assert not (roles_dir() / "other.md").exists()
    assert run_cli(_run(["icon", "reviewer", "--reset", "--json"])) == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True
    assert (
        run_cli(_run(["icon", "reviewer", "--path", "M1 1h2", "--color", "amber"])) == 0
    )
    assert "amber" in capsys.readouterr().out
    assert generate_icon(None, "reviewer", "body") is None
    assert save_icon("reviewer", HEX)["paths"] == HEX["paths"]


# ── slash, prompt, CLI, seed ────────────────────────────────────────────────


def test_empty_profile_list_and_unknown_role(hermes_home, db):
    session_id = create_session(db, "chat")
    assert handle_role_command("list", session_id=session_id) == (
        f"No roles defined yet in {roles_store.display_roles_dir()}."
    )
    unknown = handle_role_command("nonexistent", session_id=session_id)
    assert unknown == (
        "Unknown role 'nonexistent'. Available roles: (none). "
        "Use /role off to clear, or /role list to inspect."
    )


def test_assign_show_off_and_turn_wording(hermes_home, db):
    seed_starter_roles()
    session_id = create_session(db, "chat")
    first = handle_role_command("owner", session_id=session_id)
    assert first == "Role set to owner (explicit; active on Turn 1)."
    shown = handle_role_command("show", session_id=session_id)
    assert "3,711 body + 23 header = 3,734 / 4,000 chars (max body: 3,977)" in shown
    assert shown.startswith("Role: owner (source: explicit)")
    add_user_message(db, session_id)
    again = handle_role_command("manager", session_id=session_id)
    assert again == "Role set to manager (explicit). Takes effect on the next turn."
    cleared = handle_role_command("off", session_id=session_id)
    assert cleared == "Role cleared (explicit). Takes effect on the next turn."
    assert handle_role_command("", session_id=session_id) == "No role assigned to this session."
    from plugins.projects.roles_resolver import render_section

    assert render_section({"session_id": session_id, "conversation_id": session_id}) == ""


def test_uninitialized_reserved_and_help(hermes_home):
    from plugins.projects.roles_store import UNINITIALIZED

    assert handle_role_command("owner", session_id="") == UNINITIALIZED
    for alias in ("off", "clear", "none", "remove"):
        assert handle_role_command(alias, session_id="") == UNINITIALIZED
    missing_icon = handle_role_command("icon extra", session_id="chat")
    assert missing_icon.startswith("Unknown role 'extra'.")
    help_text = handle_role_command("help")
    assert "icon" in help_text
    assert "aliases: clear, none, remove" in help_text


def test_subcommands_are_case_insensitive(hermes_home, db):
    seed_starter_roles()
    session_id = create_session(db, "chat")
    assert handle_role_command("HELP") == handle_role_command("help")
    assert "owner  3,711 body" in handle_role_command("List", session_id=session_id)
    assert handle_role_command("Show", session_id=session_id) == "No role assigned to this session."
    assert (
        handle_role_command("OWNER", session_id=session_id)
        == "Role set to owner (explicit; active on Turn 1)."
    )
    assert handle_role_command("Icon owner path M2 2L14 14") == (
        "Saved a custom icon for 'owner' (sapphire)."
    )
    assert public_icon("owner")["paths"] == ["M2 2L14 14"]
    assert (
        handle_role_command("Icon owner RESET") == "Cleared the custom icon for 'owner'."
    )
    assert public_icon("owner")["source"] == "builtin"


def test_prompt_callback_renders_inside_event_loop(hermes_home, db):
    import asyncio

    from plugins.projects.roles_resolver import render_section

    seed_starter_roles()
    session_id = create_session(db, "chat")
    handle_role_command("owner", session_id=session_id)

    async def render():
        return render_section({"session_id": session_id, "conversation_id": session_id})

    text = asyncio.run(render())
    assert text.startswith("# Session Role: owner")


def test_subagent_fast_path_does_not_touch_the_database(hermes_home):
    from plugins.projects.roles_resolver import render_section

    text = render_section(
        {"platform": "subagent", "session_id": "child", "conversation_id": "parent"}
    )
    assert text == ""


def test_seed_installs_measured_starters_without_clobber(hermes_home, capsys):
    first = seed_starter_roles()
    assert first["written"] == ["chief", "manager", "owner", "worker"]
    owner = read_role("owner")
    manager = read_role("manager")
    worker = read_role("worker")
    assert (owner.body_chars, owner.header_chars, owner.rendered_chars, owner.max_body_chars) == (
        3711, 23, 3734, 3977,
    )
    assert (
        manager.body_chars, manager.header_chars, manager.rendered_chars, manager.max_body_chars
    ) == (2781, 25, 2806, 3975)
    assert (worker.body_chars, worker.header_chars, worker.rendered_chars, worker.max_body_chars) == (
        1033, 24, 1057, 3976,
    )
    assert owner.body.startswith("You are the persistent **Project Owner**")
    chief = read_role("chief")
    assert chief.body.startswith("You are the persistent, agent-wide **Chief of Staff**")
    second = seed_starter_roles()
    assert second["written"] == []
    assert second["skipped"] == ["chief", "manager", "owner", "worker"]
    assert run_cli(_run(["seed"])) == 0
    assert "Left existing" in capsys.readouterr().out
    forced = seed_starter_roles(force=True)
    assert forced["written"] == ["chief", "manager", "owner", "worker"]


def test_show_and_list_include_budget_and_active_marker(hermes_home, db, capsys):
    seed_starter_roles()
    session_id = create_session(db, "chat")
    assert run_cli(_run(["set", session_id, "owner"])) == 0
    assert "active on Turn 1" in capsys.readouterr().out
    shown = show_current(session_id)
    assert "3,711 body + 23 header = 3,734 / 4,000 chars (max body: 3,977)" in shown
    assert "Icon: builtin teal" in shown
    listing = format_list(session_id)
    assert "owner" in listing and "← active" in listing
    assert "headroom 266" in listing
    assert "sessions 1" in listing
    assert run_cli(_run(["list"])) == 0
    table = capsys.readouterr().out
    assert table.splitlines()[0] == "ROLE  CHARS  SESSIONS  STATUS"
    assert "owner  3,711  1  ok" in table
    assert run_cli(_run(["show", "manager", "--json"])) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["rendered_chars"] == 2806
    assert payload["valid"] is True


def test_cli_write_and_missing_session(hermes_home, tmp_path, capsys, db):
    body = tmp_path / "reviewer.md"
    body.write_text("Look closely.\n", encoding="utf-8")
    assert (
        run_cli(_run(["write", "reviewer", "--file", str(body), "--no-auto-icon"])) == 0
    )
    message = capsys.readouterr().out
    assert message.startswith("Updated reviewer (13 / 3,974 body chars; 39 / 4,000")
    assert "0 active sessions" in message
    code = run_cli(_run(["set", "missing-title", "reviewer"]))
    assert code == 1
    assert "No session matches 'missing-title'." in capsys.readouterr().out


# ── migration ───────────────────────────────────────────────────────────────


def test_legacy_migration_is_idempotent_and_preserves_backup(tmp_path):
    home = tmp_path / "legacy-home"
    home.mkdir()
    legacy = home / "plugin-data" / "session-roles"
    (legacy / "roles").mkdir(parents=True)
    (legacy / "assignments.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "assignments": {
                    "old-chat": {"role": "chief", "source": "explicit", "updated_at": 11},
                    "cleared-chat": {"role": None, "source": "cleared", "updated_at": 12},
                },
            }
        ),
        encoding="utf-8",
    )
    (legacy / "role-meta.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "icons": {"chief": {"paths": ["M1 1h4z"], "circles": [], "color": "teal"}},
            }
        ),
        encoding="utf-8",
    )
    (legacy / "roles" / "chief.md").write_text("Lead the legacy work.\n", encoding="utf-8")
    (legacy / "roles" / "owner.md").write_text("Existing owner body.\n", encoding="utf-8")
    data_dir = home / "plugin-data" / "projects"
    (data_dir / "roles").mkdir(parents=True)
    (data_dir / "roles" / "owner.md").write_text("Newer owner body.\n", encoding="utf-8")

    handle = roles_support_open(home)
    sessions = DbSessions(handle)
    try:
        with role_scope(data_dir, home, sessions=sessions):
            ensure_migration()
            ensure_migration()
            assert get_assignment("old-chat")["role"] == "chief"
            assert get_assignment("cleared-chat")["role"] is None
            assert get_assignment("cleared-chat")["source"] == "cleared"
            assert read_role("chief").body == "Lead the legacy work."
            assert read_role("owner").body == "Newer owner body."
            assert public_icon("chief")["source"] == "custom"
            assert (legacy / "assignments.json").is_file()
            assert (legacy / "roles" / "chief.md").is_file()
            # A later clear/delete must never be resurrected by the marker.
            assert roles_store.delete_assignment("old-chat") is True
            ensure_migration()
            assert get_assignment("old-chat") is None
            (legacy / "roles" / "late.md").write_text("Late role.\n", encoding="utf-8")
            ensure_migration()
            assert not (data_dir / "roles" / "late.md").exists()
            store = roles_store._open_store(roles_store.active_scope())
            assert store.get_meta(MIGRATION_KEY) is not None
    finally:
        handle.close()


def test_legacy_migration_owner_repro_cases(tmp_path):
    def _persona_home(name):
        home = tmp_path / name
        legacy = home / "plugin-data" / "session-roles"
        (legacy / "roles").mkdir(parents=True)
        return home, legacy, home / "plugin-data" / "projects"

    # 1. Small control (~107 B): imports the role and sets MIGRATION_KEY.
    home, legacy, data_dir = _persona_home("control")
    control = json.dumps(
        {
            "schema_version": 1,
            "assignments": {
                "legacy-chat": {
                    "role": "chief",
                    "source": "explicit",
                    "updated_at": 1,
                }
            },
        }
    )
    assert 80 < len(control.encode("utf-8")) < 200
    (legacy / "assignments.json").write_text(control, encoding="utf-8")
    (legacy / "roles" / "chief.md").write_text("Lead the legacy work.\n", encoding="utf-8")
    handle = roles_support_open(home)
    sessions = DbSessions(handle)
    try:
        with role_scope(data_dir, home, sessions=sessions):
            ensure_migration()
            store = roles_store.ProjectStore(data_dir / "projects.db")
            assert store.get_meta(MIGRATION_KEY) is not None
            assert store.get_role("legacy-chat")["role"] == "chief"
    finally:
        handle.close()

    # 2. Truncated malformed '{' leaves the marker unset; repairing imports cleanly.
    home, legacy, data_dir = _persona_home("truncated")
    (legacy / "assignments.json").write_text("{", encoding="utf-8")
    handle = roles_support_open(home)
    sessions = DbSessions(handle)
    try:
        with role_scope(data_dir, home, sessions=sessions):
            ensure_migration()
            store = roles_store.ProjectStore(data_dir / "projects.db")
            assert store.get_meta(MIGRATION_KEY) is None
            assert store.get_role("repaired-chat") is None
            (legacy / "assignments.json").write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "assignments": {
                            "repaired-chat": {
                                "role": "owner",
                                "source": "explicit",
                                "updated_at": 2,
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )
            ensure_migration()
            assert store.get_meta(MIGRATION_KEY) is not None
            assert store.get_role("repaired-chat")["role"] == "owner"
    finally:
        handle.close()

    # 3. 4,000 rows (~287 KB > 256 KiB) import all keys; a repeat run is idempotent.
    home, legacy, data_dir = _persona_home("large")
    rows = {
        f"test-{index}": {
            "role": "chief",
            "source": "explicit",
            "updated_at": index,
        }
        for index in range(4000)
    }
    raw = json.dumps({"schema_version": 1, "assignments": rows})
    assert len(raw.encode("utf-8")) > MAX_READ_BYTES
    (legacy / "assignments.json").write_text(raw, encoding="utf-8")
    (legacy / "roles" / "chief.md").write_text("Lead the legacy work.\n", encoding="utf-8")
    handle = roles_support_open(home)
    sessions = DbSessions(handle)
    try:
        with role_scope(data_dir, home, sessions=sessions):
            ensure_migration()
            store = roles_store.ProjectStore(data_dir / "projects.db")
            assert store.get_meta(MIGRATION_KEY) is not None
            assert store.get_role("test-0")["role"] == "chief"
            assert store.get_role("test-3999")["role"] == "chief"
            ensure_migration()
            assert store.get_meta(MIGRATION_KEY) is not None
            assert store.get_role("test-0")["role"] == "chief"
    finally:
        handle.close()


def test_legacy_migration_accepts_large_aggregate_assignments_json(tmp_path):
    home = tmp_path / "large-help-home"
    home.mkdir()
    legacy = home / "plugin-data" / "session-roles"
    (legacy / "roles").mkdir(parents=True)
    assignments = {
        f"chat-{index:04d}-" + "x" * 180: {
            "role": "chief",
            "source": "explicit",
            "updated_at": index,
        }
        for index in range(1100)
    }
    raw = json.dumps({"schema_version": 1, "assignments": assignments})
    assert len(raw.encode("utf-8")) > MAX_READ_BYTES
    (legacy / "assignments.json").write_text(raw, encoding="utf-8")
    (legacy / "roles" / "chief.md").write_text("Lead the legacy work.\n", encoding="utf-8")
    before = {
        path.relative_to(legacy): path.read_bytes()
        for path in legacy.rglob("*")
        if path.is_file()
    }
    data_dir = home / "plugin-data" / "projects"

    handle = roles_support_open(home)
    sessions = DbSessions(handle)
    try:
        with role_scope(data_dir, home, sessions=sessions):
            ensure_migration()
            assert len(assignment_map()) == len(assignments)
            ordered = sorted(assignments)
            for key in (ordered[0], ordered[len(ordered) // 2], ordered[-1]):
                assert get_assignment(key)["role"] == "chief"
            store = roles_store._open_store(roles_store.active_scope())
            assert store.get_meta(MIGRATION_KEY) is not None
            after = {
                path.relative_to(legacy): path.read_bytes()
                for path in legacy.rglob("*")
                if path.is_file()
            }
            assert after == before
    finally:
        handle.close()


def _prepare_migration_target(home):
    data_dir = home / "plugin-data" / "projects"
    (data_dir / "roles").mkdir(parents=True)
    (data_dir / "roles" / "existing.md").write_text("Existing body.\n", encoding="utf-8")
    handle = roles_support_open(home)
    try:
        store = roles_store.ProjectStore(data_dir / "projects.db")
        store.put_role("kept-chat", role="existing", source="explicit", updated_at=1)
        store.put_role("cleared-chat", role=None, source="cleared", updated_at=2)
    finally:
        handle.close()
    return data_dir


@pytest.mark.parametrize(
    "payload",
    [
        b"{",
        b"[]",
        json.dumps({"assignments": []}).encode("utf-8"),
        json.dumps({"assignments": {"bad-chat": []}}).encode("utf-8"),
    ],
)
def test_legacy_migration_fails_closed_on_bad_assignments_json(tmp_path, payload):
    home = tmp_path / "bad-assignments-home"
    home.mkdir()
    data_dir = _prepare_migration_target(home)
    legacy = home / "plugin-data" / "session-roles"
    (legacy / "roles").mkdir(parents=True)
    (legacy / "assignments.json").write_bytes(payload)
    (legacy / "roles" / "chief.md").write_text("Legacy chief.\n", encoding="utf-8")

    handle = roles_support_open(home)
    sessions = DbSessions(handle)
    try:
        with role_scope(data_dir, home, sessions=sessions):
            ensure_migration()
            store = roles_store.ProjectStore(data_dir / "projects.db")
            assert store.get_meta(MIGRATION_KEY) is None
            assert store.get_role("kept-chat")["role"] == "existing"
            cleared = store.get_role("cleared-chat")
            assert cleared["role"] is None and cleared["source"] == "cleared"
            assert read_role("existing").body == "Existing body."
    finally:
        handle.close()


def test_legacy_migration_fails_closed_on_oversize_assignments_json(tmp_path):
    home = tmp_path / "oversize-assignments-home"
    home.mkdir()
    data_dir = _prepare_migration_target(home)
    legacy = home / "plugin-data" / "session-roles"
    (legacy / "roles").mkdir(parents=True)
    padded = b'{"schema_version": 1, "assignments": {}}' + b" " * roles_store.MAX_JSON_BYTES
    (legacy / "assignments.json").write_bytes(padded)
    (legacy / "roles" / "chief.md").write_text("Legacy chief.\n", encoding="utf-8")

    handle = roles_support_open(home)
    sessions = DbSessions(handle)
    try:
        with role_scope(data_dir, home, sessions=sessions):
            ensure_migration()
            store = roles_store.ProjectStore(data_dir / "projects.db")
            assert store.get_meta(MIGRATION_KEY) is None
            assert store.get_role("kept-chat")["role"] == "existing"
    finally:
        handle.close()


def test_legacy_migration_fails_closed_on_bad_role_artifact(tmp_path):
    home = tmp_path / "bad-role-home"
    home.mkdir()
    data_dir = _prepare_migration_target(home)
    legacy = home / "plugin-data" / "session-roles"
    (legacy / "roles").mkdir(parents=True)
    (legacy / "assignments.json").write_text(
        json.dumps({"schema_version": 1, "assignments": {}}),
        encoding="utf-8",
    )
    outside = tmp_path / "outside-role.md"
    outside.write_text("stolen\n", encoding="utf-8")
    (legacy / "roles" / "chief.md").symlink_to(outside)

    handle = roles_support_open(home)
    sessions = DbSessions(handle)
    try:
        with role_scope(data_dir, home, sessions=sessions):
            ensure_migration()
            store = roles_store.ProjectStore(data_dir / "projects.db")
            assert store.get_meta(MIGRATION_KEY) is None
            assert not (data_dir / "roles" / "chief.md").exists()
            (legacy / "roles" / "chief.md").unlink()
            (legacy / "roles" / "chief.md").write_text("Legacy chief.\n", encoding="utf-8")
            (legacy / "role-meta.json").write_text("{", encoding="utf-8")
            ensure_migration()
            assert store.get_meta(MIGRATION_KEY) is None
            (legacy / "role-meta.json").write_text(
                json.dumps({"schema_version": 1, "icons": {}}), encoding="utf-8"
            )
            ensure_migration()
            assert store.get_meta(MIGRATION_KEY) is not None
            assert read_role("chief").body == "Legacy chief."
            assert store.get_role("kept-chat")["role"] == "existing"
    finally:
        handle.close()


def test_legacy_migration_transient_failure_retries_without_loss(tmp_path, monkeypatch):
    home = tmp_path / "transient-home"
    home.mkdir()
    data_dir = _prepare_migration_target(home)
    legacy = home / "plugin-data" / "session-roles"
    (legacy / "roles").mkdir(parents=True)
    (legacy / "assignments.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "assignments": {
                    "root-1": {"role": "chief", "source": "explicit", "updated_at": 11},
                    "cleared-1": {"role": None, "source": "cleared", "updated_at": 12},
                },
            }
        ),
        encoding="utf-8",
    )
    (legacy / "roles" / "chief.md").write_text("Legacy chief.\n", encoding="utf-8")
    (legacy / "roles" / "second.md").write_text("Second role.\n", encoding="utf-8")
    before = {
        path.relative_to(legacy): path.read_bytes()
        for path in legacy.rglob("*")
        if path.is_file()
    }
    real_atomic_text = roles_store._atomic_text
    state = {"armed": True}

    def transient_atomic_text(path, text):
        if state["armed"] and path.name == "second.md":
            state["armed"] = False
            raise OSError("transient write failure")
        return real_atomic_text(path, text)

    monkeypatch.setattr(roles_store, "_atomic_text", transient_atomic_text)

    handle = roles_support_open(home)
    sessions = DbSessions(handle)
    try:
        with role_scope(data_dir, home, sessions=sessions):
            ensure_migration()
            store = roles_store.ProjectStore(data_dir / "projects.db")
            assert store.get_meta(MIGRATION_KEY) is None
            assert (data_dir / "roles" / "chief.md").is_file()
            assert not (data_dir / "roles" / "second.md").exists()
            assert store.get_role("kept-chat")["role"] == "existing"
            assert store.get_role("cleared-chat")["role"] is None

            ensure_migration()
            assert store.get_meta(MIGRATION_KEY) is not None
            assert read_role("chief").body == "Legacy chief."
            assert read_role("second").body == "Second role."
            assert read_role("existing").body == "Existing body."
            assert store.get_role("root-1")["role"] == "chief"
            cleared = store.get_role("cleared-1")
            assert cleared["role"] is None and cleared["source"] == "cleared"
            assert store.get_role("kept-chat")["role"] == "existing"
            cleared_target = store.get_role("cleared-chat")
            assert cleared_target["role"] is None and cleared_target["source"] == "cleared"

            ensure_migration()
            assert read_role("second").body == "Second role."
            after = {
                path.relative_to(legacy): path.read_bytes()
                for path in legacy.rglob("*")
                if path.is_file()
            }
            assert after == before
    finally:
        handle.close()


def test_remove_fallback_scope_requires_matching_bound_scope(tmp_path):
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override
    from plugins.projects.roles_store import (
        RoleScope,
        remove_fallback_scope,
        scope_for_current_profile,
        set_fallback_scope,
    )

    home = tmp_path / "fallback-home"
    home.mkdir()
    first = RoleScope(data_dir=home / "plugin-data" / "projects", profile_home=home)
    second = RoleScope(data_dir=home / "plugin-data" / "projects", profile_home=home)
    token = set_hermes_home_override(home)
    try:
        set_fallback_scope(first)
        remove_fallback_scope(home, expected=second)
        assert scope_for_current_profile() is first
        remove_fallback_scope(home, expected=first)
        assert scope_for_current_profile() is None
    finally:
        set_fallback_scope(None)
        reset_hermes_home_override(token)


# ── multi-profile state ─────────────────────────────────────────────────────


def test_multiplex_merges_sibling_icon_and_segments(hermes_home, tmp_path):
    from hermes_cli.gateway_multiplex_mode import default_gateway_multiplexes

    (hermes_home / "config.yaml").write_text(
        "gateway:\n  multiplex_profiles: true\n", encoding="utf-8"
    )
    write_role_file("chief", "Lead the work.")
    save_icon("chief", {"paths": ["M1 1h4z"], "circles": [], "color": "amethyst"})
    create_session_handle = roles_support_open(hermes_home)
    try:
        create_session(create_session_handle, "launch-chat")
    finally:
        create_session_handle.close()
    put_assignment("launch-chat", {"role": "chief", "source": "explicit", "updated_at": 1})

    peer = hermes_home / "profiles" / "peer"
    peer.mkdir(parents=True)
    mark = peer / "config.yaml"
    if not mark.exists():
        mark.write_text("{}\n", encoding="utf-8")
    with home_scope(peer) as peer_sessions:
        write_role_file("chief", "Lead the work.")
        save_icon("chief", {"paths": ["M1 1h4z"], "circles": [], "color": "teal"})
        from tests.plugins.projects.roles_support import compression_pair

        compression_pair(peer_sessions.db, root="peer-root", tip="peer-tip")
        put_assignment("peer-root", {"role": "chief", "source": "explicit", "updated_at": 1})

    state = build_state(multiplexed=default_gateway_multiplexes(hermes_home))

    peer_row = state["assignments"]["peer-root"]
    assert peer_row["role"] == "chief"
    assert peer_row["icon"]["color"] == "teal"
    assert peer_row["profile"] == "peer"
    assert state["active_segment_to_root"]["peer-tip"] == "peer-root"
    assert "profile" not in state["assignments"]["launch-chat"]
    assert set(item["name"] for item in state["roles"]) == {"chief"}
    assert state["palette"] == COLOR_PALETTE
    assert "chief" in state["icons"]


def test_siblings_stay_local_unless_multiplex_is_on(hermes_home):
    from hermes_cli.gateway_multiplex_mode import default_gateway_multiplexes

    write_role_file("chief", "Lead the work.")
    create_session_handle = roles_support_open(hermes_home)
    try:
        create_session(create_session_handle, "launch-chat")
    finally:
        create_session_handle.close()
    put_assignment("launch-chat", {"role": "chief", "source": "explicit", "updated_at": 1})
    peer = hermes_home / "profiles" / "peer"
    peer.mkdir(parents=True)
    (peer / "config.yaml").write_text("{}\n", encoding="utf-8")
    with home_scope(peer):
        write_role_file("chief", "Lead the work.")
        put_assignment("peer-root", {"role": "chief", "source": "explicit", "updated_at": 1})

    state = build_state(multiplexed=default_gateway_multiplexes(hermes_home))

    assert set(state["assignments"]) == {"launch-chat"}
    assert "peer-root" not in state["assignments"]


def test_symlink_profile_is_not_merged(hermes_home, tmp_path):
    from hermes_cli.gateway_multiplex_mode import default_gateway_multiplexes

    (hermes_home / "config.yaml").write_text(
        "gateway:\n  multiplex_profiles: true\n", encoding="utf-8"
    )
    write_role_file("chief", "Lead the work.")
    put_assignment("launch-chat", {"role": "chief", "source": "explicit", "updated_at": 1})
    outside = tmp_path / "outside-peer"
    outside.mkdir()
    with home_scope(outside):
        write_role_file("chief", "Lead the work.")
        put_assignment("outside-chat", {"role": "chief", "source": "explicit", "updated_at": 1})
    profiles = hermes_home / "profiles"
    profiles.mkdir()
    (profiles / "peer").symlink_to(outside, target_is_directory=True)

    state = build_state(multiplexed=default_gateway_multiplexes(hermes_home))

    assert "outside-chat" not in state["assignments"]
    assert set(state["assignments"]) == {"launch-chat"}


def test_retired_explicit_false_still_merges(hermes_home):
    from hermes_cli.gateway_multiplex_mode import default_gateway_multiplexes

    (hermes_home / "config.yaml").write_text(
        "gateway:\n  multiplex_profiles: false\n", encoding="utf-8"
    )
    write_role_file("chief", "Lead the work.")
    put_assignment("launch-chat", {"role": "chief", "source": "explicit", "updated_at": 1})
    peer = hermes_home / "profiles" / "peer"
    peer.mkdir(parents=True)
    (peer / "config.yaml").write_text("{}\n", encoding="utf-8")
    with home_scope(peer):
        write_role_file("chief", "Lead the work.")
        put_assignment("peer-root", {"role": "chief", "source": "explicit", "updated_at": 1})

    state = build_state(multiplexed=default_gateway_multiplexes(hermes_home))

    assert state["assignments"]["peer-root"]["profile"] == "peer"


def test_named_profile_merges_default_root(hermes_home, tmp_path, monkeypatch):
    from hermes_cli.gateway_multiplex_mode import default_gateway_multiplexes

    (hermes_home / "config.yaml").write_text(
        "gateway:\n  multiplex_profiles: true\n", encoding="utf-8"
    )
    write_role_file("chief", "Lead the work.")
    save_icon("chief", {"paths": ["M1 1h4z"], "circles": [], "color": "amethyst"})
    put_assignment("root-chat", {"role": "chief", "source": "explicit", "updated_at": 1})
    peer = hermes_home / "profiles" / "peer"
    peer.mkdir(parents=True)
    (peer / "config.yaml").write_text("{}\n", encoding="utf-8")
    with home_scope(peer):
        write_role_file("chief", "Lead the work.")
        save_icon("chief", {"paths": ["M1 1h4z"], "circles": [], "color": "teal"})
        put_assignment("peer-chat", {"role": "chief", "source": "explicit", "updated_at": 1})
    decoy = tmp_path / "unrelated-home"
    decoy.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(decoy))
    with home_scope(peer):
        from hermes_constants import set_hermes_home_override, reset_hermes_home_override

        token = set_hermes_home_override(peer)
        try:
            state = build_state(multiplexed=default_gateway_multiplexes(hermes_home))
        finally:
            reset_hermes_home_override(token)
    default = state["assignments"]["root-chat"]
    assert default["profile"] == "default"
    assert default["icon"]["color"] == "amethyst"
    assert "profile" not in state["assignments"]["peer-chat"]


def test_sdk_cli_handlers_return_errors_instead_of_raising(hermes_home, tmp_path):
    from types import SimpleNamespace

    from plugins.projects.roles_commands import (
        cli_role_clear,
        cli_role_icon,
        cli_role_set,
        cli_role_write,
    )

    missing_set = cli_role_set(
        SimpleNamespace(),
        {"session": "missing-title", "name": "owner", "json": True},
    )
    assert missing_set.status == 1
    payload = json.loads(missing_set.text)
    assert payload["ok"] is False and "No session matches" in payload["error"]

    missing_clear = cli_role_clear(
        SimpleNamespace(), {"session": "missing-title", "json": False}
    )
    assert missing_clear.status == 1 and "No session matches" in missing_clear.text

    missing_icon = cli_role_icon(
        SimpleNamespace(),
        {"name": "missing-role", "json": True},
    )
    assert missing_icon.status == 1
    assert json.loads(missing_icon.text)["ok"] is False

    write_role_file("reviewer", "Look closely.")
    bad_icon = cli_role_icon(
        SimpleNamespace(),
        {
            "name": "reviewer",
            "paths": ["not-a-valid-path!"],
            "color": "teal",
            "reset": False,
            "json": True,
        },
    )
    assert bad_icon.status == 1
    icon_error = json.loads(bad_icon.text)
    assert icon_error["ok"] is False and icon_error["error"].startswith("Icon was not saved:")

    body = tmp_path / "body.md"
    body.write_text("Look closely.\n", encoding="utf-8")
    bad_write = cli_role_write(
        SimpleNamespace(),
        {
            "name": "bad name",
            "file": str(body),
            "stdin": False,
            "icon_json": None,
            "icon_hint": None,
            "no_auto_icon": True,
            "json": True,
        },
    )
    assert bad_write.status == 1
    write_error = json.loads(bad_write.text)
    assert write_error["ok"] is False and "invalid" in write_error["error"]
