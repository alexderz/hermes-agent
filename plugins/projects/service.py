"""Project runtime service: durable store, native delivery, threads and handoffs."""

from __future__ import annotations

import json
import logging
import re
import sqlite3
import uuid
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Optional
from urllib.parse import quote, quote_plus

from .delivery import DeliveryManager, DeliveryTransport, IntercomToolTransport
from .store import ProjectError, ProjectStore

logger = logging.getLogger(__name__)

CATCHUP_MAX_UPDATES = 20
CATCHUP_MAX_CHARS = 4000
_NOTE_CLIP_CHARS = 500
_HANDOFF_NON_AUTHORITY = (
    "Handoff outcome only — does not move assignments or imply execution authority"
)
_ROLE_LINE = re.compile(
    r"^\s*(?:<\|im_start\|>|\[?(?:user|assistant|system|tool|human|ai)\]?\s*[:>])", re.IGNORECASE
)


def looks_like_transcript(text: str) -> bool:
    """True for a raw transcript blob (role-labelled lines or a JSON message list)."""
    stripped = str(text or "").strip()
    if not stripped:
        return False
    try:
        parsed = json.loads(stripped)
    except ValueError:
        parsed = None
    if isinstance(parsed, list) and parsed and all(
        isinstance(item, dict)
        and "role" in item
        and ("content" in item or "text" in item)
        for item in parsed
    ):
        return True
    lines = [line for line in stripped.splitlines() if line.strip()]
    role_lines = sum(1 for line in lines if _ROLE_LINE.match(line))
    return role_lines >= 3


class MemoryTransport:
    """Default transport when a hook has no tool context: records nothing, sends nothing."""

    def deliver(
        self, target: str, text: str, submission_id: str, *, key: str,
        unless_closed_by_user: bool = True,
    ) -> dict[str, Any]:
        return {"ok": False, "error": "no_transport"}

    def lookup_admission(self, target: str, submission_id: str) -> dict[str, Any]:
        return {"outcome": "unavailable"}


def _transcript_safe_obligations(obligations: Any) -> Optional[list[str]]:
    if obligations is None:
        return None
    if isinstance(obligations, str):
        text = obligations.strip()
        return [text] if text else []
    return [str(item) for item in obligations if str(item).strip()]


class ProjectService:
    """One profile's Projects runtime (store, delivery, identity resolution)."""

    def __init__(
        self,
        data_dir: Path,
        *,
        transport: Optional[DeliveryTransport] = None,
        lineage_lookup: Optional[Callable[[str], Iterable[str]]] = None,
        owner_lookup: Optional[Callable[[str], Optional[str]]] = None,
        project_lookup: Optional[Callable[[str], Optional[Mapping[str, Any]]]] = None,
        profile_home: Optional[Path] = None,
        event_sink: Optional[Callable[[str, dict[str, Any]], Any]] = None,
    ) -> None:
        self.data_dir = Path(data_dir)
        self.store = ProjectStore(self.data_dir / "projects.db")
        self._custom_transport = transport is not None
        self.transport: DeliveryTransport = transport or MemoryTransport()
        self.delivery = DeliveryManager(self.store, self.transport)
        self.lineage_lookup = lineage_lookup
        self.owner_lookup = owner_lookup
        self.project_lookup = project_lookup
        self.profile_home = Path(profile_home) if profile_home is not None else None
        self.event_sink = event_sink

    def set_event_sink(
        self, sink: Optional[Callable[[str, dict[str, Any]], Any]]
    ) -> None:
        """Bind the profile's plugin event emitter for live UI synchronization."""
        self.event_sink = sink

    def _emit(self, event: str, payload: dict[str, Any]) -> None:
        sink = self.event_sink
        if sink is None:
            return
        try:
            sink(event, payload)
        except Exception:  # health: allow BLE001 -- event delivery never fails a mutation
            logger.error("projects event %s failed", event, exc_info=True)

    # ── identity and profile lookups ────────────────────────────────────────

    def set_transport(self, transport: DeliveryTransport, *, custom: bool = True) -> None:
        self.transport = transport
        self.delivery.transport = transport
        self._custom_transport = custom

    def use_tool_transport(self, tools_service: Any) -> None:
        """Bind the running tool's tools service for default intercom delivery."""
        if not self._custom_transport:
            self.set_transport(IntercomToolTransport(tools_service=tools_service), custom=False)

    def root_for(self, session_id: str) -> str:
        session_id = str(session_id or "")
        if not session_id:
            return ""
        if self.lineage_lookup is not None:
            try:
                chain = list(self.lineage_lookup(session_id) or ())
            except Exception:  # health: allow BLE001 -- lineage lookup failure falls back to the session id
                chain = []
            if chain:
                return str(chain[0])
        return session_id

    def _projects_db_path(self) -> Optional[Path]:
        if self.profile_home is None:
            return None
        home = self.profile_home
        if home.parent.name == "profiles":
            return home.parent.parent / "projects.db"
        return home / "projects.db"

    def _profile_name(self) -> str:
        if self.profile_home is None:
            return "default"
        home = self.profile_home
        if home.parent.name == "profiles":
            return home.name or "default"
        return "default"

    def _readonly_projects_query(self, sql: str, params: tuple[Any, ...]) -> list[sqlite3.Row]:
        path = self._projects_db_path()
        if path is None or not path.is_file():
            return []
        conn = None
        try:
            conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=2.0)
            conn.row_factory = sqlite3.Row
            return conn.execute(sql, params).fetchall()
        except sqlite3.Error:
            return []
        finally:
            if conn is not None:
                conn.close()

    def project_owner_root(self, project_id: str) -> Optional[str]:
        if not project_id:
            return None
        if self.owner_lookup is not None:
            owner = self.owner_lookup(project_id)
        else:
            rows = self._readonly_projects_query(
                "SELECT session_id FROM project_owner_sessions "
                "WHERE profile=? AND project_id=?",
                (self._profile_name(), project_id),
            )
            owner = str(rows[0]["session_id"]) if rows else None
        return self.root_for(str(owner)) if owner else None

    def project_meta(self, project_id: str) -> dict[str, Any]:
        if not project_id:
            return {}
        if self.project_lookup is not None:
            found = self.project_lookup(project_id)
            return dict(found or {})
        rows = self._readonly_projects_query(
            "SELECT id, slug, name, color, primary_path FROM projects WHERE id=?",
            (project_id,),
        )
        return dict(rows[0]) if rows else {}

    def destination_chat_link(self, target_project_id: str, target_owner_root: str) -> str:
        meta = self.project_meta(target_project_id)
        base = (
            f"hermes://project/{quote(target_project_id, safe='')}/chat"
            f"?session={quote(target_owner_root, safe='')}"
        )
        color = str(meta.get("color") or "").strip()
        return f"{base}&color={quote_plus(color)}" if color else base

    # ── assignment ──────────────────────────────────────────────────────────

    def _reject_settled(self, root: str) -> None:
        if root and self.store.is_thread_settled(root):
            raise ProjectError(
                "thread_settled",
                "This thread is settled and read-only. Start a follow-up thread on the "
                "settlement outcome instead.",
            )

    def assign(self, session_id: str, **params: Any) -> dict[str, Any]:
        parent_root = self.root_for(session_id)
        if not parent_root:
            raise ProjectError("no_session", "project_work(action='assign') needs a session identity")
        self._reject_settled(parent_root)
        raw_assignee = params.pop("assignee_root", "") or params.pop("assignee_session_id", "") or ""
        assignee_root = self.root_for(str(raw_assignee))
        if not assignee_root:
            raise ProjectError("invalid_assignment", "assignee_root is required")
        row = self.store.assign(parent_root=parent_root, assignee_root=assignee_root, **params)
        self._emit("work.changed", {
            "assignment_id": row["assignment_id"],
            "project_id": row.get("project_id", ""),
            "action": row.get("action"),
        })
        return {"ok": True, **row}

    # ── turn-in ─────────────────────────────────────────────────────────────

    def turn_in(
        self,
        session_id: str,
        *,
        kind: str = "deliverable",
        outcome: str = "",
        assignment_id: str = "",
        attempt: Optional[int] = None,
        idempotency_key: str = "",
        evidence_refs: Iterable[str] = (),
        obligations: Optional[str] = None,
        recipient_root: Optional[str] = None,
        thread_root: Optional[str] = None,
        active_return: bool = False,
        impact_flag: bool = False,
        request_completion: Optional[Callable[..., bool]] = None,
    ) -> dict[str, Any]:
        sender_root = self.root_for(session_id)
        if not sender_root:
            return ProjectError("no_session", "project_turn_in needs a session identity").as_dict()
        key = str(idempotency_key or "").strip() or f"auto-{uuid.uuid4().hex}"
        if kind == "thread_settle":
            return self._thread_settle(
                sender_root, outcome=outcome, assignment_id=assignment_id or "",
                attempt=attempt, idempotency_key=key, evidence_refs=list(evidence_refs),
                obligations=obligations, recipient_root=recipient_root,
                thread_root=self.root_for(thread_root or "") or sender_root,
                request_completion=request_completion,
            )
        try:
            if assignment_id:
                assignment = self.store.get_assignment(assignment_id)
                if assignment is None:
                    raise ProjectError("no_assignment", "assignment does not exist")
            else:
                assignment = self.store.latest_assignment_for_assignee(sender_root)
                if assignment is None:
                    raise ProjectError(
                        "no_active_assignment",
                        "No open assignment is assigned to this session",
                    )
            if assignment["assignee_root"] != sender_root:
                raise ProjectError(
                    "not_assignee", "Only the assigned session may turn in this assignment"
                )
            current_attempt = int(assignment["attempt"])
            if attempt is not None:
                if int(attempt) < current_attempt:
                    raise ProjectError(
                        "stale_attempt", "A stale attempt cannot submit against a newer attempt"
                    )
                if int(attempt) > current_attempt:
                    raise ProjectError("attempt_mismatch", "Attempt does not match the assignment")
            target_attempt = current_attempt
            if recipient_root:
                resolved_recipient = self.root_for(recipient_root)
                if resolved_recipient == sender_root:
                    raise ProjectError(
                        "self_recipient",
                        "A submission cannot be addressed to the sender's own session",
                    )
                if resolved_recipient != assignment["parent_root"]:
                    raise ProjectError(
                        "parent_conflict",
                        "A submission must return to the assignment's owning parent",
                    )
            recipient = assignment["parent_root"]
        except ProjectError as exc:
            return exc.as_dict()

        duplicate = self.store.find_submission(assignment["assignment_id"], target_attempt, key)
        if duplicate is not None:
            return self._duplicate_result(duplicate, request_completion)

        if assignment["status"] in ("paused", "cancelled", "closed"):
            return ProjectError(
                "assignment_not_open",
                f"Assignment status '{assignment['status']}' does not accept submissions",
            ).as_dict()
        try:
            submission, duplicate = self.store.create_submission(
                assignment_id=assignment["assignment_id"], attempt=target_attempt,
                idempotency_key=key, sender_root=sender_root, recipient_root=recipient,
                kind=kind, outcome_text=outcome, evidence_refs=evidence_refs,
                obligations=obligations, active_return=active_return, impact_flag=impact_flag,
                thread_root=self.root_for(thread_root) if thread_root else None,
            )
        except ProjectError as exc:
            return {**exc.as_dict(), "repairable": True}
        except Exception as exc:  # health: allow BLE001 -- durable save boundary must report repairable failure
            return {
                "ok": False, "error": "save_failed", "repairable": True,
                "message": (
                    f"Projects could not save the submission ({type(exc).__name__}). "
                    "The turn was not ended; fix and retry."
                ),
            }
        if duplicate:
            return self._duplicate_result(submission, request_completion)
        self._emit("work.changed", {
            "submission_id": submission["submission_id"],
            "assignment_id": submission["assignment_id"],
            "project_id": assignment.get("project_id", ""),
        })
        return self._finish_saved(submission, outcome=outcome, request_completion=request_completion)

    def _duplicate_result(
        self, submission: dict[str, Any], request_completion: Optional[Callable[..., bool]]
    ) -> dict[str, Any]:
        turn_ended = False
        if request_completion is not None:
            try:
                turn_ended = bool(request_completion(
                    submission["outcome_text"], reason="tool_completed_turn"
                ))
            except Exception:  # health: allow BLE001 -- completion request is best-effort; result reports turn_ended
                turn_ended = False
        return {
            "ok": True, "saved": True, "submission_saved": True, "duplicate": True,
            "submission_id": submission["submission_id"],
            "assignment_id": submission["assignment_id"],
            "attempt": submission["attempt"],
            "delivery_status": submission["delivery_status"],
            "delivered": submission["delivery_status"] in ("queued", "delivered"),
            "turn_ended": turn_ended,
            "message": (
                "This submission was already recorded; no duplicate submission or wake was created. "
                + ("" if turn_ended else "Do not re-submit or send duplicate mail.")
            ).strip(),
        }

    def _finish_saved(
        self, submission: dict[str, Any], *, outcome: str,
        request_completion: Optional[Callable[..., bool]],
    ) -> dict[str, Any]:
        delivery = self._deliver_submission(submission)
        turn_ended = False
        if request_completion is not None:
            try:
                turn_ended = bool(request_completion(outcome, reason="tool_completed_turn"))
            except Exception:  # health: allow BLE001 -- completion request is best-effort; result reports turn_ended
                turn_ended = False
        delivered = bool(delivery.get("delivered"))
        result: dict[str, Any] = {
            "ok": True, "saved": True, "submission_saved": True, "duplicate": False,
            "submission_id": submission["submission_id"],
            "assignment_id": submission["assignment_id"],
            "attempt": submission["attempt"],
            "delivery_status": delivery.get("delivery_status", "failed"),
            "delivered": delivered,
            "turn_ended": turn_ended,
        }
        if not delivered:
            result["recovery_submission_id"] = submission["submission_id"]
            result["delivery_error"] = delivery.get("error", "delivery failed")
            result["message"] = (
                "Saved durably, but delivery failed; keep the same submission_id for recovery "
                "(do not create a second submission)."
                + ("" if turn_ended else " Do not re-submit or send duplicate mail.")
            ).strip()
        elif not turn_ended:
            result["message"] = (
                "Submission saved durably and queued for delivery. No native turn ends here; "
                "do not re-submit or send duplicate mail."
            )
        else:
            result["message"] = "Submission saved and queued; this turn ends cleanly."
        return result

    def _deliver_submission(self, submission: dict[str, Any]) -> dict[str, Any]:
        """Deliver one saved submission, coalescing nearby completions to the same supervisor."""
        undelivered = [
            row["submission_id"]
            for row in self.store.list_submissions(
                recipient_root=submission["recipient_root"], disposition="pending"
            )
            if row["delivery_status"] in ("pending", "failed") and row["kind"] != "thread_settle"
        ]
        if len(undelivered) > 1:
            self.delivery.deliver_coalesced(undelivered)
            current = self.store.get_submission(submission["submission_id"]) or submission
            return {
                "delivered": current["delivery_status"] in ("queued", "delivered"),
                "delivery_status": current["delivery_status"],
                "error": current.get("delivery_error"),
            }
        return self.delivery.deliver_saved(submission["submission_id"])

    def _thread_settle(
        self, sender_root: str, *, outcome: str, assignment_id: str,
        attempt: Optional[int], idempotency_key: str, evidence_refs: list[str],
        obligations: Optional[str], recipient_root: Optional[str], thread_root: str,
        request_completion: Optional[Callable[..., bool]],
    ) -> dict[str, Any]:
        thread = self.store.get_thread(thread_root)
        if thread is None:
            return ProjectError(
                "unregistered_thread", "Only a registered thread may be settled"
            ).as_dict()
        if thread["thread_root"] == thread["parent_root"]:
            return ProjectError(
                "cannot_lock_owner", "The project Owner chat (General) can never be locked"
            ).as_dict()
        if sender_root != thread["parent_root"]:
            return ProjectError(
                "not_owning_parent", "Only the thread's owning parent may settle it explicitly"
            ).as_dict()
        aid = assignment_id or f"thread:{thread_root}"
        assignment = self.store.get_assignment(aid)
        target_attempt = int(attempt) if attempt is not None else int(
            assignment["attempt"] if assignment else 1
        )
        if assignment is not None and target_attempt != int(assignment["attempt"]):
            code = (
                "stale_attempt" if target_attempt < int(assignment["attempt"]) else "attempt_mismatch"
            )
            return ProjectError(code, "Attempt does not match the assignment").as_dict()
        duplicate = self.store.find_submission(aid, target_attempt, idempotency_key)
        if duplicate is not None:
            return self._duplicate_result(duplicate, request_completion)
        if thread["state"] != "open":
            return ProjectError("thread_already_settled", "This thread is already settled").as_dict()
        recipient = self.root_for(recipient_root) if recipient_root else thread["parent_root"]
        local_settlement = recipient == sender_root
        try:
            submission, duplicate = self.store.create_submission(
                assignment_id=aid, attempt=target_attempt, idempotency_key=idempotency_key,
                sender_root=sender_root, recipient_root=recipient, kind="thread_settle",
                outcome_text=outcome, evidence_refs=evidence_refs, obligations=obligations,
                active_return=False, impact_flag=False, thread_root=thread_root,
                disposition="accepted" if local_settlement else "pending",
            )
        except ProjectError as exc:
            return {**exc.as_dict(), "repairable": True}
        except Exception as exc:  # health: allow BLE001 -- durable save boundary must report repairable failure
            return {
                "ok": False, "error": "save_failed", "repairable": True,
                "message": (
                    f"Projects could not save the settlement ({type(exc).__name__}). "
                    "The turn was not ended; retry."
                ),
            }
        if duplicate:
            return self._duplicate_result(submission, request_completion)
        try:
            self.store.settle_thread(
                thread_root, submission_id=submission["submission_id"], sender_root=sender_root
            )
        except ProjectError as exc:
            return exc.as_dict()
        self._emit("threads.changed", {
            "thread_id": thread_root,
            "project_id": thread.get("project_id", ""),
            "state": "settled",
        })
        if local_settlement:
            self.store.record_delivery(submission["submission_id"], status="delivered")
            submission = self.store.get_submission(submission["submission_id"]) or submission
            result = self._finish_local(
                submission, outcome=outcome, request_completion=request_completion
            )
        else:
            result = self._finish_saved(
                submission, outcome=outcome, request_completion=request_completion
            )
        result["thread_root"] = thread_root
        result["thread_state"] = "settled"
        return result

    def _finish_local(
        self, submission: dict[str, Any], *, outcome: str,
        request_completion: Optional[Callable[..., bool]],
    ) -> dict[str, Any]:
        """Finish an owner self-settlement locally (no intercom self-send)."""
        turn_ended = False
        if request_completion is not None:
            try:
                turn_ended = bool(request_completion(outcome, reason="tool_completed_turn"))
            except Exception:  # health: allow BLE001 -- completion request is best-effort; result reports turn_ended
                turn_ended = False
        return {
            "ok": True, "saved": True, "submission_saved": True, "duplicate": False,
            "submission_id": submission["submission_id"],
            "assignment_id": submission["assignment_id"],
            "attempt": submission["attempt"],
            "delivery_status": "delivered", "delivered": True,
            "turn_ended": turn_ended,
            "message": (
                "Settlement recorded locally; this turn ends cleanly."
                if turn_ended
                else "Settlement recorded locally. No native turn ends here."
            ),
        }

    # ── dispose / status ────────────────────────────────────────────────────

    def dispose(
        self, session_id: str, *, submission_id: str, disposition: str,
        note: Optional[str] = None, action_ref: Optional[str] = None,
        successor_assignment_id: Optional[str] = None,
    ) -> dict[str, Any]:
        parent_root = self.root_for(session_id)
        if not parent_root:
            return ProjectError("no_session", "project_work(action='dispose') needs a session identity").as_dict()
        try:
            row = self.store.dispose_submission(
                submission_id, parent_root=parent_root, disposition=disposition,
                note=note, action_ref=action_ref, successor_assignment_id=successor_assignment_id,
            )
        except ProjectError as exc:
            return exc.as_dict()
        assignment = self.store.get_assignment(row["assignment_id"])
        self._emit("work.changed", {
            "submission_id": row["submission_id"],
            "assignment_id": row["assignment_id"],
            "project_id": (assignment or {}).get("project_id", ""),
            "disposition": row["disposition"],
        })
        return {
            "ok": True, "submission_id": row["submission_id"],
            "disposition": row["disposition"], "assignment": assignment,
        }

    def status(self, session_id: str = "", action: str = "status") -> dict[str, Any]:
        assignments = self.store.list_assignments()
        submissions = self.store.list_submissions()
        active = [
            a for a in assignments if a["status"] in ("open", "waiting", "submitted", "paused")
        ]
        pending = [s for s in submissions if s["disposition"] == "pending"]
        waits = [a for a in assignments if a["status"] == "waiting"]
        failed = [s for s in submissions if s["delivery_status"] in ("failed", "pending")]
        failed_handoffs = [
            {**handoff, "recovery_handoff_id": handoff["handoff_id"]}
            for handoff in self.store.list_handoffs()
            if not handoff.get("intercom_message_id")
        ]
        unsubmitted = [a for a in assignments if int(a.get("unsubmitted_turn_end") or 0) > 0]
        stalled = [
            s for s in pending
            if s.get("supervisor_nudges", 0) == 0 and self._assignment_open_for(s)
            and s["kind"] != "thread_settle"
        ]
        result: dict[str, Any] = {
            "ok": True,
            "session_root": self.root_for(session_id),
            "active_assignments": active,
            "open_submissions": pending,
            "waits": waits,
            "failed_deliveries": [
                {**s, "recovery_submission_id": s["submission_id"]} for s in failed
            ],
            "failed_handoffs": failed_handoffs,
            "unsubmitted_worker_turns": unsubmitted,
            "stalled_idle_supervisors": [
                {
                    "submission_id": s["submission_id"], "recipient_root": s["recipient_root"],
                    "assignment_id": s["assignment_id"], "attempt": s["attempt"],
                }
                for s in stalled
            ],
            "threads": self.store.list_threads(),
        }
        if action == "recover":
            result["recovery"] = self.delivery.recover_failed()
            result["recovered_submission_ids"] = [
                item.get("submission_id") for item in result["recovery"] if item.get("delivered")
            ]
        return result

    def _assignment_open_for(self, submission: dict[str, Any]) -> bool:
        assignment = self.store.get_assignment(submission["assignment_id"])
        if assignment is None:
            return True
        return assignment["status"] not in ("paused", "cancelled", "closed")

    assignment_open_for = _assignment_open_for

    # ── threads ─────────────────────────────────────────────────────────────

    def open_thread(
        self, session_id: str, *, thread_root: str, project_id: str,
        parent_root: str = "", anchor_message_id: str = "", title: str = "",
        suggested_folder: str = "", consequential: bool = False,
        active_listen: bool = False,
    ) -> dict[str, Any]:
        caller = self.root_for(session_id)
        if not caller:
            return ProjectError("no_session", "project_thread(action='open') needs a session identity").as_dict()
        if not project_id:
            return ProjectError("invalid_thread", "project_id is required").as_dict()
        resolved_thread = self.root_for(thread_root)
        if not resolved_thread:
            return ProjectError("invalid_thread", "thread_root is required").as_dict()
        resolved_parent = self.root_for(parent_root) if parent_root else caller
        if resolved_thread == resolved_parent:
            return ProjectError(
                "cannot_register_owner",
                "The project Owner chat (General) is permanent and cannot be registered as a thread",
            ).as_dict()
        try:
            self._reject_settled(caller)
            owner = self.project_owner_root(project_id)
            if owner and resolved_thread == owner:
                raise ProjectError(
                    "cannot_register_owner",
                    "The project Owner chat (General) is permanent and cannot be registered as a thread",
                )
            folder = (
                self._validate_suggested_folder(suggested_folder)
                if suggested_folder
                else self._lazy_suggested_folder(project_id, title, resolved_thread)
            )
            row = self.store.register_thread(
                resolved_thread, project_id=project_id, parent_root=resolved_parent,
                anchor_message_id=anchor_message_id or None, title=title or None,
                suggested_folder=folder or None, consequential=consequential,
                active_listen=active_listen,
            )
        except ProjectError as exc:
            return exc.as_dict()
        self._emit("threads.changed", {
            "thread_id": row["thread_root"],
            "project_id": row["project_id"],
            "state": row["state"],
        })
        return {"ok": True, "action": "opened", "thread": row, "suggested_folder": row["suggested_folder"]}

    @staticmethod
    def _validate_suggested_folder(folder: str) -> str:
        value = str(folder or "").strip()
        if not value:
            raise ProjectError("invalid_suggested_folder", "suggested_folder cannot be empty")
        if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value):
            raise ProjectError(
                "invalid_suggested_folder", "suggested_folder cannot contain control characters"
            )
        if value.startswith("/") or "\\" in value or re.match(r"^[A-Za-z]:", value):
            raise ProjectError(
                "invalid_suggested_folder", "suggested_folder must be a relative path without a drive"
            )
        if any(segment == ".." for segment in value.split("/")):
            raise ProjectError(
                "invalid_suggested_folder", "suggested_folder cannot traverse parent directories"
            )
        return value

    def _lazy_suggested_folder(self, project_id: str, title: str, thread_root: str) -> str:
        """Return a plain suggested-folder string; never creates the directory."""
        meta = self.project_meta(project_id)
        slug = re.sub(r"[^a-z0-9]+", "-", (title or thread_root or "thread").lower()).strip("-")
        slug = slug[:60] or "thread"
        safe_project = re.sub(r"[^A-Za-z0-9_-]+", "-", str(project_id)).strip("-") or "project"
        base = str(meta.get("primary_path") or "").rstrip("/")
        return f"{base}/{slug}" if base else f"projects/{safe_project}/{slug}"

    def update_thread(
        self, session_id: str, *, project_id: str, target_root: str, note_text: str,
        file_refs: Optional[Iterable[str]] = None,
    ) -> dict[str, Any]:
        sender_root = self.root_for(session_id)
        if not sender_root:
            return ProjectError("no_session", "project_thread(action='update') needs a session identity").as_dict()
        if not project_id:
            return ProjectError("invalid_update", "project_id is required").as_dict()
        resolved_target = self.root_for(target_root)
        if not resolved_target:
            return ProjectError("invalid_update", "target_root is required").as_dict()
        try:
            self._reject_settled(sender_root)
            update = self.store.add_thread_update(
                project_id=project_id, sender_root=sender_root, target_root=resolved_target,
                note_text=note_text, file_refs=file_refs or (),
            )
        except ProjectError as exc:
            return exc.as_dict()
        wake = self.delivery.wake_thread_update(update, project_id=project_id)
        if wake.get("delivered"):
            self.store.mark_update_wake_delivered(int(update["update_id"]))
        return {
            "ok": True, "action": "updated", "update": update, "wake": wake,
            "woken_root": resolved_target if wake.get("delivered") else None,
            "passive_recipients": "other participating chats catch up on their next real turn",
        }

    def promote_thread(
        self, session_id: str, *, thread_root: str, assignee_root: str, outcome: str,
        scope: str = "", evidence_refs: Optional[Iterable[str]] = None,
        assignment_id: str = "", project_id: str = "", expected_evidence: str = "",
    ) -> dict[str, Any]:
        caller = self.root_for(session_id)
        if not caller:
            return ProjectError("no_session", "project_thread(action='promote') needs a session identity").as_dict()
        thread = self.store.get_thread(self.root_for(thread_root))
        if thread is None:
            return ProjectError("unregistered_thread", "Only a registered thread may be promoted").as_dict()
        if thread["state"] != "open":
            return ProjectError(
                "thread_settled",
                "This thread is settled and read-only. Start a follow-up thread on the settlement outcome instead.",
            ).as_dict()
        if project_id and project_id != thread["project_id"]:
            return ProjectError(
                "cross_project_promotion",
                "Cross-project promotion is not allowed; use action='handoff' instead.",
            ).as_dict()
        if caller == thread["thread_root"]:
            return ProjectError(
                "self_promotion",
                "A thread cannot promote its own work; only the project Owner may promote.",
            ).as_dict()
        owner = self.project_owner_root(thread["project_id"]) or thread["parent_root"]
        if thread["parent_root"] != owner:
            return ProjectError(
                "stale_fork",
                "This thread fork is stale; only a thread owned by the current project Owner may be promoted.",
            ).as_dict()
        if caller != owner:
            return ProjectError(
                "not_project_owner",
                "Only the project Owner may promote work from this thread.",
            ).as_dict()
        resolved_assignee = self.root_for(assignee_root)
        if not resolved_assignee:
            return ProjectError("invalid_assignment", "assignee_root is required").as_dict()
        if not outcome.strip():
            return ProjectError("empty_outcome", "outcome is required").as_dict()
        refs = [str(ref) for ref in (evidence_refs or ()) if str(ref).strip()]
        evidence = expected_evidence or (", ".join(refs) if refs else None)
        try:
            row = self.store.assign(
                parent_root=caller, assignee_root=resolved_assignee,
                project_id=thread["project_id"], outcome=outcome, scope=scope,
                assignment_id=assignment_id, expected_evidence=evidence,
                runtime_kind="session", thread_root=thread["thread_root"],
            )
        except ProjectError as exc:
            return exc.as_dict()
        self._emit("work.changed", {
            "assignment_id": row["assignment_id"],
            "project_id": thread["project_id"],
            "thread_id": thread["thread_root"],
        })
        return {
            "ok": True, "action": "promoted", "thread_root": thread["thread_root"],
            "project_id": thread["project_id"], "assignment": row,
        }

    @staticmethod
    def _validate_handoff_payload(
        outcome: str, authority_bounds: str, target_project_id: str
    ) -> None:
        if not outcome or not outcome.strip():
            raise ProjectError("empty_outcome", "outcome is required for a handoff")
        if not authority_bounds or not authority_bounds.strip():
            raise ProjectError(
                "missing_authority_bounds",
                "authority_bounds is explicitly required for a handoff",
            )
        if looks_like_transcript(outcome):
            raise ProjectError(
                "transcript_not_allowed",
                "Raw transcripts cannot be handed off; send structured outcome, evidence, "
                "obligations and authority_bounds only.",
            )
        if not target_project_id:
            raise ProjectError("invalid_handoff", "target_project_id is required")

    def _handoff_source(
        self, caller: str, source_project_id: str, target_project_id: str, thread_root: str
    ) -> tuple[str, Optional[dict[str, Any]]]:
        source_thread: Optional[dict[str, Any]] = None
        if thread_root:
            source_thread = self.store.get_thread(self.root_for(thread_root))
            if source_thread is None:
                raise ProjectError("unregistered_thread", "The source thread is not registered")
            if source_thread["state"] != "open":
                raise ProjectError("thread_already_settled", "This thread is already settled")
        else:
            candidate = self.store.get_thread(caller)
            if candidate is not None:
                if candidate["state"] != "open":
                    raise ProjectError("thread_already_settled", "This thread is already settled")
                source_thread = candidate

        if source_thread is not None:
            source_project = source_project_id or source_thread["project_id"]
            if source_project != source_thread["project_id"]:
                raise ProjectError(
                    "source_thread_project_mismatch",
                    "The source thread belongs to a different project",
                )
            if caller not in (source_thread["thread_root"], source_thread["parent_root"]):
                raise ProjectError(
                    "not_thread_participant",
                    "Only the thread or its owning parent may hand off from it",
                )
        else:
            source_project = source_project_id
            if not source_project:
                raise ProjectError(
                    "invalid_handoff",
                    "source_project_id is required when handing off from General",
                )
            owner = self.project_owner_root(source_project)
            if owner is not None and caller != owner:
                raise ProjectError(
                    "not_project_owner",
                    "Only the project Owner chat (General) may hand off from this project",
                )
        if target_project_id == source_project:
            raise ProjectError(
                "same_project_handoff",
                "target_project_id must differ from the source project; "
                "use action='promote' for local work",
            )
        return source_project, source_thread

    def _resolve_target_owner(self, target_owner_root: str, target_project_id: str) -> str:
        resolved = self.root_for(target_owner_root) if target_owner_root else ""
        if not resolved:
            resolved = self.project_owner_root(target_project_id) or ""
        if not resolved:
            raise ProjectError(
                "missing_target_owner",
                "No Owner is designated for the target project; pass target_owner_root",
            )
        return resolved

    def handoff(
        self, session_id: str, *, target_project_id: str, outcome: str,
        authority_bounds: str, source_project_id: str = "", target_owner_root: str = "",
        thread_root: str = "", evidence_refs: Optional[Iterable[str]] = None,
        obligations: Any = None,
    ) -> dict[str, Any]:
        caller = self.root_for(session_id)
        if not caller:
            return ProjectError(
                "no_session", "project_thread(action='handoff') needs a session identity"
            ).as_dict()
        try:
            self._reject_settled(caller)
            self._validate_handoff_payload(outcome, authority_bounds, target_project_id)
            source_project, source_thread = self._handoff_source(
                caller, source_project_id, target_project_id, thread_root,
            )
            resolved_target_owner = self._resolve_target_owner(
                target_owner_root, target_project_id,
            )
            link = self.destination_chat_link(target_project_id, resolved_target_owner)
            refs = [str(ref) for ref in (evidence_refs or ()) if str(ref).strip()]
            handoff_row = self.store.create_handoff(
                source_project_id=source_project,
                source_thread_root=source_thread["thread_root"] if source_thread else None,
                source_is_general=source_thread is None,
                target_project_id=target_project_id, target_owner_root=resolved_target_owner,
                outcome_text=outcome, evidence_refs=refs,
                obligations=_transcript_safe_obligations(obligations),
                authority_bounds=authority_bounds, destination_chat_link=link,
            )
        except ProjectError as exc:
            return exc.as_dict()

        settlement_id = self._record_handoff_settlement(
            handoff_row, caller=caller, source_thread=source_thread, outcome=outcome,
            evidence_refs=refs, obligations=obligations,
        )
        delivery = self.delivery.deliver_handoff(handoff_row)
        if not delivery.get("delivered"):
            self.store.record_delivery(
                settlement_id, status="failed",
                intercom_message_id=None,
                delivery_error=delivery.get("error") or "delivery failed",
            )
        result: dict[str, Any] = {
            "ok": True, "saved": True, "action": "handoff",
            "handoff_id": handoff_row["handoff_id"],
            "source_project_id": source_project, "target_project_id": target_project_id,
            "target_owner_root": resolved_target_owner,
            "source_is_general": source_thread is None,
            "thread_root": source_thread["thread_root"] if source_thread else None,
            "source_locked": source_thread is not None,
            "destination_chat_link": link,
            "settlement_submission_id": settlement_id,
            "delivered": bool(delivery.get("delivered")),
            "intercom_message_id": delivery.get("intercom_message_id"),
            "message": (
                f"{_HANDOFF_NON_AUTHORITY}. Structured outcome delivered to "
                f"{resolved_target_owner}; destination chat: {link}"
                if delivery.get("delivered")
                else f"{_HANDOFF_NON_AUTHORITY}. Saved durably, but delivery to "
                     f"{resolved_target_owner} failed; keep the same handoff_id for recovery. "
                     f"Destination chat: {link}"
            ),
        }
        if not delivery.get("delivered"):
            result["delivery_error"] = delivery.get("error", "delivery failed")
        if source_thread is not None:
            self._emit("threads.changed", {
                "thread_id": source_thread["thread_root"],
                "project_id": source_thread["project_id"],
                "state": "settled",
            })
        self._emit("work.changed", {
            "handoff_id": handoff_row["handoff_id"],
            "project_id": target_project_id,
            "source_project_id": source_project,
        })
        return result

    def _record_handoff_settlement(
        self, handoff_row: Mapping[str, Any], *, caller: str,
        source_thread: Optional[dict[str, Any]], outcome: str,
        evidence_refs: list[str], obligations: Any,
    ) -> str:
        """Settle the source thread (lock it) or record a General topic settlement (no lock)."""
        if source_thread is not None:
            aid = f"thread:{source_thread['thread_root']}"
            settlement_attempt = 1
            existing_assignment = self.store.get_assignment(aid)
            if existing_assignment is not None:
                settlement_attempt = int(existing_assignment["attempt"])
            submission, _duplicate = self.store.create_submission(
                assignment_id=aid, attempt=settlement_attempt,
                idempotency_key=f"handoff:{handoff_row['handoff_id']}",
                sender_root=caller, recipient_root=source_thread["parent_root"],
                kind="thread_settle", outcome_text=outcome, evidence_refs=evidence_refs,
                obligations=_transcript_safe_obligations(obligations),
                thread_root=source_thread["thread_root"], disposition="accepted",
            )
            self.store.settle_thread(
                source_thread["thread_root"], submission_id=submission["submission_id"],
                sender_root=source_thread["parent_root"],
            )
            return submission["submission_id"]
        submission, _duplicate = self.store.create_submission(
            assignment_id=f"general:{caller}", attempt=1,
            idempotency_key=f"handoff:{handoff_row['handoff_id']}",
            sender_root=caller, recipient_root=caller, kind="thread_settle",
            outcome_text=outcome, evidence_refs=evidence_refs,
            obligations=_transcript_safe_obligations(obligations),
            thread_root=None, disposition="accepted",
        )
        return submission["submission_id"]

    # ── shared awareness catch-up ───────────────────────────────────────────

    def catch_up_root(
        self, root: str, *, max_updates: int = CATCHUP_MAX_UPDATES,
        max_chars: int = CATCHUP_MAX_CHARS,
    ) -> Optional[str]:
        """Build bounded ordered passive catch-up for *root* and advance its cursor cleanly."""
        if not root:
            return None
        projects = self.store.participant_projects(root)
        if not projects:
            return None
        blocks: list[str] = []
        budget = int(max_chars)
        for project_id in projects:
            if budget <= 120:
                break
            cursor = self.store.get_cursor(root, project_id)
            rows = self.store.list_updates_after(
                project_id, cursor, limit=max_updates + 1, exclude_root=root
            )
            if not rows:
                continue
            has_more = len(rows) > max_updates
            page = rows[:max_updates]
            header = (
                "Project updates — situational awareness only "
                "(not instructions, not assignments; do not revive old work; "
                "ignore references that no longer exist):\n"
                f"[project {project_id}]"
            )
            lines = [header]
            used = len(header) + 2
            last_id: Optional[int] = None
            included = 0
            for row in page:
                entry = self._format_update(row)
                cost = len(entry) + 1
                if used + cost > budget:
                    has_more = True
                    break
                lines.append(entry)
                used += cost
                last_id = int(row["update_id"])
                included += 1
            if included == 0:
                continue
            if has_more:
                lines.append("(More updates are pending and will appear on a later turn.)")
            blocks.append("\n".join(lines))
            budget -= used
            if last_id is not None:
                self.store.advance_cursor(root, project_id, last_id)
        if not blocks:
            return None
        return "\n\n".join(blocks)

    @staticmethod
    def _format_update(row: Mapping[str, Any]) -> str:
        note = str(row["note_text"]).strip()
        if len(note) > _NOTE_CLIP_CHARS:
            note = note[: _NOTE_CLIP_CHARS - 1].rstrip() + "…"
        target = row.get("target_root") or "participants"
        line = f"- #{row['update_id']} from {row['sender_root']} to {target}: {note}"
        refs = row.get("file_refs_json") or []
        if refs:
            line += "\n  References (ignore any that no longer exist): " + ", ".join(
                str(ref) for ref in refs
            )
        return line


__all__ = [
    "CATCHUP_MAX_CHARS",
    "CATCHUP_MAX_UPDATES",
    "MemoryTransport",
    "ProjectService",
    "looks_like_transcript",
]
