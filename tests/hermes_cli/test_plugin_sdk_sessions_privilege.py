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
    for source in ("user", "entrypoint", "catalog", "", None):
        host = HostSessions(_ctx(source), lambda: home)
        with pytest.raises(PermissionError):
            host.create_session(title="Nope")
        with pytest.raises(PermissionError):
            host.request_prompt_refresh("sess-1")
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


def test_host_sessions_sibling_chains_reads_other_profile_readonly(tmp_path):
    from persistence.conversation.sessions import NewSession
    from persistence.core.identity import SessionId
    from persistence_assembly import open_persistence, profile_scope

    sibling = tmp_path / "sibling"
    sibling.mkdir()
    store = open_persistence(profile_scope(home=sibling), eager=True)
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
    host = HostSessions(_ctx("bundled"), lambda: tmp_path)
    assert host.sibling_chains(sibling, ["root"]) == {
        "root": "root",
        "tip": "root",
    }
    missing = tmp_path / "missing"
    missing.mkdir()
    assert host.sibling_chains(missing, ["root"]) == {}
    assert not (missing / "state.db").exists()
