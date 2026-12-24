"""SRL-02: show/list math, starter roles, and the hermes role CLI."""

from __future__ import annotations

import argparse
import json

from hermes_plugins.session_roles.commands import (
    format_list,
    run_cli,
    setup_cli,
    show_current,
)
from hermes_plugins.session_roles.service import seed_starter_roles
from hermes_plugins.session_roles.store import read_role, roles_dir

from helpers import create_session


def _run(argv):
    parser = argparse.ArgumentParser(prog="hermes")
    setup_cli(parser)
    return parser.parse_args(argv)


def test_seed_installs_measured_starters_without_clobber(capsys):
    first = seed_starter_roles()
    assert first["written"] == ["chief", "manager", "owner", "worker"]
    owner = read_role("owner")
    manager = read_role("manager")
    worker = read_role("worker")
    assert (
        owner.body_chars,
        owner.header_chars,
        owner.rendered_chars,
        owner.max_body_chars,
    ) == (
        3711,
        23,
        3734,
        3977,
    )
    assert (
        manager.body_chars,
        manager.header_chars,
        manager.rendered_chars,
        manager.max_body_chars,
    ) == (
        2781,
        25,
        2806,
        3975,
    )
    assert (
        worker.body_chars,
        worker.header_chars,
        worker.rendered_chars,
        worker.max_body_chars,
    ) == (
        1033,
        24,
        1057,
        3976,
    )
    assert owner.body.startswith("You are the persistent **Project Owner**")
    assert manager.body.startswith("You are the **Workstream Manager**")
    assert worker.body.startswith("You are a **Worker**")
    for role in (owner, manager, worker):
        assert "Keep global memory cross-project." in role.body
    chief = read_role("chief")
    assert (
        chief.body_chars,
        chief.header_chars,
        chief.rendered_chars,
        chief.max_body_chars,
    ) == (
        2923,
        23,
        2946,
        3977,
    )
    assert chief.body.startswith("You are the persistent, agent-wide **Chief of Staff**")
    assert "your personal diary vault" in chief.body
    second = seed_starter_roles()
    assert second["written"] == []
    assert second["skipped"] == ["chief", "manager", "owner", "worker"]
    assert run_cli(_run(["seed"])) == 0
    captured = capsys.readouterr()
    assert "Left existing" in f"{captured.out}{captured.err}"
    forced = seed_starter_roles(force=True)
    assert forced["written"] == ["chief", "manager", "owner", "worker"]
    assert (roles_dir() / "owner.md").is_file()
    assert (roles_dir() / "manager.md").is_file()
    assert (roles_dir() / "worker.md").is_file()
    assert (roles_dir() / "chief.md").is_file()


def test_show_and_list_include_budget_and_active_marker(db, capsys):
    seed_starter_roles()
    session_id = create_session(db, "chat")
    assert run_cli(_run(["set", session_id, "owner"])) == 0
    assert "active on Turn 1" in capsys.readouterr().out
    shown = show_current(session_id)
    assert "3,711 body + 23 header = 3,734 / 4,000 chars (max body: 3,977)" in shown
    assert "Icon: builtin teal" in shown
    listing = format_list(session_id)
    assert "owner" in listing and "← active" in listing
    assert "headroom 266" in listing
    assert "sessions 1" in listing
    assert run_cli(_run(["list"])) == 0
    table = capsys.readouterr().out
    assert table.splitlines()[0] == "ROLE  CHARS  SESSIONS  STATUS"
    assert "owner  3,711  1  ok" in table
    assert run_cli(_run(["show", "manager", "--json"])) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["rendered_chars"] == 2806
    assert payload["valid"] is True


def test_cli_write_and_missing_session(tmp_path, capsys, db):
    body = tmp_path / "reviewer.md"
    body.write_text("Look closely.\n", encoding="utf-8")
    assert (
        run_cli(_run(["write", "reviewer", "--file", str(body), "--no-auto-icon"])) == 0
    )
    message = capsys.readouterr().out
    assert message.startswith("Updated reviewer (13 / 3,974 body chars; 39 / 4,000")
    assert "0 active sessions" in message
    code = run_cli(_run(["set", "missing-title", "reviewer"]))
    assert code == 1
    assert "No session matches 'missing-title'." in capsys.readouterr().out


def test_fresh_list_empty_state(capsys):
    assert run_cli(_run(["list"])) == 0
    from hermes_plugins.session_roles.store import display_roles_dir

    assert (
        capsys.readouterr().out.strip()
        == f"No roles defined yet in {display_roles_dir()}."
    )
