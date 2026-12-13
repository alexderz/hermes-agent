"""model_policy belongs to session tools; it is never an HTTP-exposed direct tool."""

from __future__ import annotations

from agent.transports import hermes_tools_http as hth


def test_model_policy_is_a_session_tool_but_not_an_http_tool():
    assert "model_policy" in hth.SESSION_TOOL_ORDER
    assert "model_policy" not in hth.HTTP_EXPOSED_TOOLS
