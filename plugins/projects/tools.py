"""Projects tool declarations (SDK tools)."""

from __future__ import annotations

from typing import Any, Literal, Optional

from hermes_sdk import ToolCall

from .runtime import runtime_for_context

WORK_DESCRIPTION = (
    "Supervised project work: bind one assignment before starting it (assign), record the owning "
    "supervisor's disposition for a submission (dispose), inspect outcomes and waits (status), or "
    "reconcile failed deliveries with the same submission_id and surface stalled work (recover)."
)
TURN_IN_DESCRIPTION = (
    "Turn in an assignment outcome or explicitly settle a registered thread in one call. Saves "
    "durably before delivery, sends through the native return path, and ends this turn cleanly on a "
    "native turn (no extra model call and no separate mail). Workers can never accept their own "
    "work or lock a thread; only an explicit kind='thread_settle' from the owning parent locks a "
    "registered thread, and General can never be locked."
)
THREAD_DESCRIPTION = (
    "Project threads: open a message-anchored thread with a lazy suggested folder (open), post one "
    "shared-awareness update that wakes only an explicit target while siblings catch up passively "
    "on their next turn (update), promote a thread's outcome into a fresh local assignment as the "
    "project Owner only (promote), or settle-and-handoff a structured outcome to another project's "
    "Owner without moving the thread or transcript (handoff)."
)


def _error(exc: Exception, default_code: str) -> dict[str, Any]:
    code = getattr(exc, "code", None) or default_code
    message = getattr(exc, "message", None) or str(exc)
    return {"ok": False, "error": code, "message": message}


def project_work(
    call: ToolCall,
    action: Literal["assign", "dispose", "status", "recover"] = "status",
    project_id: str = "",
    assignment_id: str = "",
    assignee_root: str = "",
    outcome: str = "",
    scope: str = "",
    expected_evidence: str = "",
    handoff_rule: str = "",
    runtime_kind: str = "session",
    runtime_ref: str = "",
    linked_issue: str = "",
    linked_question_ids: Optional[list[str]] = None,
    parent_assignment_id: str = "",
    submission_id: str = "",
    disposition: str = "",
    note: str = "",
    action_ref: str = "",
    successor_assignment_id: str = "",
    attempt: Optional[int] = None,
) -> dict[str, Any]:
    """Manage supervised project work: assign, dispose, status or recover.

    action='assign' binds one stable assignment with a single owning parent, assignee, attempt,
    expected evidence and optional handoff rule; re-assigning the same assignment bumps its attempt
    so stale attempts cannot close or supersede it. action='dispose' records accept_close,
    request_revision (bumps the attempt), assign_next, park_wait, stop or cancel for one actionable
    submission; only the owning parent may dispose. action='status' lists active assignments, open
    submissions, waits (including quota waits), failed deliveries, unsubmitted worker turns and
    stalled idle supervisors. action='recover' reconciles lost receipts and retries failed
    deliveries with the SAME submission_id.
    """
    service = runtime_for_context(call)
    if action == "assign":
        try:
            return service.assign(
                call.session_id,
                assignee_root=assignee_root,
                project_id=project_id,
                outcome=outcome,
                scope=scope,
                assignment_id=assignment_id,
                expected_evidence=expected_evidence or None,
                handoff_rule=handoff_rule or None,
                runtime_kind=runtime_kind,
                runtime_ref=runtime_ref or None,
                linked_issue=linked_issue or None,
                linked_question_ids=linked_question_ids or [],
                parent_assignment_id=parent_assignment_id or None,
            )
        except Exception as exc:  # health: allow BLE001 -- tool boundary returns structured refusal to the model
            return _error(exc, "assign_failed")
    if action == "dispose":
        try:
            return service.dispose(
                call.session_id,
                submission_id=submission_id,
                disposition=disposition,
                note=note or None,
                action_ref=action_ref or None,
                successor_assignment_id=successor_assignment_id or None,
            )
        except Exception as exc:  # health: allow BLE001 -- tool boundary returns structured refusal to the model
            return _error(exc, "dispose_failed")
    if action in ("status", "recover"):
        return service.status(call.session_id, action=action)
    return {"ok": False, "error": "invalid_action", "message": f"unknown action {action!r}"}


def project_turn_in(
    call: ToolCall,
    outcome: str,
    kind: Literal["deliverable", "wait", "blocker", "question", "thread_settle"] = "deliverable",
    assignment_id: str = "",
    attempt: Optional[int] = None,
    idempotency_key: str = "",
    evidence_refs: Optional[list[str]] = None,
    obligations: Optional[str] = None,
    recipient_root: Optional[str] = None,
    thread_root: Optional[str] = None,
    active_return: bool = False,
    impact_flag: bool = False,
) -> dict[str, Any]:
    """Turn in one durable outcome and end this turn cleanly (or explicitly settle a thread).

    Infers the active assignment and recipient when unambiguous, saves durably before any
    delivery, and asks the native turn to end with the outcome (zero extra model call). A save
    failure returns a repairable error without ending the turn; a delivery failure keeps the exact
    submission_id for recovery. Workers submit deliverable, wait, blocker or question outcomes and
    can never accept their own work or lock a thread. kind='thread_settle' locks a registered open
    thread and only its owning parent may call it; General (the permanent Owner chat) is never
    registered as a thread and can never be locked.
    """
    service = runtime_for_context(call)
    return service.turn_in(
        call.session_id,
        kind=kind,
        outcome=outcome,
        assignment_id=assignment_id,
        attempt=attempt,
        idempotency_key=idempotency_key,
        evidence_refs=evidence_refs or [],
        obligations=obligations,
        recipient_root=recipient_root,
        thread_root=thread_root,
        active_return=active_return,
        impact_flag=impact_flag,
        request_completion=call.request_turn_completion,
    )


def project_thread(
    call: ToolCall,
    action: Literal["open", "update", "promote", "handoff"] = "open",
    project_id: str = "",
    thread_root: str = "",
    parent_root: str = "",
    anchor_message_id: str = "",
    title: str = "",
    suggested_folder: str = "",
    consequential: bool = False,
    active_listen: bool = False,
    target_root: str = "",
    note_text: str = "",
    file_refs: Optional[list[str]] = None,
    assignee_root: str = "",
    outcome: str = "",
    scope: str = "",
    expected_evidence: str = "",
    assignment_id: str = "",
    target_project_id: str = "",
    target_owner_root: str = "",
    evidence_refs: Optional[list[str]] = None,
    obligations: Optional[list[str]] = None,
    authority_bounds: str = "",
) -> dict[str, Any]:
    """Open, update, promote or hand off a project thread.

    action='open' registers a message-anchored thread under its project with a lazy
    suggested_folder string (the folder is NOT created on disk). action='update' stores one
    shared-awareness update, wakes the explicit target only, advances the sender's cursor and
    leaves sibling participating chats dormant until their next real turn (they then receive
    bounded ordered passive catch-up framed as situational awareness, never instructions).
    action='promote' is strictly local and Owner-only: it creates a fresh assignment from the
    thread's outcome, files and scope; self-promotion, stale forks, non-owners and cross-project
    promotion are rejected (use action='handoff' across projects). action='handoff' settles and
    locks a source thread (or settles the topic without locking General), sends only structured
    outcome, evidence refs, obligations and authority_bounds (never a transcript) to the target
    project's Owner with explicit non-authority framing, and returns the destination chat link.
    """
    service = runtime_for_context(call)
    if action == "open":
        return service.open_thread(
            call.session_id,
            thread_root=thread_root,
            project_id=project_id,
            parent_root=parent_root,
            anchor_message_id=anchor_message_id,
            title=title,
            suggested_folder=suggested_folder,
            consequential=consequential,
            active_listen=active_listen,
        )
    if action == "update":
        return service.update_thread(
            call.session_id,
            project_id=project_id,
            target_root=target_root,
            note_text=note_text,
            file_refs=file_refs or [],
        )
    if action == "promote":
        return service.promote_thread(
            call.session_id,
            thread_root=thread_root,
            assignee_root=assignee_root,
            outcome=outcome,
            scope=scope,
            evidence_refs=evidence_refs or [],
            assignment_id=assignment_id,
            project_id=project_id,
            expected_evidence=expected_evidence,
        )
    if action == "handoff":
        return service.handoff(
            call.session_id,
            target_project_id=target_project_id,
            outcome=outcome,
            authority_bounds=authority_bounds,
            source_project_id=project_id,
            target_owner_root=target_owner_root,
            thread_root=thread_root,
            evidence_refs=evidence_refs or [],
            obligations=obligations,
        )
    return {"ok": False, "error": "invalid_action", "message": f"unknown action {action!r}"}


__all__ = [
    "THREAD_DESCRIPTION",
    "TURN_IN_DESCRIPTION",
    "WORK_DESCRIPTION",
    "project_thread",
    "project_turn_in",
    "project_work",
]
