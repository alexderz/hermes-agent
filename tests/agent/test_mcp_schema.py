"""JSON Schema pass-through onto mcp tools."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import sys
from pathlib import Path

import pytest
from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.mcpserver.tools.base import Tool

from agent.transports.mcp_schema import register_passthrough_tool
from plugins.intercom import _schema as intercom_schema
from tools.clarify_tool import clarify_question_base_v1
from tools.memory_tool import MEMORY_SCHEMA

_SECRET = "ghp_" + ("a" * 20)
_QUESTIONS = "delegated_mcp_schema_session_questions"


def _session_questions():
    loaded = sys.modules.get(_QUESTIONS)
    if loaded is not None:
        return loaded
    plugin_dir = Path(__file__).resolve().parents[2] / "plugins" / "session-questions"
    spec = importlib.util.spec_from_file_location(
        _QUESTIONS,
        plugin_dir / "__init__.py",
        submodule_search_locations=[str(plugin_dir)],
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[_QUESTIONS] = module
    spec.loader.exec_module(module)
    return module


def _parameters():
    questions = _session_questions()._register_schema(clarify_question_base_v1())["parameters"]
    return {
        "session_question_register": questions,
        "memory": MEMORY_SCHEMA["parameters"],
        "intercom": intercom_schema(False, "the user")["parameters"],
    }


def _descriptions():
    registered = _session_questions()._register_schema(clarify_question_base_v1())
    return {
        "session_question_register": registered["description"],
        "memory": MEMORY_SCHEMA["description"],
        "intercom": intercom_schema(False, "the user")["description"],
    }


def _server(captured):
    server = MCPServer("schema-pass-through")

    def _handler(name):
        def handler(**kwargs):
            captured[name] = kwargs
            return json.dumps({"tool": name, "ok": True})

        return handler

    descriptions = _descriptions()
    for name, parameters in _parameters().items():
        register_passthrough_tool(
            server,
            name=name,
            description=descriptions[name],
            parameters=parameters,
            handler=_handler(name),
        )
    return server


def _listed(server):
    tools = asyncio.run(server.list_tools())
    return {tool.name: tool.model_dump(by_alias=True)["inputSchema"] for tool in tools}


def test_list_tools_input_schema_equals_hermes_schema():
    server = _server({})
    listed = _listed(server)
    expected = _parameters()
    for name, parameters in expected.items():
        assert listed[name] == parameters
        registered = server._tool_manager.get_tool(name)
        assert registered.parameters == parameters
        assert registered.parameters["type"] == "object"
    questions = listed["session_question_register"]["properties"]["questions"]
    item = questions["items"]
    assert item["required"] == ["question"]
    assert item["properties"]["secret_kind"]["enum"] == ["", "secret_env", "secret_file"]
    operations = listed["memory"]["properties"]["operations"]
    assert operations["items"]["properties"]["action"]["enum"] == ["add", "patch", "remove"]
    assert operations["items"]["additionalProperties"] is False
    assert listed["memory"]["properties"]["target"]["enum"] == ["memory", "user"]
    assert listed["intercom"]["properties"]["action"]["enum"] == ["list", "send", "ask", "reply"]
    assert listed["intercom"]["properties"]["timeout"]["type"] == "integer"


def test_registration_does_not_call_tool_from_function(monkeypatch):
    calls = []
    real = Tool.from_function

    def _spy(*args, **kwargs):
        calls.append(args)
        return real(*args, **kwargs)

    monkeypatch.setattr(Tool, "from_function", _spy)
    server = _server({})
    assert calls == []
    tool = server._tool_manager.get_tool("memory")
    assert tool.parameters == MEMORY_SCHEMA["parameters"]


def test_valid_nested_call_keeps_integers_and_enums():
    captured = {}
    server = _server(captured)
    asyncio.run(
        server.call_tool(
            "session_question_register",
            {"questions": [{"question": "Ready?", "secret_kind": "secret_env"}]},
        )
    )
    assert captured["session_question_register"]["questions"][0]["question"] == "Ready?"
    assert captured["session_question_register"]["questions"][0]["secret_kind"] == "secret_env"
    asyncio.run(server.call_tool("intercom", {"action": "list", "timeout": 7, "limit": 3}))
    assert captured["intercom"]["timeout"] == 7
    assert type(captured["intercom"]["timeout"]) is int
    assert captured["intercom"]["limit"] == 3
    assert type(captured["intercom"]["limit"]) is int
    asyncio.run(
        server.call_tool(
            "memory",
            {"target": "user", "operations": [{"action": "add", "content": "likes tea"}]},
        )
    )
    assert captured["memory"]["operations"][0]["action"] == "add"


@pytest.mark.parametrize(
    ("name", "arguments", "path_bits"),
    [
        ("session_question_register", {}, ("questions",)),
        ("session_question_register", {"questions": [{}]}, ("question",)),
        (
            "session_question_register",
            {"questions": [{"question": "Ready?", "secret_kind": _SECRET}]},
            ("questions", "secret_kind"),
        ),
        (
            "memory",
            {"target": "memory", "operations": [{"action": "explode"}]},
            ("operations", "action"),
        ),
        ("intercom", {"action": "nope"}, ("action",)),
    ],
)
def test_schema_errors_name_the_path_and_hide_secrets(name, arguments, path_bits):
    server = _server({})
    with pytest.raises(ToolError) as raised:
        asyncio.run(server.call_tool(name, arguments))
    message = str(raised.value)
    for bit in path_bits:
        assert bit in message
    assert _SECRET not in message
    assert "ghp_" not in message


def test_docstring_names_fail_closed_rules():
    import agent.transports.mcp_schema as schema

    text = schema.__doc__ or ""
    assert "prompt" in text
    assert "caller_kind" in text
    assert "operator" in text and "oneshot" in text
    assert "identity" in text.lower() or "session_id" in text
