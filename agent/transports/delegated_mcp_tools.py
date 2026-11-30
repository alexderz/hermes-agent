"""Session-tool adapters for a delegated MCP turn.

Identity (session, caller, profile, host) comes from the turn lease. Client
arguments do not replace it. ``caller_kind`` is the closed set operator,
subagent, fork, cron, and oneshot. Role and cron mutations require operator.
The turn lease is not a prompt field. Errors use a public code and do not
include the lease token, a bearer, or a raw secret.
"""

from __future__ import annotations

import contextvars
import importlib.util
import json
import logging
import secrets
import sys
import types
from pathlib import Path
from typing import Any, Callable

from agent.transports.mcp_schema import register_passthrough_tool

logger = logging.getLogger(__name__)

PUBLIC_ERROR_CODES = frozenset({
    "lease_required",
    "lease_rejected",
    "lease_revoked",
    "session_mismatch",
    "invalid_arguments",
    "caller_forbidden",
    "secret_refused",
})

SESSION_TOOL_NAMES = (
    "intercom",
    "memory",
    "session_context",
    "session_question_register",
    "session_question_resolve",
    "session_question_withdraw",
    "session_search",
    "delegate_task",
    "session_role",
    "cronjob_manage",
    "todo_list",
)

SESSION_CONTEXT_PARAMETERS = {
    "type": "object",
    "properties": {
        "sections": {
            "type": "array",
            "items": {
                "type": "string",
                "enum": ["identity", "soul", "memory", "user", "role", "workspace"],
            },
        },
        "max_bytes": {"type": "integer", "minimum": 256, "maximum": 65536},
    },
    "required": [],
}

_CONTEXT_SECTIONS = ("identity", "soul", "memory", "user", "role", "workspace")
_DEFAULT_MAX_BYTES = 16384
_ASK_CAP_SECONDS = 59
_SETTLE_SOURCES = frozenset({"chat", "ui", "cli", "tool"})
_ROLE_MUTATIONS = frozenset({"write", "set", "clear", "create_session"})
_ROLE_READS = frozenset({"list", "get"})
_IDENTITY = frozenset({
    "session_id", "sender", "caller_kind", "host_id", "profile", "project", "cwd",
})
_HIDDEN_TASK_FIELDS = frozenset({"acp_command", "acp_args"})
_EMPTY_VALUES = (None, "", [], {})

_ALLOWLISTS: dict[str, frozenset[str]] = {
    "intercom": frozenset({
        "action", "to", "message", "gist", "delivery", "key", "within", "profile",
        "reply", "include_runs", "query", "limit", "timeout", "request_id",
    }),
    "memory": frozenset({
        "target", "operations", "action", "content", "old_text", "new_text",
    }),
    "session_context": frozenset({"sections", "max_bytes"}),
    "session_question_register": frozenset({"questions"}),
    "session_question_resolve": frozenset({"question_id", "source"}),
    "session_question_withdraw": frozenset({"question_id", "source"}),
    "session_search": frozenset({
        "query", "limit", "sort", "detail", "after", "before", "exclude_session_ids",
        "session_id", "around_message_id", "window", "role_filter",
    }),
    "delegate_task": frozenset({
        "tasks", "action", "subagent_id", "message", "goal", "context", "images",
        "max_iterations", "output_schema", "role",
    }),
    "session_role": frozenset({
        "action", "name", "content", "session_id", "title", "cwd", "model",
        "provider", "icon", "icon_hint", "auto_icon",
    }),
    "cronjob_manage": frozenset({
        "action", "job_id", "prompt", "schedule", "name", "repeat", "deliver",
        "failure_deliver", "skills", "paused", "paused_reason", "pinned", "catch_up",
        "wrap_response", "script", "monitor", "no_agent", "context_from", "continuity",
        "enabled_toolsets", "workdir", "timezone", "attach_to_session",
    }),
    "todo_list": frozenset({"todos", "merge"}),
}

_LEASE: contextvars.ContextVar[Any] = contextvars.ContextVar(
    "delegated_mcp_active_lease", default=None,
)
_PLUGINS: dict[str, Any] = {}


def tool_error(tool: str, code: str, *, key: str | None = None) -> str:
    body: dict[str, Any] = {"error": code, "tool": tool}
    if key is not None:
        body["key"] = key
    return json.dumps(body, ensure_ascii=False)


def _plugin(slug: str) -> Any:
    cached = _PLUGINS.get(slug)
    if cached is not None:
        return cached
    package = "hermes_plugins"
    module_name = package + "." + slug.replace("-", "_")
    loaded = sys.modules.get(module_name)
    if loaded is not None and getattr(loaded, "__file__", None):
        _PLUGINS[slug] = loaded
        return loaded
    root = Path(__file__).resolve().parents[2] / "plugins"
    if package not in sys.modules:
        shell = types.ModuleType(package)
        shell.__path__ = [str(root)]
        shell.__package__ = package
        sys.modules[package] = shell
    plugin_dir = root / slug
    spec = importlib.util.spec_from_file_location(
        module_name,
        plugin_dir / "__init__.py",
        submodule_search_locations=[str(plugin_dir)],
    )
    if spec is None or spec.loader is None:
        raise ImportError(f"plugin {slug} is unavailable")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    setattr(sys.modules[package], slug.replace("-", "_"), module)
    _PLUGINS[slug] = module
    return module


def _run(lease: Any, fn: Callable[[], Any]) -> Any:
    return lease.context.copy().run(fn)


def _kept_identity(name: str, args: dict[str, Any]) -> set[str]:
    keep: set[str] = set()
    if name == "intercom":
        keep.add("profile")
    action = args.get("action")
    if name == "session_role":
        if action in {"set", "clear"}:
            keep.add("session_id")
        if action == "create_session":
            keep.add("cwd")
    if name == "session_search" and args.get("around_message_id") is not None:
        keep.add("session_id")
    return keep


def _walk_strings(value: Any) -> list[str]:
    found: list[str] = []
    if isinstance(value, str):
        found.append(value)
    elif isinstance(value, dict):
        for item in value.values():
            found.extend(_walk_strings(item))
    elif isinstance(value, list):
        for item in value:
            found.extend(_walk_strings(item))
    return found


def _secret_flagged(value: str) -> bool:
    if value == "":
        return False
    from agent.redact import redact_sensitive_text

    return redact_sensitive_text(value, force=True) != value


def _prepare(name: str, arguments: Any) -> tuple[dict[str, Any] | None, str | None]:
    if not isinstance(arguments, dict):
        return None, tool_error(name, "invalid_arguments")
    args = dict(arguments)
    keep = _kept_identity(name, args)
    for key in list(args):
        if key in _IDENTITY and key not in keep:
            args.pop(key, None)
    if name in {"session_question_resolve", "session_question_withdraw"}:
        if any(_secret_flagged(text) for text in _walk_strings(args)):
            return None, tool_error(name, "secret_refused")
        if "source" in args and args.get("source") is not None and args.get("source") not in _SETTLE_SOURCES:
            return None, tool_error(name, "invalid_arguments", key="source")
        for key, value in args.items():
            if key not in {"question_id", "source"} and value not in _EMPTY_VALUES:
                return None, tool_error(name, "secret_refused")
        args = {key: value for key, value in args.items() if key in {"question_id", "source"}}
        return args, None
    allowed = _ALLOWLISTS[name]
    for key in args:
        if key not in allowed:
            return None, tool_error(name, "invalid_arguments", key=key)
    return args, None


def _intercom_handle(args: dict[str, Any], session_id: str | None = None, **kwargs: Any) -> str:
    from plugins.intercom import handle

    return handle(args, session_id=session_id)


def _intercom_send(sender: Any, to: Any, message: Any, **kwargs: Any) -> Any:
    from plugins.intercom.route import send

    return send(sender, to, message, **kwargs)


def _intercom_ctx() -> Any:
    """The plugin context ``handle`` already uses for scope and settings."""
    from plugins.intercom import _runtime

    return _runtime.get("ctx")


def _ask_refused() -> str:
    return tool_error("intercom", "unavailable")


def _ask_budget(timeout: Any) -> int:
    if type(timeout) is int and timeout > 0:
        return min(timeout, _ASK_CAP_SECONDS)
    return _ASK_CAP_SECONDS


def _intercom(lease: Any, args: dict[str, Any]) -> str:
    def _body() -> str:
        if args.get("action") == "ask":
            budget = _ask_budget(args.get("timeout"))
            try:
                receipt = _intercom_send(
                    lease.session_id,
                    args.get("to"),
                    args.get("message") or "",
                    ctx=_intercom_ctx(),
                    delivery=args.get("delivery") or "steer",
                    reply_mode="waiting",
                    kind="ask",
                    key=args.get("key"),
                    profile=args.get("profile"),
                    gist=args.get("gist"),
                )
            except Exception as exc:
                logger.debug("delegated_mcp intercom ask failed type=%s", type(exc).__name__)
                return _ask_refused()
            if not isinstance(receipt, dict) or receipt.get("ok") is not True:
                return _ask_refused()
            message_id = receipt.get("message_id")
            request_id = str(message_id) if message_id else secrets.token_hex(8)
            return json.dumps({
                "ok": True,
                "pending": True,
                "request_id": request_id,
                "timeout_seconds": budget,
            })
        return _intercom_handle(args, session_id=lease.session_id)

    return _run(lease, _body)


def _stage_memory(subsystem: str, payload: dict[str, Any], *, summary: str, origin: str) -> dict[str, Any]:
    from tools.write_approval import stage_write

    return stage_write(subsystem, payload, summary=summary, origin=origin)


def _memory(lease: Any, args: dict[str, Any]) -> str:
    from tools.write_approval import MEMORY

    payload = {
        key: args[key]
        for key in ("target", "operations", "action", "content", "old_text", "new_text")
        if key in args
    }

    def _body() -> str:
        receipt = _stage_memory(MEMORY, payload, summary="memory write", origin="foreground")
        return json.dumps(receipt, ensure_ascii=False)

    return _run(lease, _body)


def _load_soul_text() -> str:
    from agent.prompt_builder import load_soul_md

    text = load_soul_md()
    return "" if not text else str(text)


def _load_profile_note(target: str) -> str:
    """Sanitized prompt block from the profile MemoryStore, inside the lease context."""
    from tools.memory_tool import load_on_disk_store

    text = load_on_disk_store().format_for_system_prompt(target)
    return "" if not text else str(text)


def _load_memory_text() -> str:
    return _load_profile_note("memory")


def _load_user_text() -> str:
    return _load_profile_note("user")


def _load_role_text(session_id: str) -> str:
    text = _plugin("session-roles").render_section({"session_id": session_id})
    return "" if not text else str(text)


def _redact_text(text: str) -> str:
    from agent.redact import redact_sensitive_text

    return redact_sensitive_text(str(text))


def _text_section(loader: Callable[[], str]) -> dict[str, Any]:
    try:
        text = loader()
    except Exception as exc:
        logger.debug("delegated_mcp context section failed type=%s", type(exc).__name__)
        return {"unavailable": True}
    if text is None:
        text = ""
    return {"text": _redact_text(str(text))}


def _fit_context(payload: dict[str, Any], max_bytes: int) -> str:
    def _dump() -> str:
        return json.dumps(payload, ensure_ascii=False)

    def _nbytes() -> int:
        return len(_dump().encode("utf-8"))

    payload["truncated"] = False
    if _nbytes() <= max_bytes:
        return _dump()
    payload["truncated"] = True

    def _shrink_one() -> bool:
        for body in payload["sections"].values():
            if not isinstance(body, dict):
                continue
            for key, value in list(body.items()):
                if isinstance(value, str) and value:
                    cut = max(1, len(value) // 2)
                    body[key] = value[:-cut]
                    return True
        return False

    while _nbytes() > max_bytes and _shrink_one():
        pass

    def _drop_one_string() -> bool:
        for body in payload["sections"].values():
            if not isinstance(body, dict):
                continue
            for key, value in list(body.items()):
                if isinstance(value, str):
                    body.pop(key, None)
                    return True
        return False

    while _nbytes() > max_bytes and _drop_one_string():
        pass
    while _nbytes() > max_bytes and payload["sections"]:
        payload["sections"].pop(next(reversed(payload["sections"])))
    raw = _dump()
    if len(raw.encode("utf-8")) > max_bytes:
        payload.clear()
        payload["sections"] = {}
        payload["truncated"] = True
        raw = _dump()
    return raw


def _session_context(lease: Any, args: dict[str, Any]) -> str:
    if "max_bytes" in args:
        max_bytes = args["max_bytes"]
        if type(max_bytes) is not int or not 256 <= max_bytes <= 65536:
            return tool_error("session_context", "invalid_arguments", key="max_bytes")
    else:
        max_bytes = _DEFAULT_MAX_BYTES
    if "sections" in args and args["sections"] is not None:
        names = args["sections"]
        if (
            not isinstance(names, list)
            or any(not isinstance(name, str) or name not in _CONTEXT_SECTIONS for name in names)
        ):
            return tool_error("session_context", "invalid_arguments", key="sections")
    else:
        names = list(_CONTEXT_SECTIONS)

    def _body() -> str:
        sections: dict[str, Any] = {}
        for name in names:
            if name == "identity":
                sections[name] = {
                    "session_id": lease.session_id,
                    "caller_kind": lease.caller_kind,
                    "host_id": lease.host_id,
                    "project": lease.project,
                    "cwd": lease.cwd,
                    "turn_id": lease.turn_id,
                }
            elif name == "workspace":
                sections[name] = {"project": lease.project, "cwd": lease.cwd}
            elif name == "soul":
                sections[name] = _text_section(_load_soul_text)
            elif name == "memory":
                sections[name] = _text_section(_load_memory_text)
            elif name == "user":
                sections[name] = _text_section(_load_user_text)
            elif name == "role":
                sections[name] = _text_section(lambda: _load_role_text(lease.session_id))
        return _fit_context({"sections": sections, "truncated": False}, max_bytes)

    return _run(lease, _body)


def _question_register(args: dict[str, Any], session_id: str | None = None, **kwargs: Any) -> str:
    return _plugin("session-questions")._handle_register(args, session_id=session_id)


def _question_resolve(args: dict[str, Any], session_id: str | None = None, **kwargs: Any) -> str:
    return _plugin("session-questions")._handle_resolve(args, session_id=session_id)


def _question_withdraw(args: dict[str, Any], session_id: str | None = None, **kwargs: Any) -> str:
    return _plugin("session-questions")._handle_withdraw(args, session_id=session_id)


def _questions(lease: Any, args: dict[str, Any], handler: Callable[..., str], tool_name: str) -> str:
    def _body() -> str:
        return handler(args, session_id=lease.session_id)

    return _run(lease, _body)


def _session_search(**kwargs: Any) -> str:
    from tools.session_search_tool import session_search

    return session_search(**kwargs)


def _search(lease: Any, args: dict[str, Any]) -> str:
    session_id = args.get("session_id") if "session_id" in args else None
    # session_search treats "profile/id" as another profile when profile is empty.
    if isinstance(session_id, str) and "/" in session_id:
        return tool_error("session_search", "invalid_arguments", key="session_id")

    def _body() -> str:
        return _session_search(
            query=args.get("query", ""),
            role_filter=args.get("role_filter"),
            limit=args.get("limit"),
            current_session_id=lease.session_id,
            session_id=session_id,
            around_message_id=args.get("around_message_id"),
            window=args.get("window", 5),
            sort=args.get("sort"),
            profile=None,
            detail=args.get("detail", "adaptive"),
            after=args.get("after"),
            before=args.get("before"),
            exclude_session_ids=args.get("exclude_session_ids"),
        )

    return _run(lease, _body)


def _delegate(lease: Any, args: dict[str, Any]) -> str:
    tasks = args.get("tasks")
    if isinstance(tasks, list):
        args = dict(args)
        args["tasks"] = [
            {key: value for key, value in task.items() if key not in _HIDDEN_TASK_FIELDS}
            if isinstance(task, dict) else task
            for task in tasks
        ]
    agent = lease.agent_ref()
    if agent is None:
        return tool_error("delegate_task", "lease_rejected")

    def _body() -> str:
        return agent._dispatch_delegate_task(args)

    return _run(lease, _body)


def _installed_session_roles() -> Any:
    """The session-roles package the process registered, not a second import."""
    try:
        from hermes_cli.plugins import get_plugin_manager

        loaded = get_plugin_manager()._plugins.get("session-roles")
        module = getattr(loaded, "module", None) if loaded is not None else None
        if module is not None:
            return module
    except Exception as exc:
        logger.debug("delegated_mcp session-roles lookup failed type=%s", type(exc).__name__)
    return None


def _require_operator(session_id: str | None) -> str | None:
    module = _installed_session_roles()
    if module is None:
        return "unavailable"
    require = getattr(module, "require_operator", None)
    if not callable(require):
        tool_mod = getattr(module, "tool", None)
        require = getattr(tool_mod, "require_operator", None) if tool_mod is not None else None
    if not callable(require):
        return "unavailable"
    return require(session_id)


def _handle_session_role(args: dict[str, Any], session_id: str | None = None, **kwargs: Any) -> str:
    return _plugin("session-roles").handle_session_role(args, session_id=session_id)


def _operator_gate(lease: Any, tool_name: str) -> str | None:
    if lease.caller_kind != "operator":
        return tool_error(tool_name, "caller_forbidden")
    if _require_operator(lease.session_id):
        return tool_error(tool_name, "caller_forbidden")
    return None


def _session_role(lease: Any, args: dict[str, Any]) -> str:
    def _body() -> str:
        action = args.get("action")
        if action in _ROLE_MUTATIONS:
            refused = _operator_gate(lease, "session_role")
            if refused:
                return refused
        elif action not in _ROLE_READS:
            return tool_error("session_role", "invalid_arguments", key="action")
        return _handle_session_role(args, session_id=lease.session_id)

    return _run(lease, _body)


def _cronjob_handler(args: dict[str, Any], session_id: str | None = None, **kwargs: Any) -> str:
    from tools.cronjob_tools import _cronjob_handler as handler

    return handler(args, session_id=session_id)


def _cron(lease: Any, args: dict[str, Any]) -> str:
    def _body() -> str:
        refused = _operator_gate(lease, "cronjob_manage")
        if refused:
            return refused
        return _cronjob_handler(args, session_id=lease.session_id)

    return _run(lease, _body)


def _todo_tool(todos: Any = None, merge: bool = False, store: Any = None) -> str:
    from tools.todo_tool import todo_tool

    return todo_tool(todos=todos, merge=merge, store=store)


def _todo(lease: Any, args: dict[str, Any]) -> str:
    agent = lease.agent_ref()
    if agent is None:
        return tool_error("todo_list", "lease_rejected")
    store = getattr(agent, "_todo_store", None)
    todos = args.get("todos") if "todos" in args else None
    merge = bool(args.get("merge") or False)

    def _body() -> str:
        return _todo_tool(todos=todos, merge=merge, store=store)

    return _run(lease, _body)


_HANDLERS: dict[str, Callable[[Any, dict[str, Any]], str]] = {
    "intercom": _intercom,
    "memory": _memory,
    "session_context": _session_context,
    "session_question_register": lambda lease, args: _questions(lease, args, _question_register, "session_question_register"),
    "session_question_resolve": lambda lease, args: _questions(lease, args, _question_resolve, "session_question_resolve"),
    "session_question_withdraw": lambda lease, args: _questions(lease, args, _question_withdraw, "session_question_withdraw"),
    "session_search": _search,
    "delegate_task": _delegate,
    "session_role": _session_role,
    "cronjob_manage": _cron,
    "todo_list": _todo,
}


def invoke_session_tool(name: str, arguments: Any, lease: Any) -> str:
    """Run one session tool against ``lease``. The client does not choose identity."""
    if name not in _HANDLERS:
        label = name if isinstance(name, str) else "unknown"
        return tool_error(label, "invalid_arguments")
    if lease is None:
        return tool_error(name, "lease_required")
    prepared, error = _prepare(name, arguments)
    if error:
        return error
    assert prepared is not None
    return _HANDLERS[name](lease, prepared)


def _cron_parameters() -> dict[str, Any]:
    import copy

    from tools.cronjob_tools import CRONJOB_SCHEMA

    parameters = copy.deepcopy(CRONJOB_SCHEMA["parameters"])
    properties = parameters.get("properties") or {}
    for key in ("model", "provider", "base_url"):
        properties.pop(key, None)
    return parameters


def _tool_specs() -> list[tuple[str, str, dict[str, Any]]]:
    from plugins.intercom import _schema as intercom_schema
    from tools.cronjob_tools import CRONJOB_SCHEMA
    from tools.delegate_tool import DELEGATE_TASK_SCHEMA
    from tools.memory_tool import MEMORY_SCHEMA
    from tools.session_search_tool import SESSION_SEARCH_SCHEMA
    from tools.todo_tool import TODO_SCHEMA

    intercom = intercom_schema(False, "the user")
    role = _plugin("session-roles").TOOL_SCHEMA
    questions = _plugin("session-questions")
    from tools.clarify_tool import clarify_question_base_v1

    registered = questions._register_schema(clarify_question_base_v1())
    resolve = questions._RESOLVE_SCHEMA
    withdraw = questions._WITHDRAW_SCHEMA
    return [
        ("intercom", intercom["description"], intercom["parameters"]),
        ("memory", MEMORY_SCHEMA["description"], MEMORY_SCHEMA["parameters"]),
        (
            "session_context",
            "Read session context for this turn. Sections are identity, soul, memory, user, role, and workspace. No path argument.",
            SESSION_CONTEXT_PARAMETERS,
        ),
        ("session_question_register", registered["description"], registered["parameters"]),
        ("session_question_resolve", resolve["description"], resolve["parameters"]),
        ("session_question_withdraw", withdraw["description"], withdraw["parameters"]),
        ("session_search", SESSION_SEARCH_SCHEMA["description"], SESSION_SEARCH_SCHEMA["parameters"]),
        ("delegate_task", DELEGATE_TASK_SCHEMA["description"], DELEGATE_TASK_SCHEMA["parameters"]),
        ("session_role", role["description"], role["parameters"]),
        ("cronjob_manage", CRONJOB_SCHEMA["description"], _cron_parameters()),
        ("todo_list", TODO_SCHEMA["description"], TODO_SCHEMA["parameters"]),
    ]


def register_session_tools(server: Any) -> None:
    """Register the canonical session tools in order. Schemas are not rebuilt."""

    def _make(tool_name: str) -> Callable[..., str]:
        def handler(**arguments: Any) -> str:
            return invoke_session_tool(tool_name, arguments, _LEASE.get())

        handler.__name__ = tool_name
        return handler

    for name, description, parameters in _tool_specs():
        register_passthrough_tool(
            server,
            name=name,
            description=description,
            parameters=parameters,
            handler=_make(name),
        )


def bind_lease(lease: Any) -> contextvars.Token:
    """Bind the lease the registered MCP handlers read. The front calls this."""
    return _LEASE.set(lease)
