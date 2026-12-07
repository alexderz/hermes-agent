"""SRL-01: slash assignment, empty prompt, and Turn 1 wording."""

from __future__ import annotations

import asyncio

from hermes_plugins.session_roles.commands import handle_role_command
from hermes_plugins.session_roles.resolver import render_section
from hermes_plugins.session_roles.service import seed_starter_roles
from hermes_plugins.session_roles.store import UNINITIALIZED, display_roles_dir

from helpers import add_user_message, create_session


def test_import_does_not_touch_the_profile(hermes_home):
    assert not (hermes_home / "plugin-data").exists()


def test_empty_profile_list_and_unknown_role(db):
    session_id = create_session(db, "chat")
    assert handle_role_command("list", session_id=session_id) == (
        f"No roles defined yet in {display_roles_dir()}."
    )
    unknown = handle_role_command("nonexistent", session_id=session_id)
    assert unknown == (
        "Unknown role 'nonexistent'. Available roles: (none). "
        "Use /role off to clear, or /role list to inspect."
    )


def test_assign_show_off_and_turn_wording(db):
    seed_starter_roles()
    session_id = create_session(db, "chat")
    first = handle_role_command("owner", session_id=session_id)
    assert first == "Role set to owner (explicit; active on Turn 1)."
    shown = handle_role_command("show", session_id=session_id)
    assert "3,511 body + 23 header = 3,534 / 4,000 chars (max body: 3,977)" in shown
    assert shown.startswith("Role: owner (source: explicit)")
    text = render_section({"session_id": session_id, "conversation_id": session_id})
    assert text.startswith("# Session Role: owner\n\n")
    assert "Project Owner" in text

    add_user_message(db, session_id)
    again = handle_role_command("manager", session_id=session_id)
    assert (
        again == "Role set to manager (explicit). Takes effect on the next turn."
    )
    cleared = handle_role_command("off", session_id=session_id)
    assert cleared == "Role cleared (explicit). Takes effect on the next turn."
    assert (
        handle_role_command("", session_id=session_id)
        == "No role assigned to this session."
    )
    assert (
        render_section({"session_id": session_id, "conversation_id": session_id}) == ""
    )


def test_uninitialized_reserved_and_help():
    assert handle_role_command("owner", session_id="") == UNINITIALIZED
    for alias in ("off", "clear", "none", "remove"):
        assert handle_role_command(alias, session_id="") == UNINITIALIZED
    missing_icon = handle_role_command("icon extra", session_id="chat")
    assert missing_icon.startswith("Unknown role 'extra'.")
    help_text = handle_role_command("help")
    assert "icon" in help_text
    assert "aliases: clear, none, remove" in help_text


def test_clear_aliases_are_case_insensitive(db):
    seed_starter_roles()
    session_id = create_session(db, "chat")
    aliases = ("off", "clear", "none", "remove", "Off", "Clear", "None", "Remove")
    for alias in aliases:
        assert (
            handle_role_command("owner", session_id=session_id)
            == "Role set to owner (explicit; active on Turn 1)."
        )
        assert (
            handle_role_command(alias, session_id=session_id)
            == "Role cleared (explicit; active on Turn 1)."
        )


def test_subcommands_are_case_insensitive(db):
    from hermes_plugins.session_roles.icons import public_icon

    seed_starter_roles()
    session_id = create_session(db, "chat")
    assert handle_role_command("HELP") == handle_role_command("help")
    assert "owner  3,511 body" in handle_role_command("List", session_id=session_id)
    assert handle_role_command("Show", session_id=session_id) == (
        "No role assigned to this session."
    )
    assert (
        handle_role_command("OWNER", session_id=session_id)
        == "Role set to owner (explicit; active on Turn 1)."
    )
    assert handle_role_command("Icon owner path M2 2L14 14") == (
        "Saved a custom icon for 'owner' (sapphire)."
    )
    assert public_icon("owner")["paths"] == ["M2 2L14 14"]
    assert handle_role_command("Icon OWNER PATH M2 2L14 14") == (
        "Saved a custom icon for 'owner' (sapphire)."
    )
    assert public_icon("owner")["paths"] == ["M2 2L14 14"]
    assert (
        handle_role_command("Icon owner RESET") == "Cleared the custom icon for 'owner'."
    )
    assert public_icon("owner")["source"] == "builtin"


def test_unknown_lists_seeded_roles(db):
    seed_starter_roles()
    session_id = create_session(db, "chat")
    text = handle_role_command("missing", session_id=session_id)
    assert text == (
        "Unknown role 'missing'. Available roles: chief, manager, owner, worker. "
        "Use /role off to clear, or /role list to inspect."
    )
    extra = handle_role_command("owner extra", session_id=session_id)
    assert extra == (
        "Unknown role 'owner extra'. Available roles: chief, manager, owner, worker. "
        "Use /role off to clear, or /role list to inspect."
    )


def test_prompt_callback_hops_off_a_running_loop(db):
    seed_starter_roles()
    session_id = create_session(db, "chat")
    handle_role_command("owner", session_id=session_id)

    async def render():
        return render_section({"session_id": session_id, "conversation_id": session_id})

    text = asyncio.run(render())
    assert text.startswith("# Session Role: owner")


def test_unassigned_prompt_is_empty(db):
    session_id = create_session(db, "chat")
    assert render_section({"session_id": session_id, "platform": "cli"}) == ""


class Boom:
    def __getattribute__(self, name):
        raise AssertionError(name)


def test_subagent_fast_path_does_not_open_the_database():
    text = render_section(
        {"platform": "subagent", "session_id": "child", "conversation_id": "parent"},
        persistence=Boom(),
    )
    assert text == ""
