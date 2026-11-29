"""A resumed transcript keeps the register receipt so the chip keeps its ids."""

import json

from tui_gateway import server


def _tool_rows(history: list[dict]) -> list[dict]:
    return [message for message in server._history_to_messages(history) if message["role"] == "tool"]


def test_register_tool_row_keeps_its_compact_receipt_for_resume():
    result = json.dumps({
        "ok": True,
        "session_id": "session-1",
        "questions": [{"id": "q-1", "created": True, "replaced": False, "state": "open"}],
    })
    history = [
        {"role": "user", "content": "ask me later"},
        {"role": "assistant", "content": "", "tool_calls": [{
            "id": "call_1", "type": "function",
            "function": {
                "name": "session_question_register",
                "arguments": json.dumps({"questions": [{"question": "Which cache?"}]}),
            },
        }]},
        {"role": "tool", "tool_call_id": "call_1", "content": result},
    ]

    rows = _tool_rows(history)

    assert rows[0]["name"] == "session_question_register"
    assert json.loads(rows[0]["content"])["questions"][0]["id"] == "q-1"


def test_bridged_register_call_keeps_its_receipt_too():
    # Plugin tools run through the deferred `tool_call` bridge: the stored call and
    # result row are named `tool_call`, so the whitelist has to resolve the inner name.
    result = json.dumps({"ok": True, "questions": [{"id": "q-2", "state": "open"}]})
    history = [
        {"role": "user", "content": "ask me later"},
        {"role": "assistant", "content": "", "tool_calls": [{
            "id": "call_bridge", "type": "function",
            "function": {
                "name": "tool_call",
                "arguments": json.dumps({"calls": [{
                    "name": "session_question_register",
                    "arguments": {"questions": [{"question": "Which cache?"}]},
                }]}),
            },
        }]},
        {"role": "tool", "tool_call_id": "call_bridge", "content": result},
    ]

    rows = _tool_rows(history)

    assert rows[0]["name"] == "tool_call"
    assert json.loads(rows[0]["content"])["questions"][0]["id"] == "q-2"


def test_ordinary_tool_rows_still_omit_their_content():
    history = [
        {"role": "user", "content": "look around"},
        {"role": "assistant", "content": "", "tool_calls": [
            {
                "id": "call_terminal", "type": "function",
                "function": {"name": "terminal", "arguments": json.dumps({"command": "echo hi"})},
            },
            {
                "id": "call_read", "type": "function",
                "function": {"name": "read_file", "arguments": json.dumps({"path": "/tmp/notes"})},
            },
        ]},
        {"role": "tool", "tool_call_id": "call_terminal", "content": "hi\n"},
        {"role": "tool", "tool_call_id": "call_read", "content": "private notes"},
    ]

    rows = _tool_rows(history)

    assert [row["name"] for row in rows] == ["terminal", "read_file"]
    assert all("content" not in row for row in rows)
