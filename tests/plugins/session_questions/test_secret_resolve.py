"""The plugin's secret branch: the native confirm door gates a resolve, a shared NAME does not
resolve every open secret, and no value reaches the store, an event, a log, or the database.
"""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from gateway import session_secret_capture as seam
from gateway.session_contract import SessionRef
from tests.plugins.session_questions.conftest import RecordingContext

SENTINEL = "plugin-secret-" + "a1b2c3d4e5f6-7890"  # built by concatenation: a fake value


class _SecretContext(RecordingContext):
    def __init__(self, home=None):
        super().__init__()
        self.confirmers = []
        self.calls = []
        self.receipt = None
        self.home = home

    def register_secret_question_confirmer(self, confirmer):
        self.confirmers.append(confirmer)

    def confirm_secret_question_receipt(self, **kwargs):
        self.calls.append(dict(kwargs))
        if self.receipt is not None:
            return self.receipt
        if self.home is None:
            return None
        from gateway.session_secret_capture import confirm_native_receipt
        return confirm_native_receipt(profile_home=self.home, **kwargs)


def _question(**overrides):
    item = {"question": "Which deploy key should be used?", "choices": None,
            "explanation": "", "recommendation": "", "choice_explanations": None,
            "secret_kind": "secret_env", "secret_facts": {"name": "DEPLOY_KEY"}}
    item.update(overrides)
    return item


def _context(plugin, home=None):
    context = _SecretContext(home)
    plugin.register(context)
    return context


def _call(context, name, args, session_id="session-1"):
    return json.loads(context.tools[name]["handler"](args, session_id=session_id))


def _register(context, **overrides):
    return _call(context, "session_question_register", {"questions": [_question(**overrides)]})


def _stored_bytes(store) -> bytes:
    chunks = []
    for path in (store.path, Path(str(store.path) + "-wal"), Path(str(store.path) + "-shm")):
        if path.exists():
            chunks.append(path.read_bytes())
    return b"".join(chunks)


class _Authority:
    def __init__(self, home):
        self.profile_id = str(home)
        self.sessions = {}
        self.retiring = False

    def authorize(self, actor, ref, capability):
        assert capability == "session:respond"


class _Connection:
    def __init__(self, home):
        self.authority = _Authority(home)
        self.actor = SimpleNamespace(profile_id=str(home))


@pytest.mark.asyncio
async def test_the_registered_confirmer_answers_with_facts_and_never_the_value(
        plugin, hermes_home, store):
    context = _context(plugin, hermes_home)
    question_id = _register(context)["questions"][0]["id"]

    [confirmer] = context.confirmers
    facts = confirmer(str(hermes_home), "session-1", question_id)

    assert facts == {"secret_kind": "secret_env", "secret_facts": {"name": "DEPLOY_KEY"}}
    assert SENTINEL not in repr(facts)
    assert confirmer(str(hermes_home), "session-2", question_id) is None
    assert confirmer(str(hermes_home), "session-1", "missing") is None


def test_a_confirmed_resolve_moves_the_same_record_and_stamps_the_source(
        plugin, hermes_home, store, events):
    context = _context(plugin, hermes_home)
    question_id = _register(context)["questions"][0]["id"]
    events.clear()
    context.receipt = {"kind": "secret_env", "name": "DEPLOY_KEY"}

    out = _call(context, "session_question_resolve", {"question_id": question_id, "source": "chat"})

    assert out["ok"] is True
    row = store.get(question_id)
    assert row["state"] == "resolved" and row["settlement_source"] == "chat"
    assert row["safe_receipt"] == {"kind": "secret_env", "name": "DEPLOY_KEY"}
    assert context.calls and context.calls[0]["question_id"] == question_id
    assert "staged_receipt" in context.calls[0]
    [event] = events
    assert event["event"] == "questions.resolved"
    assert SENTINEL not in json.dumps(event)


def test_an_unconfirmed_secret_question_stays_open_and_admits_nothing(
        plugin, hermes_home, store, events):
    context = _context(plugin, hermes_home)
    question_id = _register(context)["questions"][0]["id"]
    events.clear()
    context.receipt = None

    out = _call(context, "session_question_resolve", {"question_id": question_id})

    assert "error" in out
    assert store.get(question_id)["state"] == "open"
    assert events == []


@pytest.mark.parametrize("tool", ["session_question_resolve", "session_question_withdraw"])
@pytest.mark.parametrize("extra", [{"answer": "the answer"}, {"value": "a value"},
                                   {"secret_facts": {"name": "DEPLOY_KEY"}}])
def test_any_extra_settle_field_is_refused_and_leaves_the_question_open(plugin, store, tool, extra):
    context = _context(plugin)
    question_id = _call(context, "session_question_register", {"questions": [
        _question(secret_kind="", secret_facts=None)]})["questions"][0]["id"]

    out = _call(context, tool, {"question_id": question_id, **extra})

    assert "error" in out
    assert store.get(question_id)["state"] == "open"


@pytest.mark.parametrize("secret_kind, facts, receipt", [
    ("secret_env", {"name": "DEPLOY_KEY"},
     {"kind": "secret_file", "name": "DEPLOY_KEY", "path": "/planned/key"}),
    ("secret_file", {"path": "/planned/key"},
     {"kind": "secret_env", "path": "/planned/key", "name": "DEPLOY_KEY"}),
])
def test_a_staged_receipt_of_another_kind_does_not_resolve(
        secret_kind, facts, receipt, plugin, store):
    context = _context(plugin)
    question_id = _register(
        context, secret_kind=secret_kind, secret_facts=facts)["questions"][0]["id"]
    store.stage_receipt(question_id, receipt)

    out = _call(context, "session_question_resolve", {"question_id": question_id})

    assert "error" in out
    assert store.get(question_id)["state"] == "open"


def test_a_shared_name_alone_does_not_resolve_every_secret_question(
        plugin, hermes_home, store):
    context = _context(plugin, hermes_home)
    first = _register(context)["questions"][0]["id"]
    second = _register(context, question="Which one again?")["questions"][0]["id"]
    seam.record_native_capture(
        secret_kind="secret_env", receipt={"kind": "secret_env", "name": "DEPLOY_KEY"},
        session_id="session-1", question_id=first, profile_home=hermes_home)

    first_out = _call(context, "session_question_resolve", {"question_id": first})
    second_out = _call(context, "session_question_resolve", {"question_id": second})

    assert first_out["ok"] is True and store.get(first)["state"] == "resolved"
    assert "error" in second_out and store.get(second)["state"] == "open"


@pytest.mark.parametrize("value", ["pässwörd-sentinel", "пароль-секрет", "秘密鍵"])
@pytest.mark.asyncio
async def test_non_ascii_capture_leaves_the_question_open_and_writes_nothing(
        plugin, hermes_home, store, events, capsys, value):
    from hermes_cli.config import load_env
    from persistence.core.errors import AuthorityRefusal
    from terminal_backends.env_passthrough import is_env_passthrough

    context = _context(plugin, hermes_home)
    question_id = _register(context)["questions"][0]["id"]
    events.clear()
    [confirmer] = context.confirmers
    release = seam.register_capture_confirmer("plugin-non-ascii", confirmer, profile_home=hermes_home)
    capsys.readouterr()
    try:
        with pytest.raises(AuthorityRefusal) as refused:
            await seam.capture_out_of_turn(
                _Connection(hermes_home), SessionRef(str(hermes_home), "session-1"),
                {"session_id": "session-1", "question_id": question_id, "value": value})
    finally:
        release()

    assert refused.value.reason == "secret_capture_refused" and refused.value.field == "value"
    detail = refused.value.detail or ""
    assert "DEPLOY_KEY" in detail
    assert value not in detail
    assert not any(ord(ch) > 127 and ch in detail for ch in value)
    assert capsys.readouterr().err == ""
    assert "DEPLOY_KEY" not in load_env()
    assert not is_env_passthrough("DEPLOY_KEY")
    assert seam.confirm_native_receipt(
        profile_home=hermes_home, session_id="session-1", question_id=question_id,
        secret_kind="secret_env", secret_facts={"name": "DEPLOY_KEY"}) is None
    out = _call(context, "session_question_resolve", {"question_id": question_id})
    assert "error" in out and store.get(question_id)["state"] == "open"
    assert events == []


@pytest.mark.asyncio
async def test_capture_then_resolve_leaves_no_value_in_the_store_or_events(
        plugin, hermes_home, store, events, caplog):
    caplog.set_level(logging.DEBUG)
    context = _context(plugin, hermes_home)
    question_id = _register(context)["questions"][0]["id"]
    [confirmer] = context.confirmers
    release = seam.register_capture_confirmer("plugin-e2e", confirmer, profile_home=hermes_home)
    try:
        receipt = await seam.capture_out_of_turn(
            _Connection(hermes_home), SessionRef(str(hermes_home), "session-1"),
            {"session_id": "session-1", "question_id": question_id, "value": SENTINEL})
    finally:
        release()

    assert receipt["name"] == "DEPLOY_KEY" and SENTINEL not in json.dumps(receipt)
    assert store.get(question_id)["state"] == "open"  # capture stages nothing and starts no turn

    out = _call(context, "session_question_resolve", {"question_id": question_id})
    assert out["ok"] is True and store.get(question_id)["state"] == "resolved"
    assert SENTINEL not in json.dumps(out)
    assert SENTINEL not in json.dumps(events)
    assert SENTINEL not in caplog.text
    assert SENTINEL.encode() not in _stored_bytes(store)


def test_plugin_context_doors_refuse_outside_the_gateway_and_confirm_inside_it(
        hermes_home, monkeypatch, caplog):
    from hermes_cli.plugins import PluginContext, PluginManager, PluginManifest

    monkeypatch.delenv("_HERMES_GATEWAY", raising=False)
    manager = PluginManager(scope_key=str(hermes_home))
    context = PluginContext(PluginManifest(name="session-questions", source="bundled"), manager)
    assert context.register_secret_question_confirmer(lambda *args: None) is None
    assert caplog.records == []

    monkeypatch.setenv("_HERMES_GATEWAY", "1")
    calls = []

    def confirmer(profile_home, session_id, question_id):
        calls.append((profile_home, session_id, question_id))
        return {"secret_kind": "secret_env", "secret_facts": {"name": "DOOR_KEY"}}

    handle = context.register_secret_question_confirmer(confirmer)
    assert handle is not None
    try:
        seam.record_native_capture(
            secret_kind="secret_env", receipt={"kind": "secret_env", "name": "DOOR_KEY"},
            session_id="s-door", question_id="q-door", profile_home=hermes_home)
        confirmed = context.confirm_secret_question_receipt(
            session_id="s-door", question_id="q-door", secret_kind="secret_env",
            secret_facts={"name": "DOOR_KEY"})
        assert confirmed == {"kind": "secret_env", "name": "DOOR_KEY"}
        assert context.confirm_secret_question_receipt(
            session_id="s-door", question_id="q-other", secret_kind="secret_env",
            secret_facts={"name": "DOOR_KEY"}) is None
    finally:
        handle.dispose()
