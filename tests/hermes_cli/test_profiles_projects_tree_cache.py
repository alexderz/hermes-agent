"""The project tree is cached by database fingerprint, not by a blind TTL.

A repeated poll with the same profile and preview limit must not rescan
sessions. A write to state.db or projects.db, or a different query, must miss.
"""

import pytest

from tests.hermes_cli.test_profiles_sidebar_scope import _seed_project, _seed_session


@pytest.fixture
def tree_client(monkeypatch, tmp_path, _isolate_hermes_home):
    from hermes_cli import profiles
    from hermes_cli.web_routers import profiles as profiles_routes
    from hermes_constants import get_hermes_home

    default_home = get_hermes_home()
    profiles_root = default_home / "profiles"
    worker_home = profiles_root / "worker"
    for home in (default_home, worker_home):
        home.mkdir(parents=True, exist_ok=True)
        (home / "config.yaml").write_text("{}\n", encoding="utf-8")
    monkeypatch.setattr(profiles, "_get_default_hermes_home", lambda: default_home)
    monkeypatch.setattr(profiles, "_get_profiles_root", lambda: profiles_root)
    clear = getattr(profiles_routes, "_projects_tree_cache_clear", None)
    if clear is not None:
        clear()

    try:
        from starlette.testclient import TestClient
    except ImportError:
        pytest.skip("fastapi/starlette not installed")

    from hermes_cli.web_server import _SESSION_HEADER_NAME, _SESSION_TOKEN, app

    client = TestClient(app)
    client.headers[_SESSION_HEADER_NAME] = _SESSION_TOKEN
    return {"client": client, "homes": {"default": default_home, "worker": worker_home}, "folder": tmp_path}


def _list_sessions_counter(monkeypatch):
    from persistence.sqlite.conversation.sessions import SQLiteSessionRepository

    calls = {"n": 0}
    real = SQLiteSessionRepository.list_sessions

    def wrapped(self, *args, **kwargs):
        calls["n"] += 1
        return real(self, *args, **kwargs)

    monkeypatch.setattr(SQLiteSessionRepository, "list_sessions", wrapped)
    return calls


def _home_count(payload):
    homes = [project for project in payload["projects"] if project.get("isNoProject")]
    return homes[0]["sessionCount"] if homes else 0


def test_repeated_tree_reads_skip_list_sessions_until_a_database_changes(tree_client, monkeypatch):
    client = tree_client["client"]
    homes = tree_client["homes"]
    calls = _list_sessions_counter(monkeypatch)
    _seed_session(homes["default"], "chat-1", source="cli")

    first = client.get("/api/profiles/projects/tree").json()
    after_first = calls["n"]
    assert after_first >= 1
    assert _home_count(first) == 1

    first["projects"][0]["sessionCount"] = 999
    second = client.get("/api/profiles/projects/tree").json()
    assert calls["n"] == after_first
    assert _home_count(second) == 1

    _seed_session(homes["default"], "chat-2", source="cli")
    third = client.get("/api/profiles/projects/tree").json()
    assert calls["n"] > after_first
    assert _home_count(third) == 2

    after_state = calls["n"]
    folder = tree_client["folder"] / "repo"
    folder.mkdir()
    _seed_project(homes["default"], "Added", folder)
    fourth = client.get("/api/profiles/projects/tree").json()
    assert calls["n"] > after_state
    assert "Added" in {project["label"] for project in fourth["projects"]}


def test_profile_and_preview_limit_do_not_share_a_cache_entry(tree_client, monkeypatch):
    client = tree_client["client"]
    homes = tree_client["homes"]
    calls = _list_sessions_counter(monkeypatch)
    _seed_session(homes["default"], "default-chat", source="cli")
    _seed_session(homes["worker"], "worker-chat", source="cli")

    client.get("/api/profiles/projects/tree", params={"preview_limit": 3}).json()
    after_default = calls["n"]
    client.get("/api/profiles/projects/tree", params={"preview_limit": 3}).json()
    assert calls["n"] == after_default

    client.get("/api/profiles/projects/tree", params={"preview_limit": 1}).json()
    assert calls["n"] > after_default
    after_limit = calls["n"]
    client.get("/api/profiles/projects/tree", params={"preview_limit": 1}).json()
    assert calls["n"] == after_limit

    worker = client.get("/api/profiles/projects/tree", params={"profile": "worker"}).json()
    assert calls["n"] > after_limit
    labels = {session["id"] for project in worker["projects"] for session in project.get("previewSessions") or []}
    assert labels == {"worker-chat"}
    after_worker = calls["n"]
    client.get("/api/profiles/projects/tree", params={"profile": "worker"}).json()
    assert calls["n"] == after_worker


def _session_ids(payload):
    found = set()
    for project in payload["projects"]:
        for session in project.get("previewSessions") or []:
            found.add(session["id"])
        for repo in project.get("repos") or []:
            for group in repo.get("groups") or []:
                for session in group.get("sessions") or []:
                    found.add(session["id"])
    return found


def test_mid_scan_write_is_not_served_as_the_next_cached_tree(tree_client, monkeypatch):
    from hermes_cli.web_routers import profiles as profiles_routes

    client = tree_client["client"]
    homes = tree_client["homes"]
    calls = _list_sessions_counter(monkeypatch)
    _seed_session(homes["default"], "chat-1", source="cli")
    injected = {"done": False}
    real_build = profiles_routes._build_profiles_projects_tree

    def build_then_write(*args, **kwargs):
        body = real_build(*args, **kwargs)
        if not injected["done"]:
            injected["done"] = True
            _seed_session(homes["default"], "late-chat", source="cli")
        return body

    monkeypatch.setattr(profiles_routes, "_build_profiles_projects_tree", build_then_write)
    first = client.get("/api/profiles/projects/tree").json()
    assert "late-chat" not in _session_ids(first)
    after_first = calls["n"]
    second = client.get("/api/profiles/projects/tree").json()
    assert "late-chat" in _session_ids(second)
    assert calls["n"] > after_first


def test_tree_cache_expires_when_the_fingerprint_is_unchanged(tree_client, monkeypatch):
    from hermes_cli.web_routers import profiles as profiles_routes

    client = tree_client["client"]
    homes = tree_client["homes"]
    calls = _list_sessions_counter(monkeypatch)
    _seed_session(homes["default"], "chat-1", source="cli")
    clock = {"now": 1_000.0}
    monkeypatch.setattr(profiles_routes.time, "monotonic", lambda: clock["now"])
    client.get("/api/profiles/projects/tree").json()
    after_first = calls["n"]
    client.get("/api/profiles/projects/tree").json()
    assert calls["n"] == after_first
    clock["now"] += 61
    client.get("/api/profiles/projects/tree").json()
    assert calls["n"] > after_first
