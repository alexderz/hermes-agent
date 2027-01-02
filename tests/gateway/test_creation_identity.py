"""Real gateway creation-path tests for the trusted creation identity contract."""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from gateway.owner_identity import host_owner_subject

_SENTINEL = object()


def _base_config(provider: str = "fake-agy") -> dict:
    return {
        "model": {"provider": provider, "default": "probe-model", "base_url": "fake://local"},
        "auxiliary": {"title_generation": {"enabled": False}},
        "platform_toolsets": {"cli": []},
        "gateway": {"multiplex_profiles": False},
    }


def _register_runtime(request, name: str, api_mode: str, callback):
    from providers import ProviderProfile, register_provider, unregister_provider
    from agent.delegated_runtime import (
        DelegatedRuntimeSpec, register_delegated_runtime, unregister_delegated_runtime,
    )

    profile = ProviderProfile(
        name=name, api_mode=api_mode, display_name=name, description=name,
        auth_type="oauth_external", base_url=f"{name}://local",
        supports_streaming=True, supports_health_check=False, supports_model_listing=True,
    )
    register_provider(profile)
    spec = DelegatedRuntimeSpec(
        api_mode=api_mode, run_turn=lambda agent, **kwargs: {"ok": True},
        owns_authoritative_thread=True, supports_hermes_compaction=False,
        refuses_checkpoint_required=True, route_assignment=callback,
        route_assignment_key="fake_acp",
    )
    register_delegated_runtime(spec, replace=True)

    def cleanup():
        unregister_delegated_runtime(api_mode, expected=spec)
        unregister_provider(name, expected=profile)

    request.addfinalizer(cleanup)
    return profile, spec


class CreateWorld:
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

    def create_project(self, name: str, *, slug: str, profile: str = "default") -> str:
        from hermes_cli.projects_db import connect_closing, create_project
        folder = self.tmp / f"proj-{slug}"
        folder.mkdir(parents=True, exist_ok=True)
        with connect_closing(profile=profile) as conn:
            return create_project(conn, name=name, slug=slug, agents=[profile],
                                  folders=[str(folder)], profile=profile)

    def archive_project(self, project_id: str, *, profile: str = "default") -> None:
        from hermes_cli.projects_db import archive_project, connect_closing
        with connect_closing(profile=profile) as conn:
            assert archive_project(conn, project_id, profile=profile) is True

    def params(self, request_id: str, *, project_id=None, source: str = "gui", cwd: str | None = None):
        params = {
            "request_id": request_id, "source": source, "cwd": str(cwd or self.tmp),
            "toolsets": [], "model": "probe-model",
        }
        if project_id is not None:
            params["project_id"] = project_id
        return params

    def create_local(self, actor, request_id: str, **kwargs):
        from gateway.session_local import create_local_session
        return create_local_session(self.authority, actor, self.params(request_id, **kwargs))

    def row_count(self) -> int:
        holder = self.authority.persistence.sessions._store.holder()
        with holder._read_ctx() as conn:
            return conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0]

    def row(self, sid: str):
        return self.authority.persistence.sessions.get(sid)


@pytest.fixture
def world(tmp_path, monkeypatch):
    w = CreateWorld(tmp_path, monkeypatch)
    try:
        yield w
    finally:
        w.close()


def _explicit_callback(seen):
    def callback(
        *, event, active, session_id, profile_id, model, provider, base_url, api_mode,
        previous_model, previous_provider, previous_base_url, previous_api_mode,
        existing_model_config, creation_identity=_SENTINEL, **kwargs,
    ):
        seen.append({
            "event": event, "active": active, "session_id": session_id,
            "profile_id": profile_id, "creation_identity": creation_identity, **kwargs,
        })
    return callback


def test_creation_callback_receives_verified_identity_with_active_explicit_project(world, request):
    seen = []
    _register_runtime(request, "fake-agy", "fake_agy_delegated", _explicit_callback(seen))
    pid = world.create_project("Alpha", slug="alpha")
    session = world.create_local(world.actor(), "create-project", project_id=pid)
    sid = session.session_id
    assert len(seen) == 1
    call = seen[0]
    assert call["event"] == "session_created" and call["active"] is True
    assert call["session_id"] == sid
    assert call["creation_identity"] == {
        "verified": True, "profile_id": "default", "session_id": sid, "project_id": pid,
    }
    assert world.row(sid).project_id == pid


def test_creation_without_project_is_explicit_none_and_not_inferred(world, request):
    seen = []
    _register_runtime(request, "fake-agy", "fake_agy_delegated", _explicit_callback(seen))
    pid = world.create_project("Alpha", slug="alpha")
    # cwd is the project's own primary folder, but no explicit project_id was requested.
    folder = world.tmp / "proj-alpha"
    assert folder.is_dir()
    session = world.create_local(world.actor(), "create-no-project", cwd=str(folder))
    sid = session.session_id
    assert seen[-1]["creation_identity"] == {
        "verified": True, "profile_id": "default", "session_id": sid, "project_id": None,
    }
    assert world.row(sid).project_id is None
    assert pid  # project exists but is never inferred from cwd


def test_stage_creation_does_not_mutate_store_before_commit(world, request):
    from gateway.session_local import stage_local_session

    seen = []
    rows_inside_callback = []

    def wrapped(*, creation_identity=_SENTINEL, **kwargs):
        rows_inside_callback.append(world.row_count())
        return _explicit_callback(seen)(creation_identity=creation_identity, **kwargs)

    _register_runtime(request, "fake-agy", "fake_agy_delegated", wrapped)
    before = world.row_count()
    staged = stage_local_session(world.authority, world.actor(), world.params("create-stage"))
    after = world.row_count()
    assert before == after == 0
    assert rows_inside_callback == [0]
    assert world.row(staged["session_id"]) is None
    assert staged["session_id"] == seen[0]["session_id"]
    assert seen[0]["creation_identity"]["verified"] is True


def test_strict_signature_and_kwargs_callbacks_keep_legacy_args(world, request):
    from agent.delegated_runtime import compute_route_assignment

    strict_seen = []
    kwargs_seen = []
    explicit_seen = []

    def strict(
        *, event, active, session_id, profile_id, model, provider, base_url, api_mode,
        previous_model, previous_provider, previous_base_url, previous_api_mode,
        existing_model_config,
    ):
        strict_seen.append(event)

    def kwargs_cb(**kwargs):
        kwargs_seen.append(kwargs)

    _register_runtime(request, "fake-strict", "fake_strict_delegated", strict)
    _register_runtime(request, "fake-kwargs", "fake_kwargs_delegated", kwargs_cb)
    _register_runtime(request, "fake-explicit", "fake_explicit_delegated", _explicit_callback(explicit_seen))
    identity = {"verified": True, "profile_id": "default", "session_id": "sid-1", "project_id": None}
    for provider in ("fake-strict", "fake-kwargs", "fake-explicit"):
        compute_route_assignment(
            event="session_created", active=True, session_id="sid-1", profile_id=str(world.home),
            model="probe-model", provider=provider, base_url=f"{provider}://local", api_mode="",
            existing_model_config={}, creation_identity=identity,
        )
    assert strict_seen == ["session_created"]
    assert "creation_identity" not in kwargs_seen[0]
    assert explicit_seen[0]["creation_identity"] == identity


def test_creation_identity_not_passed_on_other_events_or_deactivation(world, request):
    from agent.delegated_runtime import compute_route_assignment

    old_seen = []
    new_seen = []

    def old_cb(*, event, active, session_id, profile_id, model, provider, base_url, api_mode,
               previous_model, previous_provider, previous_base_url, previous_api_mode,
               existing_model_config, creation_identity=_SENTINEL, **kwargs):
        old_seen.append((event, active, creation_identity))

    def new_cb(*, event, active, session_id, profile_id, model, provider, base_url, api_mode,
               previous_model, previous_provider, previous_base_url, previous_api_mode,
               existing_model_config, creation_identity=_SENTINEL, **kwargs):
        new_seen.append((event, active, creation_identity))

    _register_runtime(request, "fake-old", "fake_old_delegated", old_cb)
    _register_runtime(request, "fake-new", "fake_new_delegated", new_cb)
    compute_route_assignment(
        event="model_changed", active=True, session_id="sid-1", profile_id=str(world.home),
        model="probe-model", provider="fake-new", base_url="fake-new://local", api_mode="",
        previous_model="probe-model", previous_provider="fake-old",
        previous_base_url="fake-old://local", previous_api_mode="",
        existing_model_config={},
        creation_identity={"verified": True, "profile_id": "default", "session_id": "sid-1", "project_id": None},
    )
    assert old_seen == [("model_changed", False, _SENTINEL)]
    assert new_seen == [("model_changed", True, _SENTINEL)]


def test_untrusted_actor_disallowed_source_and_inactive_project_get_no_identity(world, request):
    from persistence.core.errors import AuthorityRefusal

    seen = []
    _register_runtime(request, "fake-agy", "fake_agy_delegated", _explicit_callback(seen))
    foreign = world.create_local(world.actor("uid:999999"), "create-foreign")
    assert foreign.session_id
    assert seen[-1]["creation_identity"] is None
    # An active explicit project alone is not operator authority.
    pid_active = world.create_project("Bravo", slug="bravo")
    foreign_project = world.create_local(world.actor("uid:999999"), "create-foreign-project",
                                         project_id=pid_active)
    assert foreign_project.session_id
    assert seen[-1]["creation_identity"] is None

    tool = world.create_local(world.actor(), "create-tool", source="tool")
    assert tool.session_id
    assert seen[-1]["creation_identity"] is None

    pid = world.create_project("Alpha", slug="alpha")
    world.archive_project(pid)
    before = len(seen)
    with pytest.raises(AuthorityRefusal) as refused:
        world.create_local(world.actor(), "create-inactive", project_id=pid)
    assert refused.value.reason == "invalid_project"
    assert len(seen) == before


def test_secondary_profile_creation_identity_uses_normalized_profile_name(tmp_path, monkeypatch, request):
    work_home = tmp_path / "profiles" / "work"
    world = CreateWorld(tmp_path, monkeypatch, home=work_home)
    try:
        seen = []
        _register_runtime(request, "fake-agy", "fake_agy_delegated", _explicit_callback(seen))
        session = world.create_local(world.actor(), "create-work")
        assert seen[-1]["creation_identity"] == {
            "verified": True, "profile_id": "work", "session_id": session.session_id, "project_id": None,
        }
    finally:
        world.close()
