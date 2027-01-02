"""Fixtures for the ported Projects role behavior tests."""

from __future__ import annotations

import pytest

from plugins.projects.roles_store import role_scope

from tests.plugins.projects.roles_support import DbSessions, open_profile_persistence

_ACTIVE_DB = {"db": None, "sessions": None}


@pytest.fixture
def hermes_home(tmp_path, monkeypatch):
    """Point profile storage at a disposable directory and bind the role scope."""
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override

    home = tmp_path / "hermes-home"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.delenv("GATEWAY_MULTIPLEX_PROFILES", raising=False)
    token = set_hermes_home_override(home)
    handle = open_profile_persistence(home)
    sessions = DbSessions(handle)
    events: list[tuple[str, dict]] = []
    _ACTIVE_DB["db"] = handle
    _ACTIVE_DB["sessions"] = sessions
    try:
        with role_scope(
            home / "plugin-data" / "projects",
            home,
            sessions=sessions,
            emit=lambda event, payload: events.append((event, payload)),
        ):
            yield home
    finally:
        _ACTIVE_DB["db"] = None
        _ACTIVE_DB["sessions"] = None
        handle.close()
        reset_hermes_home_override(token)


@pytest.fixture
def db(hermes_home):
    handle = _ACTIVE_DB["db"]
    try:
        yield handle
    finally:
        pass


@pytest.fixture
def sessions(hermes_home):
    return _ACTIVE_DB["sessions"]


@pytest.fixture
def role_db(hermes_home):
    """The role-scope persistence handle even when a test already uses ``db``."""
    return _ACTIVE_DB["db"]
