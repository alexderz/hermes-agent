"""Detached cache-parity forks carry a read-only copy of the parent delegated binding."""
from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import run_agent
from agent.background_review import _parent_model_config_snapshot, build_cache_parity_fork
from tests.agent.test_background_review_cache_parity import _make_agent_stub, _make_recorder_class


@pytest.fixture
def fake_delegated_runtime():
    from agent.delegated_runtime import (
        DelegatedRuntimeSpec, register_delegated_runtime, unregister_delegated_runtime,
    )

    async def run_turn(agent, **kwargs):
        raise AssertionError('never runs')

    spec = DelegatedRuntimeSpec(
        api_mode='inv_test_delegated', run_turn=run_turn,
        route_assignment=lambda **kwargs: None, route_assignment_key='hermes_agy_acp',
    )
    register_delegated_runtime(spec, replace=True)
    try:
        yield spec
    finally:
        unregister_delegated_runtime('inv_test_delegated', expected=spec)


def test_detached_fork_carries_only_parent_runtime_binding_snapshot(fake_delegated_runtime):
    agent = _make_agent_stub(run_agent.AIAgent)
    agent.api_mode = 'inv_test_delegated'
    parent_config = {
        'provider': 'fake',
        'private_note': {'secret': 'not-for-fork'},
        'hermes_agy_acp': {
            'login_id': 'acct-a', 'login_root_id': 'root-a', 'login_model': 'model-a',
            'session_id': 'acp-thread-1', 'cwd': '/tmp/work',
        },
    }
    record = SimpleNamespace(model_config=parent_config)
    agent.persistence = SimpleNamespace(
        sessions=SimpleNamespace(get=lambda sid: record if sid == agent.session_id else None),
    )
    with patch.object(run_agent, 'AIAgent', _make_recorder_class()):
        fork, _rt, _routed = build_cache_parity_fork(agent, {}, max_iterations=5)
    assert fork._inherited_model_config == {'hermes_agy_acp': parent_config['hermes_agy_acp']}
    assert 'private_note' not in fork._inherited_model_config
    assert not getattr(fork, '_inherited_model_config_error', False)
    fork._inherited_model_config['hermes_agy_acp']['login_id'] = 'changed'
    assert parent_config['hermes_agy_acp']['login_id'] == 'acct-a'


def test_failed_parent_lookup_sets_narrow_error_marker_without_switching(fake_delegated_runtime):
    def broken_get(sid):
        raise OSError('state store unavailable')

    agent = _make_agent_stub(run_agent.AIAgent)
    agent.api_mode = 'inv_test_delegated'
    agent.persistence = SimpleNamespace(sessions=SimpleNamespace(get=broken_get))
    with patch.object(run_agent, 'AIAgent', _make_recorder_class()):
        fork, _rt, _routed = build_cache_parity_fork(agent, {}, max_iterations=5)
    assert fork._inherited_model_config == {}
    assert fork._inherited_model_config_error is True


def test_unrelated_runtime_fork_does_not_get_error_marker_or_copy():
    def broken_get(sid):
        raise OSError('should not be read')

    parent = SimpleNamespace(session_id='s1', api_mode='chat_completions',
                             persistence=SimpleNamespace(sessions=SimpleNamespace(get=broken_get)))
    assert _parent_model_config_snapshot(parent) == ({}, False)


def test_parent_snapshot_nested_propagation_and_corrupt_row(fake_delegated_runtime):
    inherited = {'hermes_agy_acp': {'login_id': 'acct-nested', 'login_model': 'model-a'}}
    parent = SimpleNamespace(session_id='s1', api_mode='inv_test_delegated',
                             _inherited_model_config=inherited)
    snapshot, failed = _parent_model_config_snapshot(parent)
    assert snapshot == inherited and snapshot is not inherited and failed is False
    snapshot['hermes_agy_acp']['login_id'] = 'changed'
    assert inherited['hermes_agy_acp']['login_id'] == 'acct-nested'

    errored_parent = SimpleNamespace(session_id='s1', api_mode='inv_test_delegated',
                                     _inherited_model_config={}, _inherited_model_config_error=True)
    assert _parent_model_config_snapshot(errored_parent) == ({}, True)

    row = {'model_config': json.dumps({'provider': 'fake', 'hermes_agy_acp': {'login_id': 'acct-row'}})}
    db = SimpleNamespace(get_session=lambda sid: row if sid == 's2' else None)
    via_db = _parent_model_config_snapshot(SimpleNamespace(
        session_id='s2', api_mode='inv_test_delegated', _session_db=db))
    assert via_db == ({'hermes_agy_acp': {'login_id': 'acct-row'}}, False)

    corrupt = SimpleNamespace(
        session_id='s3', api_mode='inv_test_delegated',
        _session_db=SimpleNamespace(get_session=lambda sid: {'model_config': '{broken'}),
    )
    assert _parent_model_config_snapshot(corrupt) == ({}, True)

    missing = SimpleNamespace(
        session_id='s4', api_mode='inv_test_delegated',
        _session_db=SimpleNamespace(get_session=lambda sid: None),
    )
    assert _parent_model_config_snapshot(missing) == ({}, False)

    no_store = SimpleNamespace(session_id='s5', api_mode='inv_test_delegated')
    assert _parent_model_config_snapshot(no_store) == ({}, True)
