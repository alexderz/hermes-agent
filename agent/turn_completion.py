"""Generic clean turn-completion seam for tools.

A tool may end the current turn cleanly with its own final response instead of reaching
another model call. The active turn binds a sink around tool execution; a tool calls
``request_turn_completion(final_response, reason=...)`` and the turn loop turns that
into the closing assistant message. This is plugin-agnostic: no tool or plugin names
live here and the sink is unset outside a turn (e.g. delegated/MCP calls), where the
request returns ``False``.
"""

from __future__ import annotations

import threading
from contextlib import contextmanager
from contextvars import ContextVar, Token
from dataclasses import dataclass
from typing import Any, Iterator, Optional

from tools.context import call_abandoned

_TOOL_COMPLETED_TURN_REASON = "tool_completed_turn"
_TOOL_COMPLETED_TURN_PREFIX = f"{_TOOL_COMPLETED_TURN_REASON}("
_MAX_REASON_LENGTH = 80


@dataclass(frozen=True)
class ToolTurnCompletion:
    """Outcome requested by a tool that completes the current turn cleanly."""

    final_response: str
    reason: str = _TOOL_COMPLETED_TURN_REASON


def normalize_turn_completion_reason(reason: str) -> str:
    """Return ``reason`` under the reserved ``tool_completed_turn`` namespace.

    Internal exit reasons (``session_persistence_failed``, ``pre_llm_call_blocked``, ...)
    must never be reachable from a tool-supplied reason, so any custom detail is wrapped
    as ``tool_completed_turn(<cleaned>)`` and the canonical value stays bare.
    """
    cleaned = " ".join(str(reason or "").split()).strip()
    if not cleaned or cleaned == _TOOL_COMPLETED_TURN_REASON:
        return _TOOL_COMPLETED_TURN_REASON
    if cleaned.startswith(_TOOL_COMPLETED_TURN_PREFIX):
        return cleaned[:_MAX_REASON_LENGTH]
    cleaned = cleaned.rstrip(")").strip()
    if not cleaned:
        return _TOOL_COMPLETED_TURN_REASON
    return f"{_TOOL_COMPLETED_TURN_PREFIX}{cleaned[:_MAX_REASON_LENGTH]})"


def is_tool_turn_completion_reason(reason: Any) -> bool:
    """Whether ``reason`` is the canonical value or a custom ``tool_completed_turn(...)``."""
    value = str(reason or "")
    return value == _TOOL_COMPLETED_TURN_REASON or value.startswith(_TOOL_COMPLETED_TURN_PREFIX)


class _TurnCompletionSink:
    """Closeable, lock-guarded binding for one turn's completion target.

    Closing the sink in the turn scope's ``finally`` fences any worker that copied the
    context and outlived the scope (timeout/``/stop`` abandonment): its late request
    returns ``False`` instead of mutating an agent during a later turn.
    """

    def __init__(self, agent: Any) -> None:
        self._agent = agent
        self._closed = False
        self._lock = threading.Lock()

    def close(self) -> None:
        with self._lock:
            self._closed = True

    def request(self, completion: ToolTurnCompletion) -> bool:
        with self._lock:
            if self._closed:
                return False
            self._agent._tool_turn_completion = completion
            return True


_active_turn_completion_sink: ContextVar[Optional[_TurnCompletionSink]] = ContextVar(
    "active_turn_completion_sink", default=None
)


def bind_turn_completion_sink(agent: Any) -> Token:
    """Bind ``agent`` as the turn that tool calls may complete. Returns a reset token."""
    sink = _TurnCompletionSink(agent) if agent is not None else None
    return _active_turn_completion_sink.set(sink)


def reset_turn_completion_sink(token: Token) -> None:
    """Restore the previous turn-completion sink."""
    _active_turn_completion_sink.reset(token)


@contextmanager
def turn_completion_scope(agent: Any) -> Iterator[None]:
    """Bind ``agent`` as the active turn-completion sink for the duration of tool execution.

    Passing ``None`` explicitly unbinds a nested child dispatch (delegation) so a child
    never inherits its parent's open sink.
    """
    sink = _TurnCompletionSink(agent) if agent is not None else None
    token = _active_turn_completion_sink.set(sink)
    try:
        yield
    except BaseException:
        if sink is not None:
            sink.close()
        if agent is not None:
            agent._tool_turn_completion = None
        raise
    finally:
        if sink is not None:
            sink.close()
        _active_turn_completion_sink.reset(token)


def request_turn_completion(
    final_response: str, *, reason: str = _TOOL_COMPLETED_TURN_REASON
) -> bool:
    """Ask the active native turn to end cleanly with ``final_response``.

    Returns ``False`` when no native turn is bound (delegated/MCP call), the response
    is empty, the turn scope has closed, or the calling tool worker was abandoned;
    callers keep their durable state and tell the model honestly.
    """
    sink = _active_turn_completion_sink.get()
    if sink is None:
        return False
    if not isinstance(final_response, str) or not final_response.strip():
        return False
    abandoned = call_abandoned.get()
    if abandoned is not None and abandoned.is_set():
        return False
    return sink.request(
        ToolTurnCompletion(
            final_response=final_response,
            reason=normalize_turn_completion_reason(reason),
        )
    )


def active_turn_completion(agent: Any) -> Optional[ToolTurnCompletion]:
    """The completion requested during this turn, or ``None``."""
    completion = getattr(agent, "_tool_turn_completion", None)
    return completion if isinstance(completion, ToolTurnCompletion) else None


def turn_completion_pending(agent: Any) -> bool:
    """Whether a tool already requested clean completion for this turn."""
    return active_turn_completion(agent) is not None


def skip_remaining_after_turn_completion(
    agent: Any, messages: list, remaining, effective_task_id: str
) -> bool:
    """Append one clean skipped result for sibling calls after a turn-completing tool."""
    if not remaining:
        return True
    from agent.tool_executor import _append_skipped_tool_results

    return _append_skipped_tool_results(
        agent, messages, remaining, effective_task_id,
        content="[Tool execution skipped — {name} was not started. An earlier tool call completed the turn.]",
        flush_stage="skipped tool result",
    )


__all__ = [
    "ToolTurnCompletion",
    "active_turn_completion",
    "bind_turn_completion_sink",
    "is_tool_turn_completion_reason",
    "normalize_turn_completion_reason",
    "request_turn_completion",
    "reset_turn_completion_sink",
    "skip_remaining_after_turn_completion",
    "turn_completion_pending",
    "turn_completion_scope",
]
