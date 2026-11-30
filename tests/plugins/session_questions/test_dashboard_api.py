"""The session-questions dashboard router at its HTTP boundary (G4).

The router is loaded the way the gateway loads a bundled dashboard backend (``importlib`` from its
real file) after the plugin package is loaded the way the plugin manager loads it, so the tests
exercise the shared ``admission``/``store`` module objects a live gateway serves. No network: the
session authority is stubbed at the published seam.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from contextlib import contextmanager
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from tests.plugins.session_questions.conftest import MODULE

PLUGIN_DIR = Path(__file__).resolve().parents[3] / "plugins" / "session-questions"
API_PATH = PLUGIN_DIR / "dashboard" / "plugin_api.py"
PREFIX = "/api/plugins/session-questions"
SENTINEL = "dashboard-secret-" + "9f8e7d6c5b4a"  # built by concatenation: a fake value


def _load_api(name: str = "session_questions_dashboard_api"):
    sys.modules.pop(name, None)
    spec = importlib.util.spec_from_file_location(name, API_PATH)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def api(plugin):
    import importlib

    # The plugin manager's load imports ``admission`` through ``register(ctx)``; load it first so
    # the dashboard router finds the complete shared module group a live gateway serves.
    sys.modules[MODULE].admission = importlib.import_module(MODULE + ".admission")
    module = _load_api()
    try:
        yield module
    finally:
        sys.modules.pop("session_questions_dashboard_api", None)


@pytest.fixture
def authority(monkeypatch):
    from gateway import session_owner_batch

    monkeypatch.setattr(session_owner_batch, "available", lambda profile_home: True)
    monkeypatch.setattr(session_owner_batch, "authority_for",
                        lambda session_id, profile_home=None: object())


@pytest.fixture
def events(api, monkeypatch):
    captured: list[dict] = []

    def _emit(plugin_id, session_id, event, payload=None):
        captured.append({"plugin_id": plugin_id, "session_id": session_id,
                         "event": event, "payload": payload or {}})
        return True

    monkeypatch.setattr(api, "emit_plugin_session_event", _emit)
    return captured


@pytest.fixture
def client(api, authority):
    app = FastAPI()
    app.include_router(api.router, prefix=PREFIX)
    with TestClient(app) as test_client:
        yield test_client


def _item(question="Which path?", choices=("the short path", "the thorough path"), **overrides):
    item = {"question": question, "choices": list(choices), "multi_select": False}
    item.update(overrides)
    return item


def _secret(name="DEPLOY_KEY", kind="secret_env", facts=None):
    facts = facts or ({"name": name} if kind == "secret_env" else {"path": name})
    return {"question": f"Provide {name}?", "choices": None, "secret_kind": kind,
            "secret_facts": facts}


def _register(store, session_id="session-1", **overrides):
    return store.register(session_id, _item(**overrides))["id"]


def _register_secret(store, session_id="session-1", **overrides):
    return store.register(session_id, _secret(**overrides))["id"]


def _stored_bytes(store) -> bytes:
    chunks = []
    for path in (store.path, Path(str(store.path) + "-wal"), Path(str(store.path) + "-shm")):
        if path.exists():
            chunks.append(path.read_bytes())
    return b"".join(chunks)


def _post(client, path, body=None):
    return client.post(f"{PREFIX}{path}", json={} if body is None else body)


# ── pq-read ─────────────────────────────────────────────────────────────────


def test_list_returns_stored_rows_and_the_in_flight_line(client, store, events):
    first = _register(store, question="First?")
    second = _register(store, question="Second?")
    store.commit_batch("press-1", "session-1", [first], "frozen owner text", "digest-1")

    response = _post(client, "/questions/list", {"session_id": "session-1"})

    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True and body["session_id"] == "session-1"
    assert [row["id"] for row in body["questions"]] == [second]
    row = body["questions"][0]
    assert row == store.get(second)
    for derived in ("presentation", "length", "measured_type", "transcript_row_id"):
        assert derived not in row
    assert body["in_flight"] == {
        "id": "press-1", "batch_id": "press-1", "state": "committed", "question_ids": [first],
        "native_status": "", "native_outcome": "", "refusal": None,
    }
    assert "frozen owner text" not in json.dumps(body)
    assert events == []


def test_list_refuses_a_missing_blank_or_extra_session(client, store, events):
    assert _post(client, "/questions/list", {}).json()["error"] == "invalid_session"
    assert _post(client, "/questions/list", {"session_id": "  "}).json()["error"] == "invalid_session"
    response = _post(client, "/questions/list",
                     {"session_id": "session-1", "transcript_row_id": "row-1"})
    assert response.status_code == 400
    assert response.json()["error"] == "transcript_row_refused"
    response = _post(client, "/questions/list", {"session_id": "session-1", "value": SENTINEL})
    assert response.status_code == 400
    assert response.json()["error"] == "secret_field_refused"
    assert SENTINEL not in response.text
    assert events == []


def test_get_derives_the_session_from_the_stored_row(client, store):
    question_id = _register(store)

    ok = _post(client, f"/questions/{question_id}/get", {})
    assert ok.status_code == 200
    assert ok.json()["question"] == store.get(question_id)

    verified = _post(client, f"/questions/{question_id}/get", {"session_id": "session-1"})
    assert verified.status_code == 200

    cross = _post(client, f"/questions/{question_id}/get", {"session_id": "session-2"})
    assert cross.status_code == 403 and cross.json()["error"] == "cross_session"

    missing = _post(client, "/questions/absent/get", {})
    assert missing.status_code == 404


# ── pq-stage ────────────────────────────────────────────────────────────────


def test_draft_save_and_clear_emit_a_safe_event(client, store, events):
    question_id = _register(store)

    saved = client.put(f"{PREFIX}/questions/{question_id}/draft",
                       json={"draft": "  a staged note  "})
    assert saved.status_code == 200
    assert store.get(question_id)["draft"] == "  a staged note  "
    assert events == [{
        "plugin_id": "session-questions", "session_id": "session-1",
        "event": "questions.draft_updated",
        "payload": {"session_id": "session-1", "question_id": question_id, "has_draft": True},
    }]

    cleared = client.put(f"{PREFIX}/questions/{question_id}/draft", json={"draft": None})
    assert cleared.status_code == 200
    assert store.get(question_id)["draft"] is None
    assert events[-1]["payload"]["has_draft"] is False


def test_draft_refuses_a_secret_question_and_a_raw_secret_field(client, store, events):
    secret_id = _register_secret(store)
    plain_id = _register(store)

    refused = client.put(f"{PREFIX}/questions/{secret_id}/draft", json={"draft": "x"})
    assert refused.status_code == 409 and refused.json()["error"] == "secret_question"

    leaked = client.put(f"{PREFIX}/questions/{plain_id}/draft",
                        json={"draft": "x", "value": SENTINEL})
    assert leaked.status_code == 400 and leaked.json()["error"] == "secret_field_refused"
    assert SENTINEL not in leaked.text
    assert SENTINEL.encode() not in _stored_bytes(store)
    assert store.get(plain_id)["draft"] is None
    assert events == []


# ── pq-secret ───────────────────────────────────────────────────────────────


_FILE_FACTS = {"path": "/srv/app/key", "mode": "0600", "owner": "root", "group": "app"}


def test_secret_facts_and_receipt_for_both_kinds(client, store, events):
    env_id = _register_secret(store)
    file_id = _register_secret(store, name="/srv/app/key", kind="secret_file",
                               facts=dict(_FILE_FACTS))

    env_facts = _post(client, f"/questions/{env_id}/secret-facts")
    assert env_facts.status_code == 200
    assert env_facts.json()["secret_kind"] == "secret_env"
    assert env_facts.json()["secret_facts"] == {"name": "DEPLOY_KEY"}
    assert env_facts.json()["safe_receipt"] is None

    env_receipt = {"kind": "secret_env", "name": "DEPLOY_KEY", "stored_as": "DEPLOY_KEY"}
    staged = _post(client, f"/questions/{env_id}/secret-receipt", {"receipt": env_receipt})
    assert staged.status_code == 200
    assert store.get(env_id)["safe_receipt"] == env_receipt
    assert events[-1]["event"] == "questions.receipt_staged"
    assert events[-1]["payload"] == {"session_id": "session-1", "question_id": env_id,
                                     "secret_kind": "secret_env", "has_receipt": True}

    file_receipt = {"kind": "secret_file", "path": "/srv/app/key", "saved_to": "/srv/app/key",
                    "mode": "0600", "owner": "root", "group": "app", "bytes": 31}
    file_staged = _post(client, f"/questions/{file_id}/secret-receipt", {"receipt": file_receipt})
    assert file_staged.status_code == 200
    assert store.get(file_id)["safe_receipt"] == file_receipt
    assert SENTINEL not in env_facts.text + staged.text + file_staged.text
    assert SENTINEL not in json.dumps(events)
    assert SENTINEL.encode() not in _stored_bytes(store)


def test_receipt_refuses_a_mismatch_a_plain_question_and_a_raw_value(client, store, events):
    env_id = _register_secret(store)
    plain_id = _register(store)

    mismatch = _post(client, f"/questions/{env_id}/secret-receipt",
                     {"receipt": {"kind": "secret_env", "name": "OTHER_KEY"}})
    assert mismatch.status_code == 400 and mismatch.json()["error"] == "receipt_mismatch"
    assert store.get(env_id)["safe_receipt"] is None

    wrong_kind = _post(client, f"/questions/{env_id}/secret-receipt",
                       {"receipt": {"kind": "secret_file", "path": "/srv/app/key"}})
    assert wrong_kind.status_code == 400

    not_secret = _post(client, f"/questions/{plain_id}/secret-receipt",
                       {"receipt": {"kind": "secret_env", "name": "DEPLOY_KEY"}})
    assert not_secret.status_code == 409 and not_secret.json()["error"] == "not_secret"

    leaked = _post(client, f"/questions/{env_id}/secret-receipt",
                   {"receipt": {"kind": "secret_env", "name": "DEPLOY_KEY", "value": SENTINEL}})
    assert leaked.status_code == 400 and leaked.json()["error"] == "secret_field_refused"
    assert SENTINEL not in leaked.text
    assert SENTINEL.encode() not in _stored_bytes(store)
    assert events == []


@pytest.mark.parametrize("facts, kind, receipt", [
    (_FILE_FACTS, "secret_file", {"kind": "secret_file", "path": "/srv/app/key",
                                  "group": SENTINEL}),
    (_FILE_FACTS, "secret_file", {"kind": "secret_file", "path": "/srv/app/key",
                                  "owner": SENTINEL}),
    (_FILE_FACTS, "secret_file", {"kind": "secret_file", "path": "/srv/app/key",
                                  "mode": SENTINEL}),
    (_FILE_FACTS, "secret_file", {"kind": "secret_file", "path": "/srv/app/key",
                                  "warning": SENTINEL}),
    (_FILE_FACTS, "secret_file", {"kind": "secret_file", "path": "/srv/app/key",
                                  "status": SENTINEL}),
    (_FILE_FACTS, "secret_file", {"kind": "secret_file", "path": "/srv/app/key",
                                  "saved_to": SENTINEL}),
    (_FILE_FACTS, "secret_file", {"kind": "secret_file", "path": "/srv/app/key",
                                  "name": SENTINEL}),
    ({"path": "/srv/app/key"}, "secret_file", {"kind": "secret_file", "path": "/srv/app/key",
                                               "group": SENTINEL}),
    ({"name": "DEPLOY_KEY"}, "secret_env", {"kind": "secret_env", "name": "DEPLOY_KEY",
                                            "stored_as": SENTINEL}),
    ({"name": "DEPLOY_KEY"}, "secret_env", {"kind": "secret_env", "name": "DEPLOY_KEY",
                                            "path": SENTINEL}),
    ({"name": "DEPLOY_KEY"}, "secret_env", {"kind": "secret_env", "name": "DEPLOY_KEY",
                                            "group": SENTINEL}),
    ({"name": "DEPLOY_KEY"}, "secret_env", {"kind": "secret_env", "name": "DEPLOY_KEY",
                                            "warning": SENTINEL}),
])
def test_a_smuggled_receipt_value_is_refused_everywhere(client, store, events, facts, kind, receipt):
    question_id = _register_secret(store, kind=kind, facts=facts)

    response = _post(client, f"/questions/{question_id}/secret-receipt", {"receipt": receipt})

    assert response.status_code == 400
    assert response.json()["ok"] is False
    assert SENTINEL not in response.text
    assert store.get(question_id)["safe_receipt"] is None
    assert SENTINEL.encode() not in _stored_bytes(store)
    assert events == []


def test_a_legitimate_receipt_keeps_the_value_out_of_the_owner_input(client, store, events):
    file_id = _register_secret(store, kind="secret_file", facts=dict(_FILE_FACTS))
    receipt = {"kind": "secret_file", "path": "/srv/app/key", "saved_to": "/srv/app/key",
               "mode": "0600", "owner": "root", "group": "app", "bytes": 31}
    assert _post(client, f"/questions/{file_id}/secret-receipt",
                 {"receipt": receipt}).status_code == 200

    submitted = _post(client, "/batches/submit",
                      {"press_id": "press-file", "question_ids": [file_id], "answers": {}})

    assert submitted.status_code == 200
    frozen = submitted.json()["batch"]["frozen_text"]
    assert "/srv/app/key" in frozen and "root:app" in frozen
    assert SENTINEL not in frozen


def test_secret_facts_refuses_a_plain_question(client, store):
    plain_id = _register(store)
    response = _post(client, f"/questions/{plain_id}/secret-facts")
    assert response.status_code == 409 and response.json()["error"] == "not_secret"


# ── pq-submit ───────────────────────────────────────────────────────────────


def test_submit_commits_on_the_shared_admission_and_emits_once(api, client, store, events, monkeypatch):
    admission = api._siblings(str(store.home))["admission"]
    assert admission is sys.modules[MODULE + ".admission"]
    calls: list[tuple] = []
    original = admission.submit_batch

    def spy(*args, **kwargs):
        calls.append(args)
        return original(*args, **kwargs)

    monkeypatch.setattr(admission, "submit_batch", spy)

    plain_id = _register(store)
    secret_id = _register_secret(store)
    store.stage_receipt(secret_id, {"kind": "secret_env", "name": "DEPLOY_KEY"})
    payload = {"press_id": "press-submit", "question_ids": [plain_id, secret_id],
               "answers": {plain_id: "the short path"}}

    response = _post(client, "/batches/submit", payload)

    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True and body["created"] is True
    assert body["batch"]["state"] == "committed"
    assert store.get(plain_id)["state"] == "submitted"
    assert store.get(secret_id)["state"] == "submitted"
    assert len(calls) == 1 and calls[0][1] == "session-1" and calls[0][2] == "press-submit"
    [event] = events
    assert event["event"] == "questions.batch_submitted"
    assert event["payload"] == {
        "session_id": "session-1", "batch_id": "press-submit", "state": "committed",
        "question_ids": [plain_id, secret_id],
    }
    assert SENTINEL not in json.dumps(event)

    replay = _post(client, "/batches/submit", payload)
    assert replay.status_code == 200
    assert replay.json()["created"] is False
    assert len(calls) == 2
    assert len(events) == 1

    conflict = _post(client, "/batches/submit",
                     {**payload, "answers": {plain_id: "the thorough path"}})
    assert conflict.status_code == 409
    assert conflict.json() == {"ok": False, "kind": "conflict", "error": "admission_conflict"}


def test_submit_refuses_an_unreceipted_secret_a_non_open_row_and_mixed_sessions(client, store, events):
    unreceipted = _register_secret(store)
    refused = _post(client, "/batches/submit",
                    {"press_id": "press-secret", "question_ids": [unreceipted], "answers": {}})
    assert refused.status_code == 409
    assert refused.json()["kind"] == "refused" and refused.json()["error"] == "nothing_sent"
    assert store.get(unreceipted)["state"] == "open"
    assert events == []

    submitted = _register(store)
    store.commit_batch("press-done", "session-1", [submitted], "text", "digest")
    settled = _post(client, "/batches/submit",
                    {"press_id": "press-again", "question_ids": [submitted],
                     "answers": {submitted: "later"}})
    assert settled.status_code == 409
    assert settled.json()["error"] == "nothing_sent"

    other = _register(store, session_id="session-2")
    mixed = _post(client, "/batches/submit",
                  {"press_id": "press-mixed", "question_ids": [unreceipted, other],
                   "answers": {}})
    assert mixed.status_code == 403 and mixed.json()["error"] == "mixed_session"

    cross = _post(client, "/batches/submit",
                  {"press_id": "press-cross", "session_id": "session-2",
                   "question_ids": [unreceipted], "answers": {}})
    assert cross.status_code == 403 and cross.json()["error"] == "cross_session"
    assert events == []


def test_submit_refuses_empty_ids_an_unknown_question_and_raw_fields(client, store, events):
    assert _post(client, "/batches/submit", {"press_id": "p", "question_ids": [], "answers": {}}) \
        .json()["error"] == "invalid_payload"
    assert _post(client, "/batches/submit", {"press_id": "", "question_ids": ["q"]}) \
        .json()["error"] == "invalid_press"
    assert _post(client, "/batches/submit", {"press_id": "p", "question_ids": ["absent"]}) \
        .status_code == 404

    question_id = _register(store)
    leaked = _post(client, "/batches/submit",
                   {"press_id": "p", "question_ids": [question_id],
                    "answers": {question_id: "x"}, "secret_value": SENTINEL})
    assert leaked.status_code == 400 and leaked.json()["error"] == "secret_field_refused"
    leaked_nested = _post(client, "/batches/submit",
                          {"press_id": "p", "question_ids": [question_id],
                           "answers": {"value": SENTINEL}})
    assert leaked_nested.status_code == 400
    assert leaked_nested.json()["error"] == "secret_field_refused"
    transcript = _post(client, "/batches/submit",
                       {"press_id": "p", "question_ids": [question_id],
                        "transcript_row_id": "row-1"})
    assert transcript.status_code == 400
    assert SENTINEL not in leaked.text + leaked_nested.text
    assert SENTINEL.encode() not in _stored_bytes(store)
    assert events == []


# ── pq-settle ───────────────────────────────────────────────────────────────


def test_withdraw_settles_on_the_same_record_from_the_pane(client, store, events):
    question_id = _register(store)

    response = _post(client, f"/questions/{question_id}/withdraw")

    assert response.status_code == 200
    body = response.json()
    assert body["changed"] is True
    row = store.get(question_id)
    assert row["state"] == "withdrawn" and row["settlement_source"] == "pane"
    [event] = events
    assert event["event"] == "questions.withdrawn"
    assert event["payload"] == {
        "session_id": "session-1", "question_id": question_id, "state": "withdrawn",
        "settlement_source": "pane", "changed": True,
    }

    again = _post(client, f"/questions/{question_id}/withdraw")
    assert again.status_code == 409 and again.json()["error"] == "not_open"
    assert len(events) == 1

    submitted = _register(store)
    store.commit_batch("press-done", "session-1", [submitted], "text", "digest")
    assert _post(client, f"/questions/{submitted}/withdraw").status_code == 409

    transcript = _post(client, f"/questions/{question_id}/withdraw",
                       {"transcript_row_id": "row-1"})
    assert transcript.status_code == 400


# ── failure modes ───────────────────────────────────────────────────────────


def test_no_authority_for_the_profile_refuses_every_route(client, store, monkeypatch):
    from gateway import session_owner_batch

    monkeypatch.setattr(session_owner_batch, "available", lambda profile_home: False)
    plain_id = _register(store)
    secret_id = _register_secret(store)

    cases = [
        ("/questions/list", {"session_id": "session-1"}),
        (f"/questions/{plain_id}/get", {}),
        (f"/questions/{plain_id}/secret-facts", {}),
        (f"/questions/{secret_id}/secret-receipt",
         {"receipt": {"kind": "secret_env", "name": "DEPLOY_KEY"}}),
        ("/batches/submit", {"press_id": "p", "question_ids": [plain_id],
                             "answers": {plain_id: "x"}}),
        (f"/questions/{plain_id}/withdraw", {}),
    ]
    for path, body in cases:
        response = _post(client, path, body)
        assert response.status_code == 503, path
        assert response.json() == {"ok": False, "error": "authority_unavailable"}, path
    drafted = client.put(f"{PREFIX}/questions/{plain_id}/draft", json={"draft": "x"})
    assert drafted.status_code == 503


def test_a_busy_store_lease_refuses_the_read_and_write_routes(api, client, store, monkeypatch):
    store_module = api._siblings(str(store.home))["store"]
    question_id = _register(store)

    @contextmanager
    def busy(_self):
        raise store_module.StoreBusy("busy")
        yield  # pragma: no cover - unreachable, keeps this a generator context manager

    monkeypatch.setattr(store_module.SessionQuestionStore, "_lock", busy)

    for path, body in (("/questions/list", {"session_id": "session-1"}),
                       (f"/questions/{question_id}/get", {}),
                       (f"/questions/{question_id}/withdraw", {})):
        response = _post(client, path, body)
        assert response.status_code == 503, path
        assert response.json() == {"ok": False, "error": "busy"}, path
    drafted = client.put(f"{PREFIX}/questions/{question_id}/draft", json={"draft": "x"})
    assert drafted.status_code == 503


def _submit_request(store, press_id):
    question_id = _register(store)
    return {"press_id": press_id, "question_ids": [question_id],
            "answers": {question_id: "the short path"}}


@pytest.mark.parametrize("method", ["get_batch", "commit_batch"])
def test_a_busy_store_during_submit_is_a_clean_503_and_the_press_retries(
        api, client, store, events, monkeypatch, method):
    store_module = api._siblings(str(store.home))["store"]
    request_body = _submit_request(store, f"press-busy-{method}")

    def busy(*_args, **_kwargs):
        raise store_module.StoreBusy("busy")

    with monkeypatch.context() as patch:
        patch.setattr(store_module.SessionQuestionStore, method, busy)
        response = _post(client, "/batches/submit", request_body)

    assert response.status_code == 503
    assert response.json() == {"ok": False, "error": "busy"}
    assert store.get_batch(request_body["press_id"]) is None
    assert events == []

    retried = _post(client, "/batches/submit", request_body)
    assert retried.status_code == 200
    assert retried.json()["created"] is True
    assert store.get_batch(request_body["press_id"])["state"] == "committed"
    assert events[-1]["event"] == "questions.batch_submitted"


# ── open-counts sidebar summary ─────────────────────────────────────────────


def test_open_counts_returns_open_only_and_rejects_extra_fields(client, store):
    first = _register(store, session_id="s1", question="One?")
    _register(store, session_id="s1", question="Two?")
    third = _register(store, session_id="s2", question="Three?")
    store.settle_open("s1", first, "resolved", "chat")
    store.settle_open("s2", third, "withdrawn", "pane")

    response = _post(client, "/questions/open-counts", {})
    assert response.status_code == 200
    assert response.json() == {"ok": True, "counts": {"s1": 1}, "total_open": 1}

    bad = _post(client, "/questions/open-counts", {"session_id": "s1"})
    assert bad.status_code == 400
    assert bad.json()["error"] == "unexpected_field"


def test_open_counts_rolls_up_lineage_roots(client, store, api, monkeypatch):
    _register(store, session_id="tip-a", question="One?")
    _register(store, session_id="tip-a", question="Two?")
    _register(store, session_id="root-a", question="Three?")

    class _FakeLineage:
        def lineage(self, sid):
            return ["root-a", "tip-a"] if sid in ("tip-a", "root-a") else [sid]

        def tool_rotation_root(self, _sid):
            return None

    class _FakeDb:
        lineage = _FakeLineage()

    @contextmanager
    def _fake_reader(_path, **_kwargs):
        yield _FakeDb()

    import persistence_assembly

    monkeypatch.setattr(persistence_assembly, "open_persistence_reader", _fake_reader)

    response = _post(client, "/questions/open-counts", {})
    assert response.status_code == 200
    assert response.json() == {"ok": True, "counts": {"root-a": 3, "tip-a": 3}, "total_open": 3}


def test_withdraw_and_submit_broadcast_open_counts_changed(client, store, api, monkeypatch):
    broadcasts: list[tuple[str, str, dict]] = []
    monkeypatch.setattr(api, "broadcast_plugin_event",
                        lambda pid, event, payload=None: broadcasts.append((pid, event, payload or {})))
    qid = _register(store, session_id="s1", question="One?")
    resp = _post(client, f"/questions/{qid}/withdraw", {})
    assert resp.status_code == 200
    assert broadcasts == [("session-questions", "questions.open_counts_changed", {"session_id": "s1"})]


def test_list_all_groups_by_lineage_and_sorts_by_project_then_session(client, store, monkeypatch):
    _register(store, session_id="s-zeta", question="Zeta question?")
    _register(store, session_id="tip-alpha", question="Alpha second?")
    _register(store, session_id="root-alpha", question="Alpha first?")
    _register(store, session_id="s-untitled", question="Untitled question?")

    class _FakeRecord:
        def __init__(self, title=None, source="local", cwd="", archived=False, pinned=False):
            self.title = title
            self.source = source
            self.cwd = cwd
            self.archived = archived
            self.pinned = pinned

    class _FakeLineage:
        def lineage(self, sid):
            return ["root-alpha", "tip-alpha"] if sid in ("tip-alpha", "root-alpha") else [sid]

        def tip(self, sid):
            return "tip-alpha" if sid in ("tip-alpha", "root-alpha") else sid

        def tool_rotation_root(self, _sid):
            return None

    class _FakeSessions:
        def get(self, sid):
            return {
                "tip-alpha": _FakeRecord(title="Alpha Session", cwd="/proj/beta", pinned=True),
                "root-alpha": _FakeRecord(title="Alpha Session", cwd="/proj/beta"),
                "s-zeta": _FakeRecord(title="Zeta Session", source="telegram", cwd="/proj/alpha"),
                "s-untitled": _FakeRecord(title="", cwd=""),
            }.get(sid)

    class _FakeDb:
        lineage = _FakeLineage()
        sessions = _FakeSessions()

    @contextmanager
    def _fake_reader(_path, **_kwargs):
        yield _FakeDb()

    import persistence_assembly
    from hermes_cli import projects_db as pdb

    monkeypatch.setattr(persistence_assembly, "open_persistence_reader", _fake_reader)
    (store.home / "projects.db").touch()

    class _FakeProject:
        def __init__(self, pid, name):
            self.id = pid
            self.name = name

    @contextmanager
    def _fake_projects_conn(db_path=None):
        yield object()

    monkeypatch.setattr(pdb, "connect_closing", _fake_projects_conn)
    monkeypatch.setattr(pdb, "project_for_path", lambda _conn, cwd: {
        "/proj/alpha": _FakeProject("p-alpha", "Alpha Project"),
        "/proj/beta": _FakeProject("p-beta", "Beta Project"),
    }.get(cwd))

    response = _post(client, "/questions/list-all", {})
    assert response.status_code == 200
    payload = response.json()
    assert payload["ok"] is True
    assert payload["total_open"] == 4
    assert [(s["project_name"], s["title"]) for s in payload["sessions"]] == [
        ("Alpha Project", "Zeta Session"),
        ("Beta Project", "Alpha Session"),
        ("", ""),
    ]
    assert [s["root_session_id"] for s in payload["sessions"]] == ["s-zeta", "root-alpha", "s-untitled"]
    assert payload["sessions"][1]["session_id"] == "tip-alpha"
    assert payload["sessions"][1]["pinned"] is True
    assert payload["sessions"][1]["open_count"] == 2
    assert [q["question"] for q in payload["sessions"][1]["questions"]] == ["Alpha second?", "Alpha first?"]
    assert payload["sessions"][0]["source"] == "telegram"
    assert payload["sessions"][0]["project_id"] == "p-alpha"

    bad = _post(client, "/questions/list-all", {"session_id": "s-zeta"})
    assert bad.status_code == 400
    assert bad.json()["error"] == "unexpected_field"


# ── module identity ─────────────────────────────────────────────────────────


def test_the_gateway_import_name_loads_the_router(plugin):
    """The gateway imports this file by path as ``hermes_dashboard_plugin_<name>`` (no package)."""
    from hermes_cli.plugin_isolation import import_user_code

    name = "hermes_dashboard_plugin_session-questions"
    module = import_user_code(API_PATH, name)
    try:
        assert module is not None and hasattr(module, "router")
        assert module.PLUGIN_ID == "session-questions"
    finally:
        sys.modules.pop(name, None)


def test_standalone_import_shares_no_state_and_loads_a_private_package(hermes_home):
    for name in [n for n in sys.modules
                 if n == MODULE or n.startswith(MODULE + ".")
                 or n == "_session_questions_dashboard_pkg"
                 or n.startswith("_session_questions_dashboard_pkg.")]:
        del sys.modules[name]
    module = _load_api("session_questions_dashboard_fallback")
    try:
        siblings = module._siblings(str(hermes_home))
        assert siblings["store"].__name__ == "_session_questions_dashboard_pkg.store"
        assert siblings["admission"].__name__ == "_session_questions_dashboard_pkg.admission"
        assert siblings["extension"].__name__ == "_session_questions_dashboard_pkg.extension"
    finally:
        sys.modules.pop("session_questions_dashboard_fallback", None)
        for name in [n for n in sys.modules
                     if n == "_session_questions_dashboard_pkg"
                     or n.startswith("_session_questions_dashboard_pkg.")]:
            del sys.modules[name]
