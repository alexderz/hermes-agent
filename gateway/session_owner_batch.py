"""Owner-batch admission seam: the one door a plugin uses to queue an owner question batch.

A committed question subset becomes exactly one admission on the session's own model. The seam
admits as :func:`gateway.owner_identity.host_owner_subject` with ``session:submit`` only, binds
``SessionRef(profile, session_id)``, and freezes ``intent='queue'`` and ``display_kind='hidden'``.
It never accepts a caller-chosen principal, ``title_preview``, ``model_override``,
``clarify_batch``, or attachments, and it never opts into a restart's ``queue_while_restarting``
path: a machine caller refused by ``runtime_draining`` retries its own stable request id.

The same module is the plugin's read and acknowledgement door. ``admission_record`` returns the
native ``(status, outcome)`` pair without minting a second admit, and ``resolve_unknown_batch``
clears an operator-acknowledged unknown row through the existing authority verb.
"""

from __future__ import annotations

import asyncio
import sys
import threading
from typing import Any, Callable

from gateway.owner_identity import host_owner_subject
from gateway.session_contract import SessionActor, SessionRef, Submission
from persistence.core.errors import AuthorityRefusal

SUBMIT_CAPABILITY = "session:submit"
_CONTROL_CAPABILITIES = frozenset({"session:submit", "session:control"})
_TRANSPORT = "plugin-owner-batch"
NO_AUTHORITY = "no_authority"


def gateway_runner() -> Any:
    """The live gateway runner in this process, or ``None`` outside a gateway.

    Read from ``sys.modules``, never imported here: a plugin's ``register()`` runs on the
    discovery worker while the launching thread may still be importing ``gateway.run`` (which
    reaches the plugin manager). Importing it from that worker waits on the module lock the
    launching thread holds while it joins the load, so the whole load stalls until the
    per-plugin deadline fails it and the plugin's tools never reach a session. A process that
    has not imported ``gateway.run`` has no runner to answer with anyway."""
    module = sys.modules.get("gateway.run")
    ref = getattr(module, "_gateway_runner_ref", None)
    return ref() if callable(ref) else None


def authority_for(session_id: str | None, profile_home: str | None = None) -> Any:
    """The authority owning *session_id* in *profile_home*, or ``None`` when this process serves
    neither the profile nor the live session. A caller that knows its profile passes that home; an
    unscoped lookup searches the served authorities' live sessions and never falls back to another
    profile's authority (a secondary profile's idle session is not the launch profile's)."""
    runner = gateway_runner()
    if runner is None:
        return None
    from gateway.session_authorities import all_authorities, authority_for_home
    if profile_home:
        return authority_for_home(runner, profile_home)
    if session_id:
        for authority in all_authorities(runner):
            if session_id in authority.sessions:
                return authority
    return None


def available(profile_home: str | None) -> bool:
    """Whether this process holds an authority for the plugin's profile."""
    return authority_for(None, profile_home) is not None


# Every attach callback per profile home, told when an authority for that home becomes ready. A
# plugin registers at discovery time, before the gateway runner and its authorities exist; each
# authority's own build calls ``notify_authority_ready`` once it is published.
_READY: dict[str, list[tuple[Any, Any]]] = {}
_READY_LOCK = threading.Lock()


def register_authority_ready(profile_home: str, owner: Any, callback: Any) -> Callable[[], None]:
    """Register *callback* (called with the authority) for *profile_home* under its plugin *owner*,
    replacing that owner's prior callback. Returns an idempotent release that drops this exact
    registration, so a plugin unload leaves no stale attach behind."""
    from hermes_constants import hermes_home_key
    key = hermes_home_key(profile_home)
    with _READY_LOCK:
        entries = [entry for entry in _READY.get(key, ()) if entry[0] is not owner]
        entries.append((owner, callback))
        _READY[key] = entries

    def release() -> None:
        with _READY_LOCK:
            entries = [entry for entry in _READY.get(key, ())
                       if not (entry[0] is owner and entry[1] is callback)]
            if entries:
                _READY[key] = entries
            else:
                _READY.pop(key, None)

    return release


def notify_authority_ready(authority: Any) -> int:
    """The authority for its home is published: tell every registered plugin. Never raises."""
    from hermes_constants import hermes_home_key
    with _READY_LOCK:
        callbacks = [callback for _, callback in _READY.get(hermes_home_key(authority.profile_id), ())]
    for callback in callbacks:
        try:
            callback(authority)
        except Exception:
            import logging
            logging.getLogger(__name__).exception(
                'Owner-batch plugin attach for %s failed', authority.profile_id)
    return len(callbacks)


def _actor(authority: Any, capabilities: frozenset[str]) -> SessionActor:
    return SessionActor(host_owner_subject(), authority.profile_id, capabilities, _TRANSPORT)


def _receipt_dict(receipt: Any) -> dict[str, Any]:
    return {
        "admission_id": receipt.admission_id,
        "status": receipt.status,
        "outcome": receipt.outcome,
        "authority_epoch": receipt.authority_epoch,
        "execution_generation": receipt.execution_generation,
    }


def _row_receipt_dict(row: dict[str, Any], default_epoch: int) -> dict[str, Any]:
    return {
        "admission_id": row["admission_id"],
        "status": row["status"],
        "outcome": row["outcome"],
        "authority_epoch": row.get("owner_epoch") or default_epoch,
        "execution_generation": row.get("generation"),
    }


def _refusal(reason: str, detail: Any = None) -> dict[str, Any]:
    result = {"ok": False, "reason": reason}
    if detail is not None:
        result["detail"] = detail
    return result


async def admit_owner_batch(session_id: str, request_id: str, text: str, *,
                            profile_home: str | None = None) -> dict[str, Any]:
    """Admit one hidden owner input on *session_id*, steering into a running turn when possible."""
    if not isinstance(session_id, str) or not session_id.strip():
        return _refusal("invalid_params", "session_id must be a non-empty string")
    if not isinstance(request_id, str) or not request_id.strip():
        return _refusal("invalid_params", "request_id must be a non-empty string")
    if not isinstance(text, str) or not text.strip():
        return _refusal("invalid_params", "text must be non-empty")
    authority = authority_for(session_id, profile_home)
    if authority is None:
        return _refusal(NO_AUTHORITY)
    ref = SessionRef(authority.profile_id, session_id)
    request = Submission(request_id=request_id, ref=ref,
                         payload={"text": text, "display_kind": "hidden"}, intent="queue")
    try:
        receipt = await authority.submit(_actor(authority, frozenset({SUBMIT_CAPABILITY})), request)
    except AuthorityRefusal as exc:
        return _refusal(exc.reason, exc.detail)
    if receipt.status == "queued":
        from gateway.session_queued_controls import transfer_queued_to_running
        steered = await transfer_queued_to_running(authority, ref, receipt.admission_id, text)
        if steered is not None:
            return {"ok": True, "receipt": _row_receipt_dict(steered, authority.epoch)}
    elif receipt.status == "started":
        from persistence.authority.vocabulary import STEERING
        raw = admission_record(session_id, request_id, profile_home=profile_home)
        if raw is not None and raw.get("outcome") == STEERING:
            return {"ok": True, "receipt": _row_receipt_dict(raw, authority.epoch)}
    return {"ok": True, "receipt": _receipt_dict(receipt)}


def admission_record(session_id: str, request_id: str, *,
                     profile_home: str | None = None) -> dict[str, Any] | None:
    """The native row at this exact durable identity, as ``(status, outcome)`` and its epoch."""
    authority = authority_for(session_id, profile_home)
    if authority is None:
        return None
    from gateway.session_authority import admission_row
    from gateway.session_persistence import authority_persistence
    record = authority_persistence(authority).admissions.find(
        principal_id=host_owner_subject(), session_id=session_id, request_id=request_id)
    if record is None:
        return None
    row = admission_row(record)
    return {
        "admission_id": row["admission_id"],
        "status": row["status"],
        "outcome": row["outcome"],
        "owner_epoch": row.get("owner_epoch"),
        "current_epoch": authority.epoch,
        "generation": row.get("generation"),
    }


async def resolve_unknown_batch(session_id: str, request_id: str, *,
                                profile_home: str | None = None) -> dict[str, Any]:
    """Acknowledge an ``unknown`` row through the authority's existing operator verb.

    The row settles terminal (interrupted) without a second admit; the plugin keeps its
    questions ``submitted`` and only clears the ``unknown`` line.
    """
    authority = authority_for(session_id, profile_home)
    if authority is None:
        return _refusal(NO_AUTHORITY)
    record = admission_record(session_id, request_id, profile_home=profile_home)
    if record is None:
        return _refusal("not_found")
    if record["status"] != "unknown":
        return _refusal("not_unknown")
    ref = SessionRef(authority.profile_id, session_id)
    try:
        receipt = await authority.resolve_unknown(
            _actor(authority, _CONTROL_CAPABILITIES), ref, record["admission_id"], record["generation"])
    except AuthorityRefusal as exc:
        return _refusal(exc.reason, exc.detail)
    return {"ok": True, "receipt": _receipt_dict(receipt)}


# Tasks created on this loop from its own thread, held until done so the loop cannot drop them.
_SCHEDULED: set[asyncio.Task[Any]] = set()


def register_capacity_notify(callback: Any, *, profile_home: str | None = None) -> Any:
    """Register the one in-process notify ``SessionAuthority`` calls when a queued admission
    leaves the queue. Returns a release callable, or ``None`` outside a gateway process."""
    authority = authority_for(None, profile_home)
    if authority is None:
        return None
    return authority.register_capacity_notify(callback)


def schedule_on_gateway_loop(coro: Any, *, profile_home: str | None = None) -> bool:
    """Schedule *coro* on the profile's gateway loop from any thread; ``False`` when no loop is
    running (the coroutine is closed). Notify runs on the loop and schedules a task directly; the
    plugin load walk reads the same authority from the loader's worker thread."""
    authority = authority_for(None, profile_home)
    loop = getattr(authority, "loop", None)
    if loop is None or not loop.is_running():
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            coro.close()
            return False
    try:
        running = asyncio.get_running_loop()
    except RuntimeError:
        running = None
    if running is loop:
        task = loop.create_task(coro)
        _SCHEDULED.add(task)
        task.add_done_callback(_SCHEDULED.discard)
    else:
        asyncio.run_coroutine_threadsafe(coro, loop)
    return True


__all__ = [
    "NO_AUTHORITY",
    "SUBMIT_CAPABILITY",
    "admission_record",
    "admit_owner_batch",
    "authority_for",
    "available",
    "gateway_runner",
    "notify_authority_ready",
    "register_authority_ready",
    "register_capacity_notify",
    "resolve_unknown_batch",
    "schedule_on_gateway_loop",
]
