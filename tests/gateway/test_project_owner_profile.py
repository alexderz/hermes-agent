"""Project-owner slash commands in a secondary profile while process default differs."""
from __future__ import annotations

import asyncio
import json
import sqlite3
import types
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

import pytest

from gateway.owner_identity import host_owner_subject


def _base_config() -> dict:
    return {
        "model": {"provider": "custom", "default": "probe-model", "base_url": "http://127.0.0.1:9/v1"},
        "auxiliary": {"title_generation": {"enabled": False}},
        "platform_toolsets": {"cli": []},
        "gateway": {"multiplex_profiles": True},
    }


class _ProfileEnv:
    def __init__(self, profile_home: Path):
        from gateway.config import GatewayConfig
        from gateway.session import SessionStore
        from gateway.session_authority import SessionAuthority
        from persistence_assembly import open_persistence, profile_scope

        self.home = profile_home
        self.home.mkdir(parents=True, exist_ok=True)
        (self.home / "config.yaml").write_text(json.dumps(_base_config()), encoding="utf-8")
        from hermes_constants import reset_hermes_home_override, set_hermes_home_override
        token = set_hermes_home_override(self.home)
        try:
            self.store = SessionStore(self.home / "sessions", GatewayConfig())
            self.db = self.store.persistence
        finally:
            reset_hermes_home_override(token)
        runner = SimpleNamespace(
            session_store=self.store, _session_db=self.db, adapters={}, _draining=False,
            _evict_cached_agent=lambda route: None, _cached_agent_for=lambda route: None,
            _handle_message=None, _peek_session_state=lambda key: None,
            config=GatewayConfig(),
        )
        runner._adapters_for_profile = lambda profile: runner.adapters
        runner._adapter_for_source = lambda source: runner.adapters.get(source.platform)
        runner._resident_agent_for = lambda *a, **k: None
        runner._session_key_for_source = lambda source: self.store._generate_session_key(source)
        runner._session_env_scope = lambda context: nullcontext()

        async def _run_in_executor_with_context(fn, *args):
            return await asyncio.to_thread(fn, *args)
        runner._run_in_executor_with_context = _run_in_executor_with_context
        from gateway.run import GatewayRunner
        runner._hm_run_plugin_handler = types.MethodType(GatewayRunner._hm_run_plugin_handler, runner)
        runner._hm_dispatch_plugin_command = types.MethodType(GatewayRunner._hm_dispatch_plugin_command, runner)
        self.runner = runner
        self._open = open_persistence(profile_scope(home=self.home))
        self.authority = SessionAuthority(
            runner, profile_id=str(self.home), instance_id="owner",
            persistence=self._open, epoch=self.db.runtime.begin_epoch(instance_id="owner"),
        )
        runner.session_authority = self.authority
        self.host_owner = host_owner_subject()
        self.caps = frozenset({
            "session:create", "session:read", "session:submit", "session:control",
            "session:approve", "session:respond", "session:operator",
        })

    def close(self) -> None:
        self.store.close_all_db_handles()
        self._open.close()

    def actor(self):
        from gateway.session_contract import SessionActor
        return SessionActor(self.host_owner, str(self.home), self.caps, "transport-operator")

    def create_local(self, request_id: str, *, project_id: str | None = None, cwd: Path):
        from gateway.session_local import create_local_session
        params = {
            "request_id": request_id, "source": "gui", "cwd": str(cwd),
            "toolsets": [], "model": "probe-model",
        }
        if project_id is not None:
            params["project_id"] = project_id
        return create_local_session(self.authority, self.actor(), params)

    def raw_update(self, sql: str, params: tuple) -> None:
        holder = self.authority.persistence.sessions._store.holder()
        holder._execute_write(lambda conn: conn.execute(sql, params))


@pytest.fixture
def profile_world(tmp_path, monkeypatch):
    default_home = tmp_path / "host"
    work_home = default_home / "profiles" / "work"
    user_home = tmp_path / "user-home"
    work_dir = tmp_path / "work-dir"
    for path in (default_home, work_home, user_home, work_dir):
        path.mkdir(parents=True, exist_ok=True)
    (default_home / "config.yaml").write_text(json.dumps(_base_config()), encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(default_home))
    monkeypatch.setenv("HOME", str(user_home))
    from gateway import run
    monkeypatch.setattr(run, "_hermes_home", default_home)
    default_env = _ProfileEnv(default_home)
    work_env = _ProfileEnv(work_home)
    try:
        yield SimpleNamespace(
            tmp=tmp_path, root=default_home, work_home=work_home,
            default=default_env, work=work_env, work_dir=work_dir,
            host_owner=host_owner_subject(),
        )
    finally:
        from gateway.session_context import reset_session_vars
        reset_session_vars()
        default_env.close()
        work_env.close()


async def _slash(env: _ProfileEnv, sid: str, arg: str) -> str:
    from gateway.session_commands import execute_command
    from gateway.session_contract import SessionRef
    ref = SessionRef(env.authority.profile_id, sid)
    connection = SimpleNamespace(authority=env.authority, actor=env.actor(), subscriptions=set())
    command = "/project-owner" + (f" {arg}" if arg else "")
    result = await execute_command(connection, ref, {"command": command})
    assert result["type"] == "exec", result
    return str(result["output"] or "")


def _owner_rows(home: Path) -> list[tuple]:
    from hermes_cli import projects_db as pdb
    path = pdb.projects_db_path(home)
    if not path.exists():
        return []
    conn = sqlite3.connect(path)
    try:
        return [
            tuple(row) for row in conn.execute(
                "SELECT profile, project_id, session_id, designated_by "
                "FROM project_owner_sessions ORDER BY profile, project_id"
            ).fetchall()
        ]
    finally:
        conn.close()


def _create_project(profile: str, home: Path, name: str, slug: str, agents: list[str], folder: Path) -> str:
    from hermes_cli import projects_db as pdb
    with pdb.connect_closing(pdb.projects_db_path(home), profile=profile) as conn:
        return pdb.create_project(
            conn, name=name, slug=slug, folders=[str(folder)], agents=agents, profile=profile,
        )


def _assert_scope_restored(root: Path) -> None:
    import os
    from hermes_cli import projects_db as pdb
    from hermes_constants import get_hermes_home
    assert Path(os.environ["HERMES_HOME"]).resolve() == root.resolve()
    assert Path(get_hermes_home()).resolve() == root.resolve()
    assert pdb.current_profile() == "default"


@pytest.mark.asyncio
async def test_secondary_profile_work_only_project_set_show_clear(profile_world):
    world = profile_world
    pid = _create_project(
        "work", world.work_home, "Work Only", "work-only", ["work"], world.work_dir,
    )
    sess = world.work.create_local("work-only-session", project_id=pid, cwd=world.work_dir).session_id

    assert await _slash(world.work, sess, "show") == "No project-owner session is designated for Work Only."
    _assert_scope_restored(world.root)
    out = await _slash(world.work, sess, "set")
    assert out == "This session is now the designated project-owner session for Work Only."
    _assert_scope_restored(world.root)
    assert _owner_rows(world.work_home) == [("work", pid, sess, world.host_owner)]
    assert await _slash(world.work, sess, "show") == (
        "This session is the designated project-owner session for Work Only."
    )
    assert await _slash(world.work, sess, "clear") == "Cleared the project-owner designation for Work Only."
    _assert_scope_restored(world.root)
    assert _owner_rows(world.work_home) == []


@pytest.mark.asyncio
async def test_secondary_profile_shared_project_independent_owner_rows(profile_world):
    world = profile_world
    shared = _create_project(
        "default", world.root, "Shared Proj", "shared-proj", ["default", "work"], world.work_dir,
    )
    work_sess = world.work.create_local("work-shared", project_id=shared, cwd=world.work_dir).session_id
    default_sess = world.default.create_local("default-shared", project_id=shared, cwd=world.work_dir).session_id

    assert await _slash(world.work, work_sess, "show") == "No project-owner session is designated for Shared Proj."
    assert await _slash(world.default, default_sess, "show") == "No project-owner session is designated for Shared Proj."

    # Work profile set must write profile='work', not default; same shared id/slug.
    assert await _slash(world.work, work_sess, "set") == (
        "This session is now the designated project-owner session for Shared Proj."
    )
    _assert_scope_restored(world.root)
    assert _owner_rows(world.work_home) == [("work", shared, work_sess, world.host_owner)]
    assert await _slash(world.default, default_sess, "show") == (
        "No project-owner session is designated for Shared Proj."
    )

    # Default profile independently designates its own session; work row unchanged.
    assert await _slash(world.default, default_sess, "set") == (
        "This session is now the designated project-owner session for Shared Proj."
    )
    assert _owner_rows(world.work_home) == [
        ("default", shared, default_sess, world.host_owner),
        ("work", shared, work_sess, world.host_owner),
    ]
    assert await _slash(world.work, work_sess, "show") == (
        "This session is the designated project-owner session for Shared Proj."
    )
    assert await _slash(world.default, default_sess, "show") == (
        "This session is the designated project-owner session for Shared Proj."
    )

    # Work clear removes only the work row; default owner remains unchanged.
    assert await _slash(world.work, work_sess, "clear") == (
        "Cleared the project-owner designation for Shared Proj."
    )
    _assert_scope_restored(world.root)
    assert _owner_rows(world.work_home) == [("default", shared, default_sess, world.host_owner)]
    assert await _slash(world.default, default_sess, "show") == (
        "This session is the designated project-owner session for Shared Proj."
    )


@pytest.mark.asyncio
async def test_secondary_profile_readonly_show_clear_set_refusal_creates_no_projects_db(profile_world):
    world = profile_world
    from hermes_cli import projects_db as pdb

    sess = world.work.create_local("work-missing-project", cwd=world.work_dir).session_id
    world.work.raw_update("UPDATE sessions SET project_id=? WHERE id=?", ("p_missing", sess))
    db_path = pdb.projects_db_path(world.work_home)
    assert not db_path.exists()

    assert await _slash(world.work, sess, "show") == (
        "No project-owner session is designated for this project."
    )
    assert not db_path.exists()
    assert await _slash(world.work, sess, "set") == (
        "Refused: unknown or archived project for this profile."
    )
    assert not db_path.exists()
    assert await _slash(world.work, sess, "clear") == (
        "Refused: no project-owner session is designated for this session."
    )
    assert not db_path.exists()
    _assert_scope_restored(world.root)


@pytest.mark.asyncio
async def test_owner_command_blocking_io_runs_off_event_loop(profile_world, monkeypatch):
    import threading

    world = profile_world
    pid = _create_project(
        "work", world.work_home, "Work Loop", "work-loop", ["work"], world.work_dir,
    )
    sess = world.work.create_local("work-loop-session", project_id=pid, cwd=world.work_dir).session_id
    from hermes_cli import projects_db as pdb

    original = pdb.set_project_owner_session
    main_thread = threading.current_thread()
    entered = threading.Event()
    release = threading.Event()
    watcher_started = asyncio.Event()
    progress = asyncio.Event()
    state = {
        "entered": False,
        "released_while_waiting": False,
        "off_event_loop_thread": False,
        "worker_profile": "",
        "worker_home_ok": False,
    }

    def gated_set(*args, **kwargs):
        from hermes_constants import get_hermes_home
        state["entered"] = True
        state["off_event_loop_thread"] = threading.current_thread() is not main_thread
        state["worker_profile"] = pdb.current_profile()
        state["worker_home_ok"] = Path(get_hermes_home()).resolve() == world.work_home.resolve()
        entered.set()
        state["released_while_waiting"] = release.wait(timeout=3.0)
        if not state["released_while_waiting"]:
            raise AssertionError(
                "event loop blocked: watcher could not release owner-command I/O gate"
            )
        return original(*args, **kwargs)

    monkeypatch.setattr(pdb, "set_project_owner_session", gated_set)

    async def watcher():
        watcher_started.set()
        await asyncio.to_thread(entered.wait, 5.0)
        release.set()
        progress.set()

    watch_task = asyncio.create_task(watcher())
    await watcher_started.wait()
    try:
        out = await _slash(world.work, sess, "set")
    finally:
        release.set()
        await watch_task
    assert out == "This session is now the designated project-owner session for Work Loop."
    assert state == {
        "entered": True,
        "released_while_waiting": True,
        "off_event_loop_thread": True,
        "worker_profile": "work",
        "worker_home_ok": True,
    }
    assert progress.is_set()
    _assert_scope_restored(world.root)
    assert _owner_rows(world.work_home) == [("work", pid, sess, world.host_owner)]
