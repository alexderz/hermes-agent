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
    dialog: bool | None = None,
) -> None:
    monkeypatch.setattr(tools, "is_browser_tools_enabled", lambda **_kw: browser)
    monkeypatch.setattr(tools, "is_computer_use_enabled", lambda **_kw: cua)
    monkeypatch.setattr("tools.browser_use_cli.browser_exec_available", lambda: available)
    monkeypatch.setattr("tools.browser_vault_tool._check_vault_available", lambda: available)
    monkeypatch.setattr("tools.browser_cdp_tool._browser_cdp_check", lambda: cdp and available)
    dialog_ok = cdp if dialog is None else dialog
    monkeypatch.setattr("tools.browser_dialog_tool._browser_dialog_check", lambda: dialog_ok and available)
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


def test_constraint5_screenshot_masks_and_restores_inline_style(tmp_path, monkeypatch):
    from tools import browser_use_shot as shot_mod

    calls: list[tuple[str, dict]] = []

    def _cdp(method, **params):
        calls.append((method, params))
        if method == "Runtime.evaluate":
            return {"result": {"value": 1}}
        if method == "Page.captureScreenshot":
            return {"data": base64.b64encode(_PNG).decode("ascii")}
        raise AssertionError(method)

    monkeypatch.setattr(shot_mod, "_vault_mask_key", lambda: "key-1")
    mask_expr = shot_mod._mask_vault_filled_js("key-1")
    restore_expr = shot_mod._restore_vault_filled_js("key-1")
    shot = shot_mod.make_capture_screenshot(_cdp, lambda: {"targetId": "t"})
    path = shot(str(tmp_path / "shot.png"))
    assert Path(path).read_bytes() == _PNG
    assert [c[0] for c in calls] == ["Runtime.evaluate", "Page.captureScreenshot", "Runtime.evaluate"]
    assert calls[0][1]["expression"] == mask_expr
    assert calls[2][1]["expression"] == restore_expr
    assert '[data-hermes-vault-filled="1"]' in mask_expr
    assert "const key = 'key-1'" in mask_expr
    assert "window.__hermesVaultMasked[key] = saved" in mask_expr
    assert "delete map[key]" in restore_expr
    assert "removeAttribute('style')" in restore_expr
    assert "setAttribute('style', pair[1])" in restore_expr
    assert "shadowRoot" in mask_expr

    calls.clear()

    def _failing_cdp(method, **params):
        calls.append((method, params))
        if method == "Runtime.evaluate":
            return {"result": {"value": 1}}
        raise RuntimeError("capture failed")

    shot = shot_mod.make_capture_screenshot(_failing_cdp, lambda: {"targetId": "t"})
    with pytest.raises(RuntimeError):
        shot(str(tmp_path / "failed.png"))
    assert [c[0] for c in calls] == ["Runtime.evaluate", "Page.captureScreenshot", "Runtime.evaluate"]
    assert calls[0][1]["expression"] == mask_expr
    assert calls[2][1]["expression"] == restore_expr


def test_constraint5_concurrent_screenshot_masks_use_distinct_keys(tmp_path, monkeypatch):
    from tools import browser_use_shot as shot_mod

    keys = iter(["key-a", "key-b"])
    monkeypatch.setattr(shot_mod, "_vault_mask_key", lambda: next(keys))
    calls: list[tuple[str, dict]] = []

    def _cdp(method, **params):
        calls.append((method, params))
        if method == "Runtime.evaluate":
            return {"result": {"value": 1}}
        return {"data": base64.b64encode(_PNG).decode("ascii")}

    shot = shot_mod.make_capture_screenshot(_cdp, lambda: {"targetId": "t"})
    shot(str(tmp_path / "one.png"))
    shot(str(tmp_path / "two.png"))
    evaluates = [params["expression"] for method, params in calls if method == "Runtime.evaluate"]
    assert len(evaluates) == 4
    assert "const key = 'key-a'" in evaluates[0]
    assert "const key = 'key-a'" in evaluates[1]
    assert "const key = 'key-b'" in evaluates[2]
    assert "const key = 'key-b'" in evaluates[3]
    assert "window.__hermesVaultMaskedStyles" not in "".join(evaluates)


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
# Round 1 review remediation regressions
# ---------------------------------------------------------------------------


def _vault_meta(*, kind="login", label=None, origin="https://example.com"):
    from agent.vault_store import VaultItemMeta

    return VaultItemMeta(
        id="op:item",
        kind=kind,
        label=label or ("Card" if kind == "payment" else "Example"),
        origin=origin,
        created_at="2026-01-01T00:00:00Z",
        identifier_type="username",
        identifier="user@example.com",
        allowed_origins=(origin,),
    )


def _vault_backend(*, kind="login", locked=False, origin="https://example.com"):
    class _Backend:
        name = "onepassword"
        display_name = "1Password"
        needs_unlock = locked

        def is_unlocked(self):
            return not self.needs_unlock

        def get_meta(self, handle):
            return _vault_meta(kind=kind, origin=origin)

        def fill_context(self):
            return contextlib.nullcontext()

        def resolve_password(self, handle):
            return "pw"

        def resolve_secret(self, handle):
            return {"password": "pw"}

    return _Backend()


def test_fix1_non_operator_fill_on_locked_backend_refused_without_unlock(monkeypatch):
    _enable_web(monkeypatch)
    unlock_calls: list[str] = []
    monkeypatch.setattr(
        "tools.browser_vault_tool.browser_vault_unlock",
        lambda name: unlock_calls.append(name) or json.dumps({"success": True}),
    )
    handler_calls: list[dict] = []
    monkeypatch.setattr(
        "tools.browser_vault_tool._handle_vault",
        lambda args, **kw: handler_calls.append({"args": dict(args), **kw}) or json.dumps({"success": True}),
    )
    monkeypatch.setattr("agent.vault_backends.backend_for_handle", lambda _h: _vault_backend(locked=True))
    sub_agent = _Agent("sess-sub", delegate_depth=1)
    _agent, sub_lease = _lease(sub_agent)
    body = _body(invoke_session_tool(
        "browser_vault", {"action": "fill", "handle": "op:item"}, sub_lease,
    ))
    assert body["error"] == "caller_forbidden"
    assert body["tool"] == "browser_vault"
    assert unlock_calls == []
    assert handler_calls == []


def test_fix1_browser_vault_fill_itself_refuses_unlock_and_payment(monkeypatch):
    from tools import browser_vault_tool

    unlock_calls: list[str] = []
    confirm_calls: list[tuple] = []
    monkeypatch.setattr(
        browser_vault_tool, "browser_vault_unlock",
        lambda name: unlock_calls.append(name) or json.dumps({"success": True}),
    )
    monkeypatch.setattr(
        browser_vault_tool, "_confirm_payment_fill",
        lambda *a, **k: confirm_calls.append((a, k)) or True,
    )
    monkeypatch.setattr(browser_vault_tool, "_fenced_page_op", lambda _tid, fn: fn())

    # Locked backend: fill itself refuses before calling the unlock prompt.
    backend = _vault_backend(kind="payment", locked=True)
    monkeypatch.setattr("agent.vault_backends.backend_for_handle", lambda _h: backend)
    locked = json.loads(browser_vault_tool.browser_vault_fill(
        "op:item", task_id="t", allow_unlock=False, allow_payment=False,
    ))
    assert locked["error_type"] == "caller_forbidden"
    assert unlock_calls == []
    assert confirm_calls == []

    # Concurrent unlock between the outer pre-check and fill: the backend is now
    # unlocked and shows a payment card, but fill still refuses without confirmation.
    unlocked_backend = _vault_backend(kind="payment", locked=False)
    monkeypatch.setattr("agent.vault_backends.backend_for_handle", lambda _h: unlocked_backend)
    payment = json.loads(browser_vault_tool.browser_vault_fill(
        "op:item", task_id="t", allow_unlock=False, allow_payment=False,
    ))
    assert payment["error_type"] == "caller_forbidden"
    assert confirm_calls == []

    # And through the delegated handler: a pre-check that saw login metadata must
    # still fail closed inside browser_vault_fill when the backend now reports payment.
    _enable_web(monkeypatch)
    monkeypatch.setattr(tools, "_delegated_vault_meta", lambda _h: ("ok", _vault_meta(kind="login")))
    sub_agent = _Agent("sess-sub", delegate_depth=1)
    _agent, sub_lease = _lease(sub_agent)
    body = _body(invoke_session_tool(
        "browser_vault", {"action": "fill", "handle": "op:item"}, sub_lease,
    ))
    assert body["error_type"] == "caller_forbidden"
    assert confirm_calls == []


def test_fix1_non_operator_fill_refuses_unconfirmable_handle_kind(monkeypatch):
    _enable_web(monkeypatch)
    handler_calls: list[dict] = []
    monkeypatch.setattr(
        "tools.browser_vault_tool._handle_vault",
        lambda args, **kw: handler_calls.append({"args": dict(args), **kw}) or json.dumps({"success": True}),
    )
    sub_agent = _Agent("sess-sub", delegate_depth=1)
    _agent, sub_lease = _lease(sub_agent)

    # Handle unknown on every unlocked backend.
    monkeypatch.setattr("agent.vault_backends.backend_for_handle", lambda _h: None)
    missing = _body(invoke_session_tool(
        "browser_vault", {"action": "fill", "handle": "op:missing"}, sub_lease,
    ))
    assert missing["error"] == "caller_forbidden"
    assert handler_calls == []

    # Metadata whose kind is not an allowed non-payment kind.
    odd = SimpleNamespace(get_meta=lambda _h: SimpleNamespace(kind="note"))
    monkeypatch.setattr("agent.vault_backends.backend_for_handle", lambda _h: odd)
    unknown_kind = _body(invoke_session_tool(
        "browser_vault", {"action": "fill", "handle": "op:odd"}, sub_lease,
    ))
    assert unknown_kind["error"] == "caller_forbidden"
    assert handler_calls == []

    # A confirmed address item is allowed through for a non-operator.
    address = SimpleNamespace(get_meta=lambda _h: SimpleNamespace(kind="address"))
    monkeypatch.setattr("agent.vault_backends.backend_for_handle", lambda _h: address)
    allowed = _body(invoke_session_tool(
        "browser_vault", {"action": "fill", "handle": "op:addr"}, sub_lease,
    ))
    assert allowed["success"] is True
    assert handler_calls[-1]["allow_unlock"] is False
    assert handler_calls[-1]["allow_payment"] is False


def test_fix1_operator_payment_fill_still_confirms_interactive_card(monkeypatch):
    from tools import browser_vault_tool

    _enable_web(monkeypatch)
    backend = _vault_backend(kind="payment", locked=False)
    monkeypatch.setattr("agent.vault_backends.backend_for_handle", lambda _h: backend)
    monkeypatch.setattr(browser_vault_tool, "_fenced_page_op", lambda _tid, fn: fn())
    monkeypatch.setattr(
        browser_vault_tool, "_bound_page_origin",
        lambda *_a, **_k: SimpleNamespace(origin="https://example.com"),
    )
    monkeypatch.setattr(browser_vault_tool, "_pinned_page_session", lambda *_a, **_k: contextlib.nullcontext(None))
    monkeypatch.setattr(browser_vault_tool, "_stamps_removed", lambda *_a, **_k: contextlib.nullcontext())
    confirms: list[tuple] = []
    monkeypatch.setattr(
        browser_vault_tool, "_confirm_payment_fill",
        lambda label, origin: confirms.append((label, origin)) or True,
    )
    monkeypatch.setattr(
        browser_vault_tool, "_fill_bound_page",
        lambda *_a, **_k: json.dumps({"success": True, "filled_fields": 2}),
    )
    _agent, lease = _lease()
    body = _body(invoke_session_tool(
        "browser_vault", {"action": "fill", "handle": "op:item"}, lease,
    ))
    assert body["success"] is True
    assert confirms == [("Card", "https://example.com")]


def test_fix2_run_clears_stale_callbacks_for_partial_thread_callbacks():
    from agent.vault_backends import unlock
    from tools import terminal_tool

    stale_save = lambda origin, host: {"identifier": "u", "password": "p"}
    stale_approval = lambda *a, **k: True
    fresh_agent = _Agent("sess-partial")
    fresh_agent._current_turn_id = "turn-1"
    lease = contextvars.copy_context().run(
        lambda: issue_lease(fresh_agent, turn_id="turn-1", host_id="stdio"),
    )
    fresh_agent._delegated_mcp_lease = lease
    # A partial non-empty callback tuple (only the session id, no unlock/approval).
    lease.thread_callbacks = ((unlock.set_current_session_id, "sess-2"),)
    seen: dict[str, object] = {}

    def _stale_worker() -> None:
        unlock.set_save_login_prompt_callback(stale_save)
        terminal_tool.set_approval_callback(stale_approval)
        try:
            def _during():
                return (
                    unlock.get_current_session_id(),
                    unlock.get_save_login_prompt_callback(),
                    terminal_tool._get_approval_callback(),
                )

            seen["during"] = tools._run(lease, _during)
            seen["after"] = (
                unlock.get_save_login_prompt_callback(),
                terminal_tool._get_approval_callback(),
            )
        finally:
            unlock.set_save_login_prompt_callback(None)
            terminal_tool.set_approval_callback(None)

    thread = threading.Thread(target=_stale_worker)
    thread.start()
    thread.join(5)
    assert seen["during"] == ("sess-2", None, None)
    assert seen["after"] == (stale_save, stale_approval)


def test_fix3_per_tool_availability_and_selection(monkeypatch):
    _enable_web(monkeypatch)
    default_agent = _Agent("sess-all")
    assert tools.available_browser_tools_for_agent(default_agent) == (
        "browser_exec", "browser_vault", "browser_cdp", "browser_dialog",
    )

    # Disabled browser-use toolset hides only browser_exec.
    no_exec_agent = _Agent("sess-nobuse", disabled_toolsets=["browser-use"])
    assert tools.available_browser_tools_for_agent(no_exec_agent) == (
        "browser_vault", "browser_cdp", "browser_dialog",
    )

    # Unavailable browser_exec (while vault is available) hides exec.
    monkeypatch.setattr("tools.browser_use_cli.browser_exec_available", lambda: False)
    assert tools.available_browser_tools_for_agent(default_agent) == (
        "browser_vault", "browser_cdp", "browser_dialog",
    )

    # Unavailable vault hides vault.
    _enable_web(monkeypatch)
    monkeypatch.setattr("tools.browser_vault_tool._check_vault_available", lambda: False)
    assert tools.available_browser_tools_for_agent(default_agent) == (
        "browser_exec", "browser_cdp", "browser_dialog",
    )

    # Unavailable browser_dialog hides only dialog.
    _enable_web(monkeypatch, dialog=False)
    assert tools.available_browser_tools_for_agent(default_agent) == (
        "browser_exec", "browser_vault", "browser_cdp",
    )


def test_fix3_disabled_or_unavailable_tool_refused_at_invoke(monkeypatch):
    calls: list[str] = []
    ok_json = json.dumps({"success": True})
    monkeypatch.setattr("tools.browser_use_cli._handle_browser_exec", lambda *a, **k: calls.append("exec") or ok_json)
    monkeypatch.setattr("tools.browser_vault_tool._handle_vault", lambda *a, **k: calls.append("vault") or ok_json)
    monkeypatch.setattr("tools.browser_cdp_tool.browser_cdp", lambda *a, **k: calls.append("cdp") or ok_json)
    monkeypatch.setattr("tools.browser_dialog_tool.browser_dialog", lambda *a, **k: calls.append("dialog") or ok_json)
    monkeypatch.setattr("tools.computer_use.tool.handle_computer_use", lambda *a, **k: calls.append("cua") or ok_json)
    args_by_name = {
        "browser_exec": {"code": "print(1)"},
        "browser_vault": {"action": "list"},
        "browser_cdp": {"method": "Target.getTargets"},
        "browser_dialog": {"action": "accept"},
        "computer_use": {"action": "list_windows"},
    }
    _enable_web(monkeypatch)
    monkeypatch.setattr("tools.browser_use_cli.browser_exec_available", lambda: False)
    monkeypatch.setattr("tools.browser_vault_tool._check_vault_available", lambda: False)
    monkeypatch.setattr("tools.browser_dialog_tool._browser_dialog_check", lambda: False)
    monkeypatch.setattr("tools.computer_use.tool.check_computer_use_requirements", lambda: False)
    _agent, lease = _lease()
    for name in ("browser_exec", "browser_vault", "browser_dialog", "computer_use"):
        assert _body(invoke_session_tool(name, args_by_name[name], lease))["error"] == "caller_forbidden", name
    # browser_cdp remains available and reachable on its own.
    assert _body(invoke_session_tool("browser_cdp", args_by_name["browser_cdp"], lease))["success"] is True
    assert calls == ["cdp"]

    calls.clear()
    _enable_web(monkeypatch)
    disabled_agent = _Agent("sess-nobuse", disabled_toolsets=["browser-use"])
    _agent, disabled_lease = _lease(disabled_agent)
    assert _body(invoke_session_tool("browser_exec", args_by_name["browser_exec"], disabled_lease))["error"] == "caller_forbidden"
    assert _body(invoke_session_tool("browser_vault", args_by_name["browser_vault"], disabled_lease))["success"] is True
    assert calls == ["vault"]

    calls.clear()
    _enable_web(monkeypatch, dialog=False)
    _agent, lease2 = _lease()
    assert _body(invoke_session_tool("browser_dialog", args_by_name["browser_dialog"], lease2))["error"] == "caller_forbidden"
    assert calls == []


@_LINUX_ONLY
def test_fix3_uds_hello_per_tool_list_and_unknown_availability(monkeypatch):
    _enable_web(monkeypatch)
    agent = _Agent("sess-nobuse", disabled_toolsets=["browser-use"])
    monkeypatch.setattr("tools.browser_use_cli._handle_browser_exec", lambda *a, **k: "{}")
    monkeypatch.setattr("tools.browser_vault_tool._handle_vault", lambda *a, **k: json.dumps({"success": True}))
    with _bridge(monkeypatch) as bridge:
        raw = _Raw(bridge, agent)
        try:
            tools_list = raw.hello["browser_tools"]
            assert "browser_exec" not in tools_list
            assert "browser_vault" in tools_list
            assert raw.hello["browser_tools_enabled"] is True
            assert raw.hello["browser_cdp_enabled"] is True
            raw.send_tool_call("1", "browser_exec", {"code": "print(1)"}, raw.hello["lease"])
            refused = json.loads(raw.read_until("1")["text"])
            assert refused["error"] == "caller_forbidden"
            raw.send_tool_call("2", "browser_vault", {"action": "list"}, raw.hello["lease"])
            ok = json.loads(raw.read_until("2")["text"])
            assert ok["success"] is True
        finally:
            raw.close()

    # Unavailable backend is absent from the advertised list as well.
    _enable_web(monkeypatch)
    monkeypatch.setattr("tools.browser_use_cli.browser_exec_available", lambda: False)
    monkeypatch.setattr("tools.computer_use.tool.check_computer_use_requirements", lambda: False)
    agent2 = _Agent("sess-unavail")
    with _bridge(monkeypatch) as bridge:
        raw = _Raw(bridge, agent2)
        try:
            assert "browser_exec" not in raw.hello["browser_tools"]
            assert "browser_vault" in raw.hello["browser_tools"]
            assert raw.hello["computer_use_enabled"] is False
        finally:
            raw.close()


def test_fix3_mcp_registration_obeys_exact_browser_tools_list(monkeypatch):
    monkeypatch.setenv("HERMES_DELEGATED_MCP_SOCKET", "/tmp/unused.sock")
    monkeypatch.setenv("HERMES_DELEGATED_MCP_BOOTSTRAP", "unused")

    class _FakeClient:
        _sock = object()
        inline_secret_capture = False
        remote_nodes_enabled = False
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

    class _Exact(_FakeClient):
        browser_tools = ("browser_vault", "browser_dialog")

    names = _names(_Exact())
    assert {"browser_vault", "browser_dialog"} <= names
    assert {"browser_exec", "browser_cdp", "computer_use"}.isdisjoint(names)

    class _EmptyOverridesBool(_FakeClient):
        browser_tools = ()
        browser_tools_enabled = True
        browser_cdp_enabled = True
        computer_use_enabled = True

    names = _names(_EmptyOverridesBool())
    assert BROWSER_MCP_TOOLS.isdisjoint(names)
    assert "computer_use" in names


class _TurnContextAgent:
    """Minimal stand-in for build_turn_context plus delegated-runtime fields."""

    session_id = "sess-turn"
    model = "test/model"
    provider = "openrouter"
    base_url = "https://openrouter.ai/api/v1"
    api_key = "sk-x"
    api_mode = "chat_completions"
    platform = "discord"
    quiet_mode = True
    max_iterations = 90
    tools: list = []
    valid_tool_names: set = set()
    _skip_mcp_refresh = True
    compression_enabled = False
    context_compressor = SimpleNamespace(protect_first_n=2, protect_last_n=2)
    _cached_system_prompt = "SYSTEM"
    _memory_store = None
    _memory_manager = None
    _memory_nudge_interval = 0
    _turns_since_memory = 0
    _user_turn_count = 0
    _todo_store = SimpleNamespace(has_items=lambda: True)
    _tool_guardrails = SimpleNamespace(reset_for_turn=lambda: None)
    _compression_warning = None
    _interrupt_requested = False
    _memory_write_origin = "assistant_tool"
    _stream_context_scrubber = None
    _stream_think_scrubber = None

    def __init__(self):
        self._current_turn_id = None
        self._delegated_mcp_lease = None
        self._delegate_depth = 0
        self._persist_disabled = True
        self._oneshot_session = None
        self._pending_delegate_completions = None
        self._gateway_turn_context_notes = ""

    def _ensure_db_session(self):
        pass

    def _restore_primary_runtime(self):
        pass

    def _cleanup_dead_connections(self):
        return False

    def _emit_status(self, _msg):
        pass

    def _replay_compression_warning(self):
        pass

    def _hydrate_todo_store(self, *_a, **_k):
        pass

    def _safe_print(self, *_a, **_k):
        pass

    def _persist_session(self, messages, _history=None):
        pass


def _build_turn_context_for_pipeline(monkeypatch, agent, user_message):
    from agent.turn_context import build_turn_context

    monkeypatch.setattr("agent.auxiliary_client.set_runtime_main", lambda *a, **k: None)
    monkeypatch.setattr("hermes_cli.plugins.invoke_hook", lambda *a, **k: [])
    return build_turn_context(
        agent=agent,
        user_message=user_message,
        system_message=None,
        conversation_history=None,
        task_id=None,
        stream_callback=None,
        persist_user_message=None,
        restore_or_build_system_prompt=lambda *a, **k: None,
        install_safe_stdio=lambda: None,
        sanitize_surrogates=lambda s: s,
        summarize_user_message_for_log=lambda s: str(s),
        set_session_context=lambda _sid: None,
        set_current_write_origin=lambda _o: None,
        ra=lambda: SimpleNamespace(_set_interrupt=lambda *a, **k: None),
    )


def _delegated_state_from_context(ctx):
    from dataclasses import fields

    from agent.conversation_loop import _CTX_FIELDS, _LoopState

    return _LoopState(
        system_message=None,
        max_compression_attempts=3,
        **{f.name: getattr(ctx, f.name.lstrip("_")) for f in fields(_LoopState) if f.name in _CTX_FIELDS},
    )


def _delegated_spec(captured):
    return SimpleNamespace(
        lease_host_id=None,
        activate_fallback=None,
        api_mode="test",
        run_turn=lambda _agent, **kw: captured.update(kw) or {
            "final_response": "ok", "messages": [], "api_calls": 1,
        },
    )


def test_fix4_build_turn_context_gateway_note_reaches_delegated_runtime_string(monkeypatch):
    from agent.conversation_loop import _delegated_runtime_turn

    note = "Bot Screen: this profile's own headless desktop is RUNNING."
    agent = _TurnContextAgent()
    agent._gateway_turn_context_notes = note
    ctx = _build_turn_context_for_pipeline(monkeypatch, agent, "do the thing")
    assert ctx.gateway_turn_context_notes == note
    assert agent._gateway_turn_context_notes == ""
    state = _delegated_state_from_context(ctx)
    assert state._gateway_turn_context_notes == note
    captured: dict[str, object] = {}
    _delegated_runtime_turn(agent, state, _delegated_spec(captured))
    assert note in captured["user_message"]
    assert captured["user_message"].startswith("do the thing")


def test_fix4_build_turn_context_gateway_note_reaches_delegated_runtime_multimodal(monkeypatch):
    from agent.conversation_loop import _delegated_runtime_turn

    note = "Bot Screen: this profile's own headless desktop is RUNNING."
    agent = _TurnContextAgent()
    agent._gateway_turn_context_notes = note
    content = [
        {"type": "text", "text": "look at this"},
        {"type": "image_url", "image_url": {"url": "https://x/img.png"}},
    ]
    ctx = _build_turn_context_for_pipeline(monkeypatch, agent, content)
    assert ctx.gateway_turn_context_notes == note
    assert agent._gateway_turn_context_notes == ""
    state = _delegated_state_from_context(ctx)
    captured: dict[str, object] = {}
    _delegated_runtime_turn(agent, state, _delegated_spec(captured))
    passed = captured["user_message"]
    assert isinstance(passed, list)
    texts = [part.get("text", "") for part in passed if isinstance(part, dict) and part.get("type") == "text"]
    assert any("look at this" in t for t in texts)
    assert any(note in t for t in texts)
    assert any(isinstance(part, dict) and part.get("type") == "image_url" for part in passed)


def test_fix4_delegated_runtime_multimodal_append_does_not_mutate_list():
    from agent.conversation_loop import _delegated_runtime_turn

    note = "late gateway note"
    agent = _TurnContextAgent()
    content = [
        {"type": "text", "text": "look"},
        {"type": "image_url", "image_url": {"url": "https://x/img.png"}},
    ]
    state = SimpleNamespace(
        user_message=content,
        original_user_message=content,
        messages=[],
        effective_task_id="t",
        _should_review_memory=False,
        turn_id="turn-1",
        _spoken_reply_note=None,
        _gateway_turn_context_notes=note,
        _delegated_user_context="",
    )
    captured: dict[str, object] = {}
    _delegated_runtime_turn(agent, state, _delegated_spec(captured))
    assert content == [
        {"type": "text", "text": "look"},
        {"type": "image_url", "image_url": {"url": "https://x/img.png"}},
    ]
    passed = captured["user_message"]
    assert isinstance(passed, list) and passed is not content
    assert passed[-1] == {"type": "text", "text": note}


def test_fix5_png_screenshot_path_with_jpeg_data_uri_keeps_png_mime(monkeypatch, isolated):
    _enable_web(monkeypatch)
    image_dir = isolated / "cache" / "images"
    image_dir.mkdir(parents=True)
    png_path = image_dir / "shot.png"
    png_path.write_bytes(_PNG)
    jpeg_uri = "data:image/jpeg;base64," + base64.b64encode(b"\xff\xd8\xff" + b"j" * 64).decode("ascii")
    monkeypatch.setattr(
        "tools.browser_use_cli._handle_browser_exec",
        lambda args, **kw: {
            "_multimodal": True,
            "text_summary": "native shot",
            "content": [
                {"type": "text", "text": "attached"},
                {"type": "image_url", "image_url": {"url": jpeg_uri}},
            ],
            "meta": {"screenshot_path": str(png_path)},
        },
    )
    _agent, lease = _lease()
    raw = invoke_session_tool("browser_exec", {"code": "print(1)"}, lease)
    parsed = _body(raw)
    assert parsed["image_path"] == str(png_path)
    assert parsed["mime_type"] == "image/png"
    hydrated = server_mod._hydrate_delegated_result("browser_exec", raw)
    assert hydrated.content[1].mime_type == "image/png"
    assert base64.b64decode(hydrated.content[1].data) == _PNG


def test_fix5_ineligible_screenshot_path_persists_uri_and_prunes(monkeypatch, isolated):
    from agent.transports.delegated_image_store import persist_delegated_image

    _enable_web(monkeypatch)
    monkeypatch.setattr(tools, "allowed_image_roots", lambda: (str(isolated / "cache"),))
    outside = isolated / "outside.png"
    outside.write_bytes(_PNG)
    jpeg_bytes = b"\xff\xd8\xff" + b"j" * 64
    jpeg_uri = "data:image/jpeg;base64," + base64.b64encode(jpeg_bytes).decode("ascii")
    monkeypatch.setattr(
        "tools.browser_use_cli._handle_browser_exec",
        lambda args, **kw: {
            "_multimodal": True,
            "text_summary": "resized shot",
            "content": [
                {"type": "text", "text": "attached"},
                {"type": "image_url", "image_url": {"url": jpeg_uri}},
            ],
            "meta": {"screenshot_path": str(outside)},
        },
    )
    _agent, lease = _lease()
    raw = invoke_session_tool("browser_exec", {"code": "print(1)"}, lease)
    parsed = _body(raw)
    persisted = parsed["image_path"]
    assert persisted and persisted != str(outside)
    assert Path(persisted).parent == isolated / "cache" / "images"
    assert Path(persisted).name.startswith("delegated_")
    assert Path(persisted).suffix == ".jpg"
    assert stat.S_IMODE(os.stat(persisted).st_mode) == 0o600
    assert parsed["mime_type"] == "image/jpeg"
    hydrated = server_mod._hydrate_delegated_result("browser_exec", raw)
    assert hydrated.content[1].mime_type == "image/jpeg"
    assert base64.b64decode(hydrated.content[1].data) == jpeg_bytes

    # Oversize screenshot_path also falls back to persisting the URI bytes.
    big = isolated / "cache" / "images" / "big.png"
    with open(big, "wb") as handle:
        handle.truncate(server_mod._DELEGATED_IMAGE_MAX_BYTES + 1)
    monkeypatch.setattr(
        "tools.browser_use_cli._handle_browser_exec",
        lambda args, **kw: {
            "_multimodal": True,
            "text_summary": "oversize",
            "content": [{"type": "image_url", "image_url": {"url": jpeg_uri}}],
            "meta": {"screenshot_path": str(big)},
        },
    )
    parsed_big = _body(invoke_session_tool("browser_exec", {"code": "print(1)"}, lease))
    assert parsed_big["image_path"] != str(big)
    assert parsed_big["image_path"].endswith(".jpg")

    # Purging: old delegated_* files are capped while unrelated cache files stay.
    cache_dir = isolated / "cache" / "images"
    unrelated = cache_dir / "computer_use_keep.png"
    unrelated.write_bytes(_PNG)
    for i in range(60):
        path = cache_dir / f"delegated_old_{i:02d}.png"
        path.write_bytes(_PNG)
        os.utime(path, (1_700_000_000 - i, 1_700_000_000 - i))
    newest = persist_delegated_image(_PNG, "image/png")
    assert newest is not None
    remaining = sorted(p.name for p in cache_dir.iterdir() if p.name.startswith("delegated_"))
    assert len(remaining) <= 50
    assert Path(newest).name in remaining
    assert "delegated_old_59.png" not in remaining
    assert unrelated.exists()


def test_fix5_hydration_sniffs_actual_bytes_over_declared_mime(isolated):
    image_dir = isolated / "cache" / "images"
    image_dir.mkdir(parents=True)
    png_path = image_dir / "mislabelled.jpg"
    png_path.write_bytes(_PNG)
    raw = json.dumps({
        "_delegated_multimodal": True,
        "text": "image",
        "image_path": str(png_path),
        "mime_type": "image/jpeg",
        "meta": {},
    })
    hydrated = server_mod._hydrate_delegated_result("browser_exec", raw)
    assert hydrated.content[1].mime_type == "image/png"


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
