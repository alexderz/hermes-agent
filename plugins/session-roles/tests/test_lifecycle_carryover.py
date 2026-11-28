"""SRL-06: explicit carryover on branch and reset, without a core branch hook."""

from __future__ import annotations

from persistence.conversation.sessions import SessionLineageKind

from hermes_plugins.session_roles.lifecycle import (
    on_session_delete,
    on_session_open,
    on_session_reset,
)
from hermes_plugins.session_roles.resolver import render_section, resolve_effective_role
from hermes_plugins.session_roles.service import (
    assign_role,
    clear_role,
    write_role_and_refresh,
)
from hermes_plugins.session_roles.store import get_assignment, put_assignment

from helpers import branch_child, create_session


def _explicit(role):
    return {"role": role, "source": "explicit", "updated_at": 1}


def test_turn_one_materializes_branch_before_any_hook(db):
    write_role_and_refresh("project-owner", "Own the outcome.")
    parent, child = branch_child(db, "parent", "child")
    assign_role(parent, "project-owner")
    text = render_section({"session_id": child, "conversation_id": ""})
    assert "Own the outcome." in text
    copied = get_assignment(child)
    assert copied["role"] == "project-owner"
    assert copied["source"] == "explicit"
    assert get_assignment(parent)["role"] == "project-owner"


def test_slice2_roles_do_not_cross_a_branch(db):
    write_role_and_refresh("project-owner", "Derived elsewhere.")
    parent, child = branch_child(db, "parent", "child")
    put_assignment(
        parent, {"role": "project-owner", "source": "project-owner", "updated_at": 1}
    )
    assert render_section({"session_id": child, "conversation_id": ""}) == ""
    assert get_assignment(child) is None
    on_session_open(session_id=child)
    assert get_assignment(child) is None


def test_reset_writes_only_the_new_root(db):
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


def test_viewer_close_reset_is_a_noop(db):
    write_role_and_refresh("orchestrator", "Stay put.")
    session_id = create_session(db, "parent")
    assign_role(session_id, "orchestrator")
    on_session_reset(session_id=None, old_session_id=session_id, new_session_id=None)
    on_session_reset(old_session_id=session_id, new_session_id=session_id)
    assert list(get_assignment(session_id))
    assert get_assignment(session_id)["role"] == "orchestrator"


def test_clear_on_a_branch_is_a_tombstone(db):
    write_role_and_refresh("project-owner", "Own it.")
    parent, child = branch_child(db, "parent", "child")
    assign_role(parent, "project-owner")
    render_section({"session_id": child, "conversation_id": ""})
    cleared = clear_role(child)
    assert cleared["message"] == "Role cleared (explicit; active on Turn 1)."
    tombstone = get_assignment(child)
    assert tombstone["role"] is None
    assert tombstone["source"] == "cleared"
    assert get_assignment(parent)["role"] == "project-owner"

    def resolver(key):
        return "project-owner"

    assert (
        resolve_effective_role(
            {"session_id": child, "conversation_id": ""},
            project_owner_resolver=resolver,
        )
        is None
    )
    assert render_section({"session_id": child, "conversation_id": ""}) == ""
    root_clear = clear_role(parent)
    assert "Role cleared" in root_clear["message"]
    assert get_assignment(parent) is None


def test_delete_prunes_and_archive_keeps(db):
    write_role_and_refresh("project-owner", "Keep me.")
    create_session(db, "gone")
    create_session(db, "kept")
    create_session(db, "also")
    put_assignment("gone", _explicit("project-owner"))
    put_assignment("kept", _explicit("project-owner"))
    put_assignment("also", _explicit("project-owner"))
    on_session_delete(session_id="kept", reason="archive")
    assert get_assignment("kept")["role"] == "project-owner"
    on_session_delete(session_id="gone")
    assert get_assignment("gone") is None
    on_session_delete(session_id="ignored", deleted_ids=["also"])
    assert get_assignment("also") is None
    assert get_assignment("kept") is not None
