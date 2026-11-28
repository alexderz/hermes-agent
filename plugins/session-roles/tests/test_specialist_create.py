"""SRL-07: validate a role, then create a visible session and tag it."""

from __future__ import annotations

from persistence.conversation.sessions import NewSession

from hermes_plugins.session_roles.service import build_state, seed_starter_roles
from hermes_plugins.session_roles.specialist import (
    build_create_payload,
    create_tagged_session,
)
from hermes_plugins.session_roles.store import (
    GATEWAY_DOWN,
    assignment_map,
    write_role_file,
)
from hermes_plugins.session_roles.tool import handle_session_role


def test_payload_omits_source_and_requires_a_real_cwd(tmp_path):
    payload = build_create_payload(
        "Review", cwd=str(tmp_path), model=" m ", provider=" p "
    )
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


def test_unknown_or_invalid_role_creates_nothing(db):
    calls = []

    def session_create(payload):
        calls.append(payload)
        return {"session_id": "should-not"}

    unknown = create_tagged_session("nope", "Title", session_create=session_create)
    assert unknown == {
        "ok": False,
        "error": "Unknown role 'nope'. No session was created.",
    }
    write_role_file("reviewer", "ok")
    from hermes_plugins.session_roles.store import roles_dir

    (roles_dir() / "reviewer.md").write_text("x" * 5000, encoding="utf-8")
    invalid = create_tagged_session("reviewer", "Title", session_create=session_create)
    assert invalid["ok"] is False
    assert "No session was created." in invalid["error"]
    assert "nothing was saved" in invalid["error"]
    assert calls == []
    assert assignment_map() == {}


def test_injected_create_tags_the_stored_id_and_lists_it(db):
    write_role_file("reviewer", "Review the diff.")
    seen = {}

    def session_create(payload):
        seen.update(payload)
        db.sessions.create(NewSession(session_id="spec-1", source="cli"))
        db.sessions.set_title("spec-1", payload["title"])
        return {"stored_session_id": "spec-1", "session_id": "ephemeral"}

    result = create_tagged_session(
        "Reviewer",
        "Specialist",
        session_create=session_create,
    )
    assert result["ok"] is True
    assert result["session_id"] == "spec-1"
    assert seen["title"] == "Specialist"
    assert "source" not in seen
    record = db.sessions.get("spec-1")
    assert record.source == "cli"
    assert record.title == "Specialist"
    state = build_state()
    assert state["assignments"]["spec-1"]["role"] == "reviewer"
    assert state["active_segment_to_root"]["spec-1"] == "spec-1"


def test_gateway_errors_do_not_assign(db):
    write_role_file("reviewer", "Review the diff.")

    def explode(_payload):
        raise RuntimeError("offline")

    failed = create_tagged_session("reviewer", "Title", session_create=explode)
    assert failed["error"] == "Could not create a session. No role was assigned."
    empty = create_tagged_session(
        "reviewer", "Title", session_create=lambda _payload: {}
    )
    assert (
        empty["error"] == "Gateway did not return a session id. No role was assigned."
    )
    assert assignment_map() == {}


def test_discover_reports_gateway_down_without_creating(db):
    seed_starter_roles()
    result = create_tagged_session("project-owner", "Owner chat")
    assert result == {"ok": False, "error": GATEWAY_DOWN}
    assert assignment_map() == {}
    assert db.sessions.get("project-owner") is None


def test_tool_create_is_operator_gated_and_tags(db):
    write_role_file("reviewer", "Review the diff.")
    blocked = handle_session_role(
        {"action": "create_session", "name": "reviewer", "title": "T"}
    )
    assert "does not have a session yet" in blocked
    raw = handle_session_role(
        {
            "action": "create_session",
            "name": "reviewer",
            "title": "T",
            "cwd": "/no/such/dir",
        },
        session_id="caller",
    )
    import json

    payload = json.loads(raw)
    assert payload["ok"] is False
    assert "existing directory" in payload["error"]
