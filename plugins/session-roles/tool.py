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


def _origin_blocks(origin: Any, *, allow_delegation_result: bool) -> bool:
    """Block every producer label. Exact ``delegation_result`` is the only opt-in."""
    if origin is None:
        return False
    return not (allow_delegation_result and origin == "delegation_result")


def _context_blocked(ctx: Any, *, allow_delegation_result: bool = False) -> bool:
    if ctx is not None:
        if bool(_call(ctx, "in_delegated_child", False)):
            return True
        if bool(_call(ctx, "fork_origin", "")):
            return True
        if _call(ctx, "current_cron_execution", None) is not None:
            return True
        if _origin_blocks(
            _call(ctx, "turn_origin", None),
            allow_delegation_result=allow_delegation_result,
        ):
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
    if _origin_blocks(turn_origin(), allow_delegation_result=allow_delegation_result):
        return True
    return (session_source() or "") in _CTX_SOURCES


def _record_blocked(session_id: str, *, require_present_direct: bool = False) -> bool:
    def work(db: Any) -> Any:
        return db.sessions.get(session_id)

    try:
        record = call_with_persistence(work, None)
    except Exception:
        logger.error("session-roles operator check failed", exc_info=True)
        return True
    if record is None:
        return require_present_direct
    if getattr(record, "source", None) in _BLOCKED_SOURCES:
        return True
    if getattr(record, "lineage_kind", None) == SessionLineageKind.DELEGATE:
        return True
    config = getattr(record, "model_config", None) or {}
    if config.get("_delegate_from"):
        return True
    chat_type = getattr(record, "chat_type", None)
    if require_present_direct:
        return chat_type not in _STRICT_DELEGATION_CHAT
    return chat_type not in _ALLOWED_CHAT


def require_operator(
    session_id: str | None, *, allow_delegation_result: bool = False
) -> str | None:
    """Return an error string when this caller may not mutate roles.

    ``allow_delegation_result`` relaxes only an exact ``turn_origin`` of
    ``delegation_result``. Every other non-None origin, and every other
    operator check, stays blocked. The default preserves existing callers.

    ``_origin_blocks(None)`` returns False. That is correct for interactive
    turns and for the out-of-process MCP server, where ``turn_origin()`` is
    None. On the MCP ``delegation_result`` path, safety rests on the lease
    flag plus this strict present-record dm/private check: opting into
    ``allow_delegation_result=True`` requires a persisted row whose
    ``chat_type`` is ``dm`` or ``private``.
    """
    if not str(session_id or "").strip():
        return UNINITIALIZED
    if _context_blocked(
        installed_context(), allow_delegation_result=allow_delegation_result
    ):
        return OPERATOR_ONLY
    if _record_blocked(
        str(session_id), require_present_direct=allow_delegation_result
    ):
        return OPERATOR_ONLY
    return None


def _current_turn_origin() -> Any:
    """Origin the operator gate sees: installed ctx, else the process probe."""
    ctx = installed_context()
    if ctx is not None:
        return _call(ctx, "turn_origin", None)
    from hermes_cli.plugin_session import turn_origin

    return turn_origin()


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
            # Opt in only on a delegation_result wake. An interactive first
            # turn has no origin, so create_session keeps the permissive
            # missing-row check. The MCP adapter re-checks with the flag.
            blocked = require_operator(
                session_id,
                allow_delegation_result=(
                    action == "create_session"
                    and _current_turn_origin() == "delegation_result"
                ),
            )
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
