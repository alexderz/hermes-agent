"""Sidebar state merges sibling profiles only when multiplex is explicitly on."""

from __future__ import annotations

import pytest

from hermes_constants import (
    get_hermes_home,
    reset_hermes_home_override,
    set_hermes_home_override,
)
from hermes_plugins.session_roles import service
from hermes_plugins.session_roles.icons import save_icon
from hermes_plugins.session_roles.lineage import open_profile_persistence
from hermes_plugins.session_roles.store import explicit_entry, put_assignment, write_role_file

from helpers import compression_pair, create_session

HOUSE = "M1 1h4z"
SCOUT = "M2 2h3z"


def _write_config(home, body: str | None) -> None:
    if body is None:
        return
    (home / "config.yaml").write_text(body, encoding="utf-8")


def _enable(home) -> None:
    _write_config(home, "gateway:\n  multiplex_profiles: true\n")


def _seed_chief(color: str, session_id: str, *, tip: str | None = None) -> None:
    write_role_file("chief", "Lead the work.")
    save_icon("chief", {"paths": [HOUSE], "circles": [], "color": color})
    handle = open_profile_persistence()
    try:
        if tip:
            compression_pair(handle, root=session_id, tip=tip)
        else:
            create_session(handle, session_id)
    finally:
        handle.close()
    put_assignment(session_id, explicit_entry("chief"))


def _seed_peer(home, session_id: str, *, tip: str, color: str = "teal") -> None:
    peer = home / "profiles" / "peer"
    peer.mkdir(parents=True)
    token = set_hermes_home_override(str(peer))
    try:
        _seed_chief(color, session_id, tip=tip)
        write_role_file("scout", "Look around.")
        save_icon("scout", {"paths": [SCOUT], "circles": [], "color": "rose"})
    finally:
        reset_hermes_home_override(token)


def test_multiplex_merges_sibling_icon_and_segments(hermes_home):
    _enable(hermes_home)
    _seed_chief("amethyst", "launch-chat")
    _seed_peer(hermes_home, "peer-root", tip="peer-tip")
    empty = hermes_home / "profiles" / "empty"
    empty.mkdir()
    (empty / "notes.txt").write_text("no assignments\n", encoding="utf-8")

    state = service.build_state()

    peer = state["assignments"]["peer-root"]
    assert peer["role"] == "chief"
    assert peer["source"] == "explicit"
    assert peer["icon"]["color"] == "teal"
    assert peer["icon"]["source"] == "custom"
    assert peer["profile"] == "peer"
    assert state["active_segment_to_root"]["peer-tip"] == "peer-root"
    assert state["active_segment_to_root"]["peer-root"] == "peer-root"
    assert "profile" not in state["assignments"]["launch-chat"]
    assert "icon" not in state["assignments"]["launch-chat"]
    roles = {item["name"]: item for item in state["roles"]}
    assert set(roles) == {"chief"}
    assert roles["chief"]["icon"]["color"] == "amethyst"
    assert "scout" not in state["assignments"]


@pytest.mark.parametrize(
    "body",
    [
        None,
        "gateway:\n  multiplex_profiles: false\n",
        "gateway:\n  other: 1\n",
        "gateway: [\n",
        "not-a-mapping\n",
    ],
)
def test_siblings_stay_local_unless_multiplex_is_on(hermes_home, body):
    _write_config(hermes_home, body)
    _seed_chief("amethyst", "launch-chat")
    _seed_peer(hermes_home, "peer-root", tip="peer-tip")

    state = service.build_state()

    assert "peer-root" not in state["assignments"]
    assert "peer-tip" not in state["active_segment_to_root"]
    assert set(state["assignments"]) == {"launch-chat"}
    assert {item["name"] for item in state["roles"]} == {"chief"}


def test_launch_assignment_is_never_overwritten(hermes_home):
    _enable(hermes_home)
    _seed_chief("amethyst", "shared-chat")
    before = service.build_state()
    launch_segment = before["active_segment_to_root"]["shared-chat"]
    _seed_peer(hermes_home, "shared-chat", tip="peer-tip", color="teal")

    state = service.build_state()

    shared = state["assignments"]["shared-chat"]
    assert shared["role"] == "chief"
    assert shared == before["assignments"]["shared-chat"]
    assert "profile" not in shared
    assert "icon" not in shared
    assert state["active_segment_to_root"]["shared-chat"] == launch_segment
    assert state["active_segment_to_root"]["peer-tip"] == "shared-chat"
    roles = {item["name"]: item for item in state["roles"]}
    assert roles["chief"]["icon"]["color"] == "amethyst"
    assert "scout" not in roles


def test_symlink_profile_is_not_merged(hermes_home, tmp_path):
    _enable(hermes_home)
    _seed_chief("amethyst", "launch-chat")
    outside = tmp_path / "outside-peer"
    outside.mkdir()
    token = set_hermes_home_override(str(outside))
    try:
        _seed_chief("teal", "outside-chat", tip="outside-tip")
    finally:
        reset_hermes_home_override(token)
    profiles = hermes_home / "profiles"
    profiles.mkdir()
    (profiles / "peer").symlink_to(outside, target_is_directory=True)

    state = service.build_state()

    assert "outside-chat" not in state["assignments"]
    assert set(state["assignments"]) == {"launch-chat"}


def test_broken_sibling_does_not_hide_a_healthy_one(hermes_home, monkeypatch):
    _enable(hermes_home)
    _seed_chief("amethyst", "launch-chat")
    _seed_peer(hermes_home, "peer-root", tip="peer-tip")
    broken = hermes_home / "profiles" / "broken"
    marker = broken / "plugin-data" / "session-roles"
    marker.mkdir(parents=True)
    (marker / "assignments.json").write_text(
        '{"schema_version": 1, "assignments": {}}\n',
        encoding="utf-8",
    )
    real = service._build_single_home_state

    def flaky():
        if get_hermes_home().name == "broken":
            raise RuntimeError("unreadable profile")
        return real()

    monkeypatch.setattr(service, "_build_single_home_state", flaky)

    state = service.build_state()

    assert state["assignments"]["peer-root"]["icon"]["color"] == "teal"
    assert state["assignments"]["peer-root"]["profile"] == "peer"
    assert "profile" not in state["assignments"]["launch-chat"]
    assert {item["name"] for item in state["roles"]} == {"chief"}
