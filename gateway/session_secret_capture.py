"""Out-of-turn protected secret capture for a session question (viewer-socket method ``secret.capture``).

One call captures one secret question: the authenticated socket names the session and question, the
plugin's in-process capture confirmer answers with that open question's public facts (never the
value), and the value is saved only by native protected storage — ``save_env_value_secure`` for a
``secret_env`` question (then the NAME joins the passthrough allowlist) or ``secret_file_answer`` for
a ``secret_file`` question. ``plan_secret_file`` is re-run at capture time, so its facts are the only
file metadata returned and an existing destination is refused without reading or overwriting it.

The method returns only the safe receipt. It records native capture provenance tying
``(profile, session, question)`` and the receipt's NAME/path to that save, so the plugin's resolve
branch can confirm a protected capture later without any value. Native clarify's in-turn save
functions also record provenance (without a question id); a confirm consumes one such entry for one
question, so a shared NAME never resolves every open secret question that mentions it.

The value arrives only in the viewer's request frame. It is never logged, returned, written to the
plugin store, or included in an error.
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import threading
from collections import OrderedDict
from collections.abc import Callable, Mapping
from typing import Any

from hermes_constants import get_hermes_home, hermes_home_key

logger = logging.getLogger(__name__)

METHOD = "secret.capture"
SECRET_KINDS = frozenset({"secret_env", "secret_file"})
_MAX_CAPTURES = 512
_ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
# A safe receipt's whole vocabulary (the plugin store's set); anything else is dropped.
_SAFE_RECEIPT_KEYS = frozenset({
    "kind", "name", "path", "mode", "owner", "group", "status", "warning",
    "stored_as", "saved_to", "bytes", "byte_count",
})

_lock = threading.Lock()
# owner (plugin key) -> (profile home key, confirmer(profile_home, session_id, question_id) -> facts)
_confirmers: dict[str, tuple[str, Callable[..., Mapping | None]]] = {}
# (profile key, session id, question id) -> {secret_kind, identity, receipt}
_exact: OrderedDict[tuple[str, str, str], dict[str, Any]] = OrderedDict()
# (profile key, session id, secret kind, identity) -> {secret_kind, identity, receipt}
_latent: OrderedDict[tuple[str, str, str, str], dict[str, Any]] = OrderedDict()


class _CaptureRefused(Exception):
    def __init__(self, field: str, detail: str):
        self.field = field
        self.detail = detail
        super().__init__(detail)


def register_capture_confirmer(owner: str, confirmer: Callable[..., Mapping | None], *,
                               profile_home=None) -> Callable[[], None]:
    """Register the plugin door seam 3 asks about a session's open secret question; return its release."""
    profile_key = hermes_home_key(profile_home or get_hermes_home())
    with _lock:
        _confirmers[owner] = (profile_key, confirmer)

    def release() -> None:
        with _lock:
            current = _confirmers.get(owner)
            if current is not None and current[1] is confirmer:
                del _confirmers[owner]

    return release


def _safe_receipt(receipt: Any) -> dict[str, Any] | None:
    """The safe subset of *receipt*; ``None`` when it carries no safe fact at all."""
    if not isinstance(receipt, Mapping):
        return None
    clean: dict[str, Any] = {}
    for key in _SAFE_RECEIPT_KEYS & set(receipt):
        value = receipt[key]
        if key in ("bytes", "byte_count"):
            if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
                clean[key] = value
        elif isinstance(value, str):
            clean[key] = value
    return clean or None


def _receipt_identity(secret_kind: str, receipt: Mapping[str, Any]) -> str:
    field = "name" if secret_kind == "secret_env" else "path"
    identity = receipt.get(field) or receipt.get("stored_as" if field == "name" else "saved_to")
    return identity if isinstance(identity, str) else ""


def _facts_identity(secret_kind: str, facts: Mapping[str, Any]) -> str:
    identity = facts.get("name" if secret_kind == "secret_env" else "path")
    return identity if isinstance(identity, str) else ""


def _bound(entries: OrderedDict) -> None:
    while len(entries) > _MAX_CAPTURES:
        entries.popitem(last=False)


def record_native_capture(*, secret_kind: str, receipt: Any, session_id: str = "",
                          question_id: str | None = None, profile_home=None) -> None:
    """Record one completed protected save's provenance: safe facts, never the value.

    With *question_id* the entry answers only that question. Without one (native clarify's in-turn
    save) it is latent: the first matching resolve confirms and binds it to that question only.
    """
    if secret_kind not in SECRET_KINDS or not isinstance(session_id, str) or not session_id:
        return
    clean = _safe_receipt(receipt)
    identity = _receipt_identity(secret_kind, clean or {})
    if clean is None or not identity:
        return
    profile_key = hermes_home_key(profile_home or get_hermes_home())
    entry = {"secret_kind": secret_kind, "identity": identity, "receipt": clean}
    with _lock:
        if question_id:
            _exact[(profile_key, session_id, str(question_id))] = entry
            _exact.move_to_end((profile_key, session_id, str(question_id)))
            _bound(_exact)
        else:
            key = (profile_key, session_id, secret_kind, identity)
            _latent[key] = entry
            _latent.move_to_end(key)
            _bound(_latent)


def _matches(entry: Mapping[str, Any] | None, secret_kind: str, identity: str) -> bool:
    return bool(entry) and entry["secret_kind"] == secret_kind and entry["identity"] == identity


def confirm_native_receipt(*, profile_home, session_id: str, question_id: str, secret_kind: str,
                           secret_facts: Any, staged_receipt: Any = None) -> dict[str, Any] | None:
    """Safe facts when this exact question ties to a protected capture; ``None`` otherwise.

    Evidence, strongest first: a receipt already staged on this question, an exact capture of this
    question, or one unconsumed native clarify save for this session and the same NAME/path.
    """
    if secret_kind not in SECRET_KINDS or not isinstance(session_id, str) or not session_id:
        return None
    facts = secret_facts if isinstance(secret_facts, Mapping) else {}
    identity = _facts_identity(secret_kind, facts)
    if not identity:
        return None
    staged = _safe_receipt(staged_receipt)
    if staged is not None and _receipt_identity(secret_kind, staged) == identity:
        return staged
    profile_key = hermes_home_key(profile_home or get_hermes_home())
    exact_key = (profile_key, session_id, str(question_id))
    with _lock:
        entry = _exact.get(exact_key)
        if _matches(entry, secret_kind, identity):
            return dict(entry["receipt"])
        latent_key = (profile_key, session_id, secret_kind, identity)
        entry = _latent.pop(latent_key, None)
        if _matches(entry, secret_kind, identity):
            _exact[exact_key] = entry
            _exact.move_to_end(exact_key)
            _bound(_exact)
            return dict(entry["receipt"])
    return None


def _ask_confirmers(profile_home: str, session_id: str, question_id: str) -> dict[str, Any] | None:
    """Ask the plugin(s) loaded for this profile whether the session still has that open secret question."""
    profile_key = hermes_home_key(profile_home)
    with _lock:
        confirmers = [callback for scope, callback in _confirmers.values() if scope == profile_key]
    for confirmer in confirmers:
        try:
            facts = confirmer(profile_home, session_id, question_id)
        except Exception:  # health: allow BLE001 -- a broken confirmer is a refusal, never a socket error
            logger.debug("secret capture confirmer failed for session %s", session_id, exc_info=True)
            continue
        if not isinstance(facts, Mapping) or facts.get("secret_kind") not in SECRET_KINDS:
            continue
        details = facts.get("secret_facts")
        if isinstance(details, Mapping):
            return {"secret_kind": facts["secret_kind"], "secret_facts": dict(details)}
    return None


def _file_destination(facts: Mapping[str, Any]) -> dict[str, str]:
    """Re-plan the question's file destination now; only ``plan_secret_file`` facts are used."""
    from agent.secret_file_writer import SecretFileError, plan_secret_file

    path = facts.get("path")
    if not isinstance(path, str) or not path:
        raise _CaptureRefused("path", "the secret question has no planned file path")
    spec: dict[str, str] = {"name": str(facts.get("name") or os.path.basename(path)), "path": path}
    mode = facts.get("mode")
    if mode is not None:
        access = {"0600": "private", "0640": "standard"}.get(str(mode))
        if access is None:
            raise _CaptureRefused("path", "the planned file mode is not one Hermes writes")
        spec["access"] = access
    if facts.get("group"):
        spec["group"] = str(facts["group"])
    try:
        planned = plan_secret_file(spec, base_dir=None)
    except SecretFileError as exc:
        raise _CaptureRefused("path", str(exc)) from None
    for field in ("path", "mode", "owner", "group"):
        expected = facts.get(field)
        if expected is not None and planned.get(field) != expected:
            raise _CaptureRefused("path", f"the planned file {field} changed; ask again")
    return {key: planned[key] for key in ("kind", "path", "mode", "owner", "group")}


def _save(profile_home: str, session_id: str, question_id: str, value: str,
          facts: Mapping[str, Any]) -> dict[str, Any]:
    """Save through the shared ``tools.clarify_secret`` step; return the safe receipt only."""
    from tools.clarify_secret import (
        SecretCaptureRefusal,
        capture_env_secret,
        capture_file_secret,
        profile_secret_scope,
    )

    kind, details = facts["secret_kind"], facts["secret_facts"]
    with profile_secret_scope(profile_home):
        try:
            if kind == "secret_env":
                name = details.get("name")
                if not isinstance(name, str) or not _ENV_NAME.fullmatch(name):
                    raise _CaptureRefused("name", "the secret question has no usable environment variable name")
                return capture_env_secret(name, value, session_id=session_id, question_id=question_id,
                                          profile_home=profile_home)
            destination = _file_destination(details)
            return capture_file_secret(destination, value, session_id=session_id, question_id=question_id,
                                       profile_home=profile_home)
        except SecretCaptureRefusal as exc:
            raise _CaptureRefused("value", str(exc)) from None


def _result(receipt: Mapping[str, Any]) -> dict[str, Any]:
    return {"kind": receipt["kind"], "name": receipt.get("name"), "stored_as": receipt.get("stored_as"),
            "path": receipt.get("path"), "mode": receipt.get("mode"), "owner": receipt.get("owner"),
            "group": receipt.get("group"), "saved_to": receipt.get("saved_to"),
            "bytes": receipt.get("bytes"), "warning": receipt.get("warning")}


async def capture_out_of_turn(connection, ref, params: Mapping[str, Any]) -> dict[str, Any]:
    """The ``secret.capture`` handler: confirm the open question, save, return the safe receipt."""
    from persistence.core.errors import AuthorityRefusal

    if set(params) != {"session_id", "question_id", "value"}:
        raise AuthorityRefusal("invalid_params")
    session_id, question_id, value = params["session_id"], params["question_id"], params["value"]
    if not isinstance(session_id, str) or not session_id or not isinstance(question_id, str) or not question_id:
        raise AuthorityRefusal("invalid_params")
    if not isinstance(value, str):
        raise AuthorityRefusal("invalid_params", field="value")
    if session_id != ref.session_id:
        raise AuthorityRefusal("invalid_params", field="session_id")
    connection.authority.authorize(connection.actor, ref, "session:respond")
    if not value.strip():
        raise AuthorityRefusal("cancelled", field="value")
    facts = await asyncio.to_thread(_ask_confirmers, ref.profile_id, session_id, question_id)
    if facts is None:
        raise AuthorityRefusal("not_found", field="question_id")
    try:
        receipt = await asyncio.to_thread(_save, ref.profile_id, session_id, question_id, value, facts)
    except _CaptureRefused as exc:
        raise AuthorityRefusal("secret_capture_refused", field=exc.field, detail=exc.detail) from None
    return _result(receipt)
