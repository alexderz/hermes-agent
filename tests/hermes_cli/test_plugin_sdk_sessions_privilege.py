"""Privileged SDK session mutations stay bundled-only and owned-session-only."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from hermes_cli.plugin_sdk import sessions as sdk_sessions
from hermes_cli.plugin_sdk.sessions import HostSessions


def _ctx(source: str | None):
    return SimpleNamespace(
        plugin_id="probe",
        manifest=SimpleNamespace(source=source),
        sessions=SimpleNamespace(),
    )


def test_non_bundled_plugin_cannot_create_session_or_request_prompt_refresh(
    tmp_path, monkeypatch
):
    called: list[object] = []
    monkeypatch.setattr(
        sdk_sessions,
        "gateway_session_create",
        lambda *args, **kwargs: called.append(args) or {},
    )
    home = tmp_path / "home"
    home.mkdir()
    sibling = tmp_path / "profiles" / "sibling"
    sibling.mkdir(parents=True)
    for source in ("user", "entrypoint", "catalog", "", None):
        host = HostSessions(_ctx(source), lambda: home)
        with pytest.raises(PermissionError):
            host.create_session(title="Nope")
        with pytest.raises(PermissionError):
            host.request_prompt_refresh("sess-1")
        with pytest.raises(PermissionError):
            host.sibling_chains(sibling, ["root"])
    assert called == []


def test_bundled_plugin_create_session_calls_gateway(tmp_path, monkeypatch):
    calls: list[tuple[object, dict[str, object]]] = []

    def fake_create(profile_home, payload):
        calls.append((profile_home, dict(payload)))
        return {"stored_session_id": "stored-1", "session_id": "ephemeral"}

    monkeypatch.setattr(sdk_sessions, "gateway_session_create", fake_create)
    host = HostSessions(_ctx("bundled"), lambda: tmp_path)

    created = host.create_session(
        title="Next step",
        cwd="/work",
        model="  model-a  ",
        provider="  provider-a  ",
        request_id="req-1",
    )

    assert created == {
        "session_id": "stored-1",
        "stored_session_id": "stored-1",
        "available": True,
    }
    assert calls == [
        (
            tmp_path,
            {
                "title": "Next step",
                "request_id": "req-1",
                "cwd": "/work",
                "cwd_explicit": True,
                "model": "model-a",
                "provider": "provider-a",
            },
        )
    ]


def _seed_store(home):
    from persistence_assembly import open_persistence, profile_scope

    handle = open_persistence(profile_scope(home=home), eager=True)
    handle.close()


class _FakePersistence:
    def __init__(self, owned: set[str]) -> None:
        self.sessions = SimpleNamespace(
            owns_session=lambda target: str(target) in owned,
            request_prompt_refresh=self._refresh,
        )
        self.refreshed: list[str] = []
        self.closed = False

    def _refresh(self, target) -> int:
        self.refreshed.append(str(target))
        return 7

    def close(self) -> None:
        self.closed = True


def test_bundled_request_prompt_refresh_requires_ownership(tmp_path, monkeypatch):
    import persistence_assembly

    home = tmp_path / "home"
    home.mkdir()
    _seed_store(home)
    host = HostSessions(_ctx("bundled"), lambda: home)

    foreign_store = _FakePersistence(owned={"owned-session"})
    monkeypatch.setattr(
        persistence_assembly, "open_persistence", lambda _scope: foreign_store
    )
    assert host.request_prompt_refresh("foreign-session") == 0
    assert foreign_store.refreshed == []
    assert foreign_store.closed is True

    owned_store = _FakePersistence(owned={"owned-session"})
    monkeypatch.setattr(
        persistence_assembly, "open_persistence", lambda _scope: owned_store
    )
    assert host.request_prompt_refresh("owned-session") == 7
    assert owned_store.refreshed == ["owned-session"]
    assert owned_store.closed is True


def _seed_sibling_store(home):
    from persistence.conversation.sessions import NewSession
    from persistence.core.identity import SessionId
    from persistence_assembly import open_persistence, profile_scope

    home.mkdir(parents=True, exist_ok=True)
    store = open_persistence(profile_scope(home=home), eager=True)
    try:
        store.sessions.create(NewSession(session_id=SessionId("root"), source="cli"))
        store.sessions.end(SessionId("root"), "compression")
        store.sessions.create(
            NewSession(
                session_id=SessionId("tip"),
                parent_session_id=SessionId("root"),
                source="cli",
            )
        )
    finally:
        store.close()


def test_host_sessions_sibling_chains_reads_other_profile_readonly(tmp_path):
    sibling = tmp_path / "profiles" / "sibling"
    _seed_sibling_store(sibling)
    host = HostSessions(_ctx("bundled"), lambda: tmp_path)
    assert host.sibling_chains(sibling, ["root"]) == {
        "root": "root",
        "tip": "root",
    }
    missing = tmp_path / "profiles" / "missing"
    assert host.sibling_chains(str(missing), ["root"]) == {}
    assert not (missing / "state.db").exists()


def test_host_sessions_sibling_chains_accepts_host_root_from_named_profile(tmp_path):
    _seed_sibling_store(tmp_path)
    caller = tmp_path / "profiles" / "caller"
    caller.mkdir(parents=True)
    host = HostSessions(_ctx("bundled"), lambda: caller)
    assert host.sibling_chains(tmp_path, ["root"]) == {
        "root": "root",
        "tip": "root",
    }


def test_host_sessions_sibling_chains_rejects_out_of_bounds_targets(tmp_path, monkeypatch):
    import persistence_assembly

    root = tmp_path / "root"
    outside = tmp_path / "outside" / "sibling"
    _seed_sibling_store(root / "profiles" / "sibling")
    _seed_sibling_store(outside)
    _seed_sibling_store(root / "profiles" / "real")
    caller = root / "profiles" / "caller"
    caller.mkdir(parents=True)
    link = root / "profiles" / "link"
    link.symlink_to(root / "profiles" / "sibling", target_is_directory=True)
    symlinked_profiles_root = tmp_path / "symlinked-root"
    symlinked_profiles_root.mkdir()
    external_profiles = tmp_path / "external-profiles"
    _seed_sibling_store(external_profiles / "sibling")
    (symlinked_profiles_root / "profiles").symlink_to(external_profiles, target_is_directory=True)

    opened: list[object] = []
    real_reader = persistence_assembly.open_persistence_reader

    def recording_reader(target, *args, **kwargs):
        opened.append(target)
        return real_reader(target, *args, **kwargs)

    monkeypatch.setattr(persistence_assembly, "open_persistence_reader", recording_reader)

    host = HostSessions(_ctx("bundled"), lambda: caller)
    invalid_targets = [
        link,
        outside,
        root / "profiles" / ".." / "profiles" / "sibling",
        root / "profiles" / "sibling" / "state.db",
        root / "profiles" / "real" / "state.db",
        root / "profiles" / "missing",
        symlinked_profiles_root / "profiles" / "sibling",
    ]
    for target in invalid_targets:
        assert host.sibling_chains(target, ["root"]) == {}, target
    assert opened == []
    assert host.sibling_chains(root / "profiles" / "sibling", ["root"]) == {
        "root": "root",
        "tip": "root",
    }
    assert len(opened) == 1
