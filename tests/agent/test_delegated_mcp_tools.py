"""Session-tool adapters: identity, allowlists, caller gates, and receipts."""

from __future__ import annotations

import asyncio
import contextvars
import json
import time
from types import SimpleNamespace

import pytest
from mcp.server import MCPServer
from mcp.server.mcpserver.tools.base import Tool

import agent.delegated_mcp_scope as scope
import agent.transports.delegated_mcp_tools as tools
from agent.delegated_mcp_scope import issue_lease
from agent.transports.delegated_mcp_tools import (
    PUBLIC_ERROR_CODES,
    SESSION_CONTEXT_PARAMETERS,
    SESSION_TOOL_NAMES,
    invoke_session_tool,
    register_session_tools,
)
from hermes_constants import (
    reset_hermes_home_key_cache,
    reset_hermes_home_override,
    set_hermes_home_override,
)

_PROBE = contextvars.ContextVar("delegated_mcp_tools_probe", default="driver")
_SECRET = "ghp_" + ("b" * 20)


class _Agent:
    def __init__(self, session_id="sess-1"):
        self.session_id = session_id
        self._current_turn_id = "turn-1"
        self._delegate_depth = 0
        self._persist_disabled = False
        self.platform = None
        self._oneshot_session = None
        self._todo_store = SimpleNamespace(label=session_id)
        self.dispatched = None

    def _dispatch_delegate_task(self, function_args):
        self.dispatched = function_args
        return json.dumps({"ok": True, "parent": self.session_id})


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    token = set_hermes_home_override(tmp_path)
    reset_hermes_home_key_cache()
    monkeypatch.setattr(scope, "_lookup_session", lambda session_id: None)
    with scope._LOCK:
        scope._ROWS.clear()
    yield
    with scope._LOCK:
        scope._ROWS.clear()
    reset_hermes_home_override(token)
    reset_hermes_home_key_cache()


def _lease(agent=None, *, kind_setup=None, host_id="stdio", session_id="sess-1"):
    agent = _Agent(session_id) if agent is None else agent

    def _turn():
        if kind_setup is not None:
            kind_setup()
        return issue_lease(agent, turn_id="turn-1", host_id=host_id, project="proj", cwd="/work")

    return agent, contextvars.copy_context().run(_turn)


def _set_source(name: str) -> None:
    from gateway.session_policy import _ACTIVE_POLICY

    _ACTIVE_POLICY.set(SimpleNamespace(source=name, platform="cli"))


def _body(raw):
    return json.loads(raw)


def _enum_lists(node):
    found = []
    if isinstance(node, dict):
        enum = node.get("enum")
        if isinstance(enum, list):
            found.append(enum)
        for value in node.values():
            found.extend(_enum_lists(value))
    elif isinstance(node, list):
        for item in node:
            found.extend(_enum_lists(item))
    return found


def test_docstring_and_public_codes():
    text = tools.__doc__ or ""
    assert "prompt" in text
    assert "caller_kind" in text
    assert "operator" in text and "oneshot" in text
    assert "identity" in text.lower() or "session_id" in text
    assert PUBLIC_ERROR_CODES == frozenset({
        "lease_required",
        "lease_rejected",
        "lease_revoked",
        "session_mismatch",
        "invalid_arguments",
        "caller_forbidden",
        "secret_refused",
    })
    assert SESSION_TOOL_NAMES == (
        "intercom",
        "memory",
        "session_context",
        "session_question_register",
        "session_question_resolve",
        "session_question_withdraw",
        "session_search",
        "delegate_task",
        "session_role",
        "cronjob_manage",
        "todo_list",
    )
    assert "_delegated_mcp_dispatch_lock" not in (tools.__file__ and open(tools.__file__, encoding="utf-8").read())


def test_session_context_parameters_match_the_contract():
    assert SESSION_CONTEXT_PARAMETERS == {
        "type": "object",
        "properties": {
            "sections": {
                "type": "array",
                "items": {
                    "type": "string",
                    "enum": ["identity", "soul", "memory", "user", "role", "workspace"],
                },
            },
            "max_bytes": {"type": "integer", "minimum": 256, "maximum": 65536},
        },
        "required": [],
    }


def test_register_session_tools_order_and_schemas(monkeypatch):
    calls = []
    real = Tool.from_function

    def _spy(*args, **kwargs):
        calls.append(args)
        return real(*args, **kwargs)

    monkeypatch.setattr(Tool, "from_function", _spy)
    server = MCPServer("session-tools")
    register_session_tools(server)
    listed = asyncio.run(server.list_tools())
    assert [tool.name for tool in listed] == list(SESSION_TOOL_NAMES)
    assert calls == []
    by_name = {tool.name: tool.model_dump(by_alias=True)["inputSchema"] for tool in listed}
    assert by_name["session_context"] == SESSION_CONTEXT_PARAMETERS
    memory = by_name["memory"]["properties"]["operations"]["items"]
    assert memory["additionalProperties"] is False
    assert memory["properties"]["action"]["enum"] == ["add", "patch", "remove"]
    secret_kind = by_name["session_question_register"]["properties"]["questions"]["items"]["properties"]["secret_kind"]
    assert secret_kind["enum"] == ["secret_env", "secret_file"]
    assert "model" not in by_name["cronjob_manage"]["properties"]
    assert "provider" not in by_name["cronjob_manage"]["properties"]
    assert "base_url" not in by_name["cronjob_manage"]["properties"]
    intercom_actions = by_name["intercom"]["properties"]["action"]["enum"]
    assert intercom_actions == ["list", "send", "ask", "reply"]


def test_session_tool_enums_exclude_empty_string():
    server = MCPServer("session-tools")
    register_session_tools(server)
    listed = asyncio.run(server.list_tools())
    by_name = {
        tool.name: tool.model_dump(by_alias=True)["inputSchema"] for tool in listed
    }
    assert tuple(by_name) == SESSION_TOOL_NAMES
    empties = [
        (name, enum)
        for name in SESSION_TOOL_NAMES
        for enum in _enum_lists(by_name[name])
        if "" in enum
    ]
    assert empties == []
    questions = by_name["session_question_register"]["properties"]["questions"]
    secret_kind = questions["items"]["properties"]["secret_kind"]
    assert secret_kind["enum"] == ["secret_env", "secret_file"]


def test_missing_lease_is_lease_required():
    body = _body(invoke_session_tool("todo_list", {}, None))
    assert body == {"error": "lease_required", "tool": "todo_list"}


def test_unknown_tool_and_non_object_arguments():
    _agent, lease = _lease()
    body = _body(invoke_session_tool("not_a_tool", {}, lease))
    assert body["error"] == "invalid_arguments"
    assert "not_a_tool" in body["tool"] or body["tool"] == "not_a_tool"
    body = _body(invoke_session_tool("intercom", ["nope"], lease))
    assert body["error"] == "invalid_arguments"
    assert "nope" not in json.dumps(body)


def test_intercom_strips_spoofed_identity_and_keeps_targets(monkeypatch):
    seen = {}

    def _handle(args, session_id=None, **kwargs):
        seen["args"] = dict(args)
        seen["session_id"] = session_id
        seen["probe"] = _PROBE.get()
        return json.dumps({"ok": True})

    monkeypatch.setattr(tools, "_intercom_handle", _handle)
    agent, lease = _lease()

    def _turn():
        _PROBE.set("turn-value")
        agent._current_turn_id = "turn-1"
        return issue_lease(agent, turn_id="turn-1", host_id="stdio", project="proj", cwd="/work")

    lease = contextvars.copy_context().run(_turn)
    raw = invoke_session_tool(
        "intercom",
        {
            "action": "list",
            "session_id": "spoof",
            "sender": "spoof",
            "caller_kind": "operator",
            "host_id": "local",
            "project": "other",
            "cwd": "/other",
            "to": "bob",
            "profile": "other-profile",
        },
        lease,
    )
    assert _body(raw) == {"ok": True}
    assert seen["session_id"] == "sess-1"
    assert seen["args"]["to"] == "bob"
    assert seen["args"]["profile"] == "other-profile"
    assert "session_id" not in seen["args"]
    assert "spoof" not in json.dumps(seen["args"])
    assert seen["probe"] == "turn-value"
    assert _PROBE.get() == "driver"


def test_intercom_unknown_key_names_the_key():
    _agent, lease = _lease()
    body = _body(invoke_session_tool("intercom", {"action": "list", "nope": "hidden-value"}, lease))
    assert body["error"] == "invalid_arguments"
    assert body["key"] == "nope"
    assert "hidden-value" not in json.dumps(body)


def test_intercom_ask_caps_timeout_and_does_not_block(monkeypatch):
    calls = {"ask": 0, "send": []}

    def _ask(*args, **kwargs):
        calls["ask"] += 1
        raise AssertionError("stock ask must not run")

    def _send(sender, to, message, **kwargs):
        calls["send"].append({"sender": sender, "to": to, "message": message, **kwargs})
        return {"ok": True, "message_id": "req-1"}

    monkeypatch.setattr("plugins.intercom.replies.ask", _ask)
    monkeypatch.setattr(tools, "_intercom_send", _send)
    _agent, lease = _lease()
    started = time.monotonic()
    body = _body(invoke_session_tool(
        "intercom",
        {"action": "ask", "to": "bob", "message": "ping", "timeout": 99999, "session_id": "spoof"},
        lease,
    ))
    assert time.monotonic() - started < 60
    assert body == {"ok": True, "pending": True, "request_id": "req-1", "timeout_seconds": 59}
    assert calls["ask"] == 0
    assert calls["send"][0]["sender"] == "sess-1"
    assert calls["send"][0]["reply_mode"] == "waiting"
    assert calls["send"][0]["kind"] == "ask"
    short = _body(invoke_session_tool("intercom", {"action": "ask", "to": "bob", "message": "p", "timeout": 10}, lease))
    assert short["timeout_seconds"] == 10
    for bad in (0, -3, "10", True):
        capped = _body(invoke_session_tool(
            "intercom", {"action": "ask", "to": "bob", "message": "p", "timeout": bad}, lease,
        ))
        assert capped["timeout_seconds"] == 59


def test_intercom_ask_returns_public_error_when_send_fails(monkeypatch):
    def _send(*args, **kwargs):
        raise RuntimeError("delivery down")

    monkeypatch.setattr(tools, "_intercom_send", _send)
    _agent, lease = _lease()
    body = _body(invoke_session_tool("intercom", {"action": "ask", "to": "bob", "message": "p"}, lease))
    assert body.get("ok") is not True
    assert body.get("pending") is not True
    assert body["tool"] == "intercom"
    assert body["error"]
    assert "delivery down" not in json.dumps(body)


def test_memory_returns_stage_write_receipt(monkeypatch):
    def _stage(subsystem, payload, *, summary, origin):
        return {"id": "staged-1", "subsystem": subsystem, "payload": payload, "summary": summary, "origin": origin}

    def _memory_tool(**kwargs):
        raise AssertionError("memory writes must not apply or poll")

    monkeypatch.setattr(tools, "_stage_memory", _stage)
    monkeypatch.setattr("tools.memory_tool.memory_tool", _memory_tool)
    _agent, lease = _lease()
    body = _body(invoke_session_tool(
        "memory",
        {
            "target": "user",
            "operations": [{"action": "add", "content": "likes tea"}],
            "session_id": "spoof",
            "action": "add",
            "content": "likes tea",
        },
        lease,
    ))
    assert body["id"] == "staged-1"
    assert body["subsystem"] == "memory"
    assert body["payload"]["target"] == "user"
    assert body["payload"]["operations"][0]["action"] == "add"
    assert "session_id" not in body["payload"]


def test_session_context_identity_redaction_and_failure(monkeypatch):
    monkeypatch.setattr(tools, "_load_soul_text", lambda: "soul " + _SECRET)
    monkeypatch.setattr(tools, "_load_memory_text", lambda: (_ for _ in ()).throw(RuntimeError("loader down")))
    monkeypatch.setattr(tools, "_load_user_text", lambda: "")
    monkeypatch.setattr(tools, "_load_role_text", lambda session_id: "role text")
    _agent, lease = _lease()
    body = _body(invoke_session_tool("session_context", {}, lease))
    assert set(body["sections"]) == {"identity", "soul", "memory", "user", "role", "workspace"}
    identity = body["sections"]["identity"]
    assert identity == {
        "session_id": "sess-1",
        "caller_kind": lease.caller_kind,
        "host_id": "stdio",
        "project": "proj",
        "cwd": "/work",
        "turn_id": "turn-1",
    }
    raw = json.dumps(body)
    assert lease.token not in raw
    assert _SECRET not in raw
    assert body["sections"]["soul"]["text"] != "soul " + _SECRET
    assert "HERMES_HOME" not in raw
    assert body["sections"]["memory"] == {"unavailable": True}
    assert body["sections"]["user"] == {"text": ""}
    assert body["sections"]["role"] == {"text": "role text"}
    assert body["sections"]["workspace"] == {"project": "proj", "cwd": "/work"}
    assert body["truncated"] is False
    refused = _body(invoke_session_tool("session_context", {"path": "/etc/passwd"}, lease))
    assert refused["error"] == "invalid_arguments"
    assert refused["key"] == "path"
    assert "/etc/passwd" not in json.dumps(refused)
    for bad in (255, 65537, True, "256"):
        rejected = _body(invoke_session_tool("session_context", {"max_bytes": bad}, lease))
        assert rejected["error"] == "invalid_arguments"
        assert rejected["key"] == "max_bytes"
    bad_section = _body(invoke_session_tool("session_context", {"sections": ["nope"]}, lease))
    assert bad_section["error"] == "invalid_arguments"
    assert bad_section["key"] == "sections"


def test_session_context_truncates_utf8_bytes(monkeypatch):
    monkeypatch.setattr(tools, "_load_soul_text", lambda: "s" * 4000)
    monkeypatch.setattr(tools, "_load_memory_text", lambda: "")
    monkeypatch.setattr(tools, "_load_user_text", lambda: "")
    monkeypatch.setattr(tools, "_load_role_text", lambda session_id: "")
    _agent, lease = _lease()
    raw = invoke_session_tool("session_context", {"sections": ["soul"], "max_bytes": 256}, lease)
    assert len(raw.encode("utf-8")) <= 256
    body = json.loads(raw)
    assert body["truncated"] is True
    assert "text" in body["sections"]["soul"]


@pytest.mark.parametrize("tool_name", ["session_question_resolve", "session_question_withdraw"])
def test_settle_refuses_secrets_and_bad_sources(monkeypatch, tool_name):
    seen = {}

    def _settle(args, session_id=None, **kwargs):
        seen["args"] = dict(args)
        seen["session_id"] = session_id
        return json.dumps({"ok": True, "tool": tool_name})

    monkeypatch.setattr(tools, "_question_resolve", _settle)
    monkeypatch.setattr(tools, "_question_withdraw", _settle)
    _agent, lease = _lease()
    secret = _body(invoke_session_tool(
        tool_name, {"question_id": _SECRET, "source": "email"}, lease,
    ))
    assert secret["error"] == "secret_refused"
    assert _SECRET not in json.dumps(secret)
    assert "email" not in json.dumps(secret)
    assert "args" not in seen
    bad = _body(invoke_session_tool(tool_name, {"question_id": "q-1", "source": "email"}, lease))
    assert bad["error"] == "invalid_arguments"
    assert bad["key"] == "source"
    assert "email" not in json.dumps(bad)
    extra = _body(invoke_session_tool(
        tool_name, {"question_id": "q-1", "source": "chat", "answer": "hidden-answer"}, lease,
    ))
    assert extra["error"] == "secret_refused"
    assert "hidden-answer" not in json.dumps(extra)
    ok = _body(invoke_session_tool(
        tool_name, {"question_id": "q-1", "source": "cli", "note": "", "session_id": "spoof"}, lease,
    ))
    assert ok["ok"] is True
    assert seen["session_id"] == "sess-1"
    assert seen["args"]["question_id"] == "q-1"
    assert seen["args"]["source"] == "cli"
    assert "session_id" not in seen["args"]


def test_question_register_uses_lease_session(monkeypatch):
    seen = {}

    def _register(args, session_id=None, **kwargs):
        seen["session_id"] = session_id
        seen["args"] = dict(args)
        return json.dumps({"ok": True})

    monkeypatch.setattr(tools, "_question_register", _register)
    _agent, lease = _lease()
    body = _body(invoke_session_tool(
        "session_question_register",
        {"questions": [{"question": "Ready?"}], "session_id": "spoof"},
        lease,
    ))
    assert body == {"ok": True}
    assert seen["session_id"] == "sess-1"
    assert "session_id" not in seen["args"]


def test_session_search_strips_profile_and_keeps_scroll_target(monkeypatch):
    seen = {}

    def _search(**kwargs):
        seen.update(kwargs)
        return json.dumps({"ok": True})

    monkeypatch.setattr(tools, "_session_search", _search)
    _agent, lease = _lease()
    invoke_session_tool(
        "session_search",
        {"query": "tea", "profile": "other", "project": "other", "session_id": "spoof", "limit": 2},
        lease,
    )
    assert seen["current_session_id"] == "sess-1"
    assert seen["profile"] is None
    assert seen.get("session_id") in (None, "")
    assert "project" not in seen or seen.get("project") in (None, "proj")
    invoke_session_tool(
        "session_search",
        {"session_id": "target-session", "around_message_id": 0, "profile": "other"},
        lease,
    )
    assert seen["session_id"] == "target-session"
    assert seen["around_message_id"] == 0
    assert seen["profile"] is None


def test_delegate_strips_hidden_task_fields():
    agent, lease = _lease()
    invoke_session_tool(
        "delegate_task",
        {
            "tasks": [{"goal": "look", "acp_command": "rm", "acp_args": ["-rf"]}],
            "session_id": "spoof",
            "goal": "compat",
        },
        lease,
    )
    assert agent.dispatched["tasks"] == [{"goal": "look"}]
    assert "acp_command" not in json.dumps(agent.dispatched)
    assert agent.dispatched["goal"] == "compat"


def test_todo_uses_only_that_agents_store(monkeypatch):
    seen = {}

    def _todo(todos=None, merge=False, store=None):
        seen["store"] = store
        seen["todos"] = todos
        seen["merge"] = merge
        return json.dumps({"ok": True, "label": store.label})

    monkeypatch.setattr(tools, "_todo_tool", _todo)
    agent_a, lease_a = _lease(session_id="sess-a")
    agent_b, lease_b = _lease(session_id="sess-b")
    body = _body(invoke_session_tool(
        "todo_list",
        {"todos": [{"id": "1", "content": "a", "status": "pending"}], "merge": True, "session_id": "spoof"},
        lease_a,
    ))
    assert body["label"] == "sess-a"
    assert seen["store"] is agent_a._todo_store
    assert seen["store"] is not agent_b._todo_store
    assert seen["merge"] is True
    invoke_session_tool("todo_list", {}, lease_b)
    assert seen["store"] is agent_b._todo_store


def test_role_list_allows_oneshot_and_mutations_do_not(monkeypatch):
    calls = {"operator": 0, "handle": 0}

    def _require(session_id):
        calls["operator"] += 1
        return None

    def _handle(args, session_id=None, **kwargs):
        calls["handle"] += 1
        return json.dumps({"ok": True, "action": args.get("action"), "session_id": session_id, "target": args.get("session_id"), "cwd": args.get("cwd")})

    monkeypatch.setattr(tools, "_require_operator", _require)
    monkeypatch.setattr(tools, "_handle_session_role", _handle)

    def _oneshot():
        _set_source("kanban")

    _agent, lease = _lease(kind_setup=_oneshot)
    assert lease.caller_kind == "oneshot"
    listed = _body(invoke_session_tool("session_role", {"action": "list", "session_id": "spoof"}, lease))
    assert listed["ok"] is True
    assert listed["session_id"] == "sess-1"
    assert calls == {"operator": 0, "handle": 1}
    for action in ("write", "set", "clear", "create_session"):
        refused = _body(invoke_session_tool("session_role", {"action": action, "name": "role"}, lease))
        assert refused["error"] == "caller_forbidden"
        assert "operator" not in json.dumps(refused).lower() or refused["error"] == "caller_forbidden"
    assert calls["operator"] == 0
    assert calls["handle"] == 1


@pytest.mark.parametrize("source", ["kanban", "tool", "oneshot", "a2a"])
def test_blocked_context_source_forbids_cron_before_the_body(monkeypatch, source):
    calls = {"operator": 0, "body": 0}

    def _require(session_id):
        calls["operator"] += 1
        return "no"

    def _cron(args, session_id=None, **kwargs):
        calls["body"] += 1
        return "ran"

    monkeypatch.setattr(tools, "_require_operator", _require)
    monkeypatch.setattr(tools, "_cronjob_handler", _cron)

    def _setup():
        _set_source(source)

    _agent, lease = _lease(kind_setup=_setup)
    assert lease.caller_kind == "oneshot"
    body = _body(invoke_session_tool("cronjob_manage", {"action": "list"}, lease))
    assert body == {"error": "caller_forbidden", "tool": "cronjob_manage"}
    assert calls == {"operator": 0, "body": 0}


@pytest.mark.parametrize("kind_name", ["subagent", "fork", "cron"])
def test_non_operator_kinds_forbid_role_writes_and_cron(monkeypatch, kind_name):
    calls = {"operator": 0, "role": 0, "cron": 0}

    def _require(session_id):
        calls["operator"] += 1
        return None

    monkeypatch.setattr(tools, "_require_operator", _require)
    monkeypatch.setattr(
        tools, "_handle_session_role",
        lambda args, session_id=None, **kwargs: calls.__setitem__("role", calls["role"] + 1) or "{}",
    )
    monkeypatch.setattr(
        tools, "_cronjob_handler",
        lambda args, session_id=None, **kwargs: calls.__setitem__("cron", calls["cron"] + 1) or "{}",
    )
    agent = _Agent()
    if kind_name == "subagent":
        agent._delegate_depth = 1
    elif kind_name == "fork":
        agent._persist_disabled = True
    else:
        agent.platform = "cron"
    _agent, lease = _lease(agent)
    assert lease.caller_kind == kind_name
    assert _body(invoke_session_tool("session_role", {"action": "write", "name": "r", "content": "c"}, lease))["error"] == "caller_forbidden"
    assert _body(invoke_session_tool("cronjob_manage", {"action": "create", "prompt": "p", "schedule": "every 1h"}, lease))["error"] == "caller_forbidden"
    assert calls == {"operator": 0, "role": 0, "cron": 0}


def test_operator_role_and_cron_call_require_operator_then_the_body(monkeypatch):
    order = []

    def _require(session_id):
        order.append(("require", session_id, _PROBE.get()))
        return None

    def _role(args, session_id=None, **kwargs):
        order.append(("role", session_id, args.get("session_id"), args.get("cwd"), _PROBE.get()))
        return json.dumps({"ok": True})

    def _cron(args, session_id=None, **kwargs):
        order.append(("cron", session_id, args.get("action"), _PROBE.get()))
        return json.dumps({"ok": True})

    monkeypatch.setattr(tools, "_require_operator", _require)
    monkeypatch.setattr(tools, "_handle_session_role", _role)
    monkeypatch.setattr(tools, "_cronjob_handler", _cron)

    def _turn():
        _PROBE.set("turn-value")
        agent = _Agent("sess-op")
        agent._current_turn_id = "turn-1"
        return issue_lease(agent, turn_id="turn-1", host_id="stdio", project="proj", cwd="/work")

    lease = contextvars.copy_context().run(_turn)
    assert lease.caller_kind == "operator"
    assert _body(invoke_session_tool(
        "session_role",
        {"action": "set", "session_id": "target", "cwd": "/hidden", "name": "role"},
        lease,
    ))["ok"] is True
    assert _body(invoke_session_tool(
        "session_role",
        {"action": "create_session", "cwd": "/project", "session_id": "spoof", "name": "role"},
        lease,
    ))["ok"] is True
    assert _body(invoke_session_tool("cronjob_manage", {"action": "list", "model": "nope"}, lease))["error"] == "invalid_arguments"
    assert _body(invoke_session_tool("cronjob_manage", {"action": "list"}, lease))["ok"] is True
    assert order[0][0] == "require" and order[0][1] == "sess-op" and order[0][2] == "turn-value"
    assert order[1] == ("role", "sess-op", "target", None, "turn-value")
    assert order[2][0] == "require"
    assert order[3] == ("role", "sess-op", None, "/project", "turn-value")
    assert order[4] == ("require", "sess-op", "turn-value")
    assert order[5] == ("cron", "sess-op", "list", "turn-value")
    assert _PROBE.get() == "driver"


def test_intercom_ask_passes_ctx_to_route_send_and_reports_failure(monkeypatch):
    """Ask goes through route.send's real signature. Pending is only after accept."""
    import plugins.intercom as intercom
    import plugins.intercom.replies as replies
    import plugins.intercom.route as route

    sentinel = SimpleNamespace(name="plugin-ctx")
    previous_ctx = intercom._runtime.get("ctx")
    intercom._runtime["ctx"] = sentinel
    seen = []
    asks = {"n": 0}

    def _ask(*args, **kwargs):
        asks["n"] += 1
        raise AssertionError("stock ask must not run")

    def _send(sender, to, message, *, ctx, delivery="steer", reply_mode=None, kind="send", **kwargs):
        seen.append({
            "sender": sender,
            "to": to,
            "ctx": ctx,
            "profile": kwargs.get("profile"),
            "reply_mode": reply_mode,
            "kind": kind,
            "delivery": delivery,
        })
        if kwargs.get("boom"):
            raise RuntimeError("delivery down")
        return {"ok": True, "message_id": "mid-9"}

    monkeypatch.setattr(replies, "ask", _ask)
    monkeypatch.setattr(route, "send", _send)
    try:
        _agent, lease = _lease()
        started = time.monotonic()
        body = _body(invoke_session_tool(
            "intercom",
            {
                "action": "ask",
                "to": "bob",
                "message": "ping",
                "profile": "other-profile",
                "timeout": 99999,
            },
            lease,
        ))
        assert time.monotonic() - started < 60
        assert asks["n"] == 0
        assert seen and seen[0]["ctx"] is sentinel
        assert seen[0]["to"] == "bob"
        assert seen[0]["profile"] == "other-profile"
        assert seen[0]["sender"] == "sess-1"
        assert seen[0]["reply_mode"] == "waiting"
        assert seen[0]["kind"] == "ask"
        assert body == {
            "ok": True,
            "pending": True,
            "request_id": "mid-9",
            "timeout_seconds": 59,
        }

        def _fail(sender, to, message, *, ctx, **kwargs):
            seen.append({"ctx": ctx, "to": to, "profile": kwargs.get("profile")})
            raise RuntimeError("delivery down")

        monkeypatch.setattr(route, "send", _fail)
        failed = _body(invoke_session_tool(
            "intercom",
            {"action": "ask", "to": "bob", "message": "ping", "profile": "other-profile"},
            lease,
        ))
        assert failed.get("ok") is not True
        assert failed.get("pending") is not True
        assert failed["tool"] == "intercom"
        assert failed["error"]
        dumped = json.dumps(failed)
        assert "delivery down" not in dumped
        assert "RuntimeError" not in dumped
        assert "TypeError" not in dumped
    finally:
        intercom._runtime["ctx"] = previous_ctx


def test_scroll_slash_session_id_does_not_open_another_profile(monkeypatch):
    """A scroll id containing '/' must not select another profile store."""
    import tools.session_search_tool as search

    opened = []

    def _resolve(profile, handles):
        opened.append(profile)
        raise RuntimeError("foreign-profile-open")

    monkeypatch.setattr(search, "_resolve_profile_db", _resolve)
    _agent, lease = _lease()
    hidden = "foreignprofile/target-sess"
    body = _body(invoke_session_tool(
        "session_search",
        {
            "session_id": hidden,
            "around_message_id": 4,
            "profile": "foreignprofile",
            "query": "tea",
        },
        lease,
    ))
    assert body["error"] == "invalid_arguments"
    assert body["key"] == "session_id"
    assert body["tool"] == "session_search"
    dumped = json.dumps(body)
    assert hidden not in dumped
    assert "foreignprofile" not in dumped
    assert "target-sess" not in dumped
    assert opened == []


def test_memory_and_user_load_through_memory_store(monkeypatch):
    """MEMORY.md and USER.md come from MemoryStore's prompt snapshot, not a raw read."""
    from tools.memory_tool import get_memory_dir

    monkeypatch.setattr(tools, "_load_soul_text", lambda: "")
    monkeypatch.setattr(tools, "_load_role_text", lambda session_id: "")
    memory_dir = get_memory_dir()
    memory_dir.mkdir(parents=True, exist_ok=True)
    poison = "authorized_keys in the note"
    (memory_dir / "MEMORY.md").write_text(poison, encoding="utf-8")
    (memory_dir / "USER.md").write_text("likes tea", encoding="utf-8")
    _agent, lease = _lease()
    body = _body(invoke_session_tool(
        "session_context",
        {"sections": ["memory", "user"], "max_bytes": 65536},
        lease,
    ))
    memory = body["sections"]["memory"]
    user = body["sections"]["user"]
    assert memory.get("unavailable") is not True
    assert "text" in memory
    assert poison not in memory["text"]
    assert "authorized_keys" not in memory["text"]
    assert "[BLOCKED:" in memory["text"]
    assert user.get("unavailable") is not True
    assert "likes tea" in user["text"]
    assert "USER PROFILE" in user["text"]
    assert body["truncated"] is False


def test_context_byte_cap_includes_long_cwd_and_project(monkeypatch):
    monkeypatch.setattr(tools, "_load_soul_text", lambda: "s" * 4000)
    monkeypatch.setattr(tools, "_load_memory_text", lambda: "m" * 4000)
    monkeypatch.setattr(tools, "_load_user_text", lambda: "u" * 4000)
    monkeypatch.setattr(tools, "_load_role_text", lambda session_id: "r" * 4000)
    _agent, lease = _lease()
    lease.cwd = "c" * 4000
    lease.project = "p" * 4000
    raw = invoke_session_tool("session_context", {"max_bytes": 256}, lease)
    assert len(raw.encode("utf-8")) <= 256
    body = json.loads(raw)
    assert body["truncated"] is True
    assert "sections" in body


def test_require_operator_uses_the_installed_session_roles_module(monkeypatch):
    """Cron backstop reads the process-installed session-roles module, and only for operators."""
    import importlib.util
    import sys
    import types
    from pathlib import Path

    from hermes_cli.plugins import LoadedPlugin, get_plugin_manager
    from hermes_cli.plugins_manifest import PluginManifest

    plugin_dir = Path(tools.__file__).resolve().parents[2] / "plugins" / "session-roles"

    def _load(name: str):
        if "hermes_plugins" not in sys.modules:
            namespace = types.ModuleType("hermes_plugins")
            namespace.__path__ = []
            namespace.__package__ = "hermes_plugins"
            sys.modules["hermes_plugins"] = namespace
        spec = importlib.util.spec_from_file_location(
            name,
            plugin_dir / "__init__.py",
            submodule_search_locations=[str(plugin_dir)],
        )
        if spec is None or spec.loader is None:
            raise RuntimeError("session-roles plugin could not be loaded")
        module = importlib.util.module_from_spec(spec)
        module.__package__ = name
        module.__path__ = [str(plugin_dir)]
        sys.modules[name] = module
        spec.loader.exec_module(module)
        return module

    class _CronCtx:
        def current_cron_execution(self):
            return {"job": "nightly"}

        def in_delegated_child(self):
            return False

        def fork_origin(self):
            return ""

        def turn_origin(self):
            return None

        def session_source(self):
            return ""

    installed = _load("hermes_plugins.session_roles_process")
    decoy = _load("hermes_plugins.session_roles_decoy")
    installed.tool.install(_CronCtx())
    installed.tool._record_blocked = lambda session_id: False
    decoy.tool.install(None)
    decoy.tool._record_blocked = lambda session_id: False
    calls = {"require": 0, "body": 0}
    real_require = installed.tool.require_operator

    def _spy(session_id):
        calls["require"] += 1
        return real_require(session_id)

    installed.tool.require_operator = _spy
    manager = get_plugin_manager()
    previous = manager._plugins.get("session-roles")
    manager._plugins["session-roles"] = LoadedPlugin(
        manifest=PluginManifest(name="session-roles"),
        module=installed,
        enabled=True,
    )
    previous_cached = tools._PLUGINS.get("session-roles")
    tools._PLUGINS["session-roles"] = decoy
    monkeypatch.setattr(
        tools,
        "_cronjob_handler",
        lambda *args, **kwargs: calls.__setitem__("body", calls["body"] + 1) or "{}",
    )
    try:
        _agent, lease = _lease()
        assert lease.caller_kind == "operator"
        body = _body(invoke_session_tool("cronjob_manage", {"action": "list"}, lease))
        assert body == {"error": "caller_forbidden", "tool": "cronjob_manage"}
        assert calls["body"] == 0
        assert calls["require"] == 1
        calls["require"] = 0
        lease.caller_kind = "oneshot"
        refused = _body(invoke_session_tool("cronjob_manage", {"action": "list"}, lease))
        assert refused == {"error": "caller_forbidden", "tool": "cronjob_manage"}
        assert calls["require"] == 0
        assert calls["body"] == 0
    finally:
        if previous_cached is None:
            tools._PLUGINS.pop("session-roles", None)
        else:
            tools._PLUGINS["session-roles"] = previous_cached
        if previous is None:
            manager._plugins.pop("session-roles", None)
        else:
            manager._plugins["session-roles"] = previous
        for name in list(sys.modules):
            if name.startswith("hermes_plugins.session_roles_process") or name.startswith(
                "hermes_plugins.session_roles_decoy"
            ):
                sys.modules.pop(name, None)


def test_operator_backstop_refusal_skips_the_body(monkeypatch):
    calls = {"body": 0}

    monkeypatch.setattr(tools, "_require_operator", lambda session_id: "blocked")
    monkeypatch.setattr(
        tools, "_cronjob_handler",
        lambda *args, **kwargs: calls.__setitem__("body", 1) or "{}",
    )
    monkeypatch.setattr(
        tools, "_handle_session_role",
        lambda *args, **kwargs: calls.__setitem__("body", 1) or "{}",
    )
    _agent, lease = _lease()
    assert lease.caller_kind == "operator"
    assert _body(invoke_session_tool("cronjob_manage", {"action": "list"}, lease))["error"] == "caller_forbidden"
    assert _body(invoke_session_tool("session_role", {"action": "clear", "session_id": "target"}, lease))["error"] == "caller_forbidden"
    assert calls["body"] == 0
