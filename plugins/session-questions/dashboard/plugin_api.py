"""Session-questions dashboard routes, mounted at ``/api/plugins/session-questions/``.

The pane reaches this router through the dashboard's ``pluginRest`` (path, JSON body, ``?profile=``)
and never through a chat socket, so the focused session arrives in the request body of ``list``
and every question-scoped route derives its session from the stored question row. No route accepts
a transcript row id or a secret value; the protected capture is a viewer-socket method, not a route
here.

Every route opens the store for the request's profile home (``hermes_constants.get_hermes_home()``,
bound by the gateway's ``_plugin_route_secret_scope`` dependency) and refuses with HTTP 503 when
this process holds no session authority for that home/session. A busy store (``StoreBusy``) is the
same 503 refusal, never a wait or a 500. Error bodies are ``{"ok": false, "error": <code>}`` and
never repeat a rejected field's value.

Route contract (JSON in, JSON out):

``POST /questions/list``
    body ``{"session_id": str}``
    -> ``{"ok": true, "session_id": str, "questions": [row...], "in_flight": batch|null}``
    ``questions`` are the session's ``open`` rows exactly as stored (no derived presentation,
    length, or measured type). ``batch`` is the latest in-flight summary:
    ``{"id", "batch_id", "state", "question_ids", "native_status", "native_outcome",
    "refusal"}`` (``id`` is the press/native request id).

``POST /questions/{question_id}/get``
    body ``{}`` or ``{"session_id": str}`` (an assertion; the stored row stays authoritative)
    -> ``{"ok": true, "question": row}``. A ``session_id`` that differs from the row is refused
    with 403.

``PUT /questions/{question_id}/draft``
    body ``{"draft": str|null, "session_id"?: str}``;  ``null``/blank clears.
    -> ``{"ok": true, "question": row}``; emits ``questions.draft_updated`` with
    ``{"session_id", "question_id", "has_draft"}``. Refused on a secret question.

``POST /questions/{question_id}/secret-facts``
    body ``{}`` or ``{"session_id": str}``
    -> ``{"ok": true, "question_id", "session_id", "secret_kind", "secret_facts",
    "safe_receipt"}`` (public metadata only, never a value). Refused on a non-secret question.

``POST /questions/{question_id}/secret-receipt``
    body ``{"receipt": {...}, "session_id"?: str}``
    -> ``{"ok": true, "question": row}``; the receipt must be facts-only, its ``kind`` must equal
    the question's ``secret_kind``, and its ``name``/``path`` must equal the question's public
    facts. Emits ``questions.receipt_staged`` with
    ``{"session_id", "question_id", "secret_kind", "has_receipt"}``.

``POST /batches/submit``
    body ``{"press_id": str, "question_ids": [str...], "answers": {qid: str},
    "session_id"?: str}``
    -> ``{"ok": true, "created": bool, "batch": row}`` or the admission refusal
    ``{"ok": false, "kind": ..., "error": ...}``. The session is derived from the question rows;
    mixed sessions and a mismatching asserted ``session_id`` are refused. A fresh commit emits
    ``questions.batch_submitted`` with ``{"session_id", "batch_id", "state", "question_ids"}``.

``POST /questions/{question_id}/withdraw``
    body ``{}`` or ``{"session_id": str}``
    -> ``{"ok": true, "changed": true, "question": row}`` with ``settlement_source="pane"``; emits
    ``questions.withdrawn`` with ``{"session_id", "question_id", "state", "settlement_source",
    "changed"}``.

A question that is absent is 404; a question in another session is 403; a question that is not
``open`` where the verb requires it is 409 (``not_open``). Every route refuses an unknown body
field and a raw-secret or transcript-row field with 400. Events fire only on a successful write and
carry no secret value.

An ``unknown`` batch is acknowledged through the delivery walk's native verb
(``admission.resolve_unknown_batch``), not a pane route: the frozen interface list has no
acknowledge entry and the pane's states (``Delivery unknown``) need none.
"""

from __future__ import annotations

import asyncio
import importlib
import importlib.util
import json
import logging
import sys
import threading
from collections.abc import Iterable
from contextlib import contextmanager
from pathlib import Path
from types import ModuleType
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from gateway import session_owner_batch as _owner_batch
from hermes_cli.plugin_events import broadcast_plugin_event, emit_plugin_session_event
from hermes_constants import get_hermes_home

LOGGER = logging.getLogger(__name__)
PLUGIN_ID = "session-questions"

_SIBLINGS = ("store", "admission", "extension")
_FALLBACK_PACKAGE = "_session_questions_dashboard_pkg"
_FALLBACK_LOCK = threading.Lock()
_ROOT = Path(__file__).resolve().parent.parent

# Raw secret material is never a route field, under any of these spellings.
_SECRET_FIELDS = frozenset({
    "value", "secret", "secret_value", "secret_bytes", "password", "token", "api_key",
    "content", "raw_value",
})
# The pane never addresses the transcript; the store has no such column on purpose.
_TRANSCRIPT_FIELDS = frozenset({"transcript_row_id", "message_id", "row_id"})
_NO_BODY: dict[str, Any] = {}

router = APIRouter()


class _Busy(Exception):
    """The store refused the nonblocking lease; the route answers 503 instead of waiting."""


# ── module identity ─────────────────────────────────────────────────────────


def _sibling_group(profile_home: str) -> dict[str, ModuleType] | None:
    """The already-loaded ``store``/``admission``/``extension`` modules for this plugin, if any.

    A live gateway loads ``__init__.py`` (and through it ``store``, ``extension`` and ``admission``)
    under the plugin manager's package name, where ``admission._INSTALLED`` holds the profile's live
    ``(ctx, profile_home)``. Reusing that exact object is what makes a dashboard commit schedule the
    same delivery walk and share the same in-flight press set. The modules are found by file, not by
    name: the dashboard's own module is imported outside any package.
    """
    groups: dict[str, dict[str, ModuleType]] = {}
    for module in list(sys.modules.values()):
        path = getattr(module, "__file__", None)
        if not isinstance(path, str):
            continue
        try:
            resolved = Path(path).resolve()
        except (OSError, RuntimeError):
            continue
        if resolved.parent != _ROOT or resolved.stem not in _SIBLINGS:
            continue
        groups.setdefault(str(getattr(module, "__package__", "")), {})[resolved.stem] = module
    complete = [group for group in groups.values() if len(group) == len(_SIBLINGS)]
    if not complete:
        return None
    try:
        from hermes_constants import hermes_home_key
        key = hermes_home_key(profile_home)
    except (ImportError, ValueError, TypeError):
        key = None

    def rank(group: dict[str, ModuleType]) -> tuple[int, int]:
        state = getattr(group["admission"], "_INSTALLED", None)
        installed = int(key is not None and isinstance(state, dict) and key in state)
        private = int(group["admission"].__name__.startswith(_FALLBACK_PACKAGE + "."))
        # A live plugin load outranks the standalone fallback even before an authority attaches;
        # the profile-installed group outranks every other live load.
        return installed, 1 - private

    return max(complete, key=rank)


def _private_package() -> dict[str, ModuleType]:
    """Load this plugin directory as a private package (standalone import: no live plugin load)."""
    with _FALLBACK_LOCK:
        if _FALLBACK_PACKAGE not in sys.modules:
            spec = importlib.util.spec_from_file_location(
                _FALLBACK_PACKAGE, _ROOT / "__init__.py",
                submodule_search_locations=[str(_ROOT)])
            if spec is None or spec.loader is None:
                raise ImportError("cannot load the session-questions plugin package")
            package = importlib.util.module_from_spec(spec)
            sys.modules[_FALLBACK_PACKAGE] = package
            try:
                spec.loader.exec_module(package)
            except BaseException:
                sys.modules.pop(_FALLBACK_PACKAGE, None)
                raise
        return {name: importlib.import_module(f"{_FALLBACK_PACKAGE}.{name}") for name in _SIBLINGS}


def _siblings(profile_home: str) -> dict[str, ModuleType]:
    return _sibling_group(profile_home) or _private_package()


@contextmanager
def _store_context(profile_home: str):
    """``(siblings, store)`` for this request's profile; a busy lease becomes ``_Busy``."""
    modules = _siblings(profile_home)
    store_module = modules["store"]
    try:
        store = store_module.SessionQuestionStore(home=profile_home)
    except store_module.StoreBusy:
        raise _Busy from None
    try:
        yield modules, store
    except store_module.StoreBusy:
        raise _Busy from None


# ── request/refusal helpers ─────────────────────────────────────────────────


def _refuse(status: int, error: str) -> JSONResponse:
    return JSONResponse(status_code=status, content={"ok": False, "error": error})


def _busy() -> JSONResponse:
    return _refuse(503, "busy")


def _authority_unavailable() -> JSONResponse:
    return _refuse(503, "authority_unavailable")


def _has_authority(session_id: str, profile_home: str) -> bool:
    return _owner_batch.available(profile_home) and \
        _owner_batch.authority_for(session_id, profile_home) is not None


async def _body(request: Request, allowed: frozenset[str]) -> tuple[dict[str, Any] | None, JSONResponse | None]:
    """Parse a JSON object body and refuse disallowed, secret, or transcript fields."""
    raw = await request.body()
    if not raw:
        return dict(_NO_BODY), None
    try:
        data = json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        return None, _refuse(400, "invalid_json")
    if not isinstance(data, dict):
        return None, _refuse(400, "invalid_body")
    keys = set(data)
    if keys & _SECRET_FIELDS:
        return None, _refuse(400, "secret_field_refused")
    if keys & _TRANSCRIPT_FIELDS:
        return None, _refuse(400, "transcript_row_refused")
    if keys - allowed:
        return None, _refuse(400, "unexpected_field")
    return data, None


def _session_assertion(body: dict[str, Any]) -> tuple[str | None, JSONResponse | None]:
    """The caller's optional session assertion; it never replaces the stored row's session."""
    if "session_id" not in body:
        return None, None
    value = body["session_id"]
    if not isinstance(value, str) or not value.strip():
        return None, _refuse(400, "invalid_session")
    return value, None


def _stored_question(store: Any, question_id: str,
                     asserted: str | None) -> tuple[dict[str, Any] | None, JSONResponse | None]:
    row = store.get(question_id)
    if row is None:
        return None, _refuse(404, "not_found")
    if asserted is not None and asserted != row["session_id"]:
        return None, _refuse(403, "cross_session")
    return row, None


def _in_flight(store_module: ModuleType, store: Any, session_id: str) -> dict[str, Any] | None:
    states = tuple(sorted(store_module.IN_FLIGHT_BATCH_STATES))
    batches = store.list_batches(session_id, states=states)
    if not batches:
        return None
    batch = batches[-1]
    return {
        "id": batch["id"],
        "batch_id": batch["id"],
        "state": batch["state"],
        "question_ids": list(batch["question_ids"]),
        "native_status": batch.get("native_status") or "",
        "native_outcome": batch.get("native_outcome") or "",
        "refusal": batch.get("refusal"),
    }


_ENV_RECEIPT_KEYS = frozenset({"kind", "name", "stored_as"})
_FILE_RECEIPT_KEYS = frozenset({
    "kind", "path", "saved_to", "mode", "owner", "group", "bytes", "byte_count",
})


def _receipt_refusal(row: dict[str, Any], receipt: dict[str, Any]) -> str | None:
    """Refuse a receipt that is not exactly the native facts for this question's kind.

    The safe receipt is echoed on every read and its file metadata is copied into the owner input,
    so a free-form string the native capture did not return could carry a secret out of the pane.
    Only the per-kind fact keys are accepted, and every value must equal the question's public
    facts (or be a validated byte count).
    """
    facts = row.get("secret_facts") or {}
    if row["secret_kind"] == "secret_env":
        if set(receipt) - _ENV_RECEIPT_KEYS:
            return "invalid_receipt"
        if receipt.get("kind") != "secret_env" or receipt.get("name") != facts.get("name"):
            return "receipt_mismatch"
        if "stored_as" in receipt and receipt["stored_as"] != facts.get("name"):
            return "receipt_mismatch"
        return None
    if set(receipt) - _FILE_RECEIPT_KEYS:
        return "invalid_receipt"
    if receipt.get("kind") != "secret_file" or receipt.get("path") != facts.get("path"):
        return "receipt_mismatch"
    if "saved_to" in receipt and receipt["saved_to"] != facts.get("path"):
        return "receipt_mismatch"
    for field in ("mode", "owner", "group"):
        if field in receipt and receipt[field] != facts.get(field):
            return "receipt_mismatch"
    for field in ("bytes", "byte_count"):
        if field in receipt:
            value = receipt[field]
            if not isinstance(value, int) or isinstance(value, bool) or value < 0:
                return "invalid_receipt"
    return None


def _submit_status(result: dict[str, Any]) -> int:
    if result.get("ok"):
        return 200
    if result.get("error") in ("invalid_press", "invalid_session", "invalid_payload"):
        return 400
    return 409


def _broadcast_counts_changed(session_id: str) -> None:
    try:
        broadcast_plugin_event(PLUGIN_ID, "questions.open_counts_changed", {"session_id": session_id})
    except Exception:
        LOGGER.debug("session-questions open_counts_changed broadcast skipped", exc_info=True)


def _resolve_root(db: Any, session_id: str) -> str:
    try:
        chain = db.lineage.lineage(session_id)
    except Exception:
        LOGGER.debug("session-questions lineage lookup skipped", exc_info=True)
        return session_id
    root = str(chain[0]) if chain else session_id
    if root == session_id:
        try:
            rotated = db.lineage.tool_rotation_root(session_id)
        except Exception:
            LOGGER.debug("session-questions rotation root lookup skipped", exc_info=True)
            rotated = None
        if rotated:
            return str(rotated)
    return root


def _counts_with_lineage_roots(raw_counts: dict[str, int], profile_home: str) -> dict[str, int]:
    """Roll open counts up to durable lineage root ids so rotated sidebar rows match."""
    if not raw_counts:
        return {}
    try:
        from persistence_assembly import open_persistence_reader
        with open_persistence_reader(Path(profile_home), patience_s=0.25) as db:
            roots = {sid: _resolve_root(db, sid) for sid in raw_counts}
    except Exception:
        LOGGER.debug("session-questions lineage reader skipped", exc_info=True)
        return dict(raw_counts)
    counts: dict[str, int] = {}
    for sid, count in raw_counts.items():
        root = roots.get(sid, sid)
        counts[root] = counts.get(root, 0) + count
    for sid in raw_counts:
        root = roots.get(sid, sid)
        if sid != root and sid not in counts:
            counts[sid] = counts[root]
    return counts


def _resolve_tip(db: Any, session_id: str) -> str:
    try:
        tip = db.lineage.tip(session_id)
    except Exception:
        LOGGER.debug("session-questions tip lookup skipped", exc_info=True)
        return session_id
    return str(tip) if tip else session_id


def _session_record(db: Any, session_id: str) -> Any:
    try:
        return db.sessions.get(session_id)
    except Exception:
        LOGGER.debug("session-questions session lookup skipped", exc_info=True)
        return None


def _session_meta(db: Any, candidates: tuple[str, ...]) -> dict[str, Any]:
    title = ""
    source = ""
    cwd = ""
    archived = False
    pinned = False
    seen: set[str] = set()
    first_record = None
    for sid in candidates:
        if not sid or sid in seen:
            continue
        seen.add(sid)
        rec = _session_record(db, sid)
        if rec is None:
            continue
        if first_record is None:
            first_record = rec
        rec_title = getattr(rec, "title", None)
        if not title and isinstance(rec_title, str) and rec_title.strip():
            title = rec_title.strip()
        if not source:
            rec_source = getattr(rec, "source", None)
            if isinstance(rec_source, str) and rec_source.strip():
                source = rec_source.strip()
        if not cwd:
            rec_cwd = getattr(rec, "cwd", None)
            if isinstance(rec_cwd, str) and rec_cwd.strip():
                cwd = rec_cwd.strip()
        if bool(getattr(rec, "pinned", False)):
            pinned = True
    if first_record is not None:
        archived = bool(getattr(first_record, "archived", False))
    return {"title": title, "source": source, "cwd": cwd, "archived": archived, "pinned": pinned}


def _resolve_projects_for_cwds(cwds: Iterable[str], profile_home: str) -> dict[str, tuple[str, str]]:
    """Map non-empty cwds to ``(project_id, project_name)`` via the profile's ``projects.db``."""
    unique_cwds = [c for c in dict.fromkeys(cwds) if c]
    if not unique_cwds:
        return {}
    db_path = Path(profile_home) / "projects.db"
    if not db_path.exists():
        return {}
    resolved: dict[str, tuple[str, str]] = {}
    try:
        from hermes_cli import projects_db as pdb
        with pdb.connect_closing(db_path=db_path) as conn:
            for cwd in unique_cwds:
                project = pdb.project_for_path(conn, cwd)
                if project is not None:
                    resolved[cwd] = (str(project.id), str(project.name or "").strip())
    except Exception:
        LOGGER.debug("session-questions project lookup skipped", exc_info=True)
    return resolved


def _group_open_questions_by_session(rows: list[dict[str, Any]], profile_home: str) -> list[dict[str, Any]]:
    """Group open questions by durable lineage root and enrich with project and session titles."""
    if not rows:
        return []
    unique_sids = list(dict.fromkeys(str(row["session_id"]) for row in rows))
    roots: dict[str, str] = {}
    tips: dict[str, str] = {}
    meta_by_root: dict[str, dict[str, Any]] = {}
    try:
        from persistence_assembly import open_persistence_reader
        with open_persistence_reader(Path(profile_home), patience_s=0.25) as db:
            for sid in unique_sids:
                root = _resolve_root(db, sid)
                tip = _resolve_tip(db, sid)
                roots[sid] = root
                tips[root] = tip
            for root in dict.fromkeys(roots.values()):
                tip = tips.get(root, root)
                member_sids = tuple(sid for sid, mapped in roots.items() if mapped == root)
                meta_by_root[root] = _session_meta(db, (tip, *member_sids, root))
    except Exception:
        LOGGER.debug("session-questions list-all metadata reader skipped", exc_info=True)
        for sid in unique_sids:
            roots[sid] = sid
            tips[sid] = sid
            meta_by_root[sid] = {"title": "", "source": "", "cwd": "", "archived": False, "pinned": False}

    projects_by_cwd = _resolve_projects_for_cwds(
        (meta.get("cwd", "") for meta in meta_by_root.values()), profile_home
    )

    grouped: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        root = roots.get(str(row["session_id"]), str(row["session_id"]))
        grouped.setdefault(root, []).append(row)

    sessions: list[dict[str, Any]] = []
    for root, group_rows in grouped.items():
        meta = meta_by_root.get(root, {"title": "", "source": "", "cwd": "", "archived": False, "pinned": False})
        project_id, project_name = projects_by_cwd.get(meta.get("cwd", ""), ("", ""))
        latest_created = max((float(item.get("created") or 0.0) for item in group_rows), default=0.0)
        sessions.append({
            "session_id": tips.get(root, group_rows[-1]["session_id"]),
            "root_session_id": root,
            "title": meta["title"],
            "project_id": project_id,
            "project_name": project_name,
            "source": meta["source"],
            "archived": meta["archived"],
            "pinned": meta["pinned"],
            "latest_question_at": latest_created,
            "open_count": len(group_rows),
            "questions": group_rows,
        })

    sessions.sort(key=lambda item: (
        0 if item["project_name"] else 1,
        item["project_name"].casefold(),
        0 if item["title"] else 1,
        item["title"].casefold() if item["title"] else item["root_session_id"].casefold(),
        item["root_session_id"],
    ))
    return sessions


# ── routes ──────────────────────────────────────────────────────────────────


@router.post("/questions/open-counts")
async def list_open_counts(request: Request):
    _data, refusal = await _body(request, frozenset())
    if refusal is not None:
        return refusal
    profile_home = str(get_hermes_home())
    if not _owner_batch.available(profile_home):
        return _authority_unavailable()
    try:
        with _store_context(profile_home) as (_modules, store):
            raw_counts = store.open_counts()
    except _Busy:
        return _busy()
    counts = await asyncio.to_thread(_counts_with_lineage_roots, raw_counts, profile_home) if raw_counts else {}
    return {"ok": True, "counts": counts, "total_open": sum(raw_counts.values())}


@router.post("/questions/list-all")
async def list_all_questions(request: Request):
    _data, refusal = await _body(request, frozenset())
    if refusal is not None:
        return refusal
    profile_home = str(get_hermes_home())
    if not _owner_batch.available(profile_home):
        return _authority_unavailable()
    try:
        with _store_context(profile_home) as (_modules, store):
            rows = store.list_all_open()
    except _Busy:
        return _busy()
    sessions = await asyncio.to_thread(_group_open_questions_by_session, rows, profile_home) if rows else []
    return {"ok": True, "total_open": len(rows), "sessions": sessions}


@router.post("/questions/list")
async def list_questions(request: Request):
    body, refusal = await _body(request, frozenset({"session_id"}))
    if refusal is not None:
        return refusal
    session_id = body.get("session_id")
    if not isinstance(session_id, str) or not session_id.strip():
        return _refuse(400, "invalid_session")
    profile_home = str(get_hermes_home())
    if not _has_authority(session_id, profile_home):
        return _authority_unavailable()
    try:
        with _store_context(profile_home) as (modules, store):
            questions = store.list_open(session_id)
            in_flight = _in_flight(modules["store"], store, session_id)
    except _Busy:
        return _busy()
    return {"ok": True, "session_id": session_id, "questions": questions, "in_flight": in_flight}


@router.post("/questions/{question_id}/get")
async def get_question(question_id: str, request: Request):
    body, refusal = await _body(request, frozenset({"session_id"}))
    if refusal is not None:
        return refusal
    asserted, refusal = _session_assertion(body)
    if refusal is not None:
        return refusal
    profile_home = str(get_hermes_home())
    if not _owner_batch.available(profile_home):
        return _authority_unavailable()
    try:
        with _store_context(profile_home) as (_modules, store):
            row, refusal = _stored_question(store, question_id, asserted)
            if refusal is not None:
                return refusal
    except _Busy:
        return _busy()
    if not _has_authority(row["session_id"], profile_home):
        return _authority_unavailable()
    return {"ok": True, "question": row}


@router.put("/questions/{question_id}/draft")
async def save_draft(question_id: str, request: Request):
    body, refusal = await _body(request, frozenset({"draft", "session_id"}))
    if refusal is not None:
        return refusal
    if "draft" not in body:
        return _refuse(400, "invalid_draft")
    draft = body["draft"]
    if draft is not None and not isinstance(draft, str):
        return _refuse(400, "invalid_draft")
    asserted, refusal = _session_assertion(body)
    if refusal is not None:
        return refusal
    profile_home = str(get_hermes_home())
    if not _owner_batch.available(profile_home):
        return _authority_unavailable()
    try:
        with _store_context(profile_home) as (_modules, store):
            row, refusal = _stored_question(store, question_id, asserted)
            if refusal is not None:
                return refusal
            if not _has_authority(row["session_id"], profile_home):
                return _authority_unavailable()
            if row["secret_kind"]:
                return _refuse(409, "secret_question")
            if row["state"] != "open":
                return _refuse(409, "not_open")
            saved = store.save_draft(question_id, draft)
            if saved is None:
                return _refuse(409, "not_open")
    except _Busy:
        return _busy()
    emit_plugin_session_event(PLUGIN_ID, row["session_id"], "questions.draft_updated", {
        "session_id": row["session_id"],
        "question_id": question_id,
        "has_draft": bool(saved.get("draft")),
    })
    return {"ok": True, "question": saved}


@router.post("/questions/{question_id}/secret-facts")
async def secret_facts(question_id: str, request: Request):
    body, refusal = await _body(request, frozenset({"session_id"}))
    if refusal is not None:
        return refusal
    asserted, refusal = _session_assertion(body)
    if refusal is not None:
        return refusal
    profile_home = str(get_hermes_home())
    if not _owner_batch.available(profile_home):
        return _authority_unavailable()
    try:
        with _store_context(profile_home) as (_modules, store):
            row, refusal = _stored_question(store, question_id, asserted)
            if refusal is not None:
                return refusal
            if not _has_authority(row["session_id"], profile_home):
                return _authority_unavailable()
            if not row["secret_kind"]:
                return _refuse(409, "not_secret")
            if row["state"] != "open":
                return _refuse(409, "not_open")
    except _Busy:
        return _busy()
    return {
        "ok": True,
        "question_id": row["id"],
        "session_id": row["session_id"],
        "secret_kind": row["secret_kind"],
        "secret_facts": row.get("secret_facts") or {},
        "safe_receipt": row.get("safe_receipt"),
    }


@router.post("/questions/{question_id}/secret-receipt")
async def stage_secret_receipt(question_id: str, request: Request):
    body, refusal = await _body(request, frozenset({"receipt", "session_id"}))
    if refusal is not None:
        return refusal
    receipt = body.get("receipt")
    if not isinstance(receipt, dict):
        return _refuse(400, "invalid_receipt")
    if set(receipt) & _SECRET_FIELDS:
        return _refuse(400, "secret_field_refused")
    asserted, refusal = _session_assertion(body)
    if refusal is not None:
        return refusal
    profile_home = str(get_hermes_home())
    if not _owner_batch.available(profile_home):
        return _authority_unavailable()
    try:
        with _store_context(profile_home) as (_modules, store):
            row, refusal = _stored_question(store, question_id, asserted)
            if refusal is not None:
                return refusal
            if not _has_authority(row["session_id"], profile_home):
                return _authority_unavailable()
            if not row["secret_kind"]:
                return _refuse(409, "not_secret")
            if row["state"] != "open":
                return _refuse(409, "not_open")
            refusal_error = _receipt_refusal(row, receipt)
            if refusal_error is not None:
                return _refuse(400, refusal_error)
            try:
                staged = store.stage_receipt(question_id, receipt)
            except ValueError:
                return _refuse(400, "invalid_receipt")
            if staged is None:
                return _refuse(409, "not_open")
    except _Busy:
        return _busy()
    emit_plugin_session_event(PLUGIN_ID, row["session_id"], "questions.receipt_staged", {
        "session_id": row["session_id"],
        "question_id": question_id,
        "secret_kind": row["secret_kind"],
        "has_receipt": True,
    })
    return {"ok": True, "question": staged}


@router.post("/batches/submit")
async def submit_batch(request: Request):
    body, refusal = await _body(
        request, frozenset({"press_id", "question_ids", "answers", "session_id"}))
    if refusal is not None:
        return refusal
    press_id = body.get("press_id")
    if not isinstance(press_id, str) or not press_id.strip():
        return _refuse(400, "invalid_press")
    question_ids = body.get("question_ids")
    if not isinstance(question_ids, list) or not question_ids or \
            not all(isinstance(item, str) and item for item in question_ids):
        return _refuse(400, "invalid_payload")
    answers = body.get("answers", {})
    if not isinstance(answers, dict) or \
            not all(isinstance(key, str) and isinstance(value, str) for key, value in answers.items()):
        return _refuse(400, "invalid_payload")
    if set(answers) & _SECRET_FIELDS:
        return _refuse(400, "secret_field_refused")
    if set(answers) - set(question_ids):
        return _refuse(400, "invalid_payload")
    asserted, refusal = _session_assertion(body)
    if refusal is not None:
        return refusal
    profile_home = str(get_hermes_home())
    if not _owner_batch.available(profile_home):
        return _authority_unavailable()
    try:
        with _store_context(profile_home) as (modules, store):
            sessions: set[str] = set()
            for question_id in question_ids:
                row = store.get(question_id)
                if row is None:
                    return _refuse(404, "not_found")
                sessions.add(row["session_id"])
            if len(sessions) != 1:
                return _refuse(403, "mixed_session")
            session_id = sessions.pop()
            if asserted is not None and asserted != session_id:
                return _refuse(403, "cross_session")
            if not _has_authority(session_id, profile_home):
                return _authority_unavailable()
            result = modules["admission"].submit_batch(
                store, session_id, press_id,
                {"question_ids": list(question_ids), "answers": dict(answers)})
    except _Busy:
        return _busy()
    if result.get("error") == "store_busy":
        return _busy()
    if result.get("ok") and result.get("created"):
        batch = result["batch"]
        emit_plugin_session_event(PLUGIN_ID, session_id, "questions.batch_submitted", {
            "session_id": session_id,
            "batch_id": batch["id"],
            "state": batch["state"],
            "question_ids": list(batch["question_ids"]),
        })
        _broadcast_counts_changed(session_id)
    return JSONResponse(status_code=_submit_status(result), content=result)


@router.post("/questions/{question_id}/withdraw")
async def withdraw_question(question_id: str, request: Request):
    body, refusal = await _body(request, frozenset({"session_id"}))
    if refusal is not None:
        return refusal
    asserted, refusal = _session_assertion(body)
    if refusal is not None:
        return refusal
    profile_home = str(get_hermes_home())
    if not _owner_batch.available(profile_home):
        return _authority_unavailable()
    try:
        with _store_context(profile_home) as (_modules, store):
            row, refusal = _stored_question(store, question_id, asserted)
            if refusal is not None:
                return refusal
            session_id = row["session_id"]
            if not _has_authority(session_id, profile_home):
                return _authority_unavailable()
            if row["state"] != "open":
                return _refuse(409, "not_open")
            row, changed = store.settle_open(session_id, question_id, "withdrawn", "pane")
    except _Busy:
        return _busy()
    if row is None:
        return _refuse(404, "not_found")
    if not changed:
        return _refuse(409, "not_open")
    emit_plugin_session_event(PLUGIN_ID, session_id, "questions.withdrawn", {
        "session_id": session_id,
        "question_id": row["id"],
        "state": row["state"],
        "settlement_source": row.get("settlement_source"),
        "changed": changed,
    })
    _broadcast_counts_changed(session_id)
    return {"ok": True, "changed": changed, "question": row}
