"""Profile-scoped inline secret capture gates and delegated question-register refusal hints."""
from __future__ import annotations

import contextvars
import json

import pytest

import agent.delegated_mcp_scope as scope
import agent.transports.delegated_mcp_tools as tools
from agent.delegated_mcp_scope import issue_lease
from agent.runtime_scope import bind_profile_scope
from agent.transports.delegated_mcp_tools import (
    invoke_session_tool,
    is_inline_secret_capture_enabled,
)
from tools.skills_tool import bind_turn_secret_capture

pytestmark = pytest.mark.platforms("posix")


class _Agent:
    def __init__(self, session_id: str = "sess-profile") -> None:
        self.session_id = session_id
        self._current_turn_id = "turn-1"
        self._delegate_depth = 0
        self._persist_disabled = False
        self.platform = None
        self._oneshot_session = None
        self._interrupt_requested = False
        self.api_mode = "delegated"


def _callback(box: dict):
    def callback(name, prompt, metadata=None):
        box["calls"] = box.get("calls", 0) + 1
        return {"success": True, "skipped": True, "reason": "cancelled", "stored_as": name}

    callback.shows_model_provenance = True
    callback.accepts_secret_file = True
    return callback


def _issue_in(home, *, box: dict | None = None, host_id: str = "stdio", turn_id: str = "turn-1"):
    agent = _Agent()
    agent._current_turn_id = turn_id

    def _turn():
        with bind_profile_scope(home, hydrate_secrets=False):
            if box is None:
                return issue_lease(agent, turn_id=turn_id, host_id=host_id, cwd=str(home))
            with bind_turn_secret_capture(_callback(box)):
                return issue_lease(agent, turn_id=turn_id, host_id=host_id, cwd=str(home))

    return agent, contextvars.copy_context().run(_turn)


def _env_args(name: str = "WEATHER_TOKEN") -> dict:
    return {"kind": "secret_env", "name": name, "question": "What is the token for?"}


def test_surface_refused_and_question_hint_read_lease_profile_config(tmp_path, monkeypatch):
    """_surface_refused and question secret refusal read the lease's profile config, not launch home."""
    default_home = tmp_path / "default"
    secondary_home = tmp_path / "profiles" / "secondary"
    default_home.mkdir(parents=True)
    secondary_home.mkdir(parents=True)
    (default_home / "config.yaml").write_text(
        "delegated_mcp:\n  inline_secret_capture: false\n", encoding="utf-8",
    )
    (secondary_home / "config.yaml").write_text(
        "delegated_mcp:\n  inline_secret_capture: true\n", encoding="utf-8",
    )
    monkeypatch.setenv("HERMES_HOME", str(default_home))
    monkeypatch.setattr(scope, "_lookup_session", lambda session_id: None)
    monkeypatch.setattr(tools, "is_inline_secret_capture_enabled", is_inline_secret_capture_enabled)
    tools.reset_secret_capture_limits()

    try:
        box: dict = {}
        _agent, sec_lease = _issue_in(secondary_home, box=box)
        # Ambient home is default_home (flag false), yet lease belongs to secondary_home (flag true).
        refused_q = json.loads(invoke_session_tool(
            "session_question_register",
            {"questions": [{"question": "Token?", "secret_kind": "secret_env"}]},
            sec_lease,
        ))
        assert refused_q["error"] == "invalid_arguments"
        assert refused_q["key"] == "questions[0].secret_kind"
        assert "Call secret_capture" in refused_q["message"]
        assert "plain question" in refused_q["message"]

        cap = json.loads(invoke_session_tool("secret_capture", _env_args(), sec_lease))
        assert cap.get("error") != "caller_forbidden"
        assert box.get("calls") == 1

        # Reverse: launch home true, secondary profile false -> refused on secondary lease.
        (default_home / "config.yaml").write_text(
            "delegated_mcp:\n  inline_secret_capture: true\n", encoding="utf-8",
        )
        (secondary_home / "config.yaml").write_text(
            "delegated_mcp:\n  inline_secret_capture: false\n", encoding="utf-8",
        )
        tools.reset_secret_capture_limits()
        box.clear()
        _agent2, sec_lease_off = _issue_in(secondary_home, box=box, turn_id="turn-2")
        refused_cap = json.loads(invoke_session_tool("secret_capture", _env_args(), sec_lease_off))
        assert refused_cap["error"] == "caller_forbidden"
        assert box.get("calls", 0) == 0

        refused_q_off = json.loads(invoke_session_tool(
            "session_question_register",
            {"questions": [{"question": "Token?", "secret_kind": "secret_env"}]},
            sec_lease_off,
        ))
        assert refused_q_off["error"] == "invalid_arguments"
        assert "out-of-band" in refused_q_off["message"]
        assert "Call secret_capture" not in refused_q_off["message"]
        assert "plain question" in refused_q_off["message"]
    finally:
        tools.reset_secret_capture_limits()
        with scope._LOCK:
            scope._ROWS.clear()


def test_question_secret_refusal_hints_out_of_band_for_non_stdio_or_disabled(tmp_path, monkeypatch):
    """Non-stdio hosts never suggest secret_capture even when the profile flag is enabled."""
    home = tmp_path / "default"
    home.mkdir(parents=True)
    (home / "config.yaml").write_text(
        "delegated_mcp:\n  inline_secret_capture: true\n", encoding="utf-8",
    )
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(scope, "_lookup_session", lambda session_id: None)
    monkeypatch.setattr(tools, "is_inline_secret_capture_enabled", is_inline_secret_capture_enabled)

    try:
        _agent, http_lease = _issue_in(home, host_id="http")
        body = json.loads(invoke_session_tool(
            "session_question_register",
            {"questions": [{"question": "Deploy token?", "secret_kind": "secret_env"}]},
            http_lease,
        ))
        assert body["error"] == "invalid_arguments"
        assert body["key"] == "questions[0].secret_kind"
        assert "out-of-band" in body["message"]
        assert "Call secret_capture" not in body["message"]
        assert "plain question" in body["message"]
    finally:
        with scope._LOCK:
            scope._ROWS.clear()
