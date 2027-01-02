"""Tests for ``hermes machines`` CLI (add, list, allow, deny, remove, test)."""
from __future__ import annotations

import argparse
import json
import os
import subprocess

import pytest

from hermes_cli import gateway_connections as store
from hermes_cli.gateway_connections_normalize import ConnectionStoreError
from hermes_cli.gateway_connections_ssh_transport import SshResult
from hermes_cli.machines_cmd import machines_command, parse_ssh_target, probe_ssh_machine, register_cli


def _run_cli(argv: list[str], capsys) -> tuple[int, str, str]:
    parser = argparse.ArgumentParser()
    register_cli(parser)
    args = parser.parse_args(argv)
    rc = 0
    try:
        machines_command(args)
    except SystemExit as exc:
        rc = int(exc.code) if isinstance(exc.code, int) else 1
    cap = capsys.readouterr()
    return rc, cap.out, cap.err


def test_parse_ssh_target_handles_url_alias_and_rejects_bad_inputs():
    assert parse_ssh_target("ssh://alice@devbox.lan:2222") == {"host": "devbox.lan", "user": "alice", "port": 2222}
    assert parse_ssh_target("ssh://devbox") == {"host": "devbox"}
    assert parse_ssh_target("alice@devbox", explicit_port=2200) == {"host": "devbox", "user": "alice", "port": 2200}

    with pytest.raises(ConnectionStoreError):
        parse_ssh_target("https://devbox.lan")
    with pytest.raises(ConnectionStoreError):
        parse_ssh_target("ssh://alice:secret@devbox.lan")
    with pytest.raises(ConnectionStoreError):
        parse_ssh_target("ssh://devbox.lan/some/path")
    with pytest.raises(ConnectionStoreError):
        parse_ssh_target("alice@box:70000")
    with pytest.raises(ConnectionStoreError):
        parse_ssh_target("alice@box", explicit_port=70000)
    with pytest.raises(ConnectionStoreError):
        parse_ssh_target("alice@box", explicit_port=-1)
    with pytest.raises(ConnectionStoreError):
        parse_ssh_target("ssh://[::1")


def test_machines_add_list_allow_deny_remove_roundtrip(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))

    rc, out, _ = _run_cli(["add", "Devbox", "ssh://alice@devbox.lan:2222", "--no-test", "--json"], capsys)
    assert rc == 0
    added = json.loads(out)["saved"]
    assert added["id"] == "devbox"
    assert added["agentExec"] is True
    assert added["host"] == "devbox.lan"
    assert added["user"] == "alice"
    assert added["port"] == 2222

    rc, out, _ = _run_cli(["list", "--json"], capsys)
    assert rc == 0
    listed = json.loads(out)["machines"]
    row = next(m for m in listed if m["id"] == "devbox")
    assert row["agent_exec"] is True
    assert row["target"] == "ssh://alice@devbox.lan:2222"

    rc, out, _ = _run_cli(["deny", "Devbox", "--json"], capsys)
    assert rc == 0
    assert json.loads(out)["agent_exec"] is False
    conn = store.find_connection("devbox")
    assert conn is not None and conn.get("agentExec") is None

    rc, out, _ = _run_cli(["allow", "devbox", "--json"], capsys)
    assert rc == 0
    assert json.loads(out)["agent_exec"] is True
    conn = store.find_connection("devbox")
    assert conn is not None and conn.get("agentExec") is True

    rc, out, _ = _run_cli(["remove", "Devbox", "--json"], capsys)
    assert rc == 0
    assert json.loads(out)["removed"] == "devbox"
    assert store.find_connection("devbox") is None


def test_machines_rejects_reserved_device_id_and_local_removal(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))

    rc, out, _ = _run_cli(["add", "user", "ssh://devbox.lan", "--no-test", "--json"], capsys)
    assert rc == 1
    assert "reserved" in json.loads(out)["error"]
    assert store.find_connection("user") is None

    rc, out, _ = _run_cli(["remove", "local", "--json"], capsys)
    assert rc == 1
    assert "cannot be removed" in json.loads(out)["error"]


def _probe_nonce(args: list[str]) -> str:
    import re
    match = re.search(r"HERMES_FACT_([0-9a-f]{16}) ", args[-1])
    assert match, "probe argv must carry a fresh HERMES_FACT_<nonce> marker"
    return match.group(1)


def _nonced_probe(nonce: str, **fields) -> str:
    lines = []
    for key, value in fields.items():
        if key == "gpus":
            lines.extend(f"HERMES_FACT_{nonce} gpu={gpu}" for gpu in value)
        else:
            lines.append(f"HERMES_FACT_{nonce} {key}={value}")
    # Positional junk that must be ignored (a hostile .bashrc / MOTD line).
    return "NOT_A_FACT os=Evil\n" + "\n".join(lines) + "\n"


def test_probe_ssh_machine_classifies_success_and_auth_failure(monkeypatch):
    entry = {"id": "devbox", "label": "Devbox", "kind": "ssh", "host": "devbox.lan", "user": "alice"}
    monkeypatch.setattr("hermes_cli.machines_cmd.resolve_ssh_binary", lambda **_kw: "/usr/bin/ssh")

    def ok_run(_binary, args, **_kw):
        nonce = _probe_nonce(args)
        return SshResult(0, _nonced_probe(nonce, os="Linux", arch="x86_64", hostname="devbox",
                                          hermes_path="/usr/local/bin/hermes"), "")

    monkeypatch.setattr("hermes_cli.machines_cmd.run_ssh", ok_run)
    ok = probe_ssh_machine(entry)
    assert ok["ok"] is True
    assert ok["os"] == "Linux"
    assert ok["arch"] == "x64"
    assert ok["hostname"] == "devbox"
    assert ok["hermes_installed"] is True

    monkeypatch.setattr(
        "hermes_cli.machines_cmd.run_ssh",
        lambda *_a, **_kw: SshResult(255, "", "alice@devbox.lan: Permission denied (publickey)."),
    )
    fail = probe_ssh_machine(entry)
    assert fail["ok"] is False
    assert fail["error_kind"] == "auth-failed"
    assert "BatchMode" in fail["error"]


@pytest.mark.platforms("posix")
def test_probe_reads_facts_past_a_login_shell_greeting(monkeypatch):
    """The remote login shell prints before the probe runs; that text is not the machine's OS."""
    from hermes_cli.machine_facts import _ARCH_NAMES, os_name

    def run_ssh(_binary, args, **_kw):
        done = subprocess.run(["sh", "-c", f"printf 'fish says hi'; {args[-1]}"],
                              capture_output=True, text=True, timeout=60, check=False)
        return SshResult(done.returncode, done.stdout, done.stderr)

    monkeypatch.setattr("hermes_cli.machines_cmd.resolve_ssh_binary", lambda **_kw: "/usr/bin/ssh")
    monkeypatch.setattr("hermes_cli.machines_cmd.run_ssh", run_ssh)
    got = probe_ssh_machine({"id": "devbox", "label": "Devbox", "kind": "ssh", "host": "devbox.lan"})
    assert (got["os"], got["arch"]) == (os_name(os.uname().sysname), _ARCH_NAMES.get(os.uname().machine, os.uname().machine))
def test_probed_facts_and_description_survive_edits_but_facts_never_follow_the_row_to_another_host(
        monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr("hermes_cli.machines_cmd.resolve_ssh_binary", lambda **_kw: "/usr/bin/ssh")

    def spark_run(_binary, args, **_kw):
        nonce = _probe_nonce(args)
        return SshResult(0, _nonced_probe(
            nonce, os="Linux", arch="aarch64", hostname="spark2", hermes_path="",
            username="teknium", home="/home/teknium", cpu="Cortex-X925 + Cortex-A725", cores="20",
            memory_kb="127600748", gpus=["NVIDIA GB10, [N/A]"]), "")

    answers = [spark_run, lambda *_a, **_kw: SshResult(255, "", "Connection refused")]
    monkeypatch.setattr("hermes_cli.machines_cmd.run_ssh", lambda *a, **kw: (answers.pop(0))(*a, **kw))

    rc, out, _ = _run_cli(["add", "spark2", "teknium@10.0.0.2", "--description", "heavy\n\nbuilds", "--json"], capsys)
    assert rc == 0 and json.loads(out)["probe"]["hermes_installed"] is False
    facts = {"os": "Linux", "arch": "arm64", "hostname": "spark2", "username": "teknium", "home": "/home/teknium",
             "cpu": "Cortex-X925 + Cortex-A725", "cores": 20, "memory_gb": 122, "gpus": ["NVIDIA GB10 (shared memory)"]}
    row = store.find_connection("spark2")
    assert row["facts"] == facts and row["description"] == "heavy builds"

    assert _run_cli(["test", "spark2"], capsys)[0] == 1  # unreachable now: the last known facts stay
    assert _run_cli(["deny", "spark2"], capsys)[0] == 0
    assert _run_cli(["describe", "spark2", "night jobs"], capsys)[0] == 0
    row = store.find_connection("spark2")
    assert row["facts"] == facts and row["description"] == "night jobs"

    store.save_connection({"id": "spark2", "kind": "ssh", "label": "spark2", "host": "other@10.0.0.9"})
    row = store.find_connection("spark2")
    assert "facts" not in row and row["description"] == "night jobs"
    store.save_machine_facts({**row, "host": "10.0.0.2"}, facts)  # a probe of the old host landing late
    assert "facts" not in store.find_connection("spark2")


def test_notes_survive_an_older_apps_save_and_never_reach_the_next_machine_of_that_name(monkeypatch, tmp_path, capsys):
    """An older Desktop or Webapp rewrites the registry from the fields it knows, so nothing it would drop may
    live there; and a machine added again under a recycled name starts with no note."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    assert _run_cli(["add", "farm", "me@farm.lan", "--description", "nights only", "--no-test"], capsys)[0] == 0
    store.save_machine_facts(store.find_connection("farm"), {"os": "Linux", "cores": 8})
    on_disk = json.loads(store.store_path().read_text())
    assert not {"description", "facts"} & set(next(c for c in on_disk["connections"] if c["id"] == "farm"))
    store.save_connection({"kind": "ssh", "label": "Other", "host": "other.lan"})
    row = store.find_connection("farm")
    assert (row["description"], row["facts"]["cores"]) == ("nights only", 8)
    # The Webapp edits from whichever answer came last, and sends its description back.
    for answer in (store.set_primary("farm"), store.set_last_used("farm"), store.set_launch_mode("last-used")):
        assert next(c for c in answer["connections"] if c["id"] == "farm")["description"] == "nights only"

    assert _run_cli(["remove", "farm"], capsys)[0] == 0
    assert _run_cli(["add", "farm", "me@farm.lan", "--no-test"], capsys)[0] == 0
    row = store.find_connection("farm")
    assert "description" not in row and "facts" not in row


def test_a_probed_machine_without_hermes_is_tools_only_until_hermes_moves_in(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr("hermes_cli.machines_cmd.resolve_ssh_binary", lambda **_kw: "/usr/bin/ssh")

    def spark_with(marker: str):
        def _run(_binary, args, **_kw):
            nonce = _probe_nonce(args)
            body = _nonced_probe(
                nonce, os="Linux", arch="aarch64", hostname="spark2", hermes_path="",
                username="teknium", home="/home/teknium", cpu="Cortex-X925 + Cortex-A725", cores="20",
                memory_kb="127600748", gpus=["NVIDIA GB10, [N/A]"])
            return SshResult(0, body + f"{marker}\n", "")
        return _run

    answers = [
        spark_with("HERMES_ABSENT"),
        lambda *_a, **_kw: SshResult(255, "", "Connection refused"),
        spark_with("HERMES_PRESENT"),
    ]
    monkeypatch.setattr("hermes_cli.machines_cmd.run_ssh", lambda *a, **kw: (answers.pop(0))(*a, **kw))

    def tools_only() -> bool:
        rows = json.loads(_run_cli(["list", "--json"], capsys)[1])["machines"]
        return next(row for row in rows if row["id"] == "hass")["agent_tools_only"]

    assert _run_cli(["add", "hass", "me@hass.lan"], capsys)[0] == 0
    assert tools_only()
    assert _run_cli(["test", "hass"], capsys)[0] == 1  # unreachable says nothing about Hermes
    assert tools_only()
    store.save_connection({"id": "hass", "kind": "ssh", "label": "hass", "host": "me@other.lan"})
    assert not tools_only()  # another machine was never looked at
    store.save_connection({"id": "hass", "kind": "ssh", "label": "hass", "host": "me@hass.lan"})
    assert _run_cli(["test", "hass"], capsys)[0] == 0
    assert not tools_only()


def test_cli_entrypoint_saves_remote_profile_without_global_profile_collision(monkeypatch, tmp_path, capsys):
    import hermes_cli._early_recovery as early_recovery

    monkeypatch.setattr(early_recovery, "restore_interrupted_pull", lambda *_a, **_k: False)
    from hermes_cli import main as cli_main

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr("sys.argv", [
        "hermes", "machines", "add", "Devbox", "ssh://alice@devbox.lan",
        "--remote-profile", "work", "--no-test", "--json",
    ])
    cli_main.main()
    out = json.loads(capsys.readouterr().out)
    assert out["saved"]["id"] == "devbox"
    assert out["saved"]["remoteProfile"] == "work"
