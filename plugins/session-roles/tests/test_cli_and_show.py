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
    assert first["written"] == ["orchestrator", "project-owner"]
    owner = read_role("project-owner")
    orch = read_role("orchestrator")
    assert (
        owner.body_chars,
        owner.header_chars,
        owner.rendered_chars,
        owner.max_body_chars,
    ) == (
        3421,
        31,
        3452,
        3969,
    )
    assert (
        orch.body_chars,
        orch.header_chars,
        orch.rendered_chars,
        orch.max_body_chars,
    ) == (
        2591,
        30,
        2621,
        3970,
    )
    assert owner.body.startswith("You are the persistent **Project Owner**")
    assert orch.body.startswith("You are the **Workstream Orchestrator**")
    second = seed_starter_roles()
    assert second["written"] == []
    assert second["skipped"] == ["orchestrator", "project-owner"]
    assert run_cli(_run(["seed"])) == 0
    captured = capsys.readouterr()
    assert "Left existing" in f"{captured.out}{captured.err}"
    forced = seed_starter_roles(force=True)
    assert forced["written"] == ["orchestrator", "project-owner"]
    assert (roles_dir() / "project-owner.md").is_file()


def test_show_and_list_include_budget_and_active_marker(db, capsys):
    seed_starter_roles()
    session_id = create_session(db, "chat")
    assert run_cli(_run(["set", session_id, "project-owner"])) == 0
    assert "active on Turn 1" in capsys.readouterr().out
    shown = show_current(session_id)
    assert "3,421 body + 31 header = 3,452 / 4,000 chars (max body: 3,969)" in shown
    assert "Icon: builtin teal" in shown
    listing = format_list(session_id)
    assert "project-owner" in listing and "← active" in listing
    assert "headroom 548" in listing
    assert "sessions 1" in listing
    assert run_cli(_run(["list"])) == 0
    table = capsys.readouterr().out
    assert table.splitlines()[0] == "ROLE  CHARS  SESSIONS  STATUS"
    assert "project-owner  3,421  1  ok" in table
    assert run_cli(_run(["show", "orchestrator", "--json"])) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["rendered_chars"] == 2621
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
