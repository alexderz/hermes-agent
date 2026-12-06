"""Opt-in delegated masked secret capture: gates, races, confinement, isolation."""
from __future__ import annotations

import contextvars
import hashlib
import json
import os
import stat
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

import agent.delegated_mcp_scope as scope
import agent.transports.delegated_mcp_tools as tools
from agent.delegated_mcp_scope import issue_lease
from agent.transports.delegated_mcp_tools import (
    OPT_IN_STDIO_SESSION_TOOLS,
    SESSION_TOOL_NAMES,
    invoke_session_tool,
    is_inline_secret_capture_enabled,
)
from hermes_constants import (
    reset_hermes_home_key_cache,
    reset_hermes_home_override,
    set_hermes_home_override,
)

pytestmark = pytest.mark.platforms("posix")

_DUMMY = "cap-" + "value-7e2c91"


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class _Agent:
    def __init__(self, session_id="sess-cap"):
        self.session_id = session_id
        self._current_turn_id = "turn-1"
        self._delegate_depth = 0
        self._persist_disabled = False
        self.platform = None
        self._oneshot_session = None
        self._interrupt_requested = False
        self.api_mode = "delegated"


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("HOME", str(tmp_path))
    token = set_hermes_home_override(tmp_path)
    reset_hermes_home_key_cache()
    monkeypatch.setattr(scope, "_lookup_session", lambda session_id: None)
    monkeypatch.setattr(tools, "is_inline_secret_capture_enabled", lambda: True)
    tools.reset_secret_capture_limits()
    from terminal_backends.env_passthrough import clear_delegated_env_captures, clear_env_passthrough
    clear_env_passthrough()
    clear_delegated_env_captures()
    with scope._LOCK:
        scope._ROWS.clear()
    yield tmp_path
    tools.reset_secret_capture_limits()
    clear_env_passthrough()
    clear_delegated_env_captures()
    with scope._LOCK:
        scope._ROWS.clear()
    reset_hermes_home_override(token)
    reset_hermes_home_key_cache()


def _callback(box, *, provenance=True, files=True, body=None):
    def callback(name, prompt, metadata=None):
        box["calls"] = box.get("calls", 0) + 1
        box["metadata"] = metadata
        box["name"] = name
        box["prompt"] = prompt
        if body is not None:
            return body(name, prompt, metadata)
        return {"success": True, "skipped": True, "reason": "cancelled", "stored_as": name}
    if provenance:
        callback.shows_model_provenance = True
    if files:
        callback.accepts_secret_file = True
    return callback


def _lease(agent=None, *, host_id="stdio", cwd=None, callback=None, turn_id="turn-1"):
    agent = _Agent() if agent is None else agent
    agent._current_turn_id = turn_id

    def _turn():
        if callback is None:
            return issue_lease(agent, turn_id=turn_id, host_id=host_id, project="proj", cwd=cwd)
        from tools.skills_tool import bind_turn_secret_capture
        with bind_turn_secret_capture(callback):
            return issue_lease(agent, turn_id=turn_id, host_id=host_id, project="proj", cwd=cwd)

    return agent, contextvars.copy_context().run(_turn)


def _body(raw):
    return json.loads(raw)


def _env_args(name="WEATHER_TOKEN"):
    return {"kind": "secret_env", "name": name, "question": "What is the token for?"}


def test_session_tool_names_stay_closed():
    assert "secret_capture" not in SESSION_TOOL_NAMES
    assert OPT_IN_STDIO_SESSION_TOOLS == ("secret_capture",)
    assert len(SESSION_TOOL_NAMES) == 14


def test_config_gate_is_strict_bool(monkeypatch):
    monkeypatch.setattr(tools, "is_inline_secret_capture_enabled", is_inline_secret_capture_enabled)
    cases = [
        {},
        {"delegated_mcp": {}},
        {"delegated_mcp": {"inline_secret_capture": False}},
        {"delegated_mcp": {"inline_secret_capture": "true"}},
        {"delegated_mcp": {"inline_secret_capture": 1}},
        {"delegated_mcp": {"inline_secret_capture": "yes"}},
    ]
    for cfg in cases:
        monkeypatch.setattr("hermes_cli.config.load_config", lambda cfg=cfg: cfg)
        assert is_inline_secret_capture_enabled() is False
    monkeypatch.setattr(
        "hermes_cli.config.load_config",
        lambda: {"delegated_mcp": {"inline_secret_capture": True}},
    )
    assert is_inline_secret_capture_enabled() is True
    monkeypatch.setattr("hermes_cli.config.load_config", lambda: (_ for _ in ()).throw(OSError("no")))
    assert is_inline_secret_capture_enabled() is False


def test_direct_call_refused_when_flag_off(isolated, monkeypatch):
    monkeypatch.setattr(tools, "is_inline_secret_capture_enabled", lambda: False)
    box = {}
    _agent, lease = _lease(callback=_callback(box))
    body = _body(invoke_session_tool("secret_capture", _env_args(), lease))
    assert body["error"] == "caller_forbidden"
    assert box.get("calls", 0) == 0


@pytest.mark.parametrize("host_id", ["http", "remote", "gateway"])
def test_remote_host_refused(isolated, host_id):
    box = {}
    _agent, lease = _lease(host_id=host_id, callback=_callback(box))
    body = _body(invoke_session_tool("secret_capture", _env_args(), lease))
    assert body["error"] == "caller_forbidden"
    assert box.get("calls", 0) == 0


@pytest.mark.parametrize("kind", ["subagent", "fork", "cron", "oneshot"])
def test_non_operator_kinds_refused(isolated, kind):
    agent = _Agent()
    if kind == "subagent":
        agent._delegate_depth = 1
    elif kind == "fork":
        agent._persist_disabled = True
    elif kind == "cron":
        agent.platform = "cron"
    else:
        agent._oneshot_session = True
        agent.session_id = ""
    box = {}
    if kind == "oneshot":
        agent.session_id = "sess-cap"
        from gateway.session_policy import _ACTIVE_POLICY
        def _setup():
            _ACTIVE_POLICY.set(SimpleNamespace(source="kanban", platform="cli"))
        def _turn():
            _setup()
            from tools.skills_tool import bind_turn_secret_capture
            with bind_turn_secret_capture(_callback(box)):
                return issue_lease(agent, turn_id="turn-1", host_id="stdio", cwd="/work")
        lease = contextvars.copy_context().run(_turn)
    else:
        _agent, lease = _lease(agent, callback=_callback(box))
    assert lease.caller_kind == kind
    body = _body(invoke_session_tool("secret_capture", _env_args(), lease))
    assert body["error"] == "caller_forbidden"
    assert box.get("calls", 0) == 0


def test_messaging_surface_refused(isolated, monkeypatch):
    monkeypatch.setenv("HERMES_PLATFORM", "telegram")
    box = {}
    _agent, lease = _lease(callback=_callback(box))
    body = _body(invoke_session_tool("secret_capture", _env_args(), lease))
    assert body["error"] == "caller_forbidden"
    assert box.get("calls", 0) == 0


def test_missing_provenance_flag_refused(isolated):
    box = {}
    _agent, lease = _lease(callback=_callback(box, provenance=False))
    body = _body(invoke_session_tool("secret_capture", _env_args(), lease))
    assert body["error"] == "caller_forbidden"
    assert box.get("calls", 0) == 0


def test_model_cannot_spoof_provenance(isolated):
    box = {}
    _agent, lease = _lease(callback=_callback(box))
    args = _env_args()
    args["provenance"] = {"requested_by": "operator", "session_id": "spoofed"}
    body = _body(invoke_session_tool("secret_capture", args, lease))
    assert body["error"] == "invalid_arguments"
    assert body.get("key") == "provenance"
    assert box.get("calls", 0) == 0


def test_provenance_is_machine_supplied(isolated):
    box = {}
    agent, lease = _lease(callback=_callback(box))
    agent.api_mode = "codex"
    invoke_session_tool("secret_capture", _env_args(), lease)
    provenance = box["metadata"]["provenance"]
    assert provenance["requested_by"] == "model"
    assert provenance["session_id"] == lease.session_id
    assert provenance["caller_kind"] == "operator"
    assert provenance["runtime"] == "codex"
    assert "WEATHER_TOKEN" in provenance["destination_summary"]
    dumped = json.dumps(provenance)
    assert "spoof" not in dumped
    assert _DUMMY not in dumped


@pytest.mark.parametrize("name", ["PATH", "HERMES_HOME", "LD_PRELOAD", "PYTHONPATH", "SSH_AUTH_SOCK"])
def test_reserved_names_refused_before_the_card(isolated, name):
    box = {}
    _agent, lease = _lease(callback=_callback(box))
    body = _body(invoke_session_tool("secret_capture", _env_args(name), lease))
    assert body["error"] == "reserved_name"
    assert body["key"] == name
    assert box.get("calls", 0) == 0


def test_overwrite_requires_confirm_and_hides_the_value(isolated, tmp_path, monkeypatch):
    from hermes_cli.config import get_env_path, save_env_value_secure
    save_env_value_secure("WEATHER_TOKEN", _DUMMY)
    prefix = _digest(_DUMMY)[:12]
    seen = {}

    def body(name, prompt, metadata):
        seen["metadata"] = metadata
        return {"success": False, "skipped": True, "reason": "overwrite_unconfirmed", "stored_as": name}

    # Drive the real prompt so the server re-checks .env under the commit lock.
    from gateway.config import Platform
    from gateway.session_events import SessionEvents
    from gateway.session_secret_prompt import secret_prompt_scope

    events = SessionEvents()
    events.fanout.attach(SimpleNamespace(write=lambda frame: True, close=lambda: None, frames=[]))
    authority = SimpleNamespace(sessions={"s1": SimpleNamespace(event_stream=events)})
    turn = SimpleNamespace(
        _approval_owner=(authority, "s1", 1),
        _ctx=SimpleNamespace(source=SimpleNamespace(platform=Platform.LOCAL)),
    )
    agent = _Agent()

    def _issue():
        with secret_prompt_scope(turn, agent):
            return issue_lease(agent, turn_id="turn-1", host_id="stdio", project="proj", cwd=str(tmp_path))

    lease = contextvars.copy_context().run(_issue)
    agent._current_turn_id = lease.turn_id
    asked = {}

    def fake_ask(*args, **kwargs):
        asked["params"] = args[3]
        return {"value": "new-" + _DUMMY}

    monkeypatch.setattr("gateway.session_server_requests.ask_viewer_result", fake_ask)
    body_text = invoke_session_tool("secret_capture", _env_args(), lease)
    parsed = _body(body_text)
    assert parsed["error"] == "overwrite_unconfirmed"
    wire = asked["params"]["metadata"]["provenance"]
    assert wire["existing_key_fingerprint"] == {"algorithm": "sha256", "prefix": prefix}
    assert len(prefix) == 12
    dumped = json.dumps(asked["params"])
    assert _DUMMY not in dumped
    assert "new-" + _DUMMY not in dumped
    from hermes_cli.config import load_env
    assert _digest(load_env()["WEATHER_TOKEN"]) == _digest(_DUMMY)
    assert get_env_path().read_text(encoding="utf-8").count(_DUMMY) == 1


def test_overwrite_succeeds_only_with_confirm(isolated, tmp_path, monkeypatch):
    from hermes_cli.config import load_env, save_env_value_secure
    save_env_value_secure("WEATHER_TOKEN", _DUMMY)
    from gateway.config import Platform
    from gateway.session_events import SessionEvents
    from gateway.session_secret_prompt import secret_prompt_scope

    events = SessionEvents()
    events.fanout.attach(SimpleNamespace(write=lambda frame: True, close=lambda: None))
    authority = SimpleNamespace(sessions={"s1": SimpleNamespace(event_stream=events)})
    turn = SimpleNamespace(
        _approval_owner=(authority, "s1", 1),
        _ctx=SimpleNamespace(source=SimpleNamespace(platform=Platform.LOCAL)),
    )
    agent = _Agent()

    def _issue():
        with secret_prompt_scope(turn, agent):
            return issue_lease(agent, turn_id="turn-ow", host_id="stdio", cwd=str(tmp_path))

    lease = contextvars.copy_context().run(_issue)
    agent._current_turn_id = lease.turn_id
    replacement = "rep-" + _DUMMY

    def fake_ask(*args, **kwargs):
        return {"value": replacement, "confirm_overwrite": True}

    monkeypatch.setattr("gateway.session_server_requests.ask_viewer_result", fake_ask)
    parsed = _body(invoke_session_tool("secret_capture", _env_args(), lease))
    assert parsed["ok"] is True
    assert parsed["stored_as"] == "WEATHER_TOKEN"
    assert "not passed into the delegated runtime" in parsed["notice"]
    assert _digest(load_env()["WEATHER_TOKEN"]) == _digest(replacement)
    assert replacement not in parsed["notice"]


def test_toctou_existing_key_without_confirm_writes_nothing(isolated, tmp_path, monkeypatch):
    from hermes_cli.config import load_env, save_env_value_secure
    from gateway.config import Platform
    from gateway.session_events import SessionEvents
    from gateway.session_secret_prompt import secret_prompt_scope

    events = SessionEvents()
    events.fanout.attach(SimpleNamespace(write=lambda frame: True, close=lambda: None))
    authority = SimpleNamespace(sessions={"s1": SimpleNamespace(event_stream=events)})
    turn = SimpleNamespace(
        _approval_owner=(authority, "s1", 1),
        _ctx=SimpleNamespace(source=SimpleNamespace(platform=Platform.LOCAL)),
    )
    agent = _Agent()

    def _issue():
        with secret_prompt_scope(turn, agent):
            return issue_lease(agent, turn_id="turn-toctou", host_id="stdio", cwd=str(tmp_path))

    lease = contextvars.copy_context().run(_issue)
    agent._current_turn_id = lease.turn_id

    def fake_ask(*args, **kwargs):
        save_env_value_secure("WEATHER_TOKEN", _DUMMY)
        return {"value": "late-" + _DUMMY}

    monkeypatch.setattr("gateway.session_server_requests.ask_viewer_result", fake_ask)
    parsed = _body(invoke_session_tool("secret_capture", _env_args(), lease))
    assert parsed["error"] == "overwrite_unconfirmed"
    assert _digest(load_env()["WEATHER_TOKEN"]) == _digest(_DUMMY)


def test_late_submit_after_cancel_writes_zero_bytes(isolated, tmp_path, monkeypatch):
    """Cancel at the deadline, submit afterwards: the value is discarded and nothing is written."""
    from hermes_cli.config import get_env_path
    from gateway.config import Platform
    from gateway.session_events import SessionEvents
    from gateway.session_secret_prompt import secret_prompt_scope

    events = SessionEvents()
    events.fanout.attach(SimpleNamespace(write=lambda frame: True, close=lambda: None))
    authority = SimpleNamespace(sessions={"s1": SimpleNamespace(event_stream=events)})
    turn = SimpleNamespace(
        _approval_owner=(authority, "s1", 1),
        _ctx=SimpleNamespace(source=SimpleNamespace(platform=Platform.LOCAL)),
    )
    agent = _Agent()
    cancel = threading.Event()
    commit_lock = threading.Lock()
    state = {"committed": False}

    def _issue():
        with secret_prompt_scope(turn, agent):
            return issue_lease(agent, turn_id="turn-race", host_id="stdio", cwd=str(tmp_path))

    lease = contextvars.copy_context().run(_issue)
    agent._current_turn_id = lease.turn_id

    def fake_ask(*args, **kwargs):
        # The viewer answers after the call was already cancelled.
        cancel.set()
        return {"value": _DUMMY}

    monkeypatch.setattr("gateway.session_server_requests.ask_viewer_result", fake_ask)
    parsed = _body(invoke_session_tool(
        "secret_capture", _env_args(), lease,
        call_controls={"cancel": cancel, "commit_lock": commit_lock, "state": state},
    ))
    assert parsed["outcome"] == "cancelled"
    assert state["committed"] is False
    env_path = get_env_path()
    text = env_path.read_text(encoding="utf-8") if env_path.exists() else ""
    assert _DUMMY not in text
    assert "WEATHER_TOKEN" not in text


def test_rate_limit_one_per_turn_and_three_per_hour(isolated, monkeypatch):
    box = {}
    agent, lease = _lease(callback=_callback(box))
    first = _body(invoke_session_tool("secret_capture", _env_args(), lease))
    assert first["outcome"] == "cancelled"
    second = _body(invoke_session_tool("secret_capture", _env_args("OTHER_TOKEN"), lease))
    assert second["error"] == "rate_limited"
    stamps = []

    def fake_mono():
        return stamps[-1] if stamps else 0.0

    # Three distinct turns inside one hour, then a fourth is refused.
    tools.reset_secret_capture_limits()
    now = {"t": 1_000.0}
    monkeypatch.setattr(tools.time, "monotonic", lambda: now["t"])
    for index, turn in enumerate(("t-a", "t-b", "t-c")):
        agent._current_turn_id = turn
        _agent, fresh = _lease(agent, callback=_callback({}), turn_id=turn)
        body = _body(invoke_session_tool("secret_capture", _env_args(f"TOKEN_{index}"), fresh))
        assert body["outcome"] == "cancelled"
        now["t"] += 10
    agent._current_turn_id = "t-d"
    _agent, fourth = _lease(agent, callback=_callback({}), turn_id="t-d")
    refused = _body(invoke_session_tool("secret_capture", _env_args("TOKEN_3"), fourth))
    assert refused["error"] == "rate_limited"
    assert stamps == []


def test_repeat_refusal_minutes_ago(isolated, monkeypatch):
    now = {"t": 5_000.0}
    monkeypatch.setattr(tools.time, "monotonic", lambda: now["t"])
    box = {}
    agent, lease = _lease(callback=_callback(box))
    first = _body(invoke_session_tool("secret_capture", _env_args(), lease))
    assert first["outcome"] == "cancelled"
    now["t"] += 125
    agent._current_turn_id = "turn-2"
    box2 = {}
    _agent, later = _lease(agent, callback=_callback(box2), turn_id="turn-2")
    invoke_session_tool("secret_capture", _env_args(), later)
    repeat = box2["metadata"]["provenance"]["repeat_refusal"]
    assert repeat["key"] == "WEATHER_TOKEN"
    assert repeat["minutes_ago"] == 2


def test_secret_file_confinement(isolated, tmp_path):
    from agent.secret_file_writer import SecretFileError, plan_secret_file, write_secret_file

    real = tmp_path / "real"
    real.mkdir(mode=0o700)
    link = tmp_path / "link"
    link.symlink_to(real, target_is_directory=True)
    # Plan refuses before a card when confinement fails; a relative path uses the real cwd.
    dest = plan_secret_file({"name": "token", "path": "key"}, base_dir=os.path.realpath(str(link)),
                            delegated_confinement=True)
    assert dest["path"] == str(real / "key")
    saved = write_secret_file(dest, _DUMMY + "\n", delegated_confinement=True)
    target = real / "key"
    assert _digest(target.read_text(encoding="utf-8")) == _digest(_DUMMY)
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    assert saved["bytes"] == len(_DUMMY.encode())

    with pytest.raises(SecretFileError, match="symbolic link"):
        plan_secret_file({"name": "k", "path": str(link / "other")}, base_dir=None, delegated_confinement=True)

    git_root = tmp_path / "repo"
    git_root.mkdir(mode=0o700)
    (git_root / ".git").mkdir()
    with pytest.raises(SecretFileError, match="git worktree"):
        plan_secret_file({"name": "k", "path": str(git_root / "secret")}, base_dir=None,
                         delegated_confinement=True)

    dotted = tmp_path / "plain"
    dotted.mkdir(mode=0o700)
    (dotted / ".git").mkdir()
    with pytest.raises(SecretFileError, match="\\.git"):
        plan_secret_file({"name": "k", "path": str(dotted / ".git" / "hooks" / "x")}, base_dir=None,
                         delegated_confinement=True)
    ssh_part = tmp_path / "nested"
    ssh_part.mkdir(mode=0o700)
    (ssh_part / ".ssh").mkdir(mode=0o700)
    with pytest.raises(SecretFileError, match="\\.ssh"):
        plan_secret_file({"name": "k", "path": str(ssh_part / ".ssh" / "id")}, base_dir=None,
                         delegated_confinement=True)

    ssh_home = tmp_path / ".ssh"
    ssh_home.mkdir(mode=0o700)
    with pytest.raises(SecretFileError, match="ssh|\\.ssh"):
        plan_secret_file({"name": "k", "path": str(ssh_home / "id")}, base_dir=None, delegated_confinement=True)

    group_write = tmp_path / "group"
    group_write.mkdir()
    group_write.chmod(0o770)
    with pytest.raises(SecretFileError, match="writable"):
        plan_secret_file({"name": "k", "path": str(group_write / "k")}, base_dir=None, delegated_confinement=True)
    world = tmp_path / "world"
    world.mkdir()
    world.chmod(0o707)
    with pytest.raises(SecretFileError, match="writable"):
        plan_secret_file({"name": "k", "path": str(world / "k")}, base_dir=None, delegated_confinement=True)

    exists = tmp_path / "exists"
    exists.mkdir(mode=0o700)
    (exists / "k").write_text("old", encoding="utf-8")
    with pytest.raises(SecretFileError, match="already exists"):
        plan_secret_file({"name": "k", "path": str(exists / "k")}, base_dir=None, delegated_confinement=True)

    # Re-check on the opened descriptor: a group-writable parent is refused even if plan was skipped.
    loose = tmp_path / "loose"
    loose.mkdir()
    loose.chmod(0o777)
    with pytest.raises(SecretFileError, match="writable"):
        write_secret_file(
            {"path": str(loose / "new"), "mode": "0600", "group": dest["group"]},
            _DUMMY,
            delegated_confinement=True,
        )
    assert not (loose / "new").exists()


def test_delegated_env_does_not_join_passthrough(isolated):
    from terminal_backends.env_passthrough import (
        get_env_exposure_map,
        is_env_passthrough,
        register_env_passthrough,
    )
    from tools.clarify_secret import env_secret_receipt
    env_secret_receipt("WEATHER_TOKEN", {"success": True, "skipped": False, "stored_as": "WEATHER_TOKEN"},
                       delegated=True)
    assert is_env_passthrough("WEATHER_TOKEN") is False
    refused = register_env_passthrough(["WEATHER_TOKEN"])
    assert "WEATHER_TOKEN" in refused
    assert is_env_passthrough("WEATHER_TOKEN") is False
    exposed = get_env_exposure_map()
    assert "WEATHER_TOKEN" in exposed["delegated_captured_isolated"]
    assert "WEATHER_TOKEN" not in exposed["passthrough"]


def test_classic_cli_returns_unanswered_for_provenance(monkeypatch):
    from hermes_cli import gateway_agent as agent_mod
    printed = []
    monkeypatch.setattr("hermes_cli.banner.cprint", lambda text: printed.append(text))
    called = []
    monkeypatch.setattr(
        "tools.skills_tool._secret_capture_callback",
        lambda *args, **kwargs: called.append(args) or {"success": True},
    )
    agent = agent_mod.GatewayAgent.__new__(agent_mod.GatewayAgent)
    answer = agent_mod.GatewayAgent._ask_secret(agent, {
        "env_var": "WEATHER_TOKEN",
        "prompt": "token",
        "metadata": {"provenance": {"requested_by": "model", "session_id": "s"}},
    })
    assert answer is agent_mod._UNANSWERED
    assert called == []
    assert printed
    assert _DUMMY not in printed[0]


def test_uds_hello_flag_and_nonblocking_slot(isolated, monkeypatch, tmp_path):
    import agent.transports.delegated_mcp_uds as uds
    monkeypatch.setattr(uds, "SECRET_CAPTURE_TIMEOUT_S", 2.0)
    uds.reset_secret_prompt_slots()
    started = threading.Event()
    release = threading.Event()

    def callback(name, prompt, metadata=None):
        started.set()
        cancel = (metadata or {}).get("cancel_check")
        while not release.is_set():
            if isinstance(cancel, threading.Event) and cancel.is_set():
                return {"success": True, "skipped": True, "reason": "cancelled", "stored_as": name}
            release.wait(0.02)
        return {"success": True, "skipped": True, "reason": "cancelled", "stored_as": name}

    callback.shows_model_provenance = True
    callback.accepts_secret_file = True
    agent = _Agent("uds-cap")

    def _arm():
        from tools.skills_tool import bind_turn_secret_capture
        with bind_turn_secret_capture(callback):
            lease = issue_lease(agent, turn_id="turn-uds", host_id="stdio", cwd=str(tmp_path))
        agent._delegated_mcp_lease = lease
        agent._current_turn_id = lease.turn_id
        return lease

    lease = contextvars.copy_context().run(_arm)
    try:
        assert uds.acquire_listener() is True
        secret = uds.register_child(agent)
        sock = _connect(uds)
        buf = bytearray()
        _send(sock, {"type": "hello", "bootstrap": secret, "pid": os.getpid()})
        hello = _read_frame(sock, buf)
        assert hello["type"] == "hello_ok"
        assert hello["inline_secret_capture"] is True
        _send(sock, {
            "type": "tool_call", "id": "cap-1", "name": "secret_capture",
            "arguments": _env_args(), "lease": lease.token,
        })
        assert started.wait(3)
        _send(sock, {
            "type": "tool_call", "id": "ctx-1", "name": "session_context",
            "arguments": {"sections": ["identity"], "max_bytes": 1024}, "lease": lease.token,
        })
        ctx_deadline = time.monotonic() + 2
        ctx = None
        while time.monotonic() < ctx_deadline:
            frame = _read_frame(sock, buf, timeout=0.2)
            if frame and frame.get("id") == "ctx-1":
                ctx = frame
                break
        assert ctx is not None
        assert ctx.get("ok") is True
        assert time.monotonic() < ctx_deadline
        _send(sock, {
            "type": "tool_call", "id": "cap-2", "name": "secret_capture",
            "arguments": _env_args("OTHER_TOKEN"), "lease": lease.token,
        })
        busy = None
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            frame = _read_frame(sock, buf, timeout=0.2)
            if frame and frame.get("id") == "cap-2":
                busy = frame
                break
        assert busy is not None
        assert "secret_prompt_in_progress" in (busy.get("text") or "")
        _send(sock, {"type": "tool_cancel", "id": "cap-1"})
        release.set()
        first = None
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            frame = _read_frame(sock, buf, timeout=0.2)
            if frame and frame.get("id") == "cap-1":
                first = frame
                break
        assert first is not None
        assert uds._secret_slots == {}
        sock.close()
    finally:
        release.set()
        uds.reset_secret_prompt_slots()
        client = getattr(uds, "_stdio_client_for_tests", None)
        if client is not None:
            client.close()
        for _ in range(6):
            uds.release_listener()
        uds.unregister_child(agent)


def test_mcp_cancel_sends_tool_cancel_and_heartbeats(monkeypatch):
    import asyncio
    import agent.transports.hermes_tools_mcp_server as server_mod

    progress = []
    sent = []

    class _Ctx:
        async def report_progress(self, progress_value, total=None, message=None):
            progress.append((progress_value, total, message))

    class _Client:
        _sock = object()

        def tool_call(self, name, arguments, *, timeout, on_started=None):
            if on_started:
                on_started("7")
            started.set()
            release.wait(2)
            return "{}"

        def cancel_tool_call(self, call_id):
            sent.append(call_id)
            release.set()

    started = threading.Event()
    release = threading.Event()
    monkeypatch.setattr(server_mod, "_BRIDGE_CLIENT", _Client())

    async def _run():
        handler = server_mod._secret_capture_handler()
        task = asyncio.create_task(handler(_Ctx(), kind="secret_env", name="WEATHER_TOKEN", question="why"))
        deadline = time.monotonic() + 2
        while not started.wait(0.05):
            await asyncio.sleep(0.01)
            if time.monotonic() > deadline:
                raise AssertionError("secret capture handler did not start")
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(_run())
    assert sent == ["7"]

    beats = []

    class _BeatCtx:
        async def report_progress(self, progress, total=None, message=None):
            beats.append((message, total))
            stop.set()

    stop = threading.Event()

    async def _one_beat():
        await server_mod._secret_progress_beats(_BeatCtx(), stop, interval=0.01, total=600.0)

    asyncio.run(_one_beat())
    assert any(message == "waiting for masked secret entry" and total == 600.0 for message, total in beats)
    server_mod._BRIDGE_CLIENT = None


def _connect(uds, timeout=2.0):
    import socket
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


def _send(sock, payload):
    sock.sendall(json.dumps(payload).encode() + b"\n")


def _read_frame(sock, buf, timeout=2.0):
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
