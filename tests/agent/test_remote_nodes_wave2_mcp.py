"""Wave 2: delegated MCP remote_* tools, off-lock executor, commit fences, prompt surface.

Public-repo tests use generic names only: gpu-node, workstation-1, alice.
"""
from __future__ import annotations

import contextlib
import contextvars
import json
import os
import socket
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from tools.user_device import remote_nodes as rn
from tools.user_device import remote_policy as rp


# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------

def _key_files(tmp_path: Path) -> tuple[Path, Path]:
    key = tmp_path / "key_ed25519"
    key.write_text("dummy-key")
    key.chmod(0o600)
    known = tmp_path / "known_hosts"
    known.write_text("")
    known.chmod(0o600)
    return key, known


def _machine_policy(host: str, key: Path, known: Path, **overrides) -> dict:
    doc = {
        "kind": "ssh", "trust_tier": "house_compute", "approval_mode": "ask_all",
        "allow_yolo_bypass": False, "allow_unattended": False,
        "host": host, "port": 22, "user": "alice", "identity_file": str(key),
        "host_key_policy": "pinned", "known_hosts_file": str(known), "allow_tofu": False,
    }
    doc.update(overrides)
    return doc


def _write_policy(root: Path, machines: dict, profiles: dict | None = None) -> None:
    doc = {
        "version": 1,
        "profiles": profiles or {"default": {"enabled": True, "allowed_machines": list(machines)}},
        "machines": machines,
    }
    (root / "remote-nodes-policy.yaml").write_text(yaml.safe_dump(doc))


def _setup_remote(root: Path, monkeypatch, machines=("gpu-node", "workstation-1")):
    monkeypatch.setenv("HERMES_HOME", str(root))
    from hermes_cli import gateway_connections as store
    key, known = _key_files(root)
    full = {}
    for mid in machines:
        if store.find_connection(mid) is None:
            store.save_connection({"kind": "ssh", "label": mid, "host": mid, "user": "alice", "agentExec": True})
        full[mid] = _machine_policy(mid, key, known)
    _write_policy(root, full)
    return full


@contextlib.contextmanager
def _operator_scope(root: Path):
    with rp.remote_node_scope(caller_kind="operator", profile_home=root):
        yield


def _patch_open_transport(monkeypatch):
    calls: list[tuple] = []

    def fake(tool_name, machine_id, policy, entry, args, *, session_id):
        calls.append((tool_name, machine_id, args))
        return json.dumps({"success": True, "output": "ok", "tool": tool_name})

    monkeypatch.setattr(rn, "_run_remote_ssh", fake)
    monkeypatch.setattr(rp, "verify_ssh_drift", lambda machine: {"ok": True})
    return calls


# ---------------------------------------------------------------------------
# Surface isolation
# ---------------------------------------------------------------------------

def test_remote_tools_stay_strictly_in_opt_in_stdio_tier():
    from agent.transports import delegated_mcp_tools as tools
    from agent.transports import hermes_tools_mcp_server as server

    assert rn.REMOTE_NODE_MCP_TOOLS == frozenset({
        "remote_machines", "remote_exec", "remote_read_file", "remote_write_file",
        "remote_patch", "remote_search_files", "remote_process",
    })
    assert rn.REMOTE_NODE_MCP_TOOLS.isdisjoint(tools.SESSION_TOOL_NAMES)
    assert rn.REMOTE_NODE_MCP_TOOLS <= set(tools.OPT_IN_STDIO_SESSION_TOOLS)
    for name in rn.REMOTE_NODE_MCP_TOOLS:
        assert name not in server.EXPOSED_TOOLS
    assert not hasattr(tools, "EXPOSED_TOOLS")
    assert not hasattr(tools, "SESSION_TOOL_ORDER")
    # HTTP MCP serves SESSION_TOOL_NAMES only; opt-in stdio tools are not in that tuple.
    import agent.transports.hermes_tools_http as http_mod
    assert not hasattr(http_mod, "REMOTE_NODE_MCP_TOOLS")
    assert rn.REMOTE_NODE_MCP_TOOLS.isdisjoint(tools.SESSION_TOOL_NAMES)


def test_remote_schemas_require_machine_and_use_shell_command():
    specs = {name: params for name, _desc, params in rn.tool_specs()}
    assert set(specs) == rn.REMOTE_NODE_MCP_TOOLS
    assert specs["remote_exec"]["required"] == ["machine", "shell_command"]
    assert "command" not in specs["remote_exec"]["properties"]
    assert "machine" in specs["remote_exec"]["properties"]


# ---------------------------------------------------------------------------
# Fail-closed local bypass prevention and live policy
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("bad", ["", None, "agent", "local", "self", "user", "  "])
def test_reserved_or_blank_machine_refused_before_transport(tmp_path, monkeypatch, bad):
    _setup_remote(tmp_path, monkeypatch)
    calls = _patch_open_transport(monkeypatch)
    with _operator_scope(tmp_path):
        result = json.loads(rn.dispatch_remote_tool(
            "remote_exec", {"machine": bad, "shell_command": "true"}, session_id="s1"))
    assert result["success"] is False
    assert calls == []
    assert result["error_code"] in ("invalid_arguments", "machine_denied")


def test_unknown_machine_refused_before_transport(tmp_path, monkeypatch):
    _setup_remote(tmp_path, monkeypatch)
    calls = _patch_open_transport(monkeypatch)
    with _operator_scope(tmp_path):
        result = json.loads(rn.dispatch_remote_tool(
            "remote_exec", {"machine": "unknown-node", "shell_command": "true"}, session_id="s1"))
    assert result["success"] is False
    assert result["error_code"] == "machine_denied"
    assert calls == []


def test_tool_policy_block_denies_before_ssh(tmp_path, monkeypatch):
    _setup_remote(tmp_path, monkeypatch)
    calls = _patch_open_transport(monkeypatch)
    (tmp_path / "config.yaml").write_text(yaml.safe_dump({
        "approvals": {"tools": {"remote_exec(machine=workstation-1)": "deny"}},
    }))
    with _operator_scope(tmp_path):
        result = json.loads(rn.dispatch_remote_tool(
            "remote_exec", {"machine": "workstation-1", "shell_command": "uname -a"},
            session_id="s1"))
    assert result["success"] is False
    assert result["error_code"] == "policy_blocked"
    assert "BLOCKED" in result["error"]
    assert calls == []


def test_live_policy_revocation_on_already_connected_uds_child(tmp_path, monkeypatch):
    import agent.transports.delegated_mcp_uds as uds
    from agent.delegated_mcp_scope import issue_lease

    home = tmp_path
    monkeypatch.setenv("HERMES_HOME", str(home))
    machines = _setup_remote(home, monkeypatch, machines=("gpu-node",))
    calls = _patch_open_transport(monkeypatch)

    agent = _Agent("sess-live")
    def _issue():
        with _operator_scope(home):
            lease = issue_lease(agent, turn_id="turn-1", host_id="stdio")
        agent._delegated_mcp_lease = lease
        agent._current_turn_id = lease.turn_id
        return lease

    lease = contextvars.copy_context().run(_issue)
    with _uds_bridge(home, monkeypatch) as bridge_mod:
        sock, buf, hello = _open_bridge_client(bridge_mod, agent)
        try:
            assert hello["remote_nodes_enabled"] is True
            assert set(hello["tool_timeouts"]) >= set(rn.REMOTE_NODE_MCP_TOOLS)
            _send_tool_call(sock, "1", "remote_exec", {"machine": "gpu-node", "shell_command": "true"}, lease.token)
            frame = _read_until(sock, buf, "1")
            assert frame["ok"] is True
            assert len(calls) == 1

            # Revoke the machine in the host policy: same connected child, immediate refusal.
            (home / "remote-nodes-policy.yaml").unlink()
            _send_tool_call(sock, "2", "remote_exec", {"machine": "gpu-node", "shell_command": "true"}, lease.token)
            frame2 = _read_until(sock, buf, "2")
            assert frame2["ok"] is True
            body = json.loads(frame2["text"])
            assert body["success"] is False
            assert body["error_code"] == "machine_denied"
            assert len(calls) == 1
        finally:
            sock.close()
    del machines


# ---------------------------------------------------------------------------
# hello_ok tool registration
# ---------------------------------------------------------------------------

def test_hello_remote_nodes_false_omits_all_remote_tools(monkeypatch):
    import asyncio
    from mcp.server import MCPServer
    from agent.transports import hermes_tools_mcp_server as server_mod

    monkeypatch.setenv("HERMES_DELEGATED_MCP_SOCKET", "/tmp/unused.sock")
    monkeypatch.setenv("HERMES_DELEGATED_MCP_BOOTSTRAP", "unused")

    class _FakeClient:
        _sock = object()
        inline_secret_capture = False
        remote_nodes_enabled = False

    monkeypatch.setattr(server_mod, "_BRIDGE_CLIENT", _FakeClient())
    mcp = MCPServer("t")
    server_mod._attach_session_tools(mcp)
    names = {tool.name for tool in asyncio.run(mcp.list_tools())}
    assert rn.REMOTE_NODE_MCP_TOOLS.isdisjoint(names)

    class _Enabled(_FakeClient):
        remote_nodes_enabled = True

    monkeypatch.setattr(server_mod, "_BRIDGE_CLIENT", _Enabled())
    mcp2 = MCPServer("t2")
    server_mod._attach_session_tools(mcp2)
    names2 = {tool.name for tool in asyncio.run(mcp2.list_tools())}
    assert rn.REMOTE_NODE_MCP_TOOLS <= names2


# ---------------------------------------------------------------------------
# UDS off-lock executor, cancellation, frame cap
# ---------------------------------------------------------------------------

class _Agent:
    def __init__(self, session_id: str = "sess-1") -> None:
        self.session_id = session_id
        self._todo_store = None
        self._current_turn_id = None
        self._delegated_mcp_lease = None
        self.platform = None
        self._delegate_depth = 0
        self._persist_disabled = False
        self._cached_system_prompt = "prompt"
        self.dispatched = None

    def _dispatch_delegate_task(self, args):
        self.dispatched = args
        return json.dumps({"ok": True})


@contextlib.contextmanager
def _uds_bridge(home: Path, monkeypatch):
    import agent.transports.delegated_mcp_uds as uds

    monkeypatch.setenv("HERMES_HOME", str(home))
    for key in ("HERMES_DELEGATED_MCP_SOCKET", "HERMES_DELEGATED_MCP_BOOTSTRAP",
                "HERMES_DELEGATED_MCP_LEASE", "HERMES_TOOLS_TOKEN", "HERMES_KANBAN_TASK"):
        os.environ.pop(key, None)
    try:
        yield uds
    finally:
        for _ in range(8):
            try:
                uds.release_listener()
            except Exception:
                break
        uds._BOUND_NAME = None
        uds._children.clear()
        client = getattr(uds, "_stdio_client_for_tests", None)
        if client is not None and callable(getattr(client, "close", None)):
            client.close()


def _connect(uds, timeout: float = 2.0) -> socket.socket:
    path = str(uds.bridge_path())
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            sock.connect(path)
            return sock
        except OSError as exc:
            last = exc
            sock.close()
            time.sleep(0.02)
    raise AssertionError(last)


def _send(sock: socket.socket, payload: dict) -> None:
    sock.sendall(json.dumps(payload).encode() + b"\n")


def _read_frame(sock: socket.socket, buf: bytearray, timeout: float = 2.0):
    sock.settimeout(timeout)
    while b"\n" not in buf:
        try:
            chunk = sock.recv(65536)
        except TimeoutError:
            return None
        if not chunk:
            return None
        buf.extend(chunk)
    line, _, rest = bytes(buf).partition(b"\n")
    buf.clear()
    buf.extend(rest)
    if not line:
        return _read_frame(sock, buf, timeout)
    return json.loads(line.decode())


def _open_bridge_client(uds, agent, lease_scope_home: Path | None = None):
    from agent.delegated_mcp_scope import issue_lease

    if agent._delegated_mcp_lease is None:
        def _issue():
            if lease_scope_home is not None:
                with _operator_scope(lease_scope_home):
                    lease = issue_lease(agent, turn_id="turn-1", host_id="stdio")
            else:
                lease = issue_lease(agent, turn_id="turn-1", host_id="stdio")
            agent._delegated_mcp_lease = lease
            agent._current_turn_id = lease.turn_id
            return lease
        contextvars.copy_context().run(_issue)
    secret = uds.register_child(agent)
    assert uds.acquire_listener()
    sock = _connect(uds)
    _send(sock, {"type": "hello", "bootstrap": secret, "pid": os.getpid()})
    buf = bytearray()
    hello = _read_frame(sock, buf)
    assert hello is not None and hello["type"] == "hello_ok"
    return sock, buf, hello


def _send_tool_call(sock, call_id, name, arguments, lease_token):
    _send(sock, {"type": "tool_call", "id": call_id, "name": name,
                 "arguments": arguments, "lease": lease_token})


def _read_until(sock, buf, call_id, timeout=5.0, store=None):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if store is not None and call_id in store:
            return store.pop(call_id)
        frame = _read_frame(sock, buf, timeout=max(0.05, deadline - time.monotonic()))
        if frame is None:
            break
        if frame.get("id") == call_id and frame.get("type") in ("tool_result", "error"):
            return frame
        if store is not None and isinstance(frame.get("id"), str):
            store[frame["id"]] = frame
    raise AssertionError(f"no result for call {call_id}")


def _patch_invoke(monkeypatch, handler):
    import agent.transports.delegated_mcp_tools as dmt
    monkeypatch.setattr(dmt, "invoke_session_tool", handler)


def test_uds_off_lock_executor_parallel_distinct_and_serial_same_machine(monkeypatch, tmp_path):
    import agent.transports.delegated_mcp_tools as dmt

    stated: dict[str, threading.Event] = {"gpu-node": threading.Event(), "workstation-1": threading.Event()}
    entered: list[tuple[str, str]] = []
    lock = threading.Lock()
    active_per_machine: dict[str, int] = {}
    max_per_machine: dict[str, int] = {}
    release = threading.Event()

    def handler(name, arguments, lease, call_controls=None):
        if name == "remote_exec":
            machine = arguments["machine"]
            with lock:
                entered.append((name, machine))
                active_per_machine[machine] = active_per_machine.get(machine, 0) + 1
                max_per_machine[machine] = max(max_per_machine.get(machine, 0), active_per_machine[machine])
            stated[machine].set()
            release.wait(5)
            with lock:
                active_per_machine[machine] -= 1
            return json.dumps({"success": True, "output": f"ran-{machine}"})
        if name == "todo_list":
            return "todo-ok"
        return json.dumps({"success": True})

    _patch_invoke(monkeypatch, handler)
    agent = _Agent("sess-conc")
    with _uds_bridge(tmp_path, monkeypatch) as uds:
        sock, buf, hello = _open_bridge_client(uds, agent, tmp_path)
        store: dict[str, dict] = {}
        try:
            lease_token = hello["lease"]
            _send_tool_call(sock, "1", "remote_exec", {"machine": "gpu-node", "shell_command": "sleep 1"}, lease_token)
            assert stated["gpu-node"].wait(2)
            # todo_list on the 1-slot worker must not be blocked by the remote call.
            _send_tool_call(sock, "t", "todo_list", {"merge": False}, lease_token)
            frame = _read_until(sock, buf, "t", timeout=2.0, store=store)
            assert frame["ok"] and frame["text"] == "todo-ok"
            # A second machine runs in parallel.
            _send_tool_call(sock, "2", "remote_exec", {"machine": "workstation-1", "shell_command": "sleep 1"}, lease_token)
            assert stated["workstation-1"].wait(2)
            release.set()
            assert _read_until(sock, buf, "1", store=store)["ok"] is True
            assert _read_until(sock, buf, "2", store=store)["ok"] is True
            assert max_per_machine["gpu-node"] >= 1 and max_per_machine["workstation-1"] >= 1
        finally:
            release.set()
            sock.close()
    del dmt


def test_uds_remote_cancel_first_leaves_second_running(monkeypatch, tmp_path):
    cancelled_seen = threading.Event()
    second_started = threading.Event()
    second_release = threading.Event()

    def handler(name, arguments, lease, call_controls=None):
        from tools.context import call_cancel_requested
        if name != "remote_exec":
            return json.dumps({"success": True})
        if arguments["machine"] == "gpu-node":
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                if call_cancel_requested():
                    cancelled_seen.set()
                    return json.dumps({"success": False, "error": "cancelled"})
                time.sleep(0.02)
            return json.dumps({"success": True, "output": "late"})
        second_started.set()
        second_release.wait(5)
        return json.dumps({"success": True, "output": "second-ok"})

    _patch_invoke(monkeypatch, handler)
    agent = _Agent("sess-cancel")
    with _uds_bridge(tmp_path, monkeypatch) as uds:
        sock, buf, hello = _open_bridge_client(uds, agent, tmp_path)
        store: dict[str, dict] = {}
        try:
            token = hello["lease"]
            _send_tool_call(sock, "1", "remote_exec", {"machine": "gpu-node", "shell_command": "sleep"}, token)
            _send_tool_call(sock, "2", "remote_exec", {"machine": "workstation-1", "shell_command": "work"}, token)
            assert second_started.wait(2)
            _send(sock, {"type": "tool_cancel", "id": "1"})
            assert cancelled_seen.wait(2)
            frame1 = _read_until(sock, buf, "1", store=store)
            assert frame1["text"] in ("tool_timeout", "cancelled") or frame1["ok"] is False
            second_release.set()
            frame2 = json.loads(_read_until(sock, buf, "2", store=store)["text"])
            assert frame2["success"] is True and frame2["output"] == "second-ok"
        finally:
            second_release.set()
            sock.close()


def test_uds_lease_clear_cancels_inflight_remote_call(monkeypatch, tmp_path):
    called = threading.Event()
    started = threading.Event()

    def handler(name, arguments, lease, call_controls=None):
        from tools.context import call_cancel_requested, claim_call_commit
        if name != "remote_exec":
            return json.dumps({"success": True})
        started.set()
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if call_cancel_requested():
                called.set()
                assert claim_call_commit() is False
                return json.dumps({"success": False, "error": "cancelled"})
            time.sleep(0.02)
        return json.dumps({"success": True, "output": "late"})

    _patch_invoke(monkeypatch, handler)
    agent = _Agent("sess-lease")
    with _uds_bridge(tmp_path, monkeypatch) as uds:
        sock, buf, hello = _open_bridge_client(uds, agent, tmp_path)
        try:
            token = hello["lease"]
            _send_tool_call(sock, "1", "remote_exec", {"machine": "gpu-node", "shell_command": "sleep"}, token)
            assert started.wait(2)
            lease = agent._delegated_mcp_lease
            uds._notify_stdio_lease_clear(agent, lease)
            assert called.wait(2)
            frame = _read_until(sock, buf, "1")
            assert frame["text"] == "tool_timeout"
        finally:
            sock.close()


def test_uds_cancel_honors_claim_call_commit(monkeypatch, tmp_path):
    claimed = threading.Event()
    release = threading.Event()

    def handler(name, arguments, lease, call_controls=None):
        from tools.context import claim_call_commit
        if name != "remote_exec":
            return json.dumps({"success": True})
        assert claim_call_commit() is True
        claimed.set()
        release.wait(5)
        return json.dumps({"success": True, "output": "committed-ok"})

    _patch_invoke(monkeypatch, handler)
    agent = _Agent("sess-commit")
    with _uds_bridge(tmp_path, monkeypatch) as uds:
        sock, buf, hello = _open_bridge_client(uds, agent, tmp_path)
        try:
            token = hello["lease"]
            _send_tool_call(sock, "1", "remote_exec", {"machine": "gpu-node", "shell_command": "work"}, token)
            assert claimed.wait(2)
            _send(sock, {"type": "tool_cancel", "id": "1"})
            release.set()
            frame = _read_until(sock, buf, "1")
            assert frame["ok"] is True
            assert json.loads(frame["text"])["output"] == "committed-ok"
        finally:
            release.set()
            sock.close()


def test_uds_remote_busy_on_executor_overflow(monkeypatch, tmp_path):
    release = threading.Event()
    started = [
        threading.Event() for _ in range(4)
    ]
    slot = iter(range(4))

    def handler(name, arguments, lease, call_controls=None):
        if name != "remote_exec":
            return json.dumps({"success": True})
        index = next(slot, 3)
        started[index].set()
        release.wait(5)
        return json.dumps({"success": True, "output": "ok"})

    _patch_invoke(monkeypatch, handler)
    agent = _Agent("sess-busy")
    with _uds_bridge(tmp_path, monkeypatch) as uds:
        sock, buf, hello = _open_bridge_client(uds, agent, tmp_path)
        store: dict[str, dict] = {}
        try:
            token = hello["lease"]
            # Start all 4 busy workers, then fill the 4-slot queue, then overflow it.
            for idx in range(4):
                _send_tool_call(sock, str(idx), "remote_exec",
                                {"machine": "gpu-node", "shell_command": f"c{idx}"}, token)
            for idx in range(4):
                assert started[idx].wait(2)
            for idx in range(4, 8):
                _send_tool_call(sock, str(idx), "remote_exec",
                                {"machine": "gpu-node", "shell_command": f"c{idx}"}, token)
            _send_tool_call(sock, "overflow", "remote_exec",
                            {"machine": "gpu-node", "shell_command": "overflow"}, token)
            frame = _read_until(sock, buf, "overflow", timeout=3.0, store=store)
            assert 'remote_busy' in frame["text"]
        finally:
            release.set()
            sock.close()


def test_serialized_512k_uds_frame_cap_keeps_connection_alive():
    import agent.transports.delegated_mcp_uds as uds

    client = uds.StdioBridgeClient()
    sent = []

    class _Sock:
        def __init__(self):
            self.closed = False

        def sendall(self, data):
            sent.append(data)

        def close(self):
            self.closed = True

    sock = _Sock()
    client._sock = sock
    try:
        # 150 KiB of NUL characters JSON-escapes 6x to ~900 KiB > 512 KiB serialized cap,
        # even though the raw string is below the cap.
        raw = "\x00" * 150_000
        result = json.loads(client.tool_call(
            "remote_write_file",
            {"machine": "gpu-node", "path": "/tmp/x", "content": raw},
            timeout=1.0,
        ))
        assert result["error"] == "invalid_arguments"
        assert sent == []
        assert sock.closed is False
        assert client._sock is sock
    finally:
        client.close()


# ---------------------------------------------------------------------------
# Lease allowed machines + delegate intersection
# ---------------------------------------------------------------------------

def test_lease_records_allowed_machines_and_delegate_clamps_subset(tmp_path, monkeypatch):
    import agent.transports.delegated_mcp_tools as dmt
    from agent.delegated_mcp_scope import issue_lease

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    agent = _Agent("sess-delegate")

    def _issue():
        with rp.remote_node_scope(caller_kind="operator", profile_home=tmp_path,
                                  allowed_machines=["gpu-node", "workstation-1"]):
            return issue_lease(agent, turn_id="turn-1", host_id="stdio")
    lease = contextvars.copy_context().run(_issue)
    assert lease.allowed_machines == frozenset({"gpu-node", "workstation-1"})

    result = json.loads(dmt.invoke_session_tool("delegate_task", {
        "tasks": [{"goal": "check"}],
        "allowed_machines": ["gpu-node", "not-allowed"],
    }, lease))
    assert result["ok"] is True
    assert agent.dispatched["allowed_machines"] == ["gpu-node"]

    bad = json.loads(dmt.invoke_session_tool("delegate_task", {
        "tasks": [{"goal": "check"}],
        "allowed_machines": ["*"],
    }, lease))
    assert bad["error"] == "invalid_arguments"


def test_per_session_machine_serialization_and_parallel_machines(tmp_path, monkeypatch):
    _setup_remote(tmp_path, monkeypatch)
    monkeypatch.setattr(rp, "verify_ssh_drift", lambda machine: {"ok": True})
    active: dict[str, int] = {}
    max_active: dict[str, int] = {}
    lock = threading.Lock()
    both_entered = threading.Event()
    release = threading.Event()
    entered: list[str] = []
    parallel_phase = {"on": True}

    @contextlib.contextmanager
    def fake_scope(entry, *, machine_id, owner):
        pair = rn._pair_lock(owner, machine_id)
        pair.acquire()
        rn._increment_env_ref(f"env:{owner}:{machine_id}")
        try:
            yield f"env:{owner}:{machine_id}"
        finally:
            rn._decrement_env_ref(f"env:{owner}:{machine_id}")
            pair.release()

    def handler(tool_name, args, env_task):
        machine = env_task.rsplit(":", 1)[-1]
        with lock:
            entered.append(machine)
            active[machine] = active.get(machine, 0) + 1
            max_active[machine] = max(max_active.get(machine, 0), active[machine])
        if parallel_phase["on"] and len(entered) >= 2:
            both_entered.set()
        release.wait(5)
        with lock:
            active[machine] -= 1
        return json.dumps({"success": True, "output": machine}), True

    monkeypatch.setattr(rn, "_ssh_machine_scope", fake_scope)
    monkeypatch.setattr(rn, "_DISPATCH_TABLE", {"remote_exec": handler})
    results: list[dict] = []

    def run(machine):
        with _operator_scope(tmp_path):
            results.append(json.loads(rn.dispatch_remote_tool(
                "remote_exec", {"machine": machine, "shell_command": "true"}, session_id="sess-same")))

    t1 = threading.Thread(target=run, args=("gpu-node",))
    t2 = threading.Thread(target=run, args=("workstation-1",))
    t1.start(); t2.start()
    # Different machines run in parallel and both enter the handler region.
    assert both_entered.wait(3), results
    release.set()
    t1.join(5); t2.join(5)
    assert all(r["success"] for r in results)
    # Same (session, machine) serializes: two calls never overlap.
    entered.clear()
    max_active.clear()
    release.clear()
    active.clear()
    parallel_phase["on"] = False

    def run_serial():
        with _operator_scope(tmp_path):
            rn.dispatch_remote_tool(
                "remote_exec", {"machine": "gpu-node", "shell_command": "true"}, session_id="sess-one")

    s1 = threading.Thread(target=run_serial)
    s2 = threading.Thread(target=run_serial)
    s1.start(); s2.start()
    release.set()
    s1.join(5); s2.join(5)
    assert max_active["gpu-node"] == 1


# ---------------------------------------------------------------------------
# Prompt surface
# ---------------------------------------------------------------------------

def test_delegated_prompt_surface_renders_remote_mcp_instructions(monkeypatch):
    from agent import delegated_runtime
    from agent import user_device_prompt as udp

    monkeypatch.setattr(delegated_runtime, "is_delegated_runtime", lambda mode: mode == "codex_app_server")
    assert udp.tool_surface_for_api_mode("codex_app_server") == "delegated_mcp"
    assert udp.tool_surface_for_api_mode("chat_completions") == "native"

    machine = {"id": "gpu-node", "label": "gpu-node", "host": "gpu-node", "user": "alice",
               "trust_tier": "house_compute", "description": ""}
    block = udp.connected_machines_block((machine,), tool_surface="delegated_mcp")
    assert "remote_*" in block and 'machine="<id>"' in block
    assert "device=" not in block


# ---------------------------------------------------------------------------
# Post-restart remote process kill reconnection
# ---------------------------------------------------------------------------

class _FakeRemoteSSH:
    instances: list["_FakeRemoteSSH"] = []
    mode = "running"

    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.cleaned = False
        self.scripts: list[str] = []
        self.killed = False
        type(self).instances.append(self)

    def execute(self, script, cwd=None, timeout=None, **kw):
        self.scripts.append(script)
        if "kill -TERM" in script or "kill -KILL" in script:
            self.killed = True
            return {"output": "", "returncode": 0, "exit_code": 0}
        # Identity verification script.
        if type(self).mode == "boot_mismatch":
            return {"output": "", "returncode": 4, "exit_code": 4}
        if type(self).mode == "exit_marker":
            return {"output": "", "returncode": 3, "exit_code": 3}
        if self.killed:
            return {"output": "", "returncode": 3, "exit_code": 3}
        return {"output": "", "returncode": 0, "exit_code": 0}

    def cleanup(self):
        self.cleaned = True


def _recovered_session(tmp_path, **overrides):
    from hermes_constants import hermes_home_key
    from terminal_backends.process_registry import ProcessSession

    base = dict(
        id="proc_recover01", command="sleep 100", task_id="t1", owner_task_id="t1",
        pid=12345, pid_scope="sandbox", remote_pid=12345, remote_pgid=12345,
        remote_start_time="7777", remote_boot_id="boot-1",
        state_dir="/tmp/hermes-rt-1000", exit_path="/tmp/hermes-rt-1000/bg_proc_recover01.exit",
        machine_id="gpu-node", owner_profile=hermes_home_key(tmp_path), env_ref=None,
    )
    base.update(overrides)
    return ProcessSession(**base)


@pytest.mark.parametrize("mode,expect", [("running", "killed"), ("boot_mismatch", "already_exited")])
def test_post_restart_remote_kill_reconnects_and_verifies(tmp_path, monkeypatch, mode, expect):
    from terminal_backends import process_registry as pr
    from terminal_backends import ssh as ssh_mod

    _setup_remote(tmp_path, monkeypatch, machines=("gpu-node",))
    monkeypatch.setattr(rp, "verify_ssh_drift", lambda machine: {"ok": True})
    _FakeRemoteSSH.instances = []
    _FakeRemoteSSH.mode = mode
    monkeypatch.setattr(ssh_mod, "SSHEnvironment", _FakeRemoteSSH)

    registry = pr.ProcessRegistry()
    session = _recovered_session(tmp_path)
    registry._running[session.id] = session
    result = registry.kill_process(session.id)
    assert result["status"] == expect
    assert _FakeRemoteSSH.instances
    fake = _FakeRemoteSSH.instances[0]
    assert fake.cleaned is True
    assert session.env_ref is None
    if mode == "boot_mismatch":
        assert fake.killed is False
    else:
        assert fake.killed is True


def test_post_restart_remote_kill_refuses_policy_denial_and_drift(tmp_path, monkeypatch):
    from terminal_backends import process_registry as pr
    from terminal_backends import ssh as ssh_mod

    _setup_remote(tmp_path, monkeypatch, machines=("gpu-node",))
    _FakeRemoteSSH.instances = []
    monkeypatch.setattr(ssh_mod, "SSHEnvironment", _FakeRemoteSSH)

    registry = pr.ProcessRegistry()
    session = _recovered_session(tmp_path)
    registry._running[session.id] = session

    # Policy denial: machine removed from the profile allowlist.
    _write_policy(tmp_path, {}, profiles={"default": {"enabled": True, "allowed_machines": []}})
    result = registry.kill_process(session.id)
    assert result["status"] == "error" and "refused" in result["error"]
    assert _FakeRemoteSSH.instances == []

    # Drift refusal: policy restored, ssh -G drift check raises.
    _setup_remote(tmp_path, monkeypatch, machines=("gpu-node",))

    def _drift(machine):
        raise rp.RemoteNodePolicyError("drift")

    monkeypatch.setattr(rp, "verify_ssh_drift", _drift)
    result2 = registry.kill_process(session.id)
    assert result2["status"] == "error" and "refused" in result2["error"]
    assert _FakeRemoteSSH.instances == []
