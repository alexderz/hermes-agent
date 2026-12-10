"""Session roles: a named prompt section for operator chats.

Importing this package does not touch the profile or register anything.
``register`` wires the prompt section, slash command, CLI, tool, RPC, and hooks.
"""

from __future__ import annotations

from typing import Any

from .commands import handle_role_command, run_cli, setup_cli
from .lifecycle import (
    on_session_delete,
    on_session_end,
    on_session_open,
    on_session_reset,
)
from .resolver import render_section
from .service import build_state
from .tool import TOOL_SCHEMA, handle_session_role, install


def rpc_state(
    params: Any = None, *, session_id: str | None = None, **kwargs: Any
) -> dict[str, Any]:
    return build_state()


def register(ctx: Any) -> None:
    install(ctx)

    def _render(session_info: Any, _ctx: Any = ctx) -> str:
        return render_section(session_info, ctx=_ctx)

    ctx.register_system_prompt_section(
        "session-roles.role",
        _render,
        position="after_memory",
        max_chars=4000,
    )
    ctx.register_command(
        "role",
        handle_role_command,
        description="View or set this session's behavioral role",
        args_hint="<name|off|show|list|icon>",
    )
    ctx.register_cli_command(
        "role",
        "Manage named session roles and chat assignments",
        setup_cli,
        run_cli,
    )
    ctx.register_tool(
        name="session_role",
        toolset="session-roles",
        schema=TOOL_SCHEMA,
        handler=handle_session_role,
        description=TOOL_SCHEMA["description"],
        deferrable=False,
    )
    ctx.register_rpc("state", rpc_state)
    ctx.register_hook("on_session_reset", on_session_reset)
    ctx.register_hook("on_session_open", on_session_open)
    ctx.register_hook("on_session_end", on_session_end)
    ctx.register_hook("on_session_delete", on_session_delete)
