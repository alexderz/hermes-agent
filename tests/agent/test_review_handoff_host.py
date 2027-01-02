"""Host fork-construction context restore tests (no identity minting or env writes)."""
from __future__ import annotations

import os
from unittest.mock import patch

import pytest

from agent.background_review import build_cache_parity_fork
from gateway.session_context import bound_session_env, reset_session_vars, scoped_current_session_id
from tests.agent.test_background_review_cache_parity import _make_agent_stub, _make_recorder_class


def _minting_agent_class():
    from agent.agent_init_session import _publish_session_id

    base = _make_recorder_class()

    class _MintingRecorder(base):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            # Simulate AIAgent.__init__ publishing a freshly minted session id.
            _publish_session_id("minted-review-session-id")

    return _MintingRecorder


def _fork(agent, write_origin="background_review"):
    import run_agent

    with patch.object(run_agent, "AIAgent", _minting_agent_class()):
        fork, _rt, _routed = build_cache_parity_fork(
            agent, {}, max_iterations=3, write_origin=write_origin,
        )
    return fork


@pytest.mark.parametrize("write_origin", ["background_review", "side_question", "plugin_fork:demo"])
def test_fork_construction_restores_matching_task_context_without_env(monkeypatch, write_origin):
    import run_agent

    monkeypatch.delenv("HERMES_SESSION_ID", raising=False)
    agent = _make_agent_stub(run_agent.AIAgent)
    agent.session_id = "parent-session-1"
    with scoped_current_session_id("parent-session-1"):
        fork = _fork(agent, write_origin)
        assert bound_session_env("HERMES_SESSION_ID") == "parent-session-1"
    assert fork.session_id == "parent-session-1"
    assert agent.session_id == "parent-session-1"
    assert os.environ.get("HERMES_SESSION_ID") is None


def test_fork_construction_preserves_absent_and_mismatched_context(monkeypatch):
    import run_agent

    monkeypatch.delenv("HERMES_SESSION_ID", raising=False)
    agent = _make_agent_stub(run_agent.AIAgent)
    agent.session_id = "parent-session-1"

    # Genuine absent task-local context stays absent; no parent identity is minted.
    reset_session_vars()
    _fork(agent)
    assert bound_session_env("HERMES_SESSION_ID") == ""
    assert os.environ.get("HERMES_SESSION_ID") is None

    # Mismatched context stays mismatched; the fork does not rewrite it to parent id.
    with scoped_current_session_id("other-session"):
        _fork(agent)
        assert bound_session_env("HERMES_SESSION_ID") == "other-session"
    assert os.environ.get("HERMES_SESSION_ID") is None


def test_fork_construction_leaves_preexisting_environment_unchanged(monkeypatch):
    import run_agent

    monkeypatch.setenv("HERMES_SESSION_ID", "pre-existing-env-session")
    agent = _make_agent_stub(run_agent.AIAgent)
    agent.session_id = "parent-session-1"

    with scoped_current_session_id("parent-session-1"):
        _fork(agent)
        assert bound_session_env("HERMES_SESSION_ID") == "parent-session-1"
        assert os.environ.get("HERMES_SESSION_ID") == "pre-existing-env-session"

    reset_session_vars()
    _fork(agent)
    assert bound_session_env("HERMES_SESSION_ID") == ""
    assert os.environ.get("HERMES_SESSION_ID") == "pre-existing-env-session"

    with scoped_current_session_id("other-session"):
        _fork(agent)
        assert bound_session_env("HERMES_SESSION_ID") == "other-session"
        assert os.environ.get("HERMES_SESSION_ID") == "pre-existing-env-session"
