"""Spike constraints 1-5 for the delegated browser/computer_use UDS bridge.

These tests use generic names only and never touch a real browser or desktop:
handlers, availability checks and config flags are patched at the seam each
constraint names.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import contextvars
import json
import os
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

import agent.delegated_mcp_scope as scope
import agent.transports.delegated_mcp_tools as tools
import agent.transports.delegated_mcp_uds as uds
import agent.transports.hermes_tools_mcp_server as server_mod
from agent.delegated_mcp_scope import issue_lease
from agent.transports.delegated_mcp_tools import (
    BROWSER_BASE_MCP_TOOLS,
    BROWSER_CDP_MCP_TOOLS,
    BROWSER_MCP_TOOLS,
    COMPUTER_USE_MCP_TOOLS,
    OPT_IN_STDIO_SESSION_TOOLS,
    SESSION_TOOL_NAMES,
    WEB_CUA_MCP_TOOLS,
    WEB_CUA_MCP_TOOL_ORDER,
    invoke_session_tool,
    is_browser_tools_enabled,
    is_computer_use_enabled,
    web_cua_tool_specs,
)
from hermes_constants import (
    reset_hermes_home_key_cache,
    reset_hermes_home_override,
    set_hermes_home_override,
)

_LINUX_ONLY = pytest.mark.skipif(
    not sys.platform.startswith("linux"),
    reason="Delegated MCP Unix-socket bridge is Linux-only",
)

_PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
_DATA_URI_BIG = "data:image/png;base64," + base64.b64encode(b"p" * 700_000).decode("ascii")


class _Agent:
    def __init__(
        self,
        session_id: str = "sess-1",
        *,
        delegate_depth: int = 0,
        enabled_toolsets: list[str] | None = None,
        disabled_toolsets: list[str] | None = None,
    ) -> None:
        self.session_id = session_id
        self._current_turn_id = None
        self._delegated_mcp_lease = None
        self._delegate_depth = delegate_depth
        self._persist_disabled = False
        self.platform = None
        self._oneshot_session = None
        self._todo_store = SimpleNamespace(label=session_id)
        self.enabled_toolsets = enabled_toolsets
        self.disabled_toolsets = disabled_toolsets
        self._gateway_turn_context_notes = ""


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    home = Path(tempfile.mkdtemp(prefix="hb-"))
    monkeypatch.setenv("HERMES_HOME", str(home))
    token = set_hermes_home_override(home)
    reset_hermes_home_key_cache()
    monkeypatch.setattr(scope, "_lookup_session", lambda sid: _operator_record(sid))
    with scope._LOCK:
        scope._ROWS.clear()
    try:
        yield home
    finally:
        with scope._LOCK:
            scope._ROWS.clear()
        reset_hermes_home_override(token)
        reset_hermes_home_key_cache()
        shutil.rmtree(home, ignore_errors=True)


def _operator_record(_sid):
    return SimpleNamespace(source="cli", chat_type="dm", lineage_kind=None, model_config={})


def _lease(agent: _Agent | None = None, *, host_id: str = "stdio") -> tuple[_Agent, object]:
    agent = _Agent() if agent is None else agent
    agent._current_turn_id = "turn-1"

    def _issue():
        lease = issue_lease(agent, turn_id="turn-1", host_id=host_id)
        agent._delegated_mcp_lease = lease
        return lease

    lease = contextvars.copy_context().run(_issue)
    return agent, lease


def _enable_web(
    monkeypatch,
    *,
    browser: bool = True,
    cua: bool = True,
    cdp: bool = True,
    available: bool = True,
) -> None:
    monkeypatch.setattr(tools, "is_browser_tools_enabled", lambda **_kw: browser)
    monkeypatch.setattr(tools, "is_computer_use_enabled", lambda **_kw: cua)
    monkeypatch.setattr("tools.browser_use_cli.browser_exec_available", lambda: available)
    monkeypatch.setattr("tools.browser_vault_tool._check_vault_available", lambda: available)
    monkeypatch.setattr("tools.browser_cdp_tool._browser_cdp_check", lambda: cdp and available)
    monkeypatch.setattr("tools.computer_use.tool.check_computer_use_requirements", lambda: available)


def _body(raw: str) -> dict:
    return json.loads(raw)


# ---------------------------------------------------------------------------
# Constraint 1: opt-in config gates and opt-in stdio tier
# ---------------------------------------------------------------------------


def test_constraint1_opt_in_tool_sets_and_defaults():
    from hermes_cli.config import DEFAULT_CONFIG

    assert BROWSER_BASE_MCP_TOOLS == frozenset({"browser_exec", "browser_vault"})
    assert BROWSER_CDP_MCP_TOOLS == frozenset({"browser_cdp", "browser_dialog"})
    assert BROWSER_MCP_TOOLS == BROWSER_BASE_MCP_TOOLS | BROWSER_CDP_MCP_TOOLS
    assert COMPUTER_USE_MCP_TOOLS == frozenset({"computer_use"})
    assert WEB_CUA_MCP_TOOLS == BROWSER_MCP_TOOLS | COMPUTER_USE_MCP_TOOLS
    assert WEB_CUA_MCP_TOOLS.isdisjoint(SESSION_TOOL_NAMES)
    assert WEB_CUA_MCP_TOOLS <= set(OPT_IN_STDIO_SESSION_TOOLS)
    assert WEB_CUA_MCP_TOOLS.isdisjoint(server_mod.EXPOSED_TOOLS)
    assert not hasattr(tools, "EXPOSED_TOOLS")
    delegated_defaults = DEFAULT_CONFIG["delegated_mcp"]
    assert delegated_defaults["inline_secret_capture"] is False
    assert delegated_defaults["browser_tools"] is False
    assert delegated_defaults["computer_use"] is False


@pytest.mark.parametrize(
    ("flag", "fn"),
    [
        ("browser_tools", is_browser_tools_enabled),
        ("computer_use", is_computer_use_enabled),
    ],
)
def test_constraint1_config_gate_is_strict_bool(monkeypatch, flag, fn):
    for cfg in (
        {},
        {"delegated_mcp": {}},
        {"delegated_mcp": {flag: False}},
        {"delegated_mcp": {flag: "true"}},
        {"delegated_mcp": {flag: 1}},
        {"delegated_mcp": {flag: "yes"}},
    ):
        monkeypatch.setattr("hermes_cli.config.load_config", lambda cfg=cfg: cfg)
        assert fn() is False
    monkeypatch.setattr(
        "hermes_cli.config.load_config", lambda: {"delegated_mcp": {flag: True}},
    )
    assert fn() is True
    monkeypatch.setattr(
        "hermes_cli.config.load_config",
        lambda: (_ for _ in ()).throw(OSError("no config")),
    )
    assert fn() is False


def test_constraint1_profile_scope_is_used_for_flag_reads(monkeypatch):
    seen: list[str] = []

    @contextlib.contextmanager
    def _scope(path):
        seen.append(str(path))
        yield

    monkeypatch.setattr("hermes_cli.config.load_config", lambda: {"delegated_mcp": {"browser_tools": True, "computer_use": True}})
    monkeypatch.setattr("tools.clarify_secret.profile_secret_scope", _scope)
    assert is_browser_tools_enabled(profile_home="/tmp/profile-a") is True
    assert is_computer_use_enabled(profile_home="/tmp/profile-b") is True
    assert seen == ["/tmp/profile-a", "/tmp/profile-b"]


# ---------------------------------------------------------------------------
# Constraint 2: exact-name closed allowlists and fail-closed transport
# ---------------------------------------------------------------------------


def test_constraint2_allowlists_match_schemas_without_identity_fields():
    specs = {name: params for name, _desc, params in web_cua_tool_specs()}
    assert tuple(specs) == WEB_CUA_MCP_TOOL_ORDER
    for name in WEB_CUA_MCP_TOOLS:
        schema_props = set((specs[name].get("properties") or {}).keys())
        allowed = set(tools._ALLOWLISTS[name])
        assert schema_props <= allowed, name
        assert "task_id" not in allowed and "session_id" not in allowed
    assert {"code"}.issubset(tools._ALLOWLISTS["computer_use"])
    assert tools._ALLOWLISTS["browser_exec"] == {"code", "session", "timeout_s"}
    assert tools._ALLOWLISTS["browser_vault"] == {"action", "handle", "backend", "label", "target"}
    assert tools._ALLOWLISTS["browser_cdp"] == {"method", "params", "target_id", "frame_id", "timeout"}
    assert tools._ALLOWLISTS["browser_dialog"] == {"action", "prompt_text", "dialog_id"}


def test_constraint2_task_id_is_rejected_and_identity_is_stripped(monkeypatch):
    _enable_web(monkeypatch)
    _agent, lease = _lease()
    seen = {}
    monkeypatch.setattr(
        "tools.browser_vault_tool._handle_vault",
        lambda args, **kw: seen.update(args=dict(args), **kw) or json.dumps({"ok": True}),
    )
    rejected = _body(invoke_session_tool(
        "browser_vault", {"action": "list", "task_id": "spoof"}, lease,
    ))
    assert rejected == {"error": "invalid_arguments", "tool": "browser_vault", "key": "task_id"}
    assert seen == {}
    ok = _body(invoke_session_tool(
        "browser_vault", {"action": "list", "session_id": "spoof"}, lease,
    ))
    assert ok == {"ok": True}
    assert seen["task_id"] == lease.session_id
    assert "session_id" not in seen["args"]


def test_constraint2_all_web_tools_require_opt_in_host_and_toolset(monkeypatch):
    calls: list[tuple] = []
    monkeypatch.setattr("tools.browser_use_cli._handle_browser_exec", lambda *a, **k: calls.append("exec") or "{}")
    monkeypatch.setattr("tools.browser_vault_tool._handle_vault", lambda *a, **k: calls.append("vault") or "{}")
    monkeypatch.setattr("tools.browser_cdp_tool.browser_cdp", lambda *a, **k: calls.append("cdp") or "{}")
    monkeypatch.setattr("tools.browser_dialog_tool.browser_dialog", lambda *a, **k: calls.append("dialog") or "{}")
    monkeypatch.setattr("tools.computer_use.tool.handle_computer_use", lambda *a, **k: calls.append("cua") or "{}")
    args_by_name = {
        "browser_exec": {"code": "print(1)"},
        "browser_vault": {"action": "list"},
        "browser_cdp": {"method": "Target.getTargets"},
        "browser_dialog": {"action": "accept"},
        "computer_use": {"action": "list_windows"},
    }
    # Opt-in flags are off by default.
    monkeypatch.setattr(tools, "is_browser_tools_enabled", lambda **_kw: False)
    monkeypatch.setattr(tools, "is_computer_use_enabled", lambda **_kw: False)
    _agent, lease = _lease()
    for name, args in args_by_name.items():
        assert _body(invoke_session_tool(name, args, lease))["error"] == "caller_forbidden", name
    assert calls == []
    # Flag on, but a non-stdio lease is refused.
    _enable_web(monkeypatch)
    _agent, http_lease = _lease(_Agent("sess-http"), host_id="http")
    for name, args in args_by_name.items():
        assert _body(invoke_session_tool(name, args, http_lease))["error"] == "caller_forbidden", name
    # Flag on, but the relevant toolset is disabled on the agent.
    disabled_agent = _Agent("sess-nobrowser", disabled_toolsets=["browser", "computer_use"])
    _agent, disabled_lease = _lease(disabled_agent)
    for name, args in args_by_name.items():
        assert _body(invoke_session_tool(name, args, disabled_lease))["error"] == "caller_forbidden", name
    assert calls == []


# ---------------------------------------------------------------------------
# Constraint 3: browser_vault operator-only boundaries
# ---------------------------------------------------------------------------


def test_constraint3_browser_vault_actions_and_payment_boundary(monkeypatch):
    _enable_web(monkeypatch)
    seen: list[dict] = []

    def _handle(args, **kw):
        seen.append({"args": dict(args), "task_id": kw.get("task_id")})
        return json.dumps({"success": True, "action": args.get("action")})

    monkeypatch.setattr("tools.browser_vault_tool._handle_vault", _handle)
    _agent, lease = _lease()
    unknown = _body(invoke_session_tool("browser_vault", {"action": "reveal_secret"}, lease))
    assert unknown == {"error": "invalid_arguments", "tool": "browser_vault", "key": "action"}
    for action, extra in (
        ("list", {}),
        ("fill", {"handle": "h-login"}),
        ("enter_code", {"handle": "h-login"}),
        ("save_login", {"label": "Site"}),
        ("unlock", {"backend": "onepassword"}),
    ):
        body = _body(invoke_session_tool("browser_vault", {"action": action, **extra}, lease))
        assert body["success"] is True
        assert seen[-1]["task_id"] == lease.session_id
        assert seen[-1]["args"]["action"] == action

    # Non-operator save_login/unlock: explicit refusal, no handler call.
    sub_agent = _Agent("sess-sub", delegate_depth=1)
    _sub, sub_lease = _lease(sub_agent)
    assert sub_lease.caller_kind == "subagent"
    before = len(seen)
    for action, extra in (("save_login", {"label": "Site"}), ("unlock", {"backend": "onepassword"})):
        body = _body(invoke_session_tool("browser_vault", {"action": action, **extra}, sub_lease))
        assert body["error"] == "caller_forbidden" and body["tool"] == "browser_vault"
        assert "operator-only" in body["message"]
    assert len(seen) == before

    # Payment metadata: non-operator refused before _handle_vault; operator proceeds.
    payment_backend = SimpleNamespace(get_meta=lambda _handle: SimpleNamespace(kind="payment"))
    login_backend = SimpleNamespace(get_meta=lambda _handle: SimpleNamespace(kind="login"))
    monkeypatch.setattr("agent.vault_backends.backend_for_handle", lambda handle: payment_backend)
    refused = _body(invoke_session_tool(
        "browser_vault", {"action": "fill", "handle": "card-1"}, sub_lease,
    ))
    assert refused == {
        "error": "caller_forbidden",
        "tool": "browser_vault",
        "message": "Payment card fill is operator-only and requires interactive confirmation.",
    }
    assert len(seen) == before
    paid = _body(invoke_session_tool("browser_vault", {"action": "fill", "handle": "card-1"}, lease))
    assert paid["success"] is True and seen[-1]["task_id"] == lease.session_id
    # Non-payment handle for a non-operator still runs.
    monkeypatch.setattr("agent.vault_backends.backend_for_handle", lambda handle: login_backend)
    login = _body(invoke_session_tool("browser_vault", {"action": "fill", "handle": "login-1"}, sub_lease))
    assert login["success"] is True


def test_constraint3_browser_cdp_and_dialog_require_cdp_check_and_toolset(monkeypatch):
    _enable_web(monkeypatch, browser=True, cua=True, cdp=False, available=True)
    seen: list[tuple] = []
    monkeypatch.setattr(
        "tools.browser_cdp_tool.browser_cdp",
        lambda method, **kw: seen.append(("cdp", method, kw)) or json.dumps({"success": True}),
    )
    monkeypatch.setattr(
        "tools.browser_dialog_tool.browser_dialog",
        lambda action, **kw: seen.append(("dialog", action, kw)) or json.dumps({"success": True}),
    )
    _agent, lease = _lease()
    assert _body(invoke_session_tool("browser_cdp", {"method": "Target.getTargets"}, lease))["error"] == "caller_forbidden"
    assert _body(invoke_session_tool("browser_dialog", {"action": "accept"}, lease))["error"] == "caller_forbidden"
    assert seen == []
    # CDP check true: calls reach the handlers with lease identity.
    _enable_web(monkeypatch, cdp=True)
    cdp = _body(invoke_session_tool(
        "browser_cdp", {"method": "Target.getTargets", "params": {"a": 1}, "target_id": "t"}, lease,
    ))
    assert cdp == {"success": True}
    assert seen[-1][0] == "cdp" and seen[-1][2]["task_id"] == lease.session_id
    dialog = _body(invoke_session_tool("browser_dialog", {"action": "accept", "prompt_text": "x"}, lease))
    assert dialog == {"success": True}
    assert seen[-1][0] == "dialog" and seen[-1][2]["task_id"] == lease.session_id
    # Disabled browser-cdp toolset blocks both even when the CDP check is true.
    agent = _Agent("sess-nocdp", disabled_toolsets=["browser-cdp"])
    _agent, disabled_lease = _lease(agent)
    for name, args in (("browser_cdp", {"method": "Target.getTargets"}), ("browser_dialog", {"action": "accept"})):
        assert _body(invoke_session_tool(name, args, disabled_lease))["error"] == "caller_forbidden"


# ---------------------------------------------------------------------------
# Constraint 4: off-lock dispatch, per-tool budgets, cancellation, multimodal
# ---------------------------------------------------------------------------


def test_constraint4_handler_serialization_and_computer_use_identity(monkeypatch, tmp_path):
    _enable_web(monkeypatch)
    image = tmp_path / "shot.png"
    image.write_bytes(_PNG)
    seen: dict[str, dict] = {}
    monkeypatch.setattr(
        "tools.browser_use_cli._handle_browser_exec",
        lambda args, **kw: seen.update(exec={"args": dict(args), **kw}) or {
            "_multimodal": True,
            "text_summary": "shot summary",
            "content": [{"type": "text", "text": "attach"}, {"type": "image_url", "image_url": {"url": _DATA_URI_BIG}}],
            "meta": {"screenshot_path": str(image), "native_vision": True},
        },
    )
    monkeypatch.setattr(
        "tools.computer_use.tool.handle_computer_use",
        lambda args, **kw: seen.update(cua={"args": dict(args), **kw}) or json.dumps(
            {"ok": False, "action": args.get("action"), "code": "human_has_control", "error": "human holds it"},
        ),
    )
    _agent, lease = _lease()
    raw = invoke_session_tool("browser_exec", {"code": "print(1)", "timeout_s": 30}, lease)
    assert seen["exec"]["task_id"] == lease.session_id
    assert len(raw) < 4096 and "base64" not in raw and _DATA_URI_BIG[:64] not in raw
    parsed = _body(raw)
    assert parsed["_delegated_multimodal"] is True
    assert parsed["image_path"] == str(image) and parsed["mime_type"] == "image/png"
    assert parsed["text"] == "shot summary"
    # computer_use accepts the program code argument and keeps lease identity.
    cua = invoke_session_tool("computer_use", {"action": "program", "code": "shot()"}, lease)
    assert seen["cua"]["task_id"] == lease.session_id
    assert seen["cua"]["session_id"] == lease.session_id
    assert _body(cua)["code"] == "human_has_control"
    # human_has_control from browser_exec is returned verbatim.
    monkeypatch.setattr(
        "tools.browser_use_cli._handle_browser_exec",
        lambda args, **kw: json.dumps({"success": False, "code": "human_has_control", "error": "taken over"}),
    )
    assert _body(invoke_session_tool("browser_exec", {"code": "print(2)"}, lease))["code"] == "human_has_control"


def test_constraint4_large_png_is_file_backed_under_4k_on_wire(monkeypatch):
    _enable_web(monkeypatch)
    monkeypatch.setattr(
        "tools.browser_use_cli._handle_browser_exec",
        lambda args, **kw: {
            "_multimodal": True,
            "text_summary": "large shot",
            "content": [
                {"type": "text", "text": "attached"},
                {"type": "image_url", "image_url": {"url": _DATA_URI_BIG}},
            ],
            "meta": {},
        },
    )
    _agent, lease = _lease()
    raw = invoke_session_tool("browser_exec", {"code": "print(1)"}, lease)
    assert len(raw.encode("utf-8")) < 4096
    parsed = _body(raw)
    assert parsed["_delegated_multimodal"] is True
    assert parsed["image_path"] and os.path.isfile(parsed["image_path"])
    assert stat.S_IMODE(os.stat(parsed["image_path"]).st_mode) == 0o600
    assert base64.b64encode(b"p" * 64).decode() not in raw
    hydrated = server_mod._hydrate_delegated_result("browser_exec", raw)
    assert [type(item).__name__ for item in hydrated.content] == ["TextContent", "ImageContent"]
    assert hydrated.content[1].mime_type == "image/png"
    assert len(base64.b64decode(hydrated.content[1].data)) == 700_000


@_LINUX_ONLY
def test_constraint4_uds_hello_and_round_trip(monkeypatch):
    _enable_web(monkeypatch, browser=True, cua=True, cdp=True, available=True)
    monkeypatch.setattr(
        "tools.browser_use_cli._handle_browser_exec",
        lambda args, **kw: {
            "_multimodal": True,
            "text_summary": "uds shot",
            "content": [
                {"type": "text", "text": "attached"},
                {"type": "image_url", "image_url": {"url": _DATA_URI_BIG}},
            ],
            "meta": {},
        },
    )
    agent, _lease_unused = _lease()
    with _bridge(monkeypatch) as bridge:
        raw = _Raw(bridge, agent)
        try:
            hello = raw.hello
            assert hello["browser_tools_enabled"] is True
            assert hello["browser_cdp_enabled"] is True
            assert hello["computer_use_enabled"] is True
            assert hello["tool_timeouts"]["browser_exec"] == uds.BROWSER_EXEC_TIMEOUT_S
            for name in ("browser_vault", "browser_cdp", "browser_dialog", "computer_use"):
                assert hello["tool_timeouts"][name] > 0
            raw.lease_token = hello["lease"]
            raw.send_tool_call("1", "browser_exec", {"code": "print(1)"}, raw.lease_token)
            frame = raw.read_until("1")
            assert frame["ok"] is True
            text = frame["text"]
            assert len(text.encode("utf-8")) < 8192
            assert _DATA_URI_BIG[:64] not in text
            parsed = json.loads(text)
            assert parsed["_delegated_multimodal"] is True
            assert os.path.isfile(parsed["image_path"])
            assert stat.S_IMODE(os.stat(parsed["image_path"]).st_mode) == 0o600
            hydrated = server_mod._hydrate_delegated_result("browser_exec", text)
            assert [type(item).__name__ for item in hydrated.content] == ["TextContent", "ImageContent"]
            assert hydrated.content[0].text == "uds shot"
        finally:
            raw.close()


@_LINUX_ONLY
def test_constraint4_uds_browser_vault_callback_propagation(monkeypatch):
    _enable_web(monkeypatch)
    from agent.vault_backends import unlock

    sentinel = lambda origin, host: {"identifier": "user@example.com", "password": "pw"}
    unlock.set_save_login_prompt_callback(sentinel)
    try:
        agent, lease = _lease()
    finally:
        unlock.set_save_login_prompt_callback(None)
    assert lease.thread_callbacks
    monkeypatch.setattr(
        "tools.browser_vault_tool._handle_vault",
        lambda args, **kw: json.dumps({
            "success": True,
            "task_id": kw.get("task_id"),
            "callback_present": unlock.get_save_login_prompt_callback() is sentinel,
        }),
    )
    with _bridge(monkeypatch) as bridge:
        raw = _Raw(bridge, agent)
        try:
            raw.send_tool_call(
                "1", "browser_vault", {"action": "save_login", "label": "Example"},
                raw.hello["lease"],
            )
            frame = raw.read_until("1")
            body = json.loads(frame["text"])
            assert body == {"success": True, "task_id": lease.session_id, "callback_present": True}
            assert unlock.get_save_login_prompt_callback() is None
            # Operator payment fill also reaches the handler on the callback-equipped worker.
            payment_backend = SimpleNamespace(get_meta=lambda _h: SimpleNamespace(kind="payment"))
            monkeypatch.setattr(
                "agent.vault_backends.backend_for_handle", lambda _h: payment_backend,
            )
            raw.send_tool_call(
                "2", "browser_vault", {"action": "fill", "handle": "card-1"},
                raw.hello["lease"],
            )
            frame = raw.read_until("2")
            payment_body = json.loads(frame["text"])
            assert payment_body == {
                "success": True, "task_id": lease.session_id, "callback_present": True,
            }
        finally:
            raw.close()


def test_constraint4_run_installs_and_restores_thread_callbacks():
    from agent.vault_backends import unlock

    sentinel = lambda origin, host: {"identifier": "u", "password": "p"}
    unlock.set_save_login_prompt_callback(sentinel)
    try:
        _agent, lease = _lease()
    finally:
        unlock.set_save_login_prompt_callback(None)
    box: dict[str, object] = {}

    def _worker() -> None:
        box["during"] = tools._run(lease, lambda: unlock.get_save_login_prompt_callback())
        box["after"] = unlock.get_save_login_prompt_callback()

    thread = threading.Thread(target=_worker)
    thread.start()
    thread.join(5)
    assert box["during"] is sentinel
    assert box["after"] is None
    assert unlock.get_save_login_prompt_callback() is None

    # A lease captured with no callbacks clears a reused worker's stale callback
    # while it runs and restores the worker's prior value afterward.
    fresh_agent = _Agent("sess-nocb")
    fresh_agent._current_turn_id = "turn-1"
    fresh_lease = contextvars.copy_context().run(
        lambda: issue_lease(fresh_agent, turn_id="turn-1", host_id="stdio"),
    )
    fresh_agent._delegated_mcp_lease = fresh_lease
    assert fresh_lease.thread_callbacks == ()
    seen: dict[str, object] = {}

    def _stale_worker() -> None:
        unlock.set_save_login_prompt_callback(sentinel)
        seen["during"] = tools._run(fresh_lease, lambda: unlock.get_save_login_prompt_callback())
        seen["after"] = unlock.get_save_login_prompt_callback()
        unlock.set_save_login_prompt_callback(None)

    thread = threading.Thread(target=_stale_worker)
    thread.start()
    thread.join(5)
    assert seen["during"] is None
    assert seen["after"] is sentinel


@_LINUX_ONLY
@pytest.mark.parametrize("trigger", ["lease_clear", "tool_cancel", "socket_drop"])
def test_constraint4_uds_browser_exec_cancellation(monkeypatch, trigger):
    _enable_web(monkeypatch)
    started = threading.Event()
    cancelled = threading.Event()

    def _handler(args, **kw):
        from tools.context import call_cancel_requested

        started.set()
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if call_cancel_requested():
                cancelled.set()
                return json.dumps({"success": False, "error": "cancelled"})
            time.sleep(0.02)
        return json.dumps({"success": True})

    monkeypatch.setattr("tools.browser_use_cli._handle_browser_exec", _handler)
    agent, lease = _lease()
    with _bridge(monkeypatch) as bridge:
        raw = _Raw(bridge, agent)
        try:
            raw.send_tool_call("1", "browser_exec", {"code": "print(1)"}, raw.hello["lease"])
            assert started.wait(2)
            if trigger == "lease_clear":
                bridge._notify_stdio_lease_clear(agent, lease)
                frame = raw.read_until("1")
                assert frame["ok"] is False and frame["text"] == "tool_timeout"
            elif trigger == "tool_cancel":
                raw.send({"type": "tool_cancel", "id": "1"})
                frame = raw.read_until("1")
                assert frame["ok"] is False and frame["text"] == "tool_timeout"
            else:
                raw.close()
            assert cancelled.wait(2)
        finally:
            raw.close()


@_LINUX_ONLY
def test_constraint4_uds_revoked_lease_and_session_mismatch(monkeypatch):
    _enable_web(monkeypatch)
    agent_a, lease_a = _lease(_Agent("sess-a"))
    _agent_b, lease_b = _lease(_Agent("sess-b"))
    with _bridge(monkeypatch) as bridge:
        raw_a = _Raw(bridge, agent_a)
        try:
            raw_a.send_tool_call("1", "browser_exec", {"code": "print(1)"}, lease_b.token)
            frame = raw_a.read_until("1")
            assert frame["type"] == "error" and frame["code"] == "session_mismatch"
            from agent.delegated_mcp_scope import revoke_lease

            revoke_lease(lease_a.token)
            raw_a.send_tool_call("2", "browser_exec", {"code": "print(2)"}, lease_a.token)
            frame = raw_a.read_until("2")
            assert frame["type"] == "error" and frame["code"] == "lease_revoked"
        finally:
            raw_a.close()


def test_constraint4_browser_exec_subprocess_cancel_aborts_process_group(isolated):
    import tools.browser_use_cli as bu_cli
    from tools.context import call_cancel_scope

    pid_file = isolated / "grandchild.pid"
    script = (
        "cat > /dev/null\n"
        "sleep 60 &\n"
        f"echo $! > {str(pid_file)!r}\n"
        "sleep 60\n"
    )
    cancel = threading.Event()
    result: dict[str, object] = {}

    def _run() -> None:
        with call_cancel_scope(cancel):
            try:
                bu_cli._run_cli_killing_process_group(
                    ["/bin/sh", "-c", script], "print(1)", os.environ.copy(), 30,
                )
            except subprocess.TimeoutExpired as exc:
                result["error"] = exc

    thread = threading.Thread(target=_run)
    started = time.monotonic()
    thread.start()
    from tests.waiting import wait_until

    wait_until(lambda: pid_file.exists(), timeout=5, what="grandchild pid file")
    grandchild = int(pid_file.read_text(encoding="utf-8").strip())
    cancel.set()
    thread.join(10)
    assert not thread.is_alive()
    assert isinstance(result.get("error"), subprocess.TimeoutExpired)
    assert time.monotonic() - started < 10

    def _dead() -> bool:
        try:
            os.kill(grandchild, 0)
        except ProcessLookupError:
            return True
        return False

    wait_until(_dead, timeout=5, what="grandchild process group killed")


# ---------------------------------------------------------------------------
# Constraint 5: screenshot masking + schema docs + bot_screen_note seam
# ---------------------------------------------------------------------------


def test_constraint5_masked_fill_js_marks_payment_and_otp_only():
    from agent.vault_login_classifier import build_fill_js

    plain = build_fill_js(
        [{"index": 0, "token": "current-password", "value": "pw"}],
        expected_origin="https://example.com", nonce="n1",
    )
    assert "data-hermes-vault-filled" not in plain
    marked = build_fill_js(
        [{"index": 0, "token": "cc-number", "value": "4111111111111111"}],
        expected_origin="https://example.com", nonce="n2", mask_filled=True,
    )
    assert 'setAttribute("data-hermes-vault-filled", "1")' in marked
    assert 'f.token !== "current-password"' in marked
    otp = build_fill_js(
        [{"index": 0, "token": "one-time-code", "value": "123456"}],
        expected_origin="https://example.com", nonce="n3", mask_filled=True,
    )
    assert 'data-hermes-vault-filled' in otp


def test_constraint5_screenshot_masks_and_restores_inline_style(tmp_path):
    from tools.browser_use_shot import (
        _MASK_VAULT_FILLED_JS,
        _RESTORE_VAULT_FILLED_JS,
        make_capture_screenshot,
    )

    calls: list[tuple[str, dict]] = []

    def _cdp(method, **params):
        calls.append((method, params))
        if method == "Runtime.evaluate":
            return {"result": {"value": 1}}
        if method == "Page.captureScreenshot":
            return {"data": base64.b64encode(_PNG).decode("ascii")}
        raise AssertionError(method)

    shot = make_capture_screenshot(_cdp, lambda: {"targetId": "t"})
    path = shot(str(tmp_path / "shot.png"))
    assert Path(path).read_bytes() == _PNG
    assert [c[0] for c in calls] == ["Runtime.evaluate", "Page.captureScreenshot", "Runtime.evaluate"]
    assert calls[0][1]["expression"] == _MASK_VAULT_FILLED_JS
    assert calls[2][1]["expression"] == _RESTORE_VAULT_FILLED_JS
    assert '[data-hermes-vault-filled="1"]' in _MASK_VAULT_FILLED_JS
    assert "removeAttribute('style')" in _RESTORE_VAULT_FILLED_JS
    assert "setAttribute('style', pair[1])" in _RESTORE_VAULT_FILLED_JS
    assert "shadowRoot" in _MASK_VAULT_FILLED_JS

    calls.clear()

    def _failing_cdp(method, **params):
        calls.append((method, params))
        if method == "Runtime.evaluate":
            return {"result": {"value": 1}}
        raise RuntimeError("capture failed")

    shot = make_capture_screenshot(_failing_cdp, lambda: {"targetId": "t"})
    with pytest.raises(RuntimeError):
        shot(str(tmp_path / "failed.png"))
    assert [c[0] for c in calls] == ["Runtime.evaluate", "Page.captureScreenshot", "Runtime.evaluate"]


def test_constraint5_vault_write_masks_payment_only(monkeypatch):
    from tools import browser_vault_tool

    expressions: list[str] = []
    monkeypatch.setattr(
        browser_vault_tool,
        "_eval_js_secret",
        lambda _task, expression: expressions.append(expression) or {
            "success": True, "result": json.dumps({"filled": 1}),
        },
    )
    fills = [{"index": 0, "token": "cc-number", "value": "4111111111111111"}]
    assert browser_vault_tool._js_write("t", fills, "https://example.com", "n", {"x": "y"})["success"] is True
    assert "data-hermes-vault-filled" not in expressions[-1]
    assert browser_vault_tool._js_write(
        "t", fills, "https://example.com", "n", {"x": "y"}, mask_filled=True,
    )["success"] is True
    assert 'data-hermes-vault-filled' in expressions[-1]


def test_constraint5_schema_descriptions_carry_screenshot_constraint():
    from tools.browser_use_cli import BROWSER_EXEC_SCHEMA
    from tools.browser_vault_tool import BROWSER_VAULT_SCHEMA

    for description in (BROWSER_EXEC_SCHEMA["description"], BROWSER_VAULT_SCHEMA["description"]):
        assert "page_list()" in description
        assert "never screenshot" in description.lower()
        assert "payment fill" in description.lower()


def test_constraint5_bot_screen_note_reaches_delegated_runtime_turn(monkeypatch):
    from agent.conversation_loop import _delegated_runtime_turn

    class _TurnAgent:
        session_id = "sess-turn"
        _current_turn_id = None
        _delegated_mcp_lease = None
        _delegate_depth = 0
        _persist_disabled = True
        platform = None
        _oneshot_session = None
        model = "m"
        _pending_delegate_completions = None

    agent = _TurnAgent()
    agent._gateway_turn_context_notes = "Bot Screen: this profile's own headless desktop is RUNNING."
    captured: dict[str, object] = {}
    state = SimpleNamespace(
        user_message="do the thing",
        original_user_message="do the thing",
        messages=[],
        effective_task_id="t",
        _should_review_memory=False,
        turn_id="turn-1",
        _spoken_reply_note=None,
        _delegated_user_context="",
    )
    spec = SimpleNamespace(
        lease_host_id=None,
        activate_fallback=None,
        api_mode="test",
        run_turn=lambda _agent, **kw: captured.update(kw) or {
            "final_response": "ok", "messages": [], "api_calls": 1,
        },
    )
    _delegated_runtime_turn(agent, state, spec)
    assert "Bot Screen:" in captured["user_message"]
    assert agent._gateway_turn_context_notes == ""


# ---------------------------------------------------------------------------
# Hydration validation, MCP registration, and cold subprocess boundary
# ---------------------------------------------------------------------------


def test_hydration_rejects_unsafe_paths_and_degrades_to_text(isolated, monkeypatch):
    (isolated / "cache" / "images").mkdir(parents=True)
    good = isolated / "cache" / "images" / "good.png"
    good.write_bytes(_PNG)
    good_result = server_mod._hydrate_delegated_result("browser_exec", json.dumps({
        "_delegated_multimodal": True, "text": "t", "image_path": str(good),
        "mime_type": "image/png", "meta": {},
    }))
    assert [type(item).__name__ for item in good_result.content] == ["TextContent", "ImageContent"]

    outside = isolated / "cache" / "images" / "link.png"
    secret = isolated / "secret.png"
    secret.write_bytes(_PNG)
    outside.symlink_to(secret)
    for path in (str(outside), str(isolated / "missing.png")):
        result = server_mod._hydrate_delegated_result("browser_exec", json.dumps({
            "_delegated_multimodal": True, "text": "text-only", "image_path": path,
            "mime_type": "image/png", "meta": {},
        }))
        assert [type(item).__name__ for item in result.content] == ["TextContent"]
        assert result.content[0].text == "text-only"

    # A regular file outside the allowed roots is refused.
    outside_root = isolated / "outside.png"
    outside_root.write_bytes(_PNG)
    monkeypatch.setattr(
        server_mod, "_delegated_allowed_image_roots", lambda: (str(isolated / "cache"),),
    )
    outside_result = server_mod._hydrate_delegated_result("browser_exec", json.dumps({
        "_delegated_multimodal": True, "text": "outside", "image_path": str(outside_root),
        "mime_type": "image/png", "meta": {},
    }))
    assert [type(item).__name__ for item in outside_result.content] == ["TextContent"]

    # Oversize file is refused.
    big = isolated / "cache" / "images" / "big.png"
    with open(big, "wb") as handle:
        handle.truncate(server_mod._DELEGATED_IMAGE_MAX_BYTES + 1)
    result = server_mod._hydrate_delegated_result("browser_exec", json.dumps({
        "_delegated_multimodal": True, "text": "big", "image_path": str(big),
        "mime_type": "image/png", "meta": {},
    }))
    assert [type(item).__name__ for item in result.content] == ["TextContent"]


def test_constraint2_cold_subprocess_never_exposes_or_runs_web_tools(isolated):
    env = dict(os.environ)
    env["HERMES_HOME"] = str(isolated)
    env["HERMES_DELEGATED_MCP_SOCKET"] = str(isolated / "missing.sock")
    env["HERMES_DELEGATED_MCP_BOOTSTRAP"] = "x"
    proc = subprocess.Popen(
        [sys.executable, "-m", "agent.transports.hermes_tools_mcp_server"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env,
    )
    assert proc.stdin is not None and proc.stdout is not None
    requests = [
        {
            "jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "pytest", "version": "1.0"}},
        },
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
        {
            "jsonrpc": "2.0", "id": 3, "method": "tools/call",
            "params": {"name": "browser_exec", "arguments": {"code": "print(1)"}},
        },
    ]
    try:
        proc.stdin.write((json.dumps(requests[0]) + "\n").encode("utf-8"))
        proc.stdin.flush()
        import select

        stdout_fd = proc.stdout.fileno()
        buf = bytearray()
        deadline = time.monotonic() + 40.0

        def _read_line() -> bytes:
            while True:
                nl = buf.find(b"\n")
                if nl != -1:
                    line = bytes(buf[: nl + 1])
                    del buf[: nl + 1]
                    return line
                remaining = deadline - time.monotonic()
                assert remaining > 0, "timed out waiting for MCP server"
                ready, _, _ = select.select([stdout_fd], [], [], remaining)
                assert ready, "timed out waiting for MCP server"
                chunk = os.read(stdout_fd, 4096)
                if not chunk:
                    line = bytes(buf)
                    buf.clear()
                    return line
                buf.extend(chunk)

        init = _read_line()
        assert json.loads(init).get("id") == 1
        for request in requests[1:]:
            proc.stdin.write((json.dumps(request) + "\n").encode("utf-8"))
        proc.stdin.flush()
        list_line = _read_line()
        call_line = _read_line()
        proc.stdin.close()
        proc.stdin = None
        rest_out, err_bytes = proc.communicate(timeout=max(1.0, deadline - time.monotonic()))
        out = (init + list_line + call_line + bytes(buf) + rest_out).decode("utf-8")
        err = err_bytes.decode("utf-8", errors="replace")
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)
    assert proc.returncode == 0, f"subprocess failed: {err}"
    messages = [json.loads(line) for line in out.splitlines() if line.strip()]
    list_msg = next(msg for msg in messages if msg.get("id") == 2)
    names = [tool["name"] for tool in list_msg["result"]["tools"]]
    assert names == list(server_mod.EXPOSED_TOOLS)
    for name in WEB_CUA_MCP_TOOLS:
        assert name not in names
    call_msg = next(msg for msg in messages if msg.get("id") == 3)
    text = call_msg["result"]["content"][0]["text"]
    assert json.loads(text) == {"error": "session_tool_unavailable", "tool": "browser_exec"}


def test_constraint4_mcp_registration_gates_and_transform(monkeypatch, isolated):
    monkeypatch.setenv("HERMES_DELEGATED_MCP_SOCKET", "/tmp/unused.sock")
    monkeypatch.setenv("HERMES_DELEGATED_MCP_BOOTSTRAP", "unused")

    class _FakeClient:
        _sock = object()
        inline_secret_capture = False
        remote_nodes_enabled = False
        browser_tools_enabled = False
        browser_cdp_enabled = False
        computer_use_enabled = False
        tool_timeouts: dict[str, float] = {}

    def _names(client) -> set[str]:
        server_mod._BRIDGE_CLIENT = client
        try:
            from mcp.server import MCPServer

            mcp = MCPServer("t")
            server_mod._attach_session_tools(mcp)
            return {tool.name for tool in asyncio.run(mcp.list_tools())}
        finally:
            server_mod._BRIDGE_CLIENT = None

    names = _names(_FakeClient())
    assert WEB_CUA_MCP_TOOLS.isdisjoint(names)

    class _All(_FakeClient):
        browser_tools_enabled = True
        browser_cdp_enabled = True
        computer_use_enabled = True

    names = _names(_All())
    assert WEB_CUA_MCP_TOOLS <= names

    class _OnlyBrowser(_FakeClient):
        browser_tools_enabled = True

    names = _names(_OnlyBrowser())
    assert {"browser_exec", "browser_vault"} <= names
    assert {"browser_cdp", "browser_dialog", "computer_use"}.isdisjoint(names)

    class _OnlyCua(_FakeClient):
        computer_use_enabled = True

    names = _names(_OnlyCua())
    assert "computer_use" in names
    assert {"browser_exec", "browser_vault", "browser_cdp", "browser_dialog"}.isdisjoint(names)

    # transform_result hydrates file-backed multimodal; cancellation propagates.
    image_dir = isolated / "cache" / "images"
    image_dir.mkdir(parents=True)
    image = image_dir / "shot.png"
    image.write_bytes(_PNG)
    compact = json.dumps({
        "_delegated_multimodal": True, "text": "hello image",
        "image_path": str(image), "mime_type": "image/png", "meta": {},
    })
    sent = []

    class _Client(_FakeClient):
        browser_tools_enabled = True

        def tool_call(self, name, arguments, *, timeout, on_started=None, call_state=None):
            if on_started:
                on_started("7")
            return compact

        def cancel_tool_call(self, call_id):
            sent.append(call_id)

    server_mod._BRIDGE_CLIENT = _Client()
    try:
        handler = server_mod._progress_session_handler(
            "browser_exec",
            message="working in the browser",
            timeout_for=lambda c: server_mod._session_tool_client_timeout_s(c, "browser_exec"),
            transform_result=lambda raw: server_mod._hydrate_delegated_result("browser_exec", raw),
        )
        result = asyncio.run(handler(None))
        assert [type(item).__name__ for item in result.content] == ["TextContent", "ImageContent"]
        assert result.content[0].text == "hello image"
    finally:
        server_mod._BRIDGE_CLIENT = None

    assert server_mod._session_tool_client_timeout_s(
        SimpleNamespace(tool_timeouts={"browser_exec": 300.0}), "browser_exec",
    ) == 310.0
    assert server_mod._session_tool_client_timeout_s(
        SimpleNamespace(tool_timeouts={"browser_vault": 42.0}), "browser_vault",
    ) >= 52.0


def test_constraint4_mcp_browser_handlers_are_async_and_cancel(monkeypatch):
    monkeypatch.setenv("HERMES_DELEGATED_MCP_SOCKET", "/tmp/unused.sock")
    monkeypatch.setenv("HERMES_DELEGATED_MCP_BOOTSTRAP", "unused")
    started = threading.Event()
    release = threading.Event()
    cancelled: list[str] = []

    class _Client:
        _sock = object()
        inline_secret_capture = False
        remote_nodes_enabled = False
        browser_tools_enabled = True
        browser_cdp_enabled = True
        computer_use_enabled = True
        tool_timeouts: dict[str, float] = {}

        def tool_call(self, name, arguments, *, timeout, on_started=None, call_state=None):
            if on_started:
                on_started("7")
            started.set()
            release.wait(2)
            return "{}"

        def cancel_tool_call(self, call_id):
            cancelled.append(call_id)
            release.set()

    server_mod._BRIDGE_CLIENT = _Client()
    try:
        from mcp.server import MCPServer

        mcp = MCPServer("t")
        server_mod._attach_session_tools(mcp)
        for name in WEB_CUA_MCP_TOOLS:
            tool = mcp._tool_manager._tools[name]
            assert tool.is_async is True, name
            assert tool.context_kwarg == "ctx", name
        handler = server_mod._progress_session_handler(
            "browser_exec",
            message="working in the browser",
            timeout_for=lambda _c: 310.0,
        )

        async def _run() -> None:
            task = asyncio.create_task(handler(None, code="print(1)"))
            await asyncio.to_thread(started.wait, 2)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

        asyncio.run(_run())
        assert cancelled == ["7"]
    finally:
        release.set()
        server_mod._BRIDGE_CLIENT = None


# ---------------------------------------------------------------------------
# UDS test helpers
# ---------------------------------------------------------------------------


@contextlib.contextmanager
def _bridge(monkeypatch):
    for key in (
        "HERMES_DELEGATED_MCP_SOCKET", "HERMES_DELEGATED_MCP_BOOTSTRAP",
        "HERMES_DELEGATED_MCP_LEASE", "HERMES_TOOLS_TOKEN", "HERMES_KANBAN_TASK",
    ):
        monkeypatch.delenv(key, raising=False)
    try:
        yield uds
    finally:
        for _ in range(8):
            try:
                uds.release_listener()
            except Exception:
                break
        uds._BOUND_NAME = None
        if isinstance(getattr(uds, "_children", None), list):
            uds._children.clear()
        client = getattr(uds, "_stdio_client_for_tests", None)
        close = getattr(client, "close", None)
        if callable(close):
            close()
        server_mod._BRIDGE_CLIENT = None


def _connect(uds_mod, timeout: float = 2.0) -> socket.socket:
    path = str(uds_mod.bridge_path())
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


class _Raw:
    def __init__(self, bridge_mod, agent: _Agent) -> None:
        if agent._delegated_mcp_lease is None:
            lease = issue_lease(agent, turn_id="turn-1", host_id="stdio")
            agent._delegated_mcp_lease = lease
            agent._current_turn_id = lease.turn_id
        secret = bridge_mod.register_child(agent)
        assert bridge_mod.acquire_listener() is True
        self.sock = _connect(bridge_mod)
        self.buf = bytearray()
        self.send({"type": "hello", "bootstrap": secret, "pid": os.getpid()})
        hello = self.read()
        assert isinstance(hello, dict) and hello.get("type") == "hello_ok", hello
        self.hello = hello

    def send(self, payload: dict) -> None:
        self.sock.sendall(json.dumps(payload).encode("utf-8") + b"\n")

    def send_tool_call(self, call_id: str, name: str, arguments: dict, lease_token: str) -> None:
        self.send({
            "type": "tool_call", "id": call_id, "name": name,
            "arguments": arguments, "lease": lease_token,
        })

    def _read_frame(self, timeout: float = 2.0):
        self.sock.settimeout(timeout)
        while b"\n" not in self.buf:
            try:
                chunk = self.sock.recv(65536)
            except (TimeoutError, OSError):
                return None
            if not chunk:
                return None
            self.buf.extend(chunk)
        line, _, rest = bytes(self.buf).partition(b"\n")
        self.buf = bytearray(rest)
        if not line:
            return self._read_frame(timeout)
        return json.loads(line.decode("utf-8"))

    def read(self, timeout: float = 2.0):
        return self._read_frame(timeout)

    def read_until(self, call_id: str, timeout: float = 5.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            frame = self._read_frame(timeout=max(0.05, deadline - time.monotonic()))
            if frame is None:
                break
            if frame.get("id") == call_id and frame.get("type") in ("tool_result", "error"):
                return frame
            if frame.get("type") in ("lease_set", "lease_clear"):
                continue
        raise AssertionError(f"no result for call {call_id}")

    def close(self) -> None:
        try:
            self.sock.close()
        except OSError:
            pass
