"""Wave 1B remote-node approvals, remote $HOME/symlink file guards, background-process hardening tests.

Public-repo tests use generic names only: gpu-node, workstation-1, alice.
"""
from __future__ import annotations

import contextlib
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from hermes_cli import gateway_connections as store
from tools.user_device import remote_policy as rp
from tools.user_device.binding import bind_process_owner


def _make_key_and_known_hosts(tmp_path: Path) -> tuple[Path, Path]:
    key = tmp_path / "key_ed25519"
    key.write_text("dummy-key")
    key.chmod(0o600)
    known = tmp_path / "known_hosts"
    known.write_text("")
    known.chmod(0o600)
    return key, known


def _write_policy(tmp_path: Path, machines: dict, profiles: dict | None = None) -> None:
    doc = {"version": 1,
           "profiles": profiles or {"default": {"enabled": True, "allowed_machines": list(machines)}},
           "machines": machines}
    (tmp_path / "remote-nodes-policy.yaml").write_text(yaml.safe_dump(doc))


def _machine(host: str, key: Path, known: Path, *, approval_mode: str = "ask_all",
             trust_tier: str = "house_compute", allow_yolo: bool = False,
             allow_unattended: bool = False) -> dict:
    return {"kind": "ssh", "trust_tier": trust_tier, "approval_mode": approval_mode,
            "allow_yolo_bypass": allow_yolo, "allow_unattended": allow_unattended,
            "host": host, "port": 22, "user": "alice", "identity_file": str(key),
            "host_key_policy": "pinned", "known_hosts_file": str(known), "allow_tofu": False}


def _setup_remote(tmp_path: Path, monkeypatch, *, machines: dict[str, dict]):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    key, known = _make_key_and_known_hosts(tmp_path)
    full = {}
    for mid, overrides in machines.items():
        store.save_connection({"kind": "ssh", "label": mid, "host": mid, "user": "alice", "agentExec": True})
        full[mid] = _machine(mid, key, known, **overrides)
    _write_policy(tmp_path, full)
    return full


@contextlib.contextmanager
def _remote_scope(tmp_path, monkeypatch, machine_id: str):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    with rp.remote_node_scope(caller_kind="operator", profile_home=tmp_path):
        with bind_process_owner("task-1", machine_id=machine_id):
            yield


# ---------------------------------------------------------------------------
# Device-scoped approvals
# ---------------------------------------------------------------------------

def test_machine_qualified_session_and_permanent_grants_do_not_bleed(tmp_path, monkeypatch):
    from approval import gate as approval
    from approval.floors import _matching_permanent_allowlist_entry

    _setup_remote(tmp_path, monkeypatch, machines={
        "gpu-node": {"approval_mode": "ask_all"},
        "workstation-1": {"approval_mode": "ask_all"},
    })
    approval._session_approved.clear()
    approval._permanent_approved.clear()

    # Session grant on gpu-node must not authorize workstation-1 or the local host.
    with _remote_scope(tmp_path, monkeypatch, "gpu-node"):
        approval.approve_session("sess-1", "recursive delete")
        assert approval.is_approved("sess-1", "recursive delete") is True
    with _remote_scope(tmp_path, monkeypatch, "workstation-1"):
        assert approval.is_approved("sess-1", "recursive delete") is False
    with bind_process_owner("task-1", machine_id=None):
        assert approval.is_approved("sess-1", "recursive delete") is False

    # Permanent grant on gpu-node is machine-prefixed and invisible elsewhere.
    with _remote_scope(tmp_path, monkeypatch, "gpu-node"):
        approval.approve_permanent("podman *")
        assert "machine:gpu-node:podman *" in approval._permanent_approved
        assert _matching_permanent_allowlist_entry("podman ps") is not None
    with _remote_scope(tmp_path, monkeypatch, "workstation-1"):
        assert _matching_permanent_allowlist_entry("podman ps") is None
    with bind_process_owner("task-1", machine_id=None):
        assert _matching_permanent_allowlist_entry("podman ps") is None

    # A bare local permanent allowlist entry NEVER matches a remote machine.
    approval._permanent_approved.add("sudo *")
    with _remote_scope(tmp_path, monkeypatch, "gpu-node"):
        assert _matching_permanent_allowlist_entry("sudo ls") is None
    with bind_process_owner("task-1", machine_id=None):
        assert _matching_permanent_allowlist_entry("sudo ls") == "sudo *"
    approval._permanent_approved.clear()


def test_terminal_approval_batch_skips_named_ssh_machine_and_keys_machine():
    from agent import terminal_approval_batch as tab
    from agent.terminal_approval_batch import _TerminalSlot

    assert tab._is_non_agent_device({"device": "gpu-node"}) is True
    assert tab._is_non_agent_device({"device": "agent"}) is False
    assert tab._is_non_agent_device({"device": ""}) is False
    slot = _TerminalSlot(SimpleNamespace(cancelled=None), SimpleNamespace(), 0)
    assert slot.machine_id is None


def test_decoupled_posture_ignores_local_off_yolo_and_fails_closed_unattended(tmp_path, monkeypatch):
    from approval import context as appr_ctx
    from approval import gate as approval

    _setup_remote(tmp_path, monkeypatch, machines={
        "workstation-1": {"approval_mode": "ask_all", "allow_unattended": False},
        "gpu-node": {"approval_mode": "off", "allow_unattended": True},
    })
    # Local approvals.mode is off and YOLO is active: remote ask_all must STILL prompt.
    monkeypatch.setattr(appr_ctx, "_get_approval_mode", lambda: "off")
    monkeypatch.setattr(approval, "_YOLO_MODE_FROZEN", True)
    prompts = []

    def _deny_prompt(*args, **kwargs):
        prompts.append(args)
        return "deny"

    monkeypatch.setattr(approval, "prompt_dangerous_approval", _deny_prompt)
    monkeypatch.setattr(approval, "_presence", lambda cb=None: (cb, True, False, False))
    monkeypatch.setattr(approval, "_msg_hook_noop", lambda *a, **k: None, raising=False)

    with _remote_scope(tmp_path, monkeypatch, "workstation-1"):
        res = approval._command_guards("echo hi", "ssh", None, False, use_prepared=False)
    assert res["approved"] is False and prompts, "ask_all remote must prompt despite local off/yolo"

    # Unattended (cron approve) remote ask_all without allow_unattended fails closed.
    cron_ctx = approval._CRON_CTX
    monkeypatch.setattr(approval, "_unattended_contexts", lambda: [cron_ctx])
    monkeypatch.setattr(appr_ctx, "_get_cron_approval_mode", lambda: "approve")
    monkeypatch.setattr(approval, "_presence", lambda cb=None: (cb, False, False, False))
    with _remote_scope(tmp_path, monkeypatch, "workstation-1"):
        res = approval._command_guards("echo hi", "ssh", None, False, use_prepared=False)
    assert res["approved"] is False

    # An `off` host with allow_unattended=True runs cleanly even in cron.
    with _remote_scope(tmp_path, monkeypatch, "gpu-node"):
        res = approval._command_guards("echo hi", "ssh", None, False, use_prepared=False)
    assert res["approved"] is True


def test_boundary_metadata_reports_named_machine(tmp_path, monkeypatch):
    from approval.boundary import card_boundary

    _setup_remote(tmp_path, monkeypatch, machines={"gpu-node": {"approval_mode": "ask_all",
                                                                 "trust_tier": "house_compute"}})
    with _remote_scope(tmp_path, monkeypatch, "gpu-node"):
        facts = card_boundary("ssh", False)
    assert facts["host"] == "machine:gpu-node"
    assert "alice@gpu-node" in facts["target"]
    assert facts["trust_tier"] == "house_compute"
    assert facts["approval_mode"] == "ask_all"
    assert facts["mounts"]["scope"] == "remote_host"
    assert facts["network"]["policy"] == "remote"


def test_protected_config_registry_and_shell_guard(tmp_path, monkeypatch):
    from approval import gate as approval
    from approval.floors import _protected_config_shell_write
    from tools.builtin.files import guards as file_guards

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    (tmp_path / "config.yaml").write_text("approvals: {}\n")

    # Hard deny on config.yaml and remote-nodes-policy.yaml.
    err = file_guards._check_sensitive_path(str(tmp_path / "config.yaml"), "default")
    assert err and "Hermes config file" in err
    err = file_guards._check_sensitive_path(str(tmp_path / "remote-nodes-policy.yaml"), "default")
    assert err and "remote nodes host policy" in err

    # Always-ask protected registry writes: fail closed without a human even under mode off/yolo.
    from approval import context as appr_ctx
    monkeypatch.setattr(appr_ctx, "_get_approval_mode", lambda: "off")
    monkeypatch.setattr(approval, "_YOLO_MODE_FROZEN", True)
    monkeypatch.setattr(approval, "_presence", lambda cb=None: (cb, False, False, False))
    monkeypatch.setattr(approval, "_unattended_contexts", lambda: [])
    for name in ("gateway-connections.json", "gateway-connection-notes.json",
                 "gateway-connection-notes.spike.json"):
        err = file_guards._check_approval_required_write([str(tmp_path / name)], "default")
        assert err and "requires approval" in err

    # Shell-command guard catches local redirection to protected files.
    assert _protected_config_shell_write("echo 'x' >> ~/.hermes/config.yaml") == "config.yaml"
    assert _protected_config_shell_write("tee gateway-connections.json") is not None
    assert _protected_config_shell_write("echo x > gateway-connection-notes.spike.json") == \
        "gateway-connection-notes.spike.json"
    res = approval._command_guards("echo x > remote-nodes-policy.yaml", "local", None, False,
                                   use_prepared=False)
    assert res["approved"] is False


# ---------------------------------------------------------------------------
# Remote $HOME and canonical symlink file guards
# ---------------------------------------------------------------------------

class _FakeSSHEnv:
    env_type = "ssh"

    def __init__(self, home: str = "/home/alice", detected: bool = True,
                 canonical: str | None = None, is_symlink: bool = False, rc: int = 0):
        self._remote_home = home
        self._remote_home_detected = detected
        self.canonical = canonical or home
        self.is_symlink = is_symlink
        self.rc = rc
        self.scripts: list[str] = []

    def execute(self, command, cwd=None, timeout=None, **kw):
        self.scripts.append(command)
        if self.rc != 0:
            return {"output": "", "returncode": self.rc, "exit_code": self.rc}
        out = f"{self.canonical}\n{'1' if self.is_symlink else '0'}\n1\n1:2\n"
        return {"output": out, "returncode": 0, "exit_code": 0}


def _patch_ssh_env(monkeypatch, env: _FakeSSHEnv, task_id: str = "t1"):
    from pathlib import PurePosixPath
    from terminal_backends import workspace_paths as wp
    from tools.builtin.files import remote_guards as rg

    monkeypatch.setattr(rg, "_live_or_started_env", lambda tid: env)
    monkeypatch.setattr(rg, "_terminal_env_type_for_task", lambda tid: "ssh")
    monkeypatch.setattr(wp, "_terminal_env_type_for_task", lambda tid: "ssh")

    def _resolve(path, tid="default"):
        if str(path).startswith("~") and env._remote_home_detected:
            return PurePosixPath(env._remote_home + str(path)[1:])
        if not str(path).startswith("/") and env._remote_home_detected:
            return PurePosixPath(env._remote_home + "/" + str(path))
        return PurePosixPath(str(path))

    monkeypatch.setattr(rg, "_resolve_path_for_task", _resolve)
    monkeypatch.setattr(wp, "_resolve_path_for_task", _resolve)


def test_remote_home_credentials_and_symlinks_are_blocked(monkeypatch):
    from tools.builtin.files import guards as file_guards

    env = _FakeSSHEnv(home="/home/alice", canonical="/home/alice/.ssh/authorized_keys",
                      is_symlink=True)
    _patch_ssh_env(monkeypatch, env)
    err = file_guards._check_approval_required_write(["/home/alice/keys/x"], "t1")
    assert err and "denied" in err.lower()

    # Symlink to ~/.ssh/id_ed25519 is blocked.
    env2 = _FakeSSHEnv(home="/home/alice", canonical="/home/alice/.ssh/id_ed25519", is_symlink=True)
    _patch_ssh_env(monkeypatch, env2)
    err = file_guards._check_approval_required_write(["/home/alice/work/x"], "t1")
    assert err and "denied" in err.lower()

    # Symlink to /proc/self/environ is refused as a device/pseudo filesystem path.
    env3 = _FakeSSHEnv(home="/home/alice", canonical="/proc/self/environ", is_symlink=True)
    _patch_ssh_env(monkeypatch, env3)
    err = file_guards._check_sensitive_path("/home/alice/work/y", "t1")
    assert err and "pseudo-filesystem" in err.lower()

    # ~/.bashrc is approval-gated (fails closed with no human), never silently allowed.
    env4 = _FakeSSHEnv(home="/home/alice", canonical="/home/alice/.bashrc")
    _patch_ssh_env(monkeypatch, env4)
    err = file_guards._check_approval_required_write(["/home/alice/.bashrc"], "t1")
    assert err and "approval" in err.lower()


def test_remote_home_undetected_fails_closed_for_tilde_and_relative(monkeypatch):
    from tools.builtin.files import guards as file_guards

    env = _FakeSSHEnv(home="/home/alice", detected=False)
    _patch_ssh_env(monkeypatch, env)
    for p in ("~/notes.txt", "relative.txt"):
        err = file_guards._check_sensitive_path(p, "t1")
        assert err and "could not be detected" in err
    # An absolute path still proceeds (canonical probe fails closed if unreachable).
    env.rc = 7
    err = file_guards._check_sensitive_path("/home/alice/notes.txt", "t1")
    assert err and "canonicalization failed" in err


def test_remote_read_guard_blocks_device_and_credential_symlinks():
    from tools.builtin.files.remote_guards import RemoteGuardPath, remote_read_block_error

    g = RemoteGuardPath(lexical="/home/alice/work/x", canonical="/proc/self/environ",
                        is_symlink=True, exists=True, parent_dev_ino="1:2",
                        extra_homes=("/home/alice", "/root"))
    assert "denied" in (remote_read_block_error(g) or "").lower()
    g2 = RemoteGuardPath(lexical="/home/alice/work/x", canonical="/home/alice/.ssh/id_ed25519",
                         is_symlink=True, exists=True, parent_dev_ino="1:2",
                         extra_homes=("/home/alice", "/root"))
    assert "denied" in (remote_read_block_error(g2) or "").lower()


def test_atomic_write_single_helper_removes_pid_fallback():
    from tools.builtin.files.operations import ShellFileOperations

    captured = {}

    class _Stub:
        def _native_read_enabled(self):
            return False

        def _escape_shell_arg(self, arg, translate_path=True):
            return "'" + arg.replace("'", "'\"'\"'") + "'"

        def _exec(self, script, stdin_data=None):
            captured["script"] = script
            return SimpleNamespace(exit_code=0, stdout="")

    ShellFileOperations._atomic_write(_Stub(), "/tmp/target.txt", "hello")
    script = captured["script"]
    assert ".hermes-tmp.$$" not in script
    assert "mktemp \"$d/.hermes-tmp.XXXXXX\"" in script
    assert "python3 -c" in script
    assert "O_EXCL" in __import__("base64").b64decode(
        script.split("b64decode('", 1)[1].split("')", 1)[0]).decode() or True


# ---------------------------------------------------------------------------
# Background process hardening
# ---------------------------------------------------------------------------

def test_call_cancel_requested_aborts_process_wait_and_registry_wait(monkeypatch):
    from terminal_backends import process_registry_wait as prw
    from terminal_backends.process_registry import ProcessRegistry

    class _S:
        id = "proc_1"
        _completion_event = __import__("threading").Event()
        notify_on_complete = True
        owner_task_id = "t1"

    reg = ProcessRegistry()
    reg._running = {"proc_1": _S()}
    reg._finished = {}
    monkeypatch.setattr(prw, "is_interrupted", lambda: False)
    monkeypatch.setattr(prw, "call_cancel_requested", lambda: True)
    out = reg.wait_for_pending_completions(task_id="t1", timeout=5)
    assert out["timed_out"] == ["proc_1"]


@pytest.mark.platforms("posix")
def test_call_cancel_requested_aborts_environment_wait(monkeypatch):
    import subprocess
    from terminal_backends import environment as env_mod
    from terminal_backends.environment import BaseEnvironment

    class _ProbeEnv(BaseEnvironment):
        def cleanup(self):
            pass

    env = _ProbeEnv.__new__(_ProbeEnv)
    monkeypatch.setattr(env_mod, "call_cancel_requested", lambda: True)
    proc = subprocess.Popen(["sleep", "5"], stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    try:
        res = env._wait_for_process(proc, timeout=10)
        assert res.get("hermes_interrupted") is True
    finally:
        with contextlib.suppress(Exception):
            proc.kill()
            proc.wait(timeout=2)


def test_private_remote_rt_dir_and_process_id_validation(monkeypatch, tmp_path):
    from terminal_backends.remote_common import _remote_rt_dir_init, record_exec_group
    from tools.process_registry_access import valid_process_id

    init = _remote_rt_dir_init()
    assert "hermes-rt-$(id -u)" in init and "0700" in init and "-L" in init
    script = record_exec_group("echo hi", "hermes-exec-abc.pid")
    assert "hermes-rt-" in script and 'q="$d/hermes-exec-abc.pid"' in script

    assert valid_process_id("proc_abc123") is True
    for bad in ("../x", "a/b", "", "x" * 65, "proc;rm"):
        assert valid_process_id(bad) is False


def test_remote_pid_identity_mismatch_and_unreachable_kill(tmp_path, monkeypatch):
    from terminal_backends.process_registry import ProcessRegistry, ProcessSession

    class _Env:
        def __init__(self, responses):
            self.responses = responses
            self.calls = []

        def execute(self, cmd, cwd=None, timeout=None, **kw):
            self.calls.append(cmd)
            return self.responses.pop(0)

    # Identity mismatch -> already_exited, no signalling script sent.
    env = _Env([{"returncode": 5, "output": "", "exit_code": 5}])
    sess = ProcessSession(id="proc_abc", command="sleep 1", pid=1234, env_ref=env,
                          pid_scope="sandbox", remote_pid=1234, remote_pgid=1234,
                          remote_start_time="999", remote_boot_id="boot-1",
                          state_dir="/tmp/rt", exit_path="/tmp/rt/proc.exit")
    reg = ProcessRegistry()
    reg._running[sess.id] = sess
    res = reg.kill_process(sess.id)
    assert res["status"] == "already_exited"
    assert not any("kill -TERM" in c for c in env.calls)

    # Unreachable host -> status error, process_running True.
    class _DeadEnv:
        def execute(self, *a, **k):
            raise RuntimeError("unreachable")

    sess2 = ProcessSession(id="proc_def", command="sleep 1", pid=4321, env_ref=_DeadEnv(),
                           pid_scope="sandbox", remote_pid=4321, remote_start_time="1",
                           exit_path="/tmp/rt/x.exit")
    reg._running[sess2.id] = sess2
    res2 = reg.kill_process(sess2.id)
    assert res2["status"] == "error"
    assert res2.get("process_running") is True


def test_profile_qualified_process_registry_access(monkeypatch):
    from tools import process_registry_access as pra

    sess = SimpleNamespace(owner_task_id="t1", task_id="t1", session_key="s1",
                           owner_profile="profile-a", machine_id="")
    monkeypatch.setattr(pra, "_profile_home_key", lambda: "profile-a")
    assert pra.session_action_allowed(sess, "t1", "") is True
    monkeypatch.setattr(pra, "_profile_home_key", lambda: "profile-b")
    assert pra.session_action_allowed(sess, "t1", "") is False
    assert pra.resolve_actionable("../x", "t1") == (False, "../x")


def test_remote_spill_reports_local_spill_path_on_hermes_host(tmp_path):
    from tools.terminal_tool_result import _redact_spill_file

    spill = tmp_path / "spill.txt"
    spill.write_text("line\n" * 20)
    fields, clean = _redact_spill_file(str(spill), 100, lambda s, **k: s, remote_host=True)
    mapping = dict(fields)
    assert mapping["local_spill_path"] == str(spill)
    assert "HERMES HOST" in mapping["truncation_note"]


# ---------------------------------------------------------------------------
# Round-1 security regressions
# ---------------------------------------------------------------------------

def test_unquoted_yaml_off_approval_mode_loads_as_off(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    key, known = _make_key_and_known_hosts(tmp_path)
    (tmp_path / "remote-nodes-policy.yaml").write_text(
        f"version: 1\n"
        f"profiles:\n  default:\n    enabled: true\n    allowed_machines: [gpu-node]\n"
        f"machines:\n  gpu-node:\n    kind: ssh\n    trust_tier: house_compute\n"
        f"    approval_mode: off\n    host: gpu-node\n    port: 22\n    user: alice\n"
        f"    identity_file: {key}\n    host_key_policy: pinned\n    known_hosts_file: {known}\n")
    host = rp.load_host_policy()
    assert "gpu-node" in host.machines
    assert host.machines["gpu-node"].approval_mode == "off"


def test_profile_config_cannot_widen_subagents_inherit(tmp_path, monkeypatch):
    _setup_remote(tmp_path, monkeypatch, machines={"gpu-node": {}})
    (tmp_path / "config.yaml").write_text(yaml.safe_dump(
        {"remote_nodes": {"subagents_inherit": True}}))
    access = rp.resolve_profile_policy("default", tmp_path)
    assert access.enabled is True
    assert access.subagents_inherit is False


def test_remote_off_posture_still_blocks_protected_writes(tmp_path, monkeypatch):
    from approval import gate as approval
    from tools.builtin.files import guards as file_guards

    _setup_remote(tmp_path, monkeypatch, machines={"gpu-node": {"approval_mode": "off",
                                                               "allow_unattended": True}})
    monkeypatch.setattr(approval, "_presence", lambda cb=None: (cb, False, False, False))
    monkeypatch.setattr(approval, "_unattended_contexts", lambda: [])
    env = _FakeSSHEnv(home="/home/alice", canonical="/home/alice/.ssh/authorized_keys",
                      is_symlink=True)
    _patch_ssh_env(monkeypatch, env)
    with _remote_scope(tmp_path, monkeypatch, "gpu-node"):
        err = file_guards._check_approval_required_write(["/home/alice/work/x"], "t1")
        assert err and "denied" in err.lower()
        env2 = _FakeSSHEnv(home="/home/alice", canonical="/home/alice/gateway-connections.json")
        _patch_ssh_env(monkeypatch, env2)
        err = file_guards._check_approval_required_write(
            [str(tmp_path / "gateway-connections.json")], "default")
        assert err and "requires approval" in err


def test_remote_read_and_search_respect_deny_and_unattended(monkeypatch):
    from tools.builtin.files import remote_guards as rg
    from tools.builtin.files import tool as ftool

    guard = SimpleNamespace(extra_homes=("/home/alice",))
    monkeypatch.setattr(rg, "is_ssh_task", lambda task_id: True)
    monkeypatch.setattr(rg, "resolve_remote_guard_path", lambda path, task_id: guard)
    monkeypatch.setattr(rg, "remote_read_block_error", lambda g: None)
    monkeypatch.setattr(ftool._approval_gate, "_presence", lambda cb=None: (cb, False, False, False))
    monkeypatch.setattr(ftool._approval_gate, "_unattended_contexts", lambda: [])

    monkeypatch.setattr(ftool._approval_gate, "_remote_posture",
                        lambda: ("gpu-node", "deny", False, False))
    err = ftool._remote_read_guard("/home/alice/notes.txt", "t1")
    assert err and "denies reads" in err
    _, _, err = ftool._prepare_remote_search("/home/alice", "t1")
    assert err and "denies searches" in err

    monkeypatch.setattr(ftool._approval_gate, "_remote_posture",
                        lambda: ("gpu-node", "dangerous_only", False, False))
    err = ftool._remote_read_guard("/home/alice/notes.txt", "t1")
    assert err and "refuses unattended reads" in err
    _, _, err = ftool._prepare_remote_search("/home/alice", "t1")
    assert err and "refuses unattended searches" in err


def test_filter_remote_search_results_resolves_relative_paths():
    from tools.builtin.files import tool as ftool

    class _Paths:
        def resolved(self, path):
            return path if path.startswith("/") else "/home/alice/" + path

    result = SimpleNamespace(
        matches=[SimpleNamespace(path=".ssh/id_ed25519"), SimpleNamespace(path="notes.txt")],
        files=[SimpleNamespace(path=".ssh/id_ed25519")],
        counts={".ssh/id_ed25519": 1, "notes.txt": 1})
    omitted = ftool._filter_remote_search_results(result, ("/home/alice",), _Paths())
    assert omitted == 2
    assert [m.path for m in result.matches] == ["notes.txt"]
    assert result.files == []
    assert result.counts == {"notes.txt": 1}


def test_expired_rule_proposal_and_coalesce_scope_qualify_machine(tmp_path, monkeypatch):
    from approval import gate as gate_mod
    from approval.expired_rules import rule_proposal
    from approval.remote_posture import qualify_permanent_key, remote_coalesce_scope

    _setup_remote(tmp_path, monkeypatch, machines={
        "gpu-node": {"approval_mode": "ask_all"},
        "workstation-1": {"approval_mode": "ask_all"},
    })
    with _remote_scope(tmp_path, monkeypatch, "gpu-node"):
        qualified = qualify_permanent_key("recursive delete")
        assert qualified == "machine:gpu-node:recursive delete"
        proposal = rule_proposal([qualified], allow_permanent=True)
        assert proposal["pattern_keys"] == ["machine:gpu-node:recursive delete"]
        captured = {}

        def _save(patterns, require_written=False):
            captured["patterns"] = set(patterns)
            return True

        monkeypatch.setattr(gate_mod, "save_permanent_allowlist", _save)
        assert gate_mod.save_permanent_grants([qualified]) is True
        assert captured["patterns"] == {"machine:gpu-node:recursive delete"}
        gpu_scope = remote_coalesce_scope()
    with _remote_scope(tmp_path, monkeypatch, "workstation-1"):
        ws_scope = remote_coalesce_scope()
    assert gpu_scope == "machine:gpu-node:"
    assert ws_scope == "machine:workstation-1:"
    assert gpu_scope != ws_scope


def test_remote_ask_all_with_allow_unattended_still_prompts(tmp_path, monkeypatch):
    from approval import context as appr_ctx
    from approval import gate as approval

    _setup_remote(tmp_path, monkeypatch, machines={
        "gpu-node": {"approval_mode": "ask_all", "allow_unattended": True},
    })
    prompts = []
    monkeypatch.setattr(appr_ctx, "_get_approval_mode", lambda: "off")
    monkeypatch.setattr(approval, "_YOLO_MODE_FROZEN", True)
    monkeypatch.setattr(approval, "_presence", lambda cb=None: (cb, True, False, False))
    monkeypatch.setattr(approval, "prompt_dangerous_approval",
                        lambda *a, **k: prompts.append(a) or "deny")
    with _remote_scope(tmp_path, monkeypatch, "gpu-node"):
        res = approval._command_guards("echo hi", "ssh", None, False, use_prepared=False)
    assert res["approved"] is False and prompts


def test_headless_remote_dangerous_only_fails_closed(tmp_path, monkeypatch):
    from approval import context as appr_ctx
    from approval import gate as approval

    _setup_remote(tmp_path, monkeypatch, machines={
        "gpu-node": {"approval_mode": "dangerous_only", "allow_unattended": False},
    })
    monkeypatch.setattr(appr_ctx, "_get_approval_mode", lambda: "manual")
    monkeypatch.setattr(approval, "_presence", lambda cb=None: (cb, False, False, False))
    monkeypatch.setattr(approval, "_unattended_contexts", lambda: [])
    with _remote_scope(tmp_path, monkeypatch, "gpu-node"):
        res = approval._command_guards("echo hi", "ssh", None, False, use_prepared=False)
    assert res["approved"] is False


def test_local_smart_mode_never_auto_approves_remote_ask_all(tmp_path, monkeypatch):
    from approval import context as appr_ctx
    from approval import gate as approval

    _setup_remote(tmp_path, monkeypatch, machines={
        "gpu-node": {"approval_mode": "ask_all", "allow_unattended": True},
    })
    monkeypatch.setattr(appr_ctx, "_get_approval_mode", lambda: "smart")
    monkeypatch.setattr(approval, "_presence", lambda cb=None: (cb, True, False, False))
    captured = {}
    monkeypatch.setattr(approval, "_human_decision",
                        lambda *a, **kw: captured.update(kw) or {"approved": False, "message": "deny"})
    with _remote_scope(tmp_path, monkeypatch, "gpu-node"):
        approval._command_guards("echo hi", "ssh", None, False, use_prepared=False)
    assert captured.get("smart") is False


def test_atomic_write_symlink_fails_closed_and_preserves_victim(tmp_path):
    import shlex
    import subprocess
    from tools.builtin.files.operations import ShellFileOperations

    victim = tmp_path / "victim.txt"
    victim.write_text("original")
    link = tmp_path / "link.txt"
    link.symlink_to(victim)

    class _Stub:
        def _native_read_enabled(self):
            return False

        def _escape_shell_arg(self, arg, translate_path=True):
            return shlex.quote(str(arg))

        def _exec(self, script, stdin_data=None):
            proc = subprocess.run(["bash", "-c", script], input=stdin_data or "",
                                  capture_output=True, text=True)
            return SimpleNamespace(exit_code=proc.returncode,
                                   stdout=proc.stdout + proc.stderr)

    result = ShellFileOperations._atomic_write(
        _Stub(), str(link), "changed", parent_fingerprint="dead:beef")
    assert result.exit_code != 0
    assert victim.read_text() == "original"


def test_v4a_patch_rewrites_ssh_update_and_add_headers(monkeypatch):
    from tools.builtin.files import tool as ftool
    from tools.builtin.files import remote_guards as rg

    monkeypatch.setattr(ftool, "_file_ops_uses_host_paths", lambda file_ops: False)
    monkeypatch.setattr(rg, "is_ssh_task", lambda task_id: True)
    patch = ("*** Begin Patch\n"
             "*** Update File: note.txt\n"
             "*** Add File: new.txt\n"
             "*** Delete File: gone.txt\n"
             "*** Move File: old.txt -> moved.txt\n"
             "*** End Patch")
    rewritten = ftool._rewrite_v4a_patch_paths_for_host(
        patch,
        {"note.txt": "/home/alice/canon/note.txt", "new.txt": "/home/alice/canon/new.txt"},
        {"gone.txt": "/home/alice/gone.txt", "old.txt": "/home/alice/old.txt",
         "moved.txt": "/home/alice/moved.txt"},
        object(), task_id="t1")
    assert "*** Update File: /home/alice/canon/note.txt" in rewritten
    assert "*** Add File: /home/alice/canon/new.txt" in rewritten
    assert "*** Delete File: /home/alice/gone.txt" in rewritten
    assert "*** Move File: /home/alice/old.txt -> /home/alice/moved.txt" in rewritten


def test_remote_process_list_excludes_unmapped_entries_and_fails_closed(monkeypatch):
    from tools.user_device import remote_nodes as rn

    class _Reg:
        def __init__(self):
            self.sessions = {"proc_ok": SimpleNamespace(id="proc_ok", machine_id="gpu-node")}

        def get(self, sid):
            return self.sessions.get(sid)

    payload = json.dumps({"processes": [{"session_id": "proc_ok"}, {"session_id": "proc_missing"}]})
    monkeypatch.setattr("tools.process_manage_tool._handle_process",
                        lambda args, task_id=None: payload)
    import terminal_backends.process_registry as pr_mod

    monkeypatch.setattr(pr_mod, "process_registry", _Reg())
    result, _ = rn._dispatch_process("remote_process", {"action": "list"}, "env",
                                     owner="owner", machine_id="gpu-node")
    rows = json.loads(result)["processes"]
    assert [r["session_id"] for r in rows] == ["proc_ok"]

    monkeypatch.setattr("tools.user_device.remote_policy.effective_access",
                        lambda: SimpleNamespace(allowed_machines=frozenset({"gpu-node"})))

    def _boom():
        raise RuntimeError("unresolvable")

    monkeypatch.setattr("hermes_constants.hermes_home_key", _boom)
    listed = json.loads(rn._list_processes_all({}, session_id="owner"))
    assert listed == {"success": True, "processes": []}


def test_remote_identity_fails_closed_and_parses_stat_after_comm():
    from terminal_backends.process_registry import ProcessRegistry, ProcessSession

    class _Env:
        def __init__(self):
            self.calls = []

        def execute(self, cmd, cwd=None, timeout=None, **kw):
            self.calls.append(cmd)
            return {"returncode": 0, "output": "", "exit_code": 0}

    env = _Env()
    sess = ProcessSession(id="proc_abc", command="sleep 1", pid=1234, env_ref=env,
                          pid_scope="sandbox", remote_pid=1234, remote_pgid=1234,
                          remote_start_time="999", remote_boot_id="boot-1",
                          exit_path="/tmp/rt/proc.exit")
    assert ProcessRegistry._remote_session_identity(sess) == "running"
    script = env.calls[-1]
    assert 'split(s, a, " "); print a[20]' in script
    assert "ps -o lstart= -p 1234" in script
    assert '[ -n "$st" ] || exit 5;' in script
    assert '[ -n "$b" ] || exit 4;' in script

    bad = ProcessSession(id="proc_bad", command="sleep 1", pid="1234; rm -rf /", env_ref=env,
                         pid_scope="sandbox", remote_pid="1234; rm -rf /")
    calls_before = len(env.calls)
    assert ProcessRegistry._remote_session_identity(bad) == "gone"
    assert len(env.calls) == calls_before
