"""Session-scoped FTS search for the in-thread find bar."""

from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from persistence.conversation.messages import NewMessage
from persistence_assembly import open_persistence, profile_scope
from tests.fixtures.storage_holder import raw_holder
from tests.fixtures.storage_seed import seed_messages, seed_session


def _append(store, session_id, messages):
    store.messages.append_batch(session_id, [NewMessage.from_live(message) for message in messages])


def _write_sql(store, sql, params=()):
    raw_holder(store)._execute_write(lambda conn: conn.execute(sql, params))


@pytest.fixture
def search_client(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    from hermes_cli.web_routers.sessions import manage_router

    app = FastAPI()
    app.include_router(manage_router)
    with open_persistence(profile_scope(home=home)) as db:
        seed_session(db, "chat", "desktop")
        with TestClient(app) as client:
            yield db, client, home


def test_session_search_matches_only_this_lineage_and_pages_newest_first(search_client):
    db, client, _ = search_client
    _append(db, "chat", [
        {"role": "user", "content": "deploy the lighthouse", "timestamp": 10},
        {"role": "assistant", "content": "lighthouse is up", "timestamp": 20},
        {"role": "tool", "content": "lighthouse tool log", "tool_name": "terminal", "timestamp": 30},
        {"role": "user", "content": "unrelated weather", "timestamp": 40},
    ])
    seed_session(db, "other", "desktop")
    seed_messages(db, "other", {"role": "user", "content": "lighthouse in another chat", "timestamp": 50})

    response = client.get("/api/sessions/chat/search", params={"q": "lighthouse", "limit": 1})
    assert response.status_code == 200
    body = response.json()
    assert body["total"] == 2
    assert body["has_more"] is True
    assert len(body["results"]) == 1
    hit = body["results"][0]
    assert set(hit) == {"row_id", "role", "snippet", "timestamp"}
    assert hit["role"] == "assistant"
    assert "lighthouse" in hit["snippet"].lower()
    assert "<" not in hit["snippet"]
    second = client.get("/api/sessions/chat/search", params={"q": "lighthouse", "limit": 1, "offset": 1}).json()
    assert second["has_more"] is False
    assert second["results"][0]["role"] == "user"
    assert second["total"] == 2
    assert {hit["row_id"], second["results"][0]["row_id"]} != set()


def test_session_search_tools_toggle_and_excludes_summaries_dead_and_hidden(search_client):
    db, client, _ = search_client
    _append(db, "chat", [
        {"role": "user", "content": "keep the original beacon", "timestamp": 1},
        {"role": "tool", "content": "beacon tool output", "tool_name": "terminal", "timestamp": 2},
        {"role": "user", "content": "beacon <script>alert(1)</script> note", "timestamp": 3},
        {"role": "user", "content": "[CONTEXT COMPACTION — REFERENCE ONLY] beacon summary",
         "_compressed_summary": True, "timestamp": 4},
        {"role": "assistant", "content": "[CONTEXT SUMMARY] beacon legacy", "timestamp": 5},
        {"role": "user", "content": "hidden beacon", "display_kind": "hidden", "timestamp": 6},
        {"role": "user", "content": "dead beacon", "timestamp": 7},
    ])
    from tests.fixtures.storage_read import transcript_rows
    dead = next(row for row in transcript_rows(db, "chat") if row["content"] == "dead beacon")
    _write_sql(db, "UPDATE messages SET active = 0, compacted = 0 WHERE id = ?", (dead["id"],))

    plain = client.get("/api/sessions/chat/search", params={"q": "beacon"}).json()
    roles = [hit["role"] for hit in plain["results"]]
    snippets = " ".join(hit["snippet"] for hit in plain["results"])
    assert roles == ["user", "user"]
    assert "tool" not in roles
    assert "summary" not in snippets.lower()
    assert "legacy" not in snippets.lower()
    assert "hidden" not in snippets.lower()
    assert "dead" not in snippets.lower()
    assert "<script>" not in snippets
    assert plain["total"] == 2

    with_tools = client.get("/api/sessions/chat/search", params={"q": "beacon", "include_tools": True}).json()
    assert [hit["role"] for hit in with_tools["results"]] == ["user", "tool", "user"]
    assert with_tools["total"] == 3


def test_session_search_special_characters_do_not_raise_and_empty_query_is_empty(search_client):
    db, client, _ = search_client
    _append(db, "chat", [{"role": "user", "content": "alpha-beta:gamma quoted", "timestamp": 1}])
    for query in ('alpha-beta:gamma', '"quoted"', "foo:bar-baz", "a OR NOT b"):
        response = client.get("/api/sessions/chat/search", params={"q": query})
        assert response.status_code == 200, query
        assert "results" in response.json()
    empty = client.get("/api/sessions/chat/search", params={"q": "   "})
    assert empty.status_code == 200
    assert empty.json() == {"results": [], "total": 0, "has_more": False}


def test_session_search_profile_and_owner_scope(search_client):
    db, client, home = search_client
    _append(db, "chat", [{"role": "user", "content": "default beacon", "timestamp": 1}])
    db.sessions.end("chat", "compression")
    seed_session(db, "chat-tip", "desktop", parent_session_id="chat")
    _append(db, "chat-tip", [{"role": "user", "content": "tip beacon", "timestamp": 2}])
    work = home / "profiles" / "work"
    work.mkdir(parents=True)
    with open_persistence(profile_scope(home=work)) as other:
        seed_session(other, "chat", "desktop")
        seed_messages(other, "chat", {"role": "user", "content": "work beacon"})

    root = client.get("/api/sessions/chat/search", params={"q": "beacon"}).json()
    assert {hit["snippet"] for hit in root["results"]}
    assert any("tip beacon" in hit["snippet"] or "beacon" in hit["snippet"] for hit in root["results"])
    assert all("work beacon" not in hit["snippet"] for hit in root["results"])
    work_page = client.get("/api/sessions/chat/search", params={"q": "beacon", "profile": "work"}).json()
    assert work_page["results"]
    assert all("work" in hit["snippet"] or "beacon" in hit["snippet"] for hit in work_page["results"])
    assert client.get("/api/sessions/missing/search", params={"q": "beacon"}).status_code == 404
    _write_sql(db, "UPDATE sessions SET profile_name = 'wrong-owner' WHERE id = 'chat-tip'")
    assert client.get("/api/sessions/chat/search", params={"q": "beacon"}).status_code == 404
