"""Tests for Hermes-to-T3 project/session sync, URL helpers, and the sync store."""

from __future__ import annotations

import argparse
import importlib.util
import io
import json
import os
import sqlite3
import stat
import sys
import time
from pathlib import Path
from typing import Any

import pytest

_PLUGIN_DIR = str(Path(__file__).resolve().parents[1])
if _PLUGIN_DIR not in sys.path:
    sys.path.insert(0, _PLUGIN_DIR)

import config as t3_config
import history_seed
import project_sync
import rpc_client
import workspace_sync

from config import (
    T3ClientTokenStore,
    T3ConfigError,
    T3ProviderConfig,
    T3TokenRecord,
    T3TokenStoreError,
    T3TokenStorePermissionError,
    build_t3_project_url,
    build_t3_thread_url,
)
from history_seed import HANDOFF_CAVEAT, build_t3_handoff_context, build_t3_initial_message
from rpc_client import T3RpcCallError, T3RpcError, T3RpcClient
from workspace_sync import (
    SyncedSessionsStore,
    T3ProjectNotFoundError,
    T3SessionNotFoundError,
    T3SyncError,
    list_project_sessions,
    list_t3_hosts,
    load_hermes_session,
    open_session_in_t3,
    select_idle_model_selection,
    select_t3_host,
    sync_all_projects_to_t3,
    sync_project_to_t3,
)


# ── Fixtures / db helpers ───────────────────────────────────────────────────


def _write_projects_db(home: Path, projects: list[dict[str, Any]]) -> Path:
    home.mkdir(parents=True, exist_ok=True)
    db_path = home / "projects.db"
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE projects (
            id TEXT PRIMARY KEY,
            slug TEXT NOT NULL,
            name TEXT NOT NULL,
            description TEXT NOT NULL DEFAULT '',
            icon TEXT NOT NULL DEFAULT '',
            color TEXT NOT NULL DEFAULT '',
            primary_path TEXT,
            created_at TEXT,
            archived INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE project_folders (
            project_id TEXT NOT NULL,
            path TEXT NOT NULL,
            label TEXT,
            is_primary INTEGER NOT NULL DEFAULT 0
        );
        """
    )
    for project in projects:
        conn.execute(
            "INSERT INTO projects (id, slug, name, description, primary_path, archived) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (
                project["id"],
                project["slug"],
                project["name"],
                project.get("description", ""),
                project.get("primary_path"),
                project.get("archived", 0),
            ),
        )
        for folder in project.get("folders", []):
            conn.execute(
                "INSERT INTO project_folders (project_id, path, label, is_primary) VALUES (?, ?, ?, ?)",
                (
                    project["id"],
                    folder["path"],
                    folder.get("label"),
                    1 if folder.get("is_primary") else 0,
                ),
            )
    conn.commit()
    conn.close()
    return db_path


def _write_state_db(home: Path, sessions: list[dict[str, Any]], messages: list[dict[str, Any]]) -> Path:
    home.mkdir(parents=True, exist_ok=True)
    db_path = home / "state.db"
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE sessions (
            id TEXT PRIMARY KEY,
            source TEXT,
            title TEXT,
            cwd TEXT,
            project_id TEXT,
            archived INTEGER DEFAULT 0,
            hidden INTEGER DEFAULT 0,
            parent_session_id TEXT,
            started_at REAL,
            last_activity_at REAL
        );
        CREATE TABLE messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id TEXT NOT NULL,
            role TEXT NOT NULL,
            content TEXT,
            tool_calls TEXT,
            tool_name TEXT,
            active INTEGER DEFAULT 1
        );
        """
    )
    for session in sessions:
        conn.execute(
            "INSERT INTO sessions (id, source, title, cwd, project_id, archived, hidden, "
            "parent_session_id, started_at, last_activity_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                session["id"],
                session.get("source", "cli"),
                session.get("title", ""),
                session.get("cwd", ""),
                session.get("project_id"),
                session.get("archived", 0),
                session.get("hidden", 0),
                session.get("parent_session_id"),
                session.get("started_at", 100.0),
                session.get("last_activity_at", 100.0),
            ),
        )
    for message in messages:
        conn.execute(
            "INSERT INTO messages (session_id, role, content, tool_calls, tool_name, active) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (
                message["session_id"],
                message["role"],
                message.get("content", ""),
                message.get("tool_calls"),
                message.get("tool_name"),
                message.get("active", 1),
            ),
        )
    conn.commit()
    conn.close()
    return db_path


def _seed_token(home: Path, host: str, cfg: T3ProviderConfig, env_id: str = "env-local") -> None:
    store = T3ClientTokenStore(hermes_home=home)
    url = cfg.url_for_host(host)
    assert url is not None
    store.save(
        host,
        T3TokenRecord(
            access_token=f"tok-secret-{host}",
            expires_at=time.time() + 3600,
            environment_id=env_id,
            base_url=url,
        ),
    )


def _cfg(**overrides: Any) -> T3ProviderConfig:
    raw: dict[str, Any] = {
        "primary_url": "http://127.0.0.1:3773",
        "web_url": "https://t3.example.com",
    }
    raw.update(overrides)
    return T3ProviderConfig.from_dict(raw)


# ── Config URL helpers ──────────────────────────────────────────────────────


def test_web_url_config_validation_and_lookup(tmp_path: Path) -> None:
    cfg = T3ProviderConfig.from_dict(
        {
            "primary_url": "http://127.0.0.1:3773",
            "web_url": "https://t3.example.com/",
            "hosts": {
                "peer-a": {
                    "url": "https://peer-a.example.com",
                    "web_url": "https://peer-a-web.example.com/app/",
                },
                "peer-b": "https://peer-b.example.com",
            },
        }
    )
    assert cfg.web_url == "https://t3.example.com"
    assert cfg.hosts["peer-a"].web_url == "https://peer-a-web.example.com/app"
    assert cfg.hosts["peer-b"].web_url is None
    assert cfg.web_url_for_host("local") == "https://t3.example.com"
    assert cfg.web_url_for_host("peer-a") == "https://peer-a-web.example.com/app"
    assert cfg.web_url_for_host("peer-b") == "https://peer-b.example.com"
    assert cfg.web_url_for_host("unknown") is None
    assert cfg.has_explicit_web_url("local") is True
    assert cfg.has_explicit_web_url("peer-a") is True
    assert cfg.has_explicit_web_url("peer-b") is False
    assert T3ProviderConfig().web_url is None
    # Fallback from HTTP endpoint when no web_url is configured.
    fallback = T3ProviderConfig.from_dict({"primary_url": "http://127.0.0.1:3773"})
    assert fallback.web_url_for_host("local") == "http://127.0.0.1:3773"


@pytest.mark.parametrize(
    "bad_url",
    [
        "ftp://t3.example.com",
        "https://user:pass@t3.example.com",
        "https://t3.example.com/#frag",
        "https://t3.example.com/?q=1",
        "https://t3.example.com:bad",
        "not-a-url",
        "",
        "http:///missing-host",
    ],
)
def test_web_url_rejects_invalid_values(bad_url: str) -> None:
    with pytest.raises(T3ConfigError):
        T3ProviderConfig.from_dict({"web_url": bad_url})
    with pytest.raises(T3ConfigError):
        T3ProviderConfig.from_dict({"hosts": {"peer-a": {"url": "https://p.example.com", "web_url": bad_url}}})


def test_thread_and_project_url_helpers_direct_and_peer_linked() -> None:
    direct = build_t3_thread_url("https://t3.example.com/", "env-a", "thr-1")
    assert direct == "https://t3.example.com/env-a/thr-1"
    encoded = build_t3_thread_url("https://t3.example.com", "env a", "thr/1?x")
    assert encoded == "https://t3.example.com/env%20a/thr%2F1%3Fx"
    linked = build_t3_thread_url(
        "https://peer.example.com",
        "env-target",
        "thr-9",
        primary_environment_id="env-primary",
        primary_web_url="https://t3.example.com/",
    )
    assert linked == "https://t3.example.com/linked/env-primary/env-target/thr-9"
    same = build_t3_thread_url(
        "https://t3.example.com",
        "env-primary",
        "thr-9",
        primary_environment_id="env-primary",
        primary_web_url="https://t3.example.com",
    )
    assert same == "https://t3.example.com/env-primary/thr-9"

    project_direct = build_t3_project_url("https://t3.example.com", "env-a", "proj 1")
    assert project_direct == "https://t3.example.com/projects"
    project_linked = build_t3_project_url(
        "https://peer.example.com",
        "env-target",
        "proj-1",
        primary_environment_id="env-primary",
        primary_web_url="https://t3.example.com/",
    )
    assert project_linked == "https://t3.example.com/projects"
    project_same_env = build_t3_project_url(
        "https://peer.example.com",
        "env-primary",
        "proj-1",
        primary_environment_id="env-primary",
        primary_web_url="https://t3.example.com",
    )
    assert project_same_env == "https://peer.example.com/projects"
    with pytest.raises(T3ConfigError):
        build_t3_project_url("https://user:pw@t3.example.com", "env", "proj")
    with pytest.raises(T3ConfigError):
        build_t3_project_url("ftp://t3.example.com", "env", "proj")
    with pytest.raises(T3ConfigError):
        build_t3_project_url("https://t3.example.com", "", "proj")
    with pytest.raises(T3ConfigError):
        build_t3_project_url("https://t3.example.com", "env", "")
    with pytest.raises(T3ConfigError):
        build_t3_project_url(
            "https://peer.example.com",
            "env-target",
            "proj",
            primary_environment_id="env-primary",
            primary_web_url="https://user:pw@t3.example.com",
        )
    with pytest.raises(T3ConfigError):
        build_t3_project_url(
            "https://peer.example.com",
            "env-target",
            "proj",
            primary_environment_id="env-primary",
            primary_web_url="https://t3.example.com/#frag",
        )
    with pytest.raises(T3ConfigError):
        build_t3_thread_url("https://user:pw@t3.example.com", "env", "thr")
    with pytest.raises(T3ConfigError):
        build_t3_thread_url("https://t3.example.com", "", "thr")


def test_plugin_yaml_declares_web_url_config_key() -> None:
    text = (Path(_PLUGIN_DIR) / "plugin.yaml").read_text(encoding="utf-8")
    assert "t3_provider.web_url" in text


# ── History handoff ─────────────────────────────────────────────────────────


def test_handoff_context_redacts_metadata_and_includes_caveat() -> None:
    secret = "token=super-secret-value"
    result = build_t3_handoff_context(
        [
            {"role": "system", "content": "hidden system"},
            {"role": "user", "content": f"earlier {secret}"},
            {"role": "assistant", "content": "reply", "tool_calls": [{"function": {"name": "read_file"}}]},
            {"role": "tool", "content": "tool output " + ("x" * 500)},
        ],
        session_id="sess-1",
        title=f"Fix {secret}",
        cwd="/workspace/project-a",
        project_name="Project A",
        project_folders=("/workspace/project-a", "/workspace/project-b"),
    )
    assert result is not None
    assert HANDOFF_CAVEAT in result
    assert "Hermes-specific tools, memory, intercom, and session state do not carry over to T3." in result
    assert "hidden system" not in result
    assert "super-secret-value" not in result
    assert "<redacted>" in result
    assert "Session title:" in result
    assert "Hermes session: sess-1" in result
    assert "Project: Project A" in result
    assert "Working directory: /workspace/project-a" in result
    assert "[ASSISTANT called tools: read_file]" in result
    assert "<prior_hermes_session_history>" in result
    assert "[CURRENT USER MESSAGE]" not in result


def test_handoff_context_none_without_renderable_turns_and_truncates() -> None:
    assert build_t3_handoff_context(None) is None
    assert build_t3_handoff_context([]) is None
    assert build_t3_handoff_context([{"role": "system", "content": "only system"}]) is None
    long = build_t3_handoff_context(
        [{"role": "user", "content": "A" * 100}, {"role": "assistant", "content": "B" * 100}],
        max_seed_chars=40,
    )
    assert long is not None
    assert "[… earlier turns omitted …]" in long
    assert "B" * 40 in long
    # Initial-message builder stays untouched.
    assert build_t3_initial_message("hello", None) == "hello"


# ── SyncedSessionsStore ─────────────────────────────────────────────────────


def test_synced_sessions_store_permissions_and_roundtrip(tmp_path: Path) -> None:
    store = SyncedSessionsStore(hermes_home=tmp_path)
    assert store.path == tmp_path / "plugin-data" / "t3-provider" / "synced_sessions.json"
    old_umask = os.umask(0o000)
    try:
        record = store.put(
            "local",
            "sess-1",
            project_id="proj-1",
            thread_id="thr-1",
            environment_id="env-local",
            cwd="/workspace/project-a",
            updated_at="2026-01-01T00:00:00+00:00",
        )
    finally:
        os.umask(old_umask)
    assert record["thread_id"] == "thr-1"
    assert stat.S_IMODE(os.lstat(store.path.parent).st_mode) == 0o700
    assert stat.S_IMODE(os.lstat(store.path).st_mode) == 0o600
    loaded = store.get("local", "sess-1")
    assert loaded is not None
    assert loaded["host"] == "local"
    assert loaded["hermes_session_id"] == "sess-1"
    assert loaded["project_id"] == "proj-1"
    assert loaded["environment_id"] == "env-local"
    assert loaded["cwd"] == "/workspace/project-a"
    assert loaded["updated_at"] == "2026-01-01T00:00:00+00:00"
    assert len(store.all()) == 1
    assert store.get("other", "sess-1") is None
    assert store.delete("local", "sess-1") is True
    assert store.delete("local", "sess-1") is False
    assert store.all() == []


def test_synced_sessions_store_refuses_symlinks_and_wide_permissions(tmp_path: Path) -> None:
    store = SyncedSessionsStore(hermes_home=tmp_path)
    store.put(
        "local",
        "sess-1",
        project_id="proj-1",
        thread_id="thr-1",
        environment_id="env-local",
        cwd="/workspace/project-a",
    )
    os.chmod(store.path, 0o644)
    with pytest.raises(T3TokenStorePermissionError):
        store.get("local", "sess-1")
    os.chmod(store.path, 0o600)
    os.chmod(store.directory, 0o755)
    try:
        with pytest.raises(T3TokenStorePermissionError):
            store.get("local", "sess-1")
    finally:
        os.chmod(store.directory, 0o700)

    real = tmp_path / "real-sessions.json"
    real.write_text("{}", encoding="utf-8")
    os.chmod(real, 0o600)
    os.chmod(store.directory, 0o700)
    store.path.unlink()
    store.path.symlink_to(real)
    with pytest.raises(T3TokenStorePermissionError):
        store.get("local", "sess-1")
    with pytest.raises(T3TokenStorePermissionError):
        store.put(
            "local",
            "sess-2",
            project_id="proj-1",
            thread_id="thr-2",
            environment_id="env-local",
            cwd="/workspace/project-a",
        )
    store.path.unlink()

    symlink_dir = tmp_path / "symlink-home"
    symlink_dir.mkdir()
    (symlink_dir / "plugin-data").mkdir()
    target = tmp_path / "real-dir"
    target.mkdir()
    (symlink_dir / "plugin-data" / "t3-provider").symlink_to(target, target_is_directory=True)
    with pytest.raises(T3TokenStorePermissionError):
        SyncedSessionsStore(hermes_home=symlink_dir).put(
            "local",
            "sess-3",
            project_id="proj-1",
            thread_id="thr-3",
            environment_id="env-local",
            cwd="/workspace/project-a",
        )


# ── Read-only project and session readers ───────────────────────────────────


def test_project_and_session_readers_are_read_only(tmp_path: Path) -> None:
    home = tmp_path / "home"
    _write_projects_db(
        home,
        [
            {
                "id": "proj-1",
                "slug": "project-a",
                "name": "Project A",
                "primary_path": "/workspace/project-a",
                "folders": [
                    {"path": "/workspace/project-a", "label": "Main", "is_primary": True},
                    {"path": "/workspace/project-b", "label": "Sibling"},
                ],
            },
            {"id": "proj-2", "slug": "archived", "name": "Old", "archived": 1},
        ],
    )
    _write_state_db(
        home,
        [
            {"id": "s1", "source": "cli", "title": "Active", "cwd": "/workspace/project-a", "project_id": "proj-1", "last_activity_at": 20.0},
            {"id": "s2", "source": "cli", "title": "Cwd match", "cwd": "/workspace/project-b/sub", "project_id": None, "last_activity_at": 30.0},
            {"id": "s3", "source": "cli", "title": "Archived", "cwd": "/workspace/project-a", "project_id": "proj-1", "archived": 1},
            {"id": "s4", "source": "cli", "title": "Hidden", "cwd": "/workspace/project-a", "project_id": "proj-1", "hidden": 1},
            {"id": "s5", "source": "cron", "title": "Cron", "cwd": "/workspace/project-a", "project_id": "proj-1"},
            {"id": "s6", "source": "subagent:worker", "title": "Sub", "cwd": "/workspace/project-a", "project_id": "proj-1"},
            {"id": "s7", "source": "cli", "title": "Other project", "cwd": "/workspace/other", "project_id": "proj-other"},
        ],
        [
            {"session_id": "s1", "role": "user", "content": "hello"},
            {"session_id": "s1", "role": "assistant", "content": "world", "tool_calls": '[{"name": "read_file"}]'},
            {"session_id": "s1", "role": "user", "content": "inactive", "active": 0},
        ],
    )
    before_home = sorted(p.name for p in home.iterdir())

    projects = project_sync.list_hermes_projects(home)
    assert [p["id"] for p in projects] == ["proj-1"]
    assert projects[0]["name"] == "Project A"
    assert projects[0]["primary_path"] == "/workspace/project-a"
    assert [f["path"] for f in projects[0]["folders"]] == ["/workspace/project-a", "/workspace/project-b"]
    assert project_sync.find_hermes_project("proj-1", home)["slug"] == "project-a"
    assert project_sync.find_hermes_project("project-a", home)["id"] == "proj-1"
    assert project_sync.find_hermes_project("PROJECT-A", home)["id"] == "proj-1"
    assert project_sync.find_hermes_project("missing", home) is None

    session = load_hermes_session("s1", home)
    assert session is not None
    assert session["title"] == "Active"
    assert [m["content"] for m in session["messages"]] == ["hello", "world"]
    assert session["messages"][1]["tool_calls"] == [{"name": "read_file"}]
    assert load_hermes_session("missing", home) is None

    listed = list_project_sessions("proj-1", ["/workspace/project-a", "/workspace/project-b"], home)
    assert [s["id"] for s in listed] == ["s2", "s1"]
    assert sorted(p.name for p in home.iterdir()) == before_home
    assert not (home / "state.db-wal").exists()
    assert not (home / "projects.db-wal").exists()


# ── RPC client additions ────────────────────────────────────────────────────


class _RequestRecorder(T3RpcClient):
    def __init__(self) -> None:
        super().__init__("http://127.0.0.1:3773", "tok", use_ws_ticket=False)
        self.requests: list[tuple[str, dict[str, Any]]] = []
        self.response: Any = None
        self.error: Exception | None = None

    async def request(
        self,
        method: str,
        payload: dict[str, Any] | None = None,
        *,
        timeout: float | None = None,
        allow_reconnect: bool = True,
    ) -> Any:
        del timeout, allow_reconnect
        body = dict(payload or {})
        self.requests.append((method, body))
        if self.error is not None:
            raise self.error
        return self.response


@pytest.mark.asyncio
async def test_create_idle_thread_payload_has_no_initial_message() -> None:
    client = _RequestRecorder()
    result = await client.create_idle_thread(
        project_id="proj-1",
        title="Session",
        model_selection={"instanceId": "codex", "model": "gpt-5"},
        thread_id="thr-1",
        worktree_path="/workspace/project-a/sub",
    )
    assert result["threadId"] == "thr-1"
    method, body = client.requests[0]
    assert method == "orchestration.dispatchCommand"
    assert body["type"] == "thread.create"
    assert body["threadId"] == "thr-1"
    assert body["createdBy"] == "user"
    assert body["creationSource"] == "web"
    assert body["projectId"] == "proj-1"
    assert body["title"] == "Session"
    assert body["modelSelection"] == {"instanceId": "codex", "model": "gpt-5"}
    assert body["runtimeMode"] == "full-access"
    assert body["interactionMode"] == "default"
    assert body["branch"] is None
    assert body["worktreePath"] == "/workspace/project-a/sub"
    assert "initialMessage" not in body
    assert "hermes-managed" not in json.dumps(body)
    import uuid

    uuid.UUID(body["commandId"])
    with pytest.raises(ValueError):
        await client.create_idle_thread(project_id="proj-1", title="t", model_selection={"instanceId": "", "model": "m"})


@pytest.mark.asyncio
async def test_thread_exists_and_active_handles_alive_deleted_archived_missing() -> None:
    client = _RequestRecorder()
    client.response = {"thread": {"id": "t1", "deletedAt": None, "archivedAt": None}}
    assert (await client.thread_exists_and_active("t1"))["id"] == "t1"
    client.response = {"thread": {"id": "t1", "deletedAt": "2026-01-01", "archivedAt": None}}
    assert await client.thread_exists_and_active("t1") is None
    client.response = {"thread": {"id": "t1", "deletedAt": None, "archivedAt": "2026-01-01"}}
    assert await client.thread_exists_and_active("t1") is None
    client.error = T3RpcCallError(
        "orchestration.getThreadProjection",
        "missing",
        error_tag="ProjectionStoreThreadNotFoundError",
    )
    assert await client.thread_exists_and_active("missing") is None
    client.error = T3RpcCallError("orchestration.getThreadProjection", "boom", error_tag="OtherError")
    with pytest.raises(T3RpcCallError):
        await client.thread_exists_and_active("t1")
    assert await client.thread_exists_and_active("") is None


class _DetailClient(T3RpcClient):
    """In-memory project store for ensure_project_detailed tests."""

    def __init__(self, projects: list[dict[str, Any]] | None = None) -> None:
        super().__init__("http://127.0.0.1:3773", "tok", use_ws_ticket=False)
        self.projects = [dict(p) for p in (projects or [])]
        self.creates: list[dict[str, Any]] = []
        self.updates: list[dict[str, Any]] = []
        self.unreadable_roots: set[str] = set()
        self.reject_paths: set[str] = set()
        self.fail_batch = False

    async def projects_list(self, *, timeout: float | None = None) -> list[dict[str, Any]]:
        del timeout
        return [dict(p) for p in self.projects]

    async def request(
        self,
        method: str,
        payload: dict[str, Any] | None = None,
        *,
        timeout: float | None = None,
        allow_reconnect: bool = True,
    ) -> Any:
        del timeout, allow_reconnect
        body = dict(payload or {})
        kind = body.get("type")
        if kind == "project.create":
            self.creates.append(body)
            root = body["workspaceRoot"]
            folders = body.get("trackedFolders") or []
            if root in self.unreadable_roots:
                raise T3RpcCallError(method, "root unreadable", error_tag="ProjectInvalidError")
            if any(f.get("path") in self.reject_paths for f in folders):
                raise T3RpcCallError(method, "folder invalid", error_tag="ProjectInvalidError")
            project = {
                "id": body["projectId"],
                "workspaceRoot": root,
                "title": body["title"],
                "trackedFolders": list(folders),
                "archivedAt": None,
                "deletedAt": None,
            }
            self.projects.append(project)
            return {"projectId": body["projectId"]}
        if kind == "project.update":
            self.updates.append(body)
            folders = [f for f in (body.get("trackFolders") or []) if isinstance(f, dict)]
            if self.fail_batch and len(folders) > 1:
                raise T3RpcCallError(method, "batch invalid", error_tag="ProjectInvalidError")
            for folder in folders:
                if folder.get("path") in self.reject_paths:
                    raise T3RpcCallError(method, "folder invalid", error_tag="ProjectInvalidError")
            for project in self.projects:
                if project["id"] != body["projectId"]:
                    continue
                if "title" in body:
                    project["title"] = body["title"]
                tracked = list(project.get("trackedFolders") or [])
                known = {f.get("path") for f in tracked}
                for folder in folders:
                    if folder.get("path") not in known:
                        tracked.append(dict(folder))
                project["trackedFolders"] = tracked
            return {"ok": True}
        raise AssertionError(method)


@pytest.mark.asyncio
async def test_ensure_project_detailed_promotes_unreadable_root_and_reports_skips() -> None:
    client = _DetailClient()
    client.unreadable_roots.add("/workspace/missing")
    result = await client.ensure_project_detailed(
        "/workspace/missing",
        title="Project A",
        tracked_folders=[{"path": "/workspace/folder-b", "name": "Folder B"}],
    )
    assert result["created"] is True
    assert result["workspace_root"] == "/workspace/folder-b"
    assert result["title"] == "Project A"
    assert result["skipped_folders"] == [
        {"path": "/workspace/missing", "reason": "ProjectInvalidError"}
    ]
    assert result["project_id"].startswith("proj-hermes-")

    failing = _DetailClient()
    failing.unreadable_roots.update({"/workspace/missing", "/workspace/folder-b"})
    with pytest.raises(T3RpcError) as exc_info:
        await failing.ensure_project_detailed(
            "/workspace/missing",
            tracked_folders=[{"path": "/workspace/folder-b", "name": "Folder B"}],
        )
    assert "/workspace/missing" in str(exc_info.value)
    assert "/workspace/folder-b" in str(exc_info.value)


@pytest.mark.asyncio
async def test_ensure_project_detailed_tracks_folders_additively_and_reports_skips() -> None:
    client = _DetailClient(
        [
            {
                "id": "t3-project",
                "workspaceRoot": "/workspace/project-a",
                "title": "Old Title",
                "trackedFolders": [
                    {"path": "/workspace/manual", "name": "Manual"},
                    {"path": "/workspace/discovered", "name": "Discovered", "discovered": True},
                ],
                "archivedAt": None,
                "deletedAt": None,
            }
        ]
    )
    client.reject_paths.add("/workspace/bad")
    folders = [
        {"path": "/workspace/manual", "name": "Manual"},
        {"path": "/workspace/discovered", "name": "Discovered"},
        {"path": "/workspace/good", "name": "Good"},
        {"path": "/workspace/bad", "name": "Bad"},
    ]
    first = await client.ensure_project_detailed(
        "/workspace/project-a",
        title="New Title",
        tracked_folders=folders,
    )
    assert first["created"] is False
    assert first["project_id"] == "t3-project"
    assert first["title"] == "New Title"
    assert first["tracked_folders_added"] == ["/workspace/good"]
    assert first["skipped_folders"] == [{"path": "/workspace/bad", "reason": "ProjectInvalidError"}]
    # Existing manual folders were not clobbered.
    tracked_paths = [f["path"] for f in client.projects[0]["trackedFolders"]]
    assert "/workspace/manual" in tracked_paths
    assert "/workspace/discovered" in tracked_paths
    assert next(u for u in client.updates if "title" in u)["title"] == "New Title"

    updates_before = len(client.updates)
    second = await client.ensure_project_detailed(
        "/workspace/project-a",
        title="New Title",
        tracked_folders=folders,
    )
    assert second["tracked_folders_added"] == []
    assert second["skipped_folders"] == [{"path": "/workspace/bad", "reason": "ProjectInvalidError"}]
    # Idempotent: only the rejected folder is retried, title is not re-sent.
    assert len(client.updates) == updates_before + 1
    assert client.updates[-1].get("trackFolders") == [{"path": "/workspace/bad", "name": "Bad"}]


@pytest.mark.asyncio
async def test_ensure_project_detailed_retries_create_without_rejected_folders() -> None:
    client = _DetailClient()
    client.reject_paths.add("/workspace/bad")
    result = await client.ensure_project_detailed(
        "/workspace/project-a",
        title="Project A",
        tracked_folders=[
            {"path": "/workspace/good", "name": "Good"},
            {"path": "/workspace/bad", "name": "Bad"},
        ],
    )
    assert result["created"] is True
    assert len(client.creates) == 2
    assert "trackedFolders" not in client.creates[1]
    assert result["tracked_folders_added"] == ["/workspace/good"]
    assert result["skipped_folders"] == [{"path": "/workspace/bad", "reason": "ProjectInvalidError"}]


# ── Model selection ─────────────────────────────────────────────────────────


def test_select_idle_model_selection_precedence() -> None:
    project = {"defaultModelSelection": {"instanceId": "proj-inst", "model": "proj-model"}}
    settings = {"defaultModelSelection": {"instanceId": "settings-inst", "model": "settings-model"}}
    server = {
        "providers": [
            {"instanceId": "hermes-only-hermes", "enabled": True, "models": ["m1"]},
            {"instanceId": "disabled", "enabled": False, "models": ["m2"]},
            {"instanceId": "codex", "enabled": True, "models": [{"slug": "gpt-5"}]},
        ]
    }
    assert select_idle_model_selection(project, settings, server) == {
        "instanceId": "proj-inst",
        "model": "proj-model",
    }
    assert select_idle_model_selection(None, settings, server) == {
        "instanceId": "settings-inst",
        "model": "settings-model",
    }
    assert select_idle_model_selection(None, None, server) == {
        "instanceId": "codex",
        "model": "gpt-5",
    }
    only_hermes = {"providers": [{"instanceId": "codex-hermes", "enabled": True, "models": ["m"]}]}
    assert select_idle_model_selection(None, None, only_hermes) == {
        "instanceId": "codex-hermes",
        "model": "m",
    }
    assert select_idle_model_selection(None, None, {"providers": []}) == {
        "instanceId": "codex",
        "model": "default",
    }


# ── Host selection ──────────────────────────────────────────────────────────


class _Backend:
    """Shared in-memory T3 backend for workspace sync tests."""

    def __init__(self) -> None:
        self.server_config: dict[str, Any] = {
            "homeDirectory": "/home/example",
            "environment": {"environmentId": "env-local", "label": "local"},
            "providers": [],
        }
        self.settings: dict[str, Any] = {"defaultModelSelection": None}
        self.projects: list[dict[str, Any]] = []
        self.threads: dict[str, dict[str, Any]] = {}
        self.ensure_result: dict[str, Any] | None = None
        self.ensure_fail: Exception | None = None
        self.ensure_calls: list[dict[str, Any]] = []
        self.create_calls: list[dict[str, Any]] = []
        self.dispatch_calls: list[dict[str, Any]] = []
        self.thread_checks: list[str] = []
        self.reject_worktree_once = False
        self.alive_threads: set[str] = set()
        self.counter = 0

    def next_thread_id(self) -> str:
        self.counter += 1
        return f"thr-test-{self.counter}"


class _FakeClient:
    def __init__(self, backend: _Backend, url: str = "http://127.0.0.1:3773") -> None:
        self.backend = backend
        self.base_url = url
        self.connected = False
        self.closed = False

    async def connect(self) -> None:
        self.connected = True

    async def close(self) -> None:
        self.closed = True

    async def server_get_config(self) -> dict[str, Any]:
        return dict(self.backend.server_config)

    async def server_get_settings(self) -> dict[str, Any]:
        return dict(self.backend.settings)

    async def projects_list(self, *, timeout: float | None = None) -> list[dict[str, Any]]:
        del timeout
        return [dict(p) for p in self.backend.projects]

    async def ensure_project_detailed(self, workspace_root: str, **kwargs: Any) -> dict[str, Any]:
        self.backend.ensure_calls.append({"workspace_root": workspace_root, **kwargs})
        if self.backend.ensure_fail is not None:
            raise self.backend.ensure_fail
        if self.backend.ensure_result is not None:
            result = dict(self.backend.ensure_result)
            result.setdefault("workspace_root", workspace_root)
            return result
        result = {
            "project_id": "t3-proj-1",
            "created": True,
            "workspace_root": workspace_root,
            "tracked_folders_added": [f["path"] for f in kwargs.get("tracked_folders") or []],
            "skipped_folders": [],
            "title": kwargs.get("title") or Path(workspace_root).name,
        }
        self.backend.ensure_result = result
        return result

    async def create_idle_thread(self, **kwargs: Any) -> dict[str, Any]:
        self.backend.create_calls.append(dict(kwargs))
        if self.backend.reject_worktree_once and kwargs.get("worktree_path"):
            self.backend.reject_worktree_once = False
            raise T3RpcCallError(
                "orchestration.dispatchCommand",
                "worktree invalid",
                error_tag="ProjectInvalidError",
            )
        thread_id = self.backend.next_thread_id()
        self.backend.alive_threads.add(thread_id)
        self.backend.dispatch_calls.append({"type": "thread.create", "threadId": thread_id, **kwargs})
        return {"threadId": thread_id}

    async def thread_exists_and_active(self, thread_id: str, *, timeout: float | None = None) -> dict[str, Any] | None:
        del timeout
        self.backend.thread_checks.append(thread_id)
        if thread_id in self.backend.alive_threads:
            return {"id": thread_id, "deletedAt": None, "archivedAt": None}
        return None


def _factory_for(backend: _Backend) -> Any:
    def factory(url: str, **kwargs: Any) -> _FakeClient:
        del kwargs
        return _FakeClient(backend, url)

    return factory


def _factory_by_url(backends: dict[str, _Backend]) -> Any:
    def factory(url: str, **kwargs: Any) -> _FakeClient:
        del kwargs
        return _FakeClient(backends[url], url)

    return factory


@pytest.mark.asyncio
async def test_select_t3_host_explicit_and_local_home_preference(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _cfg(
        hosts={
            "sibling": {"url": "http://127.0.0.1:3775", "local": True},
            "peer": "https://peer.example.com",
        }
    )
    home = tmp_path / "home"
    _seed_token(home, "local", cfg, "env-local")
    _seed_token(home, "sibling", cfg, "env-sibling")
    local_backend = _Backend()
    sibling_backend = _Backend()
    factory = _factory_by_url({"http://127.0.0.1:3773": local_backend, "http://127.0.0.1:3775": sibling_backend})

    assert await select_t3_host(cfg, host="peer", hermes_home=home, client_factory=factory) == "peer"
    with pytest.raises(T3SyncError):
        await select_t3_host(cfg, host="unknown", hermes_home=home, client_factory=factory)

    private_dir = tmp_path / "private"
    private_dir.mkdir(mode=0o700)
    os.chmod(private_dir, 0o700)
    target = private_dir / "project-a"
    target.mkdir()
    monkeypatch.setattr(workspace_sync, "_user_home", lambda: tmp_path)
    local_backend.server_config["homeDirectory"] = "/somewhere/else"
    sibling_backend.server_config["homeDirectory"] = str(tmp_path)
    chosen = await select_t3_host(
        cfg,
        paths=[str(target)],
        hermes_home=home,
        client_factory=factory,
    )
    assert chosen == "sibling"

    # Matching local host wins ties.
    local_backend.server_config["homeDirectory"] = str(tmp_path)
    chosen_local = await select_t3_host(
        cfg,
        paths=[str(target)],
        hermes_home=home,
        client_factory=factory,
    )
    assert chosen_local == "local"


@pytest.mark.asyncio
async def test_select_t3_host_prefers_primary_and_folder_access(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _cfg(hosts={"sibling": {"url": "http://127.0.0.1:3775", "local": True}})
    home = tmp_path / "home"
    _seed_token(home, "local", cfg, "env-local")
    _seed_token(home, "sibling", cfg, "env-sibling")
    local_backend = _Backend()
    sibling_backend = _Backend()
    factory = _factory_by_url({"http://127.0.0.1:3773": local_backend, "http://127.0.0.1:3775": sibling_backend})
    monkeypatch.setattr(workspace_sync, "_path_requires_user_home", lambda _path: False)
    monkeypatch.setattr(
        workspace_sync,
        "_host_can_access",
        lambda info, path, _home: info["alias"] == "sibling" or path.endswith("primary"),
    )
    chosen = await select_t3_host(
        cfg,
        paths=["/workspace/primary", "/workspace/second", "/workspace/third"],
        hermes_home=home,
        client_factory=factory,
    )
    assert chosen == "sibling"

    # With no reachable paired local host, selection fails clearly.
    empty_home = tmp_path / "empty-home"
    with pytest.raises(T3SyncError, match="No reachable"):
        await select_t3_host(cfg, hermes_home=empty_home, client_factory=factory)


def _setup_workspace(home: Path) -> None:
    _write_projects_db(
        home,
        [
            {
                "id": "proj-1",
                "slug": "project-a",
                "name": "Project A",
                "primary_path": "/workspace/project-a",
                "folders": [
                    {"path": "/workspace/project-a", "label": "Main", "is_primary": True},
                    {"path": "/workspace/project-b", "label": "Sibling"},
                ],
            },
            {
                "id": "proj-2",
                "slug": "project-two",
                "name": "Project Two",
                "primary_path": "/workspace/project-two",
                "folders": [{"path": "/workspace/project-two", "is_primary": True}],
            },
        ],
    )
    _write_state_db(
        home,
        [
            {"id": "sess-1", "source": "cli", "title": "Fix tests", "cwd": "/workspace/project-a/sub", "project_id": "proj-1", "last_activity_at": 20.0},
            {"id": "sess-2", "source": "cli", "title": "Other", "cwd": "/workspace/unowned/work", "project_id": None, "last_activity_at": 10.0},
        ],
        [
            {"session_id": "sess-1", "role": "user", "content": "please use token=super-secret-value"},
            {"session_id": "sess-1", "role": "assistant", "content": "done"},
            {"session_id": "sess-2", "role": "user", "content": "unowned session"},
        ],
    )


@pytest.mark.asyncio
async def test_sync_project_dry_run_and_real_sync_with_sessions(tmp_path: Path) -> None:
    home = tmp_path / "home"
    _setup_workspace(home)
    cfg = _cfg()
    _seed_token(home, "local", cfg, "env-local")
    backend = _Backend()
    factory = _factory_for(backend)

    def exploding_factory(url: str, **kwargs: Any) -> Any:
        raise AssertionError("dry run must not connect")

    dry = await sync_project_to_t3(
        "project-a",
        with_sessions=True,
        dry_run=True,
        config=cfg,
        hermes_home=home,
        client_factory=exploding_factory,
    )
    assert dry["dry_run"] is True
    assert dry["host"] == "local"
    assert dry["workspace_root"] == "/workspace/project-a"
    assert dry["slug"] == "project-a"
    assert [s["session_id"] for s in dry["sessions"]] == ["sess-1"]
    assert backend.ensure_calls == []

    result = await sync_project_to_t3(
        "project-a",
        with_sessions=True,
        config=cfg,
        hermes_home=home,
        client_factory=factory,
    )
    assert result["ok"] is True
    assert result["host"] == "local"
    assert result["project_id"] == "t3-proj-1"
    assert result["created"] is True
    assert result["url"] == "https://t3.example.com/projects"
    ensure_call = backend.ensure_calls[0]
    assert ensure_call["workspace_root"] == "/workspace/project-a"
    assert ensure_call["title"] == "Project A"
    assert [f["path"] for f in ensure_call["tracked_folders"]] == ["/workspace/project-b"]
    assert len(result["sessions"]) == 1
    assert result["sessions"][0]["session_id"] == "sess-1"
    assert result["sessions"][0]["thread_id"] == "thr-test-1"
    assert result["sessions"][0]["url"] == "https://t3.example.com/env-local/thr-test-1"
    assert backend.dispatch_calls[0]["project_id"] == "t3-proj-1"
    store = SyncedSessionsStore(hermes_home=home)
    assert store.get("local", "sess-1")["thread_id"] == "thr-test-1"

    with pytest.raises(T3ProjectNotFoundError):
        await sync_project_to_t3("missing", config=cfg, hermes_home=home, client_factory=factory)


@pytest.mark.asyncio
async def test_sync_all_projects_collects_results(tmp_path: Path) -> None:
    home = tmp_path / "home"
    _setup_workspace(home)
    cfg = _cfg()
    _seed_token(home, "local", cfg, "env-local")
    backend = _Backend()
    result = await sync_all_projects_to_t3(
        config=cfg,
        hermes_home=home,
        client_factory=_factory_for(backend),
    )
    assert result["ok"] is True
    assert result["total"] == 2
    assert result["synced"] == 2
    assert result["failed"] == 0
    assert {p["slug"] for p in result["projects"]} == {"project-a", "project-two"}


@pytest.mark.asyncio
async def test_open_session_creates_reuses_recreates_and_forces_new(tmp_path: Path) -> None:
    home = tmp_path / "home"
    _setup_workspace(home)
    cfg = _cfg()
    _seed_token(home, "local", cfg, "env-local")
    backend = _Backend()
    factory = _factory_for(backend)

    first = await open_session_in_t3(
        "sess-1",
        seed_history=True,
        config=cfg,
        hermes_home=home,
        client_factory=factory,
    )
    assert first["ok"] is True
    assert first["created"] is True
    assert first["reused"] is False
    assert first["thread_id"] == "thr-test-1"
    assert first["url"] == "https://t3.example.com/env-local/thr-test-1"
    assert first["project_id"] == "t3-proj-1"
    assert first["title"] == "Fix tests"
    assert backend.create_calls[0]["worktree_path"] == "/workspace/project-a/sub"
    assert "initialMessage" not in json.dumps(backend.dispatch_calls[0])
    assert "hermes-managed" not in json.dumps(backend.dispatch_calls[0])
    assert first["handoff_prompt"] is not None
    assert HANDOFF_CAVEAT in first["handoff_prompt"]
    assert "super-secret-value" not in first["handoff_prompt"]
    assert "<redacted>" in first["handoff_prompt"]
    # Only thread.create was dispatched; no message/turn was started.
    assert [c["type"] for c in backend.dispatch_calls] == ["thread.create"]
    store = SyncedSessionsStore(hermes_home=home)
    assert store.get("local", "sess-1")["thread_id"] == "thr-test-1"

    second = await open_session_in_t3("sess-1", config=cfg, hermes_home=home, client_factory=factory)
    assert second["reused"] is True
    assert second["thread_id"] == "thr-test-1"
    assert len(backend.create_calls) == 1

    # Deleted thread is replaced by a fresh idle thread.
    backend.alive_threads.discard("thr-test-1")
    third = await open_session_in_t3("sess-1", config=cfg, hermes_home=home, client_factory=factory)
    assert third["created"] is True
    assert third["thread_id"] == "thr-test-2"
    assert store.get("local", "sess-1")["thread_id"] == "thr-test-2"

    # force_new recreates even when the stored thread is alive.
    fourth = await open_session_in_t3(
        "sess-1", force_new=True, config=cfg, hermes_home=home, client_factory=factory
    )
    assert fourth["created"] is True
    assert fourth["thread_id"] == "thr-test-3"
    assert store.get("local", "sess-1")["thread_id"] == "thr-test-3"


@pytest.mark.asyncio
async def test_open_session_worktree_fallback_and_unowned_cwd_project(tmp_path: Path) -> None:
    home = tmp_path / "home"
    _setup_workspace(home)
    cfg = _cfg()
    _seed_token(home, "local", cfg, "env-local")
    backend = _Backend()
    backend.reject_worktree_once = True
    factory = _factory_for(backend)
    result = await open_session_in_t3("sess-1", config=cfg, hermes_home=home, client_factory=factory)
    assert result["created"] is True
    assert len(backend.create_calls) == 2
    assert backend.create_calls[0]["worktree_path"] == "/workspace/project-a/sub"
    assert backend.create_calls[1]["worktree_path"] is None

    fallback = await open_session_in_t3("sess-2", config=cfg, hermes_home=home, client_factory=factory)
    assert fallback["ok"] is True
    assert fallback["hermes_project_id"] is None
    last_ensure = backend.ensure_calls[-1]
    assert last_ensure["workspace_root"] == "/workspace/unowned/work"
    assert last_ensure["title"] == "work"
    assert last_ensure["title"].casefold() != "no project"

    with pytest.raises(T3SessionNotFoundError):
        await open_session_in_t3("missing", config=cfg, hermes_home=home, client_factory=factory)


@pytest.mark.asyncio
async def test_open_session_peer_linked_url(tmp_path: Path) -> None:
    home = tmp_path / "home"
    _setup_workspace(home)
    cfg = _cfg(
        primary_url="http://127.0.0.1:3773",
        web_url="https://t3.example.com",
        hosts={
            "peer-a": {
                "url": "https://peer-a.example.com",
                "environment_id": "env-peer",
            }
        },
    )
    _seed_token(home, "local", cfg, "env-primary")
    _seed_token(home, "peer-a", cfg, "env-peer")
    backend = _Backend()
    backend.server_config["environment"] = {"environmentId": "env-peer", "label": "peer"}
    factory = _factory_for(backend)
    result = await open_session_in_t3(
        "sess-1",
        host="peer-a",
        config=cfg,
        hermes_home=home,
        client_factory=factory,
    )
    assert result["url"] == "https://t3.example.com/linked/env-primary/env-peer/thr-test-1"
    assert result["project_id"] == "t3-proj-1"
    assert result["host"] == "peer-a"


@pytest.mark.asyncio
async def test_list_t3_hosts_never_leaks_tokens_or_userinfo(tmp_path: Path) -> None:
    home = tmp_path / "home"
    cfg = _cfg(hosts={"peer-a": {"url": "https://peer-a.example.com", "web_url": "https://peer-web.example.com"}})
    _seed_token(home, "local", cfg, "env-local")
    backend = _Backend()
    hosts = await list_t3_hosts(config=cfg, hermes_home=home, client_factory=_factory_for(backend))
    by_alias = {h["alias"]: h for h in hosts}
    assert by_alias["local"]["paired"] is True
    assert by_alias["local"]["reachable"] is True
    assert by_alias["local"]["web_url"] == "https://t3.example.com"
    assert by_alias["peer-a"]["paired"] is False
    assert by_alias["peer-a"]["reachable"] is False
    assert by_alias["peer-a"]["web_url"] == "https://peer-web.example.com"
    dumped = json.dumps(hosts)
    assert "tok-secret" not in dumped
    assert "@" not in dumped


# ── CLI subcommands ─────────────────────────────────────────────────────────


def _load_cli_module() -> Any:
    spec = importlib.util.spec_from_file_location(
        "t3_provider_cli_sync_test", Path(_PLUGIN_DIR) / "cli.py"
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["t3_provider_cli_sync_test"] = mod
    spec.loader.exec_module(mod)
    return mod


def test_cli_sync_project_and_open_session_json(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any) -> None:
    cli = _load_cli_module()
    calls: list[dict[str, Any]] = []

    async def fake_sync(selector: str, **kwargs: Any) -> dict[str, Any]:
        calls.append({"fn": "sync", "selector": selector, **kwargs})
        return {
            "ok": True,
            "host": "local",
            "slug": selector,
            "project_id": "t3-proj-1",
            "created": True,
            "workspace_root": "/workspace/project-a",
            "tracked_folders_added": ["/workspace/project-b"],
            "skipped_folders": [],
            "url": "https://t3.example.com/env-local/projects/t3-proj-1",
            "sessions": [],
        }

    async def fake_sync_all(**kwargs: Any) -> dict[str, Any]:
        calls.append({"fn": "all", **kwargs})
        return {
            "ok": True,
            "dry_run": False,
            "host": kwargs.get("host"),
            "total": 1,
            "synced": 1,
            "failed": 0,
            "projects": [
                {
                    "ok": True,
                    "host": "local",
                    "slug": "project-a",
                    "project_id": "t3-proj-1",
                    "created": False,
                    "tracked_folders_added": [],
                    "skipped_folders": [],
                }
            ],
        }

    async def fake_open(session_id: str, **kwargs: Any) -> dict[str, Any]:
        calls.append({"fn": "open", "session_id": session_id, **kwargs})
        return {
            "ok": True,
            "host": "local",
            "session_id": session_id,
            "thread_id": "thr-1",
            "reused": False,
            "url": "https://t3.example.com/env-local/thr-1",
            "handoff_prompt": "prompt text",
        }

    monkeypatch.setattr(cli, "load_config", lambda: {"t3_provider": {}})
    monkeypatch.setattr(cli, "get_hermes_home", lambda: tmp_path)
    monkeypatch.setattr(cli, "sync_project_to_t3", fake_sync)
    monkeypatch.setattr(cli, "sync_all_projects_to_t3", fake_sync_all)
    monkeypatch.setattr(cli, "open_session_in_t3", fake_open)

    root = argparse.ArgumentParser(prog="hermes")
    sub = root.add_subparsers(dest="command")
    t3_parser = sub.add_parser("t3")
    cli.setup_t3_parser(t3_parser)

    args = root.parse_args(
        ["t3", "sync-project", "project-a", "--host", "local", "--with-sessions", "--json"]
    )
    assert cli.handle_t3_command(args) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["project_id"] == "t3-proj-1"
    assert calls[0]["selector"] == "project-a"
    assert calls[0]["host"] == "local"
    assert calls[0]["with_sessions"] is True

    args_all = root.parse_args(["t3", "sync-project", "--all", "--dry-run", "--json"])
    assert cli.handle_t3_command(args_all) == 0
    all_payload = json.loads(capsys.readouterr().out)
    assert all_payload["synced"] == 1
    assert calls[1]["fn"] == "all" and calls[1]["dry_run"] is True

    args_open = root.parse_args(
        ["t3", "open-session", "sess-1", "--host", "local", "--new", "--seed-history", "--json"]
    )
    assert cli.handle_t3_command(args_open) == 0
    open_payload = json.loads(capsys.readouterr().out)
    assert open_payload["thread_id"] == "thr-1"
    assert calls[2]["fn"] == "open"
    assert calls[2]["session_id"] == "sess-1"
    assert calls[2]["force_new"] is True
    assert calls[2]["seed_history"] is True

    human = root.parse_args(["t3", "open-session", "sess-1"])
    assert cli.handle_t3_command(human) == 0
    out = capsys.readouterr().out
    assert "thr-1" in out
    assert "handoff" not in out or "Handoff" in out

    bad = root.parse_args(["t3", "sync-project"])
    assert cli.handle_t3_command(bad) == 1
    both = root.parse_args(["t3", "sync-project", "project-a", "--all"])
    assert cli.handle_t3_command(both) == 1
