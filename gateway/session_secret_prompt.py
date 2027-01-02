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
not placed on the wire. The write is admitted only at the persistence boundary, under
``commit_lock`` and, for ``.env``, ``_env_write_lock``: deadline, cancellation,
interruption, and live lease membership are checked immediately before the
mutation. ``committed`` is set only after that write succeeds.
"""
from __future__ import annotations

import contextlib
import logging
import threading
import time
from pathlib import Path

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
    from agent.delegated_mcp_scope import is_lease_live
    return not is_lease_live(lease, expected_host_id="stdio")


def _deadline_elapsed(metadata) -> bool:
    state = metadata.get("call_state") if isinstance(metadata, dict) else None
    if not isinstance(state, dict):
        return False
    deadline = state.get("deadline_monotonic")
    if isinstance(deadline, bool) or not isinstance(deadline, (int, float)):
        return False
    return time.monotonic() >= deadline


def commit_admitted(agent, metadata) -> bool:
    """True only when a persistence write may proceed. Caller holds ``commit_lock``.

    Does not acquire ``commit_lock`` or ``_env_write_lock``. Lock order is
    ``commit_lock`` then ``_env_write_lock``. ``_abort_locked`` takes only
    ``commit_lock``.
    """
    meta = metadata if isinstance(metadata, dict) else {}
    state = meta.get("call_state")
    if isinstance(state, dict) and state.get("aborted"):
        return False
    if _cancel_fired(meta.get("cancel_check")):
        return False
    if _deadline_elapsed(meta):
        return False
    if bool(getattr(agent, "_interrupt_requested", False)):
        return False
    if meta.get("lease") is not None and _turn_dead(agent, meta):
        return False
    return True


def admission_block_reason(agent, metadata) -> str | None:
    """Why ``commit_admitted`` is false, or None when the write may proceed."""
    if commit_admitted(agent, metadata):
        return None
    if _deadline_elapsed(metadata):
        return "timed_out"
    if bool(getattr(agent, "_interrupt_requested", False)) or _turn_dead(agent, metadata):
        return "interrupted"
    return "cancelled"


def _operator_declined(result) -> bool:
    """An explicit empty viewer answer, not a transport or system cancel."""
    return result == {"value": ""}


def _unanswered_reason(agent, metadata, result) -> str:
    if _operator_declined(result):
        return "declined"
    blocked = admission_block_reason(agent, metadata)
    if blocked:
        return blocked
    if result is None:
        return "cancelled"
    return "cancelled"


def _shown_fingerprint(metadata) -> str | None:
    provenance = metadata.get("provenance") if isinstance(metadata, dict) else None
    if not isinstance(provenance, dict):
        return None
    finger = provenance.get("existing_key_fingerprint")
    if not isinstance(finger, dict):
        return None
    shown = finger.get("prefix")
    return shown if isinstance(shown, str) else None


def _delegated_write(metadata) -> bool:
    return isinstance(metadata, dict) and (
        metadata.get("lease") is not None or isinstance(metadata.get("call_state"), dict)
    )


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


def _save_delegated_env(agent, var_name, value, result, meta) -> dict:
    """Save under ``commit_lock`` then ``_env_write_lock``. Isolation is recorded there."""
    from hermes_cli.credential_lifecycle import save_delegated_env_credential

    lock = _lock_of(meta)

    def _admitted() -> bool:
        return commit_admitted(agent, meta)

    def _committed() -> None:
        _mark_committed(meta)

    outcome = save_delegated_env_credential(
            var_name,
            value,
            commit_lock=lock,
            admitted=_admitted,
            confirm_overwrite=isinstance(result, dict) and result.get("confirm_overwrite") is True,
            shown_fingerprint=_shown_fingerprint(meta),
            mark_committed=_committed,
        )
    if not outcome.get("ok"):
        reason = str(outcome.get("reason") or "rejected")
        if reason == "cancelled":
            reason = admission_block_reason(agent, meta) or "cancelled"
        if reason == "overwrite_unconfirmed":
            return {
                "success": False,
                "skipped": True,
                "reason": "overwrite_unconfirmed",
                "stored_as": var_name,
                "validated": False,
                "message": "Existing profile secret was not overwritten.",
            }
        return _skipped(var_name, reason, "Secret setup was skipped.")
    return {
        "success": True,
        "stored_as": var_name,
        "validated": False,
        "skipped": False,
        "message": "Secret stored securely. The secret value was not exposed to the model.",
    }


@contextlib.contextmanager
def secret_prompt_scope(turn, agent):
    """Bind this turn's secret-capture callback (a ContextVar, so parallel tool workers inherit it)."""
    from gateway.run_turn_progress import local_viewer_turn
    if not local_viewer_turn(turn):
        yield
        return
    from gateway.session_finite import finite_turn_required
    from hermes_constants import get_hermes_home_override
    from tools.skills_tool import bind_turn_secret_capture
    authority, session_id, _generation = turn._approval_owner
    wait = finite_turn_required() is not True  # as sudo_prompt_scope: a finite turn stays headless
    raw_profile_id = getattr(authority, "profile_id", None)
    authority_home = (
        Path(str(raw_profile_id))
        if isinstance(raw_profile_id, (str, Path)) and str(raw_profile_id)
        else None
    )
    if authority_home is not None and authority_home.is_absolute() and authority_home.is_dir():
        bound_profile_home = str(authority_home)
    else:
        bound_profile_home = get_hermes_home_override()

    def callback(var_name, prompt, metadata=None):
        from gateway.session_server_requests import ask_viewer_result
        live = authority.sessions.get(session_id)
        if live is None:
            return _skipped(var_name, "cancelled", "Secret setup was skipped.")
        meta = metadata if isinstance(metadata, dict) else {}
        wire = _wire_metadata(meta)
        params = {"env_var": var_name, "prompt": prompt, **({"metadata": wire} if wire else {})}
        result, _outcome = ask_viewer_result(
            live.event_stream, session_id, "secret", params,
            timeout=_timeout_s(meta, wait=wait),  # type: ignore[arg-type]  # None means no deadline
            cancelled=lambda: _combined_cancelled(agent, meta),
            wait_for_viewer=wait,
        )
        value = result.get("value") if isinstance(result, dict) else ""
        if not isinstance(value, str) or not value:
            return _skipped(var_name, _unanswered_reason(agent, meta, result), "Secret setup was skipped.")
        from tools.clarify_secret import profile_secret_scope
        with profile_secret_scope(bound_profile_home):
            from agent.secret_file_writer import destination_of, secret_file_answer
            if (destination := destination_of(meta)) is not None:
                confined = meta.get("delegated_file_confinement") is True
                lock = _lock_of(meta) if _delegated_write(meta) else None

                def _guard() -> bool:
                    return commit_admitted(agent, meta)

                def _committed() -> None:
                    _mark_committed(meta)

                stored = secret_file_answer(
                    destination, value, delegated_confinement=confined,
                    commit_guard=_guard if lock is not None else None,
                    commit_lock=lock,
                    on_committed=_committed if lock is not None else None,
                )
                if stored.get("reason") == "cancelled":
                    blocked = admission_block_reason(agent, meta)
                    if blocked:
                        stored = {**stored, "reason": blocked}
                return stored
            delegated = isinstance(meta.get("provenance"), dict)
            if delegated:
                cleaned = _ascii_env_value(value)
                if cleaned is None:
                    return _skipped(var_name, "rejected", "Secret setup was skipped.")
                return _save_delegated_env(agent, var_name, cleaned, result, meta)
            with _lock_of(meta):
                if _combined_cancelled(agent, meta):
                    return _skipped(var_name, "cancelled", "Secret setup was skipped.")
            from hermes_cli.config import save_env_value_secure
            saved = save_env_value_secure(var_name, value)
            _mark_committed(meta)
            return {**saved, "skipped": False,
                    "message": "Secret stored securely. The secret value was not exposed to the model."}

    callback.accepts_secret_file = True
    callback.shows_model_provenance = True
    with bind_turn_secret_capture(callback):
        yield
