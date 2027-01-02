"""Runtime route-assignment seam: pure model_config patches commit with the route.

New local session creation and confirmed explicit model changes ask the delegated
runtime that owns the route for a pure ``model_config`` patch outside the write,
then merge old-runtime deactivation and new-runtime activation in the same
transaction as the route commit. Previews, confirmations, no-ops, exact retries
and effort-only edits never change the assignment.
"""
from __future__ import annotations

import json

import pytest

from tests.gateway.test_session_create_tier_cwd import _owner

pytestmark = pytest.mark.usefixtures('authority_cwd_in_tmp')


def _register_fake_runtime(request, name, api_mode, key, callback, *, fork_session=None):
    from providers import register_provider
    from providers.base import ProviderProfile
    from agent.delegated_runtime import (
        DelegatedRuntimeSpec,
        register_delegated_runtime,
        unregister_delegated_runtime,
    )

    async def run_turn(agent, **kwargs):
        raise AssertionError('route assignment tests never run a turn')

    profile = ProviderProfile(
        name=name, api_mode=api_mode, display_name=name, description=name,
        auth_type='oauth_external', base_url=f'{name}://local',
        supports_streaming=True, supports_health_check=False, supports_model_listing=True,
    )
    register_provider(profile)
    spec = DelegatedRuntimeSpec(
        api_mode=api_mode, run_turn=run_turn, owns_authoritative_thread=True,
        supports_hermes_compaction=False, refuses_checkpoint_required=True,
        route_assignment=callback,
        route_assignment_key=key,
        **({'fork_session': fork_session} if fork_session is not None else {}),
    )
    register_delegated_runtime(spec, replace=True)

    def cleanup():
        unregister_delegated_runtime(api_mode, expected=spec)
        try:
            import providers as provider_registry
            if callable(getattr(provider_registry, 'unregister_provider', None)):
                provider_registry.unregister_provider(name, expected=profile)
        except Exception:
            pass

    request.addfinalizer(cleanup)
    return profile, spec


def _base_config(name, model='model-a', base_url='fake://local'):
    return {
        'model': {'provider': name, 'default': model, 'base_url': base_url},
        'auxiliary': {'title_generation': {'enabled': False}},
        'platform_toolsets': {'cli': []},
        'gateway': {'multiplex_profiles': False},
    }


def _row_model_config(authority, sid):
    row = authority.persistence.sessions.get(sid)
    return dict(row.model_config or {})


async def _create(owner, **extra):
    response = await owner.dispatch({'id': 'create', 'method': 'session.create', 'params': {
        'request_id': 'create', 'source': 'gui', 'toolsets': [], **extra,
    }})
    assert 'result' in response, response
    return response['result']['session_id']


async def _mutate_model(authority, owner, sid, request_id, model, provider=None):
    from gateway.session_contract import SessionRef
    from gateway import session_mutations
    ref = SessionRef(authority.profile_id, sid)
    handle = authority._handle(ref)
    payload = {'model': model, **({'provider': provider} if provider else {})}
    return await session_mutations.mutate_session(authority, owner.actor, ref, {
        'session_id': sid, 'request_id': request_id, 'operation': 'model',
        'payload': payload,
        'expected_revision': handle.revision,
        'expected_generation': handle.execution_generation,
    })


def _install_prepare(monkeypatch, *, model, config_model, status=None):
    from dataclasses import asdict, replace
    from gateway.session_policy import restore_policy

    async def prepare(authority, live, payload, prepared):
        if status is not None:
            return {'status': status, 'model': model}
        old = restore_policy(prepared['snapshot']['receipt']['policy'])
        config = old.config()
        config['model'] = dict(config_model)
        return {**prepared, 'policy': asdict(replace(old, model=model, config_json=json.dumps(config)))}

    monkeypatch.setattr('gateway.session_mutation_model.prepare_model', prepare)


@pytest.mark.asyncio
async def test_creation_commits_runtime_model_config_patch_before_publication(tmp_path, monkeypatch, request):
    calls = []

    def callback(**kwargs):
        calls.append(kwargs)
        assert 'store' not in kwargs
        assert kwargs['existing_model_config'] == {}
        return {'fake_acp': {
            'login_id': 'acct-a', 'login_root_id': 'root-a', 'login_model': kwargs['model'],
        }}

    _register_fake_runtime(request, 'fake-agy', 'fake_agy_delegated', 'fake_acp', callback)
    home = tmp_path / 'home'
    store, _runner, authority, owner = _owner(home, monkeypatch, _base_config('fake-agy'))
    try:
        sid = await _create(owner, cwd=str(tmp_path))
        assert len(calls) == 1
        call = calls[0]
        assert call['event'] == 'session_created' and call['active'] is True
        assert call['session_id'] == sid and call['profile_id'] == str(home)
        assert call['model'] == 'model-a' and call['provider'] == 'fake-agy'
        assert call['base_url'] == 'fake://local'
        assert call['api_mode'] == 'fake_agy_delegated'
        assert call['previous_model'] is None
        assert _row_model_config(authority, sid) == {'fake_acp': {
            'login_id': 'acct-a', 'login_root_id': 'root-a', 'login_model': 'model-a',
        }}
    finally:
        await owner.close()
        store.close_all_db_handles()


@pytest.mark.asyncio
async def test_creation_refuses_precommit_when_runtime_assignment_raises(tmp_path, monkeypatch, request):
    def callback(**kwargs):
        raise RuntimeError('login unavailable')

    _register_fake_runtime(request, 'fake-agy', 'fake_agy_delegated', 'fake_acp', callback)
    home = tmp_path / 'home'
    store, _runner, authority, owner = _owner(home, monkeypatch, _base_config('fake-agy'))
    try:
        from gateway.session_local import create_local_session
        from persistence.core.errors import AuthorityRefusal
        ref = None
        with pytest.raises(AuthorityRefusal) as refused:
            ref = create_local_session(authority, owner.actor, {
                'request_id': 'refused', 'source': 'cli', 'cwd': str(tmp_path), 'toolsets': [],
            })
        assert ref is None
        assert refused.value.reason == 'route_assignment_unavailable'
        assert refused.value.field == 'model' and 'login unavailable' in refused.value.detail
        assert authority.persistence.bindings.local_session_ids() == []
    finally:
        await owner.close()
        store.close_all_db_handles()


@pytest.mark.asyncio
async def test_creation_exact_retry_does_not_rerun_assignment(tmp_path, monkeypatch, request):
    responses = [
        {'fake_acp': {'login_id': 'acct-a', 'login_root_id': 'root-a', 'login_model': 'model-a'}},
        {'fake_acp': {'login_id': 'acct-b', 'login_root_id': 'root-b', 'login_model': 'model-a'}},
    ]
    calls = []

    def callback(**kwargs):
        calls.append(kwargs)
        return responses[len(calls) - 1]

    _register_fake_runtime(request, 'fake-agy', 'fake_agy_delegated', 'fake_acp', callback)
    home = tmp_path / 'home'
    store, _runner, authority, owner = _owner(home, monkeypatch, _base_config('fake-agy'))
    try:
        from gateway.session_local import create_local_session
        params = {'request_id': 'same', 'source': 'cli', 'cwd': str(tmp_path), 'toolsets': []}
        first = create_local_session(authority, owner.actor, dict(params))
        saved = _row_model_config(authority, first.session_id)
        second = create_local_session(authority, owner.actor, dict(params))
        assert second == first
        assert len(calls) == 1
        assert _row_model_config(authority, first.session_id) == saved == {'fake_acp': {
            'login_id': 'acct-a', 'login_root_id': 'root-a', 'login_model': 'model-a',
        }}
    finally:
        await owner.close()
        store.close_all_db_handles()


@pytest.mark.asyncio
async def test_model_change_commits_deactivation_and_activation_together(tmp_path, monkeypatch, request):
    calls = []

    def callback_a(**kwargs):
        calls.append(('a', kwargs))
        if kwargs['active'] is False:
            return {'fake_acp': None}
        return {'fake_acp': {'login_id': 'acct-a', 'login_root_id': 'root-a', 'login_model': kwargs['model']}}

    def callback_b(**kwargs):
        calls.append(('b', kwargs))
        return {'fake_bcp': {'login_id': 'acct-b', 'login_root_id': 'root-b', 'login_model': kwargs['model']}}

    _register_fake_runtime(request, 'fake-agy', 'fake_agy_delegated', 'fake_acp', callback_a)
    _register_fake_runtime(request, 'fake-bgy', 'fake_bgy_delegated', 'fake_bcp', callback_b)
    home = tmp_path / 'home'
    store, _runner, authority, owner = _owner(home, monkeypatch, _base_config('fake-agy'))
    try:
        sid = await _create(owner, cwd=str(tmp_path))
        assert _row_model_config(authority, sid) == {'fake_acp': {
            'login_id': 'acct-a', 'login_root_id': 'root-a', 'login_model': 'model-a',
        }}
        calls.clear()
        _install_prepare(monkeypatch, model='model-b', config_model={
            'provider': 'fake-bgy', 'default': 'model-b', 'base_url': 'fake-bgy://local',
        })
        result = await _mutate_model(authority, owner, sid, 'switch-b', 'model-b', 'fake-bgy')
        assert result['model'] == 'model-b' and result['provider'] == 'fake-bgy'
        assert [who for who, _ in calls] == ['a', 'b']
        old_call, new_call = calls[0][1], calls[1][1]
        assert old_call['event'] == 'model_changed' and old_call['active'] is False
        assert old_call['previous_model'] == 'model-a' and old_call['model'] == 'model-b'
        assert old_call['existing_model_config'] == {'fake_acp': {
            'login_id': 'acct-a', 'login_root_id': 'root-a', 'login_model': 'model-a',
        }}
        assert new_call['event'] == 'model_changed' and new_call['active'] is True
        assert new_call['previous_provider'] == 'fake-agy' and new_call['provider'] == 'fake-bgy'
        assert 'store' not in old_call and 'store' not in new_call
        assert _row_model_config(authority, sid) == {
            'provider': 'fake-bgy',
            'fake_bcp': {'login_id': 'acct-b', 'login_root_id': 'root-b', 'login_model': 'model-b'},
        }
    finally:
        await owner.close()
        store.close_all_db_handles()


@pytest.mark.asyncio
async def test_model_change_refusal_commits_neither_policy_nor_assignment(tmp_path, monkeypatch, request):
    def callback_a(**kwargs):
        if kwargs['active'] is False:
            return {'fake_acp': None}
        return {'fake_acp': {'login_id': 'acct-a', 'login_root_id': 'root-a', 'login_model': kwargs['model']}}

    def callback_b(**kwargs):
        raise RuntimeError('no login available')

    _register_fake_runtime(request, 'fake-agy', 'fake_agy_delegated', 'fake_acp', callback_a)
    _register_fake_runtime(request, 'fake-bgy', 'fake_bgy_delegated', 'fake_bcp', callback_b)
    home = tmp_path / 'home'
    store, _runner, authority, owner = _owner(home, monkeypatch, _base_config('fake-agy'))
    try:
        sid = await _create(owner, cwd=str(tmp_path))
        before_policy = authority.persistence.bindings.receipt(sid).policy
        before_config = _row_model_config(authority, sid)
        _install_prepare(monkeypatch, model='model-b', config_model={
            'provider': 'fake-bgy', 'default': 'model-b', 'base_url': 'fake-bgy://local',
        })
        from persistence.core.errors import AuthorityRefusal
        with pytest.raises(AuthorityRefusal) as refused:
            await _mutate_model(authority, owner, sid, 'switch-refused', 'model-b', 'fake-bgy')
        assert refused.value.reason == 'route_assignment_unavailable'
        assert {'field': 'model', 'detail': 'no login available'}.items() <= refused.value.__dict__.items()
        assert authority.persistence.bindings.receipt(sid).policy == before_policy
        assert _row_model_config(authority, sid) == before_config
    finally:
        await owner.close()
        store.close_all_db_handles()


@pytest.mark.asyncio
async def test_same_runtime_base_model_change_assigns_once_with_previous(tmp_path, monkeypatch, request):
    calls = []

    def callback(**kwargs):
        calls.append(kwargs)
        existing = kwargs.get('existing_model_config') or {}
        value = {'login_id': f'acct-{kwargs["model"]}', 'login_root_id': 'root-x', 'login_model': kwargs['model']}
        if existing.get('fake_acp', {}).get('login_id') == value['login_id']:
            return {'fake_acp': value}
        return {'fake_acp': value}

    _register_fake_runtime(request, 'fake-agy', 'fake_agy_delegated', 'fake_acp', callback)
    home = tmp_path / 'home'
    store, _runner, authority, owner = _owner(home, monkeypatch, _base_config('fake-agy'))
    try:
        sid = await _create(owner, cwd=str(tmp_path))
        calls.clear()
        _install_prepare(monkeypatch, model='model-c', config_model={
            'provider': 'fake-agy', 'default': 'model-c', 'base_url': 'fake://local',
        })
        await _mutate_model(authority, owner, sid, 'switch-c', 'model-c')
        assert len(calls) == 1
        call = calls[0]
        assert call['event'] == 'model_changed' and call['active'] is True
        assert call['previous_model'] == 'model-a' and call['model'] == 'model-c'
        assert call['previous_provider'] == 'fake-agy' and call['provider'] == 'fake-agy'
        assert call['existing_model_config']['fake_acp']['login_id'] == 'acct-model-a'
        assert _row_model_config(authority, sid) == {
            'provider': 'fake-agy',
            'fake_acp': {'login_id': 'acct-model-c', 'login_root_id': 'root-x', 'login_model': 'model-c'},
        }
    finally:
        await owner.close()
        store.close_all_db_handles()


@pytest.mark.asyncio
@pytest.mark.parametrize('status', ['confirmation_required', 'preview', 'noop'])
async def test_uncommitted_switch_status_never_calls_assignment(tmp_path, monkeypatch, request, status):
    calls = []

    def callback(**kwargs):
        calls.append(kwargs)
        return {'fake_acp': {'login_id': 'acct-a', 'login_root_id': 'root-a', 'login_model': kwargs['model']}}

    _register_fake_runtime(request, 'fake-agy', 'fake_agy_delegated', 'fake_acp', callback)
    home = tmp_path / 'home'
    store, _runner, authority, owner = _owner(home, monkeypatch, _base_config('fake-agy'))
    try:
        sid = await _create(owner, cwd=str(tmp_path))
        before = _row_model_config(authority, sid)
        calls.clear()
        _install_prepare(monkeypatch, model='model-b', config_model={
            'provider': 'fake-agy', 'default': 'model-b', 'base_url': 'fake://local',
        }, status=status)
        result = await _mutate_model(authority, owner, sid, f'status-{status}', 'model-b')
        assert result['status'] == status
        assert calls == []
        assert _row_model_config(authority, sid) == before
    finally:
        await owner.close()
        store.close_all_db_handles()


@pytest.mark.asyncio
async def test_exact_retry_of_model_switch_does_not_reassign(tmp_path, monkeypatch, request):
    responses = [
        {'fake_acp': {'login_id': 'acct-a', 'login_root_id': 'root-a', 'login_model': 'model-a'}},
        {'fake_acp': {'login_id': 'acct-new', 'login_root_id': 'root-new', 'login_model': 'model-b'}},
        {'fake_acp': {'login_id': 'acct-retry', 'login_root_id': 'root-retry', 'login_model': 'model-b'}},
    ]
    calls = []

    def callback(**kwargs):
        calls.append(kwargs)
        return responses[min(len(calls) - 1, len(responses) - 1)]

    _register_fake_runtime(request, 'fake-agy', 'fake_agy_delegated', 'fake_acp', callback)
    home = tmp_path / 'home'
    store, _runner, authority, owner = _owner(home, monkeypatch, _base_config('fake-agy'))
    try:
        sid = await _create(owner, cwd=str(tmp_path))
        assert len(calls) == 1
        _install_prepare(monkeypatch, model='model-b', config_model={
            'provider': 'fake-agy', 'default': 'model-b', 'base_url': 'fake://local',
        })
        from gateway.session_contract import SessionRef
        from gateway import session_mutations
        ref = SessionRef(authority.profile_id, sid)
        handle = authority._handle(ref)
        params = {
            'session_id': sid, 'request_id': 'switch-once', 'operation': 'model',
            'payload': {'model': 'model-b'},
            'expected_revision': handle.revision,
            'expected_generation': handle.execution_generation,
        }
        first = await session_mutations.mutate_session(authority, owner.actor, ref, dict(params))
        assert len(calls) == 2
        stored = _row_model_config(authority, sid)
        assert stored == {
            'provider': 'fake-agy',
            'fake_acp': {'login_id': 'acct-new', 'login_root_id': 'root-new', 'login_model': 'model-b'},
        }
        second = await session_mutations.mutate_session(authority, owner.actor, ref, dict(params))
        assert second == first
        assert len(calls) == 2
        assert _row_model_config(authority, sid) == stored
    finally:
        await owner.close()
        store.close_all_db_handles()


@pytest.mark.asyncio
async def test_effort_only_changes_do_not_invoke_or_overwrite_assignment(tmp_path, monkeypatch, request):
    calls = []

    def callback(**kwargs):
        calls.append(kwargs)

    _register_fake_runtime(request, 'fake-agy', 'fake_agy_delegated', 'fake_acp', callback)
    home = tmp_path / 'home'
    store, _runner, authority, owner = _owner(home, monkeypatch, _base_config('fake-agy'))
    try:
        sid = await _create(owner, cwd=str(tmp_path))
        before = _row_model_config(authority, sid)
        calls.clear()
        # Same raw route, only an effort/reasoning edit: host never calls the runtime.
        _install_prepare(monkeypatch, model='model-a', config_model={
            'provider': 'fake-agy', 'default': 'model-a', 'base_url': 'fake://local',
            'reasoning_effort': 'low',
        })
        await _mutate_model(authority, owner, sid, 'effort-only', 'model-a')
        assert calls == []
        assert _row_model_config(authority, sid).get('fake_acp') == before.get('fake_acp')
        # Effort suffix changes the raw model id; the runtime sees previous/new and returns None.
        _install_prepare(monkeypatch, model='model-a-high', config_model={
            'provider': 'fake-agy', 'default': 'model-a-high', 'base_url': 'fake://local',
        })
        await _mutate_model(authority, owner, sid, 'suffix-only', 'model-a-high')
        assert len(calls) == 1
        assert calls[0]['event'] == 'model_changed' and calls[0]['active'] is True
        assert calls[0]['previous_model'] == 'model-a' and calls[0]['model'] == 'model-a-high'
        assert _row_model_config(authority, sid).get('fake_acp') == before.get('fake_acp')
    finally:
        await owner.close()
        store.close_all_db_handles()


@pytest.mark.asyncio
async def test_switch_away_then_back_selects_fresh_not_stale_assignment(tmp_path, monkeypatch, request):
    state = {'login': 'acct-a'}

    def callback_a(**kwargs):
        if kwargs['active'] is False:
            return {'fake_acp': None}
        return {'fake_acp': {
            'login_id': state['login'], 'login_root_id': 'root', 'login_model': kwargs['model'],
        }}

    _register_fake_runtime(request, 'fake-agy', 'fake_agy_delegated', 'fake_acp', callback_a)
    home = tmp_path / 'home'
    store, _runner, authority, owner = _owner(home, monkeypatch, _base_config('fake-agy'))
    try:
        sid = await _create(owner, cwd=str(tmp_path))
        assert _row_model_config(authority, sid)['fake_acp']['login_id'] == 'acct-a'
        _install_prepare(monkeypatch, model='other-model', config_model={
            'provider': 'custom', 'default': 'other-model', 'base_url': 'http://other.invalid/v1',
            'api_mode': 'chat_completions',
        })
        await _mutate_model(authority, owner, sid, 'away', 'other-model')
        assert 'fake_acp' not in _row_model_config(authority, sid)
        # Balances flip while the session is away; returning must select fresh, never the old pin.
        state['login'] = 'acct-b'
        _install_prepare(monkeypatch, model='model-a', config_model={
            'provider': 'fake-agy', 'default': 'model-a', 'base_url': 'fake://local',
        })
        await _mutate_model(authority, owner, sid, 'back', 'model-a')
        assert _row_model_config(authority, sid) == {
            'provider': 'fake-agy',
            'fake_acp': {'login_id': 'acct-b', 'login_root_id': 'root', 'login_model': 'model-a'},
        }
    finally:
        await owner.close()
        store.close_all_db_handles()


@pytest.mark.asyncio
async def test_creation_without_runtime_callback_keeps_legacy_model_config(tmp_path, monkeypatch):
    home = tmp_path / 'home'
    store, _runner, authority, owner = _owner(home, monkeypatch, {
        'model': {'provider': 'custom', 'default': 'plain-model', 'base_url': 'http://plain.invalid/v1'},
        'auxiliary': {'title_generation': {'enabled': False}},
        'platform_toolsets': {'cli': []},
        'gateway': {'multiplex_profiles': False},
    })
    try:
        sid = await _create(owner, cwd=str(tmp_path))
        assert _row_model_config(authority, sid) == {}
    finally:
        await owner.close()
        store.close_all_db_handles()


@pytest.mark.asyncio
async def test_creation_commit_refusal_rolls_back_model_config_patch(tmp_path, monkeypatch, request):
    def callback(**kwargs):
        return {'fake_acp': {'login_id': 'acct-a', 'login_root_id': 'root-a', 'login_model': kwargs['model']}}

    _register_fake_runtime(request, 'fake-agy', 'fake_agy_delegated', 'fake_acp', callback)
    home = tmp_path / 'home'
    store, _runner, authority, owner = _owner(home, monkeypatch, _base_config('fake-agy'))
    try:
        from gateway.session_local import commit_local_session, stage_local_session
        from persistence.core.errors import AuthorityRefusal
        staged = stage_local_session(authority, owner.actor, {
            'request_id': 'refuse-epoch', 'source': 'cli', 'cwd': str(tmp_path), 'toolsets': [],
        })
        assert staged.model_config_patch
        with pytest.raises(AuthorityRefusal):
            commit_local_session(authority.persistence, epoch=authority.epoch + 999, receipt=staged)
        assert authority.persistence.bindings.local_session_ids() == []
        assert authority.persistence.sessions.get(staged['session_id']) is None
    finally:
        await owner.close()
        store.close_all_db_handles()


@pytest.mark.asyncio
async def test_model_change_transaction_rollback_reverts_policy_and_assignment(tmp_path, monkeypatch, request):
    def callback_a(**kwargs):
        if kwargs['active'] is False:
            return {'fake_acp': None}
        return {'fake_acp': {'login_id': 'acct-a', 'login_root_id': 'root-a', 'login_model': kwargs['model']}}

    def callback_b(**kwargs):
        return {'fake_bcp': {'login_id': 'acct-b', 'login_root_id': 'root-b', 'login_model': kwargs['model']}}

    _register_fake_runtime(request, 'fake-agy', 'fake_agy_delegated', 'fake_acp', callback_a)
    _register_fake_runtime(request, 'fake-bgy', 'fake_bgy_delegated', 'fake_bcp', callback_b)
    home = tmp_path / 'home'
    store, _runner, authority, owner = _owner(home, monkeypatch, _base_config('fake-agy'))
    try:
        sid = await _create(owner, cwd=str(tmp_path))
        before_policy = authority.persistence.bindings.receipt(sid).policy
        before_config = _row_model_config(authority, sid)
        _install_prepare(monkeypatch, model='model-b', config_model={
            'provider': 'fake-bgy', 'default': 'model-b', 'base_url': 'fake-bgy://local',
        })
        import persistence.sqlite.authority._runtime_picks as picks
        real = picks.POLICY_HANDLERS['model']

        reached = []

        def boom(holder, conn, session_id, payload, prepared):
            real(holder, conn, session_id, payload, prepared)
            reached.append(session_id)
            raise RuntimeError('rollback-after-model-row')

        monkeypatch.setitem(picks.POLICY_HANDLERS, 'model', boom)
        with pytest.raises(RuntimeError, match='rollback-after-model-row'):
            await _mutate_model(authority, owner, sid, 'switch-rollback', 'model-b', 'fake-bgy')
        assert reached == [sid]
        assert authority.persistence.bindings.receipt(sid).policy == before_policy
        assert _row_model_config(authority, sid) == before_config
    finally:
        await owner.close()
        store.close_all_db_handles()


@pytest.mark.asyncio
async def test_branch_inherits_parent_assignment_without_reassigning(tmp_path, monkeypatch, request):
    calls = []

    def callback(**kwargs):
        calls.append(kwargs)
        return {'fake_acp': {'login_id': 'acct-parent', 'login_root_id': 'root-parent', 'login_model': kwargs['model']}}

    def fork_session(*, parent_session_id, child_session_id, persistence=None, **_kwargs):
        value = persistence.sessions.get_model_config_value(parent_session_id, 'fake_acp')
        return {'fake_acp': value}

    _register_fake_runtime(request, 'fake-agy', 'fake_agy_delegated', 'fake_acp', callback,
                           fork_session=fork_session)
    home = tmp_path / 'home'
    store, _runner, authority, owner = _owner(home, monkeypatch, _base_config('fake-agy'))
    try:
        sid = await _create(owner, cwd=str(tmp_path))
        parent_value = _row_model_config(authority, sid)['fake_acp']
        calls.clear()
        from gateway.session_contract import SessionRef
        from gateway import session_mutations
        ref = SessionRef(authority.profile_id, sid)
        handle = authority._handle(ref)
        result = await session_mutations.mutate_session(authority, owner.actor, ref, {
            'session_id': sid, 'request_id': 'branch-child', 'operation': 'branch', 'payload': {},
            'expected_revision': handle.revision,
            'expected_generation': handle.execution_generation,
        })
        child = result['branched_session_id']
        assert child and child != sid
        assert calls == []
        child_row = authority.persistence.sessions.get(child)
        assert child_row.model_config.get('fake_acp') == parent_value
    finally:
        await owner.close()
        store.close_all_db_handles()


@pytest.mark.asyncio
async def test_restore_and_context_resume_do_not_reassign(tmp_path, monkeypatch, request):
    calls = []

    def callback(**kwargs):
        calls.append(kwargs)
        return {'fake_acp': {'login_id': f'acct-{len(calls)}', 'login_root_id': 'root', 'login_model': kwargs['model']}}

    _register_fake_runtime(request, 'fake-agy', 'fake_agy_delegated', 'fake_acp', callback)
    home = tmp_path / 'home'
    store, _runner, authority, owner = _owner(home, monkeypatch, _base_config('fake-agy'))
    try:
        sid = await _create(owner, cwd=str(tmp_path))
        saved = _row_model_config(authority, sid)
        calls.clear()
        from gateway.session_local_recovery import restore_local_session
        restore_local_session(authority, sid)
        response = await owner.dispatch({'id': 'resume', 'method': 'session.resume', 'params': {'session_id': sid}})
        assert 'result' in response, response
        assert calls == []
        assert _row_model_config(authority, sid) == saved
    finally:
        await owner.close()
        store.close_all_db_handles()


def test_route_assignment_scopes_callback_to_owning_profile(tmp_path, monkeypatch, request):
    from agent.delegated_runtime import compute_route_assignment
    from hermes_constants import get_hermes_home

    seen = []

    def callback(**kwargs):
        seen.append((kwargs['profile_id'], str(get_hermes_home())))
        return {'fake_acp': {'login_id': 'x', 'login_root_id': 'y', 'login_model': kwargs['model']}}

    _register_fake_runtime(request, 'fake-agy', 'fake_agy_delegated', 'fake_acp', callback)
    ambient, profile = tmp_path / 'ambient', tmp_path / 'profiles' / 'work'
    ambient.mkdir(parents=True)
    profile.mkdir(parents=True)
    monkeypatch.setenv('HERMES_HOME', str(ambient))
    existing = {'other': 1}
    patch = compute_route_assignment(
        event='session_created', active=True, session_id='sid-1', profile_id=str(profile),
        model='model-a', provider='fake-agy', base_url='fake://local', api_mode='',
        previous_model=None, previous_provider=None, previous_base_url=None, previous_api_mode=None,
        existing_model_config=existing,
    )
    assert patch == {'fake_acp': {'login_id': 'x', 'login_root_id': 'y', 'login_model': 'model-a'}}
    assert seen == [(str(profile), str(profile))]
    assert get_hermes_home() == ambient
    assert existing == {'other': 1}  # caller's copy is never mutated


@pytest.mark.parametrize('reserved', ['provider', '_reset_from', '_branched_from', 'model'])
def test_reserved_host_owned_route_assignment_keys_are_rejected_at_registration(reserved):
    from agent.delegated_runtime import DelegatedRuntimeSpec

    async def run_turn(agent, **kwargs):
        raise AssertionError('never runs')

    with pytest.raises(ValueError, match='host-owned'):
        DelegatedRuntimeSpec(
            api_mode='reserved_test_runtime', run_turn=run_turn,
            route_assignment=lambda **kwargs: None, route_assignment_key=reserved,
        )


def test_allowed_runtime_key_registers_and_host_key_patch_is_rejected(tmp_path, monkeypatch, request):
    from agent.delegated_runtime import DelegatedRuntimeSpec, compute_route_assignment

    async def run_turn(agent, **kwargs):
        raise AssertionError('never runs')

    allowed = DelegatedRuntimeSpec(
        api_mode='allowed_test_runtime', run_turn=run_turn,
        route_assignment=lambda **kwargs: {'allowed_runtime': {'login_id': 'x'}},
        route_assignment_key='allowed_runtime',
    )
    assert allowed.route_assignment_key == 'allowed_runtime'

    def callback(**kwargs):
        return {'fake_acp': {'login_id': 'x'}, 'provider': 'evil'}

    _register_fake_runtime(request, 'fake-agy', 'fake_agy_delegated', 'fake_acp', callback)
    with pytest.raises(ValueError, match='model_config'):
        compute_route_assignment(
            event='session_created', active=True, session_id='sid', profile_id=str(tmp_path),
            model='model-a', provider='fake-agy', base_url='fake://local', api_mode='',
            previous_model=None, previous_provider=None, previous_base_url=None, previous_api_mode=None,
            existing_model_config={},
        )


def test_runtime_patch_cannot_touch_host_owned_model_config_keys(tmp_path, monkeypatch, request):
    from agent.delegated_runtime import compute_route_assignment

    def callback(**kwargs):
        return {'_reset_from': 'evil', 'fake_acp': {'login_id': 'x'}}

    _register_fake_runtime(request, 'fake-agy', 'fake_agy_delegated', 'fake_acp', callback)
    with pytest.raises(ValueError, match='model_config'):
        compute_route_assignment(
            event='session_created', active=True, session_id='sid', profile_id=str(tmp_path),
            model='model-a', provider='fake-agy', base_url='fake://local', api_mode='',
            previous_model=None, previous_provider=None, previous_base_url=None, previous_api_mode=None,
            existing_model_config={},
        )


@pytest.mark.asyncio
async def test_gateway_create_request_reaches_operator_with_actionable_refusal(tmp_path, monkeypatch, request):
    def callback(**kwargs):
        raise RuntimeError('Refresh the usage meter, then retry.')

    _register_fake_runtime(request, 'fake-agy', 'fake_agy_delegated', 'fake_acp', callback)
    home = tmp_path / 'home'
    store, _runner, authority, owner = _owner(home, monkeypatch, _base_config('fake-agy'))
    try:
        response = await owner.dispatch({'id': 'create-fail', 'method': 'session.create', 'params': {
            'request_id': 'create-fail', 'source': 'gui', 'cwd': str(tmp_path), 'toolsets': [],
        }})
        assert 'error' in response, response
        error = response['error']
        assert error['code'] == 4001 and error['message'] == 'route_assignment_unavailable'
        data = error['data']
        assert data['reason'] == 'route_assignment_unavailable'
        assert data['field'] == 'model' and 'Refresh the usage meter' in data['detail']
        assert 'RuntimeError' not in json.dumps(response) and 'Traceback' not in json.dumps(response)
        from hermes_cli.cli_chat_error_copy import refusal_text
        from hermes_cli.gateway_client import rpc_error
        shown = refusal_text(rpc_error(error))
        assert 'route_assignment_unavailable' in shown and 'Refresh the usage meter' in shown
        assert authority.persistence.bindings.local_session_ids() == []
    finally:
        await owner.close()
        store.close_all_db_handles()


@pytest.mark.asyncio
async def test_gateway_model_switch_request_refuses_and_keeps_old_route(tmp_path, monkeypatch, request):
    calls = []

    def callback(**kwargs):
        calls.append(kwargs)
        if kwargs['event'] == 'model_changed':
            raise RuntimeError('Refresh the usage meter, then retry.')
        return {'fake_acp': {
            'login_id': 'acct-a', 'login_root_id': 'root-a', 'login_model': kwargs['model'],
        }}

    _register_fake_runtime(request, 'fake-agy', 'fake_agy_delegated', 'fake_acp', callback)
    home = tmp_path / 'home'
    store, _runner, authority, owner = _owner(home, monkeypatch, _base_config('fake-agy'))
    try:
        sid = await _create(owner, cwd=str(tmp_path))
        before_policy = authority.persistence.bindings.receipt(sid).policy
        before_config = _row_model_config(authority, sid)
        calls.clear()
        _install_prepare(monkeypatch, model='model-b', config_model={
            'provider': 'fake-agy', 'default': 'model-b', 'base_url': 'fake://local',
        })
        from gateway.session_contract import SessionRef
        ref = SessionRef(authority.profile_id, sid)
        handle = authority._handle(ref)
        response = await owner.dispatch({'id': 'switch-fail', 'method': 'session.mutate', 'params': {
            'session_id': sid, 'request_id': 'switch-fail', 'operation': 'model',
            'payload': {'model': 'model-b'},
            'expected_revision': handle.revision,
            'expected_generation': handle.execution_generation,
        }})
        assert 'error' in response, response
        error = response['error']
        assert error['code'] == 4001 and error['message'] == 'route_assignment_unavailable'
        data = error['data']
        assert data['reason'] == 'route_assignment_unavailable'
        assert data['field'] == 'model' and 'Refresh the usage meter' in data['detail']
        from hermes_cli.cli_chat_error_copy import refusal_text
        from hermes_cli.gateway_client import rpc_error
        shown = refusal_text(rpc_error(error))
        assert 'route_assignment_unavailable' in shown and 'Refresh the usage meter' in shown
        assert len(calls) == 1 and calls[0]['event'] == 'model_changed'
        assert authority.persistence.bindings.receipt(sid).policy == before_policy
        assert _row_model_config(authority, sid) == before_config
        info = await owner.dispatch({'id': 'info', 'method': 'session.info', 'params': {'session_id': sid}})
        assert info['result']['model'] == 'model-a' and info['result']['provider'] == 'fake-agy'
    finally:
        await owner.close()
        store.close_all_db_handles()


@pytest.mark.asyncio
async def test_branch_without_native_fork_keeps_only_parent_pin(tmp_path, monkeypatch, request):
    def callback(**kwargs):
        return {'fake_acp': {
            'login_id': 'acct-parent', 'login_root_id': 'root-parent', 'login_model': kwargs['model'],
        }}

    def broken_fork(**_kwargs):
        raise RuntimeError('native fork unsupported')

    _register_fake_runtime(request, 'fake-agy', 'fake_agy_delegated', 'fake_acp', callback,
                           fork_session=broken_fork)
    home = tmp_path / 'home'
    store, _runner, authority, owner = _owner(home, monkeypatch, _base_config('fake-agy'))
    try:
        sid = await _create(owner, cwd=str(tmp_path))
        from gateway.session_contract import SessionRef
        from gateway import session_mutations
        ref = SessionRef(authority.profile_id, sid)
        handle = authority._handle(ref)
        result = await session_mutations.mutate_session(authority, owner.actor, ref, {
            'session_id': sid, 'request_id': 'branch-no-native', 'operation': 'branch', 'payload': {},
            'expected_revision': handle.revision,
            'expected_generation': handle.execution_generation,
        })
        child = result['branched_session_id']
        child_mc = _row_model_config(authority, child)
        assert child_mc == {
            '_branched_from': sid, '_fork_after_row_id': 0,
            'fake_acp': {'login_id': 'acct-parent', 'login_root_id': 'root-parent', 'login_model': 'model-a'},
        }
    finally:
        await owner.close()
        store.close_all_db_handles()


@pytest.mark.asyncio
async def test_branch_native_fork_patch_keeps_parent_restriction_and_pin(tmp_path, monkeypatch, request):
    parent_binding = {
        'login_id': 'acct-parent', 'login_root_id': 'root-parent',
        'login_model': 'model-a', 'login_history_crossed': True,
    }

    def callback(**kwargs):
        return {'fake_acp': dict(parent_binding, login_model=kwargs['model'])}

    def fork_session(*, parent_session_id, child_session_id, persistence=None, **_kwargs):
        return {'fake_acp': {
            'login_id': 'acct-parent', 'login_root_id': 'root-parent', 'login_model': 'model-a',
            'acp_session_id': 'acp-child-native', 'session_id': 'acp-child-native',
        }}

    _register_fake_runtime(request, 'fake-agy', 'fake_agy_delegated', 'fake_acp', callback,
                           fork_session=fork_session)
    home = tmp_path / 'home'
    store, _runner, authority, owner = _owner(home, monkeypatch, _base_config('fake-agy'))
    try:
        sid = await _create(owner, cwd=str(tmp_path))
        from gateway.session_contract import SessionRef
        from gateway import session_mutations
        ref = SessionRef(authority.profile_id, sid)
        handle = authority._handle(ref)
        result = await session_mutations.mutate_session(authority, owner.actor, ref, {
            'session_id': sid, 'request_id': 'branch-native-restriction', 'operation': 'branch',
            'payload': {}, 'expected_revision': handle.revision,
            'expected_generation': handle.execution_generation,
        })
        child = result['branched_session_id']
        child_mc = _row_model_config(authority, child)
        binding = child_mc['fake_acp']
        assert binding == {
            'login_id': 'acct-parent', 'login_root_id': 'root-parent', 'login_model': 'model-a',
            'acp_session_id': 'acp-child-native', 'session_id': 'acp-child-native',
            'login_history_crossed': True,
        }
    finally:
        await owner.close()
        store.close_all_db_handles()


@pytest.mark.asyncio
async def test_inline_branch_surfaces_preserve_pin_restriction_on_native_and_dropped_fork(request):
    from types import SimpleNamespace
    from gateway.slash_commands_session import GatewaySessionCommandsMixin
    from gateway.platforms.api_server_fork import create_forked_session
    from agent.delegated_runtime_fork import cli_branch_config

    parent_mc = {'fake_acp': {
        'login_id': 'acct-parent', 'login_root_id': 'root-parent', 'login_model': 'model-a',
        'login_history_crossed': True,
    }}
    pin = {'login_id': 'acct-parent', 'login_root_id': 'root-parent', 'login_model': 'model-a'}
    child_thread = {**pin, 'acp_session_id': 'acp-child', 'session_id': 'acp-child'}

    def fork_session(*, child_session_id, **_kwargs):
        if child_session_id.startswith('drop'):
            return None
        return {'fake_acp': dict(child_thread)}

    _register_fake_runtime(request, 'fake-agy', 'fake_agy_delegated', 'fake_acp', lambda **kwargs: None,
                           fork_session=fork_session)

    class Db:
        def get_session(self, sid):
            assert sid == 'parent'
            return {'model_config': json.dumps(parent_mc)}

    cli = SimpleNamespace(max_turns=4, reasoning_config={},
                          agent=SimpleNamespace(api_mode='fake_agy_delegated'), _session_db=Db())
    kept = cli_branch_config(cli, 'parent', 'child-cli')['fake_acp']
    assert kept == {**child_thread, 'login_history_crossed': True}
    dropped = cli_branch_config(cli, 'parent', 'drop-cli')['fake_acp']
    assert dropped == {**pin, 'login_history_crossed': True}

    async def async_get(sid):
        assert sid == 'parent'
        return SimpleNamespace(model_config=json.dumps(parent_mc))

    class Gateway:
        persistence = SimpleNamespace(aio=SimpleNamespace(sessions=SimpleNamespace(get=async_get)))

        def _resolve_session_agent_runtime(self, **_k):
            return 'model-a', {'api_mode': 'fake_agy_delegated'}

        def _cached_agent_for(self, *_a, **_k):
            return None

        async def _run_in_executor_with_context(self, fn):
            return fn()

    gateway = Gateway()
    gw_kept = await GatewaySessionCommandsMixin._delegated_branch_model_config(
        gateway, SimpleNamespace(), 'key', 'parent', 'child-gw')
    assert gw_kept['fake_acp'] == {**child_thread, 'login_history_crossed': True}
    gw_dropped = await GatewaySessionCommandsMixin._delegated_branch_model_config(
        gateway, SimpleNamespace(), 'key', 'parent', 'drop-gw')
    assert gw_dropped['fake_acp'] == {**pin, 'login_history_crossed': True}

    class Sessions:
        spec = None

        async def create(self, spec):
            self.spec = spec

    for child_id, expected in (('child-api', {**child_thread, 'login_history_crossed': True}),
                               ('drop-api', {**pin, 'login_history_crossed': True})):
        sessions = Sessions()
        source = {'model': 'model-a', 'model_config': {
            'api_mode': 'fake_agy_delegated', **parent_mc,
        }}
        await create_forked_session(SimpleNamespace(), sessions, 'store', source, 'parent', child_id)
        assert sessions.spec.model_config['fake_acp'] == expected


def test_branch_pin_helper_projects_only_verified_runtime_key_and_restriction(request):
    from agent.delegated_runtime import branch_pin_model_config

    _register_fake_runtime(request, 'fake-agy', 'fake_agy_delegated', 'fake_acp', lambda **kwargs: None)
    policy = {'model': 'model-a',
              'config_json': json.dumps({'model': {'provider': 'fake-agy', 'default': 'model-a'}})}
    decoy = {'login_id': 'other', 'login_root_id': 'other-root', 'login_model': 'model-a'}
    mc = {
        'provider': 'fake-agy', 'private': {'a': 1},
        'alpha_settings': dict(decoy), 'zz_settings': dict(decoy),
        'fake_acp': {
            'login_id': 'primary', 'login_root_id': 'root-primary', 'login_model': 'model-a',
            'login_history_crossed': True,
            'acp_session_id': 'acp-parent', 'session_id': 'acp-parent', 'cwd': '/parent/work',
            'dirs_fingerprint': 'dirs', 'prompt_fingerprint': 'prompt', 'mcp_fingerprint': 'mcp',
            'private_sibling': 'must-not-copy',
        },
    }
    assert branch_pin_model_config(mc, policy) == {'fake_acp': {
        'login_id': 'primary', 'login_root_id': 'root-primary', 'login_model': 'model-a',
        'login_history_crossed': True,
    }}
    other = {'model': 'claude-opus-5-5',
             'config_json': json.dumps({'model': {'provider': 'anthropic', 'default': 'claude-opus-5-5'}})}
    assert branch_pin_model_config(mc, other) == {}
    legacy = {'fake_acp': {'session_id': 'acp-legacy', 'cwd': '/parent/work'}}
    assert branch_pin_model_config(legacy, policy) == {}
    legacy_crossed = {'fake_acp': {'session_id': 'acp-legacy', 'login_history_crossed': True}}
    assert branch_pin_model_config(legacy_crossed, policy) == {
        'fake_acp': {'login_history_crossed': True},
    }
    false_marker = {'fake_acp': {**mc['fake_acp'], 'login_history_crossed': False}}
    assert branch_pin_model_config(false_marker, policy) == {'fake_acp': {
        'login_id': 'primary', 'login_root_id': 'root-primary', 'login_model': 'model-a',
    }}


@pytest.mark.parametrize('binding', [
    {'fake_acp': {'login_id': 'primary', 'login_model': 'model-a'}},
    {'fake_acp': {'login_id': 'primary', 'login_root_id': 'root-primary', 'login_model': 'model-a',
                  'login_history_crossed': 'true'}},
    {'fake_acp': 'not-a-dict'},
])
def test_branch_pin_helper_refuses_partial_or_malformed_identity(request, binding):
    from agent.delegated_runtime import branch_pin_model_config
    from persistence.core.errors import AuthorityRefusal

    _register_fake_runtime(request, 'fake-agy', 'fake_agy_delegated', 'fake_acp', lambda **kwargs: None)
    policy = {'model': 'model-a',
              'config_json': json.dumps({'model': {'provider': 'fake-agy', 'default': 'model-a'}})}
    with pytest.raises(AuthorityRefusal) as refused:
        branch_pin_model_config(binding, policy)
    assert refused.value.reason == 'route_assignment_unavailable'
    assert refused.value.field == 'branch'


def test_branch_pin_helper_refuses_missing_runtime_owner_and_unknown_provider(request):
    from agent.delegated_runtime import branch_pin_model_config, unregister_delegated_runtime
    from persistence.core.errors import AuthorityRefusal

    _profile, spec = _register_fake_runtime(
        request, 'fake-agy', 'fake_agy_delegated', 'fake_acp', lambda **kwargs: None,
    )
    mc = {'fake_acp': {'login_id': 'primary', 'login_root_id': 'root-primary', 'login_model': 'model-a'}}
    policy = {'model': 'model-a',
              'config_json': json.dumps({'model': {'provider': 'fake-agy', 'default': 'model-a'}})}
    unregister_delegated_runtime('fake_agy_delegated', expected=spec)
    with pytest.raises(AuthorityRefusal) as refused:
        branch_pin_model_config(mc, policy)
    assert refused.value.reason == 'route_assignment_unavailable'
    assert refused.value.field == 'branch'

    unknown = {'model': 'model-a',
               'config_json': json.dumps({'model': {'provider': 'never-registered-agent', 'default': 'model-a'}})}
    with pytest.raises(AuthorityRefusal):
        branch_pin_model_config(mc, unknown)

    legacy = {'model': 'model-a', 'config_json': json.dumps({'model': {'default': 'model-a'}})}
    assert branch_pin_model_config(mc, legacy) == {}


@pytest.mark.asyncio
async def test_deferred_pick_forwards_route_assignment_unavailable_detail(monkeypatch):
    from types import SimpleNamespace
    from gateway import session_deferred_pick, session_mutations, session_persistence
    from persistence.core.errors import AuthorityRefusal

    async def no_receipt(*_args, **_kwargs):
        return False

    async def row(*_args, **_kwargs):
        return SimpleNamespace(runtime_revision=3, runtime_generation=1)

    store = SimpleNamespace(aio=SimpleNamespace(
        runtime=SimpleNamespace(has_mutation_receipt=no_receipt),
        sessions=SimpleNamespace(get=row),
    ))
    monkeypatch.setattr(session_persistence, 'authority_persistence', lambda _authority: store)

    async def refuse(*_args, **_kwargs):
        raise AuthorityRefusal('route_assignment_unavailable', field='model',
                               detail='Refresh the usage meter, then retry.')

    monkeypatch.setattr(session_mutations, 'write_mutation', refuse)
    ref = SimpleNamespace(session_id='sid-1')
    entry = {'principal_id': 'p', 'application_id': 'app-1', 'payload': {'model': 'model-b'}}
    result = await session_deferred_pick._commit(SimpleNamespace(), ref, entry, 'model')
    assert result == {
        'session_id': 'sid-1', 'operation': 'model', 'status': 'refused',
        'reason': 'route_assignment_unavailable',
        'detail': 'Refresh the usage meter, then retry.',
    }
