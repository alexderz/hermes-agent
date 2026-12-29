"""SSH-only agent machines: probing, caching, connect-on-demand and relay refusals.

Covers the backend half of the agentExec SSH machine fix: a host saved for agent tools
(no remote Hermes) is probed over a plain SSH exec and cached, never treated as a remote
Hermes gateway; a cold remote-Hermes SSH entry is never dialed by background polls.
"""
from __future__ import annotations

import json
import threading
import time
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from hermes_cli import gateway_connections as store
from hermes_cli import gateway_connections_reach as reach
from hermes_cli import gateway_connections_ssh as ssh
from hermes_cli import gateway_connections_ssh_agent as agent
from hermes_cli.gateway_connections_ssh_transport import SshReachError
from tests.hermes_cli.test_webapp_socket_tickets import _SESSION, serve_webapp


@pytest.fixture(autouse=True)
def clean_ssh_agent_state():
    agent.clear_all_state()
    yield
    agent.clear_all_state()


@pytest.fixture
def home(monkeypatch, tmp_path):
    root = tmp_path / ".hermes"
    root.mkdir()
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("HERMES_HOME", str(root))
    return root


@pytest.fixture
def webapp(tmp_path, monkeypatch):
    return serve_webapp(tmp_path, monkeypatch)


def _save_ssh(**overrides) -> dict:
    payload = {"kind": "ssh", "label": "GPU box", "host": "gpu-box.example", "user": "fixture"}
    payload.update(overrides)
    return store.save_connection(payload)[0]


def _probe_result(*, installed: bool = False) -> dict:
    return {
        "ok": True,
        "os": "Linux",
        "arch": "arm64",
        "hostname": "gpu-box",
        "hermes_installed": installed,
        "hermes_path": "/usr/local/bin/hermes" if installed else "",
        "facts": {"os": "Linux", "arch": "arm64", "hostname": "gpu-box", "cores": 8, "memory_gb": 16},
    }


def _patch_probe(monkeypatch, result):
    from hermes_cli import machines_cmd

    calls: list[str] = []

    def fake_probe(entry):
        calls.append(entry["id"])
        return dict(result(entry) if callable(result) else result)

    monkeypatch.setattr(machines_cmd, "probe_ssh_machine", fake_probe)
    return calls


def _patch_clock(monkeypatch, start: float = 1000.0) -> SimpleNamespace:
    clock = SimpleNamespace(now=start)
    fake_time = SimpleNamespace(monotonic=lambda: clock.now, time=lambda: 1_700_000_000.0)
    monkeypatch.setattr(agent, "time", fake_time)
    return clock


@pytest.mark.parametrize("entry, expected", [
    ({"kind": "ssh", "agentExec": True}, True),
    ({"kind": "ssh", "agentExec": True, "remoteHermesPath": "  "}, True),
    ({"kind": "ssh", "agentExec": True, "remoteProfile": " "}, True),
    ({"kind": "ssh", "agentExec": True, "remoteHermesPath": "/opt/hermes"}, False),
    ({"kind": "ssh", "agentExec": True, "remoteProfile": "work"}, False),
    ({"kind": "ssh"}, False),
    ({"kind": "ssh", "agentExec": "yes"}, False),
    ({"kind": "remote", "agentExec": True}, False),
])
def test_is_ssh_agent_candidate(entry, expected):
    assert agent.is_ssh_agent_candidate(entry) is expected


def test_probe_is_cached_by_ttl_and_force_bypasses_the_cache(home, monkeypatch):
    entry = _save_ssh(agentExec=True)
    calls = _patch_probe(monkeypatch, _probe_result(installed=False))
    clock = _patch_clock(monkeypatch)

    first = agent.probe_ssh_agent(entry)
    assert (first.mode, first.reachable, first.hermes_installed) == ("ssh-only", True, False)
    assert (first.hostname, first.os, first.arch) == ("gpu-box", "Linux", "arm64")
    assert calls == [entry["id"]]
    assert agent.cached_ssh_only(entry) is True

    assert agent.probe_ssh_agent(entry) == first
    assert calls == [entry["id"]]

    clock.now += agent.REACHABLE_TTL_S + 1
    assert agent.probe_ssh_agent(entry).reachable is True
    assert len(calls) == 2

    assert agent.probe_ssh_agent(entry, force=True).reachable is True
    assert len(calls) == 3


def test_unreachable_probe_is_cached_for_its_shorter_ttl(home, monkeypatch):
    entry = _save_ssh(agentExec=True)
    failed = {"ok": False, "error_kind": "unreachable", "error": "SSH connection refused."}
    calls = _patch_probe(monkeypatch, failed)
    clock = _patch_clock(monkeypatch)

    first = agent.probe_ssh_agent(entry)
    assert (first.mode, first.reachable, first.hermes_installed) == ("ssh-only", False, False)
    assert first.error_kind == "unreachable"
    assert first.error == "Could not reach the host over SSH. Check the host, port, and network."
    assert agent.probe_ssh_agent(entry) == first
    assert len(calls) == 1

    clock.now += agent.UNREACHABLE_TTL_S + 1
    agent.probe_ssh_agent(entry)
    assert len(calls) == 2


def test_probe_saves_machine_facts_without_letting_a_notes_failure_escape(home, monkeypatch):
    entry = _save_ssh(agentExec=True)
    _patch_probe(monkeypatch, _probe_result(installed=False))
    agent.probe_ssh_agent(entry)
    measured = store.find_connection(entry["id"])
    assert measured["facts"]["hostname"] == "gpu-box"
    assert measured["facts"]["cores"] == 8

    agent.clear_connection_state(entry["id"])

    def busy(*_args, **_kwargs):
        raise store.ConnectionStoreBusy("busy")

    monkeypatch.setattr(store, "save_machine_facts", busy)
    assert agent.probe_ssh_agent(entry).reachable is True


def test_a_later_remote_hermes_install_promotes_the_cached_entry(home, monkeypatch):
    entry = _save_ssh(agentExec=True)
    installed = {"value": False}
    _patch_probe(monkeypatch, lambda _entry: _probe_result(installed=installed["value"]))

    assert agent.probe_ssh_agent(entry).mode == "ssh-only"
    installed["value"] = True
    promoted = agent.probe_ssh_agent(entry, force=True)
    assert (promoted.mode, promoted.reachable, promoted.hermes_installed) == ("gateway", True, True)
    assert agent.cached_ssh_only(entry) is False
    assert agent.cached_probe(entry).mode == "gateway"


def test_cold_remote_hermes_ssh_is_connect_on_demand_with_zero_ssh_spawns(webapp, monkeypatch):
    browser = TestClient(webapp.server.app, base_url="http://localhost", headers=_SESSION)
    entry = _save_ssh(label="Remote Hermes", host="hermes-box.example")
    spawned: list[str] = []

    def forbidden(*_args, **_kwargs):
        spawned.append("ssh")
        raise AssertionError("cold SSH entry was dialed")

    monkeypatch.setattr(ssh, "ensure_tunnel", forbidden)
    monkeypatch.setattr(ssh, "SshConnection", forbidden)
    monkeypatch.setattr(ssh, "_open_connection", forbidden)

    status = browser.get(f"/api/gateway-connections/{entry['id']}/ssh")
    assert status.status_code == 200
    assert status.json() == {"ok": True, "connected": False}

    probed = browser.post(f"/api/gateway-connections/{entry['id']}/ssh/probe", json={})
    assert probed.status_code == 200
    assert probed.json() == {
        "ok": True, "mode": "gateway", "connected": False, "reachable": False,
        "connectOnDemand": True, "sshOnly": False, "hermesNotFound": False,
    }

    relayed = browser.get(f"/api/relay/{entry['id']}/api/status", headers={"X-Hermes-Background": "1"})
    assert relayed.status_code == 409
    assert relayed.headers["X-Hermes-Relay-Refusal"] == "ssh_connect_on_demand"
    assert relayed.json()["error"] == "ssh_connect_on_demand"
    assert relayed.json()["connection_id"] == entry["id"]
    assert relayed.json()["detail"]
    assert spawned == []


def test_ssh_only_agent_probe_reports_facts_and_relay_keeps_its_refusal_wire_contract(webapp, monkeypatch):
    browser = TestClient(webapp.server.app, base_url="http://localhost", headers=_SESSION)
    entry = _save_ssh(agentExec=True)
    _patch_probe(monkeypatch, _probe_result(installed=False))
    spawned: list[str] = []

    monkeypatch.setattr(ssh, "ensure_tunnel", lambda _entry: spawned.append("ensure"))
    monkeypatch.setattr(ssh, "SshConnection", lambda *_a, **_k: spawned.append("ssh"))

    probed = browser.post(f"/api/gateway-connections/{entry['id']}/ssh/probe", json={})
    assert probed.status_code == 200
    assert probed.json() == {
        "ok": True, "mode": "ssh-only", "connected": False, "reachable": True,
        "hermesInstalled": False, "sshOnly": True, "hostname": "gpu-box",
        "os": "Linux", "arch": "arm64",
    }

    cached = browser.get(f"/api/gateway-connections/{entry['id']}/ssh")
    assert cached.status_code == 200
    assert cached.json() == {"ok": True, "connected": False, "sshOnly": True, "reachable": True}

    relayed = browser.get(f"/api/relay/{entry['id']}/api/status")
    assert relayed.status_code == 409
    assert relayed.headers["X-Hermes-Relay-Refusal"] == "ssh_agent_only"
    assert relayed.json()["error"] == "ssh_agent_only"
    assert relayed.json()["connection_id"] == entry["id"]
    assert relayed.json()["detail"]

    ticket = browser.post("/api/webapp/socket-ticket?socket=relay").json()["ticket"]
    url = f"ws://localhost/api/relay/{entry['id']}/api/ws?relay_ticket={ticket}"
    started = time.monotonic()
    with pytest.raises(WebSocketDisconnect) as closed:
        with browser.websocket_connect(url, headers={"Origin": "http://localhost"}) as ws:
            ws.receive_text()
    assert closed.value.code == 4403
    assert time.monotonic() - started < 2.0
    assert spawned == []


def test_relay_ws_background_cold_ssh_closes_4403_without_dialing(webapp, monkeypatch):
    browser = TestClient(webapp.server.app, base_url="http://localhost", headers=_SESSION)
    entry = _save_ssh(label="Cold Hermes", host="cold-box.example")
    spawned: list[str] = []

    def forbidden(*_args, **_kwargs):
        spawned.append("ssh")
        raise AssertionError("cold SSH entry was dialed")

    monkeypatch.setattr(ssh, "ensure_tunnel", forbidden)
    monkeypatch.setattr(ssh, "SshConnection", forbidden)
    monkeypatch.setattr(ssh, "_open_connection", forbidden)
    ticket = browser.post("/api/webapp/socket-ticket?socket=relay").json()["ticket"]
    url = f"ws://localhost/api/relay/{entry['id']}/api/ws?relay_ticket={ticket}"
    started = time.monotonic()
    with pytest.raises(WebSocketDisconnect) as closed:
        with browser.websocket_connect(url, headers={"Origin": "http://localhost", "X-Hermes-Background": "1"}) as ws:
            ws.receive_text()
    assert closed.value.code == 4403
    assert time.monotonic() - started < 2.0
    assert spawned == []


def test_terminal_hermes_not_found_is_cached_and_invalidated(home, monkeypatch):
    entry = _save_ssh(label="Remote Hermes", host="hermes-box.example")
    attempts: list[str] = []

    class FakeSsh:
        def close(self):
            pass

    def fake_open(_connection, _root, _oid):
        return FakeSsh()

    def fake_connect(_deps):
        attempts.append(entry["id"])
        raise SshReachError("hermes-not-found", "Hermes is not installed on the remote host (no hermes executable found).")

    monkeypatch.setattr(ssh, "_open_connection", fake_open)
    monkeypatch.setattr(ssh, "connect", fake_connect)
    clock = _patch_clock(monkeypatch)

    with pytest.raises(SshReachError) as first:
        ssh.ensure_tunnel(entry)
    assert first.value.kind == "hermes-not-found"
    assert attempts == [entry["id"]]
    assert agent.cached_hermes_not_found(entry) is True

    with pytest.raises(SshReachError) as second:
        ssh.ensure_tunnel(entry)
    assert second.value.kind == "hermes-not-found"
    assert attempts == [entry["id"]]  # zero repeated ControlMaster spawns

    assert ssh.disconnect(entry["id"]) is False
    assert agent.cached_hermes_not_found(entry) is False

    with pytest.raises(SshReachError):
        ssh.ensure_tunnel(entry)
    assert len(attempts) == 2
    clock.now += agent.HERMES_NOT_FOUND_TTL_S + 1
    assert agent.cached_hermes_not_found(entry) is False


def test_save_and_remove_routes_and_agent_exec_watch_clear_the_cache(webapp, monkeypatch):
    from hermes_cli.gateway_connections_watch import StoreWatch

    browser = TestClient(webapp.server.app, base_url="http://localhost", headers=_SESSION)
    entry = _save_ssh(agentExec=False)
    agent.mark_hermes_not_found(entry)
    assert agent.cached_hermes_not_found(entry) is True

    saved = browser.post("/api/gateway-connections", json={"id": entry["id"], "kind": "ssh",
                                                              "label": entry["label"], "agentExec": True})
    assert saved.status_code == 200
    assert agent.cached_hermes_not_found(store.find_connection(entry["id"])) is False

    watch = StoreWatch(store.store_path())
    entry_now = store.find_connection(entry["id"])
    agent.mark_hermes_not_found(entry_now)
    doc = json.loads(store.store_path().read_text(encoding="utf-8"))
    next(c for c in doc["connections"] if c["id"] == entry["id"])["agentExec"] = False
    doc["revision"] += 1
    store.store_path().write_text(json.dumps(doc), encoding="utf-8")
    assert watch.check() == ([], [])
    assert agent.cached_hermes_not_found(store.find_connection(entry["id"])) is False

    removed = browser.delete(f"/api/gateway-connections/{entry['id']}")
    assert removed.status_code == 200
    assert agent.cached_hermes_not_found(entry) is False


def test_forced_probe_keeps_a_live_warm_tunnel_connected(webapp, monkeypatch):
    browser = TestClient(webapp.server.app, base_url="http://localhost", headers=_SESSION)
    entry = _save_ssh(label="Remote Hermes", host="hermes-box.example")
    monkeypatch.setattr(ssh, "warm_tunnel", lambda _entry: object())
    monkeypatch.setattr(ssh, "tunnel_status", lambda _connection_id: {
        "localPort": 43210, "remotePort": 8765, "pid": 4242, "reused": False,
        "hermesVersion": "1.0.0", "host": "hermes-box.example",
    })

    probed = browser.post(f"/api/gateway-connections/{entry['id']}/ssh/probe", json={"force": True})
    assert probed.status_code == 200
    body = probed.json()
    assert body["connected"] is True
    assert body["mode"] == "gateway"
    assert body["sshOnly"] is False
    assert body.get("connectOnDemand") is not True
    assert body["localPort"] == 43210


def test_ssh_probe_never_leaks_raw_stderr_or_local_key_paths(webapp, monkeypatch):
    from hermes_cli import machines_cmd

    browser = TestClient(webapp.server.app, base_url="http://localhost", headers=_SESSION)
    entry = _save_ssh(agentExec=True)
    raw_stderr = 'Load key "/secret/local/path/id_ed25519": bad permissions'
    monkeypatch.setattr(machines_cmd, "probe_ssh_machine", lambda _entry: {
        "ok": False, "error_kind": "auth-failed", "error": raw_stderr,
    })

    probed = browser.post(f"/api/gateway-connections/{entry['id']}/ssh/probe",
                          json={"force": True})
    assert probed.status_code == 200
    body = probed.json()
    assert body["reachable"] is False
    assert body["errorKind"] == "auth-failed"
    assert body["error"] == "SSH authentication failed. Check the SSH key or ssh-agent setup, then retry."
    text = json.dumps(body)
    for forbidden in ("/secret/local/path", "id_ed25519", "Load key", "bad permissions"):
        assert forbidden not in text


def test_ssh_probe_never_leaks_an_unexpected_exception_message(webapp, monkeypatch):
    from hermes_cli import machines_cmd

    browser = TestClient(webapp.server.app, base_url="http://localhost", headers=_SESSION)
    entry = _save_ssh(agentExec=True)

    def boom(_entry):
        raise OSError("/secret/local/key: permission denied")

    monkeypatch.setattr(machines_cmd, "probe_ssh_machine", boom)

    probed = browser.post(f"/api/gateway-connections/{entry['id']}/ssh/probe",
                          json={"force": True})
    assert probed.status_code == 200
    body = probed.json()
    assert body["reachable"] is False
    assert (body["errorKind"], body["error"]) == ("unknown", "SSH probe failed.")
    text = json.dumps(body)
    assert "/secret/local/key" not in text
    assert "permission denied" not in text


@pytest.mark.parametrize("invalidate", [agent.clear_connection_state, agent.clear_all_state])
def test_in_flight_probe_cannot_repopulate_after_invalidation(home, monkeypatch, invalidate):
    from hermes_cli import machines_cmd

    entry = _save_ssh(agentExec=True)
    started = threading.Event()
    release = threading.Event()

    def blocked_probe(_entry):
        started.set()
        assert release.wait(timeout=5)
        return _probe_result(installed=False)

    monkeypatch.setattr(machines_cmd, "probe_ssh_machine", blocked_probe)
    outcome: list = []
    worker = threading.Thread(target=lambda: outcome.append(agent.probe_ssh_agent(entry)))
    worker.start()
    assert started.wait(timeout=5)
    try:
        if invalidate is agent.clear_all_state:
            invalidate()
        else:
            invalidate(entry["id"])
    finally:
        release.set()
    worker.join(timeout=5)
    assert not worker.is_alive()
    assert outcome and outcome[0].reachable is True
    assert agent.cached_probe(entry) is None


def test_explicit_ssh_connect_clears_cached_not_found_and_retries(webapp, monkeypatch):
    browser = TestClient(webapp.server.app, base_url="http://localhost", headers=_SESSION)
    entry = _save_ssh(label="Remote Hermes", host="hermes-box.example")
    agent.mark_hermes_not_found(entry)
    entry_now = store.find_connection(entry["id"])
    assert agent.cached_hermes_not_found(entry_now) is True
    attempts: list[str] = []
    monkeypatch.setattr(ssh, "ensure_tunnel", lambda e: attempts.append(e["id"]))

    connected = browser.post(f"/api/gateway-connections/{entry['id']}/ssh")
    assert connected.status_code == 200
    assert attempts == [entry["id"]]
    assert agent.cached_hermes_not_found(entry_now) is False


def test_background_reach_refuses_a_cold_ssh_entry_without_calling_ensure(home, monkeypatch):
    entry = _save_ssh(label="Remote Hermes", host="hermes-box.example")

    def forbidden(_entry):
        raise AssertionError("background resolve dialed SSH")

    monkeypatch.setattr(ssh, "ensure_tunnel", forbidden)
    with pytest.raises(reach.SshConnectOnDemand) as exc:
        reach.resolve_target(entry["id"], background=True)
    assert exc.value.kind == "connect-on-demand"
