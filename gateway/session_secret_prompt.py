"""The masked skill-secret prompt for a local viewer's turn.

Main's classic CLI registered ``set_secret_capture_callback`` in process: a skill whose
``required_environment_variables`` are missing opened the masked "Skill Setup Required" panel and the
value was saved to the profile ``.env`` (``save_env_value_secure``) without ever reaching the model.
On the session authority the skill runs in the gateway, where a gateway surface only got the
"secret entry is not available" hint. For a local viewer's turn the owner now sends main's ``secret``
server→client request (``tui_gateway/contracts/server_requests.py``: ``SecretRequestParams`` →
``ValueResult``) to the attached viewers, saves a non-empty answer in this profile's ``.env`` here,
and returns main's callback result. The value travels only in the viewer's response frame. A request
whose metadata names a file destination (``clarify(secret_file=...)``) is saved to that file by
``agent/secret_file_writer.py`` instead, never to ``.env``.

A delegated ``secret_capture`` call passes controls in metadata (``timeout_s``, ``cancel_check``,
``commit_lock``, ``require_overwrite_confirm``, ``delegated_file_confinement``). Those controls are
not placed on the wire. After the viewer answers, the write runs under ``commit_lock`` and is
discarded if the call was cancelled, timed out, or the turn is no longer live.
"""
from __future__ import annotations

import contextlib
import logging
import threading

logger = logging.getLogger(__name__)

SECRET_TIMEOUT_S = 120  # main's CLI secret panel deadline (hermes_cli/callbacks.py)

# Local controls. JSON-safe display fields (provenance, destination, confirm flag) stay on the wire.
_LOCAL_ONLY = frozenset({
    "timeout_s",
    "cancel_check",
    "commit_lock",
    "delegated_file_confinement",
    "lease",
    "call_state",
})


def _skipped(var_name, reason, message):
    return {"success": True, "reason": reason, "stored_as": var_name, "validated": False,
            "skipped": True, "message": message}


def _wire_metadata(metadata):
    if not isinstance(metadata, dict):
        return None
    wire = {key: value for key, value in metadata.items() if key not in _LOCAL_ONLY}
    return wire or None


def _cancel_fired(check) -> bool:
    if isinstance(check, threading.Event):
        return check.is_set()
    if callable(check):
        try:
            return bool(check())
        except Exception:
            logger.debug("secret prompt cancel check failed", exc_info=True)
            return True
    return False


def _turn_dead(agent, metadata) -> bool:
    if not isinstance(metadata, dict):
        return False
    lease = metadata.get("lease")
    if lease is None:
        return False
    ref = agent
    agent_ref = getattr(lease, "agent_ref", None)
    if callable(agent_ref):
        resolved = agent_ref()
        if resolved is None:
            return True
        ref = resolved
    return getattr(ref, "_current_turn_id", None) != getattr(lease, "turn_id", None)


def _combined_cancelled(agent, metadata) -> bool:
    """Interrupt, the call's cancel event, or a dead turn lease."""
    if bool(getattr(agent, "_interrupt_requested", False)):
        return True
    check = metadata.get("cancel_check") if isinstance(metadata, dict) else None
    if _cancel_fired(check):
        return True
    return _turn_dead(agent, metadata)


def _timeout_s(metadata, *, wait: bool) -> int | None:
    if isinstance(metadata, dict) and "timeout_s" in metadata:
        raw = metadata.get("timeout_s")
        if isinstance(raw, (int, float)) and not isinstance(raw, bool) and raw > 0:
            return int(raw)
        return int(SECRET_TIMEOUT_S)
    return None if wait else int(SECRET_TIMEOUT_S)


def _lock_of(metadata) -> threading.Lock:
    lock = metadata.get("commit_lock") if isinstance(metadata, dict) else None
    if isinstance(lock, type(threading.Lock())):
        return lock
    return threading.Lock()


def _mark_committed(metadata) -> None:
    state = metadata.get("call_state") if isinstance(metadata, dict) else None
    if isinstance(state, dict):
        state["committed"] = True


def _ascii_env_value(value: str) -> str | None:
    cleaned = value.replace("\n", "").replace("\r", "")
    if not cleaned.strip() or not cleaned.isascii():
        return None
    return cleaned


def _fingerprint(value: str) -> str:
    import hashlib
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:12]


def _overwrite_blocked(var_name: str, result, metadata) -> bool:
    """Re-read the profile ``.env`` under the commit lock. Never returns the stored value."""
    from hermes_cli.config import load_env

    existing = load_env().get(var_name) or ""
    if not existing:
        return False
    if not isinstance(result, dict) or result.get("confirm_overwrite") is not True:
        return True
    provenance = metadata.get("provenance") if isinstance(metadata, dict) else None
    shown = None
    if isinstance(provenance, dict):
        finger = provenance.get("existing_key_fingerprint")
        if isinstance(finger, dict):
            shown = finger.get("prefix")
    return isinstance(shown, str) and bool(shown) and _fingerprint(existing) != shown


@contextlib.contextmanager
def secret_prompt_scope(turn, agent):
    """Bind this turn's secret-capture callback (a ContextVar, so parallel tool workers inherit it)."""
    from gateway.run_turn_progress import local_viewer_turn
    if not local_viewer_turn(turn):
        yield
        return
    from gateway.session_finite import finite_turn_required
    from tools.skills_tool import bind_turn_secret_capture
    authority, session_id, _generation = turn._approval_owner
    wait = finite_turn_required() is not True  # as sudo_prompt_scope: a finite turn stays headless

    def callback(var_name, prompt, metadata=None):
        from gateway.session_server_requests import ask_viewer_result
        live = authority.sessions.get(session_id)
        if live is None:
            return _skipped(var_name, "cancelled", "Secret setup was skipped.")
        meta = metadata if isinstance(metadata, dict) else {}
        wire = _wire_metadata(meta)
        params = {"env_var": var_name, "prompt": prompt, **({"metadata": wire} if wire else {})}
        result = ask_viewer_result(
            live.event_stream, session_id, "secret", params,
            timeout=_timeout_s(meta, wait=wait),  # type: ignore[arg-type]  # None means no deadline
            cancelled=lambda: _combined_cancelled(agent, meta),
            wait_for_viewer=wait,
        )
        value = result.get("value") if isinstance(result, dict) else ""
        if not isinstance(value, str) or not value:
            return _skipped(var_name, "cancelled", "Secret setup was skipped.")
        with _lock_of(meta):
            if _combined_cancelled(agent, meta):
                return _skipped(var_name, "cancelled", "Secret setup was skipped.")
            from agent.secret_file_writer import destination_of, secret_file_answer
            if (destination := destination_of(meta)) is not None:
                confined = meta.get("delegated_file_confinement") is True
                _mark_committed(meta)
                return secret_file_answer(destination, value, delegated_confinement=confined)
            delegated = isinstance(meta.get("provenance"), dict)
            if delegated:
                cleaned = _ascii_env_value(value)
                if cleaned is None:
                    return _skipped(var_name, "rejected", "Secret setup was skipped.")
                value = cleaned
                if _overwrite_blocked(var_name, result, meta):
                    return {
                        "success": False,
                        "skipped": True,
                        "reason": "overwrite_unconfirmed",
                        "stored_as": var_name,
                        "validated": False,
                        "message": "Existing profile secret was not overwritten.",
                    }
            _mark_committed(meta)
            from hermes_cli.config import save_env_value_secure
            return {**save_env_value_secure(var_name, value), "skipped": False,
                    "message": "Secret stored securely. The secret value was not exposed to the model."}

    callback.accepts_secret_file = True
    callback.shows_model_provenance = True
    with bind_turn_secret_capture(callback):
        yield
