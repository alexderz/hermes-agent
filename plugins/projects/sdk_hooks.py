"""SDK event adapters for the Projects native hooks."""

from __future__ import annotations

from typing import Any, Callable, Optional

from hermes_sdk import HookContext
from hermes_sdk.hooks import AddContext, BlockTurn, TurnEnded, TurnInput, TurnReply

from .hooks import ProjectsHooks
from .runtime import runtime_for_context


def _injector(ctx: HookContext) -> Optional[Callable[[str], bool]]:
    try:
        session = ctx.session
    except Exception:  # health: allow BLE001 -- an unbound session simply has no injector
        return None
    inject = getattr(session, "inject", None)
    return inject if callable(inject) else None


def pre_llm_call(ctx: HookContext, event: TurnInput):
    service = runtime_for_context(ctx)
    inject = _injector(ctx)
    outcome = ProjectsHooks(service, inject=inject).pre_llm_call(
        str(event.session_id or ""), event.user_message
    )
    if outcome:
        if outcome.get("action") == "block":
            return BlockTurn(message=str(outcome["message"]))
        if outcome.get("action") == "add_context":
            return AddContext(text=str(outcome["context"]))
    return None


def post_llm_call(ctx: HookContext, event: TurnReply) -> None:
    service = runtime_for_context(ctx)
    inject = _injector(ctx)
    ProjectsHooks(service, inject=inject).post_llm_call(
        str(event.session_id or ""), str(event.assistant_response or ""),
    )


def on_session_end(ctx: HookContext, event: TurnEnded) -> None:
    service = runtime_for_context(ctx)
    inject = _injector(ctx)
    ProjectsHooks(service, inject=inject).on_session_end(
        str(event.session_id or ""),
        completed=bool(event.completed),
        failed=bool(event.failed),
        interrupted=bool(event.interrupted),
        turn_exit_reason=event.turn_exit_reason,
    )


__all__ = ["on_session_end", "post_llm_call", "pre_llm_call"]
