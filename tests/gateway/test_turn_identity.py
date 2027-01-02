"""Real SQLite synthetic tests for the neutral per-turn host identity capability."""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from gateway.owner_identity import host_owner_subject


def _base_config(provider: str = "custom") -> dict:
    return {
        "model": {"provider": provider, "default": "probe-model", "base_url": "http://127.0.0.1:9/v1"},
        "auxiliary": {"title_generation": {"enabled": False}},
        "platform_toolsets": {"cli": []},
        "gateway": {"multiplex_profiles": False},
    }


class TurnWorld:
    def __init__(self, tmp_path: Path, monkeypatch, *, home: Path | None = None):
        from gateway.config import GatewayConfig
        from gateway.session import SessionStore
        from gateway.session_authority import SessionAuthority
        from persistence_assembly import open_persistence, profile_scope

        self.tmp = tmp_path
        self.home = home or (tmp_path / "home")
        self.user_home = tmp_path / "user-home"
        self.home.mkdir(parents=True, exist_ok=True)
        self.user_home.mkdir(parents=True, exist_ok=True)
        (self.home / "config.yaml").write_text(json.dumps(_base_config()), encoding="utf-8")
        monkeypatch.setenv("HERMES_HOME", str(self.home))
        monkeypatch.setenv("HOME", str(self.user_home))
        from gateway import run
        monkeypatch.setattr(run, "_hermes_home", self.home)
        self.store = SessionStore(self.home / "sessions", GatewayConfig())
        self.db = self.store.persistence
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
            "session:approve", "session:respond",
        })

    def close(self) -> None:
        self.store.close_all_db_handles()
        self._open.close()

    def actor(self, subject: str | None = None):
        from gateway.session_contract import SessionActor
        return SessionActor(subject or self.host_owner, str(self.home), self.caps, "transport-1")

    def create_project(self, name: str, *, slug: str) -> str:
        from hermes_cli.projects_db import connect_closing, create_project
        folder = self.tmp / f"proj-{slug}"
        folder.mkdir(parents=True, exist_ok=True)
        with connect_closing(profile="default") as conn:
            return create_project(conn, name=name, slug=slug, agents=["default"],
                                  folders=[str(folder)], profile="default")

    def archive_project(self, project_id: str) -> None:
        from hermes_cli.projects_db import archive_project, connect_closing
        with connect_closing(profile="default") as conn:
            assert archive_project(conn, project_id, profile="default") is True

    def create_local(self, actor, request_id: str, *, project_id: str | None = None,
                     source: str = "gui", cwd: str | None = None):
        from gateway.session_local import create_local_session
        params = {
            "request_id": request_id, "source": source, "cwd": str(cwd or self.tmp),
            "toolsets": [], "model": "probe-model",
        }
        if project_id is not None:
            params["project_id"] = project_id
        return create_local_session(self.authority, actor, params)

    def row(self, sid: str):
        return self.authority.persistence.sessions.get(sid)

    def raw_update(self, sql: str, params: tuple):
        holder = self.authority.persistence.sessions._store.holder()
        return holder._execute_write(lambda conn: conn.execute(sql, params))

    def sessions_api(self, *, home: Path | None = None):
        from hermes_cli.plugin_sdk.sessions import HostSessions
        return HostSessions(SimpleNamespace(plugin_id="turn-identity-test"), lambda: home or self.home)

    def bind_turn(self, sid: str, *, source=None, turn_event=None, profile: str | None = None,
                  session_id: str | None = None, session_key: str | None = None,
                  chat_id: str | None = None, platform: str | None = None,
                  chat_type: str | None = None, user_id: str | None = None):
        from gateway.session_context import set_session_vars
        live = self.authority.sessions.get(sid)
        if source is None and live is not None:
            source = live.source
        row = self.row(sid)
        return set_session_vars(
            platform=platform if platform is not None else (
                getattr(getattr(source, "platform", None), "value", None) or ""),
            chat_id=chat_id if chat_id is not None else (
                str(getattr(source, "chat_id", "") or "") if source is not None else str(getattr(row, "chat_id", "") or "")),
            chat_type=chat_type if chat_type is not None else (
                str(getattr(source, "chat_type", "") or "") if source is not None else str(getattr(row, "chat_type", "") or "")),
            user_id=user_id if user_id is not None else (
                str(getattr(source, "user_id", "") or "") if source is not None else str(getattr(row, "user_id", "") or "")),
            actor_id=user_id if user_id is not None else (
                str(getattr(source, "user_id", "") or "") if source is not None else str(getattr(row, "user_id", "") or "")),
            session_key=session_key if session_key is not None else (
                getattr(source, "route", None) or getattr(live, "route", None) or str(getattr(row, "session_key", "") or "")),
            session_id=session_id if session_id is not None else sid,
            profile=profile if profile is not None else (
                str(getattr(source, "profile", "") or "") if source is not None else ""),
            turn_event=turn_event,
        )


@pytest.fixture
def world(tmp_path, monkeypatch):
    w = TurnWorld(tmp_path, monkeypatch)
    try:
        yield w
    finally:
        from gateway.session_context import reset_session_vars
        reset_session_vars()
        w.close()


def _clear():
    from gateway.session_context import reset_session_vars
    reset_session_vars()


def test_real_local_owner_turn_explicit_active_project(world):
    pid = world.create_project("Alpha", slug="alpha")
    session = world.create_local(world.actor(), "turn-project", project_id=pid)
    sid = session.session_id
    tokens = world.bind_turn(sid)
    try:
        ident = world.sessions_api().turn_identity(expected_session_id=sid)
    finally:
        from gateway.session_context import clear_session_vars
        clear_session_vars(tokens)
    assert ident["schema"] == 1
    assert ident["verified"] is True and ident["reason"] == "ok"
    assert ident["profile_id"] == "default"
    assert ident["session_id"] == sid
    assert ident["project_id"] == pid and ident["project_state"] == "assigned"
    assert ident["source"]["platform"] == "local"
    assert ident["source"]["local"] is True and ident["source"]["direct"] is True
    assert ident["source"]["automation"] is False
    assert ident["source"]["turn_origin"] is None
    assert ident["lineage"] == {"kind": "none", "parent_session_id": None}


def test_auto_and_detached_project_are_verified_absence_not_inferred(world):
    session = world.create_local(world.actor(), "turn-auto")
    sid = session.session_id
    # Project-looking cwd/title must not imply a project.
    world.raw_update("UPDATE sessions SET title=?, cwd=? WHERE id=?",
                     ("Project Alpha work", str(world.tmp), sid))
    tokens = world.bind_turn(sid)
    try:
        api = world.sessions_api()
        auto = api.turn_identity(expected_session_id=sid)
        world.raw_update("UPDATE sessions SET project_id=? WHERE id=?", ("", sid))
        detached = api.turn_identity(expected_session_id=sid)
    finally:
        from gateway.session_context import clear_session_vars
        clear_session_vars(tokens)
    assert auto["verified"] is True and auto["project_id"] is None and auto["project_state"] == "auto"
    assert detached["verified"] is True and detached["project_id"] is None and detached["project_state"] == "detached"


def test_membership_detach_and_reassignment_are_read_fresh_each_call(world):
    a = world.create_project("Alpha", slug="alpha")
    b = world.create_project("Bravo", slug="bravo")
    session = world.create_local(world.actor(), "turn-reassign", project_id=a)
    sid = session.session_id
    tokens = world.bind_turn(sid)
    try:
        api = world.sessions_api()
        first = api.turn_identity(expected_session_id=sid)
        world.raw_update("UPDATE sessions SET project_id=? WHERE id=?", (b, sid))
        second = api.turn_identity(expected_session_id=sid)
        world.raw_update("UPDATE sessions SET project_id=? WHERE id=?", (None, sid))
        third = api.turn_identity(expected_session_id=sid)
    finally:
        from gateway.session_context import clear_session_vars
        clear_session_vars(tokens)
    assert first["verified"] and first["project_id"] == a
    assert second["verified"] and second["project_id"] == b
    assert third["verified"] and third["project_id"] is None and third["project_state"] == "auto"


def test_inactive_or_deleted_project_is_not_treated_as_absence(world):
    pid = world.create_project("Alpha", slug="alpha")
    session = world.create_local(world.actor(), "turn-inactive-project", project_id=pid)
    sid = session.session_id
    world.archive_project(pid)
    tokens = world.bind_turn(sid)
    try:
        ident = world.sessions_api().turn_identity(expected_session_id=sid)
    finally:
        from gateway.session_context import clear_session_vars
        clear_session_vars(tokens)
    assert ident["verified"] is False and ident["reason"] == "project_inactive"
    assert ident["profile_id"] is None and ident["session_id"] is None and ident["project_id"] is None


def test_profile_isolation_and_normalized_name(tmp_path, monkeypatch):
    work_home = tmp_path / "profiles" / "work"
    world = TurnWorld(tmp_path, monkeypatch, home=work_home)
    try:
        session = world.create_local(world.actor(), "turn-work-profile")
        sid = session.session_id
        tokens = world.bind_turn(sid)
        try:
            ident = world.sessions_api().turn_identity(expected_session_id=sid)
            other = world.sessions_api(home=tmp_path / "profiles" / "other").turn_identity(expected_session_id=sid)
        finally:
            from gateway.session_context import clear_session_vars
            clear_session_vars(tokens)
        assert ident["verified"] is True and ident["profile_id"] == "work" and ident["session_id"] == sid
        assert other["verified"] is False
        assert other["reason"] in {"session_store_unavailable", "session_missing"}
    finally:
        from gateway.session_context import reset_session_vars
        reset_session_vars()
        world.close()


def test_absent_malformed_mismatch_and_ownership_fail_closed(world, monkeypatch):
    session = world.create_local(world.actor(), "turn-errors")
    sid = session.session_id
    api = world.sessions_api()
    assert api.turn_identity(expected_session_id=sid)["reason"] == "no_turn_context"

    tokens = world.bind_turn(sid)
    try:
        assert api.turn_identity(expected_session_id="other-session")["reason"] == "session_mismatch"
        assert api.turn_identity(expected_session_id=123)["reason"] == "invalid_session_id"
        # wrong profile bound name
        from gateway.session_context import clear_session_vars
        clear_session_vars(tokens)
        tokens = world.bind_turn(sid, profile="other-profile")
        assert api.turn_identity(expected_session_id=sid)["reason"] == "profile_mismatch"
        clear_session_vars(tokens)
        tokens = world.bind_turn(sid)
        assert api.turn_identity(expected_session_id=sid)["verified"] is True

        # foreign owner row
        world.raw_update("UPDATE sessions SET user_id=? WHERE id=?", ("uid:999999", sid))
        foreign = api.turn_identity(expected_session_id=sid)
        assert foreign["verified"] is False and foreign["reason"] == "session_not_owned"
        world.raw_update("UPDATE sessions SET user_id=? WHERE id=?", (world.host_owner, sid))

        # route mismatch
        world.raw_update("UPDATE sessions SET session_key=? WHERE id=?", ("wrong:route", sid))
        route = api.turn_identity(expected_session_id=sid)
        assert route["verified"] is False and route["reason"] == "session_route_mismatch"
        world.raw_update("UPDATE sessions SET session_key=? WHERE id=?",
                         (session.route if hasattr(session, "route") else world.row(sid).session_key, sid))
        # restore from live route
        live = world.authority.sessions.get(sid)
        if live is not None:
            world.raw_update("UPDATE sessions SET session_key=? WHERE id=?", (live.route, sid))

        # ended row
        world.raw_update("UPDATE sessions SET ended_at=? WHERE id=?", (1.0, sid))
        ended = api.turn_identity(expected_session_id=sid)
        assert ended["verified"] is False and ended["reason"] == "session_ended"
        world.raw_update("UPDATE sessions SET ended_at=NULL WHERE id=?", (sid,))
    finally:
        from gateway.session_context import clear_session_vars
        clear_session_vars(tokens)


@pytest.mark.parametrize("source_label", ["cron", "subagent", "kanban", "a2a", "bot_room", "bot_peer_dm", "api_server", "tool", "oneshot"])
def test_automation_and_peer_sources_never_get_turn_identity(world, source_label):
    session = world.create_local(world.actor(), f"turn-src-{source_label}")
    sid = session.session_id
    world.raw_update("UPDATE sessions SET source=? WHERE id=?", (source_label, sid))
    tokens = world.bind_turn(sid)
    try:
        ident = world.sessions_api().turn_identity(expected_session_id=sid)
    finally:
        from gateway.session_context import clear_session_vars
        clear_session_vars(tokens)
    assert ident["verified"] is False and ident["reason"] == "session_automation_source"


def test_turn_origin_delegated_child_and_unrelated_fork_denied(world, monkeypatch):
    session = world.create_local(world.actor(), "turn-origins")
    sid = session.session_id
    api = world.sessions_api()
    tokens = world.bind_turn(sid)
    try:
        monkeypatch.setattr("hermes_cli.plugin_session.turn_origin", lambda: "process_notification")
        origin = api.turn_identity(expected_session_id=sid)
        assert origin["verified"] is False and origin["reason"] == "turn_origin_not_allowed"
        monkeypatch.setattr("hermes_cli.plugin_session.turn_origin", lambda: None)

        monkeypatch.setattr("agent.delegation_context.is_delegated_child_context", lambda: True)
        child = api.turn_identity(expected_session_id=sid)
        assert child["verified"] is False and child["reason"] == "delegated_child"
        monkeypatch.setattr("agent.delegation_context.is_delegated_child_context", lambda: False)

        for fork_origin in ("side_question", "plugin_fork:some-plugin"):
            monkeypatch.setattr("agent.turn_facade.detached_fork_origin", lambda origin=fork_origin: origin)
            fork = api.turn_identity(expected_session_id=sid)
            assert fork["verified"] is False and fork["reason"] == "detached_fork"
        monkeypatch.setattr("agent.turn_facade.detached_fork_origin", lambda: "")

        world.raw_update("UPDATE sessions SET model_config=? WHERE id=?",
                         (json.dumps({"_delegate_from": "parent-session"}), sid))
        delegate = api.turn_identity(expected_session_id=sid)
        assert delegate["verified"] is False and delegate["reason"] == "lineage_delegate"
    finally:
        from gateway.session_context import clear_session_vars
        clear_session_vars(tokens)


def test_same_session_automatic_review_keeps_parent_identity_and_rereads_membership(world, monkeypatch):
    a = world.create_project("Alpha", slug="alpha")
    b = world.create_project("Bravo", slug="bravo")
    session = world.create_local(world.actor(), "turn-review", project_id=a)
    sid = session.session_id
    api = world.sessions_api()
    tokens = world.bind_turn(sid)
    try:
        monkeypatch.setattr("agent.turn_facade.detached_fork_origin", lambda: "background_review")
        review = api.turn_identity(expected_session_id=sid)
        assert review["verified"] is True
        assert review["session_id"] == sid and review["profile_id"] == "default"
        assert review["project_id"] == a
        assert review["source"]["fork_origin"] == "background_review"
        assert review["source"]["same_session_review"] is True
        # Fresh row read: a membership change before the review call is reflected, not a copied snapshot.
        world.raw_update("UPDATE sessions SET project_id=? WHERE id=?", (b, sid))
        reassigned = api.turn_identity(expected_session_id=sid)
        assert reassigned["verified"] is True and reassigned["project_id"] == b
        # If the parent row disappears, the copied parent context never authorizes the review.
        world.raw_update("UPDATE sessions SET ended_at=? WHERE id=?", (1.0, sid))
        ended = api.turn_identity(expected_session_id=sid)
        assert ended["verified"] is False and ended["reason"] == "session_ended"
    finally:
        from gateway.session_context import clear_session_vars
        clear_session_vars(tokens)


def test_active_slash_command_context_is_not_a_turn(world):
    from gateway.command_identity import bind_command_context
    session = world.create_local(world.actor(), "turn-command-context")
    sid = session.session_id
    tokens = world.bind_turn(sid)
    try:
        with bind_command_context(
            runner=world.runner, source=world.authority.sessions[sid].source,
            session_id=sid, session_key=world.row(sid).session_key or "",
            session_entry=None, actor=world.actor(), profile_id=str(world.home),
            source_authorized=True,
        ):
            ident = world.sessions_api().turn_identity(expected_session_id=sid)
    finally:
        from gateway.session_context import clear_session_vars
        clear_session_vars(tokens)
    assert ident["verified"] is False and ident["reason"] == "command_context"


@pytest.mark.parametrize("created_label", [
    "bot_room", "bot_peer_dm", "peer", "background_review", "delegate", "delegated", "fork",
    "cron", "subagent", "kanban", "a2a", "webhook", "api_server", "tool", "oneshot",
])
def test_created_source_disallowed_labels_never_get_turn_identity(world, created_label):
    session = world.create_local(world.actor(), f"turn-created-{created_label}")
    sid = session.session_id
    world.raw_update(
        "UPDATE sessions SET source='local', created_source=? WHERE id=?",
        (created_label, sid),
    )
    tokens = world.bind_turn(sid)
    try:
        ident = world.sessions_api().turn_identity(expected_session_id=sid)
    finally:
        from gateway.session_context import clear_session_vars
        clear_session_vars(tokens)
    assert ident["verified"] is False and ident["reason"] == "session_automation_source"


@pytest.mark.parametrize("created_label", ["desktop", "cli", "telegram"])
def test_created_source_ordinary_direct_and_child_chat_still_allowed(world, created_label):
    parent = world.create_local(world.actor(), f"turn-parent-{created_label}")
    child = world.create_local(world.actor(), f"turn-child-{created_label}")
    cfg = dict(world.row(child.session_id).model_config)
    cfg["_branched_from"] = parent.session_id
    world.raw_update(
        "UPDATE sessions SET parent_session_id=?, model_config=?, source='local', "
        "created_source=? WHERE id=?",
        (parent.session_id, json.dumps(cfg), created_label, child.session_id),
    )
    tokens = world.bind_turn(child.session_id)
    try:
        ident = world.sessions_api().turn_identity(expected_session_id=child.session_id)
    finally:
        from gateway.session_context import clear_session_vars
        clear_session_vars(tokens)
    assert ident["verified"] is True and ident["reason"] == "ok"
    assert ident["lineage"]["kind"] == "branch"
