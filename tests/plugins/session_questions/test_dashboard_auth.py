"""The session-questions route table behind the gateway's real dashboard auth middleware (G4).

``gated_auth_middleware`` is mounted on the test app exactly as ``hermes_cli.web_server`` mounts it
(``app.state.auth_required``), and the stub provider completes an in-process login with no network.
Every request is then driven through the router with a real temp-home store.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from hermes_cli.dashboard_auth import clear_providers, register_provider
from hermes_cli.dashboard_auth.cookies import SESSION_AT_COOKIE
from hermes_cli.dashboard_auth.middleware import gated_auth_middleware
from tests.hermes_cli.conftest_dashboard_auth import StubAuthProvider
from tests.plugins.session_questions.conftest import MODULE

PREFIX = "/api/plugins/session-questions"
API_PATH = (Path(__file__).resolve().parents[3] / "plugins" / "session-questions"
            / "dashboard" / "plugin_api.py")
SENTINEL = "auth-secret-" + "1a2b3c4d5e6f"  # built by concatenation: a fake value


def _load_api():
    name = "session_questions_dashboard_auth_api"
    sys.modules.pop(name, None)
    spec = importlib.util.spec_from_file_location(name, API_PATH)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def api(plugin):
    import importlib

    sys.modules[MODULE].admission = importlib.import_module(MODULE + ".admission")
    module = _load_api()
    try:
        yield module
    finally:
        sys.modules.pop("session_questions_dashboard_auth_api", None)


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


def _access_token() -> str:
    provider = StubAuthProvider()
    register_provider(provider)
    redirect_uri = "http://hermes.test/auth/callback"
    start = provider.start_login(redirect_uri=redirect_uri)
    state = parse_qs(urlparse(start.redirect_url).query)["state"][0]
    verifier = dict(part.split("=", 1)
                    for part in start.cookie_payload["hermes_session_pkce"].split(";"))["verifier"]
    session = provider.complete_login(code="stub_code", state=state, code_verifier=verifier,
                                      redirect_uri=redirect_uri)
    return session.access_token


@pytest.fixture
def gated(api, authority):
    app = FastAPI()
    app.state.auth_required = True
    app.state.bound_host = "hermes.test"
    app.state.bound_port = 80
    app.state.ui_surface = "dashboard"
    app.middleware("http")(gated_auth_middleware)
    app.include_router(api.router, prefix=PREFIX)
    clear_providers()
    token = _access_token()
    try:
        with TestClient(app, base_url="http://hermes.test") as client:
            yield client, token
    finally:
        clear_providers()


def _auth(token: str) -> dict[str, str]:
    return {"Cookie": f"{SESSION_AT_COOKIE}={token}"}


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


def _call(client, method, path, token, body=None):
    return client.request(method, f"{PREFIX}{path}", json={} if body is None else body,
                          headers=_auth(token))


@pytest.mark.parametrize("method,path,body", [
    ("POST", "/questions/list", {"session_id": "session-1"}),
    ("POST", "/questions/q1/get", {}),
    ("PUT", "/questions/q1/draft", {"draft": "x"}),
    ("POST", "/questions/q1/secret-facts", {}),
    ("POST", "/questions/q1/secret-receipt", {"receipt": {"kind": "secret_env", "name": "N"}}),
    ("POST", "/batches/submit", {"press_id": "p", "question_ids": ["q1"], "answers": {}}),
    ("POST", "/questions/q1/withdraw", {}),
])
def test_every_route_refuses_an_unauthenticated_call(gated, method, path, body):
    client, _token = gated
    response = client.request(method, f"{PREFIX}{path}", json=body)
    assert response.status_code == 401
    assert response.json()["error"] == "unauthenticated"


def test_an_authenticated_call_reaches_the_router(gated, store):
    client, token = gated
    _register(store)
    response = _call(client, "POST", "/questions/list", token, {"session_id": "session-1"})
    assert response.status_code == 200
    assert response.json()["ok"] is True
    assert len(response.json()["questions"]) == 1


def test_a_cross_session_question_id_is_refused_on_every_scoped_route(gated, store, events):
    client, token = gated
    question_id = _register(store)
    secret_id = _register_secret(store)
    other = _register(store, session_id="session-2")
    wrong = {"session_id": "session-2"}

    calls = [
        ("POST", f"/questions/{question_id}/get", wrong),
        ("PUT", f"/questions/{question_id}/draft", {"draft": "x", **wrong}),
        ("POST", f"/questions/{secret_id}/secret-facts", wrong),
        ("POST", f"/questions/{secret_id}/secret-receipt",
         {"receipt": {"kind": "secret_env", "name": "DEPLOY_KEY"}, **wrong}),
        ("POST", f"/questions/{question_id}/withdraw", wrong),
        ("POST", "/batches/submit",
         {"press_id": "p", "question_ids": [question_id], "answers": {question_id: "x"}, **wrong}),
    ]
    for method, path, body in calls:
        response = _call(client, method, path, token, body)
        assert response.status_code == 403, (method, path)
        assert response.json()["error"] == "cross_session", (method, path)

    mixed = _call(client, "POST", "/batches/submit", token,
                  {"press_id": "p2", "question_ids": [question_id, other], "answers": {}})
    assert mixed.status_code == 403 and mixed.json()["error"] == "mixed_session"
    assert store.get(question_id)["state"] == "open"
    assert events == []


@pytest.mark.parametrize("state", ["submitted", "resolved", "withdrawn"])
def test_non_open_questions_are_refused_on_every_open_only_verb(gated, store, events, state):
    client, token = gated
    plain_id = _register(store)
    secret_id = _register_secret(store)
    if state == "submitted":
        store.stage_receipt(secret_id, {"kind": "secret_env", "name": "DEPLOY_KEY"})
        store.commit_batch("press-state", "session-1", [plain_id, secret_id], "text", "digest")
    else:
        store.settle_open("session-1", plain_id, state, "chat")
        store.settle_open("session-1", secret_id, state, "chat")

    for method, path, body in (
        ("PUT", f"/questions/{plain_id}/draft", {"draft": "x"}),
        ("POST", f"/questions/{plain_id}/withdraw", {}),
        ("POST", f"/questions/{secret_id}/secret-facts", {}),
        ("POST", f"/questions/{secret_id}/secret-receipt",
         {"receipt": {"kind": "secret_env", "name": "DEPLOY_KEY"}}),
    ):
        response = _call(client, method, path, token, body)
        assert response.status_code == 409, (state, method, path)
        assert response.json()["error"] == "not_open", (state, method, path)

    submitted = _call(client, "POST", "/batches/submit", token,
                      {"press_id": f"press-{state}", "question_ids": [plain_id],
                       "answers": {plain_id: "x"}})
    assert submitted.status_code == 409
    assert submitted.json()["ok"] is False
    assert events == []


@pytest.mark.parametrize("field", ["value", "secret", "secret_value", "transcript_row_id"])
def test_raw_secret_and_transcript_fields_are_refused_without_echo(gated, store, events, field):
    client, token = gated
    plain_id = _register(store)
    secret_id = _register_secret(store)

    bodies = [
        ("PUT", f"/questions/{plain_id}/draft", {"draft": "x", field: SENTINEL}),
        ("POST", "/questions/list", {"session_id": "session-1", field: SENTINEL}),
        ("POST", f"/questions/{plain_id}/get", {field: SENTINEL}),
        ("POST", f"/questions/{secret_id}/secret-facts", {field: SENTINEL}),
        ("POST", f"/questions/{secret_id}/secret-receipt",
         {"receipt": {"kind": "secret_env", "name": "DEPLOY_KEY"}, field: SENTINEL}),
        ("POST", "/batches/submit",
         {"press_id": "p", "question_ids": [plain_id], "answers": {plain_id: "x"},
          field: SENTINEL}),
        ("POST", f"/questions/{plain_id}/withdraw", {field: SENTINEL}),
    ]
    for method, path, body in bodies:
        response = _call(client, method, path, token, body)
        assert response.status_code == 400, (field, path)
        assert response.json()["ok"] is False
        assert SENTINEL not in response.text, (field, path)

    nested = _call(client, "POST", "/batches/submit", token,
                   {"press_id": "p", "question_ids": [plain_id],
                    "answers": {field: SENTINEL}})
    assert nested.status_code == 400
    assert SENTINEL not in nested.text
    assert SENTINEL.encode() not in _stored_bytes(store)
    assert events == []
    assert store.get(plain_id)["state"] == "open"
    assert store.get(plain_id)["draft"] is None
    assert store.get(secret_id)["safe_receipt"] is None
