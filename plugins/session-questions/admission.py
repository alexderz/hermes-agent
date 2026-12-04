"""Owner-batch submit transaction and delivery walk for the session-questions plugin.

One press is one store transaction and one native admission. ``submit_batch`` validates the frozen
payload, then either moves the whole open subset to ``submitted`` and records the batch (the seam
is called later by the walk), or records only a refusal on that press id and leaves every question
open with its draft and staged receipt. A refusal never calls the admission seam.

The walk runs at plugin load, after every commit, and whenever the authority reports a queue slot
freed. It retries each in-flight batch under the same principal, session, and batch id, and reads
the native ``(status, outcome)`` pair rather than the last status it remembered.

No secret value enters this module: a secret question is sent only when its staged safe receipt's
NAME or path matches its public facts. The load walk re-registers env names from staged receipts
through ``register_env_passthrough`` and never registers a file secret.
"""

from __future__ import annotations

import hashlib
import json
import logging
import threading
from collections.abc import Mapping, Sequence
from typing import Any

from .store import (
    IN_FLIGHT_BATCH_STATES,
    SessionQuestionStore,
    StoreBusy,
    StoreConflict,
    StoreRefused,
)

LOGGER = logging.getLogger(__name__)

# The ledger outcome a queued admission reads while its text is transferred to the running claim.
STEERING = "steering"

# Press ids whose handler is inside this process right now. The set dies with the process; a busy
# retry of one of these is ``not_yet_knowable``, never a stored refusal.
_IN_FLIGHT: dict[str, int] = {}
_IN_FLIGHT_LOCK = threading.Lock()

_PAYLOAD_KEYS = frozenset({"question_ids", "answers"})
_RETRYABLE_ADMISSION_REFUSALS = frozenset({
    "queue_full", "runtime_draining", "profile_mismatch", "not_found", "no_authority",
})
_RECEIPT_FIELD = {"secret_env": "name", "secret_file": "path"}


class PayloadRefused(ValueError):
    """The press payload cannot be a batch: a missing answer, a raw secret, or an extra field."""


def _canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _digest(question_ids: Sequence[str], answers: Mapping[str, str]) -> str:
    body = {"question_ids": list(question_ids), "answers": dict(answers)}
    return hashlib.sha256(_canonical(body).encode("utf-8")).hexdigest()


def _clean_payload(payload: Any) -> tuple[list[str], dict[str, str], str]:
    if not isinstance(payload, Mapping):
        raise PayloadRefused("the press payload must be an object")
    extra = set(payload) - _PAYLOAD_KEYS
    if extra:
        raise PayloadRefused("the press payload carries an unsupported field")
    raw_ids = payload.get("question_ids")
    if not isinstance(raw_ids, (list, tuple)) or not raw_ids:
        raise PayloadRefused("the press payload needs at least one question id")
    question_ids: list[str] = []
    for question_id in raw_ids:
        if not isinstance(question_id, str) or not question_id:
            raise PayloadRefused("question ids must be non-empty strings")
        if question_id not in question_ids:
            question_ids.append(question_id)
    raw_answers = payload.get("answers", {})
    if not isinstance(raw_answers, Mapping):
        raise PayloadRefused("answers must be an object keyed by question id")
    answers: dict[str, str] = {}
    for question_id, answer in raw_answers.items():
        if not isinstance(question_id, str) or not isinstance(answer, str):
            raise PayloadRefused("each answer is text keyed by question id")
        if question_id not in question_ids:
            raise PayloadRefused("an answer names a question outside the press")
        answers[question_id] = answer
    return question_ids, answers, _digest(question_ids, answers)


def _refusal(kind: str, error: str, **extra: Any) -> dict[str, Any]:
    return {"ok": False, "kind": kind, "error": error, **extra}


def _receipt_matches(row: Mapping[str, Any]) -> bool:
    receipt = row.get("safe_receipt") or {}
    facts = row.get("secret_facts") or {}
    field = _RECEIPT_FIELD.get(row.get("secret_kind") or "", "")
    return bool(field) and bool(receipt.get(field)) and receipt.get(field) == facts.get(field)


def _answer_for(row: Mapping[str, Any], answers: Mapping[str, str]) -> str | None:
    if row.get("secret_kind"):
        return None
    answer = answers.get(row["id"])
    return answer if isinstance(answer, str) and answer.strip() else None


def _secret_line(row: Mapping[str, Any]) -> str:
    receipt = row.get("safe_receipt") or {}
    if row.get("secret_kind") == "secret_env":
        return f"- {row['id']} {row['question']}: {receipt.get('name')} stored"
    owner_group = ":".join(part for part in (receipt.get("owner"), receipt.get("group")) if part)
    suffix = ", ".join(part for part in (receipt.get("mode"), owner_group) if part)
    detail = f"saved to {receipt.get('path')}" + (f" ({suffix})" if suffix else "")
    return f"- {row['id']} {row['question']}: {detail}"


def frozen_text(rows: Sequence[Mapping[str, Any]], answers: Mapping[str, str]) -> str:
    """The one owner input for a committed subset, in press order."""
    lines = [f"Session questions ({len(rows)} answered):"]
    for row in rows:
        if row.get("secret_kind"):
            lines.append(_secret_line(row))
        else:
            lines.append(f"- {row['id']} {row['question']}: {answers[row['id']].strip()}")
    return "\n".join(lines)


def _validate_rows(store: SessionQuestionStore, session_id: str, question_ids: Sequence[str],
                   answers: Mapping[str, str]) -> tuple[list[dict[str, Any]], list[str]]:
    """Return ``(rows, unready)``; settled rows are refused separately before this runs."""
    rows: list[dict[str, Any]] = []
    unready: list[str] = []
    for question_id in question_ids:
        row = store.get(question_id)
        if row is None or row["session_id"] != session_id or row["state"] != "open":
            unready.append(question_id)
            continue
        if row.get("secret_kind"):
            if question_id in answers or not _receipt_matches(row):
                unready.append(question_id)
                continue
        elif _answer_for(row, answers) is None:
            unready.append(question_id)
            continue
        rows.append(row)
    return rows, unready


def _busy_refusal(concurrent: bool) -> dict[str, Any]:
    """A busy store is never a batch: no refusal row is written, and the press stays retryable."""
    if concurrent:
        return _refusal("pending", "not_yet_knowable")
    return _refusal("refused", "store_busy", reason="store_busy")


def _record_refusal(store: SessionQuestionStore, press_id: str, session_id: str,
                    question_ids: Sequence[str], digest: str, reason: str,
                    *, concurrent: bool, settled: Sequence[str] = ()) -> dict[str, Any]:
    if concurrent:
        return _refusal("pending", "not_yet_knowable")
    try:
        batch = store.record_refusal(press_id, session_id, question_ids, digest, reason)
    except StoreBusy:
        return _refusal("refused", "store_busy", reason=reason)
    except StoreConflict:
        return _refusal("conflict", "admission_conflict")
    return _refusal("refused", "nothing_sent", reason=reason, batch=batch,
                   settled_question_ids=list(settled))


def _mark_press(press_id: str) -> bool:
    """Enter the handler set; ``True`` when another handler for this id was already inside."""
    with _IN_FLIGHT_LOCK:
        concurrent = _IN_FLIGHT.get(press_id, 0) > 0
        _IN_FLIGHT[press_id] = _IN_FLIGHT.get(press_id, 0) + 1
    return concurrent


def _leave_press(press_id: str) -> None:
    with _IN_FLIGHT_LOCK:
        remaining = _IN_FLIGHT.get(press_id, 0) - 1
        if remaining > 0:
            _IN_FLIGHT[press_id] = remaining
        else:
            _IN_FLIGHT.pop(press_id, None)


def in_flight_press(press_id: str) -> bool:
    """Whether this process still has a handler inside *press_id*."""
    with _IN_FLIGHT_LOCK:
        return _IN_FLIGHT.get(press_id, 0) > 0


def submit_batch(store: SessionQuestionStore, session_id: str, press_id: str,
                 payload: Any) -> dict[str, Any]:
    """One press: one store transaction, then a batch the delivery walk admits. Never calls the seam."""
    if not isinstance(press_id, str) or not press_id.strip():
        return _refusal("refused", "invalid_press")
    if not isinstance(session_id, str) or not session_id.strip():
        return _refusal("refused", "invalid_session")
    try:
        question_ids, answers, digest = _clean_payload(payload)
    except PayloadRefused as exc:
        return _refusal("refused", "invalid_payload", reason=str(exc))
    concurrent = _mark_press(press_id)
    try:
        return _submit(store, session_id, press_id, question_ids, answers, digest, concurrent)
    finally:
        _leave_press(press_id)


def _submit(store: SessionQuestionStore, session_id: str, press_id: str,
            question_ids: list[str], answers: dict[str, str], digest: str,
            concurrent: bool) -> dict[str, Any]:
    try:
        existing = store.get_batch(press_id)
    except StoreBusy:
        return _busy_refusal(concurrent)
    if existing is not None:
        if existing["payload_digest"] != digest:
            return _refusal("conflict", "admission_conflict")
        if existing["state"] == "cancelled":
            # The press id was retired with its cancelled batch: a later submit is a new press.
            return _refusal("conflict", "admission_conflict")
        if existing["state"] == "refused":
            return _refusal("refused", "nothing_sent", reason=existing.get("refusal") or "",
                            batch=existing)
        return {"ok": True, "created": False, "batch": existing}

    try:
        rows, unready = _validate_rows(store, session_id, question_ids, answers)
        settled = [question_id for question_id in unready
                   if (row := store.get(question_id)) is not None and row["state"] != "open"]
    except StoreBusy:
        return _busy_refusal(concurrent)
    if unready:
        return _record_refusal(store, press_id, session_id, question_ids, digest,
                               "questions_not_open" if settled else "answers_missing",
                               concurrent=concurrent, settled=settled)
    text = frozen_text(rows, answers)
    try:
        batch, created = store.commit_batch(press_id, session_id, question_ids, text, digest)
    except StoreConflict:
        return _refusal("conflict", "admission_conflict")
    except StoreRefused as exc:
        return _record_refusal(store, press_id, session_id, question_ids, digest,
                               "questions_not_open", concurrent=concurrent,
                               settled=list(exc.question_ids))
    except StoreBusy:
        return _busy_refusal(concurrent)
    if created:
        _schedule_committed(store, session_id)
    return {"ok": True, "created": created, "batch": batch}


def _schedule_committed(store: SessionQuestionStore, session_id: str) -> bool:
    """After a commit: run the walk for that session. A no-op with no installed context or loop."""
    entry = installed_context(store)
    if entry is None:
        return False
    return _schedule(entry[0], store, session_id, entry[1])


# ── delivery walk ───────────────────────────────────────────────────────────


def _in_flight_batches(store: SessionQuestionStore,
                       session_id: str | None) -> list[dict[str, Any]]:
    states = tuple(sorted(IN_FLIGHT_BATCH_STATES))
    if session_id is not None:
        return store.list_batches(session_id, states=states)
    placeholders = ",".join("?" * len(states))
    with store._read() as db:
        rows = db.execute(
            f"SELECT * FROM batches WHERE state IN ({placeholders}) ORDER BY created, id",
            states).fetchall()
    return [store._decode_batch(row) for row in rows]


def _staged_env_names(store: SessionQuestionStore) -> list[str]:
    with store._read() as db:
        rows = db.execute(
            "SELECT * FROM questions WHERE secret_kind='secret_env' AND safe_receipt IS NOT NULL"
        ).fetchall()
    names: list[str] = []
    for row in rows:
        data = store._decode_question(row)
        receipt = data.get("safe_receipt") or {}
        facts = data.get("secret_facts") or {}
        name = receipt.get("name")
        if name and name == facts.get("name") and name not in names:
            names.append(name)
    return names


def register_staged_env_names(store: SessionQuestionStore) -> list[str]:
    """Re-register env NAMEs from staged receipts; never a file secret and never a value."""
    from terminal_backends.env_passthrough import register_env_passthrough
    return register_env_passthrough(_staged_env_names(store))


def _broadcast_counts_changed(session_id: str) -> None:
    try:
        from hermes_cli.plugin_events import broadcast_plugin_event
        broadcast_plugin_event("session-questions", "questions.open_counts_changed", {"session_id": session_id})
    except Exception:
        LOGGER.debug("session-questions open_counts_changed broadcast skipped", exc_info=True)


def _apply_native(store: SessionQuestionStore, batch: Mapping[str, Any],
                  info: Mapping[str, Any]) -> dict[str, Any]:
    batch_id = batch["id"]
    status = str(info.get("status") or "")
    outcome = str(info.get("outcome") or "")
    if not status:
        return dict(batch)
    owner_epoch, current_epoch = info.get("owner_epoch"), info.get("current_epoch")
    if status == "started" and owner_epoch is not None and current_epoch is not None \
            and owner_epoch != current_epoch:
        return store.update_batch(batch_id, state="unknown", native_status="unknown",
                                  native_outcome="")
    if status == "queued":
        return store.update_batch(batch_id, state="accepted", native_status="queued",
                                  native_outcome="")
    if status == "started":
        return store.update_batch(batch_id, state="accepted", native_status="started",
                                  native_outcome=outcome)
    if status == "unknown":
        return store.update_batch(batch_id, state="unknown", native_status="unknown",
                                  native_outcome="")
    if status == "terminal":
        if outcome == "cancelled":
            reopened = store.cancel_batch_and_reopen(batch_id, admission_id=info.get("admission_id"))
            if reopened is not None:
                _broadcast_counts_changed(str(batch["session_id"]))
                return reopened
            return dict(batch)
        if outcome == STEERING:
            # A transfer to the running claim: it reads as that execution until it settles, so the
            # batch stays in flight (never Sent, never stopped) and a later outcome still applies.
            state = "accepted"
        else:
            state = "delivered" if outcome in ("completed", "steered") else "stopped"
        fields = {"state": state, "native_status": "terminal", "native_outcome": outcome}
        if info.get("admission_id"):
            fields["admission_id"] = str(info["admission_id"])
        return store.update_batch(batch_id, **fields)
    return dict(batch)


def _apply_store(store: SessionQuestionStore, batch: Mapping[str, Any],
                 info: Mapping[str, Any]) -> dict[str, Any]:
    """``_apply_native`` with a busy store logged instead of raised into the notify task."""
    try:
        return _apply_native(store, batch, info)
    except StoreBusy:
        LOGGER.warning("Owner batch %s state write deferred: the store is busy", batch["id"])
        return dict(batch)


def _receipt_info(receipt: Mapping[str, Any]) -> dict[str, Any]:
    """A just-admitted receipt as the native-state shape, owned by this authority epoch."""
    epoch = receipt.get("authority_epoch")
    return {
        "admission_id": receipt.get("admission_id"),
        "status": receipt.get("status"),
        "outcome": receipt.get("outcome"),
        "owner_epoch": epoch,
        "current_epoch": epoch,
    }


async def _walk_batch(ctx: Any, store: SessionQuestionStore,
                      batch: Mapping[str, Any]) -> dict[str, Any]:
    session_id, batch_id = batch["session_id"], batch["id"]
    info = ctx.owner_batch_status(session_id, batch_id)
    if not info:
        if batch["state"] != "committed":
            return dict(batch)
        result = await ctx.admit_owner_batch(session_id, batch_id, batch["frozen_text"])
        if not result.get("ok"):
            reason = str(result.get("reason") or result.get("error") or "")
            if reason in _RETRYABLE_ADMISSION_REFUSALS:
                return store.update_batch(batch_id, native_status=reason)
            LOGGER.warning("Owner batch %s admission refused: %s", batch_id, reason)
            return dict(batch)
        receipt = result.get("receipt") or {}
        info = (_receipt_info(receipt) if receipt
                else ctx.owner_batch_status(session_id, batch_id))
    if not info:
        return dict(batch)
    return _apply_store(store, batch, info)


async def run_delivery_walk(ctx: Any, store: SessionQuestionStore, *,
                            session_id: str | None = None, load: bool = False) -> list[dict[str, Any]]:
    """Retry and reconcile every in-flight batch; on load, also re-register staged env NAMEs."""
    if load:
        try:
            register_staged_env_names(store)
        except StoreBusy:
            LOGGER.warning("Owner batch load walk deferred staged env names: the store is busy")
    try:
        batches = _in_flight_batches(store, session_id)
    except StoreBusy:
        LOGGER.warning("Owner batch walk deferred: the store is busy")
        return []
    results = []
    for batch in batches:
        try:
            results.append(await _walk_batch(ctx, store, batch))
        except StoreBusy:
            LOGGER.warning("Owner batch %s walk deferred: the store is busy", batch["id"])
            results.append(dict(batch))
    return results


async def resolve_unknown_batch(ctx: Any, store: SessionQuestionStore, session_id: str,
                                batch_id: str) -> dict[str, Any]:
    """Acknowledge an unknown batch through the native verb, then clear the plugin state."""
    result = await ctx.resolve_owner_batch_unknown(session_id, batch_id)
    if not result.get("ok"):
        return result
    batch = store.get_batch(batch_id)
    if batch is None:
        return _refusal("refused", "not_found")
    info = ctx.owner_batch_status(session_id, batch_id) or result.get("receipt") or {}
    return {"ok": True, "batch": _apply_store(store, batch, info)}


# ── plugin wiring ───────────────────────────────────────────────────────────


def _schedule(ctx: Any, store: SessionQuestionStore, session_id: str | None,
              profile_home: str, *, load: bool = False) -> bool:
    from gateway.session_owner_batch import schedule_on_gateway_loop
    coro = run_delivery_walk(ctx, store, session_id=session_id, load=load)
    return schedule_on_gateway_loop(coro, profile_home=profile_home)


# profile home key -> (ctx, profile_home) for every profile this process has installed the plugin on.
_INSTALLED: dict[str, tuple[Any, str]] = {}


def _key(home: Any) -> str:
    from hermes_constants import hermes_home_key
    return hermes_home_key(home)


def installed_context(store: SessionQuestionStore) -> tuple[Any, str] | None:
    """The ``(ctx, profile_home)`` a store's profile was installed with, or ``None``."""
    return _INSTALLED.get(_key(store.home))


def _attach(ctx: Any, profile_home: str, authority: Any) -> None:
    """Bind one ready authority to this profile's store: notify, load walk, staged env NAMEs.

    Idempotent per authority instance and ctx, on the authority itself (a dict on its instance
    keyed by profile home): the same ctx attaches once, while a reload's new ctx binds again."""
    attached = getattr(authority, "owner_batch_attached", None)
    if not isinstance(attached, dict):
        attached = {}
        authority.owner_batch_attached = attached
    key = _key(profile_home)
    if attached.get(key) is ctx:
        return
    attached[key] = ctx
    _INSTALLED[key] = (ctx, profile_home)
    # One store per profile for this process: a commit schedules through the same capacity notify
    # its walk uses, and an older store of a previous runtime still finds the batches it wrote.
    store = SessionQuestionStore(home=profile_home)
    try:
        register_staged_env_names(store)
    except StoreBusy:
        LOGGER.warning("Owner batch attach deferred staged env names: the store is busy")

    def notify(session_id: str) -> None:
        entry = _INSTALLED.get(key)
        if entry is not None:
            _schedule(entry[0], store, session_id, profile_home)

    ctx.register_owner_batch_notify(notify)
    _schedule(ctx, store, None, profile_home, load=True)


def install(ctx: Any) -> bool:
    """Wire the profile's load walk and capacity notify.

    Runs inside ``register(ctx)``, before this gateway's authority may exist: it registers the
    profile's attach callback and attaches at once only when the authority is already there (a
    hot-reload or a late load after the gateway published it). Outside a gateway process, or
    before its authority exists, it opens no store and returns ``False``."""
    from hermes_constants import get_hermes_home
    from gateway.session_owner_batch import authority_for, register_authority_ready

    profile_home = (ctx._owner_batch_profile_home()
                    if hasattr(ctx, "_owner_batch_profile_home") else str(get_hermes_home()))

    attached_authorities: list[Any] = []

    def attach(authority: Any) -> None:
        if not any(known is authority for known in attached_authorities):
            attached_authorities.append(authority)
        _attach(ctx, profile_home, authority)

    release_ready = register_authority_ready(profile_home, ctx, attach)

    def cleanup() -> None:
        release_ready()
        key = _key(profile_home)
        entry = _INSTALLED.get(key)
        if entry is not None and entry[0] is ctx:
            del _INSTALLED[key]
        for authority in attached_authorities:
            attached = getattr(authority, "owner_batch_attached", None)
            if isinstance(attached, dict) and attached.get(key) is ctx:
                del attached[key]

    if hasattr(ctx, "on_unload"):
        ctx.on_unload(cleanup)

    authority = authority_for(None, profile_home)
    if authority is None:
        return False
    attach(authority)
    return True


__all__ = [
    "PayloadRefused",
    "frozen_text",
    "in_flight_press",
    "install",
    "register_staged_env_names",
    "resolve_unknown_batch",
    "run_delivery_walk",
    "submit_batch",
]
