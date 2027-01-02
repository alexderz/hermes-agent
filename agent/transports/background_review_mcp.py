"""Restricted host-authorized tool channel for delegated background-review forks.

Only the closed set of review handlers may be advertised or dispatched here.
The child subprocess passes ``--background-review`` solely to opt out of
default/stateless tools; the parent host remains the authorization authority
and requires a live, bound ``fork`` lease plus complete immutable review
markers on every hello and every dispatch.
"""

from __future__ import annotations

import contextvars
import copy
import logging
import os
from typing import Any, Callable

from agent.delegated_mcp_scope import (
    DelegatedMcpLeaseError,
    is_lease_live,
    validate_lease,
)

logger = logging.getLogger(__name__)

BACKGROUND_REVIEW_FLAG = "--background-review"
BACKGROUND_REVIEW_ORIGIN = "background_review"
HOST_ID = "stdio"

BACKGROUND_REVIEW_TOOL_ORDER: tuple[str, ...] = (
    "skill_view",
    "skills_list",
    "skill_manage",
    "memory",
    "read_file",
    "search_files",
)
BACKGROUND_REVIEW_TOOL_NAMES: frozenset[str] = frozenset(BACKGROUND_REVIEW_TOOL_ORDER)

_REVIEW_ARG_ALLOWLISTS: dict[str, frozenset[str]] = {
    "skill_view": frozenset({"name", "file_path"}),
    "skills_list": frozenset({"category"}),
    "skill_manage": frozenset({
        "operations",
        "action",
        "name",
        "content",
        "category",
        "file_path",
        "file_content",
        "old_string",
        "new_string",
        "replace_all",
        "absorbed_into",
        "scope",
    }),
    "memory": frozenset({
        "target",
        "operations",
        "action",
        "content",
        "old_text",
        "new_text",
    }),
    "read_file": frozenset({"path", "offset", "limit"}),
    "search_files": frozenset({
        "pattern",
        "target",
        "path",
        "file_glob",
        "limit",
        "offset",
        "order",
        "output_mode",
        "context",
    }),
}


def _context_is_background_review(ctx: Any) -> bool:
    if not isinstance(ctx, contextvars.Context):
        return False
    try:
        from tools.skill_provenance import is_background_review

        return bool(ctx.copy().run(is_background_review))
    except Exception:  # health: allow BLE001 -- lookup failure fails closed into review mode
        logger.debug("background-review context origin probe failed", exc_info=True)
        return True


def is_background_review_context(agent: Any, lease: Any = None) -> bool:
    """True whenever any review marker is present on *agent* or *lease*.

    Ordinary non-review agents and normal ``/btw`` forks carry none of these
    markers and stay on the existing delegated bridge path.
    """
    if agent is not None:
        if getattr(agent, "_delegated_review_parent", None) is not None:
            return True
        if getattr(agent, "_delegated_review_tools", None) is not None:
            return True
        if getattr(agent, "_memory_write_origin", None) == BACKGROUND_REVIEW_ORIGIN:
            return True
    if lease is not None and _context_is_background_review(getattr(lease, "context", None)):
        return True
    return False


def _memory_enabled_flags(agent: Any) -> tuple[bool, bool]:
    """Effective ``(memory_enabled, user_profile_enabled)`` in the active profile scope."""
    try:
        from tools.memory_tool import get_builtin_memory_store_flags

        live_mem, live_user = get_builtin_memory_store_flags()
    except Exception:  # health: allow BLE001 -- unreadable memory config fails closed
        logger.debug("background-review memory store flags read failed", exc_info=True)
        return False, False
    mem_on = bool(live_mem) and getattr(agent, "_memory_enabled", None) is not False
    user_on = bool(live_user) and getattr(agent, "_user_profile_enabled", None) is not False
    return mem_on, user_on


def _policy_allowed_tools(agent: Any, candidates: frozenset[str]) -> frozenset[str]:
    """Intersect *candidates* with toolset policy, hosted scope, and memory store flags."""
    if not candidates:
        return frozenset()
    enabled = getattr(agent, "enabled_toolsets", None)
    disabled = getattr(agent, "disabled_toolsets", None)
    allowed = candidates
    if enabled is not None or disabled:
        if isinstance(enabled, str):
            enabled = [enabled]
        if isinstance(disabled, str):
            disabled = [disabled]
        try:
            from tools.toolsets import _select_tool_names

            selected = _select_tool_names(enabled, disabled, quiet_mode=True)
        except Exception:  # health: allow BLE001 -- unreadable toolset policy fails closed
            logger.debug("background-review toolset policy check failed", exc_info=True)
            return frozenset()
        allowed = allowed & frozenset(selected)
    try:
        from tools.context import hosted_tool_refusal

        allowed = frozenset(name for name in allowed if hosted_tool_refusal(name) is None)
    except Exception:  # health: allow BLE001 -- hosted scope probe error fails closed
        logger.debug("background-review hosted tool check failed", exc_info=True)
        return frozenset()
    if "memory" in allowed and not any(_memory_enabled_flags(agent)):
        allowed = allowed - {"memory"}
    return allowed


def _review_markers_valid(agent: Any) -> frozenset[str] | None:
    if agent is None:
        return None
    parent = getattr(agent, "_delegated_review_parent", None)
    if parent is None or parent is agent:
        return None
    if getattr(agent, "_persist_disabled", None) is not True:
        return None
    if getattr(agent, "_memory_write_origin", None) != BACKGROUND_REVIEW_ORIGIN:
        return None
    raw_tools = getattr(agent, "_delegated_review_tools", None)
    if not isinstance(raw_tools, frozenset):
        return None
    if not all(isinstance(name, str) for name in raw_tools):
        return None
    session_id = getattr(agent, "session_id", None)
    if not isinstance(session_id, str) or not session_id.strip():
        return None
    if getattr(parent, "session_id", None) != session_id:
        return None
    return raw_tools & BACKGROUND_REVIEW_TOOL_NAMES


def _review_lease_valid(
    agent: Any,
    lease: Any,
    *,
    expected_home_key: str | None = None,
    check_home_key: bool = True,
) -> bool:
    if lease is None:
        return False
    if getattr(lease, "caller_kind", None) != "fork":
        return False
    if getattr(lease, "host_id", None) != HOST_ID:
        return False
    session_id = getattr(agent, "session_id", None)
    if getattr(lease, "session_id", None) != session_id:
        return False
    if not is_lease_live(lease, expected_host_id=HOST_ID):
        return False
    if check_home_key or expected_home_key is not None:
        try:
            matched = validate_lease(
                lease.token,
                expected_host_id=HOST_ID,
                expected_home_key=expected_home_key,
            )
        except DelegatedMcpLeaseError:
            return False
        if matched is not lease:
            return False
    if lease.agent_ref() is not agent:
        return False
    ctx = getattr(lease, "context", None)
    if not isinstance(ctx, contextvars.Context):
        return False
    try:
        from tools.skill_provenance import is_background_review

        return ctx.copy().run(is_background_review) is True
    except Exception:  # health: allow BLE001 -- origin probe error fails closed
        logger.debug("background-review lease origin check failed", exc_info=True)
        return False


def authorize_background_review_tools(
    agent: Any,
    lease: Any,
    *,
    expected_home_key: str | None = None,
    check_home_key: bool = True,
) -> frozenset[str] | None:
    """Return the authorized review tool subset, or ``None`` to fail closed."""
    granted = _review_markers_valid(agent)
    if granted is None:
        return None
    if not _review_lease_valid(
        agent, lease, expected_home_key=expected_home_key, check_home_key=check_home_key,
    ):
        return None
    ctx = getattr(lease, "context", None)
    if isinstance(ctx, contextvars.Context):
        return ctx.copy().run(_policy_allowed_tools, agent, granted)
    return _policy_allowed_tools(agent, granted)


def _skill_view_schema() -> dict[str, Any]:
    from tools.skills_tool import SKILL_VIEW_SCHEMA

    return SKILL_VIEW_SCHEMA


def _skills_list_schema() -> dict[str, Any]:
    from tools.skills_tool import SKILLS_LIST_SCHEMA

    return SKILLS_LIST_SCHEMA


def _skill_manage_schema() -> dict[str, Any]:
    from tools.skill_manager_tool import SKILL_MANAGE_SCHEMA, _skill_manage_schema_overrides

    schema = dict(SKILL_MANAGE_SCHEMA)
    overrides = _skill_manage_schema_overrides()
    if isinstance(overrides, dict):
        schema.update(overrides)
    return schema


def _memory_schema(agent: Any = None) -> dict[str, Any] | None:
    from tools.memory_tool import _build_memory_schema_overrides, _memory_surface_flags

    flags = _memory_enabled_flags(agent)
    if not any(flags):
        return None
    token = _memory_surface_flags.set(flags)
    try:
        overrides = _build_memory_schema_overrides()
    finally:
        _memory_surface_flags.reset(token)
    params = overrides.get("parameters") if isinstance(overrides, dict) else None
    props = params.get("properties") if isinstance(params, dict) else None
    target = props.get("target") if isinstance(props, dict) else None
    if not isinstance(target, dict) or not target.get("enum"):
        return None
    return overrides


def _read_file_schema() -> dict[str, Any]:
    from tools.builtin.files.tool import READ_FILE_SCHEMA

    return READ_FILE_SCHEMA


def _search_files_schema() -> dict[str, Any]:
    from tools.builtin.files.tool import SEARCH_FILES_SCHEMA

    return SEARCH_FILES_SCHEMA


_SCHEMA_LOADERS: dict[str, Callable[..., dict[str, Any] | None]] = {
    "skill_view": lambda _agent=None: _skill_view_schema(),
    "skills_list": lambda _agent=None: _skills_list_schema(),
    "skill_manage": lambda _agent=None: _skill_manage_schema(),
    "memory": _memory_schema,
    "read_file": lambda _agent=None: _read_file_schema(),
    "search_files": lambda _agent=None: _search_files_schema(),
}


def _schema_for(tool_name: str, agent: Any = None) -> tuple[str, dict[str, Any]] | None:
    loader = _SCHEMA_LOADERS.get(tool_name)
    if loader is None:
        return None
    schema = loader(agent)
    if not isinstance(schema, dict):
        return None
    description = schema.get("description")
    parameters = schema.get("parameters")
    if not isinstance(description, str) or not isinstance(parameters, dict):
        return None
    return description, copy.deepcopy(parameters)


def background_review_tool_specs(
    allowed_tools: frozenset[str],
    *,
    agent: Any = None,
) -> list[dict[str, Any]]:
    """Build host-authoritative MCP specs for the granted review tools only."""
    specs: list[dict[str, Any]] = []
    for name in BACKGROUND_REVIEW_TOOL_ORDER:
        if name not in allowed_tools:
            continue
        loaded = _schema_for(name, agent=agent)
        if loaded is None:
            continue
        description, parameters = loaded
        specs.append({
            "name": name,
            "description": description,
            "parameters": parameters,
        })
    return specs


def background_review_hello_payload(
    agent: Any,
    lease: Any,
    *,
    expected_home_key: str | None,
    home_key_error: bool = False,
    server_id: str,
    call_timeout_s: float,
) -> tuple[dict[str, Any], bool]:
    """Build a fail-closed ``hello_ok`` frame for a review connection or review agent."""
    body: dict[str, Any] = {
        "type": "hello_ok",
        "server_id": server_id,
        "background_review": True,
        "background_review_tools": [],
        "background_review_tool_specs": [],
        "inline_secret_capture": False,
        "remote_nodes_enabled": False,
        "browser_tools": [],
        "browser_tools_enabled": False,
        "browser_cdp_enabled": False,
        "computer_use_enabled": False,
        "tool_timeouts": {},
    }
    if home_key_error:
        return body, False
    allowed = authorize_background_review_tools(
        agent, lease, expected_home_key=expected_home_key, check_home_key=True,
    )
    if not allowed:
        return body, False
    specs = background_review_tool_specs(allowed, agent=agent)
    ordered = [item["name"] for item in specs]
    if not ordered:
        return body, False
    body["background_review_tools"] = ordered
    body["background_review_tool_specs"] = specs
    body["tool_timeouts"] = {name: float(call_timeout_s) for name in ordered}
    token = getattr(lease, "token", None)
    if isinstance(token, str) and token:
        body["lease"] = token
    return body, True


def _thread_whitelist_permits(name: str) -> bool:
    from hermes_cli.plugins import _thread_tool_whitelist

    allowed = getattr(_thread_tool_whitelist, "allowed", None)
    return allowed is None or name in allowed


def _prepare_review_args(name: str, arguments: Any) -> tuple[dict[str, Any] | None, str | None]:
    from agent.transports import delegated_mcp_tools as dmt

    if not isinstance(arguments, dict):
        return None, dmt.tool_error(name, "invalid_arguments")
    args = dict(arguments)
    allowed = _REVIEW_ARG_ALLOWLISTS[name]
    dmt._strip_harness_metadata(args, allowed=allowed)
    for key in args:
        if key not in allowed:
            return None, dmt.tool_error(name, "invalid_arguments", key=key)
    return args, None


def _anchor_review_file_path(name: str, prepared: dict[str, Any], lease: Any) -> dict[str, Any]:
    """Anchor relative/default read_file/search_files paths to lease.cwd directly.

    Ambient ``TERMINAL_CWD`` must not redirect a review fork away from its own
    project directory; absolute, ``~``, and NT-prefix paths stay untouched.
    """
    if name not in {"read_file", "search_files"}:
        return prepared
    cwd = getattr(lease, "cwd", None)
    if not isinstance(cwd, str) or not cwd.strip():
        return prepared
    cwd = cwd.strip()
    if not os.path.isabs(cwd) or not os.path.isdir(cwd):
        return prepared
    default_path = "." if name == "search_files" else ""
    raw_path = prepared.get("path", default_path)
    if raw_path is None or (isinstance(raw_path, str) and not raw_path.strip()):
        raw_path = default_path
    if not isinstance(raw_path, str) or not raw_path:
        return prepared
    if os.path.isabs(raw_path) or raw_path.startswith(("~", "\\")):
        return prepared
    updated = dict(prepared)
    updated["path"] = os.path.join(cwd, raw_path)
    return updated


def _ensure_review_tool_registered(name: str) -> None:
    if name == "memory":
        return
    from tools.registry import registry

    if registry.get_entry(name) is not None:
        return
    if name in {"skill_view", "skills_list"}:
        import tools.skills_tool
    elif name == "skill_manage":
        import tools.skill_manager_tool
    elif name in {"read_file", "search_files"}:
        import tools.builtin.files.tool


def _run_isolated_review(lease: Any, fn: Callable[[], Any]) -> Any:
    """Run *fn* in *lease*'s context without replaying interactive prompt callbacks.

    Only the thread tool whitelist is replayed from ``lease.thread_callbacks``;
    terminal approval is forced to non-interactive auto-deny, sudo/vault prompt
    callbacks and vault session id are cleared to ``None``, and turn secret
    capture is bound to the non-interactive skip handler.
    """
    from agent.background_review import _bg_review_auto_deny, _bg_review_skip_secret
    from approval.write_approval import suppress_inline_prompt
    from tools.context import _get_tool_whitelist, _set_tool_whitelist, prompt_callback_accessors
    from tools.skills_tool import bind_turn_secret_capture
    from tools.terminal_tool import set_approval_callback

    accessors = tuple(prompt_callback_accessors())
    prior = [(setter, getter()) for getter, setter in accessors]
    prior_whitelist = _get_tool_whitelist()
    whitelist_state = None
    for setter, callback in tuple(getattr(lease, "thread_callbacks", ()) or ()):
        if setter is _set_tool_whitelist:
            whitelist_state = callback
    try:
        for _getter, setter in accessors:
            setter(None)
        _set_tool_whitelist(whitelist_state)
        set_approval_callback(_bg_review_auto_deny)

        def _inner() -> Any:
            with bind_turn_secret_capture(_bg_review_skip_secret), suppress_inline_prompt():
                return fn()

        return lease.context.copy().run(_inner)
    finally:
        for setter, value in prior:
            setter(value)
        _set_tool_whitelist(prior_whitelist)


def _memory_target_allowed_error(agent: Any, prepared: dict[str, Any]) -> str | None:
    """Enforce effective per-agent + profile memory target flags before writing or staging."""
    from agent.transports import delegated_mcp_tools as dmt

    mem_on, user_on = _memory_enabled_flags(agent)
    enabled_map = {"memory": mem_on, "user": user_on}
    if not (mem_on or user_on):
        return dmt.tool_error("memory", "caller_forbidden")
    target = prepared.get("target")
    if not isinstance(target, str) or target not in enabled_map:
        return dmt.tool_error("memory", "invalid_arguments", key="target")
    if not enabled_map[target]:
        return dmt.tool_error("memory", "caller_forbidden", key="target")
    operations = prepared.get("operations")
    if operations is not None:
        if not isinstance(operations, list):
            return dmt.tool_error("memory", "invalid_arguments", key="operations")
        for op in operations:
            if not isinstance(op, dict):
                continue
            op_target = op.get("target")
            if op_target is None:
                continue
            if not isinstance(op_target, str) or op_target not in enabled_map:
                return dmt.tool_error("memory", "invalid_arguments", key="target")
            if not enabled_map[op_target]:
                return dmt.tool_error("memory", "caller_forbidden", key="target")
            if op_target != target:
                return dmt.tool_error("memory", "invalid_arguments", key="target")
    return None


def invoke_background_review_tool(
    name: Any,
    arguments: Any,
    lease: Any,
    *,
    expected_home_key: str | None = None,
) -> str:
    """Authorize and dispatch one background-review tool call inside the lease context."""
    from agent.transports import delegated_mcp_tools as dmt

    label = name if isinstance(name, str) else "unknown"
    if lease is None:
        return dmt.tool_error(label, "lease_required")
    agent = lease.agent_ref()
    allowed = authorize_background_review_tools(
        agent, lease, expected_home_key=expected_home_key, check_home_key=True,
    )
    if allowed is None or not isinstance(name, str) or name not in allowed:
        return dmt.tool_error(label, "caller_forbidden")
    prepared, err = _prepare_review_args(name, arguments)
    if err is not None or prepared is None:
        return err or dmt.tool_error(name, "invalid_arguments")

    def _body() -> str:
        if not _thread_whitelist_permits(name):
            return dmt.tool_error(name, "caller_forbidden")
        if name == "memory":
            if (refused := dmt._memory_forbidden(lease)) is not None:
                return refused
            if (target_err := _memory_target_allowed_error(agent, prepared)) is not None:
                return target_err
            return dmt._memory_tool(
                action=prepared.get("action", ""),
                target=prepared.get("target"),
                content=prepared.get("content"),
                old_text=prepared.get("old_text"),
                new_text=prepared.get("new_text"),
                operations=prepared.get("operations"),
            )
        _ensure_review_tool_registered(name)
        scoped_args = _anchor_review_file_path(name, prepared, lease)
        enabled_toolsets, disabled_toolsets = dmt._agent_toolsets(agent)
        return dmt._handle_function_call(
            name,
            scoped_args,
            task_id=lease.session_id,
            session_id=lease.session_id,
            turn_id=lease.turn_id,
            enabled_toolsets=enabled_toolsets,
            disabled_toolsets=disabled_toolsets,
        )

    return _run_isolated_review(lease, _body)
