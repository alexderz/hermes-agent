"""Clean tool turn completion through the real AIAgent turn loop.

A tool that requests turn completion ends the turn with its own response and ZERO
extra model call, preserving concurrent steers (ticketed and ticketless), usage,
and normal lifecycle hooks. Failures before the request keep the turn alive.
"""

from __future__ import annotations

import contextvars
import json
import threading
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from hermes_state import SessionDB
from run_agent import AIAgent
from tests.agent.test_run_agent import _make_tool_defs, _mock_response, _mock_tool_call
from tools.context import clear_current_thread_interrupt
from tools.registry import registry

SESSION = "tool-turn-completion"


@pytest.fixture(autouse=True)
def _clean_interrupt():
    yield
    clear_current_thread_interrupt()


@pytest.fixture(autouse=True)
def _no_plugin_discovery(monkeypatch):
    monkeypatch.setattr("hermes_cli.plugins.discover_plugins", lambda: None)


def _agent(db: SessionDB, *, max_iterations: int = 10) -> AIAgent:
    with (
        patch("tools.schemas.get_tool_definitions", return_value=_make_tool_defs("web_search", "finish_turn_tool")),
        patch("tools.schemas.check_toolset_requirements", return_value={}),
        patch("agent.process_bootstrap.OpenAI"),
        patch("agent.model_metadata.fetch_model_metadata", return_value={}),
    ):
        agent = AIAgent(
            api_key="test-key-1234567890", base_url="https://openrouter.ai/api/v1",
            model="test/model", quiet_mode=True, skip_context_files=True, skip_memory=True,
            session_db=db, session_id=SESSION, max_iterations=max_iterations,
        )
    agent.client = MagicMock()
    agent._disable_streaming = True
    agent._cached_system_prompt = "You are helpful."
    agent._use_prompt_caching = False
    agent.tool_delay = 0
    agent.compression_enabled = False
    agent.save_trajectories = False
    return agent


def _capturing_hooks(monkeypatch):
    events: list[tuple[str, dict]] = []

    def fake_invoke(name, **kwargs):
        events.append((name, kwargs))
        return []

    monkeypatch.setattr("hermes_cli.lifecycle.invoke_hook", fake_invoke)
    monkeypatch.setattr("hermes_cli.lifecycle.has_hook", lambda name: True)
    return events


def _tool_handler(handler):
    """Patch dispatch for the registered test tool only; keep other calls loud."""

    def dispatch(name, args, task_id, **kwargs):
        if name == "finish_turn_tool":
            return handler(args)
        raise AssertionError(f"unexpected tool dispatch: {name}")

    return dispatch


def test_tool_requested_completion_ends_turn_with_zero_extra_model_call(tmp_path, monkeypatch):
    db = SessionDB(tmp_path / "state.db")
    try:
        agent = _agent(db)
        events = _capturing_hooks(monkeypatch)
        calls = []

        def handler(_args):
            from agent.turn_completion import request_turn_completion

            assert request_turn_completion("Submitted: build passed all checks.", reason="tool_completed_turn") is True
            return json.dumps({"ok": True, "saved": True})

        responses = [
            _mock_response(
                content="", finish_reason="tool_calls",
                tool_calls=[_mock_tool_call(name="finish_turn_tool", arguments="{}", call_id="c1")],
                usage={"prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18},
            )
        ]
        agent._interruptible_api_call = lambda kw: calls.append(kw) or responses.pop(0)
        with patch("tools.calls.handle_function_call", side_effect=_tool_handler(handler)):
            result = agent.run_conversation("finish the job")

        assert result["api_calls"] == 1
        assert len(calls) == 1
        assert result["completed"] is True
        assert result["interrupted"] is False
        assert result["failed"] is False
        assert result["final_response"] == "Submitted: build passed all checks."
        assert result["turn_exit_reason"] == "tool_completed_turn"
        assert result["total_tokens"] == 18
        # Visible closing assistant row, never a hidden interrupted placeholder.
        assert result["messages"][-1]["role"] == "assistant"
        assert result["messages"][-1]["content"] == "Submitted: build passed all checks."
        assert result["messages"][-1].get("display_kind") != "hidden"
        assert not any(
            m.get("role") == "assistant" and "interrupted" in str(m.get("content", "")).lower()
            for m in result["messages"][-2:]
        )
        hook_names = [name for name, _ in events]
        assert "post_llm_call" in hook_names
        assert "on_session_end" in hook_names
        end = next(kwargs for name, kwargs in events if name == "on_session_end")
        assert end["completed"] is True
        assert end["interrupted"] is False
        assert end["failed"] is False
    finally:
        db.close()


def test_clean_completion_on_final_iteration_reports_completed(tmp_path, monkeypatch):
    db = SessionDB(tmp_path / "state.db")
    try:
        agent = _agent(db, max_iterations=1)
        _capturing_hooks(monkeypatch)

        def handler(_args):
            from agent.turn_completion import request_turn_completion

            assert request_turn_completion("Done on the final iteration.") is True
            return json.dumps({"ok": True})

        agent._interruptible_api_call = lambda kw: _mock_response(
            content="", finish_reason="tool_calls",
            tool_calls=[_mock_tool_call(name="finish_turn_tool", arguments="{}", call_id="c1")],
        )
        with patch("tools.calls.handle_function_call", side_effect=_tool_handler(handler)):
            result = agent.run_conversation("finish on the last iteration")

        assert result["api_calls"] == 1
        assert result["completed"] is True
        assert result["interrupted"] is False
        assert result["failed"] is False
        assert result["final_response"] == "Done on the final iteration."
    finally:
        db.close()


@pytest.mark.parametrize("ticketed", [False, True])
def test_concurrent_steer_preserved_not_spliced_or_dropped(tmp_path, monkeypatch, ticketed):
    db = SessionDB(tmp_path / "state.db")
    try:
        agent = _agent(db)
        _capturing_hooks(monkeypatch)
        steer_text = "also check the docs"

        def handler(_args):
            from agent.turn_completion import request_turn_completion

            if ticketed:
                assert agent.steer("ticketed follow-up", ticket="transfer-1") is True
                assert agent.steer(steer_text) is True
            else:
                assert agent.steer(steer_text) is True
                assert agent.steer("ticketed follow-up", ticket="transfer-1") is True
            assert request_turn_completion("Submitted cleanly.") is True
            return json.dumps({"ok": True})

        agent._interruptible_api_call = lambda kw: _mock_response(
            content="", finish_reason="tool_calls",
            tool_calls=[_mock_tool_call(name="finish_turn_tool", arguments="{}", call_id="c1")],
        )
        with patch("tools.calls.handle_function_call", side_effect=_tool_handler(handler)):
            result = agent.run_conversation("finish the job")

        # No steer row was spliced before the closing assistant row.
        assert result["messages"][-1]["role"] == "assistant"
        assert result["messages"][-1]["content"] == "Submitted cleanly."
        assert not any(
            m.get("role") == "user" and steer_text in str(m.get("content", ""))
            for m in result["messages"][1:]
        )
        # Both steers stay in the agent: ticketless is handed back, ticketed stays withdrawable.
        assert result.get("pending_steer") == steer_text
        assert agent._pending_steer == "ticketed follow-up"
        assert agent.withdraw_steer("transfer-1") is True
        assert agent._pending_steer is None
        assert agent.withdraw_steer("transfer-1") is False
        assert result["completed"] is True
    finally:
        db.close()


def test_tool_failure_before_request_keeps_turn_alive_and_recovers(tmp_path, monkeypatch):
    db = SessionDB(tmp_path / "state.db")
    try:
        agent = _agent(db)
        _capturing_hooks(monkeypatch)
        seen = []

        def handler(_args):
            seen.append("call")
            if len(seen) == 1:
                return json.dumps({"ok": False, "repairable": True, "error": "disk full"})
            from agent.turn_completion import request_turn_completion

            assert request_turn_completion("Submitted after retry.") is True
            return json.dumps({"ok": True})

        responses = [
            _mock_response(
                content="", finish_reason="tool_calls",
                tool_calls=[_mock_tool_call(name="finish_turn_tool", arguments="{}", call_id="c1")],
            ),
            _mock_response(
                content="", finish_reason="tool_calls",
                tool_calls=[_mock_tool_call(name="finish_turn_tool", arguments="{}", call_id="c2")],
            ),
        ]
        calls = []
        agent._interruptible_api_call = lambda kw: calls.append(kw) or responses.pop(0)
        with patch("tools.calls.handle_function_call", side_effect=_tool_handler(handler)):
            result = agent.run_conversation("submit the result")

        assert len(calls) == 2
        assert seen == ["call", "call"]
        assert result["completed"] is True
        assert result["final_response"] == "Submitted after retry."
    finally:
        db.close()


def test_sibling_tools_after_completing_tool_do_not_execute(tmp_path, monkeypatch):
    db = SessionDB(tmp_path / "state.db")
    try:
        agent = _agent(db)
        _capturing_hooks(monkeypatch)
        executed = []

        def handler(_args):
            from agent.turn_completion import request_turn_completion

            assert request_turn_completion("First tool closed the turn.") is True
            executed.append("finish_turn_tool")
            return json.dumps({"ok": True})

        def dispatch(name, args, task_id, **kwargs):
            if name == "finish_turn_tool":
                return handler(args)
            executed.append(name)
            return "should not run"

        agent._interruptible_api_call = lambda kw: _mock_response(
            content="", finish_reason="tool_calls",
            tool_calls=[
                _mock_tool_call(name="finish_turn_tool", arguments="{}", call_id="c1"),
                _mock_tool_call(name="web_search", arguments='{"q":"x"}', call_id="c2"),
            ],
        )
        # Register a never_parallel entry so the planner keeps the batch sequential.
        registry.deregister("finish_turn_tool")
        registry.register(
            name="finish_turn_tool", toolset="sample_plugin", schema={"name": "finish_turn_tool", "parameters": {}},
            handler=lambda args, **kw: json.dumps({"ok": True}), never_parallel=True,
        )
        try:
            with patch("tools.calls.handle_function_call", side_effect=dispatch):
                result = agent.run_conversation("finish the job")
        finally:
            registry.deregister("finish_turn_tool")

        assert executed == ["finish_turn_tool"]
        assert result["api_calls"] == 1
        assert result["completed"] is True
        tool_rows = [m for m in result["messages"] if m.get("role") == "tool"]
        assert len(tool_rows) == 2
        assert "skipped" in tool_rows[1]["content"].lower()
    finally:
        db.close()


def test_reason_normalization_namespaces_custom_and_reserved_reasons():
    from agent.turn_completion import (
        is_tool_turn_completion_reason,
        normalize_turn_completion_reason,
    )

    assert normalize_turn_completion_reason("") == "tool_completed_turn"
    assert normalize_turn_completion_reason("   ") == "tool_completed_turn"
    assert normalize_turn_completion_reason("tool_completed_turn") == "tool_completed_turn"
    assert normalize_turn_completion_reason("custom_done") == "tool_completed_turn(custom_done)"
    assert normalize_turn_completion_reason("session_persistence_failed") == (
        "tool_completed_turn(session_persistence_failed)"
    )
    assert normalize_turn_completion_reason("  line\none  ") == "tool_completed_turn(line one)"
    assert normalize_turn_completion_reason("stray)") == "tool_completed_turn(stray)"
    assert normalize_turn_completion_reason("tool_completed_turn(custom)") == (
        "tool_completed_turn(custom)"
    )
    assert len(normalize_turn_completion_reason("x" * 200)) <= 80 + len("tool_completed_turn()")
    assert is_tool_turn_completion_reason("tool_completed_turn") is True
    assert is_tool_turn_completion_reason("tool_completed_turn(custom_done)") is True
    assert is_tool_turn_completion_reason("session_persistence_failed") is False
    assert is_tool_turn_completion_reason(None) is False


@pytest.mark.parametrize(
    "reason",
    ["custom_done", "session_persistence_failed", "pre_llm_call_blocked"],
)
def test_custom_or_reserved_reason_on_final_iteration_keeps_short_reply_intact(
    tmp_path, monkeypatch, reason
):
    db = SessionDB(tmp_path / "state.db")
    try:
        agent = _agent(db, max_iterations=1)
        _capturing_hooks(monkeypatch)

        def handler(_args):
            from agent.turn_completion import request_turn_completion

            assert request_turn_completion("OK", reason=reason) is True
            return json.dumps({"ok": True})

        agent._interruptible_api_call = lambda kw: _mock_response(
            content="", finish_reason="tool_calls",
            tool_calls=[_mock_tool_call(name="finish_turn_tool", arguments="{}", call_id="c1")],
        )
        with patch("tools.calls.handle_function_call", side_effect=_tool_handler(handler)):
            result = agent.run_conversation("finish on the last iteration")

        assert result["api_calls"] == 1
        assert result["turn_exit_reason"] == f"tool_completed_turn({reason})"
        assert result["completed"] is True
        assert result["failed"] is False
        assert result["interrupted"] is False
        assert result["final_response"] == "OK"
        assert "vetoed" not in result
        assert result.get("error") is None
        assert agent._tool_turn_completion is None
    finally:
        db.close()


def test_never_parallel_plugin_tool_is_serialized_but_runs_on_worker_thread(tmp_path, monkeypatch):
    db = SessionDB(tmp_path / "state.db")
    try:
        agent = _agent(db)
        _capturing_hooks(monkeypatch)
        main_tid = threading.get_ident()
        worker_tids: list[int] = []

        def handler(_args):
            from agent.turn_completion import request_turn_completion

            worker_tids.append(threading.get_ident())
            assert request_turn_completion("Completed from worker.") is True
            return json.dumps({"ok": True})

        registry.deregister("finish_turn_tool")
        registry.register(
            name="finish_turn_tool", toolset="sample_plugin", schema={"name": "finish_turn_tool", "parameters": {}},
            handler=lambda args, **kw: json.dumps({"ok": True}), never_parallel=True,
        )
        try:
            from agent.tool_dispatch_helpers import _classify_batch_admission, _plan_tool_batch_segments

            calls = [
                _mock_tool_call(name="finish_turn_tool", arguments="{}", call_id="p1"),
                _mock_tool_call(name="finish_turn_tool", arguments="{}", call_id="p2"),
            ]
            assert _classify_batch_admission(calls[0], None).barrier is not None
            segments = _plan_tool_batch_segments(calls)
            assert segments and all(kind == "sequential" for kind, _ in segments)

            agent._interruptible_api_call = lambda kw: _mock_response(
                content="", finish_reason="tool_calls",
                tool_calls=[_mock_tool_call(name="finish_turn_tool", arguments="{}", call_id="c1")],
            )
            with patch("tools.calls.handle_function_call", side_effect=_tool_handler(handler)):
                result = agent.run_conversation("complete from a plugin tool")
        finally:
            registry.deregister("finish_turn_tool")

        assert worker_tids == [worker_tids[0]]
        assert worker_tids[0] != main_tid
        assert result["completed"] is True
        assert result["final_response"] == "Completed from worker."
        assert result["turn_exit_reason"] == "tool_completed_turn"
    finally:
        db.close()


def test_closed_scope_captured_context_cannot_complete_a_later_turn():
    from agent.turn_completion import ToolTurnCompletion, request_turn_completion, turn_completion_scope

    agent = SimpleNamespace(_tool_turn_completion=None)
    with turn_completion_scope(agent):
        stale_context = contextvars.copy_context()
    assert agent._tool_turn_completion is None

    sentinel = ToolTurnCompletion(final_response="Next turn reply.")
    agent._tool_turn_completion = sentinel
    assert stale_context.run(request_turn_completion, "Stale worker reply.") is False
    assert agent._tool_turn_completion is sentinel


def test_abandoned_worker_call_cannot_complete_turn():
    from agent.turn_completion import request_turn_completion, turn_completion_scope
    from tools.context import bound_call_abandoned

    agent = SimpleNamespace(_tool_turn_completion=None)
    abandoned = threading.Event()
    abandoned.set()
    with turn_completion_scope(agent), bound_call_abandoned(abandoned):
        assert request_turn_completion("Abandoned reply.") is False
        assert agent._tool_turn_completion is None

    live = threading.Event()
    with turn_completion_scope(agent), bound_call_abandoned(live):
        assert request_turn_completion("Live reply.") is True
        assert agent._tool_turn_completion is not None
        assert agent._tool_turn_completion.final_response == "Live reply."


def test_delegated_child_thread_cannot_complete_parent_turn():
    from agent.turn_completion import request_turn_completion, turn_completion_scope

    parent = SimpleNamespace(_tool_turn_completion=None)
    child_result: dict[str, bool] = {}
    with turn_completion_scope(parent):
        with turn_completion_scope(None):
            child_context = contextvars.copy_context()

            def run_child():
                child_result["ok"] = child_context.run(
                    request_turn_completion, "Child reply."
                )

            child = threading.Thread(target=run_child)
            child.start()
            child.join(timeout=5.0)
            assert not child.is_alive()
        assert child_result == {"ok": False}
        assert parent._tool_turn_completion is None
        assert request_turn_completion("Parent reply.") is True
        assert parent._tool_turn_completion is not None
        assert parent._tool_turn_completion.final_response == "Parent reply."
