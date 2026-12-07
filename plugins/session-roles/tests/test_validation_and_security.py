"""SRL-05: loud validation, symlink safety, modes, and profile isolation."""

from __future__ import annotations

import os
import stat
import threading

import pytest

from hermes_constants import reset_hermes_home_override, set_hermes_home_override
from hermes_plugins.session_roles.commands import handle_role_command, show_current
from hermes_plugins.session_roles.resolver import render_section
from hermes_plugins.session_roles.service import build_state
from hermes_plugins.session_roles.store import (
    MARKER_START,
    RoleError,
    RoleTooLargeError,
    RoleValidationError,
    assignments_path,
    inspect_role_body,
    list_role_names,
    plugin_root,
    put_assignment,
    read_role,
    roles_dir,
    validate_role_name,
    write_role_file,
)

from helpers import create_session


def test_names_are_canonical_and_reserved():
    assert validate_role_name(" FOO ") == "foo"
    with pytest.raises(RoleValidationError, match="reserved"):
        validate_role_name("icon")
    for reserved in ("remove", "clear", "none"):
        with pytest.raises(RoleValidationError, match="reserved"):
            validate_role_name(reserved)
    with pytest.raises(RoleValidationError, match="invalid"):
        validate_role_name("../etc/passwd")
    with pytest.raises(RoleValidationError):
        validate_role_name("-leading")
    assert len(validate_role_name("a" * 48)) == 48
    with pytest.raises(RoleValidationError):
        validate_role_name("a" * 49)


def test_write_refuses_empty_marker_and_ceiling_before_disk():
    with pytest.raises(RoleValidationError, match="empty and was not saved"):
        write_role_file("orchestrator", "   ")
    with pytest.raises(RoleValidationError, match="plugin section marker"):
        write_role_file("orchestrator", f"hello\n{MARKER_START} -->")
    body = "x" * 4156
    inspection = inspect_role_body("orchestrator", body)
    assert inspection.rendered_chars == 4186
    with pytest.raises(
        RoleTooLargeError, match="exceeding the 4,000-char ceiling by 186"
    ) as caught:
        write_role_file("orchestrator", body)
    assert "nothing was saved" in str(caught.value)
    assert not (roles_dir() / "orchestrator.md").exists()


def test_external_edit_is_invalid_and_not_injected(db):
    session_id = create_session(db, "chat")
    write_role_file("project-owner", "short role")
    path = roles_dir() / "project-owner.md"
    path.write_text("y" * 4155, encoding="utf-8")
    inspection = read_role("project-owner")
    assert inspection.valid is False
    assert "+186" in (inspection.invalid_reason or "")
    put_assignment(
        session_id, {"role": "project-owner", "source": "explicit", "updated_at": 1}
    )
    assert (
        render_section({"session_id": session_id, "conversation_id": session_id}) == ""
    )
    shown = show_current(session_id)
    assert shown.startswith(
        "Role: project-owner (source: explicit) — INVALID (not injected): rendered section is "
        "4,186 chars (body 4,155 + header 31) > 4,000 max (+186 chars)."
    )
    listing = handle_role_command("list", session_id=session_id)
    assert "INVALID:" in listing
    state = build_state()
    role = next(item for item in state["roles"] if item["name"] == "project-owner")
    assert role["valid"] is False
    assert role["invalid_reason"]
    assert state["assignments"][session_id]["invalid_reason"] == role["invalid_reason"]


def test_modes_symlink_rejection_and_corrupt_assignments(tmp_path, db):
    write_role_file("reviewer", "Look closely.")
    role_file = roles_dir() / "reviewer.md"
    assert stat.S_IMODE(role_file.stat().st_mode) == 0o600
    assert stat.S_IMODE(plugin_root().stat().st_mode) == 0o700
    assert stat.S_IMODE(roles_dir().stat().st_mode) == 0o700
    outside = tmp_path / "outside.md"
    outside.write_text("stolen", encoding="utf-8")
    role_file.unlink()
    role_file.symlink_to(outside)
    linked = read_role("reviewer")
    assert linked.valid is False
    assert linked.invalid_reason == "role file is not a regular file"
    assert outside.read_text(encoding="utf-8-sig") == "stolen"

    roles = roles_dir()
    roles_target = tmp_path / "roles-elsewhere"
    roles_target.mkdir()
    for entry in list(roles.iterdir()):
        entry.unlink()
    roles.rmdir()
    roles.symlink_to(roles_target, target_is_directory=True)
    with pytest.raises(RoleError, match="real directory"):
        write_role_file("reviewer", "again")

    reset = plugin_root()
    if roles.is_symlink():
        roles.unlink()
    roles.mkdir(mode=0o700)
    os.chmod(roles, 0o700)
    write_role_file("reviewer", "again")
    target = tmp_path / "assignments-outside.json"
    target.write_text(
        '{"schema_version": 1, "assignments": {"victim": {"role": "x"}}}',
        encoding="utf-8",
    )
    path = assignments_path()
    if path.exists() or path.is_symlink():
        path.unlink()
    path.symlink_to(target)
    put_assignment("chat", {"role": "reviewer", "source": "explicit", "updated_at": 1})
    assert path.is_symlink() is False
    assert "victim" in target.read_text(encoding="utf-8-sig")
    assert "chat" not in target.read_text(encoding="utf-8-sig")
    path.write_text("{", encoding="utf-8")
    os.chmod(path, 0o600)
    from hermes_plugins.session_roles.store import assignment_map

    assert assignment_map() == {}
    assert render_section({"session_id": "chat"}) == ""
    assert reset.is_dir()


def test_concurrent_writes_stay_regular_files():
    errors = []

    def worker(index):
        try:
            write_role_file(f"role{index}", f"body {index}")
        except Exception as exc:  # pragma: no cover - failure is asserted below
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(index,)) for index in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert errors == []
    assert list_role_names() == [f"role{index}" for index in range(6)]
    for index in range(6):
        path = roles_dir() / f"role{index}.md"
        assert path.is_file() and not path.is_symlink()
        assert read_role(f"role{index}").body == f"body {index}"


def test_two_profiles_do_not_share_roles(tmp_path, hermes_home):
    write_role_file("reviewer", "profile a")
    other = tmp_path / "profile-b"
    other.mkdir()
    token = set_hermes_home_override(other)
    try:
        assert list_role_names() == []
        write_role_file("other", "profile b")
        assert list_role_names() == ["other"]
    finally:
        reset_hermes_home_override(token)
    assert list_role_names() == ["reviewer"]
    assert read_role("reviewer").body == "profile a"


def test_oversized_read_cap(db):
    write_role_file("reviewer", "ok")
    path = roles_dir() / "reviewer.md"
    path.write_bytes(b"z" * (256 * 1024 + 1))
    inspection = read_role("reviewer")
    assert inspection.invalid_reason == "role file exceeds the read cap"
    session_id = create_session(db, "chat")
    put_assignment(
        session_id, {"role": "reviewer", "source": "explicit", "updated_at": 1}
    )
    assert (
        render_section({"session_id": session_id, "conversation_id": session_id}) == ""
    )
