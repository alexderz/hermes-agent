"""Delegated model_policy access: session tool, profile scope and clean refusal."""

from __future__ import annotations

import contextvars
import json
from types import SimpleNamespace

import pytest

import agent.delegated_mcp_scope as scope
import agent.transports.delegated_mcp_tools as tools
from agent.delegated_mcp_scope import issue_lease
from agent.transports.delegated_mcp_tools import invoke_session_tool
from hermes_constants import (
    reset_hermes_home_key_cache,
    reset_hermes_home_override,
    set_hermes_home_override,
)

_POLICY_YAML = """\
version: 1
roles:
  owner:
    provider: hermes-agy
    model: {model}
    pool: agy-gemini
pools:
  agy-gemini:
    status: normal
"""


class _Agent:
    def __init__(self, session_id="sess-1"):
        self.session_id = session_id
        self._current_turn_id = "turn-1"
        self._delegate_depth = 0
        self.platform = None
        self._oneshot_session = None
        self._todo_store = SimpleNamespace(label=session_id)

    def _dispatch_delegate_task(self, function_args):
        return json.dumps({"ok": True})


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


def _lease(agent=None):
    agent = _Agent() if agent is None else agent
    return agent, contextvars.copy_context().run(
        lambda: issue_lease(agent, turn_id="turn-1", host_id="stdio", project="proj", cwd="/work")
    )


def _body(raw):
    return json.loads(raw)


def test_model_policy_is_listed_and_serves_get_and_resolve(tmp_path):
    (tmp_path / "model-policy.yaml").write_text(
        _POLICY_YAML.format(model="gemini-4-neon"), encoding="utf-8")
    specs = {name: params for name, _desc, params in tools._tool_specs()}
    assert "model_policy" in specs
    assert specs["model_policy"]["properties"]["action"]["enum"] == ["get", "resolve"]

    _agent, lease = _lease()
    got = _body(invoke_session_tool("model_policy", {"action": "get"}, lease))
    assert got["ok"] is True
    assert got["present"] is True
    assert got["resolved_roles"]["owner"]["model"] == "gemini-4-neon"

    resolved = _body(invoke_session_tool(
        "model_policy", {"action": "resolve", "role": "owner"}, lease))
    assert resolved["resolved"]["provider"] == "hermes-agy"
    assert resolved["resolved"]["model"] == "gemini-4-neon"
    assert resolved["resolved"]["paused"] is False

    spoofed = _body(invoke_session_tool(
        "model_policy", {"action": "get", "unknown": "x"}, lease))
    assert spoofed == {"error": "invalid_arguments", "tool": "model_policy", "key": "unknown"}


def test_model_policy_reads_the_lease_profile_home(tmp_path):
    host = tmp_path
    profile = host / "profiles" / "work"
    profile.mkdir(parents=True)
    (host / "model-policy.yaml").write_text(
        _POLICY_YAML.format(model="gemini-host"), encoding="utf-8")
    (profile / "model-policy.yaml").write_text(
        _POLICY_YAML.format(model="gemini-profile"), encoding="utf-8")

    _agent, default_lease = _lease()
    default = _body(invoke_session_tool(
        "model_policy", {"action": "resolve", "role": "owner"}, default_lease))
    assert default["resolved"]["model"] == "gemini-host"

    agent = _Agent("sess-profile")

    def _turn():
        token = set_hermes_home_override(profile)
        try:
            return issue_lease(agent, turn_id="turn-1", host_id="stdio", project="proj", cwd="/work")
        finally:
            reset_hermes_home_override(token)

    profile_lease = contextvars.copy_context().run(_turn)
    scoped = _body(invoke_session_tool(
        "model_policy", {"action": "resolve", "role": "owner"}, profile_lease))
    assert scoped["resolved"]["model"] == "gemini-profile"


def test_model_policy_schema_falls_back_without_the_plugin(monkeypatch):
    real = tools._plugin

    def _plugin(slug):
        if slug == "model-routing":
            raise ImportError("model-routing unavailable")
        return real(slug)

    monkeypatch.setattr(tools, "_plugin", _plugin)
    specs = {name: params for name, _desc, params in tools._tool_specs()}
    assert specs["model_policy"]["properties"]["action"]["enum"] == ["get", "resolve"]


def test_model_policy_refuses_cleanly_when_the_plugin_is_unavailable(monkeypatch):
    _agent, lease = _lease()

    def _boom(*_args, **_kwargs):
        raise ImportError("model-routing unavailable")

    monkeypatch.setattr(tools, "_handle_model_policy", _boom)
    body = _body(invoke_session_tool("model_policy", {"action": "get"}, lease))
    assert body == {"error": "unavailable", "tool": "model_policy"}
