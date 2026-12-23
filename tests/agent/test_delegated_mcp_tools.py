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
_REAL_SESSION_LOOKUP = scope._lookup_session


class _Agent:
    def __init__(self, session_id="sess-1"):
        self.session_id = session_id
        self._current_turn_id = "turn-1"
        self._delegate_depth = 0
        self._persist_disabled = False
        self.platform = None
        self._oneshot_session = None
        self._todo_store = SimpleNamespace(label=session_id)
        self.enabled_toolsets: list[str] | None = None
        self.disabled_toolsets: list[str] | None = None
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
        "session_role", "model_policy",
        "cronjob_manage",
        "todo_list",
        "tool_search",
        "tool_describe",
        "tool_call",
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


def test_memory_writes_directly_when_write_approval_is_off(tmp_path):
    from approval import write_approval as wa
    from tools.memory_tool import load_on_disk_store

    _agent, lease = _lease()
    body = _body(invoke_session_tool(
        "memory",
        {
            "target": "user",
            "operations": [{"action": "add", "content": "likes tea"}],
            "session_id": "spoof",
        },
        lease,
    ))
    assert body["success"] is True, body
    assert body.get("staged") is None
    assert wa.pending_count(wa.MEMORY) == 0
    assert load_on_disk_store().user_entries == ["likes tea"]

    patched = _body(invoke_session_tool(
        "memory",
        {
            "target": "user",
            "operations": [{"action": "patch", "old_text": "tea", "content": "oolong tea"}],
        },
        lease,
    ))
    assert patched["success"] is True, patched
    assert load_on_disk_store().user_entries == ["likes oolong tea"]


def test_memory_stages_pinned_batch_when_write_approval_on_without_polling():
    import hermes_cli.config as cfg
    from approval import write_approval as wa
    from hermes_cli.write_approval_commands import handle_pending_subcommand
    from tools.memory_tool import load_on_disk_store
    from tools.terminal_tool import set_approval_callback

    store = load_on_disk_store()
    assert store.add("memory", "Build system: uses make test")["success"]

    config = cfg.load_config()
    config.setdefault("memory", {})["write_approval"] = True
    cfg.save_config(config)

    prompted = []

    def _never_prompt(*args, **kwargs):
        prompted.append((args, kwargs))
        raise AssertionError("delegated MCP memory must never poll inline approval")

    set_approval_callback(_never_prompt)
    try:
        _agent, lease = _lease()
        body = _body(invoke_session_tool(
            "memory",
            {
                "target": "memory",
                "operations": [
                    {"action": "patch", "old_text": "make test", "content": "pytest"},
                    {"action": "add", "content": "Prefers concise replies"},
                ],
                "session_id": "spoof",
            },
            lease,
        ))
    finally:
        set_approval_callback(None)

    assert prompted == []
    assert body["success"] is True, body
    assert body["staged"] is True
    pid = body["pending_id"]
    rec = wa.get_pending(wa.MEMORY, pid)
    assert rec is not None
    assert rec["payload"]["action"] == "batch"
    assert rec["payload"]["target"] == "memory"
    assert rec["payload"]["operations"][0]["matched_entry"] == "Build system: uses make test"
    assert "session_id" not in rec["payload"]

    out = handle_pending_subcommand(wa.MEMORY, ["approve", pid], memory_store=load_on_disk_store())
    assert "Approved 1" in out, out
    assert wa.pending_count(wa.MEMORY) == 0
    assert load_on_disk_store().memory_entries == [
        "Build system: uses pytest",
        "Prefers concise replies",
    ]


def test_memory_rejects_invalid_args_before_staging():
    import hermes_cli.config as cfg
    from approval import write_approval as wa

    config = cfg.load_config()
    config.setdefault("memory", {})["write_approval"] = True
    cfg.save_config(config)

    _agent, lease = _lease()
    missing_target = _body(invoke_session_tool(
        "memory",
        {"operations": [{"action": "add", "content": "orphan"}]},
        lease,
    ))
    assert missing_target["success"] is False
    assert wa.pending_count(wa.MEMORY) == 0

    unmatched = _body(invoke_session_tool(
        "memory",
        {"target": "memory", "operations": [{"action": "patch", "old_text": "nope", "content": "x"}]},
        lease,
    ))
    assert unmatched["success"] is False
    assert wa.pending_count(wa.MEMORY) == 0


def test_memory_forbids_subagent_and_disabled_memory_toolset():
    from tools.memory_tool import load_on_disk_store

    sub_agent = _Agent("sess-sub")
    sub_agent._delegate_depth = 1
    _a, sub_lease = _lease(sub_agent)
    assert sub_lease.caller_kind == "subagent"
    sub_res = _body(invoke_session_tool(
        "memory",
        {"target": "memory", "operations": [{"action": "add", "content": "subagent leak"}]},
        sub_lease,
    ))
    assert sub_res == {"error": "caller_forbidden", "tool": "memory"}

    disabled_agent = _Agent("sess-disabled")
    disabled_agent.enabled_toolsets = ["hermes-cli"]
    disabled_agent.disabled_toolsets = ["memory"]
    _a, disabled_lease = _lease(disabled_agent)
    disabled_res = _body(invoke_session_tool(
        "memory",
        {"target": "memory", "operations": [{"action": "add", "content": "disabled leak"}]},
        disabled_lease,
    ))
    assert disabled_res == {"error": "caller_forbidden", "tool": "memory"}

    narrow_agent = _Agent("sess-narrow")
    narrow_agent.enabled_toolsets = ["web"]
    _a, narrow_lease = _lease(narrow_agent)
    narrow_res = _body(invoke_session_tool(
        "memory",
        {"target": "memory", "operations": [{"action": "add", "content": "narrow leak"}]},
        narrow_lease,
    ))
    assert narrow_res == {"error": "caller_forbidden", "tool": "memory"}
    assert load_on_disk_store().memory_entries == []

    allowed_agent = _Agent("sess-ok")
    allowed_agent.enabled_toolsets = ["hermes-cli"]
    _a, allowed_lease = _lease(allowed_agent)
    ok_res = _body(invoke_session_tool(
        "memory",
        {"target": "memory", "operations": [{"action": "add", "content": "operator fact"}]},
        allowed_lease,
    ))
    assert ok_res["success"] is True, ok_res
    assert load_on_disk_store().memory_entries == ["operator fact"]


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
    from plugins import intercom
    from plugins.intercom import replies
    from plugins.intercom import route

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


@pytest.fixture()
def _mcp_bridge_tools():
    """Register synthetic MCP tools in the global registry and clean up afterward."""
    from tools.registry import registry

    specs = [
        (
            "mcp__tracker__list_issues",
            "mcp-tracker",
            {
                "name": "mcp__tracker__list_issues",
                "description": "List issues from the issue tracker.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "state": {"type": "string"},
                        "limit": {"type": "integer"},
                    },
                    "required": [],
                },
            },
        ),
        (
            "mcp__tracker__create_issue",
            "mcp-tracker",
            {
                "name": "mcp__tracker__create_issue",
                "description": "Create a new issue in the issue tracker.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "title": {"type": "string"},
                        "priority": {"type": "integer"},
                    },
                    "required": ["title"],
                },
            },
        ),
        (
            "mcp__mail__search_messages",
            "mcp-mail",
            {
                "name": "mcp__mail__search_messages",
                "description": "Search email messages by query.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "query": {"type": "string"},
                    },
                    "required": ["query"],
                },
            },
        ),
    ]
    for name, toolset, schema in specs:
        registry.register(
            name=name,
            toolset=toolset,
            schema=schema,
            handler=lambda args, _n=name, **kw: json.dumps({"tool": _n, "args": args}),
        )
    try:
        yield [name for name, _, _ in specs]
    finally:
        for name, _, _ in specs:
            registry.deregister(name)


def _tool_def(name: str, description: str, parameters: dict | None = None) -> dict:
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": parameters or {"type": "object", "properties": {}, "required": []},
        },
    }


def _synthetic_session_defs(enabled_toolsets=None, disabled_toolsets=None, *, include_connectors=False):
    """Mimic tools.schemas.get_tool_definitions with MCP, core, and optional connectors."""
    from tools.registry import registry

    disabled = set(disabled_toolsets or [])
    enabled = set(enabled_toolsets) if enabled_toolsets is not None else None
    defs = []
    for name, toolset in (
        ("mcp__tracker__list_issues", "mcp-tracker"),
        ("mcp__tracker__create_issue", "mcp-tracker"),
        ("mcp__mail__search_messages", "mcp-mail"),
    ):
        if toolset in disabled:
            continue
        if enabled is not None and toolset not in enabled:
            continue
        defn = registry.definition_for(name)
        if defn is not None:
            defs.append(defn)
    # Core / harness-owned tools that must NEVER leak through the delegated bridge.
    for core_name in (
        "terminal",
        "read_file",
        "write_file",
        "patch",
        "search_files",
        "process_manage",
        "execute_code",
        "browser_exec",
        "computer_use",
    ):
        defs.append(_tool_def(core_name, f"Core {core_name} tool"))
    if include_connectors:
        defs.append(_tool_def("manage_connections", "Manage hosted app connections."))
    return defs


def test_bridge_tool_specs_are_compact():
    specs = {name: (desc, params) for name, desc, params in tools._tool_specs()}
    for name in ("tool_search", "tool_describe", "tool_call"):
        assert name in specs
        desc, params = specs[name]
        encoded = json.dumps({"description": desc, "parameters": params}, ensure_ascii=False)
        assert len(encoded.encode("utf-8")) < 1200, f"{name} spec exceeded 1.2 KB: {len(encoded)}"
    assert specs["tool_search"][1]["required"] == ["queries"]
    assert specs["tool_describe"][1]["required"] == ["names"]
    assert specs["tool_call"][1]["required"] == ["calls"]


def test_tool_search_mcp_happy_path_wildcards_and_context(monkeypatch, _mcp_bridge_tools):
    seen = {}

    def _fake_defs(enabled_toolsets=None, disabled_toolsets=None, **kwargs):
        seen["probe"] = _PROBE.get()
        seen["kwargs"] = dict(kwargs)
        return _synthetic_session_defs(enabled_toolsets, disabled_toolsets)

    monkeypatch.setattr("tools.schemas.get_tool_definitions", _fake_defs)
    agent = _Agent("sess-mcp")

    def _turn():
        _PROBE.set("turn-search")
        return issue_lease(agent, turn_id="turn-1", host_id="stdio", project="proj", cwd="/work")

    lease = contextvars.copy_context().run(_turn)

    # Keyword search returns MCP matches + available_sources, never core tools.
    body = _body(invoke_session_tool("tool_search", {"queries": ["tracker issues"]}, lease))
    assert seen["probe"] == "turn-search"
    assert _PROBE.get() == "driver"
    assert seen["kwargs"]["quiet_mode"] is True
    assert seen["kwargs"]["skip_tool_search_assembly"] is True
    assert body["available_sources"] == [
        {"name": "mail", "tool_count": 1},
        {"name": "tracker", "tool_count": 2},
    ]
    assert body["total_available"] == 3
    matches = body["results"][0]["matches"]
    assert "mcp__tracker__list_issues" in matches
    assert all(name.startswith("mcp__") for name in body["tools"])

    # Searching for core/harness tools returns zero matches and never exposes them.
    core_search = _body(invoke_session_tool("tool_search", {"queries": ["terminal", "browser_exec"]}, lease))
    assert core_search["tools"] == {}
    assert core_search["available_sources"] == [
        {"name": "mail", "tool_count": 1},
        {"name": "tracker", "tool_count": 2},
    ]

    # Wildcard / list queries return available_sources cleanly.
    for wildcard in ("*", "list"):
        listed = _body(invoke_session_tool("tool_search", {"queries": [wildcard]}, lease))
        assert listed["available_sources"] == [
            {"name": "mail", "tool_count": 1},
            {"name": "tracker", "tool_count": 2},
        ]
        assert listed["total_available"] == 3
        assert listed["tools"] == {}
        assert listed["results"][0]["available_sources"] == listed["available_sources"]


def test_tool_describe_mcp_and_refuses_non_mcp(monkeypatch, _mcp_bridge_tools):
    monkeypatch.setattr(
        "tools.schemas.get_tool_definitions",
        lambda enabled_toolsets=None, disabled_toolsets=None, **kw: _synthetic_session_defs(
            enabled_toolsets, disabled_toolsets, include_connectors=True,
        ),
    )
    _agent, lease = _lease()
    body = _body(invoke_session_tool(
        "tool_describe",
        {
            "names": [
                "mcp__tracker__create_issue",
                "terminal",
                "read_file",
                "browser_exec",
                "computer_use",
                "execute_code",
                "manage_connections",
            ]
        },
        lease,
    ))
    assert list(body["tools"].keys()) == ["mcp__tracker__create_issue"]
    assert body["tools"]["mcp__tracker__create_issue"]["parameters"]["required"] == ["title"]
    for forbidden in ("terminal", "read_file", "browser_exec", "computer_use", "execute_code", "manage_connections"):
        assert forbidden not in body["tools"]
        assert forbidden in body["errors"]


def test_tool_call_mcp_happy_path_and_batch(monkeypatch, _mcp_bridge_tools):
    monkeypatch.setattr(
        "tools.schemas.get_tool_definitions",
        lambda enabled_toolsets=None, disabled_toolsets=None, **kw: _synthetic_session_defs(
            enabled_toolsets, disabled_toolsets,
        ),
    )
    dispatched = []

    def _fake_handle(name, arguments, **kwargs):
        dispatched.append({
            "name": name,
            "arguments": dict(arguments),
            "kwargs": dict(kwargs),
            "probe": _PROBE.get(),
        })
        return json.dumps({"dispatched": name, "args": arguments})

    monkeypatch.setattr("tools.calls.handle_function_call", _fake_handle)
    agent = _Agent("sess-call")
    agent.enabled_toolsets = ["mcp-tracker", "mcp-mail"]
    agent.disabled_toolsets = []

    def _turn():
        _PROBE.set("turn-call")
        return issue_lease(agent, turn_id="turn-42", host_id="stdio", project="proj", cwd="/work")

    lease = contextvars.copy_context().run(_turn)
    body = _body(invoke_session_tool(
        "tool_call",
        {
            "calls": [
                {"name": "mcp__tracker__list_issues", "arguments": {"state": "open", "limit": 5}},
                {"name": "mcp__mail__search_messages", "arguments": {"query": "invoice"}},
            ]
        },
        lease,
    ))
    assert body["ok"] is True
    assert len(body["results"]) == 2
    assert body["results"][0] == {
        "index": 0,
        "name": "mcp__tracker__list_issues",
        "ok": True,
        "result": {"dispatched": "mcp__tracker__list_issues", "args": {"state": "open", "limit": 5}},
    }
    assert body["results"][1]["ok"] is True
    assert body["results"][1]["name"] == "mcp__mail__search_messages"
    assert len(dispatched) == 2
    assert dispatched[0]["probe"] == "turn-call"
    assert dispatched[0]["kwargs"]["session_id"] == "sess-call"
    assert dispatched[0]["kwargs"]["turn_id"] == "turn-42"
    assert dispatched[0]["kwargs"]["enabled_toolsets"] == ["mcp-tracker", "mcp-mail"]
    assert dispatched[0]["kwargs"]["disabled_toolsets"] == []


def test_tool_call_validates_schema_before_dispatch(monkeypatch, _mcp_bridge_tools):
    monkeypatch.setattr(
        "tools.schemas.get_tool_definitions",
        lambda enabled_toolsets=None, disabled_toolsets=None, **kw: _synthetic_session_defs(
            enabled_toolsets, disabled_toolsets,
        ),
    )
    dispatched = []
    monkeypatch.setattr(
        "tools.calls.handle_function_call",
        lambda name, arguments, **kw: dispatched.append((name, arguments)) or "{}",
    )
    _agent, lease = _lease()

    # Missing required field `title` -> rejected before dispatch.
    missing = _body(invoke_session_tool(
        "tool_call",
        {"calls": [{"name": "mcp__tracker__create_issue", "arguments": {"priority": 1}}]},
        lease,
    ))
    assert missing["ok"] is False
    assert dispatched == []
    entry = missing["results"][0]
    assert entry["ok"] is False
    assert entry["constraint"] == "required"
    assert "title" in entry["error"]
    assert "parameters" in entry

    # Wrong type for `priority` -> rejected before dispatch.
    bad_type = _body(invoke_session_tool(
        "tool_call",
        {"calls": [{"name": "mcp__tracker__create_issue", "arguments": {"title": "Bug", "priority": "high"}}]},
        lease,
    ))
    assert bad_type["ok"] is False
    assert dispatched == []
    assert bad_type["results"][0]["ok"] is False
    assert bad_type["results"][0]["constraint"] == "type"


def test_tool_call_refuses_core_browser_and_non_mcp_tools(monkeypatch, _mcp_bridge_tools):
    monkeypatch.setattr(
        "tools.schemas.get_tool_definitions",
        lambda enabled_toolsets=None, disabled_toolsets=None, **kw: _synthetic_session_defs(
            enabled_toolsets, disabled_toolsets, include_connectors=True,
        ),
    )
    dispatched = []
    monkeypatch.setattr(
        "tools.calls.handle_function_call",
        lambda name, arguments, **kw: dispatched.append(name) or json.dumps({"ok": True}),
    )
    _agent, lease = _lease()

    forbidden = [
        "terminal",
        "read_file",
        "write_file",
        "patch",
        "search_files",
        "process_manage",
        "execute_code",
        "browser_exec",
        "computer_use",
        "manage_connections",
    ]
    body = _body(invoke_session_tool(
        "tool_call",
        {"calls": [{"name": name, "arguments": {}} for name in forbidden]},
        lease,
    ))
    assert body["ok"] is False
    assert dispatched == []
    assert all(entry["ok"] is False for entry in body["results"])
    assert all("not an MCP or hosted connector tool" in entry["error"] for entry in body["results"])

    # Mixed batch: valid MCP succeeds while forbidden core tool is refused.
    mixed = _body(invoke_session_tool(
        "tool_call",
        {
            "calls": [
                {"name": "mcp__tracker__list_issues", "arguments": {}},
                {"name": "terminal", "arguments": {"command": "id"}},
            ]
        },
        lease,
    ))
    assert mixed["ok"] is False
    assert dispatched == ["mcp__tracker__list_issues"]
    assert mixed["results"][0]["ok"] is True
    assert mixed["results"][1]["ok"] is False


def test_tool_bridge_respects_disabled_toolsets(monkeypatch, _mcp_bridge_tools):
    monkeypatch.setattr(
        "tools.schemas.get_tool_definitions",
        lambda enabled_toolsets=None, disabled_toolsets=None, **kw: _synthetic_session_defs(
            enabled_toolsets, disabled_toolsets,
        ),
    )
    dispatched = []
    monkeypatch.setattr(
        "tools.calls.handle_function_call",
        lambda name, arguments, **kw: dispatched.append(name) or "{}",
    )
    agent = _Agent("sess-disabled")
    agent.disabled_toolsets = ["mcp-mail"]
    _agent, lease = _lease(agent=agent)

    searched = _body(invoke_session_tool("tool_search", {"queries": ["mail messages"]}, lease))
    assert searched["available_sources"] == [{"name": "tracker", "tool_count": 2}]
    assert "mcp__mail__search_messages" not in searched["tools"]

    described = _body(invoke_session_tool("tool_describe", {"names": ["mcp__mail__search_messages"]}, lease))
    assert described["tools"] == {}
    assert "mcp__mail__search_messages" in described.get("not_found", [])

    called = _body(invoke_session_tool(
        "tool_call",
        {"calls": [{"name": "mcp__mail__search_messages", "arguments": {"query": "hi"}}]},
        lease,
    ))
    assert called["ok"] is False
    assert dispatched == []
    assert "not available in this session" in called["results"][0]["error"]


def test_tool_call_connectors_single_batch_and_out_of_scope(monkeypatch, _mcp_bridge_tools):
    dispatched = []
    monkeypatch.setattr(
        "tools.calls.handle_function_call",
        lambda name, arguments, **kw: dispatched.append((name, arguments)) or json.dumps({"response": {"ok": name}}),
    )

    # Connectors disabled -> refused without dispatch.
    monkeypatch.setattr(
        "tools.schemas.get_tool_definitions",
        lambda enabled_toolsets=None, disabled_toolsets=None, **kw: _synthetic_session_defs(
            enabled_toolsets, disabled_toolsets, include_connectors=False,
        ),
    )
    _agent, lease = _lease()
    denied = _body(invoke_session_tool(
        "tool_call",
        {"calls": [{"name": "connectors__mail__list", "arguments": {}}]},
        lease,
    ))
    assert denied["ok"] is False
    assert dispatched == []
    assert "not available" in denied["results"][0]["error"]

    # Connectors enabled -> single and batch connector calls dispatch cleanly.
    monkeypatch.setattr(
        "tools.schemas.get_tool_definitions",
        lambda enabled_toolsets=None, disabled_toolsets=None, **kw: _synthetic_session_defs(
            enabled_toolsets, disabled_toolsets, include_connectors=True,
        ),
    )
    batch = _body(invoke_session_tool(
        "tool_call",
        {
            "calls": [
                {"name": "connectors__mail__list", "arguments": {"limit": 2}},
                {"name": "connectors__calendar__events", "arguments": {"days": 3}},
            ]
        },
        lease,
    ))
    assert batch["ok"] is True
    assert len(dispatched) == 2
    assert dispatched[0] == ("connectors__mail__list", {"limit": 2})
    assert dispatched[1] == ("connectors__calendar__events", {"days": 3})

    # Malformed connector name is refused without dispatch.
    bad = _body(invoke_session_tool(
        "tool_call",
        {"calls": [{"name": "connectors__malformed", "arguments": {}}]},
        lease,
    ))
    assert bad["ok"] is False
    assert len(dispatched) == 2


def test_tool_bridge_dead_agent_and_invalid_arguments():
    import gc

    agent = _Agent("sess-dead")
    _a, lease = _lease(agent=agent)
    del agent, _a
    gc.collect()
    assert lease.agent_ref() is None

    assert _body(invoke_session_tool("tool_search", {"queries": ["*"]}, lease)) == {
        "error": "lease_rejected",
        "tool": "tool_search",
    }
    assert _body(invoke_session_tool("tool_describe", {"names": ["mcp__x__y"]}, lease)) == {
        "error": "lease_rejected",
        "tool": "tool_describe",
    }
    assert _body(invoke_session_tool("tool_call", {"calls": [{"name": "mcp__x__y", "arguments": {}}]}, lease)) == {
        "error": "lease_rejected",
        "tool": "tool_call",
    }

    _live, live_lease = _lease()
    assert _body(invoke_session_tool("tool_search", {"queries": []}, live_lease)) == {
        "error": "invalid_arguments",
        "tool": "tool_search",
        "key": "queries",
    }
    assert _body(invoke_session_tool("tool_search", {"queries": ["x"], "limit": True}, live_lease)) == {
        "error": "invalid_arguments",
        "tool": "tool_search",
        "key": "limit",
    }
    assert _body(invoke_session_tool("tool_describe", {"names": []}, live_lease)) == {
        "error": "invalid_arguments",
        "tool": "tool_describe",
        "key": "names",
    }
    assert _body(invoke_session_tool("tool_call", {"calls": []}, live_lease)) == {
        "error": "invalid_arguments",
        "tool": "tool_call",
        "key": "calls",
    }
    bad_secret_call = _body(invoke_session_tool(
        "tool_call",
        {"calls": [{"name": "mcp__x__y", "arguments": _SECRET}]},
        live_lease,
    ))
    assert bad_secret_call == {
        "error": "invalid_arguments",
        "tool": "tool_call",
        "key": "calls[0].arguments",
    }
    assert _SECRET not in json.dumps(bad_secret_call)


def test_harness_tool_summary_stripped_for_session_tools_and_checked_for_secrets():
    prepared, err = tools._prepare(
        "tool_search",
        {"queries": ["linear list issues"], "limit": 3, "toolSummary": "Search Linear tools"},
    )
    assert err is None
    assert prepared == {"queries": ["linear list issues"], "limit": 3}

    # Explicit None toolSummary is also stripped while preserving legitimate args.
    prepared_none, err_none = tools._prepare(
        "tool_search",
        {"queries": ["linear"], "toolSummary": None},
    )
    assert err_none is None
    assert prepared_none == {"queries": ["linear"]}

    # Unrelated unknown arguments remain rejected after metadata removal.
    _, unknown_err = tools._prepare(
        "tool_search",
        {"queries": ["linear"], "toolSummary": "Search", "extra_bad": 1},
    )
    assert _body(unknown_err) == {
        "error": "invalid_arguments",
        "tool": "tool_search",
        "key": "extra_bad",
    }

    # Non-string toolSummary is rejected by allowlist.
    for bad_val in ({"nested": 1}, ["x"], 42, True):
        _, bad_type_err = tools._prepare(
            "tool_search",
            {"queries": ["linear"], "toolSummary": bad_val},
        )
        assert _body(bad_type_err) == {
            "error": "invalid_arguments",
            "tool": "tool_search",
            "key": "toolSummary",
        }

    # All session_question_* tools accept harmless str/None toolSummary and refuse secrets inside it.
    for tool_name, base_args in (
        ("session_question_register", {"questions": [{"question": "Continue?"}]}),
        ("session_question_resolve", {"question_id": "q-1"}),
        ("session_question_withdraw", {"question_id": "q-1"}),
    ):
        ok_args, ok_err = tools._prepare(
            tool_name,
            {**base_args, "toolSummary": "Handle session question"},
        )
        assert ok_err is None
        assert ok_args == base_args

        ok_none, ok_none_err = tools._prepare(
            tool_name,
            {**base_args, "toolSummary": None},
        )
        assert ok_none_err is None
        assert ok_none == base_args

        _, secret_err = tools._prepare(
            tool_name,
            {**base_args, "toolSummary": _SECRET},
        )
        assert _body(secret_err) == {"error": "secret_refused", "tool": tool_name}


def test_intercom_helpers_prefer_live_hermes_plugins_module_and_fall_back(monkeypatch):
    """Intercom helpers resolve live hermes_plugins.intercom over uninitialized plugins.intercom."""
    import sys
    import types

    from plugins import intercom as fallback_mod
    from plugins.intercom import route as fallback_route

    live_ctx = SimpleNamespace(name="live-plugin-ctx")
    fallback_ctx = SimpleNamespace(name="fallback-plugin-ctx")
    calls: list[tuple[str, Any]] = []

    live_mod = types.ModuleType("hermes_plugins.intercom")
    live_mod._runtime = {"ctx": live_ctx}
    live_mod.handle = lambda args, session_id=None: (
        calls.append(("live_handle", (dict(args), session_id))) or json.dumps({"ok": True, "via": "live"})
    )
    live_mod._schema = fallback_mod._schema

    live_route = types.ModuleType("hermes_plugins.intercom.route")
    live_route.send = lambda sender, to, message, **kwargs: (
        calls.append(("live_send", (sender, to, message, kwargs.get("ctx"))))
        or {"ok": True, "message_id": "live-1"}
    )

    monkeypatch.setitem(fallback_mod._runtime, "ctx", None)
    monkeypatch.setattr(
        fallback_mod,
        "handle",
        lambda args, session_id=None: (
            calls.append(("fallback_handle", (dict(args), session_id)))
            or json.dumps({"ok": True, "via": "fallback"})
        ),
    )
    monkeypatch.setattr(
        fallback_route,
        "send",
        lambda sender, to, message, **kwargs: (
            calls.append(("fallback_send", (sender, to, message, kwargs.get("ctx"))))
            or {"ok": True, "message_id": "fallback-1"}
        ),
    )

    # With hermes_plugins.intercom live in sys.modules, it wins over plugins.intercom.
    monkeypatch.setitem(sys.modules, "hermes_plugins.intercom", live_mod)
    monkeypatch.setitem(sys.modules, "hermes_plugins.intercom.route", live_route)

    assert tools._intercom_plugin() is live_mod
    assert tools._intercom_ctx() is live_ctx
    assert json.loads(tools._intercom_handle({"action": "list"}, session_id="s-live")) == {
        "ok": True,
        "via": "live",
    }
    assert tools._intercom_send("s-live", "bob", "hi", ctx=tools._intercom_ctx()) == {
        "ok": True,
        "message_id": "live-1",
    }
    assert calls == [
        ("live_handle", ({"action": "list"}, "s-live")),
        ("live_send", ("s-live", "bob", "hi", live_ctx)),
    ]

    # When hermes_plugins.intercom is absent, helpers fall back to plugins.intercom.
    calls.clear()
    monkeypatch.delitem(sys.modules, "hermes_plugins.intercom", raising=False)
    monkeypatch.delitem(sys.modules, "hermes_plugins.intercom.route", raising=False)
    monkeypatch.setitem(fallback_mod._runtime, "ctx", fallback_ctx)

    assert tools._intercom_plugin() is fallback_mod
    assert tools._intercom_ctx() is fallback_ctx
    assert json.loads(tools._intercom_handle({"action": "list"}, session_id="s-fb")) == {
        "ok": True,
        "via": "fallback",
    }
    assert tools._intercom_send("s-fb", "bob", "hi", ctx=tools._intercom_ctx()) == {
        "ok": True,
        "message_id": "fallback-1",
    }
    assert calls == [
        ("fallback_handle", ({"action": "list"}, "s-fb")),
        ("fallback_send", ("s-fb", "bob", "hi", fallback_ctx)),
    ]


def test_plugin_picks_up_hot_reloaded_module_from_sys_modules(monkeypatch):
    """_plugin() replaces a stale _PLUGINS cache entry when sys.modules holds a reloaded module."""
    import sys
    import types

    slug = "hot-reload-test"
    mod_name = "hermes_plugins.hot_reload_test"

    stale = types.ModuleType(mod_name)
    stale.__file__ = "/fake/plugins/hot-reload-test/__init__.py"
    stale.generation = 1

    fresh = types.ModuleType(mod_name)
    fresh.__file__ = "/fake/plugins/hot-reload-test/__init__.py"
    fresh.generation = 2

    monkeypatch.setitem(sys.modules, mod_name, stale)
    try:
        assert tools._plugin(slug) is stale
        assert tools._PLUGINS[slug] is stale

        # Simulate PluginManager.discover_and_load(force=True) replacing sys.modules[mod_name].
        monkeypatch.setitem(sys.modules, mod_name, fresh)

        resolved = tools._plugin(slug)
        assert resolved is fresh
        assert resolved.generation == 2
        assert tools._PLUGINS[slug] is fresh
    finally:
        tools._PLUGINS.pop(slug, None)


def _bind_turn_origin(origin):
    from gateway.session_context import _SESSION_TURN_EVENT

    _SESSION_TURN_EVENT.set(SimpleNamespace(turn_origin=lambda: origin))
    _PROBE.set("turn-value")


def _operator_record(session_id):
    return SimpleNamespace(
        source="cli", chat_type="dm", lineage_kind=None, model_config={}
    )


def test_delegation_result_operator_lease_may_create_session_only(monkeypatch):
    """A delegation-result wake stays oneshot, except create_session for an operator."""
    calls = []

    def _require(session_id, allow_delegation_result=False):
        calls.append(("require", session_id, allow_delegation_result, _PROBE.get()))
        return None if allow_delegation_result else "blocked"

    def _handle(args, session_id=None, **kwargs):
        calls.append(("handle", args.get("action"), session_id, _PROBE.get()))
        return json.dumps({"ok": True, "action": args.get("action"), "session_id": session_id})

    monkeypatch.setattr(tools, "_require_operator", _require)
    monkeypatch.setattr(tools, "_handle_session_role", _handle)
    monkeypatch.setattr(
        tools,
        "_cronjob_handler",
        lambda *args, **kwargs: calls.append("cron") or json.dumps({"ok": True}),
    )
    monkeypatch.setattr(scope, "_lookup_session", _operator_record)

    _agent, lease = _lease(kind_setup=lambda: _bind_turn_origin("delegation_result"), session_id="sess-op")
    assert lease.caller_kind == "oneshot"
    assert scope.CALLER_KINDS == frozenset({"operator", "subagent", "fork", "cron", "oneshot"})
    opened = _body(invoke_session_tool(
        "session_role",
        {"action": "create_session", "name": "reviewer", "title": "T", "session_id": "spoof"},
        lease,
    ))
    assert opened["ok"] is True
    assert opened["session_id"] == "sess-op"
    assert ("handle", "create_session", "sess-op", "turn-value") in calls
    assert ("require", "sess-op", True, "turn-value") in calls
    for action in ("write", "set", "clear"):
        refused = _body(invoke_session_tool("session_role", {"action": action, "name": "role"}, lease))
        assert refused == {"error": "caller_forbidden", "tool": "session_role"}
    cron = _body(invoke_session_tool("cronjob_manage", {"action": "list"}, lease))
    assert cron == {"error": "caller_forbidden", "tool": "cronjob_manage"}
    secret = _body(invoke_session_tool(
        "secret_capture",
        {"kind": "secret_env", "name": "TOKEN", "question": "paste it"},
        lease,
    ))
    assert secret["error"] == "caller_forbidden"
    assert secret["tool"] == "secret_capture"
    assert "cron" not in calls
    assert [item for item in calls if item[0] == "handle"] == [
        ("handle", "create_session", "sess-op", "turn-value")
    ]
    assert lease.delegation_result_operator is True


def test_http_front_reuses_the_stdio_session_role_gate():
    """Local HTTP and stdio share invoke_session_tool, so the gate is one function."""
    from pathlib import Path

    import agent.transports.hermes_tools_http as http

    source = Path(http.__file__).read_text(encoding="utf-8")
    assert "def _session_role" not in source
    assert "invoke_session_tool" in source


def test_other_wake_origins_keep_create_session_closed(monkeypatch):
    calls = []
    monkeypatch.setattr(scope, "_lookup_session", _operator_record)
    monkeypatch.setattr(
        tools,
        "_handle_session_role",
        lambda *args, **kwargs: calls.append("handle") or "{}",
    )
    monkeypatch.setattr(
        tools,
        "_require_operator",
        lambda *args, **kwargs: calls.append("require") or None,
    )
    for origin in ("process_notification", "kanban_wake", "future_wake", "Delegation_Result", ""):
        _agent, lease = _lease(
            kind_setup=lambda origin=origin: _bind_turn_origin(origin),
            session_id="sess-op",
        )
        assert lease.caller_kind == "oneshot"
        assert lease.delegation_result_operator is False
        refused = _body(invoke_session_tool(
            "session_role",
            {"action": "create_session", "name": "reviewer", "title": "T"},
            lease,
        ))
        assert refused == {"error": "caller_forbidden", "tool": "session_role"}
    assert calls == []


def test_delegation_result_flag_stays_false_for_non_operator_context(monkeypatch):
    lookups = []

    def _lookup(session_id):
        lookups.append(session_id)
        return _operator_record(session_id)

    monkeypatch.setattr(scope, "_lookup_session", _lookup)

    def _issue(setup, session_id="sess-op"):
        _agent, lease = _lease(kind_setup=setup, session_id=session_id)
        assert lease.delegation_result_operator is False
        refused = _body(invoke_session_tool(
            "session_role",
            {"action": "create_session", "name": "reviewer"},
            lease,
        ))
        assert refused["error"] == "caller_forbidden"
        return lease

    def _child():
        from agent.delegation_context import _DELEGATED_CHILD_CONTEXT

        _bind_turn_origin("delegation_result")
        _DELEGATED_CHILD_CONTEXT.set(True)

    def _fork():
        from agent.turn_facade import _FORK_ORIGIN

        _bind_turn_origin("delegation_result")
        _FORK_ORIGIN.set("plugin_fork:demo")

    def _cron_exec():
        from cron.execution_identity import CronExecution, _BoundCronExecution, _CURRENT
        from hermes_constants import hermes_home_key

        _bind_turn_origin("delegation_result")
        execution = CronExecution("job", "name", "exec", "builtin", None, None, "default")
        _CURRENT.set(_BoundCronExecution(execution, {}, hermes_home_key()))

    def _source(name):
        def _setup():
            _bind_turn_origin("delegation_result")
            _set_source(name)
        return _setup

    _issue(_child)
    _issue(_fork)
    _issue(_cron_exec)
    for source in ("kanban", "tool", "oneshot", "a2a"):
        _issue(_source(source))

    depth = _Agent("sess-op")
    depth._delegate_depth = 1
    _agent, lease = _lease(depth, kind_setup=lambda: _bind_turn_origin("delegation_result"))
    assert lease.caller_kind == "subagent"
    assert lease.delegation_result_operator is False

    fork_agent = _Agent("sess-op")
    fork_agent._persist_disabled = True
    _agent, lease = _lease(fork_agent, kind_setup=lambda: _bind_turn_origin("delegation_result"))
    assert lease.caller_kind == "fork"
    assert lease.delegation_result_operator is False

    cron_agent = _Agent("sess-op")
    cron_agent.platform = "cron"
    _agent, lease = _lease(cron_agent, kind_setup=lambda: _bind_turn_origin("delegation_result"))
    assert lease.caller_kind == "cron"
    assert lease.delegation_result_operator is False

    oneshot = _Agent("sess-op")
    oneshot._oneshot_session = True
    _agent, lease = _lease(oneshot, kind_setup=lambda: _bind_turn_origin("delegation_result"))
    assert lease.caller_kind == "oneshot"
    assert lease.delegation_result_operator is False

    _agent, lease = _lease(
        kind_setup=lambda: _bind_turn_origin("delegation_result"),
        session_id="   ",
    )
    assert lease.delegation_result_operator is False
    assert lookups == []


def test_delegation_result_flag_stays_false_for_non_operator_records(monkeypatch):
    from persistence.conversation.sessions import SessionLineageKind

    calls = []
    monkeypatch.setattr(
        tools,
        "_handle_session_role",
        lambda *args, **kwargs: calls.append("handle") or "{}",
    )
    records = [
        SimpleNamespace(source="subagent", chat_type="dm", lineage_kind=None, model_config={}),
        SimpleNamespace(
            source="cli",
            chat_type="dm",
            lineage_kind=SessionLineageKind.DELEGATE,
            model_config={},
        ),
        SimpleNamespace(
            source="cli",
            chat_type="dm",
            lineage_kind=None,
            model_config={"_delegate_from": "parent"},
        ),
        SimpleNamespace(source="cron", chat_type="dm", lineage_kind=None, model_config={}),
        SimpleNamespace(source="kanban", chat_type="dm", lineage_kind=None, model_config={}),
        SimpleNamespace(source="tool", chat_type="dm", lineage_kind=None, model_config={}),
        SimpleNamespace(source="oneshot", chat_type="dm", lineage_kind=None, model_config={}),
        SimpleNamespace(source="a2a", chat_type="dm", lineage_kind=None, model_config={}),
        SimpleNamespace(source="webhook", chat_type="dm", lineage_kind=None, model_config={}),
        SimpleNamespace(source="cli", chat_type="group", lineage_kind=None, model_config={}),
        SimpleNamespace(source="cli", chat_type="channel", lineage_kind=None, model_config={}),
    ]
    for record in records:
        monkeypatch.setattr(scope, "_lookup_session", lambda session_id, record=record: record)
        _agent, lease = _lease(
            kind_setup=lambda: _bind_turn_origin("delegation_result"),
            session_id="sess-op",
        )
        assert lease.caller_kind == "oneshot"
        assert lease.delegation_result_operator is False
        refused = _body(invoke_session_tool(
            "session_role",
            {"action": "create_session", "name": "reviewer"},
            lease,
        ))
        assert refused == {"error": "caller_forbidden", "tool": "session_role"}
    assert calls == []


def test_delegation_result_probe_and_database_errors_fail_closed(monkeypatch):
    lookups = []

    def _lookup(session_id):
        lookups.append(session_id)
        raise RuntimeError("db down")

    monkeypatch.setattr(scope, "_lookup_session", _lookup)
    _agent, lease = _lease(
        kind_setup=lambda: _bind_turn_origin("delegation_result"),
        session_id="sess-op",
    )
    assert lease.caller_kind == "oneshot"
    assert lease.delegation_result_operator is False
    refused = _body(invoke_session_tool(
        "session_role", {"action": "create_session", "name": "reviewer"}, lease
    ))
    assert refused == {"error": "caller_forbidden", "tool": "session_role"}
    assert "db down" not in json.dumps(refused)
    assert lookups == ["sess-op"]

    def _boom():
        raise RuntimeError("probe secret")

    monkeypatch.setattr("hermes_cli.plugin_session.turn_origin", _boom)
    _agent, lease = _lease(session_id="sess-op")
    assert lease.caller_kind == "oneshot"
    assert lease.delegation_result_operator is False


def test_create_session_rechecks_require_operator_even_when_the_flag_is_set(monkeypatch):
    calls = []

    def _require(session_id, allow_delegation_result=False):
        calls.append((session_id, allow_delegation_result))
        return "blocked"

    monkeypatch.setattr(tools, "_require_operator", _require)
    monkeypatch.setattr(
        tools,
        "_handle_session_role",
        lambda *args, **kwargs: calls.append("handle") or "{}",
    )
    _agent, lease = _lease(session_id="sess-op")
    lease.caller_kind = "oneshot"
    lease.delegation_result_operator = True
    refused = _body(invoke_session_tool(
        "session_role", {"action": "create_session", "name": "reviewer"}, lease
    ))
    assert refused == {"error": "caller_forbidden", "tool": "session_role"}
    write = _body(invoke_session_tool(
        "session_role", {"action": "write", "name": "role", "content": "x"}, lease
    ))
    assert write == {"error": "caller_forbidden", "tool": "session_role"}
    assert calls == [("sess-op", True)]


def test_missing_operator_row_leaves_the_delegation_flag_false(monkeypatch):
    calls = []
    monkeypatch.setattr(scope, "_lookup_session", lambda session_id: None)

    def _require(session_id, allow_delegation_result=False):
        calls.append(allow_delegation_result)
        return None if allow_delegation_result else "blocked"

    monkeypatch.setattr(tools, "_require_operator", _require)
    monkeypatch.setattr(
        tools,
        "_handle_session_role",
        lambda args, session_id=None, **kwargs: calls.append("handle")
        or json.dumps({"ok": True, "session_id": session_id}),
    )
    _agent, lease = _lease(
        kind_setup=lambda: _bind_turn_origin("delegation_result"),
        session_id="sess-op",
    )
    assert lease.caller_kind == "oneshot"
    assert lease.delegation_result_operator is False
    refused = _body(invoke_session_tool(
        "session_role", {"action": "create_session", "name": "reviewer"}, lease
    ))
    assert refused == {"error": "caller_forbidden", "tool": "session_role"}
    assert calls == []


@pytest.mark.parametrize("chat_type", ["dm", "private"])
def test_direct_chats_set_the_delegation_flag(monkeypatch, chat_type):
    monkeypatch.setattr(
        scope,
        "_lookup_session",
        lambda session_id: SimpleNamespace(
            source="cli", chat_type=chat_type, lineage_kind=None, model_config={}
        ),
    )
    _agent, lease = _lease(
        kind_setup=lambda: _bind_turn_origin("delegation_result"),
        session_id="sess-op",
    )
    assert lease.caller_kind == "oneshot"
    assert lease.delegation_result_operator is True


@pytest.mark.parametrize("chat_type", [None, "", "group"])
def test_non_direct_chats_leave_the_delegation_flag_false(monkeypatch, chat_type):
    monkeypatch.setattr(
        scope,
        "_lookup_session",
        lambda session_id: SimpleNamespace(
            source="cli", chat_type=chat_type, lineage_kind=None, model_config={}
        ),
    )
    monkeypatch.setattr(
        tools,
        "_handle_session_role",
        lambda *args, **kwargs: json.dumps({"ok": True}),
    )
    _agent, lease = _lease(
        kind_setup=lambda: _bind_turn_origin("delegation_result"),
        session_id="sess-op",
    )
    assert lease.caller_kind == "oneshot"
    assert lease.delegation_result_operator is False
    refused = _body(invoke_session_tool(
        "session_role", {"action": "create_session", "name": "reviewer"}, lease
    ))
    assert refused == {"error": "caller_forbidden", "tool": "session_role"}


def test_delegation_result_create_rejects_a_non_oneshot_caller(monkeypatch):
    calls = []
    monkeypatch.setattr(
        tools,
        "_require_operator",
        lambda session_id, allow_delegation_result=False: calls.append(
            (session_id, allow_delegation_result)
        )
        or None,
    )
    monkeypatch.setattr(
        tools,
        "_handle_session_role",
        lambda *args, **kwargs: calls.append("handle") or json.dumps({"ok": True}),
    )
    for kind in ("delegate", "cron"):
        _agent, lease = _lease(session_id="sess-op")
        lease.caller_kind = kind
        lease.delegation_result_operator = True
        assert tools._delegation_result_create_allowed(lease) is False
        refused = _body(invoke_session_tool(
            "session_role", {"action": "create_session", "name": "reviewer"}, lease
        ))
        assert refused == {"error": "caller_forbidden", "tool": "session_role"}
    assert "handle" not in calls
    _agent, allowed = _lease(session_id="sess-op")
    allowed.caller_kind = "oneshot"
    allowed.delegation_result_operator = True
    assert tools._delegation_result_create_allowed(allowed) is True


def test_live_require_operator_rechecks_lease_context_and_record(monkeypatch):
    """The adapter's opt-in calls the installed gate inside the lease context."""
    import importlib.util
    import sys
    import types
    from pathlib import Path

    from hermes_cli.plugins import LoadedPlugin, get_plugin_manager
    from hermes_cli.plugins_manifest import PluginManifest
    from hermes_constants import get_hermes_home
    from persistence.conversation.sessions import NewSession
    from persistence_assembly import open_persistence, profile_scope

    plugin_dir = Path(tools.__file__).resolve().parents[2] / "plugins" / "session-roles"
    name = "hermes_plugins.session_roles_delegation_wake"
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
    assert spec is not None and spec.loader is not None
    installed = importlib.util.module_from_spec(spec)
    installed.__package__ = name
    installed.__path__ = [str(plugin_dir)]
    sys.modules[name] = installed
    spec.loader.exec_module(installed)
    installed.tool.install(None)

    calls = []
    monkeypatch.setattr(
        tools,
        "_handle_session_role",
        lambda args, session_id=None, **kwargs: calls.append(session_id) or json.dumps({"ok": True}),
    )
    monkeypatch.setattr(scope, "_lookup_session", _REAL_SESSION_LOOKUP)
    manager = get_plugin_manager()
    previous = manager._plugins.get("session-roles")
    manager._plugins["session-roles"] = LoadedPlugin(
        manifest=PluginManifest(name="session-roles"),
        module=installed,
        enabled=True,
    )
    try:
        database = open_persistence(profile_scope(home=get_hermes_home()), eager=True)
        try:
            database.sessions.create(
                NewSession(session_id="sess-live", source="cli", chat_type="dm")
            )
            database.sessions.create(
                NewSession(session_id="sess-group", source="cli", chat_type="group")
            )
        finally:
            database.close()
        _agent, lease = _lease(
            kind_setup=lambda: _bind_turn_origin("delegation_result"),
            session_id="sess-live",
        )
        assert lease.caller_kind == "oneshot"
        assert lease.delegation_result_operator is True
        opened = _body(invoke_session_tool(
            "session_role", {"action": "create_session", "name": "reviewer"}, lease
        ))
        assert opened["ok"] is True
        assert calls == ["sess-live"]

        calls.clear()
        _agent, missing = _lease(
            kind_setup=lambda: _bind_turn_origin("delegation_result"),
            session_id="sess-missing",
        )
        assert missing.delegation_result_operator is False
        refused = _body(invoke_session_tool(
            "session_role", {"action": "create_session", "name": "reviewer"}, missing
        ))
        assert refused == {"error": "caller_forbidden", "tool": "session_role"}
        assert calls == []
        missing.delegation_result_operator = True
        refused = _body(invoke_session_tool(
            "session_role", {"action": "create_session", "name": "reviewer"}, missing
        ))
        assert refused == {"error": "caller_forbidden", "tool": "session_role"}
        assert calls == []

        calls.clear()
        _agent, notified = _lease(
            kind_setup=lambda: _bind_turn_origin("process_notification"),
            session_id="sess-live",
        )
        notified.delegation_result_operator = True
        refused = _body(invoke_session_tool(
            "session_role", {"action": "create_session", "name": "reviewer"}, notified
        ))
        assert refused == {"error": "caller_forbidden", "tool": "session_role"}
        assert calls == []

        calls.clear()
        _agent, grouped = _lease(
            kind_setup=lambda: _bind_turn_origin("delegation_result"),
            session_id="sess-group",
        )
        assert grouped.delegation_result_operator is False
        grouped.delegation_result_operator = True
        refused = _body(invoke_session_tool(
            "session_role", {"action": "create_session", "name": "reviewer"}, grouped
        ))
        assert refused == {"error": "caller_forbidden", "tool": "session_role"}
        assert calls == []
    finally:
        if previous is None:
            manager._plugins.pop("session-roles", None)
        else:
            manager._plugins["session-roles"] = previous
        for loaded in list(sys.modules):
            if loaded.startswith(name):
                del sys.modules[loaded]
