# health: allow FILE_LINES -- delegated browser/CUA opt-in bridge adapters live beside the session tools
"""Session-tool adapters for a delegated MCP turn.

Identity (session, caller, profile, host) comes from the turn lease. Client
arguments do not replace it. ``caller_kind`` is the closed set operator,
subagent, fork, cron, and oneshot. A delegation-result wake stays oneshot.
``delegation_result_operator`` may allow only ``session_role`` ``create_session``
after a live ``require_operator`` re-check. Role writes, cron, and secret
capture still require operator. The turn lease is not a prompt field. Errors
use a public code and do not include the lease token, a bearer, or a raw secret.
"""

from __future__ import annotations

from collections import Counter
import base64
import binascii
import contextlib
import contextvars
import importlib
import importlib.util
import json
import logging
import os
import secrets
import sys
import threading
import time
import types
from pathlib import Path
from typing import Any, Callable

from agent.transports.delegated_image_store import (
    DELEGATED_IMAGE_MAX_BYTES,
    allowed_image_roots,
    image_file_eligible,
    image_file_mime,
    persist_delegated_image,
)
from agent.transports.mcp_schema import register_passthrough_tool
from tools.user_device.remote_nodes import (
    REMOTE_NODE_MCP_TOOLS,
    tool_specs as remote_node_tool_specs,
)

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
    "model_policy",
    "cronjob_manage",
    "todo_list",
    "tool_search",
    "tool_describe",
    "tool_call",
)

# Opt-in stdio tools. Not part of SESSION_TOOL_NAMES, so remote HTTP never lists them.
OPT_IN_STDIO_SESSION_TOOLS = (
    "secret_capture",
    "remote_machines",
    "remote_exec",
    "remote_read_file",
    "remote_write_file",
    "remote_patch",
    "remote_search_files",
    "remote_process",
    "browser_exec",
    "browser_vault",
    "browser_cdp",
    "browser_dialog",
    "computer_use",
)

BROWSER_BASE_MCP_TOOLS = frozenset({"browser_exec", "browser_vault"})
BROWSER_CDP_MCP_TOOLS = frozenset({"browser_cdp", "browser_dialog"})
BROWSER_MCP_TOOLS = BROWSER_BASE_MCP_TOOLS | BROWSER_CDP_MCP_TOOLS
COMPUTER_USE_MCP_TOOLS = frozenset({"computer_use"})
WEB_CUA_MCP_TOOLS = BROWSER_MCP_TOOLS | COMPUTER_USE_MCP_TOOLS
WEB_CUA_MCP_TOOL_ORDER = (
    "browser_exec",
    "browser_vault",
    "browser_cdp",
    "browser_dialog",
    "computer_use",
)
_VAULT_ACTIONS = frozenset({"list", "fill", "enter_code", "save_login", "unlock"})
_DELIVERED_MULTIMODAL_JSON_LIMIT = 3800

_SECRET_CAPTURE_DESCRIPTION = (
    "Ask the operator to type one masked secret. You never see the value. "
    "kind is secret_env (stored in the profile .env for Hermes-side use, not passed "
    "into this delegated runtime's child shell unless an operator explicitly allows "
    "the name) or secret_file (saved to a new file under the session directory). "
    "Pass one question saying what the secret is for. Do not ask the operator to paste it into chat."
)
_SECRET_CAPTURE_PARAMETERS: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "kind": {"type": "string", "enum": ["secret_env", "secret_file"]},
        "name": {"type": "string"},
        "question": {"type": "string"},
        "path": {"type": "string"},
        "access": {"type": "string", "enum": ["private", "standard"]},
        "group": {"type": "string"},
    },
    "required": ["kind", "name", "question"],
}
_RESERVED_ENV_EXACT = frozenset({
    "PATH", "IFS", "ENV", "BASH_ENV", "PROMPT_COMMAND", "SHELL", "HOME", "USER",
    "LOGNAME", "TMPDIR", "NODE_OPTIONS", "PERL5OPT", "RUBYOPT", "REQUESTS_CA_BUNDLE",
    "CURL_CA_BUNDLE", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
    "OPENAI_BASE_URL", "ANTHROPIC_BASE_URL", "OPENROUTER_BASE_URL",
})
_RESERVED_ENV_PREFIXES = (
    "HERMES_", "LD_", "DYLD_", "PYTHON", "XDG_", "GIT_", "SSH_", "SSL_CERT_",
    "GATEWAY_RELAY_",
)
_SECRET_RATE_PER_TURN = 1
_SECRET_RATE_PER_HOUR = 3
_SECRET_RATE_WINDOW_S = 3600.0
_SECRET_CONTROLS: contextvars.ContextVar[Any] = contextvars.ContextVar(
    "delegated_secret_call_controls", default=None,
)
_secret_rate_lock = threading.Lock()
_secret_turn_used: dict[tuple[str, str], str] = {}
_secret_hour_stamps: dict[tuple[str, str], list[float]] = {}
_secret_refusals: dict[tuple[str, str], list[tuple[str, float]]] = {}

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
_WILDCARD_SEARCH_QUERIES = frozenset({"*", "list"})
_MAX_DELEGATED_SEARCH_QUERIES = 7
_MAX_DELEGATED_DESCRIBE_NAMES = 10
_MAX_DELEGATED_TOOL_CALLS = 10

_TOOL_SEARCH_DESCRIPTION = (
    "Search connected Hermes MCP server (mcp__*) and hosted connector (connectors__*) "
    "tools by keyword. Pass one query per capability (e.g. ['linear list issues']), "
    "or ['*'] / ['list'] to list available MCP servers. Returns matching tool names, "
    "descriptions, and available_sources. Call tool_describe for full schemas, then "
    "tool_call to invoke."
)
_TOOL_SEARCH_PARAMETERS: dict[str, Any] = {
    "type": "object",
    "properties": {
        "queries": {
            "type": "array",
            "items": {"type": "string"},
            "minItems": 1,
            "description": "Keyword queries per capability, or ['*'] / ['list'] to list available servers.",
        },
        "limit": {
            "type": "integer",
            "minimum": 1,
            "maximum": 50,
            "description": "Max matches per query (default 5).",
        },
    },
    "required": ["queries"],
}

_TOOL_DESCRIBE_DESCRIPTION = (
    "Load full JSON parameter schemas for MCP (mcp__*) or hosted connector "
    "(connectors__*) tools returned by tool_search. Batch multiple names in one call."
)
_TOOL_DESCRIBE_PARAMETERS: dict[str, Any] = {
    "type": "object",
    "properties": {
        "names": {
            "type": "array",
            "items": {"type": "string"},
            "minItems": 1,
            "description": "Exact MCP or connector tool names returned by tool_search.",
        },
    },
    "required": ["names"],
}

_TOOL_CALL_DESCRIPTION = (
    "Invoke one or more connected Hermes MCP (mcp__*) or hosted connector "
    "(connectors__*) tools via calls=[{name, arguments}, ...]. Arguments must match "
    "tool_describe schemas. Core shell, file, browser, and desktop tools are not "
    "available through this bridge."
)
_TOOL_CALL_PARAMETERS: dict[str, Any] = {
    "type": "object",
    "properties": {
        "calls": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "name": {
                        "type": "string",
                        "description": "Exact MCP (mcp__*) or connector (connectors__*) tool name.",
                    },
                    "arguments": {
                        "type": "object",
                        "description": "Arguments matching the tool schema.",
                    },
                },
                "required": ["name", "arguments"],
            },
            "minItems": 1,
            "description": "One or more MCP or connector tool invocations.",
        },
    },
    "required": ["calls"],
}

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
        "max_iterations", "output_schema", "role", "allowed_machines",
    }),
    "session_role": frozenset({
        "action", "name", "content", "session_id", "title", "cwd", "model",
        "provider", "icon", "icon_hint", "auto_icon",
    }),
    "model_policy": frozenset({"action", "role"}),
    "cronjob_manage": frozenset({
        "action", "job_id", "prompt", "schedule", "name", "repeat", "deliver",
        "failure_deliver", "skills", "paused", "paused_reason", "pinned", "catch_up",
        "wrap_response", "script", "monitor", "no_agent", "context_from", "continuity",
        "enabled_toolsets", "workdir", "timezone", "attach_to_session",
    }),
    "todo_list": frozenset({"todos", "merge"}),
    "tool_search": frozenset({"queries", "limit"}),
    "tool_describe": frozenset({"names"}),
    "tool_call": frozenset({"calls"}),
    "secret_capture": frozenset({"kind", "name", "question", "path", "access", "group"}),
    "remote_machines": frozenset(),
    "remote_exec": frozenset({"machine", "shell_command", "cwd", "timeout", "background"}),
    "remote_read_file": frozenset({"machine", "path", "offset", "limit"}),
    "remote_write_file": frozenset({"machine", "path", "content"}),
    "remote_patch": frozenset({
        "machine", "path", "mode", "old_string", "new_string", "replace_all", "patch",
    }),
    "remote_search_files": frozenset({"machine", "pattern", "target", "path", "file_glob", "limit"}),
    "remote_process": frozenset({
        "action", "machine", "process_id", "timeout", "offset", "limit",
    }),
    "browser_exec": frozenset({"code", "session", "timeout_s"}),
    "browser_vault": frozenset({"action", "handle", "backend", "label", "target"}),
    "browser_cdp": frozenset({"method", "params", "target_id", "frame_id", "timeout"}),
    "browser_dialog": frozenset({"action", "prompt_text", "dialog_id"}),
    "computer_use": frozenset({
        "action", "mode", "app", "pid", "window_id", "element", "coordinate", "button",
        "modifiers", "from_element", "to_element", "from_coordinate", "to_coordinate",
        "direction", "amount", "value", "text", "keys", "seconds", "raise_window",
        "delivery_mode", "bring_to_front", "steps", "capture_after", "code",
    }),
}

_LEASE: contextvars.ContextVar[Any] = contextvars.ContextVar(
    "delegated_mcp_active_lease", default=None,
)
_PLUGINS: dict[str, Any] = {}


def tool_error(
    tool: str,
    code: str,
    *,
    key: str | None = None,
    message: str | None = None,
) -> str:
    body: dict[str, Any] = {"error": code, "tool": tool}
    if key is not None:
        body["key"] = key
    if message is not None:
        body["message"] = message
    return json.dumps(body, ensure_ascii=False)


def _plugin(slug: str) -> Any:
    package = "hermes_plugins"
    module_name = package + "." + slug.replace("-", "_")
    loaded = sys.modules.get(module_name)
    if loaded is not None and getattr(loaded, "__file__", None):
        _PLUGINS[slug] = loaded
        return loaded
    cached = _PLUGINS.get(slug)
    if cached is not None:
        return cached
    from hermes_cli._startup_fast import project_root_str

    root = Path(project_root_str()) / "plugins"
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
    """Run *fn* in the lease's context with its captured prompt callbacks installed.

    Prompt callbacks are thread-local (``threading.local``) in the unlock and
    terminal approval modules, so a plain context copy drops them on a worker
    thread. Install them, and always restore (or clear to ``None``) in
    ``finally`` so a reused worker never leaks one session's callbacks.
    """
    callbacks = tuple(getattr(lease, "thread_callbacks", ()) or ())
    try:
        from tools.context import prompt_callback_accessors

        accessors = tuple(prompt_callback_accessors())
    except Exception:  # health: allow BLE001 -- a missing accessor table still clears installed setters
        logger.debug("delegated_mcp prompt callback accessors unavailable", exc_info=True)
        accessors = ()
    prior: list[tuple[Callable[[Any], None], Any]] = []
    for getter, setter in accessors:
        try:
            prior.append((setter, getter()))
        except Exception:  # health: allow BLE001 -- an unreadable prior callback restores as None
            logger.debug("delegated_mcp prior prompt callback read failed", exc_info=True)
            prior.append((setter, None))
    try:
        # Always clear every accessor first: a lease captures only the callbacks
        # that were installed when it was issued (``capture_thread_callbacks``
        # omits ``None``), so a partial tuple must not inherit another session's
        # callbacks from a reused worker thread.
        for _getter, setter in accessors:
            try:
                setter(None)
            except Exception:  # health: allow BLE001 -- clearing a stale callback is best-effort
                logger.debug("delegated_mcp stale prompt callback clear failed", exc_info=True)
        for setter, callback in callbacks:
            try:
                setter(callback)
            except Exception:  # health: allow BLE001 -- one callback failure stays fail-closed for the rest
                logger.debug("delegated_mcp prompt callback install failed", exc_info=True)
        return lease.context.copy().run(fn)
    finally:
        if prior:
            for setter, value in prior:
                try:
                    setter(value)
                except Exception:  # health: allow BLE001 -- restore is best-effort after a tool result
                    logger.debug("delegated_mcp prompt callback restore failed", exc_info=True)
        else:
            for setter, _callback in callbacks:
                try:
                    setter(None)
                except Exception:  # health: allow BLE001 -- clearing installed callbacks is best-effort
                    logger.debug("delegated_mcp prompt callback clear failed", exc_info=True)


@contextlib.contextmanager
def _lease_remote_scope(lease: Any):
    from tools.user_device.remote_policy import CALLER_KINDS, remote_node_scope

    kind = getattr(lease, "caller_kind", None)
    if kind not in CALLER_KINDS:
        kind = "unknown"
    allowed = getattr(lease, "allowed_machines", None)
    with remote_node_scope(caller_kind=kind, allowed_machines=frozenset(allowed or ())) as scope:
        yield scope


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


def _question_secret_field(args: dict[str, Any]) -> str | None:
    """The first inline-secret field a delegated question must not carry.

    ``session_question_register`` is a generic, non-secret surface. Inline
    secret capture has its own provenance, confirmation, rate-limit, name
    reservation, and child-shell isolation rules; letting a delegated model
    ask the Questions pane for ``secret.capture`` through this tool would
    bypass all of them. The schema still advertises ``secret_kind``/``secret_facts``
    for clients that share the plugin schema, so reject them here.
    """
    questions = args.get("questions")
    if not isinstance(questions, list):
        return None
    for index, item in enumerate(questions):
        if not isinstance(item, dict):
            continue
        for field in ("secret_kind", "secret_facts"):
            if field in item and item[field] is not None:
                return f"questions[{index}].{field}"
    return None


_HARNESS_METADATA = frozenset({"toolSummary"})


def _strip_harness_metadata(
    args: dict[str, Any], *, allowed: frozenset[str] = frozenset()
) -> None:
    for key in _HARNESS_METADATA:
        if key in allowed:
            continue
        if key in args and (isinstance(args[key], str) or args[key] is None):
            args.pop(key, None)


def _inline_capture_available_for_lease(lease: Any) -> bool:
    if lease is None:
        return False
    if getattr(lease, "host_id", None) != "stdio":
        return False
    if getattr(lease, "caller_kind", None) != "operator":
        return False
    try:
        return _run(lease, is_inline_secret_capture_enabled) is True
    except Exception:  # health: allow BLE001 -- best-effort hint selection stays closed on failure
        logger.debug("delegated inline secret capture hint check failed", exc_info=True)
        return False


def _question_secret_refusal(blocked: str, lease: Any = None) -> str:
    if _inline_capture_available_for_lease(lease):
        message = (
            "session_question_register does not support secret_kind or secret_facts on "
            "delegated runtimes. Call secret_capture instead for inline masked entry. "
            "Never drop secret_kind to register a plain question and never ask for secrets in chat."
        )
    else:
        message = (
            "session_question_register does not support secret_kind or secret_facts on "
            "delegated runtimes. Inline secret capture is not enabled here; ask the operator "
            "to configure the secret out-of-band (for example in the profile .env or a secret file). "
            "Never drop secret_kind to register a plain question and never ask for secrets in chat."
        )
    return tool_error("session_question_register", "invalid_arguments", key=blocked, message=message)


def _prepare(
    name: str, arguments: Any, *, lease: Any = None,
) -> tuple[dict[str, Any] | None, str | None]:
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
        _strip_harness_metadata(args, allowed=frozenset({"question_id", "source"}))
        if "source" in args and args.get("source") is not None and args.get("source") not in _SETTLE_SOURCES:
            return None, tool_error(name, "invalid_arguments", key="source")
        for key, value in args.items():
            if key not in {"question_id", "source"} and value not in _EMPTY_VALUES:
                return None, tool_error(name, "secret_refused")
        args = {key: value for key, value in args.items() if key in {"question_id", "source"}}
        return args, None
    if name == "session_question_register":
        blocked = _question_secret_field(args)
        if blocked is not None:
            return None, _question_secret_refusal(blocked, lease)
        if any(_secret_flagged(text) for text in _walk_strings(args)):
            return None, tool_error(name, "secret_refused")
    allowed = _ALLOWLISTS[name]
    _strip_harness_metadata(args, allowed=allowed)
    for key in args:
        if key not in allowed:
            return None, tool_error(name, "invalid_arguments", key=key)
    return args, None


def _intercom_plugin() -> Any:
    """Resolve the live PluginManager-loaded intercom module when available."""
    loaded = sys.modules.get("hermes_plugins.intercom")
    if loaded is not None and callable(getattr(loaded, "handle", None)):
        runtime = getattr(loaded, "_runtime", None)
        if isinstance(runtime, dict) and runtime.get("ctx") is not None:
            return loaded
        if "plugins.intercom" not in sys.modules:
            return loaded
    return importlib.import_module("plugins.intercom")


def _intercom_handle(args: dict[str, Any], session_id: str | None = None, **kwargs: Any) -> str:
    return _intercom_plugin().handle(args, session_id=session_id)


def _intercom_send(sender: Any, to: Any, message: Any, **kwargs: Any) -> Any:
    mod = _intercom_plugin()
    route_name = f"{mod.__name__}.route"
    route = sys.modules.get(route_name) or importlib.import_module(route_name)
    return route.send(sender, to, message, **kwargs)


def _intercom_ctx() -> Any:
    """The plugin context ``handle`` already uses for scope and settings."""
    runtime = getattr(_intercom_plugin(), "_runtime", None)
    return runtime.get("ctx") if isinstance(runtime, dict) else None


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


def _memory_forbidden(lease: Any) -> str | None:
    if lease.caller_kind == "subagent":
        return tool_error("memory", "caller_forbidden")
    agent = lease.agent_ref()
    if agent is None:
        return None
    enabled_toolsets, disabled_toolsets = _agent_toolsets(agent)
    if enabled_toolsets is not None or disabled_toolsets:
        from tools.toolsets import _select_tool_names

        if "memory" not in _select_tool_names(enabled_toolsets, disabled_toolsets, quiet_mode=True):
            return tool_error("memory", "caller_forbidden")
    return None


def _memory_tool(**kwargs: Any) -> str:
    from approval.write_approval import suppress_inline_prompt
    from tools.memory_tool import load_on_disk_store, memory_tool

    with suppress_inline_prompt():
        return memory_tool(store=load_on_disk_store(), **kwargs)


def _memory(lease: Any, args: dict[str, Any]) -> str:
    if (refused := _memory_forbidden(lease)) is not None:
        return refused

    def _body() -> str:
        return _memory_tool(
            action=args.get("action", ""),
            target=args.get("target"),
            content=args.get("content"),
            old_text=args.get("old_text"),
            new_text=args.get("new_text"),
            operations=args.get("operations"),
        )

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


def _role_plugin() -> Any:
    """The unified projects plugin when loaded, else a legacy injected session-roles module."""
    if "projects" in _PLUGINS or sys.modules.get("hermes_plugins.projects"):
        return _plugin("projects")
    if "session-roles" in _PLUGINS or sys.modules.get("hermes_plugins.session_roles"):
        return _plugin("session-roles")
    try:
        return _plugin("projects")
    except Exception:  # health: allow BLE001 -- legacy fallback covers an injected session-roles module
        return _plugin("session-roles")


def _role_attr(module: Any, name: str) -> Any:
    found = getattr(module, name, None)
    if found is None:
        tool_mod = getattr(module, "tool", None)
        found = getattr(tool_mod, name, None) if tool_mod is not None else None
    return found


def _load_role_text(session_id: str) -> str:
    renderer = _role_attr(_role_plugin(), "render_section")
    if not callable(renderer):
        raise AttributeError("session role render_section is unavailable")
    text = renderer({"session_id": session_id})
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
    # Defense in depth: ``_prepare`` already rejects inline-secret fields, but a
    # future caller reaching this handler directly must not reopen the bypass.
    blocked = _question_secret_field(args)
    if blocked is not None:
        return _question_secret_refusal(blocked)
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


def _clamp_delegated_machines(lease: Any, args: dict[str, Any]) -> tuple[dict[str, Any] | None, str | None]:
    raw = args.get("allowed_machines")
    if raw is None:
        return args, None
    if not isinstance(raw, list) or not all(isinstance(item, str) for item in raw):
        return None, tool_error("delegate_task", "invalid_arguments", key="allowed_machines")
    if any(item.strip() == "*" for item in raw):
        return None, tool_error("delegate_task", "invalid_arguments", key="allowed_machines")
    parent = frozenset(getattr(lease, "allowed_machines", None) or ())
    clamped = frozenset(item.strip() for item in raw if item.strip()) & parent
    args = dict(args)
    args["allowed_machines"] = sorted(clamped)
    return args, None


def _delegate(lease: Any, args: dict[str, Any]) -> str:
    tasks = args.get("tasks")
    if isinstance(tasks, list):
        args = dict(args)
        args["tasks"] = [
            {key: value for key, value in task.items() if key not in _HIDDEN_TASK_FIELDS}
            if isinstance(task, dict) else task
            for task in tasks
        ]
    args, err = _clamp_delegated_machines(lease, args)
    if err is not None or args is None:
        return err or tool_error("delegate_task", "invalid_arguments")
    agent = lease.agent_ref()
    if agent is None:
        return tool_error("delegate_task", "lease_rejected")

    def _body() -> str:
        with _lease_remote_scope(lease):
            return agent._dispatch_delegate_task(args)

    return _run(lease, _body)


def _installed_session_roles() -> Any:
    """The projects package the process registered (or legacy session-roles), not a second import."""
    try:
        from hermes_cli.plugins import get_plugin_manager

        plugins = get_plugin_manager()._plugins
        for slug in ("projects", "session-roles"):
            loaded = plugins.get(slug)
            module = getattr(loaded, "module", None) if loaded is not None else None
            if module is not None and callable(_role_attr(module, "require_operator")):
                return module
    except Exception as exc:
        logger.debug("delegated_mcp session-roles lookup failed type=%s", type(exc).__name__)
    return None


def _role_context_probe() -> Any:
    """The current turn's context facts for the installed role gate (fail-closed defaults)."""
    try:
        from hermes_cli.plugin_session import (
            fork_origin,
            in_delegated_child,
            session_source,
            turn_origin,
        )

        class _Probe:
            def in_delegated_child(self) -> bool:
                return bool(in_delegated_child())

            def fork_origin(self) -> str:
                return str(fork_origin() or "")

            def current_cron_execution(self) -> Any:
                try:
                    from cron.execution_identity import current_cron_execution

                    return current_cron_execution()
                except Exception:  # health: allow BLE001 -- unavailable identity keeps the gate open
                    return None

            def turn_origin(self) -> Any:
                return turn_origin()

            def session_source(self) -> str:
                return str(session_source() or "")

        return _Probe()
    except Exception:  # health: allow BLE001 -- a missing probe keeps the gate's structural checks
        return None


def _require_operator(
    session_id: str | None, *, allow_delegation_result: bool = False
) -> str | None:
    module = _installed_session_roles()
    if module is None:
        return "unavailable"
    require = _role_attr(module, "require_operator")
    if not callable(require):
        return "unavailable"
    probe = _role_context_probe()
    if allow_delegation_result:
        for kwargs in (
            {"allow_delegation_result": True, "probe": probe},
            {"allow_delegation_result": True},
        ):
            try:
                return require(session_id, **kwargs)
            except TypeError:
                continue
        return "unavailable"
    for kwargs in ({"probe": probe}, {}):
        try:
            return require(session_id, **kwargs)
        except TypeError:
            continue
    return "unavailable"


def _handle_session_role(args: dict[str, Any], session_id: str | None = None, **kwargs: Any) -> str:
    handler = _role_attr(_role_plugin(), "handle_session_role")
    if not callable(handler):
        raise AttributeError("session role handler is unavailable")
    probe = _role_context_probe()
    for options in ({"probe": probe}, {}):
        try:
            return handler(args, session_id=session_id, **options)
        except TypeError:
            continue
    return handler(args, session_id=session_id)


def _handle_model_policy(args: dict[str, Any], session_id: str | None = None, **kwargs: Any) -> str:
    return _plugin("model-routing").handle_model_policy(args, session_id=session_id)


def _model_policy(lease: Any, args: dict[str, Any]) -> str:
    """Read-only policy view under the lease's profile context."""

    def _body() -> str:
        try:
            return _handle_model_policy(args, session_id=lease.session_id)
        except Exception:  # health: allow BLE001 -- unavailable becomes a clean public error
            logger.debug("delegated model_policy unavailable", exc_info=True)
            return tool_error("model_policy", "unavailable")

    return _run(lease, _body)


def _operator_gate(lease: Any, tool_name: str) -> str | None:
    if lease.caller_kind != "operator":
        return tool_error(tool_name, "caller_forbidden")
    if _require_operator(lease.session_id):
        return tool_error(tool_name, "caller_forbidden")
    return None


def _delegation_result_create_allowed(lease: Any) -> bool:
    """Opt-in only. A missing or false flag stays closed, including on old leases.

    ``caller_kind`` must still be ``oneshot``. The live re-check requires a
    persisted dm/private row. A missing row fails closed.
    """
    if getattr(lease, "delegation_result_operator", False) is not True:
        return False
    if getattr(lease, "caller_kind", None) != "oneshot":
        return False
    return _require_operator(lease.session_id, allow_delegation_result=True) is None


def _session_role(lease: Any, args: dict[str, Any]) -> str:
    def _body() -> str:
        action = args.get("action")
        if action in _ROLE_MUTATIONS:
            refused = _operator_gate(lease, "session_role")
            if refused and not (
                action == "create_session" and _delegation_result_create_allowed(lease)
            ):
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


def _agent_toolsets(agent: Any) -> tuple[list[str] | None, list[str] | None]:
    enabled = getattr(agent, "enabled_toolsets", None)
    disabled = getattr(agent, "disabled_toolsets", None)
    return enabled, disabled


def _is_delegated_bridge_tool(name: Any) -> bool:
    if not isinstance(name, str) or not name:
        return False
    if name.startswith("mcp__"):
        return True
    from tools.connectors import CONNECTOR_BATCH_SENTINEL, is_connector_name

    return is_connector_name(name) and name != CONNECTOR_BATCH_SENTINEL


def _get_session_tool_defs(
    enabled_toolsets: list[str] | None,
    disabled_toolsets: list[str] | None,
) -> list[dict[str, Any]]:
    from tools.schemas import get_tool_definitions

    return (
        get_tool_definitions(
            enabled_toolsets=enabled_toolsets,
            disabled_toolsets=disabled_toolsets,
            quiet_mode=True,
            skip_tool_search_assembly=True,
        )
        or []
    )


def _handle_function_call(function_name: str, function_args: dict[str, Any], **kwargs: Any) -> str:
    from tools.calls import handle_function_call

    return handle_function_call(function_name, function_args, **kwargs)


def _scope_bridge_defs(
    raw_defs: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], bool]:
    """Filter session tool definitions down to MCP and hosted connector scope.

    ``dispatch_defs`` keeps ``manage_connections`` solely as the scope signal
    read by ``tools.connectors.search.connections_in_scope``; callers strip it
    from any output so non-MCP/non-connector tools are never exposed.
    """
    from tools.tool_search_catalog import _fn

    mcp_only: list[dict[str, Any]] = []
    manage_def: dict[str, Any] | None = None
    for td in raw_defs:
        if not isinstance(td, dict):
            continue
        name = _fn(td).get("name", "")
        if _is_delegated_bridge_tool(name):
            mcp_only.append(td)
        elif name == "manage_connections" and manage_def is None:
            manage_def = td
    has_connectors = manage_def is not None
    dispatch_defs = mcp_only + ([manage_def] if manage_def is not None else [])
    return mcp_only, dispatch_defs, has_connectors


def _available_sources_from_catalog(catalog: list[Any]) -> list[dict[str, Any]]:
    from tools.tool_search_catalog import _listing_group_label

    counts: Counter[str] = Counter()
    for entry in catalog:
        source_name = getattr(entry, "source_name", "") or ""
        if source_name:
            label = _listing_group_label(source_name)
        else:
            name = getattr(entry, "name", "") or ""
            parts = name.split("__", 2)
            label = parts[1] if name.startswith("mcp__") and len(parts) == 3 and parts[1] else "other"
        counts[label] += 1
    return [{"name": name, "tool_count": counts[name]} for name in sorted(counts)]


def _normalize_string_list(raw: Any, *, max_items: int, dedupe: bool) -> list[str] | None:
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, list):
        return None
    out: list[str] = []
    for item in raw:
        if not isinstance(item, str):
            return None
        text = item.strip()
        if text and (not dedupe or text not in out):
            out.append(text)
    if not out or len(out) > max_items:
        return None
    return out


def _parse_json_maybe(raw: Any) -> Any:
    if not isinstance(raw, str):
        return raw
    try:
        return json.loads(raw)
    except ValueError:
        return raw


def _bridge_call_ref(lease: Any) -> Any:
    from tools.managed_gateway_identity import CallRef

    turn_id = getattr(lease, "turn_id", None)
    return CallRef(turn_id=turn_id, tool_call_id=None) if turn_id else None


def _tool_search(lease: Any, args: dict[str, Any]) -> str:
    agent = lease.agent_ref()
    if agent is None:
        return tool_error("tool_search", "lease_rejected")
    queries = _normalize_string_list(
        args.get("queries"), max_items=_MAX_DELEGATED_SEARCH_QUERIES, dedupe=False,
    )
    if queries is None:
        return tool_error("tool_search", "invalid_arguments", key="queries")
    raw_limit = args.get("limit")
    if raw_limit is not None and (
        isinstance(raw_limit, bool) or not isinstance(raw_limit, int) or raw_limit < 1 or raw_limit > 50
    ):
        return tool_error("tool_search", "invalid_arguments", key="limit")

    enabled_toolsets, disabled_toolsets = _agent_toolsets(agent)

    def _body() -> str:
        from tools.connectors import is_connector_name
        from tools.deferral import _deferrable_in, build_catalog, dispatch_tool_search

        raw_defs = _get_session_tool_defs(enabled_toolsets, disabled_toolsets)
        mcp_only_defs, dispatch_defs, _has_connectors = _scope_bridge_defs(raw_defs)
        catalog = build_catalog(_deferrable_in(mcp_only_defs))
        available_sources = _available_sources_from_catalog(catalog)

        wildcard_positions = {
            idx for idx, query in enumerate(queries) if query.lower() in _WILDCARD_SEARCH_QUERIES
        }
        real_queries = [query for idx, query in enumerate(queries) if idx not in wildcard_positions]

        if not real_queries:
            payload: dict[str, Any] = {
                "queries": queries,
                "total_available": len(catalog),
                "available_sources": available_sources,
                "results": [
                    {"query": query, "matches": [], "available_sources": available_sources}
                    for query in queries
                ],
                "tools": {},
            }
            return json.dumps(payload, ensure_ascii=False)

        search_args: dict[str, Any] = {"queries": real_queries}
        if raw_limit is not None:
            search_args["limit"] = raw_limit
        raw_result = dispatch_tool_search(
            search_args,
            current_tool_defs=dispatch_defs,
            call=_bridge_call_ref(lease),
        )
        parsed = _parse_json_maybe(raw_result)
        if not isinstance(parsed, dict) or "results" not in parsed:
            return raw_result if isinstance(raw_result, str) else json.dumps(parsed, ensure_ascii=False)

        raw_tools_val = parsed.get("tools")
        raw_tools: dict[str, Any] = raw_tools_val if isinstance(raw_tools_val, dict) else {}
        tools_map = {
            name: record for name, record in raw_tools.items() if _is_delegated_bridge_tool(name)
        }
        real_results_val = parsed.get("results")
        real_results: list[Any] = real_results_val if isinstance(real_results_val, list) else []
        real_iter = iter(real_results)
        merged_results: list[dict[str, Any]] = []
        for idx, query in enumerate(queries):
            if idx in wildcard_positions:
                merged_results.append({
                    "query": query,
                    "matches": [],
                    "available_sources": available_sources,
                })
                continue
            group = next(real_iter, None)
            if not isinstance(group, dict):
                group = {"query": query, "matches": []}
            matches = [
                match for match in (group.get("matches") or []) if _is_delegated_bridge_tool(match)
            ]
            cleaned = dict(group)
            cleaned["matches"] = matches
            if "available_sources" in cleaned or (not matches and available_sources):
                cleaned["available_sources"] = available_sources
            merged_results.append(cleaned)

        remote_count = sum(1 for name in tools_map if is_connector_name(name))
        parsed["queries"] = queries
        parsed["total_available"] = len(catalog) + remote_count
        parsed["available_sources"] = available_sources
        parsed["results"] = merged_results
        parsed["tools"] = tools_map
        return json.dumps(parsed, ensure_ascii=False)

    return _run(lease, _body)


def _tool_describe(lease: Any, args: dict[str, Any]) -> str:
    agent = lease.agent_ref()
    if agent is None:
        return tool_error("tool_describe", "lease_rejected")
    names = _normalize_string_list(
        args.get("names"), max_items=_MAX_DELEGATED_DESCRIBE_NAMES, dedupe=True,
    )
    if names is None:
        return tool_error("tool_describe", "invalid_arguments", key="names")

    enabled_toolsets, disabled_toolsets = _agent_toolsets(agent)

    def _body() -> str:
        from tools.deferral import dispatch_tool_describe

        allowed = [name for name in names if _is_delegated_bridge_tool(name)]
        refused = [name for name in names if not _is_delegated_bridge_tool(name)]
        refused_errors = {
            name: f"'{name}' is not an MCP or hosted connector tool and cannot be described through this bridge."
            for name in refused
        }
        if not allowed:
            return json.dumps({"tools": {}, "errors": refused_errors}, ensure_ascii=False)

        raw_defs = _get_session_tool_defs(enabled_toolsets, disabled_toolsets)
        _mcp_only_defs, dispatch_defs, _has_connectors = _scope_bridge_defs(raw_defs)
        raw_result = dispatch_tool_describe(
            {"names": allowed},
            current_tool_defs=dispatch_defs,
            call=_bridge_call_ref(lease),
        )
        parsed = _parse_json_maybe(raw_result)
        if not isinstance(parsed, dict):
            return raw_result if isinstance(raw_result, str) else json.dumps(parsed, ensure_ascii=False)
        raw_tools_val = parsed.get("tools")
        raw_tools: dict[str, Any] = raw_tools_val if isinstance(raw_tools_val, dict) else {}
        parsed["tools"] = {
            name: spec for name, spec in raw_tools.items() if _is_delegated_bridge_tool(name)
        }
        if refused_errors:
            raw_errors_val = parsed.get("errors")
            errors: dict[str, Any] = dict(raw_errors_val) if isinstance(raw_errors_val, dict) else {}
            errors.update(refused_errors)
            parsed["errors"] = errors
        return json.dumps(parsed, ensure_ascii=False)

    return _run(lease, _body)


def _parse_tool_call_entries(args: dict[str, Any]) -> tuple[list[tuple[str, dict[str, Any]]] | None, str | None]:
    raw_calls = args.get("calls")
    if not isinstance(raw_calls, list) or not raw_calls or len(raw_calls) > _MAX_DELEGATED_TOOL_CALLS:
        return None, "calls"
    entries: list[tuple[str, dict[str, Any]]] = []
    for idx, item in enumerate(raw_calls):
        if not isinstance(item, dict):
            return None, f"calls[{idx}]"
        extra = sorted(set(item) - {"name", "arguments"})
        if extra:
            return None, f"calls[{idx}].{extra[0]}"
        raw_name = item.get("name")
        if not isinstance(raw_name, str) or not raw_name.strip():
            return None, f"calls[{idx}].name"
        name = raw_name.strip()
        raw_args = item.get("arguments")
        if raw_args is None or (isinstance(raw_args, str) and not raw_args.strip()):
            call_args: dict[str, Any] = {}
        elif isinstance(raw_args, str):
            try:
                parsed_args = json.loads(raw_args)
            except ValueError:
                return None, f"calls[{idx}].arguments"
            if not isinstance(parsed_args, dict):
                return None, f"calls[{idx}].arguments"
            call_args = parsed_args
        elif isinstance(raw_args, dict):
            call_args = dict(raw_args)
        else:
            return None, f"calls[{idx}].arguments"
        entries.append((name, call_args))
    return entries, None


def _tool_call(lease: Any, args: dict[str, Any]) -> str:
    agent = lease.agent_ref()
    if agent is None:
        return tool_error("tool_call", "lease_rejected")
    entries, err_key = _parse_tool_call_entries(args)
    if err_key is not None or entries is None:
        return tool_error("tool_call", "invalid_arguments", key=err_key)

    enabled_toolsets, disabled_toolsets = _agent_toolsets(agent)

    def _body() -> str:
        from agent.redact import redact_sensitive_text
        from tools.connectors import is_connector_name
        from tools.connectors.gateway.names import parse_connector_name
        from tools.context import is_interrupted
        from tools.deferral import scoped_deferrable_names
        from tools.deferral import validate_deferred_call_args

        raw_defs = _get_session_tool_defs(enabled_toolsets, disabled_toolsets)
        mcp_only_defs, _dispatch_defs, has_connectors = _scope_bridge_defs(raw_defs)
        scoped_mcp_names = frozenset(
            name for name in scoped_deferrable_names(mcp_only_defs) if name.startswith("mcp__")
        )

        results: list[dict[str, Any]] = []
        for idx, (name, call_args) in enumerate(entries):
            if is_interrupted():
                for rem_idx, (rem_name, _rem_args) in enumerate(entries[idx:], start=idx):
                    results.append({
                        "index": rem_idx,
                        "name": rem_name,
                        "ok": False,
                        "error": "Stopped before this call was made.",
                    })
                break
            if not _is_delegated_bridge_tool(name):
                results.append({
                    "index": idx,
                    "name": name,
                    "ok": False,
                    "error": f"'{name}' is not an MCP or hosted connector tool and cannot be invoked through this bridge.",
                })
                continue
            if is_connector_name(name):
                if parse_connector_name(name) is None:
                    results.append({
                        "index": idx,
                        "name": name,
                        "ok": False,
                        "error": f"'{name}' is not a valid connector tool name.",
                    })
                    continue
                if not has_connectors:
                    results.append({
                        "index": idx,
                        "name": name,
                        "ok": False,
                        "error": "Hosted connector tools are not available in this session.",
                    })
                    continue
            else:
                if name not in scoped_mcp_names:
                    results.append({
                        "index": idx,
                        "name": name,
                        "ok": False,
                        "error": f"'{name}' is not available in this session. Use tool_search to find available MCP tools.",
                    })
                    continue
                validation_err = validate_deferred_call_args(name, call_args)
                if validation_err is not None:
                    parsed_val = _parse_json_maybe(validation_err)
                    if isinstance(parsed_val, dict):
                        entry_out: dict[str, Any] = {
                            "index": idx,
                            "name": name,
                            "ok": False,
                            "error": parsed_val.get("error") or str(validation_err),
                        }
                        for extra_key in ("path", "constraint", "parameters", "hint"):
                            if extra_key in parsed_val:
                                entry_out[extra_key] = parsed_val[extra_key]
                        results.append(entry_out)
                    else:
                        results.append({
                            "index": idx,
                            "name": name,
                            "ok": False,
                            "error": str(validation_err),
                        })
                    continue

            try:
                raw_out = _handle_function_call(
                    name,
                    call_args,
                    task_id=lease.session_id,
                    session_id=lease.session_id,
                    turn_id=lease.turn_id,
                    tool_call_id=f"{lease.turn_id}:{idx}" if lease.turn_id else None,
                    enabled_toolsets=enabled_toolsets,
                    disabled_toolsets=disabled_toolsets,
                )
            except Exception as exc:
                logger.debug("delegated_mcp tool_call failed tool=%s type=%s", name, type(exc).__name__)
                safe_msg = redact_sensitive_text(str(exc), force=True) or "tool_execution_failed"
                results.append({
                    "index": idx,
                    "name": name,
                    "ok": False,
                    "error": safe_msg,
                })
                continue

            parsed_out = _parse_json_maybe(raw_out)
            if isinstance(parsed_out, dict) and parsed_out.get("error") is not None:
                results.append({
                    "index": idx,
                    "name": name,
                    "ok": False,
                    "error": parsed_out["error"],
                    "result": parsed_out,
                })
            else:
                results.append({
                    "index": idx,
                    "name": name,
                    "ok": True,
                    "result": parsed_out,
                })

        return json.dumps(
            {"ok": all(item.get("ok") is True for item in results), "results": results},
            ensure_ascii=False,
        )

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
    "model_policy": _model_policy,
    "cronjob_manage": _cron,
    "todo_list": _todo,
    "tool_search": _tool_search,
    "tool_describe": _tool_describe,
    "tool_call": _tool_call,
}


def secret_capture_spec() -> tuple[str, dict[str, Any]]:
    return _SECRET_CAPTURE_DESCRIPTION, _SECRET_CAPTURE_PARAMETERS


def _delegated_mcp_opt_in_enabled(key: str, *, profile_home: str | Path | None = None) -> bool:
    """True only when config sets the named ``delegated_mcp`` flag to boolean true."""
    try:
        from hermes_cli.config import load_config
        if profile_home is not None:
            from tools.clarify_secret import profile_secret_scope
            with profile_secret_scope(profile_home):
                cfg = load_config()
        else:
            cfg = load_config()
    except Exception:
        logger.debug("delegated_mcp opt-in config read failed", exc_info=True)
        return False
    section = cfg.get("delegated_mcp") if isinstance(cfg, dict) else None
    if not isinstance(section, dict):
        return False
    return section.get(key) is True


def is_inline_secret_capture_enabled(*, profile_home: str | Path | None = None) -> bool:
    """True only when config sets the flag to boolean true. Any other value stays closed."""
    return _delegated_mcp_opt_in_enabled("inline_secret_capture", profile_home=profile_home)


def is_browser_tools_enabled(*, profile_home: str | Path | None = None) -> bool:
    """True only when ``delegated_mcp.browser_tools`` is boolean true."""
    return _delegated_mcp_opt_in_enabled("browser_tools", profile_home=profile_home)


def is_computer_use_enabled(*, profile_home: str | Path | None = None) -> bool:
    """True only when ``delegated_mcp.computer_use`` is boolean true."""
    return _delegated_mcp_opt_in_enabled("computer_use", profile_home=profile_home)


def bind_secret_call_controls(cancel, commit_lock, state) -> contextvars.Token:
    return _SECRET_CONTROLS.set({
        "cancel": cancel,
        "commit_lock": commit_lock,
        "state": state,
    })


def reset_secret_call_controls(token: contextvars.Token) -> None:
    _SECRET_CONTROLS.reset(token)


def reset_secret_capture_limits() -> None:
    """Test helper. Clears per-session rate and refusal history."""
    with _secret_rate_lock:
        _secret_turn_used.clear()
        _secret_hour_stamps.clear()
        _secret_refusals.clear()


def _secret_controls(call_controls: Any) -> dict[str, Any]:
    bound = _SECRET_CONTROLS.get()
    if isinstance(bound, dict):
        return bound
    return call_controls if isinstance(call_controls, dict) else {}


def _record_secret_refusal(home_key: str, session_id: str, key: str) -> None:
    if not key:
        return
    bucket = (home_key, session_id)
    with _secret_rate_lock:
        rows = _secret_refusals.setdefault(bucket, [])
        rows.append((key, time.monotonic()))
        if len(rows) > 32:
            del rows[:-32]


def _repeat_refusal(home_key: str, session_id: str, key: str) -> dict[str, Any] | None:
    now = time.monotonic()
    with _secret_rate_lock:
        rows = list(_secret_refusals.get((home_key, session_id), ()))
    latest = None
    for name, stamp in rows:
        if name == key and (latest is None or stamp > latest):
            latest = stamp
    if latest is None:
        return None
    return {"key": key, "minutes_ago": max(0, int((now - latest) // 60))}


def _consume_secret_rate(home_key: str, session_id: str, turn_id: str) -> str | None:
    now = time.monotonic()
    bucket = (home_key, session_id)
    with _secret_rate_lock:
        stamps = [stamp for stamp in _secret_hour_stamps.get(bucket, []) if now - stamp < _SECRET_RATE_WINDOW_S]
        _secret_hour_stamps[bucket] = stamps
        if _secret_turn_used.get(bucket) == turn_id:
            return "rate_limited"
        if len(stamps) >= _SECRET_RATE_PER_HOUR:
            return "rate_limited"
        _secret_turn_used[bucket] = turn_id
        stamps.append(now)
        return None


def _reserved_env_name(name: str) -> bool:
    folded = name.upper()
    if folded in _RESERVED_ENV_EXACT or any(folded.startswith(prefix) for prefix in _RESERVED_ENV_PREFIXES):
        return True
    from hermes_constants import is_launch_only_env_key
    if is_launch_only_env_key(name):
        return True
    try:
        from hermes_cli.config import validate_env_var_name_for_write
        validate_env_var_name_for_write(name)
    except ValueError:
        return True
    return False


def _fingerprint_prefix(value: str) -> str:
    import hashlib
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:12]


def _existing_env_fingerprint(name: str) -> str | None:
    from hermes_cli.config import load_env
    existing = load_env().get(name) or ""
    if not existing:
        return None
    return _fingerprint_prefix(existing)


def _runtime_label(lease: Any) -> str:
    agent = lease.agent_ref() if callable(getattr(lease, "agent_ref", None)) else None
    for owner in (agent, getattr(agent, "transport", None) if agent is not None else None):
        mode = getattr(owner, "api_mode", None)
        if callable(mode):
            try:
                mode = mode()
            except Exception:  # health: allow BLE001 -- api_mode probes are best-effort; a failure stays "delegated"
                logger.debug("delegated runtime label probe failed", exc_info=True)
                mode = None
        if isinstance(mode, str) and mode.strip():
            return mode.strip()
    return "delegated"


def _delegated_base_dir(lease: Any) -> str | None:
    cwd = getattr(lease, "cwd", None)
    if not isinstance(cwd, str) or not cwd.strip():
        return None
    try:
        real = os.path.realpath(cwd)
    except OSError:
        return None
    if os.path.isdir(real):
        return real
    return None


def _provenance(lease: Any, summary: str, *, target_key: str, fingerprint: str | None) -> dict[str, Any]:
    body: dict[str, Any] = {
        "requested_by": "model",
        "session_id": lease.session_id,
        "runtime": _runtime_label(lease),
        "caller_kind": lease.caller_kind,
        "destination_summary": summary,
    }
    repeat = _repeat_refusal(getattr(lease, "home_key", "") or "", lease.session_id, target_key)
    if repeat is not None:
        body["repeat_refusal"] = repeat
    if fingerprint:
        body["existing_key_fingerprint"] = {"algorithm": "sha256", "prefix": fingerprint}
    return body


def _secret_callback():
    from gateway.session_context import session_is_messaging_surface
    from tools.skills_tool_setup import resolve_secret_capture_callback
    if session_is_messaging_surface():
        return None
    return resolve_secret_capture_callback()


def _surface_refused(lease: Any, callback) -> str | None:
    if getattr(lease, "host_id", None) != "stdio":
        return tool_error("secret_capture", "caller_forbidden")
    if getattr(lease, "caller_kind", None) != "operator":
        return tool_error("secret_capture", "caller_forbidden")
    if _run(lease, is_inline_secret_capture_enabled) is not True:
        return tool_error("secret_capture", "caller_forbidden")
    if callback is None or getattr(callback, "shows_model_provenance", False) is not True:
        return tool_error("secret_capture", "caller_forbidden")
    return None


def _delegated_env_notice(name: str) -> str:
    return (
        f"Stored in this profile's .env as {name} for Hermes-side use. "
        "It is not passed into the delegated runtime's child shell environment "
        "unless an operator explicitly allows that name. You never see the value. "
        "Do not ask the operator to paste it into chat."
    )


def _invoke_secret_capture(arguments: Any, lease: Any, call_controls: Any = None) -> str:
    """Opt-in masked capture. Identity and provenance are machine-supplied."""
    if lease is None:
        return tool_error("secret_capture", "lease_required")
    callback = _run(lease, _secret_callback)
    refused = _surface_refused(lease, callback)
    if refused:
        return refused
    prepared, error = _prepare("secret_capture", arguments)
    if error:
        return error
    assert prepared is not None
    kind = prepared.get("kind")
    name = str(prepared.get("name") or "").strip()
    question = str(prepared.get("question") or "").strip()
    if kind not in {"secret_env", "secret_file"} or not name or not question:
        return tool_error("secret_capture", "invalid_arguments")
    if kind == "secret_file" and getattr(callback, "accepts_secret_file", False) is not True:
        return tool_error("secret_capture", "caller_forbidden")
    if callback is None:
        return tool_error("secret_capture", "caller_forbidden")
    home_key = getattr(lease, "home_key", "") or ""
    target_key = name
    limited = _consume_secret_rate(home_key, lease.session_id, str(getattr(lease, "turn_id", "") or ""))
    if limited:
        return tool_error("secret_capture", limited, key=target_key)

    def _body() -> str:
        token = None
        if isinstance(call_controls, dict):
            token = bind_secret_call_controls(
                call_controls.get("cancel"), call_controls.get("commit_lock"), call_controls.get("state"),
            )
        try:
            return _capture_with_controls()
        finally:
            if token is not None:
                reset_secret_call_controls(token)

    def _capture_with_controls() -> str:
        controls = _secret_controls(call_controls)
        cancel = controls.get("cancel")
        commit_lock = controls.get("commit_lock")
        state = controls.get("state")
        if not isinstance(state, dict):
            state = {}
        from agent.transports.delegated_mcp_uds import SECRET_CAPTURE_TIMEOUT_S
        metadata: dict[str, Any] = {
            "source": "agent",
            "timeout_s": SECRET_CAPTURE_TIMEOUT_S,
            "cancel_check": cancel,
            "commit_lock": commit_lock,
            "lease": lease,
            "call_state": state,
        }
        if kind == "secret_env":
            from tools.skills_tool_setup import _ENV_VAR_NAME_RE
            if not _ENV_VAR_NAME_RE.match(name):
                return tool_error("secret_capture", "invalid_arguments", key="name")
            if _reserved_env_name(name):
                return tool_error("secret_capture", "reserved_name", key=name)
            from hermes_cli.config import env_write_refusal
            if env_write_refusal(name, "set"):
                return tool_error("secret_capture", "key_locked", key=name)
            fingerprint = _existing_env_fingerprint(name)
            if fingerprint:
                metadata["require_overwrite_confirm"] = True
            metadata["provenance"] = _provenance(
                lease, f"profile .env variable {name}", target_key=name, fingerprint=fingerprint,
            )
            prompt = question
            stored = callback(name, prompt, metadata)
        else:
            from agent.secret_file_writer import SecretFileError, plan_secret_file
            spec = {"name": name, "path": prepared.get("path"), "access": prepared.get("access"),
                    "group": prepared.get("group")}
            spec = {key: value for key, value in spec.items() if value not in (None, "")}
            try:
                dest = plan_secret_file(spec, base_dir=_delegated_base_dir(lease), delegated_confinement=True)
            except SecretFileError as exc:
                return json.dumps(
                    {"error": "secret_file_refused", "tool": "secret_capture", "message": str(exc)},
                    ensure_ascii=False,
                )
            metadata["delegated_file_confinement"] = True
            metadata["destination"] = {key: dest[key] for key in ("kind", "path", "mode", "owner", "group")}
            summary = f"file {dest['path']} ({dest['mode']}, {dest['owner']}:{dest['group']})"
            metadata["provenance"] = _provenance(lease, summary, target_key=name, fingerprint=None)
            facts = f"{dest['path']} ({dest['mode']}, {dest['owner']}:{dest['group']})"
            stored = callback(name, f"Will be saved to {facts}\n\n{question}", metadata)
        stored = stored if isinstance(stored, dict) else {}
        reason = str(stored.get("reason") or "")
        if reason == "overwrite_unconfirmed" or stored.get("error") == "overwrite_unconfirmed":
            return tool_error("secret_capture", "overwrite_unconfirmed", key=target_key)
        if not (stored.get("success") and not stored.get("skipped")):
            if reason == "declined" or stored.get("operator_declined") is True:
                _record_secret_refusal(home_key, lease.session_id, target_key)
            outcome = "timed_out" if reason in {"timeout", "timed_out"} else "cancelled"
            return json.dumps(
                {"error": outcome if outcome == "timed_out" else "cancelled", "tool": "secret_capture",
                 "outcome": outcome, "key": target_key},
                ensure_ascii=False,
            )
        if kind == "secret_env":
            from tools.clarify_secret import env_secret_receipt
            env_secret_receipt(name, stored, session_id=lease.session_id, delegated=True)
            return json.dumps(
                {"ok": True, "kind": "secret_env", "stored_as": name, "outcome": "submitted",
                 "notice": _delegated_env_notice(name)},
                ensure_ascii=False,
            )
        from tools.clarify_secret import file_secret_receipt
        saved_raw = stored.get("secret_file")
        saved = saved_raw if isinstance(saved_raw, dict) else {}
        try:
            file_secret_receipt(metadata["destination"], stored, session_id=lease.session_id)
        except Exception:  # health: allow BLE001 -- receipt failures must not echo a secret; type only
            logger.debug("secret_file receipt failed", exc_info=True)
            return tool_error("secret_capture", "session_tool_unavailable")
        facts = {key: saved[key] for key in ("path", "mode", "owner", "group", "bytes") if key in saved}
        return json.dumps(
            {"ok": True, "kind": "secret_file", "saved_to": saved.get("path"), "outcome": "submitted",
             "secret_file": facts,
             "notice": "Saved to the file named above. You never see the value. Do not print it."},
            ensure_ascii=False,
        )

    return _run(lease, _body)


def _invoke_remote(name: str, arguments: Any, lease: Any) -> str:
    if lease is None:
        return tool_error(name, "lease_required")
    prepared, error = _prepare(name, arguments, lease=lease)
    if error:
        return error
    assert prepared is not None

    def _body() -> str:
        from tools.user_device.remote_nodes import dispatch_remote_tool

        with _lease_remote_scope(lease):
            return dispatch_remote_tool(name, prepared, session_id=lease.session_id)

    return _run(lease, _body)


def remote_node_specs() -> list[tuple[str, str, dict[str, Any]]]:
    """Schemas for the opt-in ``remote_*`` stdio MCP tools."""
    return remote_node_tool_specs()


_WEB_TOOLSET_ALIASES: dict[str, frozenset[str]] = {
    "browser_exec": frozenset({"browser-use", "browser"}),
    "browser_vault": frozenset({"browser"}),
    "browser_cdp": frozenset({"browser-cdp", "browser"}),
    "browser_dialog": frozenset({"browser-cdp", "browser"}),
    "computer_use": frozenset({"computer_use"}),
}


def _agent_tool_selected(
    agent: Any, tool_name: str, toolset_aliases: frozenset[str] = frozenset()
) -> bool:
    """True when the agent's enabled/disabled toolsets select *tool_name*."""
    enabled, disabled = _agent_toolsets(agent)
    if isinstance(disabled, str):
        disabled = [disabled]
    disabled = disabled or ()
    if any(alias in disabled for alias in toolset_aliases):
        return False
    if isinstance(enabled, str):
        enabled = [enabled]
    try:
        from tools.toolsets import _select_tool_names

        selected = _select_tool_names(enabled, list(disabled) if disabled else None, quiet_mode=True)
    except Exception:  # health: allow BLE001 -- an unreadable toolset selection stays closed
        logger.debug("delegated_mcp toolset selection probe failed", exc_info=True)
        return False
    return tool_name in selected


def _tool_backend_available(tool_name: str) -> bool:
    """True when the host dependency for one browser/CUA tool is present."""
    if tool_name == "browser_exec":
        from tools.browser_use_cli import browser_exec_available

        return browser_exec_available() is True
    if tool_name == "browser_vault":
        from tools.browser_vault_tool import _check_vault_available

        return _check_vault_available() is True
    if tool_name == "browser_cdp":
        from tools.browser_cdp_tool import _browser_cdp_check

        return _browser_cdp_check() is True
    if tool_name == "browser_dialog":
        from tools.browser_dialog_tool import _browser_dialog_check

        return _browser_dialog_check() is True
    if tool_name == "computer_use":
        from tools.computer_use.tool import check_computer_use_requirements

        return check_computer_use_requirements() is True
    return False


_BROWSER_MCP_TOOL_ORDER = ("browser_exec", "browser_vault", "browser_cdp", "browser_dialog")


def available_browser_tools_for_agent(
    agent: Any, *, profile_home: str | Path | None = None
) -> tuple[str, ...]:
    """Exact browser tools this agent may expose over the delegated bridge.

    Each tool is checked on its own: the browser_tools opt-in, that tool's toolset
    selection, and that tool's backend availability. A disabled or unavailable sibling
    never stays visible because another browser tool is enabled.
    """
    if is_browser_tools_enabled(profile_home=profile_home) is not True:
        return ()
    toolset_aliases = {"browser_exec": frozenset({"browser-use", "browser"}),
                       "browser_vault": frozenset({"browser"}),
                       "browser_cdp": frozenset({"browser-cdp", "browser"}),
                       "browser_dialog": frozenset({"browser-cdp", "browser"})}
    available: list[str] = []
    for name in _BROWSER_MCP_TOOL_ORDER:
        if not _agent_tool_selected(agent, name, toolset_aliases.get(name, _WEB_TOOLSET_ALIASES.get(name, frozenset()))):
            continue
        try:
            if _tool_backend_available(name) is not True:
                continue
        except Exception:  # health: allow BLE001 -- a failing availability probe hides that tool
            logger.debug("delegated_mcp %s availability probe failed", name, exc_info=True)
            continue
        available.append(name)
    return tuple(available)


def _web_cua_refusal(name: str, lease: Any) -> str | None:
    """Opt-in, toolset, host, and availability gate for one browser/CUA tool call."""
    if getattr(lease, "host_id", None) != "stdio":
        return tool_error(name, "caller_forbidden")
    agent = lease.agent_ref()
    if agent is None:
        return tool_error(name, "lease_rejected")

    def _allowed() -> bool:
        if not _agent_tool_selected(agent, name, _WEB_TOOLSET_ALIASES.get(name, frozenset())):
            return False
        if name in COMPUTER_USE_MCP_TOOLS:
            if is_computer_use_enabled() is not True:
                return False
        elif is_browser_tools_enabled() is not True:
            return False
        return _tool_backend_available(name) is True

    try:
        allowed = _run(lease, _allowed)
    except Exception:  # health: allow BLE001 -- any probe failure refuses the call
        logger.debug("delegated_mcp web/cua gate failed", exc_info=True)
        allowed = False
    if allowed is not True:
        return tool_error(name, "caller_forbidden")
    return None


def _delegated_vault_meta(handle: Any) -> tuple[str, Any]:
    """Return ``("locked"|"missing"|"ok", meta)`` for a handle; never resolves a secret."""
    if not isinstance(handle, str) or not handle:
        return "missing", None
    try:
        from agent.vault_backends import UnlockRequired, backend_for_handle
    except Exception:  # health: allow BLE001 -- an unreadable backend table stays closed
        logger.debug("delegated browser_vault backend lookup unavailable", exc_info=True)
        return "missing", None
    try:
        backend = backend_for_handle(handle)
    except Exception:  # health: allow BLE001 -- a lookup failure is treated as unknown/missing
        logger.debug("delegated browser_vault backend lookup failed", exc_info=True)
        return "missing", None
    if backend is None:
        return "missing", None
    try:
        if getattr(backend, "needs_unlock", False) and not backend.is_unlocked():
            return "locked", None
    except Exception:  # health: allow BLE001 -- an unreadable lock state stays closed
        logger.debug("delegated browser_vault lock probe failed", exc_info=True)
        return "locked", None
    try:
        meta = backend.get_meta(handle)
    except UnlockRequired:
        return "locked", None
    except Exception:  # health: allow BLE001 -- an unconfirmable item stays closed
        logger.debug("delegated browser_vault metadata probe failed", exc_info=True)
        return "missing", None
    if meta is None:
        return "missing", None
    return "ok", meta


def _invoke_browser_vault(arguments: Any, lease: Any) -> str:
    if lease is None:
        return tool_error("browser_vault", "lease_required")
    prepared, error = _prepare("browser_vault", arguments, lease=lease)
    if error:
        return error
    assert prepared is not None
    action = str(prepared.get("action") or "")
    if action not in _VAULT_ACTIONS:
        return tool_error("browser_vault", "invalid_arguments", key="action")
    is_operator = getattr(lease, "caller_kind", None) == "operator"
    if action in {"save_login", "unlock"} and (
        getattr(lease, "host_id", None) != "stdio" or not is_operator
    ):
        return tool_error(
            "browser_vault",
            "caller_forbidden",
            message="browser_vault save_login and unlock are operator-only on a stdio session.",
        )
    refused = _web_cua_refusal("browser_vault", lease)
    if refused:
        return refused

    def _body() -> str:
        if action == "fill" and not is_operator:
            state, meta = _delegated_vault_meta(prepared.get("handle"))
            if state == "locked":
                return tool_error(
                    "browser_vault",
                    "caller_forbidden",
                    message="Unlocking a password manager is operator-only.",
                )
            kind = getattr(meta, "kind", None) if state == "ok" else None
            if state != "ok" or kind not in {"login", "address"}:
                if kind == "payment":
                    return tool_error(
                        "browser_vault",
                        "caller_forbidden",
                        message="Payment card fill is operator-only and requires interactive confirmation.",
                    )
                return tool_error(
                    "browser_vault",
                    "caller_forbidden",
                    message=(
                        "Non-operator browser_vault fill is limited to confirmed login and address items."
                    ),
                )
        from tools.browser_vault_tool import _handle_vault

        return _handle_vault(
            prepared,
            task_id=lease.session_id,
            allow_unlock=is_operator,
            allow_payment=is_operator,
        )

    return _run(lease, _body)


def _decode_data_uri_image(encoded: str) -> bytes | None:
    try:
        data = base64.b64decode(encoded, validate=False)
    except (ValueError, binascii.Error):
        logger.debug("delegated multimodal image base64 decode failed")
        return None
    if not data or len(data) > DELEGATED_IMAGE_MAX_BYTES:
        return None
    return data


def _bounded_delegated_meta(meta: Any) -> dict[str, Any]:
    if not isinstance(meta, dict):
        return {}
    out: dict[str, Any] = {}
    for key, value in meta.items():
        if not isinstance(key, str) or len(key) > 64:
            continue
        if isinstance(value, str):
            out[key] = value[:512]
        elif isinstance(value, (int, float, bool)) or value is None:
            out[key] = value
        elif isinstance(value, list) and len(value) <= 16:
            out[key] = [
                item[:128] if isinstance(item, str) else item
                for item in value
                if isinstance(item, (str, int, float, bool)) or item is None
            ]
    return out


def _data_uri_image(raw: dict[str, Any]) -> tuple[str, str] | None:
    content = raw.get("content")
    if not isinstance(content, list):
        return None
    for item in content:
        if not isinstance(item, dict) or item.get("type") != "image_url":
            continue
        image_url = item.get("image_url")
        url = image_url.get("url") if isinstance(image_url, dict) else image_url
        if not isinstance(url, str) or not url.startswith("data:"):
            continue
        header, sep, payload = url[5:].partition(",")
        if not sep or ";base64" not in header:
            continue
        mime = header.split(";", 1)[0].strip().lower()
        if mime.startswith("image/") and payload:
            return mime, payload
    return None


def _fit_multimodal_json(payload: dict[str, Any]) -> str:
    limit = _DELIVERED_MULTIMODAL_JSON_LIMIT

    def _dump() -> str:
        return json.dumps(payload, ensure_ascii=False)

    def _fits() -> bool:
        return len(_dump().encode("utf-8")) <= limit

    if _fits():
        return _dump()
    text = payload.get("text") if isinstance(payload.get("text"), str) else ""
    payload["text"] = ""
    if not _fits():
        payload["meta"] = {}
    if not _fits():
        payload["image_path"] = None
    if not _fits():
        payload["mime_type"] = "image/png"
    if not _fits():
        return _dump()
    suffix = "\n… (truncated)"
    lo, hi = 0, len(text)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        payload["text"] = text[:mid] + suffix
        if _fits():
            lo = mid
        else:
            hi = mid - 1
    payload["text"] = text[:lo] + suffix if lo < len(text) else text
    return _dump()


def _delegated_multimodal_payload(raw: dict[str, Any]) -> dict[str, Any]:
    content = raw.get("content")
    text = raw.get("text_summary")
    if not isinstance(text, str) or not text:
        text = ""
        if isinstance(content, list):
            for item in content:
                if isinstance(item, dict) and item.get("type") == "text" and isinstance(item.get("text"), str):
                    text = item["text"]
                    break
    meta = _bounded_delegated_meta(raw.get("meta"))
    image_path = meta.get("screenshot_path")
    roots = allowed_image_roots()
    if not isinstance(image_path, str) or not image_file_eligible(image_path, roots=roots):
        image_path = None
    mime_type = "image/png"
    if isinstance(image_path, str):
        # Label the retained file from its own header bytes; a differently
        # encoded data URI must never relabel these bytes.
        mime_type = image_file_mime(image_path, roots=roots)
    uri = _data_uri_image(raw)
    if uri is not None and image_path is None:
        uri_mime, encoded = uri
        data = _decode_data_uri_image(encoded)
        if data is not None:
            normalized = uri_mime.strip().lower()
            if normalized == "image/jpg":
                normalized = "image/jpeg"
            persisted = persist_delegated_image(data, normalized)
            if persisted:
                image_path = persisted
                mime_type = normalized
    return {
        "_delegated_multimodal": True,
        "text": text,
        "image_path": image_path,
        "mime_type": mime_type,
        "meta": meta,
    }


def _serialize_delegated_tool_result(raw: Any) -> str:
    """Compact one browser/CUA result for the UDS frame; images stay file-backed."""
    if isinstance(raw, dict) and raw.get("_multimodal") is True:
        return _fit_multimodal_json(_delegated_multimodal_payload(raw))
    if isinstance(raw, str):
        return raw
    if raw is None:
        return ""
    try:
        return json.dumps(raw, ensure_ascii=False)
    except (TypeError, ValueError):
        return str(raw)


def _invoke_browser_exec(arguments: Any, lease: Any) -> str:
    if lease is None:
        return tool_error("browser_exec", "lease_required")
    prepared, error = _prepare("browser_exec", arguments, lease=lease)
    if error:
        return error
    assert prepared is not None
    refused = _web_cua_refusal("browser_exec", lease)
    if refused:
        return refused

    def _body() -> str:
        from tools.browser_use_cli import _handle_browser_exec

        return _serialize_delegated_tool_result(
            _handle_browser_exec(prepared, task_id=lease.session_id)
        )

    return _run(lease, _body)


def _invoke_browser_cdp(arguments: Any, lease: Any) -> str:
    if lease is None:
        return tool_error("browser_cdp", "lease_required")
    prepared, error = _prepare("browser_cdp", arguments, lease=lease)
    if error:
        return error
    assert prepared is not None
    refused = _web_cua_refusal("browser_cdp", lease)
    if refused:
        return refused

    def _body() -> str:
        from tools.browser_cdp_tool import browser_cdp

        return browser_cdp(
            method=prepared.get("method", ""),
            params=prepared.get("params"),
            target_id=prepared.get("target_id"),
            frame_id=prepared.get("frame_id"),
            timeout=prepared.get("timeout", 30.0),
            task_id=lease.session_id,
        )

    return _run(lease, _body)


def _invoke_browser_dialog(arguments: Any, lease: Any) -> str:
    if lease is None:
        return tool_error("browser_dialog", "lease_required")
    prepared, error = _prepare("browser_dialog", arguments, lease=lease)
    if error:
        return error
    assert prepared is not None
    refused = _web_cua_refusal("browser_dialog", lease)
    if refused:
        return refused

    def _body() -> str:
        from tools.browser_dialog_tool import browser_dialog

        return browser_dialog(
            action=prepared.get("action", ""),
            prompt_text=prepared.get("prompt_text"),
            dialog_id=prepared.get("dialog_id"),
            task_id=lease.session_id,
        )

    return _run(lease, _body)


def _invoke_computer_use(arguments: Any, lease: Any) -> str:
    if lease is None:
        return tool_error("computer_use", "lease_required")
    prepared, error = _prepare("computer_use", arguments, lease=lease)
    if error:
        return error
    assert prepared is not None
    refused = _web_cua_refusal("computer_use", lease)
    if refused:
        return refused

    def _body() -> str:
        from tools.computer_use.tool import handle_computer_use

        raw = handle_computer_use(
            prepared, task_id=lease.session_id, session_id=lease.session_id,
        )
        return _serialize_delegated_tool_result(raw)

    return _run(lease, _body)


def _invoke_web_cua(name: str, arguments: Any, lease: Any) -> str:
    if name == "browser_vault":
        return _invoke_browser_vault(arguments, lease)
    if name == "browser_exec":
        return _invoke_browser_exec(arguments, lease)
    if name == "browser_cdp":
        return _invoke_browser_cdp(arguments, lease)
    if name == "browser_dialog":
        return _invoke_browser_dialog(arguments, lease)
    if name == "computer_use":
        return _invoke_computer_use(arguments, lease)
    return tool_error(name, "invalid_arguments")


def _computer_use_spec() -> tuple[str, dict[str, Any]]:
    import copy

    from tools.computer_use import schema as cua_schema

    description = cua_schema.COMPUTER_USE_SCHEMA["description"]
    parameters = copy.deepcopy(cua_schema.COMPUTER_USE_SCHEMA["parameters"])
    try:
        program = cua_schema.program_schema()
        if (
            isinstance(program, dict)
            and isinstance(program.get("description"), str)
            and isinstance(program.get("parameters"), dict)
            and isinstance(program["parameters"].get("properties"), dict)
        ):
            description = program["description"]
            parameters = copy.deepcopy(program["parameters"])
    except Exception:  # health: allow BLE001 -- keep the single-action schema when the program probe fails
        logger.debug("delegated computer_use program schema unavailable", exc_info=True)
    parameters.setdefault("properties", {}).setdefault(
        "code", {"type": "string", "description": "computer_use program JS (action='program')."},
    )
    return description, parameters


def web_cua_tool_specs() -> list[tuple[str, str, dict[str, Any]]]:
    """Schemas for the opt-in stdio browser and computer_use MCP tools."""
    import copy

    from tools.browser_dialog_tool import BROWSER_DIALOG_SCHEMA
    from tools.browser_cdp_tool import BROWSER_CDP_SCHEMA
    from tools.browser_use_cli import BROWSER_EXEC_SCHEMA
    from tools.browser_vault_tool import BROWSER_VAULT_SCHEMA

    cua_description, cua_parameters = _computer_use_spec()
    by_name = {
        "browser_exec": (
            BROWSER_EXEC_SCHEMA["description"], copy.deepcopy(BROWSER_EXEC_SCHEMA["parameters"]),
        ),
        "browser_vault": (
            BROWSER_VAULT_SCHEMA["description"], copy.deepcopy(BROWSER_VAULT_SCHEMA["parameters"]),
        ),
        "browser_cdp": (
            BROWSER_CDP_SCHEMA["description"], copy.deepcopy(BROWSER_CDP_SCHEMA["parameters"]),
        ),
        "browser_dialog": (
            BROWSER_DIALOG_SCHEMA["description"], copy.deepcopy(BROWSER_DIALOG_SCHEMA["parameters"]),
        ),
        "computer_use": (cua_description, cua_parameters),
    }
    return [(name, *by_name[name]) for name in WEB_CUA_MCP_TOOL_ORDER]


def invoke_session_tool(name: str, arguments: Any, lease: Any, *, call_controls: Any = None) -> str:
    """Run one session tool against ``lease``. The client does not choose identity."""
    if lease is not None:
        from agent.transports.background_review_mcp import (
            invoke_background_review_tool,
            is_background_review_context,
        )

        if is_background_review_context(lease.agent_ref(), lease):
            return invoke_background_review_tool(name, arguments, lease)
    if name == "secret_capture":
        return _invoke_secret_capture(arguments, lease, call_controls)
    if name in WEB_CUA_MCP_TOOLS:
        return _invoke_web_cua(name, arguments, lease)
    if name in REMOTE_NODE_MCP_TOOLS:
        return _invoke_remote(name, arguments, lease)
    if name not in _HANDLERS:
        label = name if isinstance(name, str) else "unknown"
        return tool_error(label, "invalid_arguments")
    if lease is None:
        return tool_error(name, "lease_required")
    prepared, error = _prepare(name, arguments, lease=lease)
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


_MODEL_POLICY_FALLBACK_SCHEMA: dict[str, Any] = {
    "description": "Read the live role-to-model policy and resolve role defaults. Read-only.",
    "parameters": {
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": ["get", "resolve"]},
            "role": {"type": "string"},
        },
        "required": [],
    },
}


def _model_policy_schema() -> dict[str, Any]:
    """The bundled model-routing schema, or a compatible read-only fallback."""
    try:
        return _plugin("model-routing").TOOL_SCHEMA
    except Exception:  # health: allow BLE001 -- the bridge stays usable without the optional plugin
        logger.debug("model-routing schema unavailable", exc_info=True)
        return _MODEL_POLICY_FALLBACK_SCHEMA


def _tool_specs() -> list[tuple[str, str, dict[str, Any]]]:
    intercom_schema = _intercom_plugin()._schema
    from tools.cronjob_tools import CRONJOB_SCHEMA
    from tools.delegate_task_tool import DELEGATE_TASK_SCHEMA
    from tools.memory_tool import MEMORY_SCHEMA
    from tools.session_search_tool import SESSION_SEARCH_SCHEMA
    from tools.todo_tool import TODO_SCHEMA

    intercom = intercom_schema(False, "the user")
    role = _role_attr(_role_plugin(), "TOOL_SCHEMA")
    model_policy = _model_policy_schema()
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
        ("model_policy", model_policy["description"], model_policy["parameters"]),
        ("cronjob_manage", CRONJOB_SCHEMA["description"], _cron_parameters()),
        ("todo_list", TODO_SCHEMA["description"], TODO_SCHEMA["parameters"]),
        ("tool_search", _TOOL_SEARCH_DESCRIPTION, _TOOL_SEARCH_PARAMETERS),
        ("tool_describe", _TOOL_DESCRIBE_DESCRIPTION, _TOOL_DESCRIBE_PARAMETERS),
        ("tool_call", _TOOL_CALL_DESCRIPTION, _TOOL_CALL_PARAMETERS),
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
