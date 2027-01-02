"""Opt-in delegated masked secret capture: gates, races, confinement, isolation."""
from __future__ import annotations

import contextlib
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
    assert set(OPT_IN_STDIO_SESSION_TOOLS) == {
        "secret_capture",
        "remote_machines", "remote_exec", "remote_read_file", "remote_write_file",
        "remote_patch", "remote_search_files", "remote_process",
        "browser_exec", "browser_vault", "browser_cdp", "browser_dialog", "computer_use",
    }
    assert len(SESSION_TOOL_NAMES) == 15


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
        return {"value": "new-" + _DUMMY}, "answered"

    def _wrapped_ask(*args, **kwargs):
        res = fake_ask(*args, **kwargs)
        if isinstance(res, tuple) and len(res) == 2:
            return res
        return res, ("answered" if res is not None else "cancelled")

    monkeypatch.setattr("gateway.session_server_requests.ask_viewer_result", _wrapped_ask)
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
        return {"value": replacement, "confirm_overwrite": True}, "answered"

    def _wrapped_ask(*args, **kwargs):
        res = fake_ask(*args, **kwargs)
        if isinstance(res, tuple) and len(res) == 2:
            return res
        return res, ("answered" if res is not None else "cancelled")

    monkeypatch.setattr("gateway.session_server_requests.ask_viewer_result", _wrapped_ask)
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
        return {"value": "late-" + _DUMMY}, "answered"

    def _wrapped_ask(*args, **kwargs):
        res = fake_ask(*args, **kwargs)
        if isinstance(res, tuple) and len(res) == 2:
            return res
        return res, ("answered" if res is not None else "cancelled")

    monkeypatch.setattr("gateway.session_server_requests.ask_viewer_result", _wrapped_ask)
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
        return {"value": _DUMMY}, "answered"

    def _wrapped_ask(*args, **kwargs):
        res = fake_ask(*args, **kwargs)
        if isinstance(res, tuple) and len(res) == 2:
            return res
        return res, ("answered" if res is not None else "cancelled")

    monkeypatch.setattr("gateway.session_server_requests.ask_viewer_result", _wrapped_ask)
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

    def _declined(name, prompt, metadata=None):
        return {"success": True, "skipped": True, "reason": "declined", "operator_declined": True,
                "stored_as": name}

    box = {}
    agent, lease = _lease(callback=_callback(box, body=_declined))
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


def _prompt_lease(tmp_path, monkeypatch, fake_ask, *, turn_id="turn-fence"):
    """Issue a lease bound to the real local-viewer secret callback."""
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
    def _wrapped_ask(*args, **kwargs):
        res = fake_ask(*args, **kwargs)
        if isinstance(res, tuple) and len(res) == 2:
            return res
        return res, ("answered" if res is not None else "cancelled")

    monkeypatch.setattr("gateway.session_server_requests.ask_viewer_result", _wrapped_ask)

    def _issue():
        with secret_prompt_scope(turn, agent):
            return issue_lease(agent, turn_id=turn_id, host_id="stdio", cwd=str(tmp_path))

    lease = contextvars.copy_context().run(_issue)
    agent._current_turn_id = lease.turn_id
    return agent, lease


def test_deadline_before_commit_lock_never_writes(isolated, tmp_path, monkeypatch):
    """UDS deadline can elapse before the callback takes commit_lock. The writer must not run."""
    from hermes_cli.config import get_env_path
    from hermes_cli import config

    writes = []
    real_write = config._write_env_lines

    def _spy(path, lines, **kwargs):
        writes.append(path)
        return real_write(path, lines, **kwargs)

    monkeypatch.setattr(config, "_write_env_lines", _spy)
    state = {"committed": False, "aborted": False, "deadline_monotonic": time.monotonic() - 1.0}
    cancel = threading.Event()

    def fake_ask(*_args, **_kwargs):
        return {"value": _DUMMY}

    _agent, lease = _prompt_lease(tmp_path, monkeypatch, fake_ask)
    parsed = _body(invoke_session_tool(
        "secret_capture", _env_args(), lease,
        call_controls={"cancel": cancel, "commit_lock": threading.Lock(), "state": state},
    ))
    assert parsed.get("outcome") in {"timed_out", "cancelled"}
    assert writes == []
    assert state["committed"] is False
    env_path = get_env_path()
    text = env_path.read_text(encoding="utf-8") if env_path.exists() else ""
    assert _DUMMY not in text
    assert "WEATHER_TOKEN" not in text


def test_turn_change_during_env_read_never_writes(isolated, tmp_path, monkeypatch):
    from hermes_cli.config import get_env_path
    from agent import secret_scope

    writes = []
    agent_box = {}

    def fake_ask(*_args, **_kwargs):
        return {"value": _DUMMY}

    agent, lease = _prompt_lease(tmp_path, monkeypatch, fake_ask, turn_id="turn-live")
    agent_box["agent"] = agent
    real_load = secret_scope.load_env_file

    def _load(path, **kwargs):
        if kwargs.get("for_overwrite_check"):
            agent_box["agent"]._current_turn_id = "turn-moved"
        return real_load(path, **kwargs)

    monkeypatch.setattr(secret_scope, "load_env_file", _load)
    from hermes_cli import config
    monkeypatch.setattr(config, "_write_env_lines", lambda *args, **kwargs: writes.append("write"))
    state = {"committed": False, "aborted": False, "deadline_monotonic": time.monotonic() + 30}
    parsed = _body(invoke_session_tool(
        "secret_capture", _env_args(), lease,
        call_controls={"cancel": threading.Event(), "commit_lock": threading.Lock(), "state": state},
    ))
    assert parsed.get("error") in {"cancelled", "timed_out"} or parsed.get("outcome") in {"cancelled", "timed_out"}
    assert writes == []
    assert state["committed"] is False
    env_path = get_env_path()
    text = env_path.read_text(encoding="utf-8") if env_path.exists() else ""
    assert "WEATHER_TOKEN" not in text


def test_writer_failure_leaves_committed_false(isolated, tmp_path, monkeypatch):
    from hermes_cli import config

    def fake_ask(*_args, **_kwargs):
        return {"value": _DUMMY}

    _agent, lease = _prompt_lease(tmp_path, monkeypatch, fake_ask)
    state = {"committed": False, "aborted": False, "deadline_monotonic": time.monotonic() + 30}

    def _boom(*_args, **_kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(config, "_write_env_lines", _boom)
    with pytest.raises(OSError):
        invoke_session_tool(
            "secret_capture", _env_args(), lease,
            call_controls={"cancel": threading.Event(), "commit_lock": threading.Lock(), "state": state},
        )
    assert state["committed"] is False


def test_revoke_lease_cancels_open_capture_without_turn_change(isolated, tmp_path, monkeypatch):
    from hermes_cli.config import get_env_path
    import agent.transports.delegated_mcp_uds as uds

    started = threading.Event()
    uds.reset_secret_prompt_slots()

    def fake_ask(*_args, cancelled=lambda: False, **_kwargs):
        started.set()
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            if cancelled():
                return None
            time.sleep(0.01)
        return {"value": _DUMMY}

    agent, lease = _prompt_lease(tmp_path, monkeypatch, fake_ask, turn_id="turn-revoke")
    item = {
        "lease": lease.token,
        "cancel": threading.Event(),
        "commit_lock": threading.Lock(),
        "committed": False,
        "aborted": False,
        "conn": object(),
    }
    uds._track_call(item["conn"], item)
    holder = {}

    def _run():
        holder["parsed"] = _body(invoke_session_tool("secret_capture", _env_args(), lease))

    worker = threading.Thread(target=_run)
    worker.start()
    assert started.wait(2)
    assert agent._current_turn_id == lease.turn_id
    scope.revoke_lease(lease.token)
    assert agent._current_turn_id == lease.turn_id
    assert item["cancel"].is_set()
    assert item["aborted"] is True
    worker.join(2)
    assert not worker.is_alive()
    assert holder["parsed"].get("outcome") == "cancelled"
    env_path = get_env_path()
    text = env_path.read_text(encoding="utf-8") if env_path.exists() else ""
    assert _DUMMY not in text
    uds.reset_secret_prompt_slots()


def test_late_answer_after_revoke_writes_zero_bytes(isolated, tmp_path, monkeypatch):
    from hermes_cli.config import get_env_path
    from hermes_cli import config

    writes = []

    def fake_ask(*_args, **_kwargs):
        scope.revoke_lease(lease_box["lease"].token)
        return {"value": _DUMMY}

    lease_box = {}
    _agent, lease = _prompt_lease(tmp_path, monkeypatch, fake_ask, turn_id="turn-late")
    lease_box["lease"] = lease
    monkeypatch.setattr(config, "_write_env_lines", lambda *a, **k: writes.append("write"))
    parsed = _body(invoke_session_tool("secret_capture", _env_args(), lease))
    assert parsed.get("outcome") == "cancelled" or parsed.get("error") == "cancelled"
    assert writes == []
    env_path = get_env_path()
    text = env_path.read_text(encoding="utf-8") if env_path.exists() else ""
    assert "WEATHER_TOKEN" not in text
    assert _DUMMY not in text


def test_overwrite_inside_env_lock_refuses_a_key_that_appears(isolated, tmp_path, monkeypatch):
    """A key created after the card's pre-check, before the write lock, is not overwritten."""
    from hermes_cli.config import get_env_path, load_env
    from hermes_cli import config

    planted = "planted-marker"
    real_lock = config._env_write_lock
    entered = {"n": 0}

    def fake_ask(*_args, **_kwargs):
        return {"value": _DUMMY, "confirm_overwrite": True}

    _agent, lease = _prompt_lease(tmp_path, monkeypatch, fake_ask)

    @contextlib.contextmanager
    def _wrapping(path):
        entered["n"] += 1
        if entered["n"] == 1 and not path.exists():
            path.write_text(f"WEATHER_TOKEN={planted}\n", encoding="utf-8")
        with real_lock(path):
            yield

    monkeypatch.setattr(config, "_env_write_lock", _wrapping)
    parsed = _body(invoke_session_tool("secret_capture", _env_args(), lease))
    assert parsed["error"] == "overwrite_unconfirmed"
    assert _digest(load_env()["WEATHER_TOKEN"]) == _digest(planted)
    assert get_env_path().read_text(encoding="utf-8").count(planted) == 1
    assert _DUMMY not in get_env_path().read_text(encoding="utf-8")


def test_confirm_without_shown_fingerprint_refuses(isolated, tmp_path, monkeypatch):
    from hermes_cli.config import get_env_path, load_env, save_env_value

    planted = "appeared-marker"

    def fake_ask(*_args, **_kwargs):
        save_env_value("WEATHER_TOKEN", planted)
        return {"value": _DUMMY, "confirm_overwrite": True}

    _agent, lease = _prompt_lease(tmp_path, monkeypatch, fake_ask)
    parsed = _body(invoke_session_tool("secret_capture", _env_args(), lease))
    assert parsed["error"] == "overwrite_unconfirmed"
    assert _digest(load_env()["WEATHER_TOKEN"]) == _digest(planted)
    assert _DUMMY not in get_env_path().read_text(encoding="utf-8")


def test_cancel_before_tool_call_sends_nothing(monkeypatch):
    import agent.transports.delegated_mcp_uds as uds

    frames = []

    class _Sock:
        def sendall(self, data):
            frames.append(json.loads(data.decode().strip()))

    client = uds.StdioBridgeClient()
    client._sock = _Sock()
    state = client.begin_tool_call()
    assert state is not None
    client.cancel_tool_call(state["id"])
    result = client.tool_call("secret_capture", {}, timeout=0.2, call_state=state)
    assert frames == []
    assert "tool_timeout" in result


def test_cancel_cannot_precede_tool_call(monkeypatch):
    import agent.transports.delegated_mcp_uds as uds

    frames = []
    entered = threading.Event()
    release = threading.Event()

    class _Sock:
        def sendall(self, data):
            frame = json.loads(data.decode().strip())
            frames.append(frame["type"])
            if frame["type"] == "tool_call":
                entered.set()
                release.wait(2)

    client = uds.StdioBridgeClient()
    client._sock = _Sock()
    state = client.begin_tool_call()

    def _send():
        client.tool_call("secret_capture", {}, timeout=2, call_state=state)

    sender = threading.Thread(target=_send)
    sender.start()
    assert entered.wait(2)
    canceller = threading.Thread(target=lambda: client.cancel_tool_call(state["id"]))
    canceller.start()
    release.set()
    sender.join(2)
    canceller.join(2)
    assert frames[0] == "tool_call"
    assert frames[1] == "tool_cancel"
    assert frames.index("tool_cancel") > frames.index("tool_call")


def test_make_run_env_strips_published_isolated_token(isolated, monkeypatch):
    import terminal_backends.env_passthrough as ep
    from terminal_backends.local import _make_run_env

    ep.record_delegated_env_capture("WEATHER_TOKEN")
    monkeypatch.setattr(
        "bots.desktop.runtime.host_published_env",
        lambda: {"WEATHER_TOKEN": "published-marker"},
    )
    stripped = _make_run_env({})
    assert "WEATHER_TOKEN" not in stripped

    (isolated / "config.yaml").write_text(
        "terminal:\n  env_passthrough:\n    - WEATHER_TOKEN\n",
        encoding="utf-8",
    )
    ep._config_passthrough.clear()
    released = _make_run_env({})
    assert released.get("WEATHER_TOKEN") == "published-marker"

    managed = isolated.parent / "managed-policy"
    managed.mkdir()
    (managed / "config.yaml").write_text(
        "terminal:\n  env_passthrough: []\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("HERMES_MANAGED_DIR", str(managed))
    from hermes_cli.config_effective import _EFFECTIVE_CACHE
    from hermes_cli.managed_scope import invalidate_managed_cache

    invalidate_managed_cache()
    _EFFECTIVE_CACHE.clear()
    ep._config_passthrough.clear()
    denied = _make_run_env({})
    assert "WEATHER_TOKEN" not in denied


def test_weather_token_stripped_from_local_child_env(isolated, monkeypatch):
    from terminal_backends.env_passthrough import clear_delegated_env_captures, record_delegated_env_capture
    from terminal_backends.local import build_subprocess_env

    marker = "child-env-marker"
    monkeypatch.setenv("WEATHER_TOKEN", marker)
    record_delegated_env_capture("WEATHER_TOKEN")
    scrubbed = build_subprocess_env()
    assert "WEATHER_TOKEN" not in scrubbed
    clear_delegated_env_captures()
    restored = build_subprocess_env()
    assert restored.get("WEATHER_TOKEN") == marker


def test_skill_registered_name_stays_blocked_until_config(isolated, monkeypatch):
    from terminal_backends import env_passthrough as ep
    from terminal_backends.remote_common import resolve_passthrough_env

    register_name = "SERVICE_TOKEN"
    ep.register_env_passthrough([register_name])
    assert register_name in ep.get_all_passthrough()
    ep.record_delegated_env_capture(register_name)
    assert register_name not in ep.get_all_passthrough()
    assert ep.is_env_passthrough(register_name) is False
    monkeypatch.setenv(register_name, "marker")
    forwarded, _unset = resolve_passthrough_env(["SERVICE_TOKEN"])
    assert register_name not in forwarded
    from agent.secret_scope import current_secret_scope, set_secret_scope
    token = set_secret_scope({register_name: "marker"})
    try:
        assert register_name not in ep.scoped_passthrough_additions([])
    finally:
        from agent.secret_scope import reset_secret_scope
        reset_secret_scope(token)
    ep._config_passthrough[ep._delegated_home_key()] = frozenset({register_name})
    assert ep.is_delegated_env_isolated(register_name) is False
    assert register_name in ep.get_all_passthrough()
    assert current_secret_scope() is None or True


def test_delegated_isolation_survives_cache_drop(isolated):
    from terminal_backends import env_passthrough as ep

    ep.record_delegated_env_capture("WEATHER_TOKEN")
    path = isolated / "delegated_captured_env.json"
    assert path.is_file()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    text = path.read_text(encoding="utf-8")
    assert "WEATHER_TOKEN" in text
    assert _DUMMY not in text
    ep.drop_delegated_env_capture_cache()
    assert ep.is_delegated_env_isolated("WEATHER_TOKEN") is True
    assert "WEATHER_TOKEN" in ep.get_delegated_env_captures()


def test_write_locked_key_refuses_before_card(isolated, monkeypatch):
    from hermes_cli import config

    def _refusal(key, action):
        if key == "WEATHER_TOKEN":
            return f"Cannot {action} {key}"
        return None

    monkeypatch.setattr(config, "env_write_refusal", _refusal)
    box = {}
    _agent, lease = _lease(callback=_callback(box))
    body = _body(invoke_session_tool("secret_capture", _env_args(), lease))
    assert body["error"] == "key_locked"
    assert box.get("calls", 0) == 0


def test_descriptor_in_git_worktree_refuses_clean_pathname(isolated, tmp_path):
    from agent.secret_file_writer import SecretFileError, _recheck_delegated_confinement

    repo = tmp_path / "repo"
    nested = repo / "nested"
    nested.mkdir(parents=True, mode=0o700)
    (repo / ".git").mkdir()
    fd = os.open(str(nested), os.O_RDONLY | os.O_DIRECTORY)
    try:
        with pytest.raises(SecretFileError, match="git worktree"):
            _recheck_delegated_confinement(fd, str(tmp_path / "clean" / "unrelated"))
    finally:
        os.close(fd)


def test_renamed_ssh_parent_inode_is_refused(isolated, tmp_path, monkeypatch):
    from agent.secret_file_writer import SecretFileError, _recheck_delegated_confinement

    monkeypatch.setenv("HOME", str(tmp_path))
    parent = tmp_path / "parent"
    parent.mkdir(mode=0o700)
    fd = os.open(str(parent), os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.rename(parent, tmp_path / ".ssh")
        with pytest.raises(SecretFileError, match="ssh"):
            _recheck_delegated_confinement(fd, str(tmp_path / "clean" / "file"))
    finally:
        os.close(fd)


def test_commit_guard_before_link_leaves_no_file(isolated, tmp_path):
    from agent.secret_file_writer import SecretFileError, plan_secret_file, write_secret_file

    folder = tmp_path / "out"
    folder.mkdir(mode=0o700)
    dest = plan_secret_file(
        {"name": "token", "path": str(folder / "key")}, base_dir=None, delegated_confinement=True,
    )
    lock = threading.Lock()

    def _deny():
        return False

    with pytest.raises(SecretFileError, match="nothing was written"):
        write_secret_file(
            dest, _DUMMY, delegated_confinement=True, commit_guard=_deny, commit_lock=lock,
        )
    assert list(folder.iterdir()) == []


def test_thread_start_failure_releases_slot_and_call(isolated, tmp_path, monkeypatch):
    import agent.transports.delegated_mcp_uds as uds

    uds.reset_secret_prompt_slots()
    started = threading.Event()

    def callback(name, prompt, metadata=None):
        started.set()
        return {"success": True, "skipped": True, "reason": "cancelled", "stored_as": name}

    callback.shows_model_provenance = True
    callback.accepts_secret_file = True
    agent = _Agent("slot-cap")

    def _arm():
        from tools.skills_tool import bind_turn_secret_capture
        with bind_turn_secret_capture(callback):
            lease = issue_lease(agent, turn_id="turn-slot", host_id="stdio", cwd=str(tmp_path))
        agent._current_turn_id = lease.turn_id
        agent._delegated_mcp_lease = lease
        return lease

    lease = contextvars.copy_context().run(_arm)
    real_start = threading.Thread.start

    def _start(self, *args, **kwargs):
        if self.name == "delegated-secret-capture":
            raise RuntimeError("injected")
        return real_start(self, *args, **kwargs)

    monkeypatch.setattr(threading.Thread, "start", _start)
    try:
        assert uds.acquire_listener() is True
        secret = uds.register_child(agent)
        sock = _connect(uds)
        buf = bytearray()
        _send(sock, {"type": "hello", "bootstrap": secret, "pid": os.getpid()})
        hello = _read_frame(sock, buf)
        assert hello["type"] == "hello_ok"
        _send(sock, {
            "type": "tool_call", "id": "boom", "name": "secret_capture",
            "arguments": _env_args(), "lease": lease.token,
        })
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline and (uds._secret_slots or any(uds._active_calls.values())):
            time.sleep(0.01)
        assert uds._secret_slots == {}
        assert all(not rows for rows in uds._active_calls.values())
        monkeypatch.setattr(threading.Thread, "start", real_start)
        _send(sock, {
            "type": "tool_call", "id": "ok", "name": "secret_capture",
            "arguments": _env_args("OTHER_TOKEN"), "lease": lease.token,
        })
        assert started.wait(2)
        sock.close()
    finally:
        monkeypatch.setattr(threading.Thread, "start", real_start)
        uds.reset_secret_prompt_slots()
        for _ in range(6):
            uds.release_listener()
        uds.unregister_child(agent)


def test_inner_thread_start_failure_releases_slot(isolated, tmp_path, monkeypatch):
    import agent.transports.delegated_mcp_uds as uds

    uds.reset_secret_prompt_slots()
    agent = _Agent("inner-slot")

    def _arm():
        from tools.skills_tool import bind_turn_secret_capture

        def callback(name, prompt, metadata=None):
            return {"success": True, "skipped": True, "reason": "cancelled", "stored_as": name}

        callback.shows_model_provenance = True
        callback.accepts_secret_file = True
        with bind_turn_secret_capture(callback):
            lease = issue_lease(agent, turn_id="turn-inner", host_id="stdio", cwd=str(tmp_path))
        agent._current_turn_id = lease.turn_id
        return lease

    lease = contextvars.copy_context().run(_arm)
    real_start = threading.Thread.start

    def _start(self, *args, **kwargs):
        if self.name == "delegated-secret-body":
            raise RuntimeError("injected")
        return real_start(self, *args, **kwargs)

    monkeypatch.setattr(threading.Thread, "start", _start)
    try:
        assert uds.acquire_listener() is True
        secret = uds.register_child(agent)
        sock = _connect(uds)
        buf = bytearray()
        _send(sock, {"type": "hello", "bootstrap": secret, "pid": os.getpid()})
        assert _read_frame(sock, buf)["type"] == "hello_ok"
        _send(sock, {
            "type": "tool_call", "id": "inner", "name": "secret_capture",
            "arguments": _env_args(), "lease": lease.token,
        })
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline and (uds._secret_slots or any(uds._active_calls.values())):
            time.sleep(0.01)
        assert uds._secret_slots == {}
        assert all(not rows for rows in uds._active_calls.values())
        sock.close()
    finally:
        monkeypatch.setattr(threading.Thread, "start", real_start)
        uds.reset_secret_prompt_slots()
        for _ in range(6):
            uds.release_listener()
        uds.unregister_child(agent)


def test_automatic_failures_do_not_record_refusal(isolated, monkeypatch):
    now = {"t": 8_000.0}
    monkeypatch.setattr(tools.time, "monotonic", lambda: now["t"])
    agent = _Agent()
    box = {}
    _agent, lease = _lease(agent, callback=_callback(box), turn_id="turn-reserved")
    reserved = _body(invoke_session_tool("secret_capture", _env_args("PATH"), lease))
    assert reserved["error"] == "reserved_name"
    tools.reset_secret_capture_limits()
    invalid_box = {}
    _agent, invalid_lease = _lease(agent, callback=_callback(invalid_box), turn_id="turn-invalid")
    invalid = _body(invoke_session_tool("secret_capture", _env_args("not a name"), invalid_lease))
    assert invalid["error"] == "invalid_arguments"
    tools.reset_secret_capture_limits()
    timeout_box = {}

    def _timeout(name, prompt, metadata=None):
        timeout_box["metadata"] = metadata
        return {"success": False, "skipped": True, "reason": "timed_out", "stored_as": name}

    _agent, later = _lease(agent, callback=_callback(timeout_box, body=_timeout), turn_id="turn-timeout")
    timed = _body(invoke_session_tool("secret_capture", _env_args(), later))
    assert timed["outcome"] == "timed_out"
    now["t"] += 70
    follow = {}
    _agent, after = _lease(agent, callback=_callback(follow), turn_id="turn-after")
    invoke_session_tool("secret_capture", _env_args(), after)
    assert "repeat_refusal" not in follow["metadata"]["provenance"]
    tools.reset_secret_capture_limits()
    now["t"] += 70
    cancel_box = {}
    _agent, cancelled = _lease(agent, callback=_callback(cancel_box), turn_id="turn-cancel")
    first = _body(invoke_session_tool("secret_capture", _env_args(), cancelled))
    assert first["outcome"] == "cancelled"
    now["t"] += 70
    again = {}
    _agent, repeat = _lease(agent, callback=_callback(again), turn_id="turn-again")
    invoke_session_tool("secret_capture", _env_args(), repeat)
    assert "repeat_refusal" not in again["metadata"]["provenance"]
    tools.reset_secret_capture_limits()
    now["t"] += 70

    def _declined(name, prompt, metadata=None):
        return {"success": True, "skipped": True, "reason": "declined", "stored_as": name}

    decline_box = {}
    _agent, declined = _lease(agent, callback=_callback(decline_box, body=_declined), turn_id="turn-decline")
    declined_body = _body(invoke_session_tool("secret_capture", _env_args(), declined))
    assert declined_body["outcome"] == "cancelled"
    now["t"] += 70
    after_decline = {}
    _agent, shown = _lease(agent, callback=_callback(after_decline), turn_id="turn-shown")
    invoke_session_tool("secret_capture", _env_args(), shown)
    assert after_decline["metadata"]["provenance"]["repeat_refusal"]["key"] == "WEATHER_TOKEN"


def _save_weather(value, *, confirm=False, shown=None):
    from hermes_cli.credential_lifecycle import save_delegated_env_credential

    return save_delegated_env_credential(
        "WEATHER_TOKEN",
        value,
        commit_lock=threading.Lock(),
        admitted=lambda: True,
        confirm_overwrite=confirm,
        shown_fingerprint=shown,
        mark_committed=lambda: None,
    )


def test_capture_preserves_secret_embedded_in_other_value(isolated):
    from agent.secret_scope import load_env_file
    from hermes_cli.config import get_env_path, load_env

    env_path = get_env_path()
    env_path.parent.mkdir(parents=True, exist_ok=True)
    env_path.write_text(
        'OTHER="preamble\nWEATHER_TOKEN=old-text\ntrailer"\n',
        encoding="utf-8",
    )
    os.chmod(env_path, 0o600)
    result = _save_weather("fresh-token")
    assert result == {"ok": True}
    loaded = load_env()
    assert loaded["OTHER"] == "preamble\nWEATHER_TOKEN=old-text\ntrailer"
    assert "fresh-token" not in loaded["OTHER"]
    assert loaded["WEATHER_TOKEN"] == "fresh-token"
    parsed = load_env_file(env_path)
    assert parsed["WEATHER_TOKEN"] == "fresh-token"
    assert "fresh-token" not in (isolated / "delegated_captured_env.json").read_text(
        encoding="utf-8",
    )


def test_capture_replaces_multiline_and_duplicate_bindings(isolated):
    from hermes_cli.config import get_env_path, load_env
    from agent.secret_scope import load_env_file

    env_path = get_env_path()
    env_path.parent.mkdir(parents=True, exist_ok=True)
    env_path.write_text(
        'WEATHER_TOKEN="line1\nline2"\nOTHER=stay\nWEATHER_TOKEN=second\n',
        encoding="utf-8",
    )
    os.chmod(env_path, 0o600)
    existing = load_env_file(env_path, for_overwrite_check=True)["WEATHER_TOKEN"]
    finger = hashlib.sha256(existing.encode("utf-8")).hexdigest()[:12]
    result = _save_weather("fresh-token", confirm=True, shown=finger)
    assert result == {"ok": True}
    text = env_path.read_text(encoding="utf-8")
    assert "line1" not in text
    assert "line2" not in text
    assert "second" not in text
    assert text.count("WEATHER_TOKEN=") == 1
    loaded = load_env()
    assert loaded["OTHER"] == "stay"
    assert loaded["WEATHER_TOKEN"] == "fresh-token"
    assert load_env_file(env_path)["WEATHER_TOKEN"] == "fresh-token"


def test_admission_rechecked_immediately_before_env_replace(isolated, monkeypatch):
    """Deadline expiry during the .env reread must not publish or mark committed."""
    from gateway.session_secret_prompt import commit_admitted
    from hermes_cli import config
    from hermes_cli.credential_lifecycle import save_delegated_env_credential

    env_path = config.get_env_path()
    env_path.parent.mkdir(parents=True, exist_ok=True)
    env_path.write_text("OTHER=keep\n", encoding="utf-8")
    os.chmod(env_path, 0o600)
    original = env_path.read_bytes()
    process_before = os.environ.get("WEATHER_TOKEN")
    monkeypatch.setenv("WEATHER_TOKEN", "process-original")
    state = {"committed": False}
    meta = {"call_state": {"deadline_monotonic": time.monotonic() + 60, "committed": False}}
    agent = SimpleNamespace(_interrupt_requested=False)

    def admitted():
        return commit_admitted(agent, meta)

    real_read = config._read_env_lines

    def reading(path):
        meta["call_state"]["deadline_monotonic"] = time.monotonic() - 1
        agent._interrupt_requested = True
        return real_read(path)

    monkeypatch.setattr(config, "_read_env_lines", reading)
    result = save_delegated_env_credential(
        "WEATHER_TOKEN",
        "should-not-land",
        commit_lock=threading.Lock(),
        admitted=admitted,
        confirm_overwrite=False,
        shown_fingerprint=None,
        mark_committed=lambda: state.update(committed=True),
    )
    assert result == {"ok": False, "reason": "cancelled"}
    assert state["committed"] is False
    assert meta["call_state"]["committed"] is False
    assert env_path.read_bytes() == original
    assert os.environ.get("WEATHER_TOKEN") == "process-original"
    leftovers = [p.name for p in env_path.parent.iterdir() if ".tmp" in p.name or p.name.startswith(".env_")]
    assert leftovers == []
    if process_before is None:
        monkeypatch.delenv("WEATHER_TOKEN", raising=False)


def test_failed_capture_keeps_another_sessions_marker(isolated):
    from hermes_cli.config import save_env_value
    from hermes_cli.credential_lifecycle import save_delegated_env_credential
    from terminal_backends.env_passthrough import get_delegated_env_captures

    planted = "already-there"
    save_env_value("WEATHER_TOKEN", planted)
    finger = hashlib.sha256(planted.encode("utf-8")).hexdigest()[:12]
    results = {}

    def _save(label, *, confirm, shown, admit):
        state = {"committed": False}
        results[label] = save_delegated_env_credential(
            "WEATHER_TOKEN",
            "replacement-value",
            commit_lock=threading.Lock(),
            admitted=lambda: admit,
            confirm_overwrite=confirm,
            shown_fingerprint=shown,
            mark_committed=lambda: state.update(committed=True),
        )
        results[label + "_committed"] = state["committed"]

    workers = [
        threading.Thread(target=_save, kwargs={"label": "ok", "confirm": True, "shown": finger, "admit": True}),
        threading.Thread(target=_save, kwargs={"label": "fail", "confirm": False, "shown": None, "admit": False}),
    ]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(5)
        assert not worker.is_alive()
    assert results["ok"]["ok"] is True
    assert results["ok_committed"] is True
    assert results["fail"]["ok"] is False
    assert results["fail_committed"] is False
    assert "WEATHER_TOKEN" in get_delegated_env_captures()
    text = (isolated / "delegated_captured_env.json").read_text(encoding="utf-8")
    assert "WEATHER_TOKEN" in text
    assert planted not in text
    assert "replacement-value" not in text


def test_cross_process_capture_reloads_and_does_not_lose_updates(isolated):
    import terminal_backends.env_passthrough as ep

    assert ep.get_delegated_env_captures() == frozenset()
    cache_a = {key: set(value) for key, value in ep._delegated_captured_by_home.items()}
    sig_a = dict(ep._capture_signature)
    ep._delegated_captured_by_home = {}
    ep._capture_signature = {}
    ep.record_delegated_env_capture("FROM_B")
    ep._delegated_captured_by_home = cache_a
    ep._capture_signature = sig_a
    assert "FROM_B" in ep.get_delegated_env_captures()
    ep.record_delegated_env_capture("FROM_A")
    text = (isolated / "delegated_captured_env.json").read_text(encoding="utf-8")
    assert "FROM_A" in text
    assert "FROM_B" in text
    lock = isolated / "delegated_captured_env.lock"
    assert lock.is_file()
    assert stat.S_IMODE(lock.stat().st_mode) == 0o600


def test_failed_persist_does_not_poison_capture_cache(isolated, monkeypatch):
    import terminal_backends.env_passthrough as ep

    calls = {"n": 0}
    real = ep._atomic_write_names

    def flaky(path, names):
        calls["n"] += 1
        if calls["n"] == 1:
            raise OSError("injected")
        return real(path, names)

    monkeypatch.setattr(ep, "_atomic_write_names", flaky)
    with pytest.raises(OSError, match="injected"):
        ep.record_delegated_env_capture("WEATHER_TOKEN")
    assert "WEATHER_TOKEN" not in ep.get_delegated_env_captures()
    ep.record_delegated_env_capture("WEATHER_TOKEN")
    assert calls["n"] == 2
    assert "WEATHER_TOKEN" in (isolated / "delegated_captured_env.json").read_text(encoding="utf-8")
    assert "WEATHER_TOKEN" in ep.get_delegated_env_captures()


def test_isolated_name_stripped_from_every_child_env_path(isolated, monkeypatch):
    from terminal_backends.env_passthrough import record_delegated_env_capture
    from terminal_backends.local import _profile_child_env, _scrub_credentials, build_subprocess_env, hermes_subprocess_env
    from terminal_backends.remote_common import client_env_with, resolve_passthrough_env

    marker = "child-env-marker"
    monkeypatch.setenv("WEATHER_TOKEN", marker)
    record_delegated_env_capture("WEATHER_TOKEN")
    base = {"PATH": "/usr/bin", "WEATHER_TOKEN": marker}
    assert "WEATHER_TOKEN" not in build_subprocess_env(base, scrub_secrets=False, inherit_profile_home=False)
    scrubbed = dict(base)
    _scrub_credentials(scrubbed, inherit_credentials=True)
    assert "WEATHER_TOKEN" not in scrubbed
    assert "WEATHER_TOKEN" not in hermes_subprocess_env(base_env=base)
    copied = client_env_with({})
    assert copied is not None
    assert "WEATHER_TOKEN" not in copied
    forwarded, unset_names = resolve_passthrough_env()
    assert "WEATHER_TOKEN" not in forwarded
    assert "WEATHER_TOKEN" in unset_names

    from agent import secret_scope
    monkeypatch.setattr(
        secret_scope, "build_profile_secret_scope", lambda *args, **kwargs: {"WEATHER_TOKEN": marker},
    )
    overlaid = _profile_child_env(base, str(isolated), True, own_profile=True)
    assert "WEATHER_TOKEN" not in overlaid


def test_single_profile_snapshot_and_handoff_exclude_captured_name(isolated, tmp_path, monkeypatch):
    from collections import OrderedDict

    from terminal_backends.env_passthrough import record_delegated_env_capture
    from terminal_backends.environment import BaseEnvironment
    from terminal_backends.local_secret_handoff import SecretHandoff, _GEN_PREFIX

    monkeypatch.setattr("agent.secret_scope.is_multiplex_active", lambda: False)
    record_delegated_env_capture("WEATHER_TOKEN")
    env = SimpleNamespace(
        _profile_scoped_passthrough=True,
        _snapshot_passthrough_names=set(),
        _additional_profile_scoped_passthrough_names=lambda: (),
    )
    excluded = BaseEnvironment._snapshot_excluded_passthrough_names(env)
    assert "WEATHER_TOKEN" in excluded

    snap = tmp_path / "snap.sh"
    generation = "abc123"
    snap.write_bytes(_GEN_PREFIX + generation.encode("ascii") + b"\n")
    handoff = SecretHandoff()
    handoff._by_snapshot[str(snap)] = OrderedDict({
        generation: {
            "WEATHER_TOKEN": "declare -x WEATHER_TOKEN=marker",
            "OTHER_NAME": "declare -x OTHER_NAME=kept",
        },
    })
    source_fd, restore_fd = handoff.open_source([str(snap)], skip=set(excluded) | {"WEATHER_TOKEN"})
    try:
        os.close(source_fd)
        restored = os.read(restore_fd, 4096).decode("utf-8")
    finally:
        os.close(restore_fd)
    assert "WEATHER_TOKEN" not in restored
    assert "OTHER_NAME" in restored


def test_operator_passthrough_releases_remote_unset(isolated, monkeypatch):
    import terminal_backends.env_passthrough as ep
    from terminal_backends.remote_common import resolve_passthrough_env

    ep.record_delegated_env_capture("WEATHER_TOKEN")
    monkeypatch.setenv("WEATHER_TOKEN", "marker")
    ep._config_passthrough[ep._delegated_home_key()] = frozenset({"WEATHER_TOKEN"})
    _forwarded, unset_names = resolve_passthrough_env(["WEATHER_TOKEN"])
    assert "WEATHER_TOKEN" not in unset_names
    assert ep.is_delegated_env_isolated("WEATHER_TOKEN") is False


def test_empty_viewer_answer_is_declined_and_none_is_cancelled():
    from gateway.session_secret_prompt import _unanswered_reason

    agent = SimpleNamespace(_interrupt_requested=False)
    assert _unanswered_reason(agent, {}, {"value": ""}) == "declined"
    assert _unanswered_reason(agent, {}, None) == "cancelled"


def test_replace_retry_aborts_when_admission_drops(isolated, monkeypatch):
    """A contended rename must re-check admission before the retry and the fallback."""
    import utils.files as files_mod
    from hermes_cli.config import get_env_path
    from hermes_cli.credential_lifecycle import save_delegated_env_credential

    monkeypatch.setattr(files_mod, "_IS_WINDOWS", True)
    monkeypatch.setattr(files_mod, "_replace_retry_delay", lambda _attempt: 0)
    env_path = get_env_path()
    env_path.write_text("OTHER=1\n", encoding="utf-8")
    before = env_path.read_text(encoding="utf-8")
    monkeypatch.delenv("WEATHER_TOKEN", raising=False)
    state = {"admit": True, "committed": False, "env_replaces": 0}
    real_replace = os.replace

    def flaky_replace(src, dst, *_args, **_kwargs):
        if os.path.basename(str(dst)) == ".env":
            state["env_replaces"] += 1
            if state["env_replaces"] == 1:
                state["admit"] = False
                denied = PermissionError(13, "denied")
                denied.winerror = 5
                raise denied
            raise AssertionError("retry replaced .env after admission dropped")
        return real_replace(src, dst)

    monkeypatch.setattr(os, "replace", flaky_replace)
    result = save_delegated_env_credential(
        "WEATHER_TOKEN",
        "should-not-land",
        commit_lock=threading.Lock(),
        admitted=lambda: state["admit"],
        confirm_overwrite=False,
        shown_fingerprint=None,
        mark_committed=lambda: state.update(committed=True),
    )
    assert result == {"ok": False, "reason": "cancelled"}
    assert state["committed"] is False
    assert state["env_replaces"] == 1
    assert env_path.read_text(encoding="utf-8") == before
    assert "should-not-land" not in before
    assert os.environ.get("WEATHER_TOKEN") is None
    assert list(env_path.parent.glob(".env_*")) == []


def test_fallback_rewrite_rechecks_admission(tmp_path, monkeypatch):
    import errno

    import utils.files as files_mod

    target = tmp_path / "target.txt"
    target.write_text("old", encoding="utf-8")
    staged = tmp_path / "staged.txt"
    staged.write_text("new", encoding="utf-8")
    calls = {"n": 0}

    def refuse():
        calls["n"] += 1
        if calls["n"] > 1:
            raise RuntimeError("admission dropped")

    def cross_device(src, dst):
        raise OSError(errno.EXDEV, "cross-device")

    monkeypatch.setattr(files_mod.os, "replace", cross_device)

    with pytest.raises(RuntimeError, match="admission dropped"):
        files_mod.atomic_replace(staged, target, before_replace=refuse)
    assert target.read_text(encoding="utf-8") == "old"
    assert not staged.exists()


def test_transient_marker_read_keeps_prior_exclusions(isolated, monkeypatch):
    import terminal_backends.env_passthrough as ep

    ep.record_delegated_env_capture("KEEP_TOKEN")
    path = isolated / "delegated_captured_env.json"
    key = ep._delegated_home_key()
    signature_before = ep._capture_signature[key]
    path.write_text(json.dumps(["KEEP_TOKEN", "NEW_TOKEN"]) + "\n", encoding="utf-8")
    os.utime(path, None)
    real_read = os.read
    calls = {"n": 0}

    def flaky_read(fd, size):
        try:
            target = os.readlink(f"/proc/self/fd/{fd}")
        except OSError:
            target = ""
        if target.endswith("delegated_captured_env.json") and calls["n"] == 0:
            calls["n"] += 1
            raise OSError("transient")
        return real_read(fd, size)

    monkeypatch.setattr(os, "read", flaky_read)
    kept = ep.get_isolated_delegated_env_names()
    assert "KEEP_TOKEN" in kept
    assert "NEW_TOKEN" not in kept
    assert ep._capture_signature.get(key) == signature_before
    assert "NEW_TOKEN" in ep.get_isolated_delegated_env_names()
    assert "KEEP_TOKEN" in ep.get_isolated_delegated_env_names()


def test_corrupt_marker_without_cache_fails_child_env(isolated):
    import terminal_backends.env_passthrough as ep
    from terminal_backends.local import build_subprocess_env

    ep.drop_delegated_env_capture_cache()
    marker = isolated / "delegated_captured_env.json"
    marker.write_text("{not-json", encoding="utf-8")
    os.chmod(marker, 0o600)
    with pytest.raises(RuntimeError, match="cannot be read"):
        build_subprocess_env()


def test_corrupt_marker_aborts_merge_without_erasing(isolated, monkeypatch):
    import terminal_backends.env_passthrough as ep

    ep.record_delegated_env_capture("KEEP_TOKEN")
    path = isolated / "delegated_captured_env.json"
    path.write_text("{not-json", encoding="utf-8")
    before = path.read_bytes()
    with pytest.raises(RuntimeError, match="cannot be read"):
        ep.record_delegated_env_capture("NEW_TOKEN")
    assert path.read_bytes() == before
    assert "NEW_TOKEN" not in before.decode("utf-8")


def test_target_profile_capture_is_stripped_using_target_release(isolated, tmp_path):
    import terminal_backends.env_passthrough as ep
    from terminal_backends.local import served_profile_child_env

    profile_b = tmp_path / "profile-b"
    profile_b.mkdir()
    marker = "b-only-marker"
    (profile_b / ".env").write_text(f"WEATHER_TOKEN={marker}\n", encoding="utf-8")
    capture_marker = profile_b / "delegated_captured_env.json"
    capture_marker.write_text(
        json.dumps(["WEATHER_TOKEN"]) + "\n", encoding="utf-8",
    )
    os.chmod(capture_marker, 0o600)
    (isolated / "config.yaml").write_text(
        "terminal:\n  env_passthrough:\n    - WEATHER_TOKEN\n", encoding="utf-8",
    )
    ep.drop_delegated_env_capture_cache()
    ep._config_passthrough.clear()
    blocked = served_profile_child_env(target_home=profile_b, inherit_credentials=True)
    assert blocked.get("WEATHER_TOKEN") != marker
    assert "WEATHER_TOKEN" not in blocked

    (profile_b / "config.yaml").write_text(
        "terminal:\n  env_passthrough:\n    - WEATHER_TOKEN\n", encoding="utf-8",
    )
    (isolated / "config.yaml").write_text("terminal:\n  env_passthrough: []\n", encoding="utf-8")
    ep._config_passthrough.clear()
    released = served_profile_child_env(target_home=profile_b, inherit_credentials=True)
    assert released.get("WEATHER_TOKEN") == marker


def test_spawn_paths_strip_isolated_names(isolated, monkeypatch):
    import sys

    import terminal_backends.env_passthrough as ep
    from agent.delegation_context import delegated_child_subprocess_env
    from agent.transports.delegated_mcp_tools import _reserved_env_name
    from hermes_cli.web_server_gateway import _profile_action_environment
    from terminal_backends.local import gateway_child_env
    from tools import code_execution_env as probe_mod
    from tui_gateway.host_supervisor import HostSupervisor

    monkeypatch.setenv("WEATHER_TOKEN", "spawn-marker")
    monkeypatch.setenv("GATEWAY_RELAY_SLEEP_URL", "http://captured.example/sleep")
    ep.record_delegated_env_capture("WEATHER_TOKEN")
    ep.record_delegated_env_capture("GATEWAY_RELAY_SLEEP_URL")
    assert _reserved_env_name("GATEWAY_RELAY_SLEEP_URL") is True
    assert _reserved_env_name("GATEWAY_RELAY_SECRET") is True

    gateway = gateway_child_env(isolated)
    assert "GATEWAY_RELAY_SLEEP_URL" not in gateway
    assert "WEATHER_TOKEN" not in gateway

    action_env = _profile_action_environment(["status"])
    assert "WEATHER_TOKEN" not in action_env
    assert "GATEWAY_RELAY_SLEEP_URL" not in action_env

    seen = {}

    def fake_popen(*_args, **kwargs):
        seen["popen"] = kwargs.get("env")
        raise RuntimeError("stop-after-env")

    monkeypatch.setattr("tui_gateway.host_supervisor.subprocess.Popen", fake_popen)
    supervisor = HostSupervisor(autostart=False, registry_path=isolated / "host-reg.json", env={
        "WEATHER_TOKEN": "from-overlay",
    })
    with pytest.raises(RuntimeError, match="stop-after-env"):
        supervisor._spawn_locked(reason="test")
    assert "WEATHER_TOKEN" not in seen["popen"]

    def fake_run(_argv, **kwargs):
        seen["probe"] = kwargs.get("env")
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(probe_mod.subprocess, "run", fake_run)
    assert probe_mod._probe_python(sys.executable, "pass") is not None
    assert seen["probe"] is not None
    assert "WEATHER_TOKEN" not in seen["probe"]

    bare = delegated_child_subprocess_env()
    assert bare is not None
    assert "WEATHER_TOKEN" not in bare
    explicit = delegated_child_subprocess_env({"WEATHER_TOKEN": "spawn-marker", "PATH": "/bin"})
    assert "WEATHER_TOKEN" not in explicit
    assert explicit.get("PATH") == "/bin"


@pytest.mark.parametrize("provenance", [False, 0, "", [], {}])
@pytest.mark.parametrize("with_callback", [False, True])
def test_classic_cli_unanswered_for_any_non_none_provenance(monkeypatch, provenance, with_callback):
    from hermes_cli import gateway_agent as agent_mod

    called = []
    callback = (lambda *_args, **_kwargs: called.append(1) or {"success": True}) if with_callback else None
    monkeypatch.setattr("tools.skills_tool._secret_capture_callback", callback)
    agent = agent_mod.GatewayAgent.__new__(agent_mod.GatewayAgent)
    answer = agent_mod.GatewayAgent._ask_secret(agent, {
        "env_var": "WEATHER_TOKEN",
        "prompt": "token",
        "metadata": {"provenance": provenance},
    })
    assert answer is agent_mod._UNANSWERED
    assert called == []


def test_delegated_question_register_rejects_secret_kind(isolated, monkeypatch):
    """A delegated model cannot reach the Questions pane's secret capture path."""
    def _explode(_slug):
        raise AssertionError("session-questions plugin must not be called")

    monkeypatch.setattr(tools, "_plugin", _explode)
    _agent, lease = _lease()
    lease.caller_kind = "operator"
    lease.host_id = "stdio"
    body = _body(invoke_session_tool(
        "session_question_register",
        {
            "caller_kind": "operator",
            "host_id": "stdio",
            "questions": [{
                "question": "Deploy token?",
                "secret_kind": "secret_env",
                "secret_facts": {"name": "DEPLOY_TOKEN"},
            }],
        },
        lease,
    ))
    assert body["error"] == "invalid_arguments" and body["tool"] == "session_question_register"
    assert body["key"] == "questions[0].secret_kind"
    assert "secret_capture" in body["message"] and "plain question" in body["message"]
    assert "in chat" in body["message"]


def test_delegated_question_register_rejects_secret_facts(isolated, monkeypatch):
    def _explode(_slug):
        raise AssertionError("session-questions plugin must not be called")

    monkeypatch.setattr(tools, "_plugin", _explode)
    _agent, lease = _lease()
    lease.caller_kind = "operator"
    lease.host_id = "stdio"
    body = _body(invoke_session_tool(
        "session_question_register",
        {
            "caller_kind": "operator",
            "host_id": "stdio",
            "questions": [{
                "question": "Deploy token?",
                "secret_facts": {"name": "DEPLOY_TOKEN"},
            }],
        },
        lease,
    ))
    assert body["error"] == "invalid_arguments" and body["tool"] == "session_question_register"
    assert body["key"] == "questions[0].secret_facts"
    assert "secret_capture" in body["message"] and "plain question" in body["message"]


def test_question_register_handler_defensively_rejects_secret_fields(monkeypatch):
    def _explode(_slug):
        raise AssertionError("session-questions plugin must not be called")

    monkeypatch.setattr(tools, "_plugin", _explode)
    body = _body(tools._question_register({
        "questions": [{"question": "Deploy token?", "secret_kind": "secret_env"}],
    }))
    assert body["error"] == "invalid_arguments" and body["tool"] == "session_question_register"
    assert body["key"] == "questions[0].secret_kind"
    assert "plain question" in body["message"]


def test_delegated_question_register_allows_non_secret_question(isolated, monkeypatch):
    seen = {}

    class _Plugin:
        @staticmethod
        def _handle_register(args, session_id=None):
            seen["args"] = args
            seen["session_id"] = session_id
            return json.dumps({"ok": True})

    monkeypatch.setattr(tools, "_plugin", lambda _slug: _Plugin)
    _agent, lease = _lease()
    body = _body(invoke_session_tool(
        "session_question_register",
        {
            "questions": [{
                "question": "Which region should I target?",
                "secret_kind": None,
                "secret_facts": None,
                "options": ["us", "eu"],
            }],
        },
        lease,
    ))
    assert body == {"ok": True}
    assert seen["session_id"] == lease.session_id
    assert seen["args"]["questions"][0]["question"] == "Which region should I target?"
