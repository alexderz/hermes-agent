"""Process-local turn leases for delegated MCP sessions.

Identity is taken from the turn that issues the lease: ``session_id``, host,
profile, and ``caller_kind``. ``caller_kind`` is the closed set operator,
subagent, fork, cron, and oneshot. ``delegation_result_operator`` is a separate
fail-closed flag and does not add a caller kind. The turn lease is not a prompt
field. The token stays in process memory and is not written to a log or a tool
error.
"""

from __future__ import annotations

import contextvars
import hashlib
import hmac
import logging
import secrets
import threading
import time
import weakref
from dataclasses import dataclass
from typing import Any

from hermes_constants import hermes_home_key

logger = logging.getLogger(__name__)

CALLER_KINDS = frozenset({"operator", "subagent", "fork", "cron", "oneshot"})

_DUMMY_LEASE = "A" * 43
_LOCK = threading.Lock()
_ROWS: list[DelegatedMcpLease] = []

_ONESHOT_CONTEXT_SOURCES = frozenset({"kanban", "tool", "oneshot", "a2a"})
_ONESHOT_RECORD_SOURCES = frozenset({"kanban", "tool", "oneshot", "a2a", "webhook"})
_DIRECT_CHAT = frozenset({None, "", "dm", "private"})


class DelegatedMcpLeaseError(Exception):
    """Public refusal. The message and ``code`` do not name the internal reason."""

    code = "lease_rejected"

    def __init__(self, message: str = "lease rejected") -> None:
        super().__init__(message)
        self.code = "lease_rejected"


@dataclass(slots=True)
class DelegatedMcpLease:
    token: str
    agent_ref: weakref.ref
    context: contextvars.Context
    home_key: str
    session_id: str
    turn_id: str
    project: str | None
    cwd: str | None
    caller_kind: str
    host_id: str
    issued_at: float
    delegation_result_operator: bool = False
    allowed_machines: frozenset[str] | None = None
    thread_callbacks: tuple = ()

    def __repr__(self) -> str:
        return (
            "DelegatedMcpLease("
            f"session_id={self.session_id!r}, turn_id={self.turn_id!r}, "
            f"host_id={self.host_id!r}, caller_kind={self.caller_kind!r})"
        )


def _session_id_of(agent: Any) -> str:
    session_id = getattr(agent, "session_id", None)
    return session_id if isinstance(session_id, str) else ""


def _correlation(token: Any) -> str:
    raw = token.encode("utf-8") if isinstance(token, str) else b""
    return hashlib.sha256(raw).hexdigest()[:8]


def _reject(
    outcome: str,
    *,
    token: Any,
    host_id: str | None,
    session_id: str | None,
    tool_name: str | None,
) -> None:
    logger.info(
        "delegated_mcp_lease outcome=%s correlation=%s host_id=%s session_id=%s tool=%s",
        outcome,
        _correlation(token),
        host_id or "",
        session_id or "",
        tool_name or "",
    )
    raise DelegatedMcpLeaseError("lease rejected")


def _purge_locked(agent: Any) -> list[str]:
    """Drop this agent's rows. Returns their tokens. Caller aborts captures outside the lock."""
    dropped = [row.token for row in _ROWS if row.agent_ref() is agent]
    _ROWS[:] = [row for row in _ROWS if row.agent_ref() is not agent]
    return dropped


def _drop_dead_locked() -> None:
    _ROWS[:] = [row for row in _ROWS if row.agent_ref() is not None]


def _classify_context(agent: Any) -> str | None:
    """Most restricted match. Raises through to the caller on a probe error."""
    from cron.execution_identity import current_cron_execution
    from hermes_cli.plugin_session import (
        fork_origin,
        in_delegated_child,
        session_source,
        turn_origin,
    )

    if int(getattr(agent, "_delegate_depth", 0) or 0) > 0 or in_delegated_child():
        return "subagent"
    if getattr(agent, "_persist_disabled", False) or fork_origin():
        return "fork"
    if getattr(agent, "platform", None) == "cron" or current_cron_execution() is not None:
        return "cron"
    if turn_origin() is not None or session_source() in _ONESHOT_CONTEXT_SOURCES:
        return "oneshot"
    if getattr(agent, "_oneshot_session", None) is True:
        return "oneshot"
    session_id = _session_id_of(agent)
    if not session_id.strip():
        return "oneshot"
    return None


def _classify_record(record: Any) -> str:
    if record is None:
        return "operator"
    from persistence.conversation.sessions import SessionLineageKind

    source = getattr(record, "source", None)
    if source == "subagent":
        return "subagent"
    if getattr(record, "lineage_kind", None) == SessionLineageKind.DELEGATE:
        return "subagent"
    config = getattr(record, "model_config", None) or {}
    if isinstance(config, dict) and config.get("_delegate_from"):
        return "subagent"
    if source == "cron":
        return "cron"
    if source in _ONESHOT_RECORD_SOURCES:
        return "oneshot"
    if getattr(record, "chat_type", None) not in _DIRECT_CHAT:
        return "oneshot"
    return "operator"


def _lookup_session(session_id: str) -> Any:
    """One direct session read. Exceptions propagate to ``derive_caller_kind``."""
    from hermes_constants import get_hermes_home
    from persistence_assembly import open_persistence, profile_scope

    database = open_persistence(profile_scope(home=get_hermes_home()), eager=True)
    try:
        return database.sessions.get(session_id)
    finally:
        close = getattr(database, "close", None)
        if callable(close):
            close()


def _delegation_result_operator(agent: Any) -> bool:
    """True only for a persisted dm/private operator woken by delegation_result.

    Does not change ``caller_kind``. A missing row, a blank or non-direct
    ``chat_type``, and probe or database errors are False.
    ``_classify_record(None)`` stays permissive for ``derive_caller_kind``.
    """
    try:
        if not _delegation_result_context_clean(agent):
            return False
    except Exception as exc:
        logger.debug(
            "delegated_mcp delegation_result probe failed type=%s",
            type(exc).__name__,
        )
        return False
    session_id = _session_id_of(agent)
    if not session_id.strip():
        return False
    try:
        record = _lookup_session(session_id)
    except Exception as exc:
        logger.debug(
            "delegated_mcp delegation_result session read failed type=%s",
            type(exc).__name__,
        )
        return False
    if record is None:
        return False
    if getattr(record, "chat_type", None) not in {"dm", "private"}:
        return False
    return _classify_record(record) == "operator"


def _delegation_result_context_clean(agent: Any) -> bool:
    """Other context checks stay closed. Only exact ``delegation_result`` may pass."""
    from cron.execution_identity import current_cron_execution
    from hermes_cli.plugin_session import (
        fork_origin,
        in_delegated_child,
        session_source,
        turn_origin,
    )

    if turn_origin() != "delegation_result":
        return False
    if int(getattr(agent, "_delegate_depth", 0) or 0) > 0 or in_delegated_child():
        return False
    if getattr(agent, "_persist_disabled", False) or bool(fork_origin()):
        return False
    if getattr(agent, "platform", None) == "cron" or current_cron_execution() is not None:
        return False
    if session_source() in _ONESHOT_CONTEXT_SOURCES:
        return False
    if getattr(agent, "_oneshot_session", None) is True:
        return False
    return True


def derive_caller_kind(agent: Any) -> str:
    """Classify the turn thread. A probe or record error is oneshot."""
    try:
        kind = _classify_context(agent)
    except Exception as exc:
        logger.debug("delegated_mcp caller probe failed type=%s", type(exc).__name__)
        return "oneshot"
    if kind is not None:
        return kind if kind in CALLER_KINDS else "oneshot"
    session_id = _session_id_of(agent)
    if not session_id.strip():
        return "oneshot"
    try:
        record = _lookup_session(session_id)
    except Exception as exc:
        logger.debug("delegated_mcp session read failed type=%s", type(exc).__name__)
        return "oneshot"
    kind = _classify_record(record)
    return kind if kind in CALLER_KINDS else "oneshot"


def issue_lease(
    agent: Any,
    *,
    turn_id: str,
    host_id: str,
    project: str | None = None,
    cwd: str | None = None,
) -> DelegatedMcpLease:
    """Issue a multi-use lease on the turn thread and replace that agent's rows."""
    if not isinstance(host_id, str) or not host_id:
        raise ValueError("host_id is required")
    context = contextvars.copy_context()
    caller_kind = derive_caller_kind(agent)
    if caller_kind not in CALLER_KINDS:
        caller_kind = "oneshot"
    try:
        delegation_result_operator = _delegation_result_operator(agent) is True
    except Exception as exc:
        logger.debug(
            "delegated_mcp delegation_result flag failed type=%s",
            type(exc).__name__,
        )
        delegation_result_operator = False
    allowed_machines: frozenset[str] = frozenset()
    try:
        from tools.user_device.remote_policy import current_remote_node_scope
        allowed_machines = frozenset(current_remote_node_scope().allowed_machines or ())
    except Exception:
        logger.debug("delegated_mcp remote-machine scope read failed", exc_info=True)
    thread_callbacks: tuple = ()
    try:
        from tools.context import _get_tool_whitelist, _set_tool_whitelist, capture_thread_callbacks
        captured = list(capture_thread_callbacks() or ())
        if (wl := _get_tool_whitelist()) is not None:
            captured.append((_set_tool_whitelist, wl))
        thread_callbacks = tuple(captured)
    except Exception:
        logger.debug("delegated_mcp thread callback capture failed", exc_info=True)
        thread_callbacks = ()
    lease = DelegatedMcpLease(
        token=secrets.token_urlsafe(32),
        agent_ref=weakref.ref(agent),
        context=context,
        home_key=hermes_home_key(),
        session_id=_session_id_of(agent),
        turn_id=turn_id if isinstance(turn_id, str) else str(turn_id),
        project=project,
        cwd=cwd,
        caller_kind=caller_kind,
        host_id=host_id,
        issued_at=time.monotonic(),
        delegation_result_operator=delegation_result_operator,
        allowed_machines=allowed_machines,
        thread_callbacks=thread_callbacks,
    )
    # Purge and insert share the lock. The lock is not re-entrant.
    with _LOCK:
        dropped = _purge_locked(agent)
        _drop_dead_locked()
        _ROWS.append(lease)
    _abort_revoked_leases(dropped)
    return lease


def _scan(token: Any) -> DelegatedMcpLease | None:
    # hmac.compare_digest rejects non-ASCII str. Those tokens are not comparable:
    # scan the dummy only, still under the lock, and leave the row unmatched.
    valid = isinstance(token, str) and len(token) <= 128 and token.isascii()
    presented = token if valid else _DUMMY_LEASE
    matched: DelegatedMcpLease | None = None
    with _LOCK:
        kept: list[DelegatedMcpLease] = []
        for row in _ROWS:
            if valid:
                hit = bool(hmac.compare_digest(presented, row.token))
            else:
                hmac.compare_digest(_DUMMY_LEASE, row.token)
                hit = False
            if hit and matched is None:
                matched = row
            if row is matched or row.agent_ref() is not None:
                kept.append(row)
        _ROWS[:] = kept
        hmac.compare_digest(presented, _DUMMY_LEASE)
    if not valid or matched is None:
        return None
    return matched


def validate_lease(
    token: Any,
    *,
    expected_host_id: str,
    expected_home_key: str | None = None,
    tool_name: str | None = None,
) -> DelegatedMcpLease:
    """Return the live lease or raise ``DelegatedMcpLeaseError``. Does not revoke."""
    matched = _scan(token)
    if matched is None:
        _reject(
            "unknown_token",
            token=token,
            host_id=expected_host_id,
            session_id="",
            tool_name=tool_name,
        )
    if expected_home_key is None:
        expected_home_key = hermes_home_key()
    if expected_home_key != matched.home_key:
        _reject(
            "other_profile",
            token=matched.token,
            host_id=matched.host_id,
            session_id=matched.session_id,
            tool_name=tool_name,
        )
    if expected_host_id != matched.host_id:
        _reject(
            "other_host",
            token=matched.token,
            host_id=matched.host_id,
            session_id=matched.session_id,
            tool_name=tool_name,
        )
    agent = matched.agent_ref()
    if agent is None:
        with _LOCK:
            _ROWS[:] = [row for row in _ROWS if row is not matched]
        _reject(
            "parent_gone",
            token=matched.token,
            host_id=matched.host_id,
            session_id=matched.session_id,
            tool_name=tool_name,
        )
    if getattr(agent, "_current_turn_id", None) != matched.turn_id:
        _reject(
            "turn_moved_on",
            token=matched.token,
            host_id=matched.host_id,
            session_id=matched.session_id,
            tool_name=tool_name,
        )
    return matched


def is_lease_live(lease: Any, *, expected_host_id: str = "stdio") -> bool:
    """True when *lease* is still the live row. No reject log.

    Membership is the row object, not the turn-id string: ``matched is lease``
    and the agent's current turn still equals ``lease.turn_id``.
    """
    token = getattr(lease, "token", None)
    matched = _scan(token)
    if matched is None or matched is not lease:
        return False
    if expected_host_id != matched.host_id:
        return False
    ref = matched.agent_ref()
    if ref is None:
        return False
    return getattr(ref, "_current_turn_id", None) == matched.turn_id


def _abort_revoked_leases(tokens: list[str]) -> None:
    """Cancel open captures for revoked tokens. Never called while ``_LOCK`` is held."""
    if not tokens:
        return
    try:
        from agent.transports.delegated_mcp_uds import abort_calls_for_lease
    except ImportError:
        return
    for token in tokens:
        try:
            abort_calls_for_lease(token)
        except Exception:
            logger.debug("delegated capture abort failed", exc_info=True)


def revoke_lease(token: Any) -> None:
    """Drop a lease and cancel captures bound to it. Unknown tokens are a no-op."""
    if not isinstance(token, str):
        return
    with _LOCK:
        kept = [row for row in _ROWS if row.token != token]
        found = len(kept) != len(_ROWS)
        _ROWS[:] = kept
    if found:
        _abort_revoked_leases([token])


def purge_agent_leases(agent: Any) -> None:
    """Drop every row whose agent is this object and cancel its open captures."""
    with _LOCK:
        dropped = _purge_locked(agent)
    _abort_revoked_leases(dropped)
