"""Newest-first timeline pages and opt-in compaction markers."""

from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from persistence.conversation.messages import NewMessage
from persistence_assembly import open_persistence, profile_scope
from tests.fixtures.storage_seed import seed_session


def _append(store, session_id, messages):
    store.messages.append_batch(session_id, [NewMessage.from_live(message) for message in messages])


def _compact(store, session_id, messages):
    store.messages.compact(session_id, [NewMessage.from_live(message) for message in messages])


@pytest.fixture
def timeline_client(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    from hermes_cli.web_routers.sessions import manage_router

    app = FastAPI()
    app.include_router(manage_router)
    with open_persistence(profile_scope(home=home)) as db:
        seed_session(db, "long", "desktop")
        with TestClient(app) as client:
            yield db, client


def test_latest_timeline_pages_without_gaps_and_keeps_oldest_default(timeline_client):
    db, client = timeline_client
    _append(db, "long", [{"role": "user", "content": f"ask {i}", "timestamp": 100 + i} for i in range(12)])
    seen = []
    cursor = None
    for _ in range(3):
        params = {"order": "latest", "limit": 5}
        if cursor is not None:
            params["before_row_id"] = cursor
        page = client.get("/api/sessions/long/timeline", params=params)
        assert page.status_code == 200
        body = page.json()
        seen.extend(entry["preview"] for entry in body["entries"])
        assert body["pagination"]["has_more"] is (len(seen) < 12)
        cursor = body["pagination"]["next_cursor"]
        if not body["pagination"]["has_more"]:
            assert cursor is None
            break
        assert cursor
    assert seen == [f"ask {i}" for i in range(11, -1, -1)]
    assert len(seen) == len(set(seen)) == 12
    oldest = client.get("/api/sessions/long/timeline", params={"limit": 2}).json()
    assert [entry["preview"] for entry in oldest["entries"]] == ["ask 0", "ask 1"]
    assert "compactions" not in oldest


def test_include_compactions_and_message_markers_are_opt_in(timeline_client):
    from agent.context_compressor import SUMMARY_PREFIX, _LEAN_RECOVERY_HEADING, _LEAN_USER_MESSAGES_HEADING, _SUMMARY_END_MARKER

    db, client = timeline_client
    sid = "long"
    _append(db, sid, [
        {"role": "user", "content": "old ask", "timestamp": 10},
        {"role": "assistant", "content": "old answer", "timestamp": 11},
    ])
    summary = (
        SUMMARY_PREFIX + "reader summary of the beacon\n\n"
        + _LEAN_USER_MESSAGES_HEADING + "\n> old ask\n\n"
        + _LEAN_RECOVERY_HEADING + "\nThe 2 compacted message(s) remain fully preserved in session history."
    )
    _compact(db, sid, [{"role": "user", "content": summary, "_compressed_summary": True, "timestamp": 12}])
    _append(db, sid, [
        {"role": "user", "content": SUMMARY_PREFIX + "handoff\n" + _SUMMARY_END_MARKER + "\nlive ask",
         "_compressed_summary": True, "timestamp": 13},
        {"role": "assistant", "content": "live answer", "timestamp": 14},
    ])

    plain = client.get(f"/api/sessions/{sid}/timeline").json()
    assert "compactions" not in plain
    marked = client.get(f"/api/sessions/{sid}/timeline", params={"include_compactions": True, "order": "latest"}).json()
    assert marked["compactions"]
    boundary = next(mark for mark in marked["compactions"] if "reader summary" in mark["preview"])
    assert set(boundary) >= {"row_id", "timestamp", "compacted_messages", "preview"}
    assert boundary["compacted_messages"] == 2
    assert "reader summary" in boundary["preview"]
    assert _LEAN_USER_MESSAGES_HEADING not in boundary["preview"]
    assert _LEAN_RECOVERY_HEADING not in boundary["preview"]

    hidden = client.get(f"/api/sessions/{sid}/messages", params={"include_compacted": True}).json()
    assert not any(row.get("display_kind") == "compaction" for row in hidden["messages"])
    shown = client.get(f"/api/sessions/{sid}/messages", params={
        "include_compacted": True, "include_compaction_markers": True, "order": "oldest", "limit": 20,
    }).json()
    markers = [row for row in shown["messages"] if row.get("display_kind") == "compaction"]
    assert markers
    assert "reader summary" in markers[0]["display_content"]
    assert _LEAN_RECOVERY_HEADING not in markers[0]["display_content"]
    assert markers[0]["compacted_messages"] == 2
    carrier = next(row for row in shown["messages"] if row.get("display_content") == "live ask")
    assert carrier.get("display_kind") != "compaction"

    anchor = next(entry["row_id"] for entry in marked["entries"] if entry["preview"] == "live ask")
    around = client.get(f"/api/sessions/{sid}/messages/around", params={
        "row_id": anchor, "include_compaction_markers": True,
    }).json()
    assert any(row.get("display_kind") == "compaction" or row.get("display_content") == "live ask" for row in around["messages"])
    untouched = client.get(f"/api/sessions/{sid}/messages/around", params={"row_id": anchor}).json()
    assert not any(row.get("display_kind") == "compaction" for row in untouched["messages"])


def test_around_accepts_a_compaction_anchor_only_when_markers_are_requested(timeline_client):
    from agent.context_compressor import SUMMARY_PREFIX, _LEAN_RECOVERY_HEADING, _LEAN_USER_MESSAGES_HEADING

    db, client = timeline_client
    sid = "long"
    _append(db, sid, [
        {"role": "user", "content": "old ask", "timestamp": 10},
        {"role": "assistant", "content": "old answer", "timestamp": 11},
    ])
    summary = (
        SUMMARY_PREFIX + "reader summary of the beacon\n\n"
        + _LEAN_USER_MESSAGES_HEADING + "\n> old ask\n\n"
        + _LEAN_RECOVERY_HEADING + "\nThe 2 compacted message(s) remain fully preserved in session history."
    )
    _compact(db, sid, [{"role": "user", "content": summary, "_compressed_summary": True, "timestamp": 12}])
    marked = client.get(
        f"/api/sessions/{sid}/timeline", params={"include_compactions": True, "order": "latest"}
    ).json()
    boundary = next(mark for mark in marked["compactions"] if "reader summary" in mark["preview"])

    hidden = client.get(f"/api/sessions/{sid}/messages/around", params={"row_id": boundary["row_id"]})
    assert hidden.status_code == 404

    shown = client.get(f"/api/sessions/{sid}/messages/around", params={
        "row_id": boundary["row_id"], "include_compaction_markers": True,
    })
    assert shown.status_code == 200
    markers = [row for row in shown.json()["messages"] if row.get("display_kind") == "compaction"]
    assert markers
    assert markers[0]["id"] == boundary["row_id"]
    assert "reader summary" in markers[0]["display_content"]
