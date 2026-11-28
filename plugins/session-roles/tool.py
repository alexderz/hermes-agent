"""``session_role`` tool. Mutating actions require an operator interactive session."""

from __future__ import annotations

import json
import logging
from typing import Any

from persistence.conversation.sessions import SessionLineageKind

from .icons import IconSpecError
from .lineage import call_with_persistence
from .service import assign_role, clear_role, write_role_with_icon
from .specialist import create_tagged_session
from .store import (
    OPERATOR_ONLY,
    UNINITIALIZED,
    RoleError,
    list_roles,
    read_role,
    validate_role_name,
)

logger = logging.getLogger(__name__)

_CTX: dict[str, Any] = {"ctx": None}
_BLOCKED_SOURCES = frozenset(
    {"subagent", "kanban", "tool", "oneshot", "cron", "a2a", "webhook"}
)
_CTX_SOURCES = frozenset({"kanban", "tool", "oneshot", "a2a"})
_ALLOWED_CHAT = frozenset({None, "", "dm", "private"})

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


def install(ctx: Any) -> None:
    _CTX["ctx"] = ctx


def installed_context() -> Any:
    return _CTX["ctx"]


def _call(ctx: Any, name: str, default: Any = None) -> Any:
    fn = getattr(ctx, name, None)
    if not callable(fn):
        return default
    try:
        return fn()
    except Exception:
        logger.debug("session-roles tool probe %s failed", name, exc_info=True)
        return default


def _context_blocked(ctx: Any) -> bool:
    if ctx is not None:
        if bool(_call(ctx, "in_delegated_child", False)):
            return True
        if bool(_call(ctx, "fork_origin", "")):
            return True
        if _call(ctx, "current_cron_execution", None) is not None:
            return True
        if _call(ctx, "turn_origin", None) is not None:
            return True
        source = _call(ctx, "session_source", "") or ""
        return source in _CTX_SOURCES
    from hermes_cli.plugin_session import (
        fork_origin,
        in_delegated_child,
        session_source,
        turn_origin,
    )

    if in_delegated_child() or bool(fork_origin()):
        return True
    if turn_origin() is not None:
        return True
    return (session_source() or "") in _CTX_SOURCES


def _record_blocked(session_id: str) -> bool:
    def work(db: Any) -> Any:
        return db.sessions.get(session_id)

    try:
        record = call_with_persistence(work, None)
    except Exception:
        logger.error("session-roles operator check failed", exc_info=True)
        return True
    if record is None:
        return False
    if getattr(record, "source", None) in _BLOCKED_SOURCES:
        return True
    if getattr(record, "lineage_kind", None) == SessionLineageKind.DELEGATE:
        return True
    config = getattr(record, "model_config", None) or {}
    if config.get("_delegate_from"):
        return True
    return getattr(record, "chat_type", None) not in _ALLOWED_CHAT


def require_operator(session_id: str | None) -> str | None:
    """Return an error string when this caller may not mutate roles."""
    if not str(session_id or "").strip():
        return UNINITIALIZED
    if _context_blocked(installed_context()):
        return OPERATOR_ONLY
    if _record_blocked(str(session_id)):
        return OPERATOR_ONLY
    return None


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


def handle_session_role(
    args: dict[str, Any] | None,
    *,
    session_id: str | None = None,
    task_id: str | None = None,
) -> str:
    payload = args if isinstance(args, dict) else {}
    action = str(payload.get("action") or "").strip()
    try:
        if action == "list":
            return _dump(
                {"ok": True, "roles": [_role_payload(item) for item in list_roles()]}
            )
        if action == "get":
            clean = validate_role_name(str(payload.get("name") or ""))
            return _dump({"ok": True, "role": _role_payload(read_role(clean))})
        if action in {"write", "set", "clear", "create_session"}:
            blocked = require_operator(session_id)
            if blocked:
                return _dump({"ok": False, "error": blocked})
        if action == "write":
            auto = payload.get("auto_icon", True)
            info = write_role_with_icon(
                str(payload.get("name") or ""),
                str(payload.get("content") or ""),
                icon=payload.get("icon"),
                icon_hint=payload.get("icon_hint"),
                auto_icon=True if auto is None else bool(auto),
                ctx=installed_context(),
            )
            return _dump(info)
        if action == "set":
            target = str(payload.get("session_id") or session_id or "")
            info = assign_role(target, str(payload.get("name") or ""))
            return _dump(info)
        if action == "clear":
            target = str(payload.get("session_id") or session_id or "")
            return _dump(clear_role(target))
        if action == "create_session":
            info = create_tagged_session(
                str(payload.get("name") or ""),
                str(payload.get("title") or ""),
                cwd=payload.get("cwd"),
                model=payload.get("model"),
                provider=payload.get("provider"),
            )
            return _dump(info)
    except (RoleError, IconSpecError) as exc:
        return _dump({"ok": False, "error": str(exc)})
    except Exception:
        logger.error("session-roles tool failed", exc_info=True)
        return _dump({"ok": False, "error": "session_role failed."})
    return _dump({"ok": False, "error": f"Unknown action {action!r}."})
