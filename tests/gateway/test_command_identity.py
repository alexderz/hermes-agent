"""Real gateway command-path tests for the generic trusted command identity seam.

Synthetic profile/home + SQLite fixtures only; no live files, credentials or providers.
"""
from __future__ import annotations

import asyncio
import json
import types
from contextlib import nullcontext
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from gateway.owner_identity import host_owner_subject


@pytest.fixture(autouse=True)
def _reap():
    yield


def _base_config() -> dict:
    return {
        "model": {"provider": "custom", "default": "probe-model", "base_url": "http://127.0.0.1:9/v1"},
        "auxiliary": {"title_generation": {"enabled": False}},
        "platform_toolsets": {"cli": []},
        "gateway": {"multiplex_profiles": False},
    }


class GrantWorld:
    def __init__(self, tmp_path: Path, monkeypatch):
        from gateway.config import GatewayConfig
        from gateway.session import SessionStore
        from gateway.session_authority import SessionAuthority
        from persistence_assembly import open_persistence, profile_scope

        self.tmp = tmp_path
        self.home = tmp_path / "home"
        self.user_home = tmp_path / "user-home"
        self.home.mkdir(parents=True, exist_ok=True)
        self.user_home.mkdir(parents=True, exist_ok=True)
        (self.home / "config.yaml").write_text(json.dumps(_base_config()), encoding="utf-8")
        monkeypatch.setenv("HERMES_HOME", str(self.home))
        monkeypatch.setenv("HOME", str(self.user_home))
        for marker in ("HERMES_TURN_LINEAGE", "HERMES_DELEGATED_CHILD_CONTEXT", "HERMES_KANBAN_TASK"):
            monkeypatch.delenv(marker, raising=False)
        from gateway import run
        monkeypatch.setattr(run, "_hermes_home", self.home)
        self.store = SessionStore(self.home / "sessions", GatewayConfig())
        db = self.store.persistence
        self.db = db
        runner = SimpleNamespace(
            session_store=self.store, _session_db=db, adapters={}, _draining=False,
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
            persistence=self._open, epoch=db.runtime.begin_epoch(instance_id="owner"),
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

    def actor(self, subject: str | None = None, *, operator: bool = True):
        from gateway.session_contract import SessionActor
        caps = self.caps if operator else self.caps - {"session:operator"}
        return SessionActor(subject or self.host_owner, str(self.home), caps, "transport-operator" if operator else "transport-unverified")

    def connection(self, actor=None):
        return SimpleNamespace(authority=self.authority, actor=actor or self.actor(), subscriptions=set())

    def create_project(self, name: str, *, slug: str, agents: list[str] | None = None,
                       folders: list[str] | None = None) -> str:
        from hermes_cli.projects_db import connect_closing, create_project
        with connect_closing(profile="default") as conn:
            return create_project(conn, name=name, slug=slug, agents=agents or ["default"],
                                  folders=folders, profile="default")

    def create_local(self, actor, request_id: str, *, project_id: str | None = None, source: str = "gui",
                     cwd: str | None = None, title: str | None = None):
        from gateway.session_local import create_local_session
        params = {
            "request_id": request_id, "source": source, "cwd": str(cwd or self.tmp),
            "toolsets": [], "model": "probe-model",
        }
        if project_id is not None:
            params["project_id"] = project_id
        session = create_local_session(self.authority, actor, params)
        if title is not None:
            self.raw_update("UPDATE sessions SET title=? WHERE id=?", (title, session.session_id))
        return session

    def row(self, sid: str):
        return self.authority.persistence.sessions.get(sid)

    def raw_update(self, sql: str, params: tuple):
        holder = self.authority.persistence.sessions._store.holder()
        return holder._execute_write(lambda conn: conn.execute(sql, params))

    def set_project_membership_raw(self, sid: str, value) -> None:
        self.raw_update("UPDATE sessions SET project_id=? WHERE id=?", (value, sid))

    def register_identity_command(self, monkeypatch, sessions=None):
        from hermes_cli.plugin_sdk.sessions import HostSessions
        from hermes_cli import plugins as plugins_mod
        host_sessions = sessions or HostSessions(SimpleNamespace(plugin_id="grant-host-test"), lambda: self.home)

        def handler(raw_args, **kwargs):
            parts = raw_args.split()
            target_session = None
            target_project = None
            if parts and parts[0] == "session" and len(parts) >= 2:
                target_session = parts[1]
            elif parts and parts[0] == "project" and len(parts) >= 2:
                target_project = parts[1]
            return json.dumps(host_sessions.command_identity(
                target_session_id=target_session, target_project_id=target_project,
            ))

        monkeypatch.setattr(plugins_mod, "registered_plugin_command",
                            lambda name: "identity-probe" if name == "identity-probe" else None)
        monkeypatch.setattr(plugins_mod, "get_plugin_command_handler",
                            lambda name: handler if name == "identity-probe" else None)
        return handler, host_sessions

    async def slash(self, sid: str, arg: str, *, actor=None, hermes_launched: bool = False) -> str:
        from gateway.session_commands import execute_command
        from gateway.session_contract import SessionRef
        ref = SessionRef(self.authority.profile_id, sid)
        connection = self.connection(actor)
        if hermes_launched:
            connection.hermes_launched = True
        command = "/project-owner" + (f" {arg}" if arg else "")
        result = await execute_command(connection, ref, {"command": command})
        assert result["type"] == "exec", result
        return str(result["output"] or "")

    async def command(self, sid: str, arg: str, *, actor=None, hermes_launched: bool = False) -> dict:
        from gateway.session_commands import execute_command
        from gateway.session_contract import SessionRef
        ref = SessionRef(self.authority.profile_id, sid)
        connection = self.connection(actor)
        if hermes_launched:
            connection.hermes_launched = True
        result = await execute_command(connection, ref, {"command": f"/identity-probe {arg}"})
        assert result["type"] == "exec", result
        return json.loads(result["output"])

    def archive_project(self, project_id: str) -> None:
        from hermes_cli import projects_db as pdb
        with pdb.connect_closing(profile="default") as conn:
            pdb.archive_project(conn, project_id)


@pytest.fixture
def world(tmp_path, monkeypatch):
    w = GrantWorld(tmp_path, monkeypatch)
    try:
        yield w
    finally:
        w.close()


@pytest.mark.asyncio
async def test_real_local_owner_command_session_only_no_project(world, monkeypatch):
    world.register_identity_command(monkeypatch)
    session = world.create_local(world.actor(), "owner-no-project")
    sid = session.session_id
    ident = await world.command(sid, f"session {sid}")
    assert ident["schema"] == 1
    assert ident["verified"] is True and ident["reason"] == "ok"
    assert ident["profile"] == {"verified": True, "name": "default"}
    assert ident["operator"]["verified"] is True and ident["operator"]["host_owner"] is True
    assert ident["operator"]["direct_local"] is True
    assert ident["operator"]["principal"] == world.host_owner
    assert ident["source"]["local"] is True and ident["source"]["active"] is True
    assert ident["session"]["session_id"] == sid
    assert ident["session"]["member"] is True and ident["session"]["active"] is True
    assert ident["session"]["owned"] is True
    assert ident["session"]["project"] == {"state": "auto", "project_id": None, "project_active": False}
    assert ident["project_owner"]["supported"] is True
    assert ident["project_owner"]["verified"] is False
    assert ident["target"]["kind"] == "session"
    assert ident["target"]["authorized"] is True and ident["target"]["reason"] == "ok"
    assert ident["mutation_allowed"] is True
    assert "project_id" in ident["session"]["project"] and ident["session"]["project"]["project_id"] is None


@pytest.mark.asyncio
async def test_real_local_owner_command_named_session_target(world, monkeypatch):
    world.register_identity_command(monkeypatch)
    first = world.create_local(world.actor(), "owner-first")
    second = world.create_local(world.actor(), "owner-second")
    ident = await world.command(first.session_id, f"session {second.session_id}")
    assert ident["target"]["kind"] == "session"
    assert ident["target"]["session_id"] == second.session_id
    assert ident["target"]["authorized"] is True
    assert ident["target"]["session"]["session_id"] == second.session_id
    assert ident["target"]["session"]["member"] is True
    assert ident["target"]["session"]["owned"] is True
    assert ident["mutation_allowed"] is True


@pytest.mark.asyncio
async def test_foreign_actor_is_not_operator(world, monkeypatch):
    world.register_identity_command(monkeypatch)
    foreign = world.actor("other-user")
    session = world.create_local(foreign, "foreign-session")
    ident = await world.command(session.session_id, f"session {session.session_id}", actor=foreign)
    assert ident["operator"]["host_owner"] is False
    assert ident["operator"]["verified"] is False
    assert ident["verified"] is False
    assert ident["reason"] == "not_host_owner"
    assert ident["mutation_allowed"] is False
    assert ident["target"]["authorized"] is False


@pytest.mark.asyncio
async def test_foreign_actor_cannot_use_owner_session(world, monkeypatch):
    world.register_identity_command(monkeypatch)
    session = world.create_local(world.actor(), "owner-session")
    from gateway.session_commands import execute_command
    from gateway.session_contract import SessionRef
    from persistence.core.errors import AuthorityRefusal
    with pytest.raises(AuthorityRefusal):
        await execute_command(
            world.connection(world.actor("other-user", operator=False)),
            SessionRef(world.authority.profile_id, session.session_id),
            {"command": "/identity-probe session x"},
        )


@pytest.mark.asyncio
async def test_profile_mismatch_denied(world, tmp_path, monkeypatch):
    from hermes_cli.plugin_sdk.sessions import HostSessions
    wrong_home = tmp_path / "other-home"
    wrong_home.mkdir()
    from persistence_assembly import open_persistence, profile_scope
    with open_persistence(profile_scope(home=wrong_home)) as wrong_store:
        wrong_store.ready()
    wrong_sessions = HostSessions(SimpleNamespace(plugin_id="grant-host-test"), lambda: wrong_home)
    world.register_identity_command(monkeypatch, sessions=wrong_sessions)
    session = world.create_local(world.actor(), "owner-profile-check")
    ident = await world.command(session.session_id, f"session {session.session_id}")
    assert ident["profile"]["verified"] is False
    assert ident["reason"] == "profile_mismatch"
    assert ident["verified"] is False
    assert ident["mutation_allowed"] is False
    assert ident["target"]["authorized"] is False


@pytest.mark.asyncio
async def test_project_membership_states_and_foreign_project(world, monkeypatch):
    world.register_identity_command(monkeypatch)
    p1 = world.create_project("Alpha", slug="alpha", folders=[str(world.tmp)])
    p2 = world.create_project("Beta", slug="beta")
    assigned = world.create_local(world.actor(), "assigned-session", project_id=p1)
    ident = await world.command(assigned.session_id, f"project {p1}")
    assert ident["session"]["project"] == {"state": "assigned", "project_id": p1, "project_active": True}
    assert ident["project_owner"] == {
        "supported": True, "verified": False, "session_id": None,
        "designated_by": None, "designated_at": None,
        "missing": "durable_project_owner_session_designation",
    }
    assert ident["target"]["kind"] == "project"
    assert ident["target"]["authorized"] is False
    assert ident["target"]["reason"] in {"designation_unavailable", "not_project_owner"}
    assert ident["mutation_allowed"] is False

    foreign = await world.command(assigned.session_id, f"project {p2}")
    assert foreign["target"]["authorized"] is False
    assert foreign["target"]["reason"] == "project_membership_mismatch"

    auto = world.create_local(world.actor(), "auto-session", title="Alpha project looking title",
                              cwd=str(world.tmp))
    auto_ident = await world.command(auto.session_id, f"project {p1}")
    assert auto_ident["session"]["project"]["state"] == "auto"
    assert auto_ident["session"]["project"]["project_id"] is None
    assert auto_ident["target"]["reason"] == "project_membership_auto"
    assert auto_ident["target"]["authorized"] is False
    auto_own = await world.command(auto.session_id, f"session {auto.session_id}")
    assert auto_own["target"]["authorized"] is True and auto_own["mutation_allowed"] is True
    assert auto_own["session"]["project"]["project_id"] is None

    detached = world.create_local(world.actor(), "detached-session")
    world.set_project_membership_raw(detached.session_id, "")
    detached_ident = await world.command(detached.session_id, f"project {p1}")
    assert detached_ident["session"]["project"]["state"] == "detached"
    assert detached_ident["session"]["project"]["project_id"] is None
    assert detached_ident["target"]["reason"] == "project_membership_detached"
    assert detached_ident["target"]["authorized"] is False
    detached_own = await world.command(detached.session_id, f"session {detached.session_id}")
    assert detached_own["target"]["authorized"] is True and detached_own["mutation_allowed"] is True
    assert detached_own["session"]["project"]["project_id"] is None

    assigned_own = await world.command(assigned.session_id, f"session {assigned.session_id}")
    assert assigned_own["target"]["authorized"] is True
    assert assigned_own["session"]["project"]["state"] == "assigned"


@pytest.mark.asyncio
async def test_branch_and_session_role_do_not_grant_project_owner(world, monkeypatch):
    world.register_identity_command(monkeypatch)
    p1 = world.create_project("Alpha", slug="alpha", folders=[str(world.tmp)])
    parent = world.create_local(world.actor(), "branch-parent", project_id=p1)
    branch = world.create_local(world.actor(), "branch-child", project_id=p1)
    # Synthetic branch row: stored branch marker + inherited project, same owner.
    cfg = dict(world.row(branch.session_id).model_config)
    cfg["_branched_from"] = parent.session_id
    world.raw_update("UPDATE sessions SET parent_session_id=?, model_config=? WHERE id=?",
                     (parent.session_id, json.dumps(cfg), branch.session_id))
    # Session-roles owner assignment for the branch's root must be ignored by host identity.
    role_dir = world.home / "plugin-data" / "session-roles"
    role_dir.mkdir(parents=True, exist_ok=True)
    (role_dir / "assignments.json").write_text(json.dumps({
        "schema_version": 1,
        "assignments": {parent.session_id: {"role": "owner", "source": "explicit", "updated_at": 1}},
    }), encoding="utf-8")
    parent_ident = await world.command(parent.session_id, f"project {p1}")
    assert parent_ident["target"]["authorized"] is False
    assert parent_ident["target"]["reason"] == "designation_unavailable"
    ident = await world.command(branch.session_id, f"project {p1}")
    assert ident["session"]["lineage_kind"] == "branch"
    assert ident["session"]["is_branch"] is True
    assert ident["session"]["project"]["state"] == "assigned"
    assert ident["project_owner"]["supported"] is True
    assert ident["project_owner"]["verified"] is False
    assert ident["target"]["authorized"] is False
    assert ident["mutation_allowed"] is False


@pytest.mark.asyncio
async def test_missing_membership_and_automation_target_denied(world, monkeypatch):
    world.register_identity_command(monkeypatch)
    session = world.create_local(world.actor(), "owner-target-check")
    missing = await world.command(session.session_id, "session no-such-session")
    assert missing["target"]["authorized"] is False
    assert missing["target"]["reason"] == "target_session_missing"
    assert missing["mutation_allowed"] is False

    from persistence.conversation.sessions import NewSession
    world.authority.persistence.sessions.create(NewSession(
        session_id="cron-target", source="cron", model="probe-model",
        user_id=world.host_owner, chat_type="dm", session_key="cron-key", chat_id="cron-chat",
    ))
    automation = await world.command(session.session_id, "session cron-target")
    assert automation["target"]["authorized"] is False
    assert automation["target"]["reason"] == "target_session_automation_source"
    assert automation["mutation_allowed"] is False


@pytest.mark.asyncio
async def test_automation_or_ended_current_session_and_missing_target(world, monkeypatch):
    world.register_identity_command(monkeypatch)
    session = world.create_local(world.actor(), "owner-current-check")
    # Explicit target required.
    empty = await world.command(session.session_id, "")
    assert empty["target"]["requested"] is False
    assert empty["target"]["reason"] == "target_not_requested"
    assert empty["mutation_allowed"] is False
    # An automation-sourced stored session cannot authorize even on a local-looking path.
    cron_like = world.create_local(world.actor(), "cron-like")
    world.raw_update("UPDATE sessions SET source='cron' WHERE id=?", (cron_like.session_id,))
    cron_ident = await world.command(cron_like.session_id, f"session {cron_like.session_id}")
    assert cron_ident["verified"] is False
    assert cron_ident["reason"] == "session_automation_source"
    assert cron_ident["mutation_allowed"] is False
    # An ended session is not an active source.
    ended = world.create_local(world.actor(), "ended-session")
    world.raw_update("UPDATE sessions SET ended_at=1, end_reason='session_reset' WHERE id=?", (ended.session_id,))
    ended_ident = await world.command(ended.session_id, f"session {ended.session_id}")
    assert ended_ident["verified"] is False
    assert ended_ident["reason"] == "session_ended"
    assert ended_ident["mutation_allowed"] is False


@pytest.mark.asyncio
async def test_no_gateway_context_fails_closed(world):
    from hermes_cli.plugin_command_dispatch import invoke_plugin_command
    from hermes_cli.plugin_sdk.sessions import HostSessions
    host_sessions = HostSessions(SimpleNamespace(plugin_id="grant-host-test"), lambda: world.home)

    def handler(raw_args, **kwargs):
        return json.dumps(host_sessions.command_identity(target_session_id="anything"))

    # Direct invoke_plugin_command with caller-supplied context cannot create host identity.
    out = invoke_plugin_command(handler, "session x", session_id="anything", source=object())
    ident = json.loads(out)
    assert ident["verified"] is False
    assert ident["reason"] == "no_command_context"
    assert ident["mutation_allowed"] is False
    assert ident["target"]["authorized"] is False


@pytest.mark.asyncio
async def test_copied_gateway_context_is_inactive_after_handler_returns(world, monkeypatch):
    """A background thread that copied the handler context cannot use it later."""
    import threading
    from hermes_cli.plugin_sdk.sessions import HostSessions

    host_sessions = HostSessions(SimpleNamespace(plugin_id="grant-host-test"), lambda: world.home)
    started, release = threading.Event(), threading.Event()
    captured: dict = {}

    def worker(copied):
        started.set()
        release.wait(5)
        captured["ident"] = copied.run(lambda: host_sessions.command_identity(target_session_id="x"))

    def handler(raw_args, **kwargs):
        import contextvars
        copied = contextvars.copy_context()
        threading.Thread(target=worker, args=(copied,), daemon=True).start()
        started.wait(5)
        return json.dumps("ok")

    from hermes_cli import plugins as plugins_mod
    monkeypatch.setattr(plugins_mod, "registered_plugin_command",
                        lambda name: "identity-probe" if name == "identity-probe" else None)
    monkeypatch.setattr(plugins_mod, "get_plugin_command_handler",
                        lambda name: handler if name == "identity-probe" else None)
    session = world.create_local(world.actor(), "owner-copy-context")
    result = await world.command(session.session_id, f"session {session.session_id}")
    assert result == "ok"
    release.set()
    for _ in range(100):
        if "ident" in captured:
            break
        await asyncio.sleep(0.01)
    assert captured["ident"]["verified"] is False
    assert captured["ident"]["reason"] == "no_command_context"
    assert captured["ident"]["mutation_allowed"] is False


@pytest.mark.asyncio
async def test_nonlocal_source_cannot_authorize(world, monkeypatch):
    from gateway.platforms.event import MessageEvent
    from hermes_cli.plugin_sdk.sessions import HostSessions
    from gateway.config import Platform
    from gateway.session import SessionSource

    handler, _ = world.register_identity_command(monkeypatch)
    source = SessionSource(
        platform=Platform.TELEGRAM, user_id=world.host_owner, chat_id="c1", chat_type="dm",
        user_name="owner",
    )
    event = MessageEvent(text="/identity-probe session x", source=source)
    from gateway.session import SessionEntry
    now = datetime.now()
    entry = SessionEntry(session_key="k", session_id="s", created_at=now, updated_at=now)
    out = await world.runner._hm_run_plugin_handler(handler, event, source, entry, args="session x")
    ident = json.loads(out)
    assert ident["source"]["local"] is False
    assert ident["operator"]["direct_local"] is False
    assert ident["verified"] is False
    assert ident["mutation_allowed"] is False
    assert ident["target"]["authorized"] is False

# ---------------------------------------------------------------------------
# Durable project-owner session designation (host-owned in projects.db)
# ---------------------------------------------------------------------------

def _two_sessions_same_project(world, monkeypatch, tag="d"):
    world.register_identity_command(monkeypatch)
    pid = world.create_project("Alpha", slug=f"alpha-{tag}", folders=[str(world.tmp)])
    first = world.create_local(world.actor(), f"{tag}-first", project_id=pid)
    second = world.create_local(world.actor(), f"{tag}-second", project_id=pid)
    return pid, first.session_id, second.session_id


def _no_internal_details(text: str, *values: str) -> None:
    for value in values:
        assert value not in text, (value, text)
    assert "designated_by=" not in text and "session_id" not in text and "project_id" not in text
    assert "uid:" not in text


@pytest.mark.asyncio
async def test_direct_slash_set_show_clear_privacy_and_identity(world, monkeypatch):
    pid, first, second = _two_sessions_same_project(world, monkeypatch, tag="slash")
    show = await world.slash(first, "show")
    assert show == "No project-owner session is designated for Alpha."
    _no_internal_details(show, pid, first, second, world.host_owner)

    out = await world.slash(first, "set")
    assert out == "This session is now the designated project-owner session for Alpha."
    _no_internal_details(out, pid, first, second, world.host_owner)

    from hermes_cli import projects_db as pdb
    with pdb.connect_closing(profile="default") as conn:
        des = pdb.get_project_owner_session(conn, pid)
    assert des is not None and des.session_id == first and des.designated_by == world.host_owner
    assert des.profile == "default" and des.project_id == pid and des.designated_at > 0

    shown = await world.slash(first, "show")
    assert shown == "This session is the designated project-owner session for Alpha."
    _no_internal_details(shown, pid, first, second, world.host_owner)
    other = await world.slash(second, "show")
    assert other == "Another session is the designated project-owner session for Alpha; this session is not the owner."
    _no_internal_details(other, pid, first, second, world.host_owner)

    ident = await world.command(first, f"project {pid}")
    assert ident["verified"] is True
    assert ident["operator"]["operator_verified"] is True
    assert ident["project_owner"]["verified"] is True
    assert ident["project_owner"]["session_id"] == first
    assert ident["target"]["authorized"] is True and ident["mutation_allowed"] is True
    sibling = await world.command(second, f"project {pid}")
    assert sibling["target"]["authorized"] is False
    assert sibling["target"]["reason"] == "not_project_owner"
    assert sibling["mutation_allowed"] is False

    conflict = await world.slash(second, "set")
    assert conflict == "Refused: another session is already the designated project-owner session for Alpha; clear it first."
    _no_internal_details(conflict, pid, first, second, world.host_owner)

    cleared = await world.slash(first, "clear")
    assert cleared == "Cleared the project-owner designation for Alpha."
    _no_internal_details(cleared, pid, first, second, world.host_owner)
    assert (await world.command(first, f"project {pid}"))["target"]["authorized"] is False
    assert (await world.slash(second, "set")) == "This session is now the designated project-owner session for Alpha."


@pytest.mark.asyncio
async def test_designation_membership_exit_archive_and_stale_clear(world, monkeypatch):
    pid, first, second = _two_sessions_same_project(world, monkeypatch, tag="exit")
    assert (await world.slash(first, "set")).startswith("This session is now")
    # Membership exit: no project authorization, show reports detached, exact-session stale clear still works.
    world.set_project_membership_raw(first, "")
    ident = await world.command(first, f"project {pid}")
    assert ident["target"]["authorized"] is False
    assert ident["target"]["reason"] == "project_membership_detached"
    assert ident["project_owner"]["verified"] is False
    show = await world.slash(first, "show")
    assert "membership is detached" in show
    cleared = await world.slash(first, "clear")
    assert cleared == "Cleared the project-owner designation for Alpha."
    _no_internal_details(cleared, pid, first, second, world.host_owner)
    # Reassign, redesignate, archive project: lifecycle denies use and set.
    world.set_project_membership_raw(first, pid)
    assert (await world.slash(first, "set")).startswith("This session is now")
    world.archive_project(pid)
    archived = await world.command(first, f"project {pid}")
    assert archived["target"]["authorized"] is False
    assert archived["target"]["reason"] == "project_inactive"
    assert archived["project_owner"]["verified"] is False
    refused = await world.slash(first, "set")
    assert refused == "Refused: unknown or archived project for this profile."
    _no_internal_details(refused, pid, first, second, world.host_owner)


@pytest.mark.asyncio
async def test_rejections_branch_reset_delegate_foreign_and_operator_checks(world, monkeypatch):
    pid, parent, branch = _two_sessions_same_project(world, monkeypatch, tag="rej")
    assert (await world.slash(parent, "set")).startswith("This session is now")
    cfg = dict(world.row(branch).model_config)
    cfg["_branched_from"] = parent
    world.raw_update("UPDATE sessions SET parent_session_id=?, model_config=? WHERE id=?",
                     (parent, json.dumps(cfg), branch))
    branch_ident = await world.command(branch, f"project {pid}")
    assert branch_ident["target"]["authorized"] is False
    assert branch_ident["target"]["reason"] == "not_project_owner"
    refused_branch = await world.slash(branch, "set")
    assert "branch, reset or delegated" in refused_branch
    _no_internal_details(refused_branch, pid, parent, branch, world.host_owner)

    for marker in ("_reset_from", "_delegate_from"):
        other = world.create_local(world.actor(), f"marker-{marker}", project_id=pid)
        cfg = dict(world.row(other.session_id).model_config)
        cfg[marker] = parent
        world.raw_update("UPDATE sessions SET model_config=? WHERE id=?",
                         (json.dumps(cfg), other.session_id))
        err = await world.slash(other.session_id, "set")
        assert "branch, reset or delegated" in err
        _no_internal_details(err, pid, other.session_id, parent, world.host_owner)

    foreign_actor = world.actor("other-user")
    foreign = world.create_local(foreign_actor, "foreign-owner", project_id=pid)
    foreign_slash = await world.slash(foreign.session_id, "set", actor=foreign_actor)
    assert "requires the host owner" in foreign_slash
    from hermes_cli.project_owner import owner_session_facts
    _row, err = owner_session_facts(foreign.session_id, world.home)
    assert err == "this session is not owned by the host owner"

    auto = world.create_local(world.actor(), "auto-no-project")
    auto_err = await world.slash(auto.session_id, "set")
    assert "no explicit project membership" in auto_err
    detached = world.create_local(world.actor(), "detached-no-project")
    world.set_project_membership_raw(detached.session_id, "")
    detached_err = await world.slash(detached.session_id, "set")
    assert "membership is detached" in detached_err

    # A non-operator connection (no positively verified session:operator capability) is refused.
    unverified = world.actor(operator=False)
    for action in ("show", "set", "clear"):
        out = await world.slash(parent, action, actor=unverified)
        assert "requires a verified direct operator connection" in out
        _no_internal_details(out, pid, parent, branch, world.host_owner)
    ident_unverified = await world.command(parent, f"session {parent}", actor=unverified)
    assert ident_unverified["verified"] is False
    assert ident_unverified["reason"] == "operator_not_verified"
    assert ident_unverified["operator"]["operator_verified"] is False
    assert ident_unverified["mutation_allowed"] is False


@pytest.mark.asyncio
async def test_model_initiated_marker_and_ticket_provenance(world, monkeypatch):
    pid, first, second = _two_sessions_same_project(world, monkeypatch, tag="prov")
    assert (await world.slash(first, "set")).startswith("This session is now")
    for action in ("show", "set", "clear"):
        out = await world.slash(first, action, hermes_launched=True)
        assert "model-initiated local command" in out
        _no_internal_details(out, pid, first, second, world.host_owner)
    ident = await world.command(first, f"project {pid}", hermes_launched=True)
    assert ident["verified"] is False
    assert ident["reason"] == "model_initiated_command"
    assert ident["operator"]["provenance"] == "hermes_turn"
    assert ident["mutation_allowed"] is False
    assert ident["target"]["authorized"] is False
    from gateway.runtime_bootstrap import TicketStore
    store = TicketStore("inst-1", frozenset({"default"}))
    direct = store.redeem(store.mint(profile_id="default", subject="uid:1", purpose="interactive"),
                          profile_id="default", purpose="interactive")
    launched = store.redeem(store.mint(profile_id="default", subject="uid:1", purpose="interactive",
                                       hermes_launched=True), profile_id="default", purpose="interactive")
    assert "hermes_launched" not in direct and launched.get("hermes_launched") is True


# ---------------------------------------------------------------------------
# Atomic two-connection storage tests
# ---------------------------------------------------------------------------

def _owner_db_files(world):
    from hermes_cli import projects_db as pdb
    return pdb.projects_db_path(world.home)


def test_stale_clear_two_connection_interleaving_preserves_replacement(world, monkeypatch):
    """Deterministic reproduction: B replaces original while A is blocked entering its clear txn."""
    import threading
    from hermes_cli import projects_db as pdb

    pid = world.create_project("Alpha", slug="atomic")
    first, second = "sess-original", "sess-replacement"
    path = _owner_db_files(world)
    with pdb.connect_closing(path, profile="default") as conn_a, pdb.connect_closing(path, profile="default") as conn_b:
        pdb.set_project_owner_session(conn_a, pid, first, designated_by=world.host_owner)
        # B holds the write lock and commits replacement just before A enters write_txn.
        conn_b.execute("BEGIN IMMEDIATE")
        conn_b.execute("DELETE FROM project_owner_sessions WHERE profile='default' AND project_id=?", (pid,))
        conn_b.execute(
            "INSERT INTO project_owner_sessions(profile,project_id,session_id,designated_by,designated_at) "
            "VALUES('default',?,?,?,?)", (pid, second, world.host_owner, 123),
        )
        result: dict = {}
        ready = threading.Event()
        blocked = threading.Event()

        def stale_clear():
            conn_a = pdb.connect(path, profile="default")
            conn_a.set_trace_callback(
                lambda sql: blocked.set() if sql.strip().upper().startswith("BEGIN IMMEDIATE") else None
            )
            ready.set()
            try:
                result["value"] = pdb.clear_project_owner_session(conn_a, pid, first)
            except Exception as exc:
                result["error"] = exc
            finally:
                result["done"] = True
                conn_a.close()

        thread = threading.Thread(target=stale_clear)
        thread.start()
        assert ready.wait(5)
        assert blocked.wait(5)
        assert "value" not in result and "error" not in result and not result.get("done")
        conn_b.execute("COMMIT")
        thread.join(5)
        assert not thread.is_alive()
        assert isinstance(result.get("error"), pdb.ProjectOwnerConflict)
        assert "value" not in result
        with pdb.connect_closing(path, profile="default") as conn_c:
            current = pdb.get_project_owner_session(conn_c, pid)
            assert current is not None and current.session_id == second


def test_competing_set_is_atomic_idempotent_no_raw_db_error(world, monkeypatch):
    import threading
    from hermes_cli import projects_db as pdb

    pid = world.create_project("Alpha", slug="atomic-set")
    first, second = "sess-a", "sess-b"
    path = _owner_db_files(world)
    barrier = threading.Barrier(2)
    results: dict[str, object] = {}

    def contender(name, session):
        conn = pdb.connect(path, profile="default")
        try:
            barrier.wait(5)
            results[name] = pdb.set_project_owner_session(conn, pid, session, designated_by=world.host_owner)
        except Exception as exc:
            results[name] = exc
        finally:
            conn.close()

    threads = [threading.Thread(target=contender, args=("a", first)),
               threading.Thread(target=contender, args=("b", second))]
    for t in threads:
        t.start()
    for t in threads:
        t.join(5)
    values = list(results.values())
    successes = [v for v in values if isinstance(v, pdb.ProjectOwnerSession)]
    conflicts = [v for v in values if isinstance(v, pdb.ProjectOwnerConflict)]
    assert len(successes) == 1 and len(conflicts) == 1, results
    assert not any(isinstance(v, Exception) and not isinstance(v, pdb.ProjectOwnerConflict) for v in values)
    with pdb.connect_closing(path, profile="default") as conn:
        current = pdb.get_project_owner_session(conn, pid)
        assert current is not None and current.session_id == successes[0].session_id

    # Same exact session + same owner concurrently is idempotent, never a raw DB error.
    other_pid = world.create_project("Beta", slug="atomic-idem")
    idem_barrier = threading.Barrier(2)
    idem: list[object] = [None, None]

    def same(name):
        conn = pdb.connect(path, profile="default")
        try:
            idem_barrier.wait(5)
            idem[name] = pdb.set_project_owner_session(conn, other_pid, "sess-same",
                                                       designated_by=world.host_owner)
        except Exception as exc:
            idem[name] = exc
        finally:
            conn.close()

    ts = [threading.Thread(target=same, args=(i,)) for i in (0, 1)]
    for t in ts:
        t.start()
    for t in ts:
        t.join(5)
    assert all(isinstance(v, pdb.ProjectOwnerSession) for v in idem), idem
    assert idem[0].session_id == idem[1].session_id == "sess-same"


def test_clear_requires_exact_nonempty_session_and_exact_delete(world, monkeypatch):
    from hermes_cli import projects_db as pdb

    pid = world.create_project("Alpha", slug="atomic-clear")
    path = _owner_db_files(world)
    with pdb.connect_closing(path, profile="default") as conn:
        pdb.set_project_owner_session(conn, pid, "original", designated_by=world.host_owner)
        for bad in ("", "   ", None):
            with pytest.raises(ValueError):
                pdb.clear_project_owner_session(conn, pid, bad)
        with pytest.raises(pdb.ProjectOwnerConflict):
            pdb.clear_project_owner_session(conn, pid, "another-session")
        assert pdb.get_project_owner_session(conn, pid).session_id == "original"
        assert pdb.clear_project_owner_session(conn, pid, "original") is True
        assert pdb.get_project_owner_session(conn, pid) is None
        assert pdb.clear_project_owner_session(conn, pid, "original") is False


# ---------------------------------------------------------------------------
# N3: command and project-owner source/created_source parity with turn identity
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("label", [
    "bot_room", "bot_peer_dm", "peer", "background_review", "delegate", "delegated", "fork",
    "cron", "subagent", "kanban", "a2a", "webhook", "api_server", "tool", "oneshot",
])
async def test_command_and_owner_reject_disallowed_source_and_created_source(world, monkeypatch, label):
    world.register_identity_command(monkeypatch)
    session = world.create_local(world.actor(), f"src-{label}")
    sid = session.session_id
    from hermes_cli.project_owner import owner_session_facts

    world.raw_update("UPDATE sessions SET source=? WHERE id=?", (label, sid))
    ident = await world.command(sid, f"session {sid}")
    assert ident["verified"] is False and ident["reason"] == "session_automation_source"
    _row, err = owner_session_facts(sid, world.home)
    assert err == "automation, worker and cron sessions cannot be project owner"

    world.raw_update(
        "UPDATE sessions SET source='local', created_source=? WHERE id=?", (label, sid)
    )
    ident_created = await world.command(sid, f"session {sid}")
    assert ident_created["verified"] is False
    assert ident_created["reason"] == "session_automation_source"
    _row, err_created = owner_session_facts(sid, world.home)
    assert err_created == "automation, worker and cron sessions cannot be project owner"


@pytest.mark.asyncio
async def test_command_and_owner_positive_direct_and_ordinary_child_chat(world, monkeypatch):
    world.register_identity_command(monkeypatch)
    from hermes_cli.project_owner import owner_session_facts

    pid = world.create_project("Alpha", slug="n3-alpha", folders=[str(world.tmp)])
    parent = world.create_local(world.actor(), "n3-parent", project_id=pid)
    ident = await world.command(parent.session_id, f"session {parent.session_id}")
    assert ident["verified"] is True and ident["reason"] == "ok"
    row, err = owner_session_facts(parent.session_id, world.home)
    assert row is not None and err == ""

    child = world.create_local(world.actor(), "n3-ordinary-child", project_id=pid)
    cfg = dict(world.row(child.session_id).model_config)
    cfg["_branched_from"] = parent.session_id
    world.raw_update(
        "UPDATE sessions SET parent_session_id=?, model_config=?, created_source='desktop' WHERE id=?",
        (parent.session_id, json.dumps(cfg), child.session_id),
    )
    child_ident = await world.command(parent.session_id, f"session {child.session_id}")
    assert child_ident["target"]["authorized"] is True
    assert child_ident["target"]["reason"] == "ok"
    _row, child_err = owner_session_facts(child.session_id, world.home)
    assert child_err and "automation" not in child_err and "branch" in child_err
