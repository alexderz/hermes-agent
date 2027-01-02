"""Lightweight native project hooks (no polling loop, no shadow workflow engine).

- pre_llm_call: refuse new turns on a settled thread across every send path, and
  deliver bounded ordered passive catch-up from unread project updates.
- post_llm_call / on_session_end: only act for sessions that actually own an open
  assignment or an unconsumed submission; ordinary chat and side questions are a no-op.
"""

from __future__ import annotations

from typing import Any, Callable, Optional

from .service import ProjectService

SETTLED_THREAD_MESSAGE = (
    "This thread is settled and read-only. Start a follow-up thread on the settlement "
    "outcome instead."
)

_QUOTA_MARKERS = (
    "quota", "rate limit", "rate-limit", "usage limit", "limit reached",
    "too many requests", "out of tokens", "token limit", "429",
)


def is_quota_wall_reply(text: str) -> bool:
    """A 1-line ``⚠`` reply reporting quota / rate-limit exhaustion."""
    lines = [line.strip() for line in str(text or "").splitlines() if line.strip()]
    if not lines or len(lines) > 2:
        return False
    first = lines[0]
    if not first.startswith("⚠"):
        return False
    lowered = " ".join(lines).lower()
    return any(marker in lowered for marker in _QUOTA_MARKERS)


class ProjectsHooks:
    """Stateless hook logic over one ProjectService."""

    def __init__(
        self, service: ProjectService, *, inject: Optional[Callable[[str], bool]] = None
    ) -> None:
        self.service = service
        self.inject = inject

    def _inject(self, text: str, inject: Optional[Callable[[str], bool]] = None) -> bool:
        injector = inject or self.inject
        if injector is None:
            return False
        try:
            return bool(injector(text))
        except Exception:  # health: allow BLE001 -- hook injection is best-effort and must not break the turn
            return False

    def pre_llm_call(self, session_id: str, user_message: Any = "") -> Optional[dict[str, Any]]:
        root = self.service.root_for(session_id)
        if not root:
            return None
        if self.service.store.is_thread_settled(root):
            return {"action": "block", "message": SETTLED_THREAD_MESSAGE}
        parts: list[str] = []
        catch_up = self.service.catch_up_root(root)
        if catch_up:
            parts.append(catch_up)
        thread = self.service.store.get_thread(root)
        if thread is not None and thread["state"] == "open" and thread.get("suggested_folder"):
            parts.append(
                "Projects: this thread's suggested folder (lazy, not created until first write): "
                f"{thread['suggested_folder']}"
            )
        if parts:
            return {"action": "add_context", "context": "\n\n".join(parts)}
        return None

    def post_llm_call(
        self, session_id: str, assistant_response: str = "", *,
        interrupted: bool = False, failed: bool = False,
        inject: Optional[Callable[[str], bool]] = None,
    ) -> dict[str, Any]:
        if interrupted or failed:
            return {"action": "noop"}
        root = self.service.root_for(session_id)
        if not root:
            return {"action": "noop"}
        assignment = self.service.store.active_assignment_for_assignee(root)
        pending = self._pending_for(root)
        if pending:
            return self._supervisor_turn_end(pending, inject)
        if assignment is None:
            return {"action": "noop", "noop": True}
        # A truthful wait (project_turn_in kind='wait' or a quota wall) is already recorded.
        if assignment["status"] != "open":
            return {"action": "noop", "noop": True}
        # A Manager supervising an active child assignment is not an idle worker end.
        if self.service.store.active_assignment_for_parent(root) is not None:
            return {"action": "noop", "noop": True}
        return self._worker_turn_end(assignment, assistant_response, inject)

    def _pending_for(self, root: str) -> list[dict[str, Any]]:
        rows = self.service.store.list_submissions(recipient_root=root, disposition="pending")
        return [
            row for row in rows
            if row["kind"] != "thread_settle" and self.service.assignment_open_for(row)
        ]

    def _worker_turn_end(
        self, assignment: dict[str, Any], reply: str, inject: Optional[Callable[[str], bool]]
    ) -> dict[str, Any]:
        if is_quota_wall_reply(reply):
            first_line = next(
                (line.strip() for line in str(reply).splitlines() if line.strip()), ""
            )
            self.service.store.mark_assignment(
                assignment["assignment_id"], attempt=assignment["attempt"],
                status="waiting", wait_kind="quota", wait_condition=first_line,
            )
            return {
                "action": "quota_wait", "assignment_id": assignment["assignment_id"],
                "attempt": assignment["attempt"], "wait_kind": "quota",
            }
        allowed = self.service.store.record_unsubmitted_turn_end(
            assignment["assignment_id"], attempt=assignment["attempt"],
        )
        injected = False
        if allowed:
            injected = self._inject(
                f"Projects: assignment {assignment['assignment_id']} "
                f"(attempt {assignment['attempt']}) ended without project_turn_in. "
                "There is no registered wait or result. Continue the actionable step and turn "
                "the outcome in with project_turn_in, or record a truthful wait/blocker. "
                "Do not report success without turning in.",
                inject,
            )
        return {
            "action": "unsubmitted_turn_end" if allowed else "unsubmitted_turn_end_diagnostic",
            "assignment_id": assignment["assignment_id"],
            "attempt": assignment["attempt"],
            "bounded_followthrough": bool(allowed),
            "followthrough_injected": injected,
        }

    def _supervisor_turn_end(
        self, pending: list[dict[str, Any]], inject: Optional[Callable[[str], bool]]
    ) -> dict[str, Any]:
        nudged: list[str] = []
        for submission in pending:
            assignment = self.service.store.get_assignment(submission["assignment_id"])
            if assignment is not None and assignment["status"] in ("paused", "cancelled", "closed"):
                continue
            if not self.service.store.claim_supervisor_nudge(submission["submission_id"]):
                continue
            nudged.append(submission["submission_id"])
        injected = False
        if nudged:
            injected = self._inject(
                "Projects: you ended your turn with unconsumed submission(s) "
                + ", ".join(nudged)
                + ". Record a disposition with project_work(action='dispose') or continue the "
                "authorized next step.",
                inject,
            )
        if not nudged:
            return {
                "action": "supervisor_diagnostic_only",
                "submission_ids": [s["submission_id"] for s in pending],
            }
        return {
            "action": "supervisor_followthrough", "submission_ids": nudged,
            "bounded_followthrough": True, "followthrough_injected": injected,
        }

    def on_session_end(
        self, session_id: str, *, completed: bool = False, failed: bool = False,
        interrupted: bool = False, turn_exit_reason: Optional[str] = None,
    ) -> dict[str, Any]:
        root = self.service.root_for(session_id)
        if not root:
            return {"action": "noop"}
        assignment = self.service.store.active_assignment_for_assignee(root)
        if interrupted is True:
            if assignment is not None:
                # Preserve evidence: never start a stale action or mark a false wait.
                return {
                    "action": "interrupted_preserved",
                    "assignment_id": assignment["assignment_id"],
                    "attempt": assignment["attempt"],
                }
            return {"action": "noop"}
        if failed:
            return {"action": "noop"}
        # Successful turns are classified by post_llm_call (which has the reply text);
        # this end hook only records interrupted evidence without a stale action.
        return {"action": "noop"}


__all__ = ["SETTLED_THREAD_MESSAGE", "ProjectsHooks", "is_quota_wall_reply"]
