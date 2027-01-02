"""Durable local SQLite state for project threads, assignments and submissions.

Lean native state (no workflow engine): one owning parent per open assignment,
monotonic attempts, idempotent submissions and explicit thread settlement.
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterable, Iterator, Optional


class ProjectError(Exception):
    """A refusal with a stable machine-readable code."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message

    def as_dict(self) -> dict[str, Any]:
        return {"ok": False, "error": self.code, "message": self.message}


SCHEMA_VERSION = 2
STAGE1_TABLES = (
    "threads", "assignments", "submissions", "thread_updates", "update_cursors", "handoffs",
)
ROLE_TABLES = ("roles", "meta")
RUNTIME_KINDS = ("session", "subagent", "systemd-unit", "workbench")
ASSIGNMENT_STATUSES = ("open", "submitted", "waiting", "paused", "cancelled", "closed")
WAIT_KINDS = ("none", "quota", "question", "external", "operator")
SUBMISSION_KINDS = ("deliverable", "wait", "blocker", "question", "thread_settle")
DISPOSITIONS = (
    "pending", "accepted", "revision_requested", "next_assigned", "waited", "stopped", "cancelled",
)
# Tool-facing disposition verbs -> recorded disposition value.
DISPOSITION_ALIASES = {
    "accept_close": "accepted",
    "request_revision": "revision_requested",
    "assign_next": "next_assigned",
    "park_wait": "waited",
    "stop": "stopped",
    "cancel": "cancelled",
}
# Assignment transition each disposition causes (one table, no branch ladder).
_DISPOSITION_ASSIGNMENT_SQL = {
    "accepted": "UPDATE assignments SET status='closed', wait_kind='none', updated_at=? WHERE assignment_id=?",
    "next_assigned": "UPDATE assignments SET status='closed', wait_kind='none', updated_at=? WHERE assignment_id=?",
    "stopped": "UPDATE assignments SET status='closed', wait_kind='none', updated_at=? WHERE assignment_id=?",
    "revision_requested": (
        "UPDATE assignments SET status='open', attempt=attempt+1, wait_kind='none', "
        "wait_condition=NULL, resume_after=NULL, updated_at=? WHERE assignment_id=?"
    ),
    "waited": (
        "UPDATE assignments SET status='waiting', wait_kind=COALESCE(wait_kind,'external'), "
        "updated_at=? WHERE assignment_id=?"
    ),
    "cancelled": "UPDATE assignments SET status='cancelled', updated_at=? WHERE assignment_id=?",
}

_SCHEMA = """
CREATE TABLE IF NOT EXISTS threads (
    thread_root TEXT PRIMARY KEY,
    project_id TEXT NOT NULL,
    parent_root TEXT NOT NULL,
    anchor_message_id TEXT,
    title TEXT,
    suggested_folder TEXT,
    state TEXT NOT NULL DEFAULT 'open',
    settlement_submission_id TEXT,
    outcome_message_id TEXT,
    consequential INTEGER NOT NULL DEFAULT 0,
    active_listen INTEGER NOT NULL DEFAULT 0,
    locked_at REAL,
    created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS assignments (
    assignment_id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL DEFAULT '',
    parent_root TEXT NOT NULL,
    assignee_root TEXT NOT NULL,
    runtime_kind TEXT NOT NULL DEFAULT 'session',
    runtime_ref TEXT,
    outcome TEXT NOT NULL DEFAULT '',
    scope TEXT NOT NULL DEFAULT '',
    attempt INTEGER NOT NULL DEFAULT 1,
    expected_evidence TEXT,
    handoff_rule TEXT,
    status TEXT NOT NULL DEFAULT 'open',
    wait_kind TEXT NOT NULL DEFAULT 'none',
    wait_condition TEXT,
    resume_after TEXT,
    linked_issue TEXT,
    linked_question_ids_json TEXT NOT NULL DEFAULT '[]',
    parent_assignment_id TEXT,
    thread_root TEXT,
    unsubmitted_turn_end INTEGER NOT NULL DEFAULT 0,
    followup_count INTEGER NOT NULL DEFAULT 0,
    last_followup_attempt INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS submissions (
    submission_id TEXT PRIMARY KEY,
    assignment_id TEXT,
    thread_root TEXT,
    attempt INTEGER NOT NULL DEFAULT 1,
    idempotency_key TEXT,
    sender_root TEXT NOT NULL,
    recipient_root TEXT,
    kind TEXT NOT NULL DEFAULT 'deliverable',
    outcome_text TEXT NOT NULL,
    evidence_refs_json TEXT NOT NULL DEFAULT '[]',
    obligations_json TEXT,
    active_return INTEGER NOT NULL DEFAULT 0,
    impact_flag INTEGER NOT NULL DEFAULT 0,
    delivery_status TEXT NOT NULL DEFAULT 'pending',
    intercom_message_id TEXT,
    admission_id TEXT,
    delivery_error TEXT,
    disposition TEXT NOT NULL DEFAULT 'pending',
    disposition_note TEXT,
    successor_assignment_id TEXT,
    action_ref TEXT,
    supervisor_nudges INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_submissions_idempotent
    ON submissions(assignment_id, attempt, idempotency_key)
    WHERE idempotency_key IS NOT NULL;

CREATE TABLE IF NOT EXISTS thread_updates (
    update_id INTEGER PRIMARY KEY,
    project_id TEXT NOT NULL,
    sender_root TEXT NOT NULL,
    target_root TEXT,
    note_text TEXT NOT NULL,
    file_refs_json TEXT NOT NULL DEFAULT '[]',
    wake_delivered INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS update_cursors (
    chat_root TEXT NOT NULL,
    project_id TEXT NOT NULL,
    last_read_update_id INTEGER NOT NULL DEFAULT 0,
    updated_at REAL NOT NULL,
    PRIMARY KEY (chat_root, project_id)
);

CREATE TABLE IF NOT EXISTS handoffs (
    handoff_id TEXT PRIMARY KEY,
    source_project_id TEXT NOT NULL,
    source_thread_root TEXT,
    source_is_general INTEGER NOT NULL DEFAULT 0,
    target_project_id TEXT NOT NULL,
    target_owner_root TEXT NOT NULL,
    outcome_text TEXT NOT NULL,
    evidence_refs_json TEXT NOT NULL DEFAULT '[]',
    obligations_json TEXT,
    authority_bounds TEXT NOT NULL,
    intercom_message_id TEXT,
    destination_chat_link TEXT,
    created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS roles (
    lineage_root TEXT PRIMARY KEY,
    role TEXT NOT NULL,
    source TEXT NOT NULL,
    project_id TEXT,
    parent_root TEXT,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""

_BOOL_COLUMNS = ("active_return", "impact_flag", "consequential", "active_listen", "source_is_general")


def _now() -> float:
    return time.time()


def _ensure_private_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass


def _ensure_private_file(path: Path) -> None:
    try:
        if path.exists():
            os.chmod(path, 0o600)
    except OSError:
        pass


def _json_list(value: Any) -> Optional[list[str]]:
    """Normalize a list, tuple, or single string into a JSON-ready list (None stays None)."""
    if value is None:
        return None
    if isinstance(value, str):
        text = value.strip()
        return [text] if text else []
    return [str(item) for item in value if str(item).strip()]


def _row(row: Optional[sqlite3.Row]) -> Optional[dict[str, Any]]:
    if row is None:
        return None
    data = dict(row)
    for key in list(data):
        if key.endswith("_json"):
            raw = data[key]
            if raw is None:
                continue
            try:
                data[key] = json.loads(raw)
            except (TypeError, ValueError):
                pass
    for key in _BOOL_COLUMNS:
        if key in data:
            data[key] = bool(data[key])
    return data


class ProjectStore:
    """Thread-safe SQLite store at ``<profile>/plugin-data/projects/projects.db``."""

    schema_version = SCHEMA_VERSION

    def __init__(self, db_path: Path) -> None:
        self.path = Path(db_path)
        self.dir = self.path.parent
        _ensure_private_dir(self.dir)
        self._lock = threading.RLock()
        self._init()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(
            str(self.path), timeout=5.0, check_same_thread=False, isolation_level=None
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    @contextmanager
    def _write(self) -> Iterator[sqlite3.Connection]:
        """One IMMEDIATE write transaction under the in-process lock."""
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                yield conn
                conn.execute("COMMIT")
            except BaseException:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
            finally:
                conn.close()

    def _init(self) -> None:
        with self._lock:
            conn = self._connect()
            try:
                from hermes_sdk.services import configure_sqlite

                configure_sqlite(conn, label="plugin-data/projects/projects.db")
                conn.executescript(_SCHEMA)
                columns = {
                    row[1] for row in conn.execute("PRAGMA table_info(thread_updates)")
                }
                if "wake_delivered" not in columns:
                    conn.execute(
                        "ALTER TABLE thread_updates ADD COLUMN wake_delivered "
                        "INTEGER NOT NULL DEFAULT 0"
                    )
                conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
                conn.commit()
            finally:
                conn.close()
            _ensure_private_file(self.path)

    def table_names(self) -> set[str]:
        conn = self._connect()
        try:
            return {
                row[0] for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
                )
            }
        finally:
            conn.close()

    # ── assignments ────────────────────────────────────────────────────────

    def assign(
        self, *, parent_root: str, assignee_root: str, project_id: str = "",
        outcome: str, scope: str = "", assignment_id: str = "",
        runtime_kind: str = "session", runtime_ref: Optional[str] = None,
        expected_evidence: Optional[str] = None, handoff_rule: Optional[str] = None,
        linked_issue: Optional[str] = None, linked_question_ids: Iterable[str] = (),
        parent_assignment_id: Optional[str] = None, thread_root: Optional[str] = None,
    ) -> dict[str, Any]:
        if not parent_root or not assignee_root:
            raise ProjectError("invalid_assignment", "parent_root and assignee_root are required")
        if not outcome.strip():
            raise ProjectError("invalid_assignment", "outcome is required")
        if runtime_kind not in RUNTIME_KINDS:
            raise ProjectError("invalid_runtime", f"unknown runtime kind {runtime_kind!r}")
        now = _now()
        with self._write() as conn:
            existing = conn.execute(
                "SELECT * FROM assignments WHERE assignment_id=?", (assignment_id,)
            ).fetchone() if assignment_id else None
            if existing is None:
                aid = assignment_id or f"asg-{uuid.uuid4().hex[:12]}"
                conn.execute(
                    """
                    INSERT INTO assignments (
                        assignment_id, project_id, parent_root, assignee_root, runtime_kind,
                        runtime_ref, outcome, scope, attempt, expected_evidence, handoff_rule,
                        status, wait_kind, linked_issue, linked_question_ids_json,
                        parent_assignment_id, thread_root, created_at, updated_at
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    """,
                    (
                        aid, project_id, parent_root, assignee_root, runtime_kind,
                        runtime_ref, outcome, scope, 1, expected_evidence, handoff_rule,
                        "open", "none", linked_issue,
                        json.dumps(_json_list(linked_question_ids) or []),
                        parent_assignment_id, thread_root, now, now,
                    ),
                )
                action = "created"
            else:
                current = _row(existing)
                assert current is not None
                if current["status"] in ("closed", "cancelled"):
                    raise ProjectError(
                        "assignment_closed", "A closed or cancelled assignment cannot be reused"
                    )
                if current["parent_root"] != parent_root:
                    raise ProjectError(
                        "parent_conflict",
                        "This assignment already has a different owning parent; "
                        "only one parent may direct it",
                    )
                if project_id and current["project_id"] and project_id != current["project_id"]:
                    raise ProjectError(
                        "project_conflict",
                        "This assignment already belongs to another project",
                    )
                aid = current["assignment_id"]
                conn.execute(
                    """
                    UPDATE assignments SET
                        project_id=?, outcome=?, scope=?, assignee_root=?, runtime_kind=?,
                        runtime_ref=?, attempt=attempt+1, expected_evidence=?, handoff_rule=?,
                        status='open', wait_kind='none', wait_condition=NULL, resume_after=NULL,
                        linked_issue=?, linked_question_ids_json=?, parent_assignment_id=?,
                        thread_root=?, updated_at=?
                    WHERE assignment_id=?
                    """,
                    (
                        project_id or current["project_id"], outcome, scope, assignee_root,
                        runtime_kind, runtime_ref, expected_evidence, handoff_rule,
                        linked_issue, json.dumps(_json_list(linked_question_ids) or []),
                        parent_assignment_id, thread_root or current.get("thread_root"), now, aid,
                    ),
                )
                action = "revised"
            created = _row(conn.execute(
                "SELECT * FROM assignments WHERE assignment_id=?", (aid,)
            ).fetchone())
            assert created is not None
            created["action"] = action
            return created

    def list_assignments(self, *, status: Optional[str] = None) -> list[dict[str, Any]]:
        conn = self._connect()
        try:
            if status is None:
                rows = conn.execute(
                    "SELECT * FROM assignments ORDER BY created_at ASC, rowid ASC"
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM assignments WHERE status=? ORDER BY created_at ASC, rowid ASC",
                    (status,),
                ).fetchall()
            return [row for row in (_row(r) for r in rows) if row is not None]
        finally:
            conn.close()

    def get_assignment(self, assignment_id: str) -> Optional[dict[str, Any]]:
        conn = self._connect()
        try:
            return _row(conn.execute(
                "SELECT * FROM assignments WHERE assignment_id=?", (assignment_id,)
            ).fetchone())
        finally:
            conn.close()

    def active_assignment_for_assignee(self, root: str) -> Optional[dict[str, Any]]:
        conn = self._connect()
        try:
            return _row(conn.execute(
                "SELECT * FROM assignments WHERE assignee_root=? AND status IN ('open','waiting') "
                "ORDER BY updated_at DESC LIMIT 1", (root,),
            ).fetchone())
        finally:
            conn.close()

    def latest_assignment_for_assignee(self, root: str) -> Optional[dict[str, Any]]:
        """Newest assignment for an assignee that may still receive a duplicate turn-in."""
        conn = self._connect()
        try:
            return _row(conn.execute(
                "SELECT * FROM assignments WHERE assignee_root=? "
                "AND status IN ('open','waiting','submitted') "
                "ORDER BY updated_at DESC LIMIT 1", (root,),
            ).fetchone())
        finally:
            conn.close()

    def active_assignment_for_parent(self, root: str) -> Optional[dict[str, Any]]:
        conn = self._connect()
        try:
            return _row(conn.execute(
                "SELECT * FROM assignments WHERE parent_root=? "
                "AND status IN ('open','waiting','submitted') "
                "ORDER BY updated_at DESC LIMIT 1", (root,),
            ).fetchone())
        finally:
            conn.close()

    def mark_assignment(
        self, assignment_id: str, *, attempt: int, status: str,
        wait_kind: str = "none", wait_condition: Optional[str] = None,
        resume_after: Optional[str] = None,
    ) -> dict[str, Any]:
        if status not in ASSIGNMENT_STATUSES:
            raise ProjectError("invalid_status", f"unknown assignment status {status!r}")
        if wait_kind not in WAIT_KINDS:
            raise ProjectError("invalid_wait_kind", f"unknown wait kind {wait_kind!r}")
        with self._write() as conn:
            current = _row(conn.execute(
                "SELECT * FROM assignments WHERE assignment_id=?", (assignment_id,)
            ).fetchone())
            if current is None:
                raise ProjectError("no_assignment", "assignment does not exist")
            if attempt < current["attempt"]:
                raise ProjectError("stale_attempt", "A stale attempt cannot update a newer attempt")
            if attempt > current["attempt"]:
                raise ProjectError("attempt_mismatch", "Attempt does not match the assignment")
            conn.execute(
                "UPDATE assignments SET status=?, wait_kind=?, wait_condition=?, "
                "resume_after=?, updated_at=? WHERE assignment_id=?",
                (status, wait_kind, wait_condition, resume_after, _now(), assignment_id),
            )
            updated = _row(conn.execute(
                "SELECT * FROM assignments WHERE assignment_id=?", (assignment_id,)
            ).fetchone())
            assert updated is not None
            return updated

    def record_unsubmitted_turn_end(self, assignment_id: str, *, attempt: int) -> bool:
        """Record unexplained worker idle and claim the one bounded follow-up for this attempt."""
        with self._write() as conn:
            current = _row(conn.execute(
                "SELECT * FROM assignments WHERE assignment_id=?", (assignment_id,)
            ).fetchone())
            if current is None or current["attempt"] != attempt:
                return False
            if current["status"] != "open":
                return False
            allowed = (
                current["last_followup_attempt"] != attempt and current["followup_count"] < 1
            )
            conn.execute(
                "UPDATE assignments SET unsubmitted_turn_end=unsubmitted_turn_end+1, "
                "followup_count=followup_count+?, last_followup_attempt=?, updated_at=? "
                "WHERE assignment_id=?",
                (
                    1 if allowed else 0,
                    attempt if allowed else current["last_followup_attempt"],
                    _now(), assignment_id,
                ),
            )
            return allowed

    # ── submissions ────────────────────────────────────────────────────────

    def find_submission(
        self, assignment_id: str, attempt: int, idempotency_key: str
    ) -> Optional[dict[str, Any]]:
        conn = self._connect()
        try:
            return _row(conn.execute(
                "SELECT * FROM submissions WHERE assignment_id=? AND attempt=? AND idempotency_key=?",
                (assignment_id, attempt, idempotency_key),
            ).fetchone())
        finally:
            conn.close()

    def get_submission(self, submission_id: str) -> Optional[dict[str, Any]]:
        conn = self._connect()
        try:
            return _row(conn.execute(
                "SELECT * FROM submissions WHERE submission_id=?", (submission_id,)
            ).fetchone())
        finally:
            conn.close()

    def find_submission_by_idempotency_key(self, idempotency_key: str) -> Optional[dict[str, Any]]:
        conn = self._connect()
        try:
            return _row(conn.execute(
                "SELECT * FROM submissions WHERE idempotency_key=? "
                "ORDER BY created_at ASC, rowid ASC LIMIT 1",
                (idempotency_key,),
            ).fetchone())
        finally:
            conn.close()

    def list_submissions(
        self, *, recipient_root: Optional[str] = None, assignment_id: Optional[str] = None,
        disposition: Optional[str] = None, delivery_status: Optional[str] = None,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        for column, value in (
            ("recipient_root", recipient_root), ("assignment_id", assignment_id),
            ("disposition", disposition), ("delivery_status", delivery_status),
        ):
            if value is not None:
                clauses.append(f"{column}=?")
                params.append(value)
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        conn = self._connect()
        try:
            rows = conn.execute(
                f"SELECT * FROM submissions{where} ORDER BY created_at ASC, rowid ASC", params
            ).fetchall()
            return [row for row in (_row(r) for r in rows) if row is not None]
        finally:
            conn.close()

    def create_submission(
        self, *, assignment_id: str, attempt: int, idempotency_key: str, sender_root: str,
        recipient_root: str, kind: str, outcome_text: str, evidence_refs: Iterable[str] = (),
        obligations: Any = None, active_return: bool = False, impact_flag: bool = False,
        thread_root: Optional[str] = None, disposition: str = "pending",
    ) -> tuple[dict[str, Any], bool]:
        """Persist one submission; returns ``(row, duplicate)``."""
        if kind not in SUBMISSION_KINDS:
            raise ProjectError("invalid_kind", f"unknown submission kind {kind!r}")
        if not outcome_text.strip():
            raise ProjectError("empty_outcome", "outcome_text is required")
        if not idempotency_key.strip():
            raise ProjectError("missing_idempotency_key", "idempotency_key is required")
        if disposition not in DISPOSITIONS:
            raise ProjectError("invalid_disposition", f"unknown disposition {disposition!r}")
        now = _now()
        obligations_value = _json_list(obligations)
        with self._write() as conn:
            existing = _row(conn.execute(
                "SELECT * FROM submissions WHERE assignment_id=? AND attempt=? "
                "AND idempotency_key=?",
                (assignment_id, attempt, idempotency_key),
            ).fetchone())
            if existing is not None:
                return existing, True
            assignment = _row(conn.execute(
                "SELECT * FROM assignments WHERE assignment_id=?", (assignment_id,)
            ).fetchone())
            if assignment is not None:
                if attempt < assignment["attempt"]:
                    raise ProjectError(
                        "stale_attempt", "A stale attempt cannot submit against a newer attempt"
                    )
                if attempt > assignment["attempt"]:
                    raise ProjectError("attempt_mismatch", "Attempt does not match the assignment")
            submission_id = f"sub-{uuid.uuid4().hex[:16]}"
            conn.execute(
                """
                INSERT INTO submissions (
                    submission_id, assignment_id, thread_root, attempt, idempotency_key,
                    sender_root, recipient_root, kind, outcome_text, evidence_refs_json,
                    obligations_json, active_return, impact_flag, delivery_status,
                    disposition, created_at, updated_at
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    submission_id, assignment_id, thread_root, attempt, idempotency_key,
                    sender_root, recipient_root, kind, outcome_text,
                    json.dumps(_json_list(evidence_refs) or []),
                    None if obligations_value is None else json.dumps(obligations_value),
                    int(bool(active_return)), int(bool(impact_flag)), "pending",
                    disposition, now, now,
                ),
            )
            if assignment is not None and kind != "thread_settle":
                if kind == "wait":
                    conn.execute(
                        "UPDATE assignments SET status='waiting', wait_kind='external', "
                        "wait_condition=?, updated_at=? WHERE assignment_id=?",
                        (outcome_text, now, assignment_id),
                    )
                else:
                    conn.execute(
                        "UPDATE assignments SET status='submitted', wait_kind='none', "
                        "wait_condition=NULL, updated_at=? WHERE assignment_id=?",
                        (now, assignment_id),
                    )
            created = _row(conn.execute(
                "SELECT * FROM submissions WHERE submission_id=?", (submission_id,)
            ).fetchone())
            assert created is not None
            return created, False

    def record_delivery(
        self, submission_id: str, *, status: str, intercom_message_id: Optional[str] = None,
        admission_id: Optional[str] = None, delivery_error: Optional[str] = None,
    ) -> dict[str, Any]:
        if status not in ("pending", "queued", "delivered", "failed"):
            raise ProjectError("invalid_delivery_status", f"unknown delivery status {status!r}")
        with self._write() as conn:
            conn.execute(
                "UPDATE submissions SET delivery_status=?, intercom_message_id=?, admission_id=?, "
                "delivery_error=?, updated_at=? WHERE submission_id=?",
                (status, intercom_message_id, admission_id, delivery_error, _now(), submission_id),
            )
            row = _row(conn.execute(
                "SELECT * FROM submissions WHERE submission_id=?", (submission_id,)
            ).fetchone())
            if row is None:
                raise ProjectError("no_submission", "submission does not exist")
            return row

    def claim_supervisor_nudge(self, submission_id: str) -> bool:
        """Claim the single bounded continuation nudge for an unconsumed submission."""
        with self._write() as conn:
            row = conn.execute(
                "SELECT supervisor_nudges FROM submissions WHERE submission_id=?",
                (submission_id,),
            ).fetchone()
            if row is None or int(row["supervisor_nudges"]) >= 1:
                return False
            conn.execute(
                "UPDATE submissions SET supervisor_nudges=supervisor_nudges+1, updated_at=? "
                "WHERE submission_id=?",
                (_now(), submission_id),
            )
            return True

    def dispose_submission(
        self, submission_id: str, *, parent_root: str, disposition: str,
        note: Optional[str] = None, action_ref: Optional[str] = None,
        successor_assignment_id: Optional[str] = None,
    ) -> dict[str, Any]:
        disposition = DISPOSITION_ALIASES.get(disposition, disposition)
        if disposition not in DISPOSITIONS or disposition == "pending":
            raise ProjectError("invalid_disposition", f"unknown disposition {disposition!r}")
        with self._write() as conn:
            submission = _row(conn.execute(
                "SELECT * FROM submissions WHERE submission_id=?", (submission_id,)
            ).fetchone())
            if submission is None:
                raise ProjectError("no_submission", "submission does not exist")
            assignment = _row(conn.execute(
                "SELECT * FROM assignments WHERE assignment_id=?", (submission["assignment_id"],)
            ).fetchone())
            if assignment is not None:
                if assignment["parent_root"] != parent_root:
                    raise ProjectError(
                        "not_owning_parent", "Only the owning parent may dispose this submission"
                    )
                if submission["attempt"] < assignment["attempt"]:
                    raise ProjectError(
                        "stale_attempt", "A stale attempt cannot be accepted or superseded"
                    )
                if submission["attempt"] > assignment["attempt"]:
                    raise ProjectError(
                        "attempt_mismatch", "Attempt does not match the assignment"
                    )
            elif submission["recipient_root"] != parent_root:
                raise ProjectError(
                    "not_owning_parent", "Only the recipient parent may dispose this submission"
                )
            if disposition == "next_assigned":
                if not successor_assignment_id:
                    raise ProjectError("missing_successor", "assign_next requires successor_assignment_id")
                successor = _row(conn.execute(
                    "SELECT * FROM assignments WHERE assignment_id=?", (successor_assignment_id,)
                ).fetchone())
                if successor is None:
                    raise ProjectError("no_successor", "successor_assignment_id does not exist")
                if successor["parent_root"] != parent_root:
                    raise ProjectError("not_owning_parent", "Successor belongs to another parent")
            now = _now()
            conn.execute(
                "UPDATE submissions SET disposition=?, disposition_note=?, action_ref=?, "
                "successor_assignment_id=?, updated_at=? WHERE submission_id=?",
                (disposition, note, action_ref, successor_assignment_id, now, submission_id),
            )
            assignment_sql = _DISPOSITION_ASSIGNMENT_SQL.get(disposition)
            if assignment is not None and assignment_sql is not None:
                conn.execute(assignment_sql, (now, assignment["assignment_id"]))
            updated = _row(conn.execute(
                "SELECT * FROM submissions WHERE submission_id=?", (submission_id,)
            ).fetchone())
            assert updated is not None
            return updated

    # ── threads ────────────────────────────────────────────────────────────

    def register_thread(
        self, thread_root: str, *, project_id: str, parent_root: str,
        anchor_message_id: Optional[str] = None, title: Optional[str] = None,
        suggested_folder: Optional[str] = None, consequential: bool = False,
        active_listen: bool = False,
    ) -> dict[str, Any]:
        if not thread_root or not parent_root or not project_id:
            raise ProjectError(
                "invalid_thread", "thread_root, project_id and parent_root are required"
            )
        if thread_root == parent_root:
            raise ProjectError(
                "cannot_register_owner",
                "The project Owner chat (General) is permanent and cannot be registered as a thread",
            )
        with self._write() as conn:
            existing = conn.execute(
                "SELECT * FROM threads WHERE thread_root=?", (thread_root,)
            ).fetchone()
            if existing is None:
                conn.execute(
                    """
                    INSERT INTO threads (
                        thread_root, project_id, parent_root, anchor_message_id, title,
                        suggested_folder, state, consequential, active_listen, created_at
                    ) VALUES (?,?,?,?,?,?, 'open', ?,?,?)
                    """,
                    (
                        thread_root, project_id, parent_root, anchor_message_id, title,
                        suggested_folder, int(bool(consequential)), int(bool(active_listen)),
                        _now(),
                    ),
                )
            row = _row(conn.execute(
                "SELECT * FROM threads WHERE thread_root=?", (thread_root,)
            ).fetchone())
            assert row is not None
            return row

    def get_thread(self, thread_root: str) -> Optional[dict[str, Any]]:
        conn = self._connect()
        try:
            return _row(conn.execute(
                "SELECT * FROM threads WHERE thread_root=?", (thread_root,)
            ).fetchone())
        finally:
            conn.close()

    def list_threads(
        self, *, project_id: Optional[str] = None, state: Optional[str] = None
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if project_id is not None:
            clauses.append("project_id=?")
            params.append(project_id)
        if state is not None:
            clauses.append("state=?")
            params.append(state)
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        conn = self._connect()
        try:
            rows = conn.execute(
                f"SELECT * FROM threads{where} ORDER BY created_at ASC, rowid ASC", params
            ).fetchall()
            return [row for row in (_row(r) for r in rows) if row is not None]
        finally:
            conn.close()

    def is_thread_settled(self, thread_root: str) -> bool:
        thread = self.get_thread(thread_root)
        return bool(thread and thread["state"] == "settled")

    def settle_thread(
        self, thread_root: str, *, submission_id: str, sender_root: str,
        outcome_message_id: Optional[str] = None,
    ) -> dict[str, Any]:
        with self._write() as conn:
            thread = _row(conn.execute(
                "SELECT * FROM threads WHERE thread_root=?", (thread_root,)
            ).fetchone())
            if thread is None:
                raise ProjectError(
                    "unregistered_thread", "Only a registered thread may be settled"
                )
            if thread["thread_root"] == thread["parent_root"]:
                raise ProjectError(
                    "cannot_lock_owner", "The project Owner chat (General) can never be locked"
                )
            if thread["state"] != "open":
                raise ProjectError("thread_already_settled", "This thread is already settled")
            submission = conn.execute(
                "SELECT kind FROM submissions WHERE submission_id=?", (submission_id,)
            ).fetchone()
            if submission is not None and submission["kind"] != "thread_settle":
                raise ProjectError(
                    "ordinary_submission",
                    "Only an explicit thread_settle submission can settle a thread",
                )
            if sender_root != thread["parent_root"]:
                own = conn.execute(
                    "SELECT 1 FROM assignments WHERE assignee_root=? AND parent_root=? "
                    "AND status IN ('open','waiting','submitted') LIMIT 1",
                    (sender_root, thread["parent_root"]),
                ).fetchone()
                if own is not None:
                    raise ProjectError(
                        "self_approval",
                        "A worker cannot settle or lock a thread it is assigned to",
                    )
                raise ProjectError(
                    "not_owning_parent", "Only the thread's owning parent may settle it"
                )
            now = _now()
            conn.execute(
                "UPDATE threads SET state='settled', settlement_submission_id=?, "
                "outcome_message_id=?, locked_at=? WHERE thread_root=?",
                (submission_id, outcome_message_id, now, thread_root),
            )
            settled = _row(conn.execute(
                "SELECT * FROM threads WHERE thread_root=?", (thread_root,)
            ).fetchone())
            assert settled is not None
            return settled

    # ── thread updates & cursors ───────────────────────────────────────────

    def add_thread_update(
        self, *, project_id: str, sender_root: str, target_root: Optional[str],
        note_text: str, file_refs: Iterable[str] = (),
    ) -> dict[str, Any]:
        if not project_id or not sender_root:
            raise ProjectError("invalid_update", "project_id and sender_root are required")
        if not note_text.strip():
            raise ProjectError("empty_update", "note_text is required")
        with self._write() as conn:
            cursor = conn.execute(
                "INSERT INTO thread_updates (project_id, sender_root, target_root, "
                "note_text, file_refs_json, created_at) VALUES (?,?,?,?,?,?)",
                (
                    project_id, sender_root, target_root, note_text,
                    json.dumps(_json_list(file_refs) or []), _now(),
                ),
            )
            next_id = int(cursor.lastrowid)
            row = _row(conn.execute(
                "SELECT * FROM thread_updates WHERE update_id=?", (next_id,)
            ).fetchone())
            assert row is not None
            return row

    def mark_update_wake_delivered(self, update_id: int) -> None:
        with self._write() as conn:
            conn.execute(
                "UPDATE thread_updates SET wake_delivered=1 WHERE update_id=?",
                (int(update_id),),
            )

    def get_cursor(self, chat_root: str, project_id: str) -> int:
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT last_read_update_id FROM update_cursors WHERE chat_root=? AND project_id=?",
                (chat_root, project_id),
            ).fetchone()
            return int(row[0]) if row is not None else 0
        finally:
            conn.close()

    def advance_cursor(self, chat_root: str, project_id: str, update_id: int) -> int:
        with self._write() as conn:
            conn.execute(
                "INSERT INTO update_cursors (chat_root, project_id, last_read_update_id, "
                "updated_at) VALUES (?,?,?,?) ON CONFLICT(chat_root, project_id) DO UPDATE SET "
                "last_read_update_id=MAX(last_read_update_id, excluded.last_read_update_id), "
                "updated_at=excluded.updated_at",
                (chat_root, project_id, int(update_id), _now()),
            )
            row = conn.execute(
                "SELECT last_read_update_id FROM update_cursors "
                "WHERE chat_root=? AND project_id=?",
                (chat_root, project_id),
            ).fetchone()
            return int(row[0]) if row is not None else int(update_id)

    def list_updates_after(
        self, project_id: str, after_id: int = 0, *, limit: Optional[int] = None,
        exclude_root: Optional[str] = None,
    ) -> list[dict[str, Any]]:
        conn = self._connect()
        try:
            sql = (
                "SELECT * FROM thread_updates WHERE project_id=? AND update_id>? "
            )
            params: list[Any] = [project_id, int(after_id)]
            if exclude_root is not None:
                sql += "AND NOT (sender_root=? OR (target_root=? AND wake_delivered=1)) "
                params += [exclude_root, exclude_root]
            sql += "ORDER BY update_id ASC"
            if limit is not None:
                sql += " LIMIT ?"
                params.append(int(limit))
            rows = conn.execute(sql, params).fetchall()
            return [row for row in (_row(r) for r in rows) if row is not None]
        finally:
            conn.close()

    def participant_projects(self, root: str) -> list[str]:
        """Projects this conversation root participates in (thread, work or updates)."""
        if not root:
            return []
        conn = self._connect()
        try:
            rows = conn.execute(
                """
                SELECT project_id FROM threads WHERE thread_root=? OR parent_root=?
                UNION SELECT project_id FROM assignments
                      WHERE (parent_root=? OR assignee_root=?)
                        AND status IN ('open','waiting','submitted','paused')
                UNION SELECT project_id FROM thread_updates WHERE sender_root=? OR target_root=?
                UNION SELECT project_id FROM update_cursors WHERE chat_root=?
                """,
                (root, root, root, root, root, root, root),
            ).fetchall()
            return sorted({str(row[0]) for row in rows if str(row[0] or "").strip()})
        finally:
            conn.close()

    # ── handoffs ───────────────────────────────────────────────────────────

    def create_handoff(
        self, *, source_project_id: str, source_thread_root: Optional[str],
        source_is_general: bool, target_project_id: str, target_owner_root: str,
        outcome_text: str, evidence_refs: Iterable[str] = (), obligations: Any = None,
        authority_bounds: str, destination_chat_link: str,
    ) -> dict[str, Any]:
        if not source_project_id or not target_project_id or not target_owner_root:
            raise ProjectError(
                "invalid_handoff",
                "source_project_id, target_project_id and target_owner_root are required",
            )
        if source_project_id == target_project_id:
            raise ProjectError(
                "same_project_handoff",
                "target_project_id must differ from the source project; use action='promote' for local work",
            )
        if not outcome_text.strip():
            raise ProjectError("empty_outcome", "outcome_text is required")
        if not authority_bounds.strip():
            raise ProjectError(
                "missing_authority_bounds", "authority_bounds is explicitly required"
            )
        handoff_id = f"ho-{uuid.uuid4().hex[:16]}"
        obligations_value = _json_list(obligations)
        with self._write() as conn:
            conn.execute(
                """
                INSERT INTO handoffs (
                    handoff_id, source_project_id, source_thread_root, source_is_general,
                    target_project_id, target_owner_root, outcome_text, evidence_refs_json,
                    obligations_json, authority_bounds, destination_chat_link, created_at
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    handoff_id, source_project_id, source_thread_root,
                    int(bool(source_is_general)), target_project_id, target_owner_root,
                    outcome_text, json.dumps(_json_list(evidence_refs) or []),
                    None if obligations_value is None else json.dumps(obligations_value),
                    authority_bounds, destination_chat_link, _now(),
                ),
            )
            row = _row(conn.execute(
                "SELECT * FROM handoffs WHERE handoff_id=?", (handoff_id,)
            ).fetchone())
            assert row is not None
            return row

    def get_handoff(self, handoff_id: str) -> Optional[dict[str, Any]]:
        conn = self._connect()
        try:
            return _row(conn.execute(
                "SELECT * FROM handoffs WHERE handoff_id=?", (handoff_id,)
            ).fetchone())
        finally:
            conn.close()

    def list_handoffs(self) -> list[dict[str, Any]]:
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT * FROM handoffs ORDER BY created_at ASC, rowid ASC"
            ).fetchall()
            return [row for row in (_row(r) for r in rows) if row is not None]
        finally:
            conn.close()

    # ── plugin meta and role assignments ───────────────────────────────────

    def get_meta(self, key: str) -> Optional[str]:
        conn = self._connect()
        try:
            row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
            return str(row["value"]) if row is not None else None
        finally:
            conn.close()

    def set_meta(self, key: str, value: str) -> None:
        with self._write() as conn:
            conn.execute(
                "INSERT INTO meta (key, value) VALUES (?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, str(value)),
            )

    @staticmethod
    def _role_row(row: Optional[sqlite3.Row]) -> Optional[dict[str, Any]]:
        if row is None:
            return None
        data = dict(row)
        data["role"] = data.get("role") or None
        return data

    def roles_map(self) -> dict[str, dict[str, Any]]:
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT * FROM roles ORDER BY lineage_root ASC"
            ).fetchall()
            return {
                str(row["lineage_root"]): data
                for row in rows
                if (data := self._role_row(row)) is not None
            }
        finally:
            conn.close()

    def get_role(self, lineage_root: str) -> Optional[dict[str, Any]]:
        conn = self._connect()
        try:
            return self._role_row(conn.execute(
                "SELECT * FROM roles WHERE lineage_root=?", (lineage_root,)
            ).fetchone())
        finally:
            conn.close()

    def put_role(
        self, lineage_root: str, *, role: Optional[str], source: str,
        project_id: Optional[str] = None, parent_root: Optional[str] = None,
        updated_at: Optional[float] = None,
    ) -> dict[str, Any]:
        if not lineage_root:
            raise ProjectError("invalid_role", "lineage_root is required")
        stamp = _now() if updated_at is None else float(updated_at)
        with self._write() as conn:
            conn.execute(
                """
                INSERT INTO roles (lineage_root, role, source, project_id, parent_root, updated_at)
                VALUES (?,?,?,?,?,?)
                ON CONFLICT(lineage_root) DO UPDATE SET
                    role=excluded.role, source=excluded.source,
                    project_id=excluded.project_id, parent_root=excluded.parent_root,
                    updated_at=excluded.updated_at
                """,
                (lineage_root, role or "", source, project_id, parent_root, stamp),
            )
            stored = self._role_row(conn.execute(
                "SELECT * FROM roles WHERE lineage_root=?", (lineage_root,)
            ).fetchone())
            assert stored is not None
            return stored

    def put_role_if_absent(
        self, lineage_root: str, *, role: Optional[str], source: str,
        project_id: Optional[str] = None, parent_root: Optional[str] = None,
        updated_at: Optional[float] = None,
    ) -> tuple[dict[str, Any], bool]:
        """Store one role assignment only when ``lineage_root`` is absent, under one transaction."""
        if not lineage_root:
            raise ProjectError("invalid_role", "lineage_root is required")
        stamp = _now() if updated_at is None else float(updated_at)
        with self._write() as conn:
            current = self._role_row(conn.execute(
                "SELECT * FROM roles WHERE lineage_root=?", (lineage_root,)
            ).fetchone())
            if current is not None:
                return current, False
            conn.execute(
                "INSERT INTO roles (lineage_root, role, source, project_id, parent_root, updated_at) "
                "VALUES (?,?,?,?,?,?)",
                (lineage_root, role or "", source, project_id, parent_root, stamp),
            )
            stored = self._role_row(conn.execute(
                "SELECT * FROM roles WHERE lineage_root=?", (lineage_root,)
            ).fetchone())
            assert stored is not None
            return stored, True

    def delete_role(self, lineage_root: str) -> bool:
        with self._write() as conn:
            cursor = conn.execute(
                "DELETE FROM roles WHERE lineage_root=?", (lineage_root,)
            )
            return int(cursor.rowcount or 0) > 0

    def prune_roles(self, lineage_roots: Iterable[str]) -> list[str]:
        wanted = sorted({str(item) for item in lineage_roots if str(item or "").strip()})
        if not wanted:
            return []
        placeholders = ",".join("?" for _ in wanted)
        with self._write() as conn:
            rows = conn.execute(
                f"SELECT lineage_root FROM roles WHERE lineage_root IN ({placeholders})",
                wanted,
            ).fetchall()
            removed = [str(row["lineage_root"]) for row in rows]
            if removed:
                delete_placeholders = ",".join("?" for _ in removed)
                conn.execute(
                    f"DELETE FROM roles WHERE lineage_root IN ({delete_placeholders})",
                    removed,
                )
            return removed

    def record_handoff_delivery(
        self, handoff_id: str, *, intercom_message_id: Optional[str]
    ) -> dict[str, Any]:
        with self._write() as conn:
            conn.execute(
                "UPDATE handoffs SET intercom_message_id=? WHERE handoff_id=?",
                (intercom_message_id, handoff_id),
            )
            row = _row(conn.execute(
                "SELECT * FROM handoffs WHERE handoff_id=?", (handoff_id,)
            ).fetchone())
            if row is None:
                raise ProjectError("no_handoff", "handoff does not exist")
            return row


__all__ = [
    "ASSIGNMENT_STATUSES",
    "DISPOSITIONS",
    "DISPOSITION_ALIASES",
    "ROLE_TABLES",
    "RUNTIME_KINDS",
    "SCHEMA_VERSION",
    "STAGE1_TABLES",
    "SUBMISSION_KINDS",
    "WAIT_KINDS",
    "ProjectError",
    "ProjectStore",
]
