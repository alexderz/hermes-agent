"""Host cancellation and the cron store's commit fence are atomic."""

import threading

import pytest

from cron import jobs
from tools.context import CallCommitCancelled, call_cancel_scope, claim_call_commit


def _fence():
    return threading.Event(), threading.Lock(), {"committed": False, "aborted": False}


def test_cancel_before_save_writes_no_job(tmp_path):
    cancel, lock, state = _fence()

    def _approve(_job):
        cancel.set()

    with jobs.use_cron_store(tmp_path / "cron"):
        with call_cancel_scope(cancel, commit_lock=lock, state=state):
            with pytest.raises(CallCommitCancelled):
                jobs.create_job(prompt="hello", schedule="every 1h", name="ghost", approve=_approve)
        assert jobs.load_jobs() == []
        assert state["committed"] is False


def test_cancel_after_smart_review_writes_no_job(tmp_path, monkeypatch):
    from tools import cronjob_consent as consent

    cancel, lock, state = _fence()
    monkeypatch.setattr(consent, "turn_user_request", lambda: "schedule hello hourly")
    monkeypatch.setattr(consent, "turn_user_steered", lambda: False)
    monkeypatch.setattr(consent, "_skip_reason", lambda pattern_key: None)

    def _review(request, summary):
        cancel.set()
        return "approve"

    monkeypatch.setattr(consent.smart, "smart_job_review", _review)

    with jobs.use_cron_store(tmp_path / "cron"):
        with call_cancel_scope(cancel, commit_lock=lock, state=state):
            with pytest.raises(consent.ScheduleDeclined):
                jobs.create_job(
                    prompt="hello", schedule="every 1h", name="ghost",
                    enabled_toolsets=[], approve=consent.NewJobConsent({}),
                )
        assert jobs.load_jobs() == []


def test_commit_claimed_before_cancel_is_kept(tmp_path):
    cancel, lock, state = _fence()
    with jobs.use_cron_store(tmp_path / "cron"):
        with call_cancel_scope(cancel, commit_lock=lock, state=state):
            job = jobs.create_job(prompt="hello", schedule="every 1h", name="kept")
            cancel.set()
            assert claim_call_commit() is True
        assert state["committed"] is True
        assert [row["id"] for row in jobs.load_jobs()] == [job["id"]]


def test_untrack_pops_closed_connection_entries():
    import agent.transports.delegated_mcp_uds as uds

    class _Conn:
        pass

    conn = _Conn()
    item = {"lease": "token-1"}
    uds._active_calls[id(conn)] = [item]
    uds._lease_calls["token-1"] = [item]
    try:
        uds._untrack_call(conn, item)
        assert id(conn) not in uds._active_calls
        assert "token-1" not in uds._lease_calls
    finally:
        uds._active_calls.pop(id(conn), None)
        uds._lease_calls.pop("token-1", None)
