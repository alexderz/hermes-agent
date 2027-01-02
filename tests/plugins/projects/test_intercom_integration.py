"""Projects delivery wired to the real intercom tool/route contract (not a stub).

Only the gateway wire edge (``client._deliver`` / ``client.lookup_admission``) plus
address/scope/consent lookups are faked; ``intercom.handle`` and ``route.send`` are real.
"""

from __future__ import annotations

import pytest

from plugins import intercom
from plugins.intercom import address, client, route, scope
from plugins.projects.delivery import IntercomToolTransport
from plugins.projects.service import ProjectService


class FakeCtx:
    def __init__(self) -> None:
        self.settings = {"user_name": "the user"}

    def get_config(self, key, default=None):
        return self.settings.get(key, default)


class Wire:
    """Gateway wire edge: records delivery calls and answers lookup outcomes."""

    def __init__(self) -> None:
        self.deliver_calls: list[dict[str, object]] = []
        self.lookup_calls: list[tuple[str, str, str | None]] = []
        self.lookup_mode = "canonical"
        self.deliver_result: dict[str, object] = {
            "ok": True, "applied": "queue", "admission_id": "adm-1", "instance_id": "inst-1",
        }

    async def deliver(self, target, text, delivery, sub_id, unless_closed_by_user=False):
        self.deliver_calls.append({
            "target": target, "text": text, "delivery": delivery, "submission_id": sub_id,
            "unless_closed_by_user": unless_closed_by_user,
        })
        return dict(self.deliver_result)

    def lookup(self, session_id, request_id, payload_digest=None):
        self.lookup_calls.append((session_id, request_id, payload_digest))
        if self.lookup_mode == "canonical":
            return {
                "outcome": "found", "admission_id": "adm-canonical",
                "target_session_id": session_id, "canonical_session_id": session_id,
            }
        if self.lookup_mode == "found":
            return {
                "outcome": "found", "admission_id": "adm-found",
                "target_session_id": session_id,
            }
        return {"outcome": self.lookup_mode}


class RealIntercomTools:
    """Stand-in tools service that dispatches to the real intercom tool handler."""

    def __init__(self, session_id: str) -> None:
        self.session_id = session_id
        self.calls: list[tuple[str, dict[str, object]]] = []

    def call(self, name, args):
        self.calls.append((name, dict(args)))
        assert name == "intercom"
        return intercom.handle(args, session_id=self.session_id)


@pytest.fixture
def wire(monkeypatch):
    fake = Wire()
    monkeypatch.setitem(intercom._runtime, "ctx", FakeCtx())
    monkeypatch.setitem(intercom._runtime, "legacy", False)
    monkeypatch.setattr(
        address, "resolve",
        lambda to, lister=None: {"ok": True, "session_id": str(to), "title": str(to)},
    )
    monkeypatch.setattr(scope, "chat_scope", lambda session_id, ctx: "shared")
    monkeypatch.setattr(route, "injection_allowed", lambda: True)
    monkeypatch.setattr(client, "_deliver", fake.deliver)
    monkeypatch.setattr(client, "lookup_admission", fake.lookup)
    monkeypatch.setattr(client, "owner_instance", lambda: "inst-1")
    monkeypatch.setattr(client, "list_sessions", lambda *a, **k: {"ok": True, "sessions": []})
    return fake


def _service(tmp_path, wire):
    tools = RealIntercomTools("builder")
    service = ProjectService(
        tmp_path / "profile" / "plugin-data" / "projects",
        transport=IntercomToolTransport(tools_service=tools),
        profile_home=tmp_path / "profile",
    )
    service.assign("owner", assignee_root="builder", outcome="build", assignment_id="a1")
    return service, tools


def _turn_in(service, key):
    return service.turn_in(
        "builder", outcome="Build complete with evidence.", assignment_id="a1",
        idempotency_key=key, request_completion=lambda *a, **k: True,
    )


def test_real_intercom_transport_forwards_unless_closed_by_user_and_respects_close(tmp_path, wire):
    service, tools = _service(tmp_path, wire)
    wire.deliver_result = {
        "ok": False, "error": "refused-by-owner", "code": "closed-by-user",
        "exit": 4, "message": "closed",
    }

    result = _turn_in(service, "close-1")

    assert result["saved"] is True and result["delivered"] is False
    assert result["delivery_status"] == "failed"
    assert result["delivery_error"] == "closed-by-user"
    assert len(wire.deliver_calls) == 1
    assert wire.deliver_calls[0]["unless_closed_by_user"] is True
    assert wire.deliver_calls[0]["submission_id"].startswith("intercom-")
    assert tools.calls[0][0] == "intercom"
    assert tools.calls[0][1]["action"] == "send"
    assert tools.calls[0][1]["delivery"] == "queue"
    assert tools.calls[0][1]["key"] == result["submission_id"]
    assert tools.calls[0][1]["unless_closed_by_user"] is True

    # Recovery must not reopen a user-closed session: the stored refusal is returned.
    wire.lookup_mode = "proven_not_found"
    status = service.status("owner", action="recover")
    assert len(wire.deliver_calls) == 1
    submission = service.store.get_submission(result["submission_id"])
    assert submission["delivery_status"] == "failed"
    assert submission["delivery_error"] == "closed-by-user"
    assert status["recovered_submission_ids"] == []


def test_delivery_unknown_is_failed_and_recover_adopts_found_without_resending(tmp_path, wire):
    service, _tools = _service(tmp_path, wire)
    wire.deliver_result = {
        "ok": False, "error": "delivery-unknown", "code": None, "exit": 6, "message": "unknown",
    }

    result = _turn_in(service, "unknown-1")

    assert result["delivered"] is False
    assert result["delivery_status"] == "failed"
    assert result["delivery_error"] == "owner_unreachable:unavailable"
    assert len(wire.deliver_calls) == 1
    submission_id = result["submission_id"]
    submission = service.store.get_submission(submission_id)
    assert submission["delivery_status"] == "failed"
    assert submission["intercom_message_id"]

    wire.lookup_mode = "found"
    recovered = service.status("owner", action="recover")

    assert len(wire.deliver_calls) == 1  # adopted without a second wire send
    entry = next(r for r in recovered["recovery"] if r.get("submission_id") == submission_id)
    assert entry["delivered"] is True
    assert entry["admission_id"] == "adm-found"
    final = service.store.get_submission(submission_id)
    assert final["delivery_status"] == "queued"
    assert final["admission_id"] == "adm-found"
    assert final["delivery_error"] is None
    assert submission_id in recovered["recovered_submission_ids"]


def test_proven_not_found_retries_once_with_same_key_and_succeeds(tmp_path, wire):
    service, _tools = _service(tmp_path, wire)
    wire.deliver_result = {
        "ok": False, "error": "delivery-unknown", "code": None, "exit": 6, "message": "unknown",
    }
    result = _turn_in(service, "notfound-1")
    submission_id = result["submission_id"]
    assert result["delivery_status"] == "failed"

    wire.lookup_mode = "proven_not_found"
    wire.deliver_result = {
        "ok": True, "applied": "queue", "admission_id": "adm-retry", "instance_id": "inst-1",
    }
    recovered = service.status("owner", action="recover")

    assert len(wire.deliver_calls) == 2
    assert wire.deliver_calls[0]["submission_id"] == wire.deliver_calls[1]["submission_id"]
    assert len(service.store.list_submissions()) == 1
    entry = next(r for r in recovered["recovery"] if r.get("submission_id") == submission_id)
    assert entry["delivered"] is True
    final = service.store.get_submission(submission_id)
    assert final["delivery_status"] == "queued"
    assert final["admission_id"] == "adm-retry"


@pytest.mark.parametrize("outcome", ["unavailable", "conflict"])
def test_unavailable_or_conflict_lookup_keeps_failed_without_duplicate_send(tmp_path, wire, outcome):
    service, _tools = _service(tmp_path, wire)
    wire.deliver_result = {
        "ok": False, "error": "delivery-unknown", "code": None, "exit": 6, "message": "unknown",
    }
    result = _turn_in(service, f"{outcome}-1")
    submission_id = result["submission_id"]
    assert result["delivery_status"] == "failed"

    wire.lookup_mode = outcome
    recovered = service.status("owner", action="recover")

    assert len(wire.deliver_calls) == 1
    assert len(service.store.list_submissions()) == 1
    entry = next(r for r in recovered["recovery"] if r.get("submission_id") == submission_id)
    assert entry["delivered"] is False
    final = service.store.get_submission(submission_id)
    assert final["delivery_status"] == "failed"
    assert final["delivery_error"] == f"owner_unreachable:{outcome}"
