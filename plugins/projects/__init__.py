"""Projects plugin: durable project work, turn-in, threads, handoffs and session roles.

Importing this package performs no I/O: the store and runtime open lazily on first
tool call or hook event. ``plugin`` declares the SDK tools, hooks, prompt section,
slash command, CLI commands and RPC method.
"""

from __future__ import annotations

from contextlib import contextmanager
from functools import wraps
from pathlib import Path
from typing import Any, Iterator, Mapping

from hermes_sdk import CommandContext, Plugin, Services, SetupContext, session, turn
from hermes_sdk.commands import RpcContext
from hermes_sdk.surface import PromptSession

from . import (
    roles_commands,
    roles_lifecycle,
    roles_resolver,
    roles_service,
    roles_store,
    roles_tool,
    runtime,
    sdk_hooks,
    tools,
)
from .roles_store import RoleScope, remove_fallback_scope, role_scope, set_fallback_scope

plugin = Plugin()


def _multiplex_hint(services: Any) -> bool | None:
    try:
        if len(services.profiles.names) > 1:
            return True
    except Exception:  # health: allow BLE001 -- host multiplex defaults to off when services.profiles is unavailable
        return None
    return None


def _scope_for(services: Any, *, probe: Any = None) -> RoleScope:
    return RoleScope(
        data_dir=Path(services.data_dir),
        profile_home=Path(services.profile_home),
        sessions=services.sessions,
        llm=services.llm,
        emit=services.events.emit,
        multiplexed=_multiplex_hint(services),
        probe=probe,
    )


@contextmanager
def _services_scope(services: Any, *, probe: Any = None) -> Iterator[RoleScope]:
    scope = _scope_for(services, probe=probe)
    with role_scope(
        scope.data_dir,
        scope.profile_home,
        sessions=scope.sessions,
        llm=scope.llm,
        emit=scope.emit,
        multiplexed=scope.multiplexed,
        probe=scope.probe,
    ) as active:
        yield active


def _probe_for(ctx: Any) -> Any:
    try:
        return roles_tool.SessionProbe(ctx.session)
    except Exception:  # health: allow BLE001 -- a missing session binding skips the probe
        return None


@plugin.setup
def setup(ctx: SetupContext):
    services = ctx.services
    scope: RoleScope | None = None
    try:
        scope = _scope_for(services)
        set_fallback_scope(scope)
    except Exception:  # health: allow BLE001 -- setup still provides cleanup when services are partial
        scope = None
    cleanup_home: Path | None
    try:
        cleanup_home = Path(services.profile_home)
    except Exception:  # health: allow BLE001 -- partial services may omit profile_home
        cleanup_home = None

    def cleanup() -> None:
        if scope is not None:
            remove_fallback_scope(scope.profile_home, expected=scope)
        elif cleanup_home is not None:
            remove_fallback_scope(cleanup_home)
        runtime.cleanup_services(ctx.services)

    return cleanup


plugin.tool(
    tools.project_work,
    toolset="projects",
    summary="Bind supervised project work, dispose submissions, inspect state or recover deliveries.",
    emoji="🗂️",
)
plugin.tool(
    tools.project_turn_in,
    toolset="projects",
    summary="Turn in an outcome or settle a thread in one call and end the turn cleanly.",
    emoji="📥",
    never_parallel=True,
)
plugin.tool(
    tools.project_thread,
    toolset="projects",
    summary="Open, update, promote or hand off a project thread.",
    emoji="🧵",
)
plugin.tool(
    roles_tool.project_role,
    toolset="projects",
    summary="List, read, write, assign or clear named session roles, or create a role-tagged session.",
    emoji="🎭",
    deferrable=False,
)
plugin.tool(
    roles_tool.session_role,
    toolset="session-roles",
    summary="Compatibility alias of project_role for listing, writing and assigning session roles.",
    emoji="🎭",
    deferrable=False,
)

plugin.on(turn.before_start)(sdk_hooks.pre_llm_call)
plugin.on(turn.reply_ready)(sdk_hooks.post_llm_call)
plugin.on(turn.end)(sdk_hooks.on_session_end)
plugin.on(session.reset)(roles_lifecycle.hook_session_reset)
plugin.on(session.opened)(roles_lifecycle.hook_session_open)
plugin.on(turn.end)(roles_lifecycle.hook_session_end)
plugin.on(session.deleted)(roles_lifecycle.hook_session_delete)


def _render_role_prompt(prompt: PromptSession, services: Services) -> str:
    with _services_scope(services):
        return roles_resolver.render_section(
            {
                "session_id": prompt.session_id,
                "conversation_id": prompt.conversation_id,
                "platform": prompt.platform,
                "fork_origin": prompt.fork_origin,
                "in_delegated_child": prompt.in_delegated_child,
            },
            sessions=services.sessions,
        )


plugin.system_prompt_section("session-roles.role", _render_role_prompt, max_chars=4000)


@plugin.command(
    "role",
    description="View or set this session's behavioral role",
    args_hint="<name|off|show|list|icon>",
)
def _role_command(ctx: CommandContext, raw_args: str) -> str:
    probe = _probe_for(ctx)
    with _services_scope(ctx.services, probe=probe):
        return roles_commands.handle_role_command(
            raw_args,
            session_id=ctx.session_id,
            session_key=ctx.session_key,
            platform=ctx.platform,
            source=ctx.source,
            probe=probe,
        )


def _wrap_cli(handler: Any) -> Any:
    @wraps(handler)
    def run(ctx: Any, values: Mapping[str, Any]) -> Any:
        with _services_scope(ctx.services):
            return handler(ctx, values)

    return run


for _cli_name, _cli_arguments in roles_commands.ROLE_CLI_ARGUMENTS.items():
    _cli_handler = roles_commands.ROLE_CLI_HANDLERS[_cli_name]
    plugin.cli_command(
        _cli_name,
        description=(_cli_handler.__doc__ or _cli_name),
        arguments=_cli_arguments,
    )(_wrap_cli(_cli_handler))


@plugin.rpc("state")
def _rpc_state(ctx: RpcContext, params: Mapping[str, object]) -> dict[str, Any]:
    with _services_scope(ctx.services):
        return roles_service.build_state()


# ── compatibility hooks for the delegated MCP bridge ────────────────────────

TOOL_SCHEMA = roles_tool.TOOL_SCHEMA


def render_section(session_info: Mapping[str, Any] | None = None, **kwargs: Any) -> str:
    """Prompt text for a session role using the active profile scope."""
    return roles_resolver.render_section(
        dict(session_info or {}),
        ctx=kwargs.get("ctx"),
        sessions=kwargs.get("sessions"),
        project_owner_resolver=kwargs.get("project_owner_resolver"),
    )


def require_operator(
    session_id: str | None,
    *,
    allow_delegation_result: bool = False,
    probe: Any = None,
    sessions: Any = None,
) -> str | None:
    """Operator gate used by the delegated MCP bridge and tools."""
    return roles_tool.require_operator(
        session_id,
        allow_delegation_result=allow_delegation_result,
        probe=probe,
        sessions=sessions,
    )


def handle_session_role(
    args: dict[str, Any] | None,
    *,
    session_id: str | None = None,
    task_id: str | None = None,
    probe: Any = None,
) -> str:
    """JSON tool handler exported for the delegated MCP bridge."""
    return roles_tool.handle_session_role(
        args, session_id=session_id, task_id=task_id, probe=probe
    )


__all__ = [
    "TOOL_SCHEMA",
    "handle_session_role",
    "plugin",
    "render_section",
    "require_operator",
]
