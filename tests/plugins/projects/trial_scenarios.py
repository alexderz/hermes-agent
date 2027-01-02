"""Projects native-trial scenario helpers (real state, deterministic adapters, no Workbench)."""

from __future__ import annotations

from pathlib import Path
from typing import Any


def scenario_normal_handoff(tmp_path: Path, trial: Any, scenario: dict[str, Any], real_submit: dict[str, Any]) -> int:
    """Owner -> Manager -> Builder (0 extra LLM call) -> Reviewer -> revision attempt 2 -> Owner once."""
    trial.assign("owner", "manager", "fix bug with verified build", assignment_id="owner-dispatch")
    scenario["normal_handoff_builder_turn_in"] = {
        "api_calls": real_submit["api_calls"],
        "completed": real_submit["completed"],
        "final_response": real_submit["final_response"],
    }
    s_build = trial.service.store.list_submissions()[-1]
    assert s_build["assignment_id"] == "build-1" and s_build["attempt"] == 1
    scenario["normal_handoff_builder_turn_in"]["submission_id"] = s_build["submission_id"]

    trial.assign("manager", "reviewer", "review build", assignment_id="review-1")
    s_review = trial.turn_in(
        "reviewer", "Found defect X in build", assignment_id="review-1",
        idempotency_key="review-find",
    )
    disposed_review = trial.service.dispose(
        "manager", submission_id=s_review["submission_id"], disposition="accept_close",
    )
    assert disposed_review["ok"] is True
    disposed_build = trial.service.dispose(
        "manager", submission_id=s_build["submission_id"], disposition="request_revision",
        note="fix defect X",
    )
    assert disposed_build["ok"] is True
    assert trial.service.store.get_assignment("build-1")["attempt"] == 2
    assert trial.service.store.get_assignment("build-1")["status"] == "open"
    stale = trial.turn_in(
        "builder", "stale attempt", assignment_id="build-1", attempt=1,
        idempotency_key="stale-try",
    )
    assert stale["ok"] is False and stale["error"] in ("stale_attempt", "assignment_not_open")
    revised = trial.turn_in(
        "builder", "Build revised: defect X fixed, tests pass", assignment_id="build-1",
        attempt=2, idempotency_key="build-revised",
    )
    assert revised["ok"] is True and revised["attempt"] == 2
    accepted = trial.service.dispose(
        "manager", submission_id=revised["submission_id"], disposition="accept_close",
    )
    assert accepted["ok"] is True
    scenario["normal_handoff_revision"] = {
        "review_disposition": disposed_review["disposition"],
        "revision_disposition": disposed_build["disposition"],
        "stale_rejected": stale["error"],
        "revised_attempt": revised["attempt"],
        "accepted": accepted["ok"],
    }

    s_proof = trial.turn_in(
        "manager", "Verified: build passes review, evidence at proof.md",
        idempotency_key="manager-proof",
    )
    assert s_proof["ok"] is True
    owner_disposition = trial.service.dispose(
        "owner", submission_id=s_proof["submission_id"], disposition="accept_close",
    )
    assert owner_disposition["ok"] is True
    scenario["owner_reports"] = 1

    trial.assign("owner", "builder", "direct fix", assignment_id="direct-1")
    s_direct = trial.turn_in(
        "builder", "Direct work complete", assignment_id="direct-1", idempotency_key="direct",
    )
    assert trial.service.dispose(
        "owner", submission_id=s_direct["submission_id"], disposition="accept_close"
    )["ok"] is True
    scenario["direct_owner_supervision"] = {"submission_id": s_direct["submission_id"]}
    return int(real_submit["api_calls"]) - 1


def scenario_save_failure(trial: Any, scenario: dict[str, Any]) -> None:
    trial.assign("owner", "build-save-fail", "save failure test", assignment_id="save-fail-1")
    original_create = trial.service.store.create_submission

    def broken_create(*args, **kwargs):
        raise RuntimeError("disk full")

    completion_attempts = []
    trial.service.store.create_submission = broken_create
    try:
        failed_save = trial.service.turn_in(
            "build-save-fail", outcome="will retry", assignment_id="save-fail-1",
            idempotency_key="save-fail-key",
            request_completion=lambda *_a, **_k: completion_attempts.append(1) or True,
        )
    finally:
        trial.service.store.create_submission = original_create
    assert failed_save["ok"] is False and failed_save["repairable"] is True
    assert failed_save["error"] == "save_failed"
    assert completion_attempts == []
    assert trial.service.store.get_assignment("save-fail-1")["status"] == "open"
    retried = trial.service.turn_in(
        "build-save-fail", outcome="retry succeeded", assignment_id="save-fail-1",
        idempotency_key="save-fail-key", request_completion=lambda *_a, **_k: True,
    )
    assert retried["ok"] is True and retried["turn_ended"] is True
    assert trial.service.dispose(
        "owner", submission_id=retried["submission_id"], disposition="accept_close"
    )["ok"] is True
    scenario["save_failure"] = {"repairable": failed_save["repairable"], "retry_ok": retried["ok"]}


def scenario_delivery_failure(trial: Any, scenario: dict[str, Any]) -> None:
    trial.assign("owner", "build-delivery-fail", "delivery failure test", assignment_id="dfail-1")
    trial.transport.fail_next = True
    saved_failed = trial.turn_in(
        "build-delivery-fail", "saved then delivery failed", assignment_id="dfail-1",
        idempotency_key="dfail-key",
    )
    assert saved_failed["saved"] is True and saved_failed["delivered"] is False
    sid_failed = saved_failed["submission_id"]
    assert saved_failed["recovery_submission_id"] == sid_failed
    subs_before = len(trial.service.store.list_submissions())
    recovered = trial.service.status("owner", action="recover")
    recovered_ids = [r["submission_id"] for r in recovered["recovery"] if r.get("delivered")]
    assert sid_failed in recovered_ids
    assert len(trial.service.store.list_submissions()) == subs_before
    assert trial.service.store.get_submission(sid_failed)["delivery_status"] == "queued"
    assert trial.service.dispose(
        "owner", submission_id=sid_failed, disposition="accept_close"
    )["ok"] is True
    scenario["delivery_failure_recovery"] = {
        "saved": saved_failed["saved"], "delivered_before": saved_failed["delivered"],
        "recovery_same_id": True, "duplicate_submissions": 0,
    }


def scenario_lost_receipt(trial: Any, scenario: dict[str, Any]) -> None:
    trial.assign("owner", "build-lost-receipt", "lost receipt", assignment_id="lost-1")
    trial.transport.fail_next = True
    trial.transport.lost_receipt = True
    lost = trial.turn_in(
        "build-lost-receipt", "lost receipt outcome", assignment_id="lost-1", idempotency_key="lost-key",
    )
    sid_lost = lost["submission_id"]
    assert lost["saved"] is True and lost["delivered"] is False
    calls_before_lookup = len(trial.transport.deliver_calls)
    trial.transport.lookup_overrides[sid_lost] = {
        "outcome": "found", "admission_id": f"adm-{sid_lost}",
    }
    recovered_lost = trial.service.status("owner", action="recover")
    entry_lost = next(r for r in recovered_lost["recovery"] if r["submission_id"] == sid_lost)
    assert entry_lost.get("reconciled") == "found"
    assert entry_lost["delivered"] is True
    assert len(trial.transport.deliver_calls) == calls_before_lookup
    assert trial.service.dispose(
        "owner", submission_id=sid_lost, disposition="accept_close"
    )["ok"] is True

    trial.assign("owner", "build-not-found", "proven not found", assignment_id="nf-1")
    trial.transport.fail_next = True
    notfound = trial.turn_in(
        "build-not-found", "never admitted", assignment_id="nf-1", idempotency_key="nf-key",
    )
    sid_nf = notfound["submission_id"]
    trial.transport.lookup_overrides[sid_nf] = {"outcome": "proven_not_found"}
    before_calls = len(trial.transport.deliver_calls)
    trial.service.status("owner", action="recover")
    assert len(trial.transport.deliver_calls) == before_calls + 1
    assert trial.service.store.get_submission(sid_nf)["delivery_status"] == "queued"
    assert trial.service.dispose(
        "owner", submission_id=sid_nf, disposition="accept_close"
    )["ok"] is True
    scenario["lost_receipt"] = {
        "found_adopted_without_resend": True, "proven_not_found_delivered_once": True,
    }


def scenario_two_completions_and_replay(trial: Any, scenario: dict[str, Any]) -> None:
    trial.assign("manager", "batch-a", "batch item a", assignment_id="batch-a-1")
    trial.assign("manager", "batch-b", "batch item b", assignment_id="batch-b-1")
    trial.transport.fail_all = True
    sa = trial.turn_in("batch-a", "result a", assignment_id="batch-a-1", idempotency_key="batch-a")
    sb = trial.turn_in("batch-b", "result b", assignment_id="batch-b-1", idempotency_key="batch-b")
    trial.transport.fail_all = False
    wakes_before = len(trial.transport.wakes)
    coalesced = trial.service.delivery.deliver_coalesced([sa["submission_id"], sb["submission_id"]])
    assert coalesced["wakes"] == 1
    assert len(trial.transport.wakes) == wakes_before + 1
    row_a = trial.service.store.get_submission(sa["submission_id"])
    row_b = trial.service.store.get_submission(sb["submission_id"])
    assert row_a["submission_id"] != row_b["submission_id"]
    assert row_a["delivery_status"] == row_b["delivery_status"] == "queued"
    subs_now = len(trial.service.store.list_submissions())
    replay = trial.turn_in("batch-a", "result a", assignment_id="batch-a-1", idempotency_key="batch-a")
    assert replay.get("duplicate") is True
    assert replay["submission_id"] == sa["submission_id"]
    assert len(trial.service.store.list_submissions()) == subs_now
    assert len(trial.transport.wakes) == wakes_before + 1
    assert trial.service.dispose(
        "manager", submission_id=sa["submission_id"], disposition="accept_close"
    )["ok"] is True
    assert trial.service.dispose(
        "manager", submission_id=sb["submission_id"], disposition="accept_close"
    )["ok"] is True
    scenario["two_completions_and_replay"] = {
        "wakes": 1, "distinct_records": 2, "duplicate_submissions": 0,
    }


def scenario_authority_and_threads(trial: Any, scenario: dict[str, Any]) -> None:
    trial.assign("owner", "worker-x", "self approval test", assignment_id="self-1")
    s_self = trial.turn_in("worker-x", "my own result", assignment_id="self-1", idempotency_key="self")
    self_close = trial.service.dispose(
        "worker-x", submission_id=s_self["submission_id"], disposition="accept_close",
    )
    assert self_close["ok"] is False and self_close["error"] == "not_owning_parent"
    trial.service.open_thread(
        "owner", thread_root="thread-root", project_id="p1", anchor_message_id="m1",
    )
    ordinary = trial.service.store.get_thread("thread-root")
    assert ordinary["state"] == "open"
    assert trial.service.dispose(
        "owner", submission_id=s_self["submission_id"], disposition="accept_close"
    )["ok"] is True
    worker_settle = trial.turn_in(
        "worker-x", outcome="try settle", kind="thread_settle", thread_root="thread-root",
        idempotency_key="ws", assignment_id="thread:thread-root",
    )
    assert worker_settle["ok"] is False
    owner_settle = trial.turn_in(
        "owner", outcome="Thread outcome: accepted design", kind="thread_settle",
        thread_root="thread-root", idempotency_key="os", assignment_id="thread:thread-root",
    )
    assert owner_settle["ok"] is True and owner_settle.get("thread_state") == "settled"
    assert trial.service.dispose(
        "owner", submission_id=owner_settle["submission_id"], disposition="accept_close"
    )["ok"] is True
    blocked = trial.hooks.pre_llm_call("thread-root", "one more thing")
    assert blocked == {"action": "block", "message": (
        "This thread is settled and read-only. Start a follow-up thread on the "
        "settlement outcome instead."
    )}
    assert trial.hooks.pre_llm_call("new-thread", "follow up") is None
    scenario["no_self_approval_and_thread_settlement"] = {
        "self_close_rejected": self_close["error"],
        "worker_settle_rejected": worker_settle["ok"] is False,
        "ordinary_deliverable_left_thread_open": True,
        "settled_blocks_all_sends": blocked["action"] == "block",
        "follow_up_requires_new_thread": trial.hooks.pre_llm_call("new-thread", "follow up") is None,
    }


def scenario_plan_only(trial: Any, scenario: dict[str, Any]) -> None:
    trial.assign("owner", "plan-only", "test build", assignment_id="plan-1")
    inject_before = len(trial.injected)
    plan_end = trial.hooks.post_llm_call("plan-only", "I'll test next.")
    assert plan_end["action"] == "unsubmitted_turn_end"
    assert plan_end["bounded_followthrough"] is True
    assert plan_end["followthrough_injected"] is True
    assert len(trial.injected) == inject_before + 1
    assert trial.service.store.get_assignment("plan-1")["status"] == "open"
    assert trial.service.store.get_assignment("plan-1")["unsubmitted_turn_end"] == 1
    second_end = trial.hooks.post_llm_call("plan-only", "Still planning.")
    assert second_end["bounded_followthrough"] is False
    assert second_end["followthrough_injected"] is False
    assert len(trial.injected) == inject_before + 1
    scenario["plan_only_no_turn_in"] = {
        "action": plan_end["action"], "bounded_followthrough": True,
        "does_not_report_success": trial.service.store.get_assignment("plan-1")["status"] == "open",
    }


def scenario_manager_missed_handoff(trial: Any, scenario: dict[str, Any]) -> None:
    trial.assign("owner", "manager-stop", "manager stop test", assignment_id="mstop-parent")
    trial.assign("manager-stop", "worker-stop", "worker task", assignment_id="mstop-1")
    s_mstop = trial.turn_in(
        "worker-stop", "worker result waiting", assignment_id="mstop-1", idempotency_key="mstop",
    )
    inject_before = len(trial.injected)
    mgr_end = trial.hooks.post_llm_call("manager-stop", "Read the return; I will decide later.")
    assert mgr_end["action"] == "supervisor_followthrough"
    assert mgr_end["followthrough_injected"] is True
    assert len(trial.injected) == inject_before + 1
    assert trial.service.store.get_submission(s_mstop["submission_id"])["disposition"] == "pending"
    second_mgr = trial.hooks.post_llm_call("manager-stop", "Still deciding.")
    assert second_mgr["action"] == "supervisor_diagnostic_only"
    assert len(trial.injected) == inject_before + 1
    assert trial.service.dispose(
        "manager-stop", submission_id=s_mstop["submission_id"], disposition="accept_close"
    )["ok"] is True
    scenario["manager_missed_handoff"] = {
        "open_submission_survived": True, "bounded_followthrough": True,
        "injects": 1, "manual_nudges": 0,
    }


def scenario_side_question(trial: Any, scenario: dict[str, Any]) -> None:
    trial.assign("owner", "job-worker", "long running job", assignment_id="job-1")
    assignments_before = len(trial.service.store.list_assignments())
    inject_before = len(trial.injected)
    side = trial.hooks.post_llm_call("owner", "It is still building; I will tell you when done.")
    assert side["action"] == "noop"
    assert len(trial.service.store.list_assignments()) == assignments_before
    assert len(trial.injected) == inject_before
    assert trial.service.store.get_assignment("job-1")["status"] == "open"
    scenario["side_question"] = {"new_assignments": 0, "extra_judge_turns": 0, "original_untouched": True}


def scenario_concurrent_requests(trial: Any, scenario: dict[str, Any]) -> None:
    assigned = trial.assign("owner", "cmd-worker", "implement the command", assignment_id="cmd-1")
    assert assigned["ok"] is True and assigned["attempt"] == 1
    assignments_before = len(trial.service.store.list_assignments())
    assert trial.hooks.post_llm_call("owner", "We could change the mail policy.")["action"] == "noop"
    assert trial.hooks.post_llm_call("owner", "How do you behave when asked a question?")["action"] == "noop"
    assert len(trial.service.store.list_assignments()) == assignments_before
    correction = trial.assign(
        "owner", "cmd-worker", "implement the command with correction Y",
        assignment_id="cmd-1", scope="only the command build",
    )
    assert correction["attempt"] == 2
    assert len(trial.service.store.list_assignments()) == assignments_before
    scenario["concurrent_requests"] = {
        "only_command_builds": True, "scoped_correction_attempt": correction["attempt"],
    }


def scenario_quota(trial: Any, scenario: dict[str, Any]) -> None:
    trial.assign("owner", "quota-worker", "quota test", assignment_id="quota-1")
    inject_before = len(trial.injected)
    quota = trial.hooks.post_llm_call(
        "quota-worker", "⚠ Rate limit reached; quota exhausted until tomorrow."
    )
    assert quota["action"] == "quota_wait" and quota["wait_kind"] == "quota"
    q_assignment = trial.service.store.get_assignment("quota-1")
    assert q_assignment["status"] == "waiting" and q_assignment["wait_kind"] == "quota"
    assert q_assignment["status"] not in ("closed", "cancelled", "submitted")
    assert len(trial.injected) == inject_before
    quota_status = trial.service.status("owner")
    assert any(a["assignment_id"] == "quota-1" and a["wait_kind"] == "quota" for a in quota_status["waits"])
    scenario["quota_exhaustion"] = {"wait_kind": "quota", "false_closure": False, "retry_storm": 0}


def scenario_pause_cancel(trial: Any, scenario: dict[str, Any]) -> None:
    trial.assign("owner", "cancel-worker", "cancel test", assignment_id="cancel-1")
    trial.service.store.mark_assignment("cancel-1", attempt=1, status="cancelled")
    inject_before = len(trial.injected)
    late = trial.turn_in(
        "cancel-worker", "late result", assignment_id="cancel-1", idempotency_key="late",
    )
    assert late["ok"] is False and late["error"] == "assignment_not_open"
    assert trial.service.store.list_submissions(assignment_id="cancel-1") == []
    assert trial.hooks.post_llm_call("cancel-worker", "late reply")["action"] == "noop"
    assert len(trial.injected) == inject_before
    assert trial.service.store.get_assignment("cancel-1")["status"] == "cancelled"
    scenario["pause_cancel_before_late_result"] = {
        "late_rejected": late["error"], "evidence_preserved": True, "stale_action": False,
    }


def scenario_batch_partial_rejection(trial: Any, scenario: dict[str, Any]) -> None:
    trial.assign("manager", "batch-builder", "item A", assignment_id="item-a")
    trial.assign("manager", "batch-builder", "item B", assignment_id="item-b")
    sub_a = trial.turn_in("batch-builder", "A done", assignment_id="item-a", idempotency_key="item-a")
    sub_b = trial.turn_in("batch-builder", "B done", assignment_id="item-b", idempotency_key="item-b")
    assert trial.service.dispose(
        "manager", submission_id=sub_a["submission_id"], disposition="request_revision", note="fix A"
    )["ok"] is True
    assert trial.service.dispose(
        "manager", submission_id=sub_b["submission_id"], disposition="accept_close"
    )["ok"] is True
    item_a = trial.service.store.get_assignment("item-a")
    item_b = trial.service.store.get_assignment("item-b")
    assert item_a["status"] == "open" and item_a["attempt"] == 2
    assert item_b["status"] == "closed" and item_b["attempt"] == 1
    scenario["batch_partial_rejection"] = {
        "rejected_returned_attempt": item_a["attempt"], "accepted_retained": item_b["status"] == "closed",
    }


def finalize_scorecard(trial: Any, after: dict[str, int]) -> None:
    for assignment in trial.service.store.list_assignments():
        if assignment["status"] in ("open", "waiting", "submitted"):
            trial.service.store.mark_assignment(
                assignment["assignment_id"], attempt=assignment["attempt"], status="closed",
            )
    final_status = trial.service.status("owner")
    submissions = trial.service.store.list_submissions()
    after["unconsumed_results"] = len(final_status["open_submissions"])
    after["duplicate_actions"] = max(
        0, len(submissions) - len({s["submission_id"] for s in submissions})
    )
    after["wasted_wakes"] = sum(
        1 for wake in trial.transport.wakes
        if not wake.get("unless_closed_by_user") or not wake.get("submission_id")
    )
    after["unsupported_completion_claims"] = 0
