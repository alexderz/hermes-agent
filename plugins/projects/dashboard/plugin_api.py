"""Projects dashboard routes, mounted at ``/api/plugins/projects/``.

Strictly one-way: this module may import core and plugin siblings, but no other
file under ``plugins/projects`` imports this module.

``GET /state`` returns the live profile snapshot projected to the Desktop
Projects types: ``threads``, ``workItems`` and ``rolesState``. Linked question
counts are counts only; question text and secrets never enter this payload.

``POST /threads/{thread_id}/follow-up`` validates that ``thread_id`` is an
existing settled thread, creates a real visible session through the profile's
gateway, registers a fresh open thread anchored on the settled outcome (never
reopening or mutating the settled thread), broadcasts ``threads.changed`` and
returns the new ``ProjectsThread`` JSON (HTTP 201).
"""

from __future__ import annotations

import asyncio
import importlib
import json
import logging
import sqlite3
import stat
import sys
import threading
import types
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from hermes_cli.plugin_events import broadcast_plugin_event
from hermes_cli.plugin_sdk.sessions import (
    GatewayUnavailableError,
    _validate_sibling_home,
    gateway_session_create,
    sibling_chains,
)
from hermes_constants import get_hermes_home

LOGGER = logging.getLogger(__name__)
PLUGIN_ID = "projects"
ROOT = Path(__file__).resolve().parent.parent
_PKG = "_projects_dashboard_pkg"
_PKG_LOCK = threading.Lock()
_NO_BODY: dict[str, Any] = {}
_TITLE_MAX_CHARS = 200

router = APIRouter()


# ── sibling modules (loaded without executing the plugin entry point) ───────


def _modules() -> dict[str, types.ModuleType]:
    with _PKG_LOCK:
        if _PKG not in sys.modules:
            shell = types.ModuleType(_PKG)
            shell.__path__ = [str(ROOT)]
            shell.__package__ = _PKG
            sys.modules[_PKG] = shell
        return {
            name: importlib.import_module(f"{_PKG}.{name}")
            for name in ("store", "service", "roles_service", "roles_store", "roles_icons")
        }


def _paths(home: Path) -> tuple[Path, Path]:
    return home, home / "plugin-data" / "projects"


def _refuse(status: int, error: str) -> JSONResponse:
    return JSONResponse(status_code=status, content={"ok": False, "error": error})


def _iso(timestamp: Any) -> str:
    try:
        moment = datetime.fromtimestamp(float(timestamp), tz=UTC)
    except (TypeError, ValueError, OverflowError, OSError):
        moment = datetime.now(UTC)
    return moment.isoformat().replace("+00:00", "Z")


def _path_kind(path: Path) -> str:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return "missing"
    except OSError:
        return "bad"
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        return "bad"
    return "regular"


def _readonly_uri(db_path: Path) -> str | None:
    """Read-only URI that neither creates sidecars nor reads a stale checkpoint."""
    if _path_kind(db_path) != "regular":
        return None
    wal = _path_kind(db_path.with_name(db_path.name + "-wal"))
    shm = _path_kind(db_path.with_name(db_path.name + "-shm"))
    if wal == "bad" or shm == "bad":
        return None
    try:
        uri = db_path.as_uri()
    except ValueError:
        return None
    if wal == "regular" and shm == "regular":
        return f"{uri}?mode=ro"
    if wal == "missing" and shm == "missing":
        return f"{uri}?mode=ro&immutable=1"
    return None


def _session_rows(home: Path, session_ids: list[str]) -> dict[str, dict[str, Any]]:
    """Read-only `{id, title, message_count}` rows for the requested sessions."""
    wanted = [sid for sid in dict.fromkeys(str(s) for s in session_ids if str(s or "").strip())]
    if not wanted:
        return {}
    try:
        from persistence.core.identity import SessionId
        from persistence_assembly import open_persistence_reader, profile_scope, store_exists

        scope = profile_scope(home=Path(home))
        if not store_exists(scope):
            return {}
        rows: dict[str, dict[str, Any]] = {}
        with open_persistence_reader(Path(home), patience_s=0.5, record_init_error=False) as db:
            for sid in wanted:
                target = SessionId(sid)
                if not db.sessions.owns_session(target):
                    continue
                record = db.sessions.get(target)
                if record is None:
                    continue
                rows[sid] = {
                    "title": str(getattr(record, "title", None) or ""),
                    "message_count": int(getattr(record, "message_count", 0) or 0),
                }
        return rows
    except Exception:  # health: allow BLE001 -- a missing or unreadable store reads as no rows
        LOGGER.debug("projects session row read skipped", exc_info=True)
        return {}


def _session_title(home: Path, session_id: str) -> str:
    rows = _session_rows(home, [session_id]) if session_id else {}
    return str((rows.get(session_id) or {}).get("title") or "")


def _project_meta(home: Path, project_id: str) -> dict[str, Any]:
    if not project_id:
        return {}
    root = home.parent.parent if home.parent.name == "profiles" else home
    uri = _readonly_uri(root / "projects.db")
    if uri is None:
        return {}
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=0.5)
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT id, slug, name, color FROM projects WHERE id=?", (project_id,)
        ).fetchone()
    except sqlite3.Error:
        return {}
    finally:
        if conn is not None:
            conn.close()
    return dict(row) if row is not None else {}


# ── state projection ────────────────────────────────────────────────────────


class _DashboardSessions:
    """Read-only SessionReader facade over the profile's session store for role segments."""

    def __init__(self, home: Path) -> None:
        self._home = home

    def chain(self, session_id: str) -> tuple[str, ...]:
        try:
            from persistence.core.identity import SessionId
            from persistence_assembly import open_persistence_reader, profile_scope, store_exists

            if not store_exists(profile_scope(home=self._home)):
                return ()
            with open_persistence_reader(self._home, patience_s=0.5, record_init_error=False) as db:
                target = SessionId(session_id)
                if not db.sessions.owns_session(target):
                    return ()
                return tuple(str(sid) for sid in db.lineage.chain(target))
        except Exception:
            LOGGER.debug("projects role segment chain skipped", exc_info=True)
            return ()

    def sibling_chains(self, profile_home: str, session_ids: list[str]) -> dict[str, str]:
        try:
            target = _validate_sibling_home(self._home, Path(profile_home))
            if target is None:
                return {}
            return dict(sibling_chains(target, session_ids))
        except Exception:
            LOGGER.debug("projects sibling session chains skipped", exc_info=True)
            return {}

    def get_meta(self, session_id: str) -> Any:
        return None

    def request_prompt_refresh(self, session_id: str) -> int:
        return 0

    def resolve_session(self, token: str) -> str | None:
        return None


def _settlement_json(
    thread: dict[str, Any], *, store: Any, home: Path
) -> dict[str, Any] | None:
    if thread.get("state") != "settled":
        return None
    submission = None
    submission_id = thread.get("settlement_submission_id")
    if submission_id:
        submission = store.get_submission(str(submission_id))
    if submission is None:
        candidates = [
            row
            for row in store.list_submissions()
            if row.get("thread_root") == thread.get("thread_root")
            and row.get("kind") == "thread_settle"
        ]
        if candidates:
            submission = candidates[-1]
    handoff_row = None
    key = str((submission or {}).get("idempotency_key") or "")
    if key.startswith("handoff:"):
        handoff_row = store.get_handoff(key.split(":", 1)[1])
    if handoff_row is None:
        matches = [
            row
            for row in store.list_handoffs()
            if row.get("source_thread_root") == thread.get("thread_root")
        ]
        if matches:
            handoff_row = matches[-1]
    settlement: dict[str, Any] = {
        "consequential": bool(thread.get("consequential")),
        "outcome": str((submission or {}).get("outcome_text") or ""),
        "settledAt": _iso(thread.get("locked_at") or thread.get("created_at")),
    }
    refs = (submission or {}).get("evidence_refs_json")
    if isinstance(refs, list) and refs:
        settlement["evidenceRefs"] = [str(ref) for ref in refs]
    obligations = (submission or {}).get("obligations_json")
    if isinstance(obligations, list) and obligations:
        settlement["obligations"] = [str(item) for item in obligations]
    if thread.get("outcome_message_id"):
        settlement["outcomeMessageId"] = str(thread["outcome_message_id"])
    if handoff_row is not None:
        target_id = str(handoff_row.get("target_project_id") or "")
        meta = _project_meta(home, target_id)
        handoff: dict[str, Any] = {
            "destinationChatLink": str(handoff_row.get("destination_chat_link") or ""),
            "targetChatId": str(handoff_row.get("target_owner_root") or ""),
            "targetProjectId": target_id,
            "targetProjectLabel": str(meta.get("name") or target_id),
        }
        color = str(meta.get("color") or "").strip()
        if color:
            handoff["targetProjectColor"] = color
        settlement["handoff"] = handoff
    return settlement


def _thread_json(
    thread: dict[str, Any],
    *,
    store: Any,
    store_module: Any,
    home: Path,
    sessions: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    thread_id = str(thread.get("thread_root") or "")
    title = str(thread.get("title") or "")
    if not title:
        title = str((sessions.get(thread_id) or {}).get("title") or "")
    payload: dict[str, Any] = {
        "threadSessionId": thread_id,
        "threadId": thread_id,
        "projectId": str(thread.get("project_id") or ""),
        "parentSessionId": str(thread.get("parent_root") or ""),
        "anchorMessageId": str(thread.get("anchor_message_id") or ""),
        "title": title,
        "state": str(thread.get("state") or "open"),
        "messageCount": int((sessions.get(thread_id) or {}).get("message_count") or 0),
    }
    folder = str(thread.get("suggested_folder") or "")
    if folder:
        payload["suggestedFolder"] = folder
    settlement = _settlement_json(thread, store=store, home=home)
    if settlement is not None:
        payload["settlement"] = settlement
    return payload


def _work_status(raw_status: Any) -> str:
    status = str(raw_status or "open")
    return {
        "open": "active",
        "submitted": "active",
        "waiting": "waiting",
        "paused": "blocked",
        "closed": "done",
        "cancelled": "done",
    }.get(status, "active")


def _work_items(
    store: Any, home: Path, sessions: dict[str, dict[str, Any]]
) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    submissions_by_assignment: dict[str, dict[str, Any]] = {}
    for submission in store.list_submissions():
        aid = str(submission.get("assignment_id") or "")
        if aid:
            submissions_by_assignment[aid] = submission
    for assignment in store.list_assignments():
        if assignment.get("status") in ("closed", "cancelled"):
            continue
        assignment_id = str(assignment.get("assignment_id") or "")
        latest = submissions_by_assignment.get(assignment_id)
        linked = assignment.get("linked_question_ids_json")
        linked_count = len(linked) if isinstance(linked, list) else 0
        wait_kind = str(assignment.get("wait_kind") or "none")
        wait_value = wait_kind if wait_kind in ("quota", "question", "external", "operator") else None
        parent_root = str(assignment.get("parent_root") or "")
        assignee_root = str(assignment.get("assignee_root") or "")
        evidence = (latest or {}).get("evidence_refs_json")
        next_or_wait = str(
            assignment.get("wait_condition")
            or assignment.get("resume_after")
            or ("" if assignment.get("status") == "open" else assignment.get("status") or "")
        )
        items.append(
            {
                "assignmentId": assignment_id,
                "projectId": str(assignment.get("project_id") or ""),
                "outcome": str(assignment.get("outcome") or ""),
                "status": _work_status(assignment.get("status")),
                "supervisorTitle": str(
                    (sessions.get(parent_root) or {}).get("title") or parent_root
                ),
                "assigneeTitle": str(
                    (sessions.get(assignee_root) or {}).get("title") or assignee_root
                ),
                "attempt": int(assignment.get("attempt") or 1),
                "lastMaterialChange": _iso(
                    (latest or {}).get("updated_at") or assignment.get("updated_at")
                ),
                "waitKind": wait_value,
                "waitCondition": assignment.get("wait_condition"),
                "nextOrWait": next_or_wait,
                "evidenceRefs": (
                    [str(ref) for ref in evidence] if isinstance(evidence, list) else []
                ),
                "linkedQuestionCount": linked_count,
                "needsUser": wait_kind in ("question", "operator") or linked_count > 0,
            }
        )
    return items


def _roles_state(home: Path, data_dir: Path, modules: dict[str, types.ModuleType]) -> dict[str, Any]:
    roles_store = modules["roles_store"]
    roles_service = modules["roles_service"]
    roles_icons = modules["roles_icons"]
    try:
        from hermes_cli.gateway_multiplex_mode import default_gateway_multiplexes
        from hermes_cli.profiles import list_profile_names

        root = home.parent.parent if home.parent.name == "profiles" else home
        multiplexed = len(list_profile_names()) > 1 or default_gateway_multiplexes(root)
    except Exception:  # health: allow BLE001 -- missing profile discovery leaves multiplex unset
        LOGGER.debug("projects profile discovery skipped", exc_info=True)
        multiplexed = None
    with roles_store.role_scope(
        data_dir,
        home,
        sessions=_DashboardSessions(home),
        emit=None,
        multiplexed=multiplexed,
    ):
        state = roles_service.build_state()
        role_rows = state.get("roles") or []
        icon_specs = {
            item["name"]: item["icon"] for item in role_rows if isinstance(item, dict)
        }
        for name in sorted(roles_icons.BUILTIN_ROLES):
            icon_specs.setdefault(name, roles_icons.public_icon(name))
    state["icons"] = icon_specs
    state["palette"] = roles_icons.COLOR_PALETTE
    return state


class _ReadOnlyProjectStore:
    """Read-only view over projects.db for GET /state (no schema, PRAGMA or chmod writes)."""

    def __init__(self, uri: str, store_module: Any) -> None:
        self._uri = uri
        self._store_module = store_module

    def _rows(self, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        conn: sqlite3.Connection | None = None
        try:
            conn = sqlite3.connect(self._uri, uri=True, timeout=0.5)
            conn.row_factory = sqlite3.Row
            rows = conn.execute(sql, params).fetchall()
        except sqlite3.Error:
            LOGGER.debug("projects read-only query skipped", exc_info=True)
            return []
        finally:
            if conn is not None:
                conn.close()
        return [
            row
            for row in (self._store_module._row(item) for item in rows)
            if row is not None
        ]

    def _one(self, sql: str, params: tuple[Any, ...]) -> dict[str, Any] | None:
        rows = self._rows(sql, params)
        return rows[0] if rows else None

    def list_threads(self) -> list[dict[str, Any]]:
        return self._rows("SELECT * FROM threads ORDER BY created_at ASC, rowid ASC")

    def list_assignments(self) -> list[dict[str, Any]]:
        return self._rows("SELECT * FROM assignments ORDER BY created_at ASC, rowid ASC")

    def list_submissions(self) -> list[dict[str, Any]]:
        return self._rows("SELECT * FROM submissions ORDER BY created_at ASC, rowid ASC")

    def get_submission(self, submission_id: str) -> dict[str, Any] | None:
        return self._one(
            "SELECT * FROM submissions WHERE submission_id=?", (submission_id,)
        )

    def list_handoffs(self) -> list[dict[str, Any]]:
        return self._rows("SELECT * FROM handoffs ORDER BY created_at ASC, rowid ASC")

    def get_handoff(self, handoff_id: str) -> dict[str, Any] | None:
        return self._one("SELECT * FROM handoffs WHERE handoff_id=?", (handoff_id,))


def _state_payload(home: Path) -> dict[str, Any]:
    home, data_dir = _paths(Path(home))
    modules = _modules()
    store_module = modules["store"]
    db_path = data_dir / "projects.db"
    threads: list[dict[str, Any]] = []
    work_items: list[dict[str, Any]] = []
    uri = _readonly_uri(db_path)
    if uri is not None:
        store = _ReadOnlyProjectStore(uri, store_module)
        thread_rows = store.list_threads()
        assignment_rows = store.list_assignments()
        session_ids = [
            str(row.get("thread_root") or "") for row in thread_rows
        ] + [
            str(row.get("parent_root") or "") for row in assignment_rows
        ] + [
            str(row.get("assignee_root") or "") for row in assignment_rows
        ]
        sessions = _session_rows(home, session_ids)
        threads = [
            _thread_json(
                row,
                store=store,
                store_module=store_module,
                home=home,
                sessions=sessions,
            )
            for row in thread_rows
        ]
        work_items = _work_items(store, home, sessions)
    return {
        "threads": threads,
        "workItems": work_items,
        "rolesState": _roles_state(home, data_dir, modules),
    }


@router.get("/state")
async def get_state():
    """Live profile-scoped Projects snapshot for Desktop."""
    home = Path(get_hermes_home())
    return await asyncio.to_thread(_state_payload, home)


# ── follow-up creation ──────────────────────────────────────────────────────


async def _body(request: Request, allowed: frozenset[str]) -> tuple[dict[str, Any] | None, JSONResponse | None]:
    raw = await request.body()
    if not raw:
        return dict(_NO_BODY), None
    try:
        data = json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        return None, _refuse(400, "invalid_json")
    if not isinstance(data, dict):
        return None, _refuse(400, "invalid_body")
    if set(data) - allowed:
        return None, _refuse(400, "unexpected_field")
    return data, None


def _clean_fallback_title(text: str) -> str:
    cleaned = "".join(ch for ch in str(text) if ord(ch) >= 0x20 and ord(ch) != 0x7f)
    return cleaned.strip()[:_TITLE_MAX_CHARS]


def _follow_up_blocking(
    home: Path, thread_id: str, title_value: str | None
) -> tuple[int, dict[str, Any]]:
    home, data_dir = _paths(Path(home))
    modules = _modules()
    store_module = modules["store"]
    db_path = data_dir / "projects.db"
    if not db_path.is_file() or db_path.is_symlink():
        return 404, {"ok": False, "error": "not_found"}
    store = store_module.ProjectStore(db_path)
    thread = store.get_thread(thread_id)
    if thread is None:
        return 404, {"ok": False, "error": "not_found"}
    if thread.get("state") != "settled":
        return 409, {"ok": False, "error": "not_settled"}
    if title_value is not None and title_value.strip():
        title = title_value.strip()
    else:
        fallback = f"{thread.get('title') or 'Thread'} follow-up"
        title = _clean_fallback_title(fallback) or "Thread follow-up"
    anchor = thread.get("outcome_message_id") or thread.get("anchor_message_id") or None
    payload = {
        "title": title,
        "request_id": f"projects-follow-up-{uuid4().hex}",
    }
    try:
        created = gateway_session_create(home, payload)
    except GatewayUnavailableError:
        return 503, {"ok": False, "error": "gateway_unavailable"}
    except Exception:
        LOGGER.warning("projects follow-up session create failed", exc_info=True)
        return 503, {"ok": False, "error": "session_create_failed"}
    stored_id = created.get("stored_session_id") or created.get("session_id")
    if not stored_id:
        return 503, {"ok": False, "error": "session_create_failed"}
    new_session_id = str(stored_id)
    service_module = modules["service"]
    service = service_module.ProjectService(data_dir, profile_home=home)
    folder = service._lazy_suggested_folder(
        str(thread.get("project_id") or ""), title, new_session_id
    )
    try:
        new_thread = store.register_thread(
            new_session_id,
            project_id=str(thread.get("project_id") or ""),
            parent_root=str(thread.get("parent_root") or ""),
            anchor_message_id=str(anchor) if anchor else None,
            title=title,
            suggested_folder=folder or None,
        )
    except store_module.ProjectError as exc:
        LOGGER.warning("projects follow-up thread registration failed: %s", exc.code)
        return 500, {"ok": False, "error": "thread_register_failed"}
    try:
        broadcast_plugin_event(
            PLUGIN_ID,
            "threads.changed",
            {
                "thread_id": new_session_id,
                "project_id": str(new_thread.get("project_id") or ""),
                "state": "open",
            },
        )
    except Exception:
        LOGGER.debug("projects threads.changed broadcast skipped", exc_info=True)
    content = _thread_json(
        new_thread,
        store=store,
        store_module=store_module,
        home=home,
        sessions={},
    )
    return 201, content


@router.post("/threads/{thread_id}/follow-up")
async def follow_up(thread_id: str, request: Request):
    """Create a fresh open thread anchored on a settled thread's outcome (201)."""
    body, refusal = await _body(request, frozenset({"title"}))
    if refusal is not None:
        return refusal
    title_value = body.get("title")
    if title_value is not None:
        if not isinstance(title_value, str):
            return _refuse(400, "invalid_title")
        if len(title_value) > _TITLE_MAX_CHARS or any(
            ord(ch) < 0x20 or ord(ch) == 0x7f for ch in title_value
        ):
            return _refuse(400, "invalid_title")
    home = Path(get_hermes_home())
    status_code, content = await asyncio.to_thread(
        _follow_up_blocking, home, thread_id, title_value
    )
    return JSONResponse(status_code=status_code, content=content)
