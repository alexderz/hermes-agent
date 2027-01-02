"""Unreadable-record signal for automatic reviews and sibling host parent-config snapshots.

Uses a real synthetic SQLite persistence store and reader (no mocked SessionRecord).
"""
from __future__ import annotations

import asyncio
import json
import sqlite3
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import run_agent

from agent.background_review import _parent_model_config_snapshot, build_cache_parity_fork
from agent.delegated_runtime_fork import _parse_parent_model_config, parent_model_config_async
from persistence.conversation.sessions import NewSession
from persistence_assembly import open_persistence, open_persistence_reader, profile_scope, store_location
from tests.agent.test_background_review_cache_parity import _make_agent_stub, _make_recorder_class

SID_CORRUPT = "rec-corrupt"
SID_EMPTY_NULL = "rec-empty-null"
SID_EMPTY_JSON = "rec-empty-json"
SID_INTACT = "rec-intact"


@pytest.fixture
def fake_delegated_runtime():
    from agent.delegated_runtime import (
        DelegatedRuntimeSpec, register_delegated_runtime, unregister_delegated_runtime,
    )

    async def run_turn(agent, **kwargs):
        raise AssertionError("never runs")

    spec = DelegatedRuntimeSpec(
        api_mode="inv_r7_delegated", run_turn=run_turn,
        route_assignment=lambda **kwargs: None, route_assignment_key="hermes_agy_acp",
    )
    register_delegated_runtime(spec, replace=True)
    try:
        yield spec
    finally:
        unregister_delegated_runtime("inv_r7_delegated", expected=spec)


@pytest.fixture
def reader(tmp_path):
    scope = profile_scope(home=tmp_path)
    with open_persistence(scope, eager=True) as store:
        store.sessions.create(NewSession(SID_CORRUPT, "cli", model_config={"hermes_agy_acp": {"login_id": "old"}}))
        store.sessions.create(NewSession(SID_EMPTY_NULL, "cli"))
        store.sessions.create(NewSession(SID_EMPTY_JSON, "cli"))
        store.sessions.create(NewSession(
            SID_INTACT, "cli",
            model_config={"provider": "fake", "private_note": "not-for-fork",
                          "hermes_agy_acp": {"login_id": "acct-row", "login_root_id": "root-a",
                                             "session_id": "acp-thread-1"}},
        ))
    path = store_location(scope)
    assert path is not None and path.is_file()
    with sqlite3.connect(path) as conn:
        conn.execute("UPDATE sessions SET model_config = '{not valid json' WHERE id = ?", (SID_CORRUPT,))
        conn.execute("UPDATE sessions SET model_config = NULL WHERE id = ?", (SID_EMPTY_NULL,))
        conn.execute("UPDATE sessions SET model_config = '{}' WHERE id = ?", (SID_EMPTY_JSON,))
    with open_persistence_reader(path) as handle:
        yield handle


def _agent(reader, sid, *, api_mode="inv_r7_delegated"):
    return SimpleNamespace(session_id=sid, api_mode=api_mode, persistence=reader)


def test_real_sqlite_corrupt_record_is_flagged(reader):
    corrupt = reader.sessions.get(SID_CORRUPT)
    assert corrupt is not None
    assert corrupt.model_config_corrupt is True
    assert dict(corrupt.model_config) == {}
    assert reader.sessions.get(SID_EMPTY_NULL).model_config_corrupt is False
    assert reader.sessions.get(SID_EMPTY_JSON).model_config_corrupt is False
    assert reader.sessions.get(SID_INTACT).model_config_corrupt is False


def test_parent_snapshot_carries_corrupt_record_failure_without_blank_assignment(fake_delegated_runtime, reader):
    assert _parent_model_config_snapshot(_agent(reader, SID_CORRUPT)) == ({}, True)

    # Detached review fork carries the existing failure marker; nothing blank is invented.
    agent = _make_agent_stub(run_agent.AIAgent)
    agent.api_mode = "inv_r7_delegated"
    agent.session_id = SID_CORRUPT
    agent.persistence = reader
    with patch.object(run_agent, "AIAgent", _make_recorder_class()):
        fork, _rt, _routed = build_cache_parity_fork(agent, {}, max_iterations=5)
    assert fork._inherited_model_config == {}
    assert "hermes_agy_acp" not in fork._inherited_model_config
    assert fork._inherited_model_config_error is True


def test_parent_snapshot_contrasts_empty_missing_intact_and_ordinary_reviews(fake_delegated_runtime, reader):
    assert _parent_model_config_snapshot(_agent(reader, SID_EMPTY_NULL)) == ({}, False)
    assert _parent_model_config_snapshot(_agent(reader, SID_EMPTY_JSON)) == ({}, False)
    assert _parent_model_config_snapshot(_agent(reader, "missing-row")) == ({}, False)

    intact = reader.sessions.get(SID_INTACT)
    snapshot, failed = _parent_model_config_snapshot(_agent(reader, SID_INTACT))
    assert failed is False
    assert snapshot == {"hermes_agy_acp": intact.model_config["hermes_agy_acp"]}
    assert "private_note" not in snapshot

    # Ordinary (non-delegated) review does not need the delegated binding and stays unaffected.
    ordinary = _parent_model_config_snapshot(_agent(reader, SID_CORRUPT, api_mode="chat_completions"))
    assert ordinary == ({}, False)
    agent = _make_agent_stub(run_agent.AIAgent)
    agent.api_mode = "chat_completions"
    agent.session_id = SID_CORRUPT
    agent.persistence = reader
    with patch.object(run_agent, "AIAgent", _make_recorder_class()):
        fork, _rt, _routed = build_cache_parity_fork(agent, {}, max_iterations=5)
    assert fork._inherited_model_config == {}
    assert not getattr(fork, "_inherited_model_config_error", False)


def test_sibling_host_parent_model_config_reader_preserves_unreadable_record(fake_delegated_runtime, reader):
    from agent.delegated_runtime_fork import branch_config_with_parent_projection
    from persistence.core.errors import AuthorityRefusal

    corrupt = reader.sessions.get(SID_CORRUPT)
    assert _parse_parent_model_config(corrupt) is None
    assert asyncio.run(parent_model_config_async(reader, SID_CORRUPT)) is None
    with pytest.raises(AuthorityRefusal) as exc:
        branch_config_with_parent_projection(
            fake_delegated_runtime, None, _parse_parent_model_config(corrupt),
        )
    assert getattr(exc.value, "reason", None) == "route_assignment_unavailable"

    intact = reader.sessions.get(SID_INTACT)
    assert _parse_parent_model_config(intact) == dict(intact.model_config)
    assert _parse_parent_model_config(reader.sessions.get(SID_EMPTY_NULL)) == {}
    assert _parse_parent_model_config(reader.sessions.get(SID_EMPTY_JSON)) == {}
    # Raw-row shapes retain their existing behavior.
    assert _parse_parent_model_config({"model_config": "{broken"}) is None
    assert _parse_parent_model_config(None) is None
