"""A host-cancelled tool call withdraws its pending approval card promptly."""

import threading
import time

from approval import gate as mod
from approval import gateway_wait as wait_mod
from tools.context import call_cancel_scope

SESSION_KEY = "approval-call-cancel"
APPROVAL = {
    "command": "make deploy",
    "description": "d",
    "pattern_key": "dangerous",
    "pattern_keys": ["dangerous"],
}


def test_call_cancel_withdraws_pending_gateway_approval(monkeypatch):
    mod._gateway_queues.clear()
    mod._gateway_notify_cbs.clear()
    monkeypatch.setattr(wait_mod._ctx, "_fire_approval_hook", lambda name, **kw: None)
    monkeypatch.setattr(wait_mod._ctx, "_get_approval_timeout", lambda: 300)
    notified = threading.Event()
    settles = []
    result = {}

    def notify(data):
        rid = data["request_id"]
        mod.register_gateway_settle(SESSION_KEY, rid, settles.append)
        notified.set()

    cancel = threading.Event()

    def _wait():
        with call_cancel_scope(cancel):
            result["decision"] = wait_mod._await_gateway_decision(
                SESSION_KEY, notify, APPROVAL,
            )

    worker = threading.Thread(target=_wait)
    worker.start()
    assert notified.wait(2)
    started = time.monotonic()
    cancel.set()
    worker.join(2)
    elapsed = time.monotonic() - started

    assert not worker.is_alive()
    assert elapsed < 1.5
    assert SESSION_KEY not in mod._gateway_queues
    assert settles == ["interrupted"]
    decision = result["decision"]
    assert decision["resolved"] is True
    assert decision["choice"] == "deny"
    assert decision["cancelled"] == "the delegated call was cancelled"


def test_schedule_card_answer_after_call_cancel_saves_nothing(monkeypatch):
    import pytest

    from approval import schedule_card
    from tools import cronjob_consent

    monkeypatch.setattr(cronjob_consent, "_skip_reason", lambda pattern_key: None)
    monkeypatch.setattr(cronjob_consent, "_refuse_unwatched", lambda action, name: None)
    monkeypatch.setattr(
        schedule_card,
        "ask_schedule_card",
        lambda **kwargs: {"approved": True},
    )
    cancel = threading.Event()
    cancel.set()
    with call_cancel_scope(cancel):
        with pytest.raises(cronjob_consent.ScheduleDeclined):
            cronjob_consent.ask_card(
                action="create", name="Pack", description="Schedule it",
                display_target="<cronjob_manage>", kind="schedule",
            )


def test_late_tap_after_cancel_cannot_persist_a_grant(monkeypatch):
    """A tap that lands in the same wait slice as host cancel is withdrawn, never granted."""
    import pytest

    from approval import context as approval_context
    from approval import schedule_card
    from tests.waiting import wait_until

    SESSION_KEY = "approval-late-tap"
    mod._gateway_queues.clear()
    mod._gateway_notify_cbs.clear()
    mod._session_approved.clear()
    for k in ("HERMES_CRON_SESSION", "HERMES_YOLO_MODE", "HERMES_INTERACTIVE"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("HERMES_GATEWAY_SESSION", "1")
    monkeypatch.setenv("HERMES_SESSION_KEY", SESSION_KEY)
    monkeypatch.setattr(mod, "_YOLO_MODE_FROZEN", False)
    monkeypatch.setattr(approval_context, "_get_approval_config", lambda: {"mode": "manual", "timeout": 60})
    persisted = []
    monkeypatch.setattr(mod, "_persist_choice", lambda *args, **kwargs: persisted.append(args))

    for choice in ("session", "always"):
        mod._gateway_queues.clear()
        mod._session_approved.clear()
        notified = []
        mod.register_gateway_notify(SESSION_KEY, notified.append)
        cancel = threading.Event()
        result = {}

        def _ask():
            with call_cancel_scope(cancel):
                result["card"] = schedule_card.ask_schedule_card(
                    display_target='<cronjob_manage> (schedule "Pack")',
                    description="Schedule Pack",
                    pattern_key="cron_create",
                    kind="schedule",
                    once_only=False,
                    jobs=None,
                )

        worker = threading.Thread(target=_ask)
        worker.start()
        wait_until(lambda: len(notified) == 1, what="the schedule card")
        cancel.set()
        # The tap lands right after the host withdrew the call (inside the poll slice).
        mod.resolve_gateway_approval(SESSION_KEY, choice, request_id=notified[0]["request_id"])
        worker.join(5)

        assert not worker.is_alive()
        card = result["card"]
        assert card["approved"] is False
        assert card["outcome"] == "cancelled"
        assert persisted == []
        assert not mod.is_approved(SESSION_KEY, "cron_create")
