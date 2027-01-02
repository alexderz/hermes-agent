"""Delegated provider boundary: cancellation is never clean turn completion.

A delegated/MCP call has no native turn-completion sink, so ``request_turn_completion``
returns False and Projects keeps the durable submission while telling the model honestly
that the turn did not end (do not re-submit or send duplicate mail). An interrupted
delegated turn (``interrupted=True, completed=False``) is never mistaken for clean
completion and never closes or accepts work.
"""

from __future__ import annotations

from hermes_sdk import ToolCall
from agent.turn_completion import request_turn_completion
from plugins.projects.hooks import ProjectsHooks
from plugins.projects.service import ProjectService


class _Transport:
    def __init__(self):
        self.wakes = []

    def deliver(self, target, text, submission_id, *, key, unless_closed_by_user=True):
        self.wakes.append((target, submission_id, key, unless_closed_by_user))
        return {"ok": True, "admission_id": f"adm-{submission_id}"}

    def lookup_admission(self, target, submission_id):
        return {"outcome": "proven_not_found"}


def _service(tmp_path, transport):
    return ProjectService(
        tmp_path / "plugin-data" / "projects", transport=transport,
        profile_home=tmp_path / "profile",
    )


def test_tool_call_request_turn_completion_is_false_without_native_turn(monkeypatch):
    # No turn bound in this context: the Provider boundary reports False, never fabricates success.
    assert request_turn_completion("Delegated submission saved.") is False
    call = ToolCall("delegated-session")
    assert call.request_turn_completion("Delegated submission saved.") is False
    assert request_turn_completion("") is False


def test_turn_in_saves_and_queues_when_request_turn_completion_returns_false(tmp_path):
    transport = _Transport()
    service = _service(tmp_path, transport)
    service.assign(
        "owner", project_id="p1", outcome="build", assignee_root="builder", assignment_id="a1",
    )

    result = service.turn_in(
        "builder", outcome="Build complete with evidence.",
        idempotency_key="delegated-1", request_completion=lambda *a, **k: False,
    )
    assert result["ok"] is True
    assert result["saved"] is True and result["submission_saved"] is True
    assert result["turn_ended"] is False
    assert result["delivered"] is True
    assert result["delivery_status"] == "queued"
    assert result["submission_id"].startswith("sub-")
    assert "re-submit" in result["message"].lower() or "duplicate mail" in result["message"].lower()
    # Durable assignment/submission state exists exactly once.
    submission = service.store.get_submission(result["submission_id"])
    assert submission is not None and submission["delivery_status"] == "queued"
    assert service.store.get_assignment("a1")["status"] == "submitted"
    assert len(transport.wakes) == 1
    assert transport.wakes[0][1] == result["submission_id"]
    assert transport.wakes[0][3] is True  # unless_closed_by_user


def test_delegated_cancellation_is_not_clean_turn_in_completion(tmp_path):
    transport = _Transport()
    service = _service(tmp_path, transport)
    service.assign(
        "owner", project_id="p1", outcome="build", assignee_root="builder", assignment_id="a1",
    )
    hooks = ProjectsHooks(service)

    # Delegated cancellation arrives as interrupted=True, completed=False with no reply hook.
    end = hooks.on_session_end(
        "builder", completed=False, failed=False, interrupted=True,
        turn_exit_reason="interrupted_during_api_call",
    )
    assert end["action"] == "interrupted_preserved"
    assignment = service.store.get_assignment("a1")
    assert assignment["status"] == "open"
    assert assignment["wait_kind"] == "none"
    assert service.store.list_submissions() == []
    # No retry storm and no stale closure.
    assert hooks.on_session_end(
        "builder", completed=True, failed=False, interrupted=False
    )["action"] == "noop"
    assert service.store.list_submissions() == []

    # A delegated tool that saved a submission without a native sink is reported honestly and
    # never mislabelled as clean turn completion.
    result = service.turn_in(
        "builder", outcome="Saved result", idempotency_key="k",
        request_completion=lambda *a, **k: False,
    )
    assert result["saved"] is True and result["submission_saved"] is True
    assert result["turn_ended"] is False
    assert result["delivery_status"] == "queued"
    assert service.store.get_submission(result["submission_id"])["disposition"] == "pending"
