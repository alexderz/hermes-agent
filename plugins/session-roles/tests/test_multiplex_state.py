"""Sidebar state merges sibling profiles only when the host gateway multiplexes.

The reader is ``default_gateway_multiplexes`` on the active home's host root:
a live ``served_profiles`` record, else an explicit flag. An unset flag stays
off. A retired explicit false is on, matching that reader.
"""

from __future__ import annotations

import pytest

from hermes_constants import (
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


def _mark_live(home) -> None:
    marker = home / "config.yaml"
    if not marker.exists():
        marker.write_text("{}\n", encoding="utf-8")


def _seed_peer(home, session_id: str, *, tip: str, color: str = "teal") -> None:
    peer = home / "profiles" / "peer"
    peer.mkdir(parents=True)
    _mark_live(peer)
    token = set_hermes_home_override(str(peer))
    try:
        _seed_chief(color, session_id, tip=tip)
        write_role_file("scout", "Look around.")
        save_icon("scout", {"paths": [SCOUT], "circles": [], "color": "rose"})
    finally:
        reset_hermes_home_override(token)


def _seed_named(root, name: str, session_id: str, *, tip: str, color: str) -> None:
    home = root / "profiles" / name
    home.mkdir(parents=True)
    _mark_live(home)
    token = set_hermes_home_override(str(home))
    try:
        _seed_chief(color, session_id, tip=tip)
    finally:
        reset_hermes_home_override(token)


def _activate(home):
    return set_hermes_home_override(str(home))


def test_multiplex_merges_sibling_icon_and_segments(hermes_home):
    _enable(hermes_home)
    _seed_chief("amethyst", "launch-chat")
    _seed_peer(hermes_home, "peer-root", tip="peer-tip")
    empty = hermes_home / "profiles" / "empty"
    empty.mkdir()
    (empty / "notes.txt").write_text("no assignments\n", encoding="utf-8")
    ghost = hermes_home / "profiles" / "ghost"
    ghost_marker = ghost / "plugin-data" / "session-roles"
    ghost_marker.mkdir(parents=True)
    (ghost_marker / "assignments.json").write_text(
        '{"schema_version": 1, "assignments": {"ghost-chat": {"role": "chief", "source": "explicit"}}}\n',
        encoding="utf-8",
    )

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
    assert "ghost-chat" not in state["assignments"]


@pytest.mark.parametrize(
    "body",
    [
        None,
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
    (broken / "config.yaml").write_text("{}\n", encoding="utf-8")
    (marker / "assignments.json").write_text(
        '{"schema_version": 1, "assignments": {}}\n',
        encoding="utf-8",
    )
    real = service._read_sibling_state

    def flaky(home):
        if home.name == "broken":
            raise RuntimeError("unreadable profile")
        return real(home)

    monkeypatch.setattr(service, "_read_sibling_state", flaky)

    state = service.build_state()

    assert state["assignments"]["peer-root"]["icon"]["color"] == "teal"
    assert state["assignments"]["peer-root"]["profile"] == "peer"
    assert "profile" not in state["assignments"]["launch-chat"]
    assert {item["name"] for item in state["roles"]} == {"chief"}


def test_named_profile_merges_default_root_and_live_sibling(hermes_home, monkeypatch, tmp_path):
    _enable(hermes_home)
    _seed_chief("amethyst", "root-chat", tip="root-tip")
    _seed_peer(hermes_home, "peer-chat", tip="peer-tip", color="teal")
    _seed_named(hermes_home, "other", "other-chat", tip="other-tip", color="rose")
    # Process env names an unrelated home. Sibling discovery must follow the
    # active home, not that env and not the account default.
    decoy = tmp_path / "unrelated-home"
    decoy.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(decoy))
    token = _activate(hermes_home / "profiles" / "peer")
    try:
        state = service.build_state()
    finally:
        reset_hermes_home_override(token)

    default = state["assignments"]["root-chat"]
    assert default["role"] == "chief"
    assert default["profile"] == "default"
    assert default["icon"]["color"] == "amethyst"
    assert default["icon"]["source"] == "custom"
    other = state["assignments"]["other-chat"]
    assert other["profile"] == "other"
    assert other["icon"]["color"] == "rose"
    assert "profile" not in state["assignments"]["peer-chat"]
    assert "icon" not in state["assignments"]["peer-chat"]
    assert state["active_segment_to_root"]["root-tip"] == "root-chat"
    assert state["active_segment_to_root"]["other-tip"] == "other-chat"
    assert state["active_segment_to_root"]["peer-tip"] == "peer-chat"
    roles = {item["name"]: item for item in state["roles"]}
    assert set(roles) == {"chief", "scout"}
    assert roles["chief"]["icon"]["color"] == "teal"


def test_named_profile_stays_local_when_multiplex_is_off(hermes_home):
    _seed_chief("amethyst", "root-chat", tip="root-tip")
    _seed_peer(hermes_home, "peer-chat", tip="peer-tip")
    _seed_named(hermes_home, "other", "other-chat", tip="other-tip", color="rose")
    token = _activate(hermes_home / "profiles" / "peer")
    try:
        state = service.build_state()
    finally:
        reset_hermes_home_override(token)

    assert set(state["assignments"]) == {"peer-chat"}
    assert "root-tip" not in state["active_segment_to_root"]
    assert "other-chat" not in state["assignments"]
    assert {item["name"] for item in state["roles"]} == {"chief", "scout"}


def test_retired_explicit_false_still_merges(hermes_home):
    _write_config(hermes_home, "gateway:\n  multiplex_profiles: false\n")
    _seed_chief("amethyst", "launch-chat")
    _seed_peer(hermes_home, "peer-root", tip="peer-tip")

    state = service.build_state()

    assert state["assignments"]["peer-root"]["profile"] == "peer"
    assert state["assignments"]["peer-root"]["icon"]["color"] == "teal"
    assert {item["name"] for item in state["roles"]} == {"chief"}


def test_dot_prefixed_staging_dir_cannot_beat_the_live_profile(hermes_home):
    _enable(hermes_home)
    _seed_chief("amethyst", "launch-chat")
    _seed_peer(hermes_home, "peer-root", tip="peer-tip", color="teal")
    staging = hermes_home / "profiles" / ".peer.staging-999"
    staging.mkdir()
    _mark_live(staging)
    token = _activate(staging)
    try:
        _seed_chief("rose", "peer-root", tip="staging-tip")
        handle = open_profile_persistence()
        try:
            create_session(handle, "staging-only")
        finally:
            handle.close()
        put_assignment("staging-only", explicit_entry("chief"))
    finally:
        reset_hermes_home_override(token)

    state = service.build_state()

    peer = state["assignments"]["peer-root"]
    assert peer["profile"] == "peer"
    assert peer["icon"]["color"] == "teal"
    assert "staging-only" not in state["assignments"]
    assert "staging-tip" not in state["active_segment_to_root"]
    assert {item["name"] for item in state["roles"]} == {"chief"}


def test_named_active_home_wins_a_colliding_sibling_assignment(hermes_home):
    _enable(hermes_home)
    _seed_chief("amethyst", "shared-chat", tip="root-tip")
    _seed_peer(hermes_home, "shared-chat", tip="peer-tip", color="teal")
    token = _activate(hermes_home / "profiles" / "peer")
    try:
        before = service._build_single_home_state()
        state = service.build_state()
    finally:
        reset_hermes_home_override(token)

    shared = state["assignments"]["shared-chat"]
    assert shared == before["assignments"]["shared-chat"]
    assert "profile" not in shared
    assert "icon" not in shared
    assert state["active_segment_to_root"]["shared-chat"] == before["active_segment_to_root"]["shared-chat"]
    assert state["active_segment_to_root"]["root-tip"] == "shared-chat"
    roles = {item["name"]: item for item in state["roles"]}
    assert roles["chief"]["icon"]["color"] == "teal"
    assert "scout" in roles
    assert set(roles) == {"chief", "scout"}


def _snapshot(root):
    return {path.relative_to(root).as_posix() for path in root.rglob("*")}


def _created_sidecar(names) -> bool:
    for name in names:
        base = name.rsplit("/", 1)[-1]
        if (
            base in {"state.db", "state.db-wal", "state.db-shm"}
            or base.endswith(".lock")
            or base.endswith("-wal")
            or base.endswith("-shm")
        ):
            return True
    return False


def test_sibling_read_creates_no_files(hermes_home):
    _enable(hermes_home)
    _seed_chief("amethyst", "launch-chat")
    peer = hermes_home / "profiles" / "peer"
    peer.mkdir(parents=True)
    _mark_live(peer)
    data = peer / "plugin-data" / "session-roles"
    (data / "roles").mkdir(parents=True)
    (data / "assignments.json").write_text(
        '{"schema_version": 1, "assignments": {'
        '"quiet-chat": {"role": "chief", "source": "explicit"}}}\n',
        encoding="utf-8",
    )
    (data / "roles" / "chief.md").write_text("Lead the work.\n", encoding="utf-8")
    (data / "role-meta.json").write_text(
        '{"schema_version": 1, "icons": {"chief": {"paths": ["'
        + HOUSE
        + '"], "circles": [], "color": "teal"}}}\n',
        encoding="utf-8",
    )
    before = _snapshot(peer)
    assert not _created_sidecar(before)

    state = service.build_state()

    after = _snapshot(peer)
    assert after == before
    assert not _created_sidecar(after - before)
    quiet = state["assignments"]["quiet-chat"]
    assert quiet["role"] == "chief"
    assert quiet["profile"] == "peer"
    assert quiet["icon"]["color"] == "teal"
    assert quiet["icon"]["source"] == "custom"
    assert quiet["invalid_reason"] is None
    assert "quiet-chat" not in state["active_segment_to_root"]
    assert {item["name"] for item in state["roles"]} == {"chief"}
