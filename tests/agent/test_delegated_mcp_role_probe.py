"""Delegated session_role probe forwards the real cron execution identity."""

from __future__ import annotations

import json
from types import SimpleNamespace

from agent.transports import delegated_mcp_tools as tools


def test_role_probe_uses_cron_execution_identity_and_forwards_probe(monkeypatch):
    from cron.execution_identity import CronExecution, _BoundCronExecution, _CURRENT
    from hermes_constants import hermes_home_key
    from plugins.projects.roles_store import OPERATOR_ONLY
    from plugins.projects.roles_tool import require_operator

    execution = CronExecution("job", "name", "exec", "builtin", None, None, "default")
    token = _CURRENT.set(_BoundCronExecution(execution, {}, hermes_home_key()))
    captured = {}

    def fake_handler(args, session_id=None, probe=None):
        captured["probe"] = probe
        return json.dumps({"ok": True, "session_id": session_id})

    monkeypatch.setattr(
        tools, "_role_plugin", lambda: SimpleNamespace(handle_session_role=fake_handler)
    )
    try:
        result = json.loads(
            tools._handle_session_role({"action": "list"}, session_id="sess-1")
        )
        assert result == {"ok": True, "session_id": "sess-1"}
        probe = captured["probe"]
        assert probe is not None
        assert probe.current_cron_execution() == execution
        assert require_operator("sess-1", probe=probe) == OPERATOR_ONLY
    finally:
        _CURRENT.reset(token)

    legacy_calls = []

    def legacy_handler(args, session_id=None):
        legacy_calls.append(session_id)
        return json.dumps({"ok": True})

    monkeypatch.setattr(
        tools, "_role_plugin", lambda: SimpleNamespace(handle_session_role=legacy_handler)
    )
    assert json.loads(
        tools._handle_session_role({"action": "list"}, session_id="sess-2")
    ) == {"ok": True}
    assert legacy_calls == ["sess-2"]
