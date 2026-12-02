"""Stdio MCP registration: 19 stateless tools, session tools only with the bridge."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time

import pytest

from agent.transports.delegated_mcp_tools import SESSION_TOOL_NAMES
from agent.transports.hermes_tools_mcp_server import EXPOSED_TOOLS


def _names(server) -> list[str]:
    tools = asyncio.run(server.list_tools())
    return [tool.name for tool in tools]


def _text(result) -> str:
    return result.content[0].text


def test_no_listener_lists_19_only(monkeypatch):
    monkeypatch.delenv("HERMES_DELEGATED_MCP_SOCKET", raising=False)
    monkeypatch.delenv("HERMES_DELEGATED_MCP_BOOTSTRAP", raising=False)
    from agent.transports.hermes_tools_mcp_server import _build_server

    server = _build_server()
    names = _names(server)
    assert names == list(EXPOSED_TOOLS)
    assert not (set(names) & set(SESSION_TOOL_NAMES))
    text = server.instructions or ""
    assert "memory" not in text
    assert "delegat" not in text
    for name in SESSION_TOOL_NAMES:
        assert name not in text


def test_signature_helper_not_on_register_path(monkeypatch):
    import agent.transports.hermes_tools_mcp_server as server_mod
    from agent.transports.mcp_schema import register_passthrough_tool

    def _boom(*args, **kwargs):
        raise AssertionError("_signature_from_schema called on the register path")

    monkeypatch.setattr(server_mod, "_signature_from_schema", _boom)
    seen = []

    def _spy(server, *, name, description, parameters, handler):
        seen.append(name)
        return register_passthrough_tool(
            server,
            name=name,
            description=description,
            parameters=parameters,
            handler=handler,
        )

    monkeypatch.setattr(
        "agent.transports.mcp_schema.register_passthrough_tool", _spy
    )
    server = server_mod._build_server()
    names = _names(server)
    assert "web_search" in names
    assert "web_search" in seen


def test_stateless_call_does_not_wait_for_socket(monkeypatch, tmp_path):
    import agent.transports.hermes_tools_mcp_server as server_mod

    monkeypatch.setenv("HERMES_DELEGATED_MCP_SOCKET", str(tmp_path / "missing.sock"))
    monkeypatch.setenv("HERMES_DELEGATED_MCP_BOOTSTRAP", "b" * 43)
    connects = []

    def _connect(self, timeout):
        connects.append(timeout)
        return False

    import agent.transports.delegated_mcp_uds as uds

    monkeypatch.setattr(uds.StdioBridgeClient, "connect", _connect)

    def _handle(name, args):
        return "search-ok"

    monkeypatch.setattr("model_tools.handle_function_call", _handle)
    server = server_mod._build_server()
    started = time.monotonic()
    result = asyncio.run(server.call_tool("web_search", {"query": "hermes"}))
    elapsed = time.monotonic() - started
    assert elapsed < 1.0
    assert connects == []
    assert _text(result) == "search-ok"


def test_session_name_unavailable(monkeypatch):
    monkeypatch.delenv("HERMES_DELEGATED_MCP_SOCKET", raising=False)
    monkeypatch.delenv("HERMES_DELEGATED_MCP_BOOTSTRAP", raising=False)
    from agent.transports.hermes_tools_mcp_server import _build_server

    server = _build_server()
    result = asyncio.run(server.call_tool("todo_list", {}))
    assert json.loads(_text(result)) == {
        "error": "session_tool_unavailable",
        "tool": "todo_list",
    }


def test_list_retries_within_one_second(monkeypatch, _hermetic_environment):
    import agent.transports.delegated_mcp_uds as uds
    import agent.transports.hermes_tools_mcp_server as server_mod

    monkeypatch.delenv("HERMES_DELEGATED_MCP_SOCKET", raising=False)
    monkeypatch.delenv("HERMES_DELEGATED_MCP_BOOTSTRAP", raising=False)
    server = server_mod._build_server()
    assert _names(server) == list(EXPOSED_TOOLS)

    class _Agent:
        session_id = "list-agent"

    agent = _Agent()
    try:
        assert uds.acquire_listener() is True
        secret = uds.register_child(agent)
        monkeypatch.setenv("HERMES_DELEGATED_MCP_SOCKET", str(uds.bridge_path()))
        monkeypatch.setenv("HERMES_DELEGATED_MCP_BOOTSTRAP", secret)
        timeouts = []
        real_connect = uds.StdioBridgeClient.connect

        def _connect(self, timeout):
            timeouts.append(timeout)
            return real_connect(self, timeout)

        monkeypatch.setattr(uds.StdioBridgeClient, "connect", _connect)
        started = time.monotonic()
        names = _names(server)
        assert time.monotonic() - started < 2
        assert timeouts == [uds.LIST_CONNECT_BUDGET_S]
        assert timeouts[0] <= 1.0
        assert [name for name in names if name in EXPOSED_TOOLS] == list(EXPOSED_TOOLS)
        assert [name for name in names if name not in EXPOSED_TOOLS] == list(SESSION_TOOL_NAMES)
    finally:
        client = getattr(server_mod, "_BRIDGE_CLIENT", None)
        if client is not None:
            client.close()
        for _ in range(4):
            uds.release_listener()
        uds.unregister_child(agent)


def test_nested_schema_on_session_tool(monkeypatch, _hermetic_environment):
    import agent.transports.delegated_mcp_uds as uds
    import agent.transports.hermes_tools_mcp_server as server_mod
    from agent.transports.mcp_schema import register_passthrough_tool

    captured = {}

    def _spy(server, *, name, description, parameters, handler):
        if name == "session_question_register":
            captured["parameters"] = parameters
        return register_passthrough_tool(
            server,
            name=name,
            description=description,
            parameters=parameters,
            handler=handler,
        )

    monkeypatch.setattr("agent.transports.mcp_schema.register_passthrough_tool", _spy)

    class _Agent:
        session_id = "schema-agent"

    agent = _Agent()
    try:
        assert uds.acquire_listener() is True
        secret = uds.register_child(agent)
        monkeypatch.setenv("HERMES_DELEGATED_MCP_SOCKET", str(uds.bridge_path()))
        monkeypatch.setenv("HERMES_DELEGATED_MCP_BOOTSTRAP", secret)
        server = server_mod._build_server()
        tools = asyncio.run(server.list_tools())
        tool = next(item for item in tools if item.name == "session_question_register")
        schema = tool.input_schema
        passed = captured["parameters"]
        assert schema == passed
        items = schema["properties"]["questions"]["items"]
        assert items["required"] == ["question"]
        assert "enum" in items["properties"]["secret_kind"]
        assert items["properties"]["choices"]["items"]["type"] == "string"
        assert schema["required"] == ["questions"]
    finally:
        client = getattr(server_mod, "_BRIDGE_CLIENT", None)
        if client is not None:
            client.close()
        for _ in range(4):
            uds.release_listener()
        uds.unregister_child(agent)


def test_instructions_match_registered_set(monkeypatch, _hermetic_environment):
    import agent.transports.delegated_mcp_uds as uds
    import agent.transports.hermes_tools_mcp_server as server_mod

    class _Agent:
        session_id = "instructions-agent"

    agent = _Agent()
    try:
        assert uds.acquire_listener() is True
        secret = uds.register_child(agent)
        monkeypatch.setenv("HERMES_DELEGATED_MCP_SOCKET", str(uds.bridge_path()))
        monkeypatch.setenv("HERMES_DELEGATED_MCP_BOOTSTRAP", secret)
        server = server_mod._build_server()
        names = _names(server)
        text = server.instructions or ""
        for name in SESSION_TOOL_NAMES:
            assert name in names
            assert name in text
        assert "File and shell work stays on the harness." in text
    finally:
        client = getattr(server_mod, "_BRIDGE_CLIENT", None)
        if client is not None:
            client.close()
        for _ in range(4):
            uds.release_listener()
        uds.unregister_child(agent)


def test_redact_secrets_setdefault(monkeypatch):
    import agent.transports.hermes_tools_mcp_server as server_mod

    class _Server:
        def run(self):
            return None

    monkeypatch.setattr(server_mod, "_build_server", lambda: _Server())
    monkeypatch.setenv("HERMES_REDACT_SECRETS", "custom")
    assert server_mod.main([]) == 0
    assert os.environ["HERMES_REDACT_SECRETS"] == "custom"
    monkeypatch.delenv("HERMES_REDACT_SECRETS", raising=False)
    assert server_mod.main([]) == 0
    assert os.environ["HERMES_REDACT_SECRETS"] == "true"


def test_does_not_import_poc():
    import agent.transports.delegated_mcp_uds
    import agent.transports.hermes_tools_mcp_server

    for module in sys.modules.values():
        path = getattr(module, "__file__", None) or ""
        assert "/poc/" not in path.replace("\\", "/")
    for name in sys.modules:
        assert "delegated_mcp_tools.poc" not in name


def test_hello_failure_omits_session_tools(monkeypatch, _hermetic_environment):
    import agent.transports.delegated_mcp_uds as uds
    import agent.transports.hermes_tools_mcp_server as server_mod

    class _Agent:
        session_id = "hello-fail"

    agent = _Agent()
    try:
        assert uds.acquire_listener() is True
        uds.register_child(agent)
        monkeypatch.setenv("HERMES_DELEGATED_MCP_SOCKET", str(uds.bridge_path()))
        monkeypatch.setenv("HERMES_DELEGATED_MCP_BOOTSTRAP", "wrong-bootstrap")
        server = server_mod._build_server()
        assert _names(server) == list(EXPOSED_TOOLS)
        result = asyncio.run(server.call_tool("todo_list", {}))
        assert json.loads(_text(result)) == {
            "error": "session_tool_unavailable",
            "tool": "todo_list",
        }
        text = server.instructions or ""
        assert "memory" not in text
        assert "delegat" not in text
    finally:
        client = getattr(server_mod, "_BRIDGE_CLIENT", None)
        if client is not None:
            client.close()
        for _ in range(4):
            uds.release_listener()
        uds.unregister_child(agent)


def test_discovery_only_runs_when_exposed_tool_missing_and_guards_stdout(monkeypatch, capsys):
    import agent.transports.hermes_tools_mcp_server as server_mod
    import tools.registry as reg_mod

    calls = []

    def _fake_discover():
        calls.append("discover")
        print("stray discovery banner that must not hit stdout")
        return []

    monkeypatch.setattr(reg_mod, "discover_builtin_tools", _fake_discover)

    # All exposed tools already registered -> discovery is skipped.
    monkeypatch.setattr(reg_mod.registry, "get_entry", lambda name: object())
    server_mod._ensure_exposed_tools_discovered()
    assert calls == []

    # Missing one exposed tool -> discovery runs with stdout redirected to stderr.
    monkeypatch.setattr(
        reg_mod.registry,
        "get_entry",
        lambda name: None if name == "web_search" else object(),
    )
    server_mod._ensure_exposed_tools_discovered()
    assert calls == ["discover"]
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "stray discovery banner" in captured.err


def test_cold_subprocess_exposed_tools_have_real_schemas():
    import subprocess

    env = dict(os.environ)
    env.pop("HERMES_DELEGATED_MCP_SOCKET", None)
    env.pop("HERMES_DELEGATED_MCP_BOOTSTRAP", None)
    proc = subprocess.Popen(
        [sys.executable, "-m", "agent.transports.hermes_tools_mcp_server"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )
    requests = [
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "pytest", "version": "1.0"},
            },
        },
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
    ]
    payload = "".join(json.dumps(req) + "\n" for req in requests)
    out, err = proc.communicate(payload, timeout=30)
    assert proc.returncode == 0, f"subprocess failed (rc={proc.returncode}): {err}"
    lines = [line for line in out.splitlines() if line.strip()]
    assert len(lines) >= 2, f"expected JSON-RPC responses on stdout, got: {out!r}"
    parsed = [json.loads(line) for line in lines]  # fails if any non-MCP bytes leaked
    list_resp = next(msg for msg in parsed if msg.get("id") == 2)
    tools = list_resp["result"]["tools"]
    assert [tool["name"] for tool in tools] == list(EXPOSED_TOOLS)
    for tool in tools:
        name = tool["name"]
        props = (tool.get("inputSchema") or {}).get("properties") or {}
        desc = tool.get("description") or ""
        assert props, f"{name} returned empty inputSchema.properties"
        assert desc and desc != f"Hermes {name} tool", f"{name} returned placeholder description: {desc!r}"


def test_bridge_exposes_compact_tool_search_describe_call(monkeypatch, _hermetic_environment):
    import agent.transports.delegated_mcp_uds as uds
    import agent.transports.hermes_tools_mcp_server as server_mod

    class _Agent:
        session_id = "bridge-tools-agent"

    agent = _Agent()
    try:
        assert uds.acquire_listener() is True
        secret = uds.register_child(agent)
        monkeypatch.setenv("HERMES_DELEGATED_MCP_SOCKET", str(uds.bridge_path()))
        monkeypatch.setenv("HERMES_DELEGATED_MCP_BOOTSTRAP", secret)
        server = server_mod._build_server()
        listed = asyncio.run(server.list_tools())
        by_name = {tool.name: tool for tool in listed}
        for name in ("tool_search", "tool_describe", "tool_call"):
            assert name in by_name
            tool = by_name[name]
            encoded = json.dumps(
                {"description": tool.description, "parameters": tool.input_schema},
                ensure_ascii=False,
            )
            assert len(encoded.encode("utf-8")) < 1200
    finally:
        client = getattr(server_mod, "_BRIDGE_CLIENT", None)
        if client is not None:
            client.close()
        for _ in range(4):
            uds.release_listener()
        uds.unregister_child(agent)


def test_stateless_handler_strips_harness_tool_summary(monkeypatch):
    import agent.transports.hermes_tools_mcp_server as server_mod

    seen = []

    def _fake_handle(name, args):
        seen.append((name, dict(args)))
        return json.dumps({"ok": True})

    monkeypatch.setattr("model_tools.handle_function_call", _fake_handle)
    handler = server_mod._stateless_handler("skill_view")
    out = handler(name="grok", toolSummary="View grok skill")
    assert json.loads(out) == {"ok": True}
    assert seen == [("skill_view", {"name": "grok"})]
