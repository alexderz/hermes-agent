"""Wave 1A remote-node policy, scope, hardened SSH transport and hardware-facts hardening tests.

Public-repo tests use generic names only: gpu-node, workstation-1, cloud-worker, alice.
"""
from __future__ import annotations

import contextvars
import hashlib
import json
import os
import socket
import stat
import subprocess
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from agent.conversation_loop import _stored_prompt_matches_runtime
from agent.user_device_prompt import (
    CONNECTED_MACHINES_HEADER, DATA_ONLY_FRAMING, agent_user_device_block, connected_machines_block,
    stored_prompt_matches_device)
from hermes_cli import gateway_connections as store
from hermes_cli.gateway_connections_ssh_transport import (
    SshEndpoint, base_ssh_options, build_control_args, build_exec_args, build_master_args,
    build_scrubbed_ssh_env, control_socket_path, forward_spec, hardened_ssh_options, resolve_ssh_binary)
from hermes_cli.machine_facts import (
    _HARDWARE_SUMMARY_MAX, build_probe_script, hardware_summary, new_probe_nonce, parse_probe_output)
from hermes_cli.machines_cmd import probe_ssh_machine
from hermes_cli.gateway_connections_ssh_transport import SshResult
from tools.user_device import remote_policy as rp
from tools.user_device.binding import bind_turn_route, route_for_task, ssh_machine_env_key, unbind_turn_route
from tools.user_device.remote_policy import (
    RemoteNodePolicyError, RemoteNodeScope, current_remote_node_scope, intersect_subagent_machines,
    is_subagent_context, log_remote_action, parse_ssh_g_output, remote_node_scope)

SSH_BIN = "/usr/bin/ssh"
pytestmark = pytest.mark.skipif(not os.access(SSH_BIN, os.X_OK), reason="OpenSSH client required")


def _make_key_and_known_hosts(tmp_path: Path, name: str = "key") -> tuple[Path, Path]:
    key = tmp_path / f"{name}_ed25519"
    key.write_text("dummy-key")
    key.chmod(0o600)
    known = tmp_path / f"{name}_known_hosts"
    known.write_text("")
    known.chmod(0o600)
    return key, known


def _machine_entry(machine_id: str, *, host: str = "gpu-node", user: str = "alice", port: int = 22,
                   identity_file: Path, known_hosts_file: Path, kind: str = "ssh",
                   trust_tier: str = "house_compute", approval_mode: str = "ask_all",
                   host_key_policy: str = "pinned", allow_tofu: bool = False, extra: dict | None = None) -> dict:
    entry = {
        "kind": kind, "trust_tier": trust_tier, "approval_mode": approval_mode,
        "allow_yolo_bypass": False, "allow_unattended": False, "host": host, "port": port, "user": user,
        "identity_file": str(identity_file), "host_key_policy": host_key_policy,
        "known_hosts_file": str(known_hosts_file), "allow_tofu": allow_tofu,
    }
    entry.update(extra or {})
    return entry


def _write_policy(tmp_path: Path, *, profiles: dict | None = None, machines: dict | None = None,
                  version: object = 1, raw: str | None = None) -> Path:
    path = tmp_path / "remote-nodes-policy.yaml"
    if raw is not None:
        path.write_text(raw)
        return path
    doc = {"version": version, "profiles": profiles or {}, "machines": machines or {}}
    path.write_text(yaml.safe_dump(doc))
    return path


def _setup_policy_and_registry(tmp_path: Path, monkeypatch, *, allowed=(("gpu-node", "alice"),),
                               trust_tier: str = "house_compute") -> tuple[dict, dict]:
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    key, known = _make_key_and_known_hosts(tmp_path)
    machines = {}
    allowed_ids = []
    for mid, user in allowed:
        allowed_ids.append(mid)
        store.save_connection({"kind": "ssh", "label": mid.title(), "host": mid, "user": user, "agentExec": True})
        machines[mid] = _machine_entry(mid, host=mid, user=user, identity_file=key, known_hosts_file=known,
                                       trust_tier=trust_tier)
    profiles = {"default": {"enabled": True, "allowed_machines": allowed_ids, "subagents_inherit": False}}
    _write_policy(tmp_path, profiles=profiles, machines=machines)
    return profiles, machines


# ---------------------------------------------------------------------------
# Policy loading / fail-closed
# ---------------------------------------------------------------------------

def test_missing_or_malformed_policy_fails_closed_for_all_profiles(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    key, known = _make_key_and_known_hosts(tmp_path)
    machine = _machine_entry("gpu-node", identity_file=key, known_hosts_file=known)
    profiles = {"default": {"enabled": True, "allowed_machines": ["gpu-node"]},
                "spike": {"enabled": True, "allowed_machines": ["gpu-node"]}}
    # Missing policy file
    for name in ("default", "spike", "unlisted"):
        access = rp.resolve_profile_policy(name, tmp_path)
        assert access.enabled is False and access.allowed_machines == frozenset()
    # Malformed YAML
    _write_policy(tmp_path, raw="version: [1\nprofiles: {")
    for name in ("default", "spike", "unlisted"):
        access = rp.resolve_profile_policy(name, tmp_path)
        assert access.enabled is False and access.allowed_machines == frozenset()
    # Unsupported version
    _write_policy(tmp_path, profiles=profiles, machines={"gpu-node": machine}, version=2)
    assert rp.resolve_profile_policy("default", tmp_path).enabled is False
    # Unreadable (directory instead of file)
    (tmp_path / "remote-nodes-policy.yaml").unlink()
    (tmp_path / "remote-nodes-policy.yaml").mkdir()
    assert rp.resolve_profile_policy("default", tmp_path).enabled is False
    # Unscoped default also sees nothing
    assert rp.resolve_profile_policy("default", tmp_path).allowed_machines == frozenset()


def test_profile_config_can_only_narrow_host_policy_and_rejects_wildcards(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    key, known = _make_key_and_known_hosts(tmp_path)
    machines = {
        mid: _machine_entry(mid, host=mid, identity_file=key, known_hosts_file=known)
        for mid in ("gpu-node", "workstation-1", "cloud-worker")
    }
    host_profiles = {
        "default": {"enabled": True, "allowed_machines": ["gpu-node", "cloud-worker"], "subagents_inherit": False},
        "disabledprof": {"enabled": False, "allowed_machines": ["gpu-node"]},
    }
    _write_policy(tmp_path, profiles=host_profiles, machines=machines)
    base = rp.resolve_profile_policy("default", tmp_path)
    assert base.enabled and base.allowed_machines == frozenset({"gpu-node", "cloud-worker"})

    # Narrowing config removes cloud-worker (intersection, never widen)
    (tmp_path / "config.yaml").write_text(yaml.safe_dump({
        "remote_nodes": {"enabled": True, "allowed_machines": ["cloud-worker", "workstation-1"]}}))
    access = rp.resolve_profile_policy("default", tmp_path)
    assert access.enabled and access.allowed_machines == frozenset({"cloud-worker"})

    # Profile cannot enable when host denies
    (tmp_path / "config.yaml").write_text(yaml.safe_dump({
        "remote_nodes": {"enabled": True, "allowed_machines": ["gpu-node"]}}))
    denied = rp.resolve_profile_policy("disabledprof", tmp_path / "profiles" / "disabledprof")
    assert denied.enabled is False and denied.allowed_machines == frozenset()

    # Wildcard rejected in profile config (fail closed)
    (tmp_path / "config.yaml").write_text(yaml.safe_dump({
        "remote_nodes": {"enabled": True, "allowed_machines": ["*"]}}))
    wild = rp.resolve_profile_policy("default", tmp_path)
    assert wild.enabled is False and wild.allowed_machines == frozenset()

    # Wildcard in host policy rejects that profile entry
    _write_policy(tmp_path, profiles={"default": {"enabled": True, "allowed_machines": ["*"]}}, machines=machines)
    assert rp.resolve_profile_policy("default", tmp_path).enabled is False

    # Unlisted profile denied
    _write_policy(tmp_path, profiles={"default": host_profiles["default"]}, machines=machines)
    assert rp.resolve_profile_policy("spike", tmp_path).enabled is False


def test_spike_gets_exact_host_allowlist_without_profile_config_edit(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    key, known = _make_key_and_known_hosts(tmp_path)
    machines = {mid: _machine_entry(mid, host=mid, identity_file=key, known_hosts_file=known)
                for mid in ("gpu-node", "workstation-1")}
    _write_policy(tmp_path, profiles={
        "default": {"enabled": True, "allowed_machines": ["gpu-node", "workstation-1"]},
        "spike": {"enabled": True, "allowed_machines": ["gpu-node", "workstation-1"]},
    }, machines=machines)
    spike_home = tmp_path / "profiles" / "spike"
    spike_home.mkdir(parents=True)
    assert not (spike_home / "config.yaml").exists()
    access = rp.resolve_profile_policy("spike", spike_home)
    assert access.enabled is True
    assert access.allowed_machines == frozenset({"gpu-node", "workstation-1"})
    assert rp.resolve_profile_policy("default", tmp_path).allowed_machines == frozenset({"gpu-node", "workstation-1"})
    assert not (spike_home / "config.yaml").exists()


def test_unknown_machine_kind_is_rejected_fail_closed(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    key, known = _make_key_and_known_hosts(tmp_path)
    machines = {
        "gpu-node": _machine_entry("gpu-node", identity_file=key, known_hosts_file=known, kind="docker"),
        "workstation-1": _machine_entry("workstation-1", host="workstation-1", identity_file=key,
                                        known_hosts_file=known, kind="local_socket"),
    }
    _write_policy(tmp_path, profiles={"default": {"enabled": True,
                                                  "allowed_machines": ["gpu-node", "workstation-1"]}},
                  machines=machines)
    host = rp.load_host_policy(tmp_path)
    assert host.machines == {}
    access = rp.resolve_profile_policy("default", tmp_path)
    assert access.enabled and access.allowed_machines == frozenset()
    with remote_node_scope(caller_kind="operator", profile_home=tmp_path):
        for mid in ("gpu-node", "workstation-1"):
            with pytest.raises(RemoteNodePolicyError):
                rp.resolve_machine(mid)


# ---------------------------------------------------------------------------
# ContextVar scope, subagents, binding
# ---------------------------------------------------------------------------

def test_unscoped_thread_is_denied_and_copy_context_preserves_scope(tmp_path, monkeypatch):
    _setup_policy_and_registry(tmp_path, monkeypatch)
    with pytest.raises(RemoteNodePolicyError):
        rp.resolve_machine("gpu-node")
    assert rp.current_remote_node_scope() == RemoteNodeScope()
    assert rp.current_remote_node_scope().allowed_machines == frozenset()
    assert is_subagent_context() is True
    assert is_subagent_context("unknown") is True
    assert is_subagent_context("operator") is False

    result: dict[str, object] = {}
    with remote_node_scope(caller_kind="operator", profile_home=tmp_path):
        ctx = contextvars.copy_context()

        def copied():
            try:
                result["machine"] = rp.resolve_machine("gpu-node").machine_id
            except Exception as exc:  # pragma: no cover
                result["error"] = repr(exc)

        thread = threading.Thread(target=ctx.run, args=(copied,))
        thread.start()
        thread.join()

        def bare():
            try:
                rp.resolve_machine("gpu-node")
                result["bare"] = "allowed"
            except RemoteNodePolicyError:
                result["bare"] = "denied"

        thread = threading.Thread(target=bare)
        thread.start()
        thread.join()
    assert result["machine"] == "gpu-node"
    assert result["bare"] == "denied"


def test_subagent_default_deny_and_parent_subset_intersection(tmp_path, monkeypatch):
    _setup_policy_and_registry(tmp_path, monkeypatch, allowed=(("gpu-node", "alice"), ("cloud-worker", "alice")))
    parent = frozenset({"gpu-node", "cloud-worker"})
    assert intersect_subagent_machines(parent, None, subagents_inherit=False) == frozenset()
    assert intersect_subagent_machines(parent, None, subagents_inherit=True) == parent
    assert intersect_subagent_machines(parent, ["gpu-node", "workstation-1"], subagents_inherit=False) == frozenset({"gpu-node"})
    with pytest.raises(RemoteNodePolicyError):
        intersect_subagent_machines(parent, ["*"])
    assert intersect_subagent_machines(parent, ["gpu-node"], subagents_inherit=False) == frozenset({"gpu-node"})

    with remote_node_scope(caller_kind="operator", profile_home=tmp_path):
        assert rp.effective_access().allowed_machines == parent
    with remote_node_scope(caller_kind="subagent", profile_home=tmp_path, allowed_machines=[]):
        with pytest.raises(RemoteNodePolicyError):
            rp.resolve_machine("gpu-node")
    with remote_node_scope(caller_kind="subagent", profile_home=tmp_path,
                           allowed_machines=["gpu-node", "workstation-1"]):
        assert rp.resolve_machine("gpu-node").machine_id == "gpu-node"
        with pytest.raises(RemoteNodePolicyError):
            rp.resolve_machine("workstation-1")
        with pytest.raises(RemoteNodePolicyError):
            rp.resolve_machine("cloud-worker")


def test_subagent_gets_distinct_ssh_env_key_and_no_parent_user_device_route(monkeypatch):
    import tools.terminal_tool as terminal
    from agent.delegation_context import delegated_child_context

    monkeypatch.setattr(terminal, "_container_aliases", {})
    terminal.register_container_alias("child", "parent")
    assert ssh_machine_env_key("gpu-node", "child") != ssh_machine_env_key("gpu-node", "parent")
    assert ssh_machine_env_key("gpu-node", "child") == "ssh-machine:gpu-node:child"
    token = bind_turn_route("parent", SimpleNamespace(descriptor={"device_id": "desk"}))
    try:
        assert route_for_task("parent") is not None
        assert route_for_task("child") is not None  # ordinary child still aliases
        with delegated_child_context():
            assert route_for_task("child") is None
        with remote_node_scope(caller_kind="subagent", allowed_machines=()):
            assert route_for_task("child") is None
    finally:
        unbind_turn_route(token)


# ---------------------------------------------------------------------------
# Hardened SSH transport + live ``ssh -G`` drift verification
# ---------------------------------------------------------------------------

def test_scrubbed_ssh_env_excludes_secrets_and_only_adds_explicit_passthrough(monkeypatch):
    monkeypatch.setenv("SSH_AUTH_SOCK", "/tmp/agent.sock")
    monkeypatch.setenv("COLORTERM", "truecolor")
    monkeypatch.setenv("HERMES_SECRET", "leak")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    monkeypatch.setenv("XDG_RUNTIME_DIR", "/run/user/1000")
    env = build_scrubbed_ssh_env()
    assert env["PATH"] == "/usr/bin:/bin"
    assert env["LANG"] == "C.UTF-8" and env["LC_ALL"] == "C.UTF-8"
    for forbidden in ("SSH_AUTH_SOCK", "COLORTERM", "HERMES_SECRET", "OPENAI_API_KEY"):
        assert forbidden not in env
    assert env.get("XDG_RUNTIME_DIR") == "/run/user/1000"
    passed = build_scrubbed_ssh_env({"NEXTCLOUD_URL": "https://next.example",
                                     "SSH_AUTH_SOCK": "/tmp/agent.sock", "HERMES_X": "1"})
    assert passed["NEXTCLOUD_URL"] == "https://next.example"
    assert "SSH_AUTH_SOCK" not in passed and "HERMES_X" not in passed


def test_locked_down_options_are_verified_by_real_ssh_g(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    key, known = _make_key_and_known_hosts(tmp_path)
    options = hardened_ssh_options(known_hosts_file=str(known), host_key_policy="pinned",
                                   allow_tofu=False, include_clear_forwardings=True)
    argv = [SSH_BIN, "-G", "-o", "BatchMode=yes", *options, "-p", "2222",
            "-o", "IdentitiesOnly=yes", "-i", str(key), "--", "alice@gpu-node"]
    proc = subprocess.run(argv, capture_output=True, text=True, timeout=10, env=build_scrubbed_ssh_env(),
                          check=False)
    assert proc.returncode == 0, proc.stderr
    parsed = parse_ssh_g_output(proc.stdout)
    first = lambda k: (parsed.get(k) or [""])[0].strip().lower()  # noqa: E731
    assert first("hostname") == "gpu-node"
    assert first("port") == "2222"
    assert first("user") == "alice"
    assert first("stricthostkeychecking") in ("yes", "true")
    assert first("identitiesonly") == "yes"
    assert first("forwardagent") == "no"
    assert first("clearallforwardings") == "yes"
    assert first("forwardx11") == "no"
    assert first("gssapiauthentication") == "no"
    assert first("permitlocalcommand") == "no"
    assert first("updatehostkeys") in ("no", "false")
    assert first("canonicalizehostname") in ("no", "false")
    assert (parsed.get("proxycommand") or ["none"])[0].strip().lower() in ("none", "")
    assert (parsed.get("proxyjump") or ["none"])[0].strip().lower() in ("none", "")
    assert str(known) in " ".join(parsed.get("userknownhostsfile", []))


def test_gateway_transport_clears_forwardings_only_on_exec_and_keeps_tunnel_forward(tmp_path, monkeypatch):
    ep = SshEndpoint(host="gpu-node", user="alice", port=22, key_path="/tmp/key", control_path="/tmp/c.sock")
    exec_args = build_exec_args(ep, "true")
    assert "ClearAllForwardings=yes" in exec_args
    for args in (build_master_args(ep), build_control_args(ep, "forward", ("-L", forward_spec(4000, 5000))),
                 build_control_args(ep, "cancel", ("-L", forward_spec(4000, 5000))),
                 build_control_args(ep, "check")):
        assert "ClearAllForwardings=yes" not in args
    assert "IdentitiesOnly=yes" in build_control_args(ep, "forward")
    assert "IdentitiesOnly=yes" in build_exec_args(SshEndpoint(host="gpu-node", user="alice"), "true")
    # Real ssh -G keeps the -L forward when ClearAllForwardings is omitted (tunnel path).
    spec = forward_spec(4000, 5000)
    proc = subprocess.run([SSH_BIN, "-G", *base_ssh_options("/tmp/c.sock", 5), "-L", spec, "--", "alice@gpu-node"],
                          capture_output=True, text=True, timeout=10, env=build_scrubbed_ssh_env(), check=False)
    assert proc.returncode == 0, proc.stderr
    parsed = parse_ssh_g_output(proc.stdout)
    assert (parsed.get("clearallforwardings") or [""])[0].strip().lower() in ("no", "false")
    assert parsed.get("localforward"), "the -L forward must survive on the gateway tunnel builder"


def test_verify_ssh_drift_normalizes_and_refuses_any_drift(tmp_path, monkeypatch):
    key, known = _make_key_and_known_hosts(tmp_path)
    machine = {"host": "gpu-node", "port": 2222, "user": "alice", "identity_file": str(key),
               "known_hosts_file": str(known), "host_key_policy": "pinned", "allow_tofu": False}
    resolved = rp.verify_ssh_drift(machine)
    assert resolved["hostname"] == "gpu-node" and resolved["port"] == 2222
    assert resolved["stricthostkeychecking"] == "yes" and resolved["forwardagent"] == "no"

    # Tilde normalization: ~/.ssh key + known_hosts resolve to the same real files.
    home = tmp_path / "home"
    ssh_dir = home / ".ssh"
    ssh_dir.mkdir(parents=True)
    tilde_key = ssh_dir / "id_test"
    tilde_key.write_text("k")
    tilde_key.chmod(0o600)
    tilde_known = ssh_dir / "known_hosts"
    tilde_known.write_text("")
    tilde_known.chmod(0o600)
    monkeypatch.setenv("HOME", str(home))
    tilde_machine = {**machine, "identity_file": "~/.ssh/id_test", "known_hosts_file": "~/.ssh/known_hosts"}
    tilde_resolved = rp.verify_ssh_drift(tilde_machine)
    assert tilde_resolved["identityfile"] == [str(tilde_key.resolve())]
    assert tilde_resolved["userknownhostsfile"] == [str(tilde_known.resolve())]

    # Drift refusal matrix using a wrapper that replays a mutated ssh -G stream.
    baseline_argv = rp._ssh_g_argv(machine, SSH_BIN)
    baseline = subprocess.run(baseline_argv, capture_output=True, text=True, timeout=10,
                              env=build_scrubbed_ssh_env(), check=False)
    assert baseline.returncode == 0, baseline.stderr
    out_file = tmp_path / "ssh_g_output.txt"
    wrapper = tmp_path / "ssh"
    wrapper.write_text(f"#!/bin/sh\ncat '{out_file}'\n")
    wrapper.chmod(0o755)

    def drift_check(stdout_text: str):
        out_file.write_text(stdout_text)
        return rp.verify_ssh_drift(machine, ssh_binary=str(wrapper))

    assert drift_check(baseline.stdout)["hostname"] == "gpu-node"

    def mutate(prefix: str, replacement: str | None) -> str:
        lines = baseline.stdout.splitlines()
        out, hit = [], False
        for line in lines:
            if line.startswith(prefix):
                hit = True
                if replacement is not None:
                    out.append(replacement)
            else:
                out.append(line)
        if not hit and replacement is not None:
            out.append(replacement)
        return "\n".join(out) + "\n"

    bad_outputs = [
        mutate("hostname ", "hostname evil.example"),
        mutate("port ", "port 2200"),
        mutate("user ", "user bob"),
        baseline.stdout + "identityfile /tmp/other_key\n",
        mutate("userknownhostsfile ", "userknownhostsfile /tmp/other_known"),
        baseline.stdout + "proxycommand ssh -W %h:%p jump.example\n",
        baseline.stdout + "proxyjump jump.example\n",
        mutate("stricthostkeychecking ", "stricthostkeychecking false"),
        mutate("forwardagent ", "forwardagent yes"),
        mutate("forwardx11trusted ", "forwardx11trusted yes"),
        mutate("tunnel ", "tunnel yes"),
        mutate("identitiesonly ", "identitiesonly no"),
        mutate("clearallforwardings ", "clearallforwardings no"),
    ]
    for bad in bad_outputs:
        with pytest.raises(RemoteNodePolicyError):
            drift_check(bad)


def test_ssh_environment_command_and_scp_carry_lockdown_and_scrubbed_env(tmp_path, monkeypatch):
    import terminal_backends.ssh as ssh_mod

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("SSH_AUTH_SOCK", "/tmp/secret-agent.sock")
    key, known = _make_key_and_known_hosts(tmp_path)
    ctl = tmp_path / "ctl"
    ctl.mkdir(mode=0o700)
    monkeypatch.setattr(ssh_mod, "_open_control_dir", lambda: (ctl, False))
    monkeypatch.setattr(ssh_mod.SSHEnvironment, "_establish_connection", lambda self: None)
    monkeypatch.setattr(ssh_mod.SSHEnvironment, "_detect_remote_home", lambda self: "/home/alice")
    monkeypatch.setattr(ssh_mod.SSHEnvironment, "init_session", lambda self: None)
    env = ssh_mod.SSHEnvironment(host="gpu-node", user="alice", key_path=str(key), known_hosts_file=str(known),
                                 sync_files=False, passthrough_env=False)
    try:
        cmd = env._build_ssh_command()
        assert cmd[0].endswith("/ssh")
        joined = " ".join(cmd)
        for expected in ("BatchMode=yes", "StrictHostKeyChecking=yes", f"UserKnownHostsFile={known}",
                         "IdentitiesOnly=yes", "ForwardAgent=no", "ForwardX11=no", "ForwardX11Trusted=no",
                         "GSSAPIAuthentication=no", "PermitLocalCommand=no", "Tunnel=no",
                         "ProxyCommand=none", "ProxyJump=none", "UpdateHostKeys=no",
                         "CanonicalizeHostname=no", "RequestTTY=no", "ClearAllForwardings=yes"):
            assert expected in joined, expected
        assert cmd[-2:] == ["--", "alice@gpu-node"]
        client_env = env._client_env()
        assert "SSH_AUTH_SOCK" not in client_env and client_env["PATH"] == "/usr/bin:/bin"

        captured_scp = {}

        def fake_run_capture(cmd, **_kw):
            captured_scp["cmd"], captured_scp["env"] = cmd, _kw.get("env")
            return subprocess.CompletedProcess(cmd, 0, "", "")

        monkeypatch.setattr(ssh_mod, "run_capture", fake_run_capture)
        monkeypatch.setattr(env, "_run_ssh", lambda *_a, **_k: subprocess.CompletedProcess([], 0, "", ""))
        env._scp_upload(str(key), "/home/alice/file")
        scp_cmd = captured_scp["cmd"]
        assert scp_cmd[0].endswith("/scp")
        assert "--" in scp_cmd and scp_cmd[scp_cmd.index("--") + 1] == str(key)
        assert "StrictHostKeyChecking=yes" in scp_cmd and "ClearAllForwardings=yes" in scp_cmd
        assert "SSH_AUTH_SOCK" not in captured_scp["env"]
    finally:
        env.cleanup()


def test_ssh_environment_validates_inputs_at_construction(tmp_path):
    import terminal_backends.ssh as ssh_mod

    monkeypatch_ok = True
    for kwargs in (
        {"host": "-oProxyCommand=id", "user": "alice"},
        {"host": "gpu-node", "user": "alice", "known_hosts_file": "/tmp/a b"},
        {"host": "gpu-node", "user": "alice", "known_hosts_file": "/tmp/a\nb"},
        {"host": "gpu-node", "user": "alice", "key_path": "/tmp/k\n"},
        {"host": "gpu-node", "user": "alice", "port": "22"},
        {"host": "gpu-node", "user": "alice", "host_key_policy": "weird"},
        {"host": "gpu-node", "user": "alice", "allow_tofu": True, "host_key_policy": "pinned"},
    ):
        with pytest.raises(ValueError):
            ssh_mod.SSHEnvironment(**kwargs)
    assert monkeypatch_ok


# ---------------------------------------------------------------------------
# Compact ControlMaster socket naming + stale sweep
# ---------------------------------------------------------------------------

def test_controlmaster_compact_hex_pid_naming_and_hash_budget(tmp_path, monkeypatch):
    import terminal_backends.ssh as ssh_mod

    assert ssh_mod._CONTROL_DIR_MAX_BYTES == 57
    assert ssh_mod._CONTROL_DIR_MAX_BYTES == 103 - (1 + 28) - 17
    name = ssh_mod.control_socket_name("a1b2c3", 0xFFFF, "0123456789")
    assert name == "a1b2c3-ffff-0123456789.sock"
    assert len(name) <= 28
    assert __import__("re").match(r"^[0-9a-f]{6}-[0-9a-f]+-[0-9a-f]{10}\.sock$", name)

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    ctl = tmp_path / "ctl"
    ctl.mkdir(mode=0o700)
    monkeypatch.setattr(ssh_mod, "_open_control_dir", lambda: (ctl, False))
    monkeypatch.setattr(ssh_mod.SSHEnvironment, "_establish_connection", lambda self: None)
    env = ssh_mod.SSHEnvironment(host="gpu-node", user="alice", probe_only=True)
    try:
        assert __import__("re").match(r"^[0-9a-f]{6}-[0-9a-f]+-[0-9a-f]{10}\.sock$", env.control_socket.name)
        assert len(env.control_socket.name) <= 29
        plain_sock = env.control_socket
        s1 = env._control_socket_for(("ALPHA",))
        s2 = env._control_socket_for(("ALPHA",))
        s3 = env._control_socket_for(("BETA",))
        assert s1 == s2 and s1 != plain_sock and s3 != s1
        assert s1.name != plain_sock.name
        assert __import__("re").match(r"^[0-9a-f]{6}-[0-9a-f]+-[0-9a-f]{10}\.sock$", s1.name)
        assert s1 in env._opened_sockets and s3 in env._opened_sockets
        # An unrelated socket sharing the old 8-char prefix is NOT in this instance's cleanup set.
        stranger = ctl / f"{env._profile_hash6}-deadbeef-aaaaaaaaaa.sock"
        stranger.write_text("")
        assert stranger not in env._control_sockets()
    finally:
        env.cleanup()


def test_controlmaster_stale_socket_sweep_unlinks_only_dead_owned_sockets():
    import tempfile
    import terminal_backends.ssh as ssh_mod

    with tempfile.TemporaryDirectory(dir="/tmp", prefix="hs-") as root:
        ctl = Path(root) / "ctl"
        ctl.mkdir(mode=0o700)
        # Live listener socket: must survive the sweep.
        live_path = ctl / "live.sock"
        live = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        live.bind(str(live_path))
        live.listen(1)
        # Dead socket: bound then closed leaves the path, connect gives ECONNREFUSED.
        stale_path = ctl / "stale.sock"
        stale = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        stale.bind(str(stale_path))
        stale.close()
        # A regular file and a symlink must never be unlinked by the sweep.
        plain = ctl / "plain.sock"
        plain.write_text("keep")
        try:
            ssh_mod._sweep_stale_control_sockets(ctl)
            assert live_path.exists()
            assert not stale_path.exists()
            assert plain.exists()
        finally:
            live.close()
            with __import__("contextlib").suppress(OSError):
                live_path.unlink()


# ---------------------------------------------------------------------------
# Dynamic nonce probe, strict facts, untrusted prompt omission
# ---------------------------------------------------------------------------

def test_probe_uses_fresh_nonce_per_call_and_ignores_positional_output(monkeypatch):
    entry = {"id": "gpu-node", "label": "Gpu Node", "kind": "ssh", "host": "gpu-node", "user": "alice"}
    monkeypatch.setattr("hermes_cli.machines_cmd.resolve_ssh_binary", lambda **_kw: SSH_BIN)
    seen_nonces: list[str] = []

    def fake_run(_binary, args, **_kw):
        nonce = __import__("re").search(r"HERMES_FACT_([0-9a-f]{16}) ", args[-1]).group(1)
        seen_nonces.append(nonce)
        # Positional .bashrc/MOTD hijack lines come first and must be ignored entirely.
        output = ("EvilOS\nbad-arch\nwrong-host\n/injected/hermes\n"
                  f"HERMES_FACT_{nonce} os=Linux\n"
                  f"HERMES_FACT_{nonce} arch=x86_64\n"
                  f"HERMES_FACT_{nonce} hostname=gpu-node\n"
                  f"HERMES_FACT_{nonce} hermes_path=/usr/local/bin/hermes\n"
                  f"HERMES_FACT_{nonce} username=alice\n"
                  f"HERMES_FACT_{nonce} home=/home/alice\n"
                  f"HERMES_FACT_{nonce} cores=64\n"
                  f"HERMES_FACT_{nonce} memory_kb=1073741824\n"
                  f"HERMES_FACT_{nonce} gpu=NVIDIA A100, 81920\n")
        return SshResult(0, output, "")

    monkeypatch.setattr("hermes_cli.machines_cmd.run_ssh", fake_run)
    first = probe_ssh_machine(entry)
    second = probe_ssh_machine(entry)
    assert len(set(seen_nonces)) == 2
    assert all(len(n) == 16 for n in seen_nonces)
    for result in (first, second):
        assert result["ok"] is True
        assert result["os"] == "Linux" and result["arch"] == "x64" and result["hostname"] == "gpu-node"
        assert result["hermes_path"] == "/usr/local/bin/hermes"
        assert result["facts"]["cores"] == 64 and result["facts"]["gpus"] == ["NVIDIA A100 (80 GB)"]
    # Script builder refuses a bad nonce.
    with pytest.raises(ValueError):
        build_probe_script("not-hex")
    assert "HERMES_FACT_" in build_probe_script(new_probe_nonce())


def test_machine_facts_strict_regex_gpu_cap_and_summary_cap():
    nonce = "0123456789abcdef"
    lines = [
        f"HERMES_FACT_{nonce} os=Linux",
        f"HERMES_FACT_{nonce} arch=x86_64",
        f"HERMES_FACT_{nonce} hostname=evil; rm -rf",
        f"HERMES_FACT_{nonce} username=$(id)",
        f"HERMES_FACT_{nonce} cpu=" + "A" * 180,
        f"HERMES_FACT_{nonce} home=/tmp/../../etc/passwd;x",
        f"HERMES_FACT_{nonce} cores=99999",
        *[f"HERMES_FACT_{nonce} gpu=GPU-{i}, 1024" for i in range(12)],
    ]
    parsed = parse_probe_output("\n".join(lines), nonce)
    # Strict allowlist drops injection-shaped values; counts/gpus stay sane.
    assert parsed["hostname"] == ""
    assert parsed["facts"].get("username") is None
    assert parsed["facts"].get("home") is None
    assert "cpu" not in parsed["facts"]
    assert len(parsed["facts"]["gpus"]) == 8
    assert all(g.startswith("GPU-") for g in parsed["facts"]["gpus"])
    long_facts = {"os": "Linux", "arch": "x64", "cpu": "X" * 300, "gpus": ["G" * 100] * 8}
    assert len(hardware_summary(long_facts)) <= _HARDWARE_SUMMARY_MAX
    assert _HARDWARE_SUMMARY_MAX == 400
    # Un-nonced facts are never parsed.
    plain = f"HERMES_FACT os=Linux\nHERMES_FACT hostname gpu-node\n"
    assert parse_probe_output(plain, nonce)["os"] == ""


def test_untrusted_and_cloud_facts_are_omitted_from_connected_machines_prompt():
    trusted = {"id": "gpu-node", "label": "GPU", "host": "gpu-node", "user": "alice", "port": 22,
               "trust_tier": "house_compute", "description": "compute box",
               "facts": {"os": "Linux", "arch": "x64", "cores": 64, "hostname": "gpu-node"}}
    untrusted = {**trusted, "id": "cloud-worker", "label": "Cloud", "host": "cloud-worker",
                 "trust_tier": "untrusted", "description": "operator note",
                 "facts": {"os": "Linux", "arch": "x64", "cores": 99, "hostname": "INJECT"}}
    ephemeral = {**trusted, "id": "cloud-ephemeral", "label": "Eph", "host": "cloud-ephemeral",
                 "trust_tier": "ephemeral_cloud",
                 "facts": {"os": "Linux", "arch": "x64", "cores": 77, "hostname": "INJECT2"}}
    block = connected_machines_block((trusted, untrusted, ephemeral))
    assert block.startswith(CONNECTED_MACHINES_HEADER)
    assert DATA_ONLY_FRAMING in block
    assert "64 cores" in block and "hostname gpu-node" in block
    assert "99 cores" not in block and "INJECT" not in block
    assert "77 cores" not in block and "INJECT2" not in block
    assert "operator note" in block
    assert 'device="<id>"' in block
    delegated = connected_machines_block((trusted,), tool_surface="delegated_mcp")
    assert "`hermes-tools` MCP `remote_*`" in delegated and 'machine="<id>"' in delegated
    assert 'device="<id>"' not in delegated
    assert DATA_ONLY_FRAMING in delegated
    with pytest.raises(ValueError):
        connected_machines_block((trusted,), tool_surface="bogus")


def test_stored_prompt_matches_device_for_native_and_delegated_surfaces(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    machine = {"id": "gpu-node", "label": "GPU", "host": "gpu-node", "user": "alice", "port": 22,
               "trust_tier": "house_compute", "facts": {"os": "Linux", "cores": 8}}
    agent = SimpleNamespace(user_device=None, agent_machines=(machine,), _user_device_tool_surface="native",
                            model="m", provider="p")
    native_block = agent_user_device_block(agent)
    stored_native = f"identity\n\n{native_block}\n\nModel: m\nProvider: p"
    assert _stored_prompt_matches_runtime(agent, stored_native)
    agent._user_device_tool_surface = "delegated_mcp"
    delegated_block = agent_user_device_block(agent)
    stored_delegated = f"identity\n\n{delegated_block}\n\nModel: m\nProvider: p"
    assert _stored_prompt_matches_runtime(agent, stored_delegated)
    # Cross-surface stored prompts still match identity (intro sentence stripped by _ABOUT).
    assert _stored_prompt_matches_runtime(agent, stored_native)
    assert stored_prompt_matches_device(agent, stored_delegated, tool_surface="delegated_mcp")
    agent.agent_machines = ()
    assert not _stored_prompt_matches_runtime(agent, stored_delegated)
    assert _stored_prompt_matches_runtime(agent, "identity\n\nModel: m\nProvider: p")


# ---------------------------------------------------------------------------
# Audit logger
# ---------------------------------------------------------------------------

def test_remote_action_audit_log_is_private_append_only_and_redacts_secrets(tmp_path):
    payload = "export OPENAI_API_KEY=sk-1234567890abcdef Authorization: Bearer topsecret-token"
    path = log_remote_action(profile_home=tmp_path, machine_id="gpu-node", tool_name="terminal",
                             payload=payload, approval_decision="allowed_by_policy:ask_all",
                             outcome="completed", resolved_target="alice@gpu-node", session_id="s-1",
                             caller_kind="operator", profile="default")
    assert path == tmp_path / "logs" / "remote-nodes-audit.jsonl"
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    assert stat.S_IMODE(os.stat(path.parent).st_mode) == 0o700
    lines = path.read_text().splitlines()
    assert len(lines) == 1
    record = json.loads(lines[0])
    for key in ("timestamp", "profile", "session_id", "caller_kind", "machine_id", "resolved_target",
                "tool_name", "payload_sha256", "redacted_preview", "approval_decision", "outcome"):
        assert key in record
    assert record["timestamp"].endswith("Z")
    assert record["machine_id"] == "gpu-node" and record["caller_kind"] == "operator"
    assert record["payload_sha256"] == hashlib.sha256(payload.encode()).hexdigest()
    assert len(record["redacted_preview"]) <= 200
    assert "sk-1234567890abcdef" not in record["redacted_preview"]
    assert "topsecret-token" not in record["redacted_preview"]
    log_remote_action(profile_home=tmp_path, machine_id="gpu-node", tool_name="read_file",
                      payload="/etc/hosts", approval_decision="denied_by_policy", outcome="denied")
    assert len(path.read_text().splitlines()) == 2


def test_measure_new_machine_skips_untrusted_and_cloud_tiers_without_spawning(monkeypatch):
    from tools.user_device import machines as machines_mod

    def fail_spawn(*_a, **_k):
        raise AssertionError("auto-probe must not spawn for untrusted/ephemeral_cloud machines")

    monkeypatch.setattr(machines_mod, "spawn_context_thread", fail_spawn)
    for tier in ("untrusted", "ephemeral_cloud"):
        machines_mod.measure_new_machine({"id": "cloud-worker", "trust_tier": tier})
    assert True


def test_effective_permissions_are_evaluated_live_each_call(tmp_path, monkeypatch):
    _setup_policy_and_registry(tmp_path, monkeypatch)
    with remote_node_scope(caller_kind="operator", profile_home=tmp_path):
        from tools.user_device.machines import list_agent_machines
        assert [m["id"] for m in list_agent_machines()] == ["gpu-node"]
        # Revoking the machine from the host policy takes effect immediately in the same scope.
        host = rp.load_host_policy(tmp_path)
        doc = {"version": 1, "profiles": {"default": {"enabled": True, "allowed_machines": []}},
               "machines": {mid: {**m.as_mapping(), "kind": "ssh"} for mid, m in host.machines.items()}}
        for entry in doc["machines"].values():
            for key in ("id", "machine_id"):
                entry.pop(key, None)
        (tmp_path / "remote-nodes-policy.yaml").write_text(yaml.safe_dump(doc))
        assert list_agent_machines() == ()
        with pytest.raises(RemoteNodePolicyError):
            rp.resolve_machine("gpu-node")


def test_dispatch_enforces_drift_and_audits_denials(tmp_path, monkeypatch):
    from tools.user_device.dispatch import device_dispatch

    _setup_policy_and_registry(tmp_path, monkeypatch)
    (tmp_path / "logs").mkdir(exist_ok=False, mode=0o700)

    with remote_node_scope(caller_kind="operator", profile_home=tmp_path):
        allowed = json.loads(device_dispatch("terminal", {"command": "id", "device": "gpu-node"},
                                             {"task_id": "s-1"}, "tc-1", lambda _a, _k: "{}"))
        assert "error" not in allowed
        # Drift refusal path: force a drifted ssh -G resolution.
        monkeypatch.setattr("tools.user_device.dispatch.verify_ssh_drift",
                            lambda _m: (_ for _ in ()).throw(RemoteNodePolicyError("host drift")))
        refused = json.loads(device_dispatch("terminal", {"command": "id", "device": "gpu-node"},
                                             {"task_id": "s-1"}, "tc-2", lambda _a, _k: "{}"))
        assert "error" in refused and "drift" in refused["error"].lower()
    from tools.terminal_tool import clear_task_env_overrides
    clear_task_env_overrides(ssh_machine_env_key("gpu-node", "s-1"))
    lines = [json.loads(line) for line in (tmp_path / "logs" / "remote-nodes-audit.jsonl").read_text().splitlines()]
    assert any(rec["outcome"] == "denied" for rec in lines)
    assert any(rec["outcome"] == "completed" for rec in lines)


def test_turn_scope_binding_distinguishes_operator_cron_and_subagent(tmp_path, monkeypatch):
    from agent.conversation_loop import _turn_remote_node_scope

    _setup_policy_and_registry(tmp_path, monkeypatch)
    # Mark gpu-node unattended-allowed, cloud-worker unattended-denied in the host policy.
    host = rp.load_host_policy(tmp_path)
    doc = {"version": 1,
           "profiles": {"default": {"enabled": True, "allowed_machines": ["gpu-node", "cloud-worker"]}},
           "machines": {}}
    for mid in ("gpu-node", "cloud-worker"):
        m = host.machines.get(mid)
        if m is None:
            continue
        entry = m.as_mapping()
        for key in ("id", "machine_id"):
            entry.pop(key, None)
        entry["allow_unattended"] = mid == "gpu-node"
        doc["machines"][mid] = entry
    (tmp_path / "remote-nodes-policy.yaml").write_text(yaml.safe_dump(doc))
    # Register cloud-worker as well.
    store.save_connection({"kind": "ssh", "label": "Cloud", "host": "cloud-worker", "user": "alice",
                           "agentExec": True})
    key, known = _make_key_and_known_hosts(tmp_path, "cloud")
    doc["machines"]["cloud-worker"] = _machine_entry("cloud-worker", host="cloud-worker",
                                                     identity_file=key, known_hosts_file=known,
                                                     extra={"allow_unattended": False})
    (tmp_path / "remote-nodes-policy.yaml").write_text(yaml.safe_dump(doc))

    operator = SimpleNamespace(platform="cli")
    with _turn_remote_node_scope(operator):
        assert rp.current_remote_node_scope().caller_kind == "operator"
        assert rp.current_remote_node_scope().allowed_machines == frozenset({"gpu-node", "cloud-worker"})
    cron = SimpleNamespace(platform="cron")
    with _turn_remote_node_scope(cron):
        scope = rp.current_remote_node_scope()
        assert scope.caller_kind == "cron"
        assert scope.allowed_machines == frozenset({"gpu-node"})
    sub = SimpleNamespace(platform="subagent", _remote_allowed_machines=frozenset({"gpu-node"}),
                          _remote_caller_kind="subagent")
    with _turn_remote_node_scope(sub):
        scope = rp.current_remote_node_scope()
        assert scope.caller_kind == "subagent" and scope.allowed_machines == frozenset({"gpu-node"})
    assert rp.current_remote_node_scope().caller_kind == "unknown"


def test_machine_notes_are_profile_scoped(tmp_path, monkeypatch):
    from hermes_cli import machine_notes
    import hermes_cli.profiles as profiles_mod

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr(profiles_mod, "current_profile_name", lambda _default=None: "spike")
    spike_name = machine_notes.notes_name()
    assert spike_name != machine_notes.notes_name("default")
    machine_notes.update_note("gpu-node", tmp_path, replace=True, description="spike note")
    # The default profile's notes file does not see spike's note.
    monkeypatch.setattr(profiles_mod, "current_profile_name", lambda _default=None: "default")
    rows = [{"id": "gpu-node", "kind": "ssh", "host": "gpu-node", "user": "alice", "port": 22}]
    assert "description" not in machine_notes.with_notes(rows, tmp_path)[0]
    monkeypatch.setattr(profiles_mod, "current_profile_name", lambda _default=None: "spike")
    assert machine_notes.with_notes(rows, tmp_path)[0]["description"] == "spike note"


def test_known_hosts_file_validation_rejects_symlinks_and_ephemeral_paths_outside_its_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    key, known = _make_key_and_known_hosts(tmp_path)
    link = tmp_path / "known_link"
    link.symlink_to(known)
    machine = _machine_entry("gpu-node", identity_file=key, known_hosts_file=link)
    _write_policy(tmp_path, profiles={"default": {"enabled": True, "allowed_machines": ["gpu-node"]}},
                  machines={"gpu-node": machine})
    with remote_node_scope(caller_kind="operator", profile_home=tmp_path):
        with pytest.raises(RemoteNodePolicyError):
            rp.resolve_machine("gpu-node")

    # ephemeral_pinned must live strictly inside <profile>/run/remote-nodes/known_hosts/
    ephemeral_dir = tmp_path / "run" / "remote-nodes" / "known_hosts"
    ephemeral_dir.mkdir(parents=True)
    inside = ephemeral_dir / "cloud-worker.hosts"
    inside.write_text("")
    inside.chmod(0o600)
    outside_machine = _machine_entry("cloud-worker", host="cloud-worker", identity_file=key,
                                     known_hosts_file=known, host_key_policy="ephemeral_pinned")
    inside_machine = _machine_entry("cloud-worker", host="cloud-worker", identity_file=key,
                                    known_hosts_file=inside, host_key_policy="ephemeral_pinned")
    for cfg, ok in ((outside_machine, False), (inside_machine, True)):
        _write_policy(tmp_path,
                      profiles={"default": {"enabled": True, "allowed_machines": ["cloud-worker"]}},
                      machines={"cloud-worker": cfg})
        with remote_node_scope(caller_kind="operator", profile_home=tmp_path):
            if ok:
                assert rp.resolve_machine("cloud-worker").host_key_policy == "ephemeral_pinned"
            else:
                with pytest.raises(RemoteNodePolicyError):
                    rp.resolve_machine("cloud-worker")



def test_load_host_policy_does_not_double_close_fd_on_parse_error(tmp_path, monkeypatch):
    import os as _os

    path = tmp_path / "remote-nodes-policy.yaml"
    path.write_text("version: [1\n")
    closed = []
    real_close = _os.close

    def _spy(fd):
        closed.append(fd)
        return real_close(fd)

    monkeypatch.setattr(rp.os, "close", _spy)
    assert rp.load_host_policy(tmp_path).machines == {}
    assert closed == []
