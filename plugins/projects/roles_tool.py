"""``project_role`` / ``session_role`` tools. Mutating actions require an operator session."""

from __future__ import annotations

import json
import logging
from collections.abc import Mapping
from contextlib import nullcontext
from typing import Any, Literal, Optional

from .roles_icons import IconSpecError
from .roles_service import assign_role, clear_role, write_role_with_icon
from .roles_specialist import create_tagged_session
from .roles_store import (
    OPERATOR_ONLY,
    UNINITIALIZED,
    RoleError,
    active_scope,
    list_roles,
    read_role,
    role_scope,
    scope_or_none,
    validate_role_name,
)

logger = logging.getLogger(__name__)

_BLOCKED_SOURCES = frozenset(
    {"subagent", "kanban", "tool", "oneshot", "cron", "a2a", "webhook"}
)
_CTX_SOURCES = frozenset({"kanban", "tool", "oneshot", "a2a"})
_ALLOWED_CHAT = frozenset({None, "", "dm", "private"})
_STRICT_DELEGATION_CHAT = frozenset({"dm", "private"})

TOOL_SCHEMA: dict[str, Any] = {
    "name": "session_role",
    "description": (
        "List, read, write, assign, or clear named session roles, or create a "
        "visible session already tagged with a role."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": ["list", "get", "write", "set", "clear", "create_session"],
            },
            "name": {"type": "string", "description": "Role name."},
            "content": {"type": "string", "description": "Markdown body for write."},
            "session_id": {
                "type": "string",
                "description": "Target session for set or clear.",
            },
            "title": {"type": "string"},
            "cwd": {"type": "string"},
            "model": {"type": "string"},
            "provider": {"type": "string"},
            "icon": {"type": "object", "description": "Explicit validated icon spec."},
            "icon_hint": {"type": "string"},
            "auto_icon": {"type": "boolean"},
        },
        "required": ["action"],
    },
}


class SessionProbe:
    """Reads the calling turn's facts from a bound ``SessionService``."""

    def __init__(self, session: Any) -> None:
        self._session = session

    def in_delegated_child(self) -> bool:
        return bool(self._session.in_delegated_child())

    def fork_origin(self) -> str:
        return str(self._session.fork_origin or "")

    def current_cron_execution(self) -> Any:
        return self._session.cron

    def turn_origin(self) -> Any:
        return self._session.turn_origin

    def session_source(self) -> str:
        return str(self._session.source or "")


def _call(probe: Any, name: str, default: Any = None) -> Any:
    fn = getattr(probe, name, None)
    if not callable(fn):
        return default
    try:
        return fn()
    except Exception:
        logger.debug("session roles tool probe %s failed", name, exc_info=True)
        return default


def _origin_blocks(origin: Any, *, allow_delegation_result: bool) -> bool:
    if origin is None:
        return False
    return not (allow_delegation_result and origin == "delegation_result")


def _context_blocked(probe: Any, *, allow_delegation_result: bool = False) -> bool:
    if probe is None:
        return False
    if bool(_call(probe, "in_delegated_child", False)):
        return True
    if bool(_call(probe, "fork_origin", "")):
        return True
    if _call(probe, "current_cron_execution", None) is not None:
        return True
    if _origin_blocks(
        _call(probe, "turn_origin", None),
        allow_delegation_result=allow_delegation_result,
    ):
        return True
    source = _call(probe, "session_source", "") or ""
    return source in _CTX_SOURCES


def _field(record: Any, name: str, default: Any = None) -> Any:
    if isinstance(record, Mapping):
        return record.get(name, default)
    return getattr(record, name, default)


def _kind_value(value: Any) -> str:
    return str(getattr(value, "value", None) or value or "none")


def _record_blocked(
    session_id: str, *, require_present_direct: bool = False, sessions: Any = None
) -> bool:
    scope = scope_or_none()
    reader = sessions if sessions is not None else (scope.sessions if scope is not None else None)
    if reader is None:
        logger.error("session roles operator check has no session reader")
        return True
    getter = getattr(reader, "get_meta", None)
    if not callable(getter):
        return True
    try:
        record = getter(session_id)
    except Exception:
        logger.error("session roles operator check failed", exc_info=True)
        return True
    if record is None:
        return require_present_direct
    if _field(record, "source") in _BLOCKED_SOURCES:
        return True
    if _kind_value(_field(record, "lineage_kind")) == "delegate":
        return True
    config = _field(record, "model_config") or {}
    if isinstance(config, Mapping) and config.get("_delegate_from"):
        return True
    chat_type = _field(record, "chat_type")
    if require_present_direct:
        return chat_type not in _STRICT_DELEGATION_CHAT
    return chat_type not in _ALLOWED_CHAT


def require_operator(
    session_id: str | None,
    *,
    allow_delegation_result: bool = False,
    probe: Any = None,
    sessions: Any = None,
) -> str | None:
    """Return an error string when this caller may not mutate roles."""
    if not str(session_id or "").strip():
        return UNINITIALIZED
    scope = scope_or_none()
    active_probe = probe if probe is not None else (scope.probe if scope is not None else None)
    if _context_blocked(active_probe, allow_delegation_result=allow_delegation_result):
        return OPERATOR_ONLY
    if _record_blocked(
        str(session_id),
        require_present_direct=allow_delegation_result,
        sessions=sessions,
    ):
        return OPERATOR_ONLY
    return None


def _current_turn_origin(probe: Any = None) -> Any:
    scope = scope_or_none()
    active_probe = probe if probe is not None else (scope.probe if scope is not None else None)
    return _call(active_probe, "turn_origin", None)


def _dump(payload: dict[str, Any]) -> str:
    return json.dumps(payload)


def _role_payload(inspection: Any) -> dict[str, Any]:
    return {
        "name": inspection.name,
        "chars": inspection.body_chars,
        "header_chars": inspection.header_chars,
        "rendered_chars": inspection.rendered_chars,
        "max_body_chars": inspection.max_body_chars,
        "valid": inspection.valid,
        "invalid_reason": inspection.invalid_reason,
        "missing": inspection.missing,
        "body": inspection.body,
    }


def handle_role_action(
    payload: dict[str, Any] | None,
    *,
    session_id: str | None = None,
    probe: Any = None,
) -> dict[str, Any]:
    data = payload if isinstance(payload, dict) else {}
    action = str(data.get("action") or "").strip()
    try:
        if action == "list":
            return {"ok": True, "roles": [_role_payload(item) for item in list_roles()]}
        if action == "get":
            clean = validate_role_name(str(data.get("name") or ""))
            return {"ok": True, "role": _role_payload(read_role(clean))}
        if action in {"write", "set", "clear", "create_session"}:
            blocked = require_operator(
                session_id,
                allow_delegation_result=(
                    action == "create_session"
                    and _current_turn_origin(probe) == "delegation_result"
                ),
                probe=probe,
            )
            if blocked:
                return {"ok": False, "error": blocked}
        scope = active_scope()
        if action == "write":
            auto = data.get("auto_icon", True)
            info = write_role_with_icon(
                str(data.get("name") or ""),
                str(data.get("content") or ""),
                icon=data.get("icon"),
                icon_hint=data.get("icon_hint"),
                auto_icon=True if auto is None else bool(auto),
                llm=scope.llm,
            )
            return info
        if action == "set":
            target = str(data.get("session_id") or session_id or "")
            return assign_role(target, str(data.get("name") or ""))
        if action == "clear":
            target = str(data.get("session_id") or session_id or "")
            return clear_role(target)
        if action == "create_session":
            return create_tagged_session(
                str(data.get("name") or ""),
                str(data.get("title") or ""),
                cwd=data.get("cwd"),
                model=data.get("model"),
                provider=data.get("provider"),
            )
    except (RoleError, IconSpecError) as exc:
        return {"ok": False, "error": str(exc)}
    except Exception:
        logger.error("session roles tool failed", exc_info=True)
        return {"ok": False, "error": "session_role failed."}
    return {"ok": False, "error": f"Unknown action {action!r}."}


def handle_session_role(
    args: dict[str, Any] | None,
    *,
    session_id: str | None = None,
    task_id: str | None = None,
    probe: Any = None,
) -> str:
    return _dump(handle_role_action(args, session_id=session_id, probe=probe))


def _call_role_scope(call: Any, probe: Any = None):
    """Bind the profile services of the tool call, like every other plugin entry point."""
    try:
        services = call.services
    except Exception:  # health: allow BLE001 -- no bound services leaves the active scope in place
        return nullcontext()
    try:
        data_dir = services.data_dir
        profile_home = services.profile_home
    except Exception:  # health: allow BLE001 -- partial services leave the active scope in place
        return nullcontext()
    multiplexed = None
    try:
        if len(services.profiles.names) > 1:
            multiplexed = True
    except Exception:  # health: allow BLE001 -- host multiplex defaults to off when services.profiles is unavailable
        multiplexed = None
    emit = None
    try:
        emitter = services.events.emit
        if callable(emitter):
            emit = emitter
    except Exception:  # health: allow BLE001 -- events are optional for role reads/writes
        emit = None
    return role_scope(
        data_dir,
        profile_home,
        sessions=getattr(services, "sessions", None),
        llm=getattr(services, "llm", None),
        emit=emit,
        multiplexed=multiplexed,
        probe=probe,
    )


def project_role(
    call: Any,
    action: Literal["list", "get", "write", "set", "clear", "create_session"] = "list",
    name: str = "",
    content: str = "",
    session_id: str = "",
    title: str = "",
    cwd: str = "",
    model: str = "",
    provider: str = "",
    icon: Optional[dict[str, Any]] = None,
    icon_hint: str = "",
    auto_icon: bool = True,
) -> str:
    """List, read, write, assign or clear named session roles, or create a role-tagged session."""
    payload: dict[str, Any] = {
        "action": action,
        "name": name,
        "content": content,
        "session_id": session_id,
        "title": title,
        "cwd": cwd,
        "model": model,
        "provider": provider,
        "icon": icon,
        "icon_hint": icon_hint,
        "auto_icon": auto_icon,
    }
    probe = None
    try:
        probe = SessionProbe(call.session)
    except Exception:  # health: allow BLE001 -- a missing session binding skips the probe
        probe = None
    with _call_role_scope(call, probe=probe):
        return handle_session_role(
            payload,
            session_id=str(getattr(call, "session_id", "") or ""),
            probe=probe,
        )


def session_role(
    call: Any,
    action: Literal["list", "get", "write", "set", "clear", "create_session"] = "list",
    name: str = "",
    content: str = "",
    session_id: str = "",
    title: str = "",
    cwd: str = "",
    model: str = "",
    provider: str = "",
    icon: Optional[dict[str, Any]] = None,
    icon_hint: str = "",
    auto_icon: bool = True,
) -> str:
    """Compatibility alias of ``project_role`` kept under the original tool name."""
    return project_role(
        call,
        action=action,
        name=name,
        content=content,
        session_id=session_id,
        title=title,
        cwd=cwd,
        model=model,
        provider=provider,
        icon=icon,
        icon_hint=icon_hint,
        auto_icon=auto_icon,
    )


__all__ = [
    "TOOL_SCHEMA",
    "SessionProbe",
    "handle_role_action",
    "handle_session_role",
    "project_role",
    "require_operator",
    "session_role",
]
