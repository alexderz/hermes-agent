"""Projects dashboard router at its HTTP boundary: GET /state and follow-up POST."""

from __future__ import annotations

import importlib.util
import sqlite3
import sys
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from hermes_sdk import CreatedSession
from persistence.conversation.messages import NewMessage
from plugins.projects.roles_store import (
    explicit_entry,
    put_assignment,
    role_scope,
    write_role_file,
)
from plugins.projects.store import ProjectStore

from tests.plugins.projects.roles_support import (
    DbSessions,
    create_session,
    open_profile_persistence,
)

PLUGIN_DIR = Path(__file__).resolve().parents[3] / "plugins" / "projects"
API_PATH = PLUGIN_DIR / "dashboard" / "plugin_api.py"
PREFIX = "/api/plugins/projects"


def _load_api(name: str = "projects_dashboard_api"):
    sys.modules.pop(name, None)
    spec = importlib.util.spec_from_file_location(name, API_PATH)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def api():
    module = _load_api()
    try:
        yield module
    finally:
        sys.modules.pop("projects_dashboard_api", None)


@pytest.fixture
def client(api):
    app = FastAPI()
    app.include_router(api.router, prefix=PREFIX)
    with TestClient(app) as test_client:
        yield test_client


def _projects_meta_db(home: Path) -> None:
    path = home / "projects.db"
    conn = sqlite3.connect(path)
    try:
        conn.execute(
            "CREATE TABLE projects (id TEXT PRIMARY KEY, slug TEXT, name TEXT, color TEXT, primary_path TEXT)"
        )
        conn.executemany(
            "INSERT INTO projects (id, slug, name, color, primary_path) VALUES (?,?,?,?,?)",
            [
                ("p1", "alpha", "Alpha Project", "#2dd4bf", None),
                ("p2", "beta", "Beta Project", "#c084fc", None),
            ],
        )
        conn.commit()
    finally:
        conn.close()


def _seed_profile(tmp_path: Path):
    from hermes_constants import set_hermes_home_override

    home = tmp_path / "profile-home"
    home.mkdir()
    token = set_hermes_home_override(home)
    _projects_meta_db(home)
    data_dir = home / "plugin-data" / "projects"
    store = ProjectStore(data_dir / "projects.db")
    db = open_profile_persistence(home)
    try:
        for sid, title in (
            ("owner", "Owner Chat"),
            ("worker", "Worker Chat"),
            ("thread-1", "Thread A"),
            ("open-thread", "Open thread"),
        ):
            create_session(db, sid)
            db.sessions.set_title(sid, title)
        db.messages.append("thread-1", NewMessage(role="user", content="hello there"))
    finally:
        db.close()
    store.register_thread(
        "thread-1",
        project_id="p1",
        parent_root="owner",
        anchor_message_id="m-anchor",
        title="Thread A",
        suggested_folder="work/thread-a",
    )
    store.register_thread(
        "open-thread", project_id="p1", parent_root="owner", title="Still open"
    )
    submission, _ = store.create_submission(
        assignment_id="thread:thread-1",
        attempt=1,
        idempotency_key="handoff:ho-1",
        sender_root="owner",
        recipient_root="owner",
        kind="thread_settle",
        outcome_text="Settled outcome text",
        evidence_refs=["proof/a.txt"],
        obligations=["follow the plan"],
        thread_root="thread-1",
        disposition="accepted",
    )
    store.create_handoff(
        source_project_id="p1",
        source_thread_root="thread-1",
        source_is_general=False,
        target_project_id="p2",
        target_owner_root="owner-p2",
        outcome_text="Settled outcome text",
        evidence_refs=["proof/a.txt"],
        obligations=["follow the plan"],
        authority_bounds="local edits only",
        destination_chat_link="hermes://project/p2/chat?session=owner-p2",
    )
    store.settle_thread(
        "thread-1",
        submission_id=submission["submission_id"],
        sender_root="owner",
        outcome_message_id="m-outcome",
    )
    store.assign(
        parent_root="owner",
        assignee_root="worker",
        project_id="p1",
        outcome="Deliver the build",
        assignment_id="a1",
        linked_question_ids=["q-secret-1", "q-secret-2"],
    )
    store.create_submission(
        assignment_id="a1",
        attempt=1,
        idempotency_key="k1",
        sender_root="worker",
        recipient_root="owner",
        kind="deliverable",
        outcome_text="Build done",
        evidence_refs=["proof/build.txt"],
    )
    handle = open_profile_persistence(home)
    sessions = DbSessions(handle)
    try:
        with role_scope(data_dir, home, sessions=sessions):
            write_role_file("owner", "Own the project.")
            put_assignment("owner", explicit_entry("owner"))
    finally:
        handle.close()
    return home, token


@pytest.fixture
def seeded(tmp_path):
    from hermes_constants import reset_hermes_home_override

    home, token = _seed_profile(tmp_path)
    try:
        yield home
    finally:
        reset_hermes_home_override(token)


def test_get_state_projects_threads_work_and_roles(client, seeded):
    response = client.get(f"{PREFIX}/state")
    assert response.status_code == 200
    body = response.json()
    assert set(body) == {"threads", "workItems", "rolesState"}

    threads = {item["threadSessionId"]: item for item in body["threads"]}
    settled = threads["thread-1"]
    assert settled["threadId"] == "thread-1"
    assert settled["projectId"] == "p1"
    assert settled["parentSessionId"] == "owner"
    assert settled["anchorMessageId"] == "m-anchor"
    assert settled["state"] == "settled"
    assert settled["title"] == "Thread A"
    assert settled["messageCount"] >= 1
    assert settled["suggestedFolder"] == "work/thread-a"
    settlement = settled["settlement"]
    assert settlement["outcome"] == "Settled outcome text"
    assert settlement["consequential"] is False
    assert settlement["outcomeMessageId"] == "m-outcome"
    assert settlement["evidenceRefs"] == ["proof/a.txt"]
    assert settlement["obligations"] == ["follow the plan"]
    assert settlement["settledAt"].endswith("Z")
    handoff = settlement["handoff"]
    assert handoff["targetProjectId"] == "p2"
    assert handoff["targetProjectLabel"] == "Beta Project"
    assert handoff["targetProjectColor"] == "#c084fc"
    assert handoff["targetChatId"] == "owner-p2"
    assert handoff["destinationChatLink"].startswith("hermes://project/p2/chat")
    assert threads["open-thread"]["state"] == "open"
    assert "settlement" not in threads["open-thread"]

    assert len(body["workItems"]) == 1
    work = body["workItems"][0]
    assert work["assignmentId"] == "a1"
    assert work["projectId"] == "p1"
    assert work["outcome"] == "Deliver the build"
    assert work["status"] == "active"
    assert work["supervisorTitle"] == "Owner Chat"
    assert work["assigneeTitle"] == "Worker Chat"
    assert work["attempt"] == 1
    assert work["waitKind"] is None
    assert work["evidenceRefs"] == ["proof/build.txt"]
    assert work["linkedQuestionCount"] == 2
    assert work["needsUser"] is True
    assert "outcome" in work and "lastMaterialChange" in work and "nextOrWait" in work

    roles_state = body["rolesState"]
    assert roles_state["assignments"]["owner"]["role"] == "owner"
    assert roles_state["active_segment_to_root"]["owner"] == "owner"
    assert "palette" in roles_state and "teal" in roles_state["palette"]
    assert "icons" in roles_state and "owner" in roles_state["icons"]

    raw = response.text
    assert "SECRET_QUESTION_TEXT" not in raw
    assert "question text" not in raw
    assert "q-secret-1" not in raw  # only the count crosses the boundary


def test_state_is_profile_scoped(client, seeded, tmp_path):
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override

    root = seeded
    peer = root / "profiles" / "peer"
    peer.mkdir(parents=True)
    (peer / "config.yaml").write_text("{}\n", encoding="utf-8")
    peer_data = peer / "plugin-data" / "projects"
    peer_store = ProjectStore(peer_data / "projects.db")
    peer_store.register_thread(
        "peer-thread", project_id="p2", parent_root="peer-owner", title="Peer only"
    )
    token = set_hermes_home_override(peer)
    try:
        body = client.get(f"{PREFIX}/state").json()
    finally:
        reset_hermes_home_override(token)
    ids = {item["threadSessionId"] for item in body["threads"]}
    assert ids == {"peer-thread"}
    assert "owner" not in body["rolesState"]["assignments"]


def test_follow_up_creates_new_thread_and_keeps_settled_thread(client, seeded, monkeypatch, api):
    home = seeded
    seen_payload = {}
    broadcasts = []
    db = open_profile_persistence(home)
    try:
        def fake_create(profile_home, payload):
            seen_payload.update(payload)
            create_session(db, "new-thread-id")
            db.sessions.set_title("new-thread-id", payload["title"])
            return {"stored_session_id": "new-thread-id", "session_id": "ephemeral-id"}

        monkeypatch.setattr(api, "gateway_session_create", fake_create)
        monkeypatch.setattr(
            api,
            "broadcast_plugin_event",
            lambda plugin_id, event, payload=None: broadcasts.append(
                (plugin_id, event, payload)
            ),
        )
        response = client.post(f"{PREFIX}/threads/thread-1/follow-up", json={"title": "Next step"})
    finally:
        db.close()
    assert response.status_code == 201
    body = response.json()
    assert body["threadSessionId"] == "new-thread-id"
    assert body["threadId"] == "new-thread-id"
    assert body["projectId"] == "p1"
    assert body["parentSessionId"] == "owner"
    assert body["anchorMessageId"] == "m-outcome"
    assert body["title"] == "Next step"
    assert body["state"] == "open"
    assert body["messageCount"] == 0
    assert "settlement" not in body
    assert body["suggestedFolder"].startswith("projects/p1/")
    assert seen_payload["title"] == "Next step"
    assert seen_payload["request_id"].startswith("projects-follow-up-")
    assert "source" not in seen_payload
    assert broadcasts == [
        (
            "projects",
            "threads.changed",
            {"thread_id": "new-thread-id", "project_id": "p1", "state": "open"},
        )
    ]
    store = ProjectStore(home / "plugin-data" / "projects" / "projects.db")
    settled = store.get_thread("thread-1")
    assert settled["state"] == "settled"
    assert settled["anchor_message_id"] == "m-anchor"
    assert settled["outcome_message_id"] == "m-outcome"
    assert settled["title"] == "Thread A"
    new_thread = store.get_thread("new-thread-id")
    assert new_thread["project_id"] == "p1"
    assert new_thread["parent_root"] == "owner"
    assert new_thread["state"] == "open"
    assert new_thread["anchor_message_id"] == "m-outcome"


def test_follow_up_errors_404_409_503_and_immutable_rows(client, seeded, monkeypatch, api):
    home = seeded
    missing = client.post(f"{PREFIX}/threads/no-such-thread/follow-up", json={})
    assert missing.status_code == 404
    assert missing.json() == {"ok": False, "error": "not_found"}

    open_thread = client.post(f"{PREFIX}/threads/open-thread/follow-up", json={})
    assert open_thread.status_code == 409
    assert open_thread.json() == {"ok": False, "error": "not_settled"}

    bad_body = client.post(
        f"{PREFIX}/threads/thread-1/follow-up", content=b"[]", headers={"content-type": "application/json"}
    )
    assert bad_body.status_code == 400
    assert bad_body.json() == {"ok": False, "error": "invalid_body"}
    extra = client.post(
        f"{PREFIX}/threads/thread-1/follow-up",
        json={"title": "ok", "unexpected": True},
    )
    assert extra.status_code == 400
    assert extra.json() == {"ok": False, "error": "unexpected_field"}

    store = ProjectStore(home / "plugin-data" / "projects" / "projects.db")
    before_threads = store.list_threads()

    def unavailable(profile_home, payload):
        raise api.GatewayUnavailableError("down")

    monkeypatch.setattr(api, "gateway_session_create", unavailable)
    down = client.post(f"{PREFIX}/threads/thread-1/follow-up", json={})
    assert down.status_code == 503
    assert down.json() == {"ok": False, "error": "gateway_unavailable"}
    assert store.list_threads() == before_threads

    def no_id(profile_home, payload):
        return {"session_id": "", "stored_session_id": None}

    monkeypatch.setattr(api, "gateway_session_create", no_id)
    failed = client.post(f"{PREFIX}/threads/thread-1/follow-up", json={})
    assert failed.status_code == 503
    assert failed.json() == {"ok": False, "error": "session_create_failed"}
    assert store.list_threads() == before_threads
