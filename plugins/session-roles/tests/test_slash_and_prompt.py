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
        "Unknown role 'nonexistent'. Available roles: (none). Run /role list to inspect."
    )


def test_assign_show_off_and_turn_wording(db):
    seed_starter_roles()
    session_id = create_session(db, "chat")
    first = handle_role_command("project-owner", session_id=session_id)
    assert first == "Role set to project-owner (explicit; active on Turn 1)."
    shown = handle_role_command("show", session_id=session_id)
    assert "3,421 body + 31 header = 3,452 / 4,000 chars (max body: 3,969)" in shown
    assert shown.startswith("Role: project-owner (source: explicit)")
    text = render_section({"session_id": session_id, "conversation_id": session_id})
    assert text.startswith("# Session Role: project-owner\n\n")
    assert "Project Owner" in text

    add_user_message(db, session_id)
    again = handle_role_command("orchestrator", session_id=session_id)
    assert (
        again == "Role set to orchestrator (explicit). Takes effect on the next turn."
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
    assert handle_role_command("project-owner", session_id="") == UNINITIALIZED
    assert handle_role_command("off", session_id="") == UNINITIALIZED
    missing_icon = handle_role_command("icon extra", session_id="chat")
    assert missing_icon.startswith("Unknown role 'extra'.")
    assert "icon" in handle_role_command("help")
    assert (
        handle_role_command("none", session_id="chat")
        == "Role name 'none' is reserved."
    )


def test_unknown_lists_seeded_roles(db):
    seed_starter_roles()
    session_id = create_session(db, "chat")
    text = handle_role_command("missing", session_id=session_id)
    assert text == (
        "Unknown role 'missing'. Available roles: orchestrator, project-owner. "
        "Run /role list to inspect."
    )
    extra = handle_role_command("project-owner extra", session_id=session_id)
    assert extra.startswith("Unknown role 'project-owner extra'.")


def test_prompt_callback_hops_off_a_running_loop(db):
    seed_starter_roles()
    session_id = create_session(db, "chat")
    handle_role_command("project-owner", session_id=session_id)

    async def render():
        return render_section({"session_id": session_id, "conversation_id": session_id})

    text = asyncio.run(render())
    assert text.startswith("# Session Role: project-owner")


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
