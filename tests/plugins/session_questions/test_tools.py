"""The three model-facing tools: register, resolve, withdraw (LLD § Registration does not block
the turn, § Same-record settlement)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tools import clarify_tool

TOOLS = {"session_question_register", "session_question_resolve", "session_question_withdraw"}
SENTINEL = "sentinel-secret-999"


def _stored_bytes(store) -> bytes:
    chunks = []
    for path in (store.path, Path(str(store.path) + "-wal"), Path(str(store.path) + "-shm")):
        if path.exists():
            chunks.append(path.read_bytes())
    return b"".join(chunks)


def _call(ctx, name, args, session_id="session-1"):
    return json.loads(ctx.tools[name]["handler"](args, session_id=session_id))


def _question(**overrides):
    item = {
        "question": "Which path should the next step take?",
        "choices": ["the short path", "the thorough path"],
        "multi_select": False,
        "explanation": "Both are valid.",
        "recommendation": "Prefer the thorough path.",
        "choice_explanations": ["Fast.", "Covers the edges."],
    }
    item.update(overrides)
    return item


def _register(ctx, questions=None, session_id="session-1"):
    return _call(ctx, "session_question_register",
                 {"questions": questions or [_question()]}, session_id=session_id)


def test_register_exposes_the_three_tools_through_the_context(ctx, plugin):
    assert set(ctx.tools) == TOOLS
    assert {entry["toolset"] for entry in ctx.tools.values()} == {"session_questions"}
    base = clarify_tool.clarify_question_base_v1()
    assert ctx.tools["session_question_register"]["schema"]["parameters"]["properties"][
        "questions"]["maxItems"] == base["max_questions"]
    assert ctx.tools["session_question_register"]["schema"]["parameters"]["properties"][
        "questions"]["items"]["properties"]["choices"]["maxItems"] == base["max_choices"]


def test_register_writes_open_rows_returns_ids_and_emits_without_blocking(ctx, store, events, monkeypatch):
    def _blocked(*_args, **_kwargs):
        raise AssertionError("registration must not call the clarify waiter")

    monkeypatch.setattr(clarify_tool, "clarify_tool", _blocked)
    out = _register(ctx, [_question(), _question(question="Second question?", choices=None,
                                                  choice_explanations=None)])

    assert out["ok"] is True
    ids = [entry["id"] for entry in out["questions"]]
    assert len(ids) == 2
    rows = store.list_open("session-1")
    assert [row["id"] for row in rows] == ids
    assert all(row["state"] == "open" for row in rows)
    [event] = events
    assert event["plugin_id"] == "session-questions"
    assert event["session_id"] == "session-1"
    assert event["event"] == "questions.registered"
    assert event["payload"]["question_ids"] == ids


def test_register_ignores_a_presentation_argument(ctx, store):
    out = _register(ctx, [_question(presentation="deep")])
    question_id = out["questions"][0]["id"]
    row = store.get(question_id)
    assert "presentation" not in row
    import sqlite3

    with sqlite3.connect(store.path) as db:
        columns = {entry[1] for entry in db.execute("PRAGMA table_info(questions)")}
    assert "presentation" not in columns


def test_register_enforces_the_exported_limits(ctx, store, events):
    too_many = [_question(question=f"Q{index}") for index in range(6)]
    assert "error" in _register(ctx, too_many)
    assert store.list_open("session-1") == []

    too_many_choices = [_question(choices=["a", "b", "c", "d", "e"],
                                  choice_explanations=["", "", "", "", ""])]
    assert "error" in _register(ctx, too_many_choices)
    assert store.list_open("session-1") == []
    assert events == []


def test_register_reads_the_live_export_limits(ctx, store, monkeypatch):
    monkeypatch.setattr(clarify_tool, "MAX_QUESTIONS", 2)
    assert "error" in _register(ctx, [_question(question=f"Q{i}") for i in range(3)])
    assert store.list_open("session-1") == []

    monkeypatch.setattr(clarify_tool, "MAX_CHOICES", 1)
    assert "error" in _register(ctx, [_question()])
    assert store.list_open("session-1") == []


def test_register_keeps_the_extension_shapes(ctx, store, extension):
    out = _register(ctx, [_question(), _question(question="Free text?", choices=None,
                                                 choice_explanations=None)])
    choice_row, free_row = (store.get(entry["id"]) for entry in out["questions"])
    _v1, v2 = extension.extension_objects(choice_row)
    assert v2["choice_explanations"] == ["Fast.", "Covers the edges."]
    _v1, free_v2 = extension.extension_objects(free_row)
    assert free_v2["choice_explanations"] == []


def test_register_is_idempotent_and_a_settled_row_is_not_replaced(ctx, store):
    first = _register(ctx, [_question(idempotency_key="k1")])["questions"][0]
    second = _register(ctx, [_question(idempotency_key="k1", question="Rewritten?")])["questions"][0]
    assert first["id"] == second["id"]
    assert second["replaced"] is True
    assert store.get(first["id"])["question"] == "Rewritten?"

    assert _call(ctx, "session_question_resolve", {"question_id": first["id"]})["ok"] is True
    late = _register(ctx, [_question(idempotency_key="k1", question="Too late?")])["questions"][0]
    assert late["id"] == first["id"]
    row = store.get(first["id"])
    assert row["state"] == "resolved"
    assert row["question"] == "Rewritten?"


def test_register_stores_a_long_payload_whole(ctx, store):
    long_question = "Q" * 90_000
    out = _register(ctx, [_question(question=long_question, choices=None, choice_explanations=None)])
    assert store.get(out["questions"][0]["id"])["question"] == long_question


def test_resolve_stamps_the_source_emits_and_admits_nothing(ctx, store, events):
    question_id = _register(ctx)["questions"][0]["id"]
    out = _call(ctx, "session_question_resolve", {"question_id": question_id, "source": "chat"})

    assert out["ok"] is True and out["changed"] is True
    row = store.get(question_id)
    assert row["state"] == "resolved" and row["settlement_source"] == "chat"
    assert store.list_batches("session-1") == []
    [event] = events[-1:]
    assert event["event"] == "questions.resolved"
    assert event["session_id"] == "session-1"
    assert event["payload"]["question_id"] == question_id


def test_withdraw_stamps_the_source_emits_and_admits_nothing(ctx, store, events):
    question_id = _register(ctx)["questions"][0]["id"]
    out = _call(ctx, "session_question_withdraw", {"question_id": question_id, "source": "pane"})

    assert out["ok"] is True and out["changed"] is True
    row = store.get(question_id)
    assert row["state"] == "withdrawn" and row["settlement_source"] == "pane"
    assert store.list_batches("session-1") == []
    assert events[-1]["event"] == "questions.withdrawn"


def test_a_raw_secret_in_resolve_is_refused_and_leaves_the_question_open(ctx, store, events):
    question_id = _register(ctx)["questions"][0]["id"]
    for extra in ({"answer": "sk-live-SECRET-VALUE"}, {"raw": "sk-live-SECRET-VALUE"},
                  {"note_to_self": "sk-live-SECRET-VALUE"}):
        out = _call(ctx, "session_question_resolve",
                    {"question_id": question_id, "source": "chat", **extra})
        assert "error" in out
        assert store.get(question_id)["state"] == "open"
    assert "SECRET-VALUE" not in json.dumps(events)
    assert "SECRET-VALUE" not in json.dumps(store.get(question_id))


@pytest.mark.parametrize("facts", [
    {"name": "DEPLOY_KEY", "answer": SENTINEL},
    {"name": "DEPLOY_KEY", "meta": {"token": SENTINEL}},
])
def test_register_refuses_extra_or_nested_secret_facts_without_echoing_them(ctx, store, events, facts):
    secret = _question(question="Which key?", choices=None, explanation="", recommendation="",
                       choice_explanations=None, secret_kind="secret_env", secret_facts=facts)
    out = _register(ctx, [secret])

    assert "error" in out
    assert SENTINEL not in out["error"]
    assert store.list_open("session-1") == []
    assert SENTINEL.encode() not in _stored_bytes(store)
    assert SENTINEL not in json.dumps(events)


def test_a_secret_sentinel_in_source_is_refused_and_absent(ctx, store, events):
    question_id = _register(ctx)["questions"][0]["id"]
    out = _call(ctx, "session_question_resolve",
                {"question_id": question_id, "source": "sentinel secret 999"})

    assert "error" in out
    assert "sentinel secret 999" not in out["error"]
    assert store.get(question_id)["state"] == "open"
    assert b"sentinel secret 999" not in _stored_bytes(store)
    assert "sentinel secret 999" not in json.dumps(events)


def test_a_receipt_for_another_name_does_not_resolve_the_secret_question(ctx, store):
    secret = _question(question="Which key?", choices=None, explanation="", recommendation="",
                       choice_explanations=None, secret_kind="secret_env",
                       secret_facts={"name": "DEPLOY_KEY"})
    question_id = _register(ctx, [secret])["questions"][0]["id"]
    store.stage_receipt(question_id, {"kind": "secret_env", "name": "OTHER_KEY"})

    out = _call(ctx, "session_question_resolve", {"question_id": question_id, "source": "chat"})

    assert "error" in out
    assert store.get(question_id)["state"] == "open"


def test_a_secret_question_stays_open_until_a_safe_receipt_is_staged(ctx, store, events):
    secret = _question(question="Which key?", choices=None, explanation="", recommendation="",
                       choice_explanations=None, secret_kind="secret_env",
                       secret_facts={"name": "DEPLOY_KEY"})
    question_id = _register(ctx, [secret])["questions"][0]["id"]

    refused = _call(ctx, "session_question_resolve", {"question_id": question_id})
    assert "error" in refused
    assert store.get(question_id)["state"] == "open"

    store.stage_receipt(question_id, {"kind": "secret_env", "name": "DEPLOY_KEY"})
    out = _call(ctx, "session_question_resolve", {"question_id": question_id, "source": "chat"})
    assert out["ok"] is True
    row = store.get(question_id)
    assert row["state"] == "resolved"
    assert "super-secret-value" not in json.dumps(events)


def test_a_question_from_another_session_is_not_visible(ctx, store):
    question_id = _register(ctx, session_id="session-1")["questions"][0]["id"]
    for tool in ("session_question_resolve", "session_question_withdraw"):
        out = _call(ctx, tool, {"question_id": question_id}, session_id="session-2")
        assert "error" in out
    assert store.get(question_id)["state"] == "open"


def test_a_tool_call_without_a_dispatcher_session_is_refused(ctx):
    out = json.loads(ctx.tools["session_question_register"]["handler"]({"questions": [_question()]}))
    assert "error" in out
    out = json.loads(ctx.tools["session_question_register"]["handler"](
        {"questions": [_question()], "session_id": "model-supplied"}, session_id=None))
    assert "error" in out
