"""Projects plugin: durable project work, one-call turn-in, threads and handoffs.

Importing this package performs no I/O: the store and runtime open lazily on first
tool call or hook event. ``plugin`` declares the SDK tools and hook subscriptions.
"""

from __future__ import annotations

from hermes_sdk import Plugin, SetupContext, turn

from . import runtime, sdk_hooks, tools

plugin = Plugin()


@plugin.setup
def setup(ctx: SetupContext):
    def cleanup() -> None:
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

plugin.on(turn.before_start)(sdk_hooks.pre_llm_call)
plugin.on(turn.reply_ready)(sdk_hooks.post_llm_call)
plugin.on(turn.end)(sdk_hooks.on_session_end)

__all__ = ["plugin"]
