"""Unit tests for stateful T3EventProjector and OpenAI transcript projection."""

from __future__ import annotations

import json
import logging
import sys
from pathlib import Path
from typing import Any

import pytest

_PLUGIN_DIR = str(Path(__file__).resolve().parents[1])
if _PLUGIN_DIR not in sys.path:
    sys.path.insert(0, _PLUGIN_DIR)

from projector import (
    EMPTY_COMPLETION_REAUTH_HINT,
    T3EventProjector,
    deterministic_call_id,
    sanitize_preview,
)
import itertools


def test_sequence_dedupe_and_incremental_text_deltas() -> None:
    deltas: list[str] = []
    busy_events: list[tuple[str, str | None]] = []

    proj = T3EventProjector(
        stream_callback=deltas.append,
        busy_callback=lambda st, run_id=None: busy_events.append((st, run_id)),
    )
    proj.feed({
        "kind": "snapshot",
        "sequence": 2,
        "projection": {
            "thread": {"tags": ["hermes-managed"]},
            "runs": [{"id": "run-1", "status": "preparing"}],
            "turnItems": [],
        },
    })
    proj.feed({"kind": "synchronized"})
    assert proj.saw_synchronized is True
    assert proj.last_sequence == 2
    assert proj.active_run_id == "run-1"
    assert busy_events == [("preparing", "run-1")]

    # Duplicate sequence <= 2 must be silently dropped.
    proj.feed({
        "kind": "event",
        "sequence": 2,
        "event": {
            "type": "turn-item.updated",
            "payload": {"type": "assistant_message", "itemId": "msg-1", "text": "DUPLICATE"},
        },
    })
    assert deltas == []

    # Monotonic updates compute exact incremental deltas.
    proj.feed({
        "kind": "event",
        "sequence": 3,
        "event": {"type": "run.updated", "payload": {"runId": "run-1", "status": "running"}},
    })
    proj.feed({
        "kind": "event",
        "sequence": 4,
        "event": {
            "type": "turn-item.updated",
            "payload": {"type": "assistant_message", "itemId": "msg-1", "text": "Hello"},
        },
    })
    proj.feed({
        "kind": "event",
        "sequence": 5,
        "event": {
            "type": "turn-item.updated",
            "payload": {"type": "assistant_message", "itemId": "msg-1", "text": "Hello, world!"},
        },
    })
    # Replay of seq 4 & 5 after reconnect must be dropped silently.
    proj.feed({
        "kind": "event",
        "sequence": 5,
        "event": {
            "type": "turn-item.updated",
            "payload": {"type": "assistant_message", "itemId": "msg-1", "text": "Hello, world!"},
        },
    })
    proj.feed({
        "kind": "event",
        "sequence": 6,
        "event": {"type": "run.updated", "payload": {"runId": "run-1", "status": "completed"}},
    })

    assert deltas == ["Hello", ", world!"]
    assert busy_events == [("preparing", "run-1"), ("running", "run-1")]
    assert proj.is_terminal is True
    result = proj.finalize_turn()
    assert result.completed is True
    assert result.interrupted is False
    assert result.error is None
    assert result.final_response == "Hello, world!"
    assert result.last_sequence == 6
    assert result.messages == [{"role": "assistant", "content": "Hello, world!"}]


def test_reasoning_and_all_tool_item_types_with_sanitized_previews() -> None:
    reasoning_deltas: list[str] = []
    tool_events: list[tuple[Any, ...]] = []

    def on_tool(event_type: str, name: str, preview: Any, args: Any, **kwargs: Any) -> None:
        tool_events.append((event_type, name, preview, args, kwargs))

    proj = T3EventProjector(
        reasoning_callback=reasoning_deltas.append,
        tool_progress_callback=on_tool,
    )
    events = [
        {"kind": "event", "sequence": 1, "event": {"type": "run.updated", "payload": {"runId": "r1", "status": "starting"}}},
        {"kind": "event", "sequence": 2, "event": {"type": "turn-item.updated", "payload": {"type": "reasoning", "itemId": "th1", "text": "Thinking"}}},
        {"kind": "event", "sequence": 3, "event": {"type": "turn-item.updated", "payload": {"type": "reasoning", "itemId": "th1", "text": "Thinking deeply"}}},
        {"kind": "event", "sequence": 4, "event": {"type": "turn-item.updated", "payload": {
            "type": "command_execution",
            "itemId": "cmd1",
            "command": "curl -H 'Authorization: Bearer secret-canary-999' https://example.test",
            "status": "running",
        }}},
        {"kind": "event", "sequence": 5, "event": {"type": "turn-item.updated", "payload": {
            "type": "command_execution",
            "itemId": "cmd1",
            "command": "curl -H 'Authorization: Bearer secret-canary-999' https://example.test",
            "status": "completed",
            "exitCode": 0,
            "aggregatedOutput": "ok",
            "durationMs": 125,
        }}},
        {"kind": "event", "sequence": 6, "event": {"type": "turn-item.updated", "payload": {
            "type": "file_change",
            "itemId": "fc1",
            "changes": [{"kind": {"type": "update"}, "path": "src/app.py"}],
            "status": "completed",
        }}},
        {"kind": "event", "sequence": 7, "event": {"type": "turn-item.updated", "payload": {
            "type": "file_search",
            "itemId": "fs1",
            "query": "T3RpcClient",
            "status": "completed",
            "result": ["rpc_client.py"],
        }}},
        {"kind": "event", "sequence": 8, "event": {"type": "turn-item.updated", "payload": {
            "type": "web_search",
            "itemId": "ws1",
            "query": "effect rpc spec",
            "status": "completed",
            "result": {"hits": 2},
        }}},
        {"kind": "event", "sequence": 9, "event": {"type": "turn-item.updated", "payload": {
            "type": "mcp_tool_call",
            "itemId": "mcp1",
            "server": "hermes-tools",
            "tool": "skills_list",
            "arguments": {"category": "smart-home"},
            "status": "completed",
            "result": ["openhue"],
        }}},
        {"kind": "event", "sequence": 10, "event": {"type": "turn-item.updated", "payload": {
            "type": "custom_tool",
            "itemId": "gen1",
            "toolName": "lint_check",
            "arguments": {"target": "all"},
            "status": "completed",
            "output": "clean",
        }}},
        {"kind": "event", "sequence": 11, "event": {"type": "turn-item.updated", "payload": {
            "type": "assistant_message",
            "itemId": "am1",
            "text": "All checks passed.",
        }}},
        {"kind": "event", "sequence": 12, "event": {"type": "run.updated", "payload": {"runId": "r1", "status": "completed"}}},
    ]
    for ev in events:
        proj.feed(ev)

    assert reasoning_deltas == ["Thinking", " deeply"]
    started_events = [e for e in tool_events if e[0] == "tool.started"]
    completed_events = [e for e in tool_events if e[0] == "tool.completed"]
    assert len(started_events) == 6
    assert len(completed_events) == 6

    # Verify deterministic call_id = f"t3_{item_id}" and secret redaction in preview.
    cmd_started = started_events[0]
    assert cmd_started[4]["call_id"] == "t3_cmd1"
    assert "secret-canary-999" not in (cmd_started[2] or "")
    assert completed_events[0][4]["duration"] == pytest.approx(0.125)

    base_messages = [{"role": "user", "content": "Run checks"}]
    turn = proj.finalize_turn(base_messages=base_messages)
    assert turn.completed is True
    assert turn.tool_call_count == 6

    # Verify OpenAI transcript shape and strict alternation.
    msgs = turn.messages
    assert msgs[0] == {"role": "user", "content": "Run checks"}
    # 6 (assistant tool_call + tool result) pairs + 1 final assistant message
    assert len(msgs) == 1 + 6 * 2 + 1
    expected_ids = ["t3_cmd1", "t3_fc1", "t3_fs1", "t3_ws1", "t3_mcp1", "t3_gen1"]
    for idx, cid in enumerate(expected_ids):
        asst_msg = msgs[1 + idx * 2]
        tool_msg = msgs[2 + idx * 2]
        assert asst_msg["role"] == "assistant"
        assert asst_msg["content"] is None
        assert asst_msg["tool_calls"][0]["id"] == cid
        assert json.loads(asst_msg["tool_calls"][0]["function"]["arguments"]) is not None
        assert tool_msg["role"] == "tool"
        assert tool_msg["tool_call_id"] == cid
    assert msgs[1]["reasoning"] == "Thinking deeply"
    assert msgs[-1] == {"role": "assistant", "content": "All checks passed."}

    # Strict alternation check: never two consecutive user or assistant messages.
    for a, b in itertools.pairwise(msgs):
        assert not (a["role"] == b["role"] and a["role"] in {"user", "assistant"})


def test_approval_and_user_input_requests_emit_diagnostics() -> None:
    warnings: list[str] = []
    proj = T3EventProjector(warning_callback=warnings.append)
    proj.feed({
        "kind": "event",
        "sequence": 1,
        "event": {
            "type": "turn-item.updated",
            "payload": {"type": "approval_request", "itemId": "ap1", "title": "Allow rm -rf?"},
        },
    })
    proj.feed({
        "kind": "event",
        "sequence": 2,
        "event": {
            "type": "turn-item.updated",
            "payload": {"type": "user_input_request", "itemId": "ui1", "prompt": "Enter choice"},
        },
    })
    assert len(warnings) == 2
    assert "approval_request" in warnings[0]
    assert "user_input_request" in warnings[1]
    res = proj.finalize_turn()
    assert res.completed is False
    assert res.error is not None and "user_input_request" in res.error
    assert len(res.diagnostics) == 2


def test_unknown_kind_and_event_type_ignored_with_debug_log(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    proj = T3EventProjector()
    proj.feed({"kind": "future_v3_control", "payload": {}})
    proj.feed({"kind": "event", "sequence": 1, "event": {"type": "future.metric", "payload": {"x": 1}}})
    proj.feed({"kind": "event", "sequence": 2, "event": {"type": "turn-item.updated", "payload": {"type": "future_widget", "itemId": "w1"}}})
    assert proj.last_sequence == 2
    log_text = "\n".join(r.getMessage() for r in caplog.records)
    assert "future_v3_control" in log_text
    assert "future.metric" in log_text


def test_empty_completed_turn_flagged_with_reauth_hint() -> None:
    proj = T3EventProjector()
    proj.feed({"kind": "event", "sequence": 1, "event": {"type": "run.updated", "payload": {"runId": "r-empty", "status": "running"}}})
    proj.feed({"kind": "event", "sequence": 2, "event": {"type": "run.updated", "payload": {"runId": "r-empty", "status": "completed"}}})
    res = proj.finalize_turn()
    assert res.completed is False
    assert res.interrupted is False
    assert res.exit_reason == "empty_completion"
    assert res.error == EMPTY_COMPLETION_REAUTH_HINT
    assert "hermes t3 pair" in (res.error or "")


def test_finalize_turn_reconciles_missed_projection_without_duplication() -> None:
    deltas: list[str] = []
    proj = T3EventProjector(stream_callback=deltas.append)
    proj.feed({
        "kind": "event",
        "sequence": 1,
        "event": {"type": "run.updated", "payload": {"runId": "r1", "status": "running"}},
    })
    proj.feed({
        "kind": "event",
        "sequence": 2,
        "event": {"type": "turn-item.updated", "payload": {"type": "assistant_message", "itemId": "a1", "text": "Part 1"}},
    })
    # Simulate WS drop before completion; reconcile from getThreadProjection.
    projection = {
        "runs": [{"id": "r1", "status": "completed"}],
        "turnItems": [
            {"runId": "r1", "type": "command_execution", "itemId": "c9", "command": "pytest", "status": "completed", "exitCode": 0, "aggregatedOutput": "1 passed"},
        ],
        "messages": [
            {"runId": "r1", "id": "m99", "role": "assistant", "text": "Part 1 and Part 2"},
        ],
    }
    res = proj.finalize_turn(projection=projection)
    assert res.completed is True
    assert res.final_response == "Part 1 and Part 2"
    assert res.tool_call_count == 1
    assert res.messages[0]["tool_calls"][0]["id"] == "t3_c9"
    assert res.messages[-1]["content"] == "Part 1 and Part 2"


@pytest.mark.parametrize("terminal_status", ["interrupted", "cancelled", "aborted"])
def test_interrupted_terminal_states(terminal_status: str) -> None:
    proj = T3EventProjector()
    proj.feed({"kind": "event", "sequence": 1, "event": {"type": "run.updated", "payload": {"runId": "r1", "status": "running"}}})
    proj.feed({"kind": "event", "sequence": 2, "event": {"type": "run.updated", "payload": {"runId": "r1", "status": terminal_status}}})
    assert proj.is_terminal is True
    res = proj.finalize_turn()
    assert res.interrupted is True
    assert res.completed is False
    assert res.exit_reason == terminal_status
    as_dict = res.to_dict()
    assert as_dict["interrupted"] is True
    assert as_dict["api_calls"] == 1


def test_failed_run_and_guarded_callbacks_and_helpers() -> None:
    def exploding_cb(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("boom")

    proj = T3EventProjector(
        stream_callback=exploding_cb,
        tool_progress_callback=exploding_cb,
        busy_callback=exploding_cb,
    )
    proj.feed({"kind": "event", "sequence": 1, "event": {"type": "run.updated", "payload": {"runId": "r1", "status": "running"}}})
    proj.feed({"kind": "event", "sequence": 2, "event": {"type": "run.updated", "payload": {"runId": "r1", "status": "failed", "error": "upstream crashed"}}})
    res = proj.finalize_turn()
    assert res.completed is False
    assert res.error == "upstream crashed"

    assert deterministic_call_id("abc-123") == "t3_abc-123"
    assert deterministic_call_id("").startswith("t3_")
    assert "sk-1234567890abcdef" not in (sanitize_preview("key=sk-1234567890abcdef") or "")


@pytest.mark.parametrize("active_status", ["preparing", "starting", "running"])
def test_finalize_turn_non_terminal_status_not_marked_completed(active_status: str) -> None:
    proj = T3EventProjector()
    proj.feed({
        "kind": "event",
        "sequence": 1,
        "event": {"type": "run.updated", "payload": {"runId": "r-live", "status": active_status}},
    })
    proj.feed({
        "kind": "event",
        "sequence": 2,
        "event": {
            "type": "turn-item.updated",
            "payload": {"type": "assistant_message", "itemId": "a1", "text": "Partial output"},
        },
    })
    res = proj.finalize_turn()
    assert res.completed is False
    assert res.interrupted is False
    assert res.exit_reason == f"incomplete_{active_status}"
    assert res.error is not None and active_status in res.error


def test_env_var_secret_redaction_across_preview_args_and_tool_results() -> None:
    tool_events: list[tuple[Any, ...]] = []
    proj = T3EventProjector(
        tool_progress_callback=lambda *a, **kw: tool_events.append((a, kw)),
    )
    cmd = "OPENAI_API_KEY=canary-openai-secret GITHUB_TOKEN=canary-gh-secret env"
    proj.feed({
        "kind": "event",
        "sequence": 1,
        "event": {"type": "run.updated", "payload": {"runId": "r-sec", "status": "running"}},
    })
    proj.feed({
        "kind": "event",
        "sequence": 2,
        "event": {
            "type": "turn-item.updated",
            "payload": {
                "type": "command_execution",
                "itemId": "sec1",
                "command": cmd,
                "status": "completed",
                "exitCode": 0,
                "aggregatedOutput": "OPENAI_API_KEY=canary-openai-secret\nGITHUB_TOKEN=canary-gh-secret",
            },
        },
    })
    proj.feed({
        "kind": "event",
        "sequence": 3,
        "event": {"type": "run.updated", "payload": {"runId": "r-sec", "status": "completed"}},
    })

    started_args, _ = tool_events[0]
    _, completed_kw = tool_events[1]
    # Preview, tool args, and tool result callback must all be redacted.
    assert "canary-openai-secret" not in (started_args[2] or "")
    assert "canary-gh-secret" not in (started_args[2] or "")
    assert "canary-openai-secret" not in json.dumps(started_args[3])
    assert "canary-gh-secret" not in json.dumps(started_args[3])
    assert "canary-openai-secret" not in (completed_kw.get("result") or "")
    assert "canary-gh-secret" not in (completed_kw.get("result") or "")

    res = proj.finalize_turn()
    assert res.completed is True
    # Tool-only turn with no trailing assistant text should not append a spurious empty assistant message.
    assert len(res.messages) == 2
    assert res.messages[0]["role"] == "assistant"
    assert res.messages[1]["role"] == "tool"
    serialized_msgs = json.dumps(res.messages)
    assert "canary-openai-secret" not in serialized_msgs
    assert "canary-gh-secret" not in serialized_msgs


@pytest.mark.parametrize("resolved_status", ["approved", "completed", "denied"])
def test_resolved_approval_item_does_not_flag_approval_blocked(resolved_status: str) -> None:
    proj = T3EventProjector()
    proj.feed({
        "kind": "event",
        "sequence": 1,
        "event": {"type": "run.updated", "payload": {"runId": "r-ap", "status": "running"}},
    })
    proj.feed({
        "kind": "event",
        "sequence": 2,
        "event": {
            "type": "turn-item.updated",
            "payload": {"type": "approval_request", "itemId": "ap-9", "title": "Run tests?", "status": "pending"},
        },
    })
    assert proj.approval_error is not None
    proj.feed({
        "kind": "event",
        "sequence": 3,
        "event": {
            "type": "turn-item.updated",
            "payload": {"type": "approval_request", "itemId": "ap-9", "title": "Run tests?", "status": resolved_status},
        },
    })
    assert proj.approval_error is None
    proj.feed({
        "kind": "event",
        "sequence": 4,
        "event": {
            "type": "turn-item.updated",
            "payload": {
                "type": "command_execution",
                "itemId": "c-ap",
                "command": "pytest",
                "status": "completed",
                "exitCode": 0,
                "aggregatedOutput": "ok",
            },
        },
    })
    proj.feed({
        "kind": "event",
        "sequence": 5,
        "event": {"type": "run.updated", "payload": {"runId": "r-ap", "status": "completed"}},
    })
    res = proj.finalize_turn()
    assert res.completed is True
    assert res.error is None
    assert res.exit_reason == "completed"


def test_assistant_message_turn_item_and_message_event_deduplicate_by_message_id() -> None:
    """T3 emits both turn-item.updated (with messageId) and message.updated (with id); never double-emit."""
    deltas: list[str] = []
    proj = T3EventProjector(stream_callback=deltas.append)
    proj.feed({
        "kind": "event",
        "sequence": 1,
        "event": {"type": "run.started", "payload": {"runId": "r-dedup"}},
    })
    proj.feed({
        "kind": "event",
        "sequence": 2,
        "event": {
            "type": "turn-item.updated",
            "payload": {
                "item": {
                    "id": "turn-item:provider:codex:msg-1",
                    "type": "assistant_message",
                    "messageId": "msg-1",
                    "text": "Hello ",
                }
            },
        },
    })
    proj.feed({
        "kind": "event",
        "sequence": 3,
        "event": {
            "type": "message.updated",
            "payload": {
                "message": {
                    "id": "msg-1",
                    "role": "assistant",
                    "text": "Hello world",
                }
            },
        },
    })
    proj.feed({
        "kind": "event",
        "sequence": 4,
        "event": {
            "type": "turn-item.completed",
            "payload": {
                "item": {
                    "id": "turn-item:provider:codex:msg-1",
                    "type": "assistant_message",
                    "messageId": "msg-1",
                    "text": "Hello world",
                }
            },
        },
    })
    proj.feed({
        "kind": "event",
        "sequence": 5,
        "event": {"type": "run.completed", "payload": {"runId": "r-dedup"}},
    })
    res = proj.finalize_turn()
    assert res.completed is True
    assert res.final_response == "Hello world"
    assert "".join(deltas) == "Hello world"


def test_sanitize_preview_preserves_skills_list_while_redacting_sk_keys() -> None:
    assert sanitize_preview("hermes_skills_list") == "hermes_skills_list"
    assert sanitize_preview("Run mcp_hermes-tools_skills_list") == "Run mcp_hermes-tools_skills_list"
    assert "sk-1234567890abcdef" not in (sanitize_preview("key sk-1234567890abcdef") or "")
    assert "sk_live_1234567890" not in (sanitize_preview("key sk_live_1234567890") or "")


def test_two_distinct_explicit_message_ids_with_identical_text_are_both_preserved() -> None:
    deltas: list[str] = []
    proj = T3EventProjector(stream_callback=deltas.append)
    proj.feed({"kind": "event", "sequence": 1, "event": {"type": "run.started", "payload": {"runId": "r-dup-text"}}})
    proj.feed({
        "kind": "event",
        "sequence": 2,
        "event": {"type": "message.updated", "payload": {"message": {"id": "msg-1", "role": "assistant", "text": "Done."}}},
    })
    proj.feed({
        "kind": "event",
        "sequence": 3,
        "event": {"type": "message.updated", "payload": {"message": {"id": "msg-2", "role": "assistant", "text": "Done."}}},
    })
    # Incoming message without an explicit messageId/id still deduplicates identical text.
    proj.feed({
        "kind": "event",
        "sequence": 4,
        "event": {"type": "message.updated", "payload": {"message": {"role": "assistant", "text": "Done."}}},
    })
    proj.feed({"kind": "event", "sequence": 5, "event": {"type": "run.completed", "payload": {"runId": "r-dup-text"}}})
    res = proj.finalize_turn()
    assert res.completed is True
    assert res.final_response == "Done.\n\nDone."
    assert deltas == ["Done.", "Done."]


def test_redact_value_recurses_into_tuples_and_logs_debug_on_import_failure(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    import builtins
    import logging
    from projector import _redact_text, _redact_value

    nested = {"items": ("Bearer secret-tuple-token-1234", ("password=tuple-pw-5678", 42))}
    redacted = _redact_value(nested)
    assert isinstance(redacted["items"], tuple)
    assert isinstance(redacted["items"][1], tuple)
    assert "secret-tuple-token-1234" not in str(redacted)
    assert "tuple-pw-5678" not in str(redacted)
    assert redacted["items"][1][1] == 42

    real_import = builtins.__import__

    def _block_redact(name: str, *args: Any, **kwargs: Any) -> Any:
        if name == "agent.redact":
            raise ImportError("simulated missing agent.redact")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", _block_redact)
    with caplog.at_level(logging.DEBUG, logger="projector"):
        out = _redact_text("Bearer fallback-secret-9999")
    assert "fallback-secret-9999" not in out
    assert any("agent.redact import failed" in rec.getMessage() for rec in caplog.records)

