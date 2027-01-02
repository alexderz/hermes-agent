"""Regression tests for the Stage 1 R1 review remediation (B2-B6, N1, N2, N3, N5, N6)."""

from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

from hermes_sdk import SetupContext
from hermes_sdk.hooks import AddContext

from plugins.projects import plugin as projects_plugin
from plugins.projects import runtime, sdk_hooks
from plugins.projects.runtime import (
    cleanup_services,
    forget_runtime,
    runtime_for_context,
)
from plugins.projects.store import ProjectStore
from tests.plugins.projects.support import Trial


def _trial(tmp_path, **kwargs):
    return Trial(
        tmp_path,
        owner_lookup=kwargs.get("owner_lookup", {"p1": "owner", "p2": "dest-owner"}),
        project_lookup=kwargs.get("project_lookup", {}),
    )


# ── B2: truthful wait and supervising managers never trigger false nudges ───


def test_truthful_wait_turn_in_does_not_trigger_unsubmitted_nudge(tmp_path):
    trial = _trial(tmp_path)
    trial.assign("owner", "worker", "build", assignment_id="wait-1")

    result = trial.turn_in(
        "worker", "Waiting on upstream CI", kind="wait", assignment_id="wait-1",
        idempotency_key="wait-key",
    )
    assert result["ok"] is True and result["delivered"] is True
    assignment = trial.service.store.get_assignment("wait-1")
    assert assignment["status"] == "waiting" and assignment["wait_kind"] == "external"

    injected_before = len(trial.injected)
    outcome = trial.hooks.post_llm_call("worker", "Still waiting on CI.")
    assert outcome["action"] == "noop"
    assert len(trial.injected) == injected_before
    assert trial.service.store.get_assignment("wait-1")["unsubmitted_turn_end"] == 0


def test_quota_waiting_worker_subsequent_reply_is_not_nudged(tmp_path):
    trial = _trial(tmp_path)
    trial.assign("owner", "quota-worker", "build", assignment_id="quota-1")

    quota = trial.hooks.post_llm_call(
        "quota-worker", "⚠ Rate limit reached; quota exhausted until tomorrow."
    )
    assert quota["action"] == "quota_wait"
    injected_before = len(trial.injected)

    outcome = trial.hooks.post_llm_call("quota-worker", "Normal update while parked.")
    assert outcome["action"] == "noop"
    assert len(trial.injected) == injected_before
    assert trial.service.store.get_assignment("quota-1")["unsubmitted_turn_end"] == 0


def test_supervising_manager_with_active_child_is_not_nudged(tmp_path):
    trial = _trial(tmp_path)
    trial.assign("owner", "manager", "fix bug", assignment_id="mgr-parent")
    trial.assign("manager", "child", "child work", assignment_id="child-1")

    injected_before = len(trial.injected)
    outcome = trial.hooks.post_llm_call("manager", "Coordinating the active child.")

    assert outcome["action"] == "noop"
    assert len(trial.injected) == injected_before
    assert trial.service.store.get_assignment("mgr-parent")["unsubmitted_turn_end"] == 0


# ── B3: owner thread_settle self-delivery, disposition and idempotency ───────


def test_owner_thread_settle_is_local_accepted_and_idempotent(tmp_path):
    trial = _trial(tmp_path)
    service = trial.service
    service.open_thread(
        "owner", thread_root="topic-a", project_id="p1", title="Topic A",
        suggested_folder="notes/topic-a",
    )
    completions = []

    def complete(text, *, reason="tool_completed_turn"):
        completions.append((text, reason))
        return True

    result = service.turn_in(
        "owner", outcome="Settled with a clear outcome.", kind="thread_settle",
        thread_root="topic-a", idempotency_key="settle-1", request_completion=complete,
    )

    assert result["ok"] is True
    assert result["delivered"] is True
    assert result["delivery_status"] == "delivered"
    assert result["thread_state"] == "settled"
    assert result["turn_ended"] is True
    assert completions == [("Settled with a clear outcome.", "tool_completed_turn")]
    assert trial.transport.deliver_calls == []

    submission = service.store.get_submission(result["submission_id"])
    assert submission["disposition"] == "accepted"
    assert submission["delivery_status"] == "delivered"
    assert submission["intercom_message_id"] is None
    assert submission["delivery_error"] is None

    status = service.status("owner")
    assert status["failed_deliveries"] == []
    assert status["open_submissions"] == []

    replay = service.turn_in(
        "owner", outcome="Settled with a clear outcome.", kind="thread_settle",
        thread_root="topic-a", idempotency_key="settle-1", request_completion=complete,
    )
    assert replay["ok"] is True and replay["duplicate"] is True
    assert replay["submission_id"] == result["submission_id"]
    assert replay["delivered"] is True
    assert trial.transport.deliver_calls == []


# ── B4: handoff failure truthfulness and recovery ────────────────────────────


def test_failed_handoff_is_failed_and_recovered_through_deliver_handoff(tmp_path):
    trial = _trial(tmp_path)
    service = trial.service
    service.open_thread("owner", thread_root="topic-a", project_id="p1", title="Topic A")
    trial.transport.fail_next = True

    result = service.handoff(
        "topic-a", source_project_id="p1", target_project_id="p2",
        outcome="Delivered feature X with verified checks",
        authority_bounds="Destination Owner may assign follow-up only",
    )

    assert result["ok"] is True and result["delivered"] is False
    assert result["delivery_error"]
    handoff_id = result["handoff_id"]
    settlement_id = result["settlement_submission_id"]
    submission = service.store.get_submission(settlement_id)
    assert submission["kind"] == "thread_settle"
    assert submission["delivery_status"] == "failed"
    assert submission["intercom_message_id"] is None
    handoff_row = service.store.get_handoff(handoff_id)
    assert handoff_row["intercom_message_id"] is None

    status = service.status("owner")
    assert [item["handoff_id"] for item in status["failed_handoffs"]] == [handoff_id]
    assert [item["submission_id"] for item in status["failed_deliveries"]] == [settlement_id]

    recovered = service.status("owner", action="recover")

    handoff_calls = [
        call for call in trial.transport.deliver_calls
        if call["key"] == f"project-handoff-{handoff_id}"
    ]
    assert len(handoff_calls) == 2
    assert all(call["target"] == "dest-owner" for call in handoff_calls)
    assert all(call["target"] != "owner" for call in trial.transport.deliver_calls)
    assert handoff_row["handoff_id"] not in {
        item["handoff_id"] for item in service.status("owner")["failed_handoffs"]
    }
    entry = next(item for item in recovered["recovery"] if item.get("handoff_id") == handoff_id)
    assert entry["delivered"] is True
    assert entry["submission_id"] == settlement_id
    assert entry["target_owner_root"] == "dest-owner"
    final_handoff = service.store.get_handoff(handoff_id)
    assert final_handoff["intercom_message_id"]
    final_submission = service.store.get_submission(settlement_id)
    assert final_submission["delivery_status"] == "queued"
    assert final_submission["intercom_message_id"] == final_handoff["intercom_message_id"]


# ── B5: update cursor gap preservation ───────────────────────────────────────


def test_update_cursor_gap_preserves_earlier_unread_update_for_target(tmp_path):
    trial = _trial(tmp_path)
    service = trial.service
    service.open_thread("owner", thread_root="topic-a", project_id="p1", title="Topic A")
    service.open_thread("owner", thread_root="topic-b", project_id="p1", title="Topic B")

    first = service.update_thread(
        "topic-b", project_id="p1", target_root="owner", note_text="Update #1 for owner",
    )
    assert first["ok"] is True and first["woken_root"] == "owner"
    assert service.store.get_cursor("topic-a", "p1") == 0

    second = service.update_thread(
        "owner", project_id="p1", target_root="topic-a", note_text="Update #2 for topic-a",
    )
    assert second["ok"] is True and second["woken_root"] == "topic-a"
    assert len([w for w in trial.transport.wakes if w["target"] == "topic-a"]) == 1

    catch_up = trial.hooks.pre_llm_call("topic-a", "a real turn")
    assert catch_up is not None and catch_up["action"] == "add_context"
    context = catch_up["context"]
    assert "Update #1 for owner" in context
    assert "Update #2 for topic-a" not in context
    assert service.store.get_cursor("topic-a", "p1") == first["update"]["update_id"]

    next_turn = trial.hooks.pre_llm_call("topic-a", "next turn")
    if next_turn is not None:
        assert "Project updates" not in next_turn["context"]


def test_update_cursor_gap_preserves_earlier_unread_update_for_sender(tmp_path):
    trial = _trial(tmp_path)
    service = trial.service
    service.open_thread("owner", thread_root="topic-a", project_id="p1", title="Topic A")
    service.open_thread("owner", thread_root="topic-b", project_id="p1", title="Topic B")

    first = service.update_thread(
        "topic-b", project_id="p1", target_root="owner", note_text="Update #1 for owner",
    )
    service.update_thread(
        "topic-a", project_id="p1", target_root="owner", note_text="Update #2 from topic-a",
    )

    catch_up = trial.hooks.pre_llm_call("topic-a", "a real turn")
    context = catch_up["context"]
    assert "Update #1 for owner" in context
    assert "Update #2 from topic-a" not in context
    assert service.store.get_cursor("topic-a", "p1") == first["update"]["update_id"]


# ── B6: suggested_folder sanitization and turn context ───────────────────────


def test_open_thread_rejects_unsafe_suggested_folders(tmp_path):
    trial = _trial(tmp_path)
    service = trial.service
    unsafe = [
        "/absolute/path", "\\server\\share", "C:\\temp\\dir", "C:relative",
        "notes/../escape", "bad\x01name", "line\nbreak", "del\x7fchar",
    ]
    for folder in unsafe:
        result = service.open_thread(
            "owner", thread_root="topic-unsafe", project_id="p1",
            suggested_folder=folder,
        )
        assert result["ok"] is False, folder
        assert result["error"] == "invalid_suggested_folder"
    assert service.store.get_thread("topic-unsafe") is None


def test_lazy_suggested_folder_sanitizes_project_id(tmp_path):
    trial = _trial(
        tmp_path,
        project_lookup={"p1/../../evil": {"id": "p1/../../evil", "primary_path": ""}},
    )
    opened = trial.service.open_thread(
        "owner", thread_root="topic-a", project_id="p1/../../evil", title="Tricky Title",
    )
    assert opened["ok"] is True
    folder = opened["suggested_folder"]
    assert folder == "projects/p1-evil/tricky-title"
    assert ".." not in folder and "/.." not in folder


def test_pre_llm_call_appends_suggested_folder_and_merges_catch_up(tmp_path):
    trial = _trial(tmp_path)
    service = trial.service
    service.open_thread(
        "owner", thread_root="topic-a", project_id="p1", title="Topic A",
        suggested_folder="notes/topic-a",
    )

    alone = trial.hooks.pre_llm_call("topic-a", "hello")
    assert alone is not None and alone["action"] == "add_context"
    assert "notes/topic-a" in alone["context"]
    assert "Project updates" not in alone["context"]
    assert trial.hooks.pre_llm_call("ordinary-chat", "hello") is None

    service.store.add_thread_update(
        project_id="p1", sender_root="owner", target_root="other-chat",
        note_text="Shared context note", file_refs=[],
    )
    merged = trial.hooks.pre_llm_call("topic-a", "second turn")
    assert merged["action"] == "add_context"
    assert "notes/topic-a" in merged["context"]
    assert "Shared context note" in merged["context"]
    assert "Project updates" in merged["context"]


def test_sdk_pre_llm_call_returns_add_context_for_suggested_folder(tmp_path):
    data_dir = tmp_path / "profile" / "plugin-data" / "projects"
    forget_runtime(data_dir)
    services = SimpleNamespace(
        data_dir=data_dir,
        sessions=SimpleNamespace(lineage=lambda sid: (sid,)),
        session=SimpleNamespace(inject=lambda text: True),
        tools=None,
    )
    ctx = SimpleNamespace(services=services)
    service = runtime_for_context(ctx)
    service.open_thread(
        "owner", thread_root="topic-sdk", project_id="p1", title="SDK",
        suggested_folder="notes/sdk",
    )
    try:
        event = SimpleNamespace(session_id="topic-sdk", user_message="hello")
        action = sdk_hooks.pre_llm_call(ctx, event)
        assert isinstance(action, AddContext)
        assert "notes/sdk" in action.text

        plain = SimpleNamespace(session_id="plain-chat", user_message="hello")
        assert sdk_hooks.pre_llm_call(ctx, plain) is None
    finally:
        forget_runtime(data_dir)


# ── N1: atomic thread update ids and IMMEDIATE write transactions ────────────


def test_concurrent_store_writers_get_unique_thread_update_ids(tmp_path):
    db_path = tmp_path / "plugin-data" / "projects" / "projects.db"
    ProjectStore(db_path)
    workers = 4
    per_worker = 5
    barrier = threading.Barrier(workers)

    def write(index: int) -> list[int]:
        store = ProjectStore(db_path)
        barrier.wait()
        ids = []
        for step in range(per_worker):
            row = store.add_thread_update(
                project_id="p1", sender_root=f"sender-{index}", target_root="owner",
                note_text=f"note {index}-{step}", file_refs=[],
            )
            ids.append(int(row["update_id"]))
        return ids

    with ThreadPoolExecutor(max_workers=workers) as pool:
        results = [future.result() for future in [pool.submit(write, i) for i in range(workers)]]

    ids = [update_id for group in results for update_id in group]
    assert len(ids) == workers * per_worker
    assert len(set(ids)) == len(ids)
    store = ProjectStore(db_path)
    rows = store.list_updates_after("p1", 0)
    assert len(rows) == workers * per_worker
    assert sorted(int(row["update_id"]) for row in rows) == list(range(1, len(rows) + 1))


# ── N2: recipient/thread root normalization and self-recipient rejection ─────


def test_turn_in_normalizes_recipient_and_thread_roots(tmp_path):
    trial = _trial(tmp_path)
    trial.lineage["owner-tip"] = "owner"
    trial.lineage["worker-tip"] = "worker"
    trial.lineage["topic-a-tip"] = "topic-a"
    trial.assign("owner", "worker", "build", assignment_id="norm-1")
    trial.service.open_thread("owner", thread_root="topic-a", project_id="p1", title="Topic A")

    ok = trial.service.turn_in(
        "worker-tip", outcome="Done with evidence", assignment_id="norm-1",
        idempotency_key="norm-key", recipient_root="owner-tip", thread_root="topic-a-tip",
    )
    assert ok["ok"] is True
    submission = trial.service.store.get_submission(ok["submission_id"])
    assert submission["sender_root"] == "worker"
    assert submission["recipient_root"] == "owner"
    assert submission["thread_root"] == "topic-a"

    trial.assign("owner", "worker-2", "build 2", assignment_id="norm-2")
    self_recipient = trial.service.turn_in(
        "worker-2", outcome="Loopback", assignment_id="norm-2",
        idempotency_key="norm-self", recipient_root="worker-2",
    )
    assert self_recipient["ok"] is False and self_recipient["error"] == "self_recipient"

    conflict = trial.service.turn_in(
        "worker-2", outcome="Wrong parent", assignment_id="norm-2",
        idempotency_key="norm-conflict", recipient_root="other-chat",
    )
    assert conflict["ok"] is False and conflict["error"] == "parent_conflict"


# ── N3: runtime lock, activation isolation and unload cleanup ────────────────


def test_runtime_activation_isolation_and_unload_cleanup(tmp_path):
    data_a = tmp_path / "profile-a" / "plugin-data" / "projects"
    data_b = tmp_path / "profile-b" / "plugin-data" / "projects"
    services_a = SimpleNamespace(
        data_dir=data_a, sessions=SimpleNamespace(lineage=lambda sid: ("a-root",)),
    )
    services_b = SimpleNamespace(
        data_dir=data_b, sessions=SimpleNamespace(lineage=lambda sid: ("b-root",)),
    )
    ctx_a = SimpleNamespace(services=services_a)
    ctx_b = SimpleNamespace(services=services_b)

    unloaded: list[object] = []
    setup_ctx = SetupContext(
        plugin_id="projects", services=services_a, _on_unload=unloaded.append,
        _spawn=lambda *a, **k: None,
    )
    cleanup = projects_plugin.initializer(setup_ctx)
    assert callable(cleanup)

    service_a = runtime_for_context(ctx_a)
    service_b = runtime_for_context(ctx_b)
    assert service_a is not service_b
    assert service_a.root_for("x") == "a-root"
    assert service_b.root_for("x") == "b-root"
    assert runtime_for_context(ctx_a) is service_a
    assert service_a.root_for("x") == "a-root"  # B did not clobber A

    cleanup()
    fresh_a = runtime_for_context(ctx_a)
    assert fresh_a is not service_a
    cleanup_services(services_b)
    forget_runtime(data_a)
    forget_runtime(data_b)


# ── N6: participant_projects ignores inactive assignments ────────────────────


def test_participant_projects_limits_assignments_to_active_statuses(tmp_path):
    store = ProjectStore(tmp_path / "plugin-data" / "projects" / "projects.db")
    store.assign(
        parent_root="owner", assignee_root="worker", outcome="open",
        project_id="p-open", assignment_id="a-open",
    )
    store.assign(
        parent_root="owner", assignee_root="worker", outcome="closed",
        project_id="p-closed", assignment_id="a-closed",
    )
    store.mark_assignment("a-closed", attempt=1, status="closed")
    store.assign(
        parent_root="owner", assignee_root="worker", outcome="paused",
        project_id="p-paused", assignment_id="a-paused",
    )
    store.mark_assignment("a-paused", attempt=1, status="paused")
    store.assign(
        parent_root="owner", assignee_root="worker", outcome="submitted",
        project_id="p-submitted", assignment_id="a-submitted",
    )
    store.mark_assignment("a-submitted", attempt=1, status="submitted")

    projects = store.participant_projects("owner")

    assert "p-open" in projects
    assert "p-paused" in projects
    assert "p-submitted" in projects
    assert "p-closed" not in projects
