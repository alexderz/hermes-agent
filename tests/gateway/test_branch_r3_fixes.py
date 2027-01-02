"""R3 follow-up: inline branch fail-closed, corrupt branch rows, nested runtime hints."""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from persistence.core.errors import AuthorityRefusal

_PIN = {'login_id': 'beta', 'login_root_id': 'ROOT_B', 'login_model': 'gemini-4-neon'}
_KEY = 'r3_acp'
_MODE = 'r3_fake_delegated'
_PROVIDER = 'r3-fake-agent'
_UNREGISTERED_MODE = 'r3_unregistered_delegated'
_UNKNOWN_PROVIDER = 'r3-never-registered-provider'


def _register_runtime(request, *, fork_session=None, key=_KEY, mode=_MODE, provider=_PROVIDER):
    from agent.delegated_runtime import (
        DelegatedRuntimeSpec, register_delegated_runtime, unregister_delegated_runtime,
    )
    from providers import register_provider
    from providers.base import ProviderProfile

    async def run_turn(agent, **kwargs):
        raise AssertionError('never runs')

    profile = ProviderProfile(
        name=provider, api_mode=mode, display_name=provider, description=provider,
        auth_type='oauth_external', base_url=f'{provider}://local',
        supports_streaming=True, supports_health_check=False, supports_model_listing=True,
    )
    register_provider(profile)
    spec = DelegatedRuntimeSpec(
        api_mode=mode, run_turn=run_turn, owns_authoritative_thread=True,
        supports_hermes_compaction=False, refuses_checkpoint_required=True,
        route_assignment=lambda **kwargs: None, route_assignment_key=key,
        **({'fork_session': fork_session} if fork_session is not None else {}),
    )
    register_delegated_runtime(spec, replace=True)

    def cleanup():
        unregister_delegated_runtime(mode, expected=spec)
        try:
            import providers as provider_registry
            if callable(getattr(provider_registry, 'unregister_provider', None)):
                provider_registry.unregister_provider(provider, expected=profile)
        except Exception:
            pass

    request.addfinalizer(cleanup)
    return profile, spec


def _refused(call):
    with pytest.raises(AuthorityRefusal) as caught:
        call()
    assert caught.value.reason == 'route_assignment_unavailable'
    assert caught.value.field == 'branch'
    return caught.value


# ---------------------------------------------------------------------------
# N1: unregistered delegated runtime / resolver error / absent metadata
# ---------------------------------------------------------------------------

def test_n1_cli_unregistered_runtime_refuses_before_branch_config(request):
    from agent.delegated_runtime_fork import cli_branch_config

    parent_mc = {'api_mode': _UNREGISTERED_MODE, _KEY: {**_PIN, 'login_history_crossed': True}}

    class Db:
        def get_session(self, sid):
            return {'model_config': json.dumps(parent_mc)}

    cli = SimpleNamespace(
        max_turns=4, reasoning_config={}, agent=SimpleNamespace(api_mode=_UNREGISTERED_MODE),
        _session_db=Db(),
    )
    _refused(lambda: cli_branch_config(cli, 'parent', 'child'))


def test_n1_cli_absent_agent_metadata_uses_parent_row_and_refuses_unregistered(request):
    from agent.delegated_runtime_fork import cli_branch_config

    parent_mc = {'api_mode': _UNREGISTERED_MODE, _KEY: {**_PIN, 'login_history_crossed': True}}

    class Db:
        def get_session(self, sid):
            return {'model_config': json.dumps(parent_mc)}

    cli = SimpleNamespace(max_turns=4, reasoning_config={}, agent=SimpleNamespace(), _session_db=Db())
    _refused(lambda: cli_branch_config(cli, 'parent', 'child'))


def test_n1_cli_registered_runtime_absent_agent_metadata_projects_parent_pin(request):
    from agent.delegated_runtime_fork import cli_branch_config

    _register_runtime(request)
    parent_mc = {'api_mode': _MODE, _KEY: {**_PIN, 'login_history_crossed': True}}

    class Db:
        def get_session(self, sid):
            return {'model_config': json.dumps(parent_mc)}

    cli = SimpleNamespace(max_turns=4, reasoning_config={}, agent=SimpleNamespace(), _session_db=Db())
    config = cli_branch_config(cli, 'parent', 'child')
    assert config[_KEY] == {**_PIN, 'login_history_crossed': True}


def test_n1_cli_unknown_provider_refuses(request):
    from agent.delegated_runtime_fork import cli_branch_config

    class Db:
        def get_session(self, sid):
            return {'model_config': json.dumps({_KEY: {**_PIN}})}

    cli = SimpleNamespace(
        max_turns=4, reasoning_config={}, provider=_UNKNOWN_PROVIDER,
        agent=SimpleNamespace(), _session_db=Db(),
    )
    _refused(lambda: cli_branch_config(cli, 'parent', 'child'))


@pytest.mark.asyncio
async def test_n1_messaging_unregistered_runtime_refuses(request):
    from gateway.slash_commands_session import GatewaySessionCommandsMixin

    parent_mc = {'api_mode': _UNREGISTERED_MODE, _KEY: {**_PIN, 'login_history_crossed': True}}

    async def async_get(sid):
        return SimpleNamespace(model_config=json.dumps(parent_mc))

    class Gateway:
        persistence = SimpleNamespace(aio=SimpleNamespace(sessions=SimpleNamespace(get=async_get)))

        def _resolve_session_agent_runtime(self, **_k):
            return 'gemini-4-neon', {'api_mode': _UNREGISTERED_MODE}

        def _cached_agent_for(self, *_a, **_k):
            return None

        async def _run_in_executor_with_context(self, fn):
            return fn()

    async def call():
        return await GatewaySessionCommandsMixin._delegated_branch_model_config(
            Gateway(), SimpleNamespace(), 'key', 'parent', 'child',
        )

    with pytest.raises(AuthorityRefusal) as caught:
        await call()
    assert (caught.value.reason, caught.value.field) == ('route_assignment_unavailable', 'branch')


@pytest.mark.asyncio
async def test_n1_messaging_resolver_error_uses_parent_row_and_refuses_unregistered(request):
    from gateway.slash_commands_session import GatewaySessionCommandsMixin

    parent_mc = {'api_mode': _UNREGISTERED_MODE, _KEY: {**_PIN, 'login_history_crossed': True}}

    async def async_get(sid):
        return SimpleNamespace(model_config=json.dumps(parent_mc))

    class Gateway:
        persistence = SimpleNamespace(aio=SimpleNamespace(sessions=SimpleNamespace(get=async_get)))

        def _resolve_session_agent_runtime(self, **_k):
            raise RuntimeError('resolver failed')

        def _cached_agent_for(self, *_a, **_k):
            return None

        async def _run_in_executor_with_context(self, fn):
            return fn()

    async def call():
        return await GatewaySessionCommandsMixin._delegated_branch_model_config(
            Gateway(), SimpleNamespace(), 'key', 'parent', 'child',
        )

    with pytest.raises(AuthorityRefusal) as caught:
        await call()
    assert (caught.value.reason, caught.value.field) == ('route_assignment_unavailable', 'branch')


@pytest.mark.asyncio
async def test_n1_messaging_resolver_error_registered_runtime_projects_parent_pin(request):
    from gateway.slash_commands_session import GatewaySessionCommandsMixin

    _register_runtime(request)
    parent_mc = {'api_mode': _MODE, _KEY: {**_PIN, 'login_history_crossed': True}}

    async def async_get(sid):
        return SimpleNamespace(model_config=json.dumps(parent_mc))

    class Gateway:
        persistence = SimpleNamespace(aio=SimpleNamespace(sessions=SimpleNamespace(get=async_get)))

        def _resolve_session_agent_runtime(self, **_k):
            raise RuntimeError('resolver failed')

        def _cached_agent_for(self, *_a, **_k):
            return None

        async def _run_in_executor_with_context(self, fn):
            return fn()

    config = await GatewaySessionCommandsMixin._delegated_branch_model_config(
        Gateway(), SimpleNamespace(), 'key', 'parent', 'child',
    )
    assert config[_KEY] == {**_PIN, 'login_history_crossed': True}


@pytest.mark.asyncio
async def test_n1_messaging_resolver_error_legacy_parent_still_branches_locally(request):
    from gateway.slash_commands_session import GatewaySessionCommandsMixin

    async def async_get(sid):
        return SimpleNamespace(model_config=json.dumps({'provider': 'anthropic'}))

    class Gateway:
        persistence = SimpleNamespace(aio=SimpleNamespace(sessions=SimpleNamespace(get=async_get)))

        def _resolve_session_agent_runtime(self, **_k):
            raise RuntimeError('no provider configured')

        def _cached_agent_for(self, *_a, **_k):
            return None

        async def _run_in_executor_with_context(self, fn):
            return fn()

    assert await GatewaySessionCommandsMixin._delegated_branch_model_config(
        Gateway(), SimpleNamespace(), 'key', 'parent', 'child',
    ) is None


@pytest.mark.asyncio
async def test_n1_api_unregistered_runtime_refuses_before_child_create(request):
    from gateway.platforms.api_server_fork import create_forked_session

    source = {'model': 'gemini-4-neon', 'model_config': {
        'api_mode': _UNREGISTERED_MODE, _KEY: {**_PIN, 'login_history_crossed': True},
    }}
    created = []

    class Sessions:
        async def create(self, spec):
            created.append(spec)

    async def store_get(sid):
        return None

    store = SimpleNamespace(aio=SimpleNamespace(sessions=SimpleNamespace(get=store_get)))
    with pytest.raises(AuthorityRefusal) as caught:
        await create_forked_session(SimpleNamespace(), Sessions(), store, source, 'parent', 'child')
    assert (caught.value.reason, caught.value.field) == ('route_assignment_unavailable', 'branch')
    assert created == []


@pytest.mark.asyncio
async def test_n1_api_source_missing_or_null_model_config_reads_parent_store(request):
    from gateway.platforms.api_server_fork import fork_patch_for_source

    _register_runtime(request)
    store_mc = {'api_mode': _MODE, _KEY: {**_PIN, 'login_history_crossed': True}}

    async def store_get(sid):
        return SimpleNamespace(model_config=json.dumps(store_mc))

    store = SimpleNamespace(aio=SimpleNamespace(sessions=SimpleNamespace(get=store_get)))
    for source in (
        {'model': 'gemini-4-neon'},
        {'model': 'gemini-4-neon', 'model_config': None},
    ):
        patch = await fork_patch_for_source(source, 'parent', 'child', store)
        assert patch[_KEY] == {**_PIN, 'login_history_crossed': True}


@pytest.mark.asyncio
async def test_n1_api_absent_source_metadata_unregistered_store_refuses(request):
    from gateway.platforms.api_server_fork import create_forked_session

    store_mc = {'api_mode': _UNREGISTERED_MODE, _KEY: {**_PIN, 'login_history_crossed': True}}

    async def store_get(sid):
        return SimpleNamespace(model_config=json.dumps(store_mc))

    store = SimpleNamespace(aio=SimpleNamespace(sessions=SimpleNamespace(get=store_get)))
    created = []

    class Sessions:
        async def create(self, spec):
            created.append(spec)

    source = {'model': 'gemini-4-neon'}
    with pytest.raises(AuthorityRefusal) as caught:
        await create_forked_session(SimpleNamespace(), Sessions(), store, source, 'parent', 'child')
    assert (caught.value.reason, caught.value.field) == ('route_assignment_unavailable', 'branch')
    assert created == []


@pytest.mark.asyncio
async def test_n1_api_resolver_error_uses_parent_row_metadata(request, monkeypatch):
    from gateway.platforms import api_server_fork

    _register_runtime(request)
    store_mc = {'api_mode': _MODE, _KEY: {**_PIN, 'login_history_crossed': True}}

    async def store_get(sid):
        return SimpleNamespace(model_config=json.dumps(store_mc))

    def broken_resolver(*_a, **_k):
        raise RuntimeError('resolver failed')

    monkeypatch.setattr('gateway.platforms.api_server._resolve_request_runtime_agent_kwargs', broken_resolver)
    store = SimpleNamespace(aio=SimpleNamespace(sessions=SimpleNamespace(get=store_get)))
    source = {'model': 'gemini-4-neon', 'model_config': None}
    patch = await api_server_fork.fork_patch_for_source(source, 'parent', 'child', store)
    assert patch[_KEY] == {**_PIN, 'login_history_crossed': True}


@pytest.mark.asyncio
async def test_n1_api_explicit_non_delegated_route_preserved(request):
    from gateway.platforms.api_server_fork import fork_patch_for_source

    async def store_get(sid):
        return SimpleNamespace(model_config=json.dumps({'api_mode': _UNREGISTERED_MODE}))

    store = SimpleNamespace(aio=SimpleNamespace(sessions=SimpleNamespace(get=store_get)))
    source = {'model': 'claude-opus-5-5', 'model_config': {'provider': 'anthropic'}}
    assert await fork_patch_for_source(source, 'parent', 'child', store) is None


# ---------------------------------------------------------------------------
# N4a: authoritative nested gateway_runtime provider/api_mode under auto policy
# ---------------------------------------------------------------------------

def test_n4a_nested_gateway_runtime_provider_and_mode_under_auto_policy(request):
    from agent.delegated_runtime import branch_pin_model_config

    _register_runtime(request)
    policy_auto = {'model': 'gemini-4-neon',
                   'config_json': json.dumps({'model': {'provider': 'auto'}})}
    mc_nested = {
        'provider': 'anthropic',
        'gateway_runtime': {'provider': _PROVIDER, 'api_mode': _MODE},
        _KEY: {**_PIN, 'login_history_crossed': True, 'acp_session_id': 'acp-parent'},
    }
    assert branch_pin_model_config(mc_nested, policy_auto) == {
        _KEY: {**_PIN, 'login_history_crossed': True},
    }


def test_n4a_explicit_non_delegated_policy_route_not_overridden_by_nested_row(request):
    from agent.delegated_runtime import branch_pin_model_config

    _register_runtime(request)
    policy_anthropic = {'model': 'claude-opus-5-5',
                        'config_json': json.dumps({'model': {'provider': 'anthropic'}})}
    mc_nested = {'gateway_runtime': {'provider': _PROVIDER, 'api_mode': _MODE},
                 _KEY: {**_PIN, 'login_history_crossed': True}}
    assert branch_pin_model_config(mc_nested, policy_anthropic) == {}


# ---------------------------------------------------------------------------
# N3: corrupt authoritative parent model_config in branch_in_transaction
# ---------------------------------------------------------------------------

def _real_branch_env(tmp_path, monkeypatch, request):
    from datetime import UTC, datetime
    from gateway.platforms.base import Platform, SessionSource
    from gateway.session import SessionEntry, build_session_key
    from persistence.authority.bindings import local_session_id
    from persistence_assembly import open_persistence, profile_scope

    _register_runtime(request)
    home = tmp_path / 'hermes'
    user = tmp_path / 'user'
    home.mkdir()
    user.mkdir()
    monkeypatch.setenv('HERMES_HOME', str(home))
    monkeypatch.setenv('HOME', str(user))
    store_cm = open_persistence(profile_scope(home=home))
    store = store_cm.__enter__()
    store.ready()
    now = datetime.now(UTC)
    sid = local_session_id(str(home), 'u1', 'req-parent')
    source = SessionSource(Platform.LOCAL, sid, user_id='u1', chat_type='dm')
    route = build_session_key(source)
    entry = SessionEntry(route, sid, now, now, origin=source, platform=Platform.LOCAL)
    policy = {
        'source': 'cli', 'model': 'gemini-4-neon', 'cwd': str(tmp_path),
        'config_json': json.dumps({'model': {'default': 'gemini-4-neon', 'provider': _PROVIDER}}),
        'request_json': json.dumps({'source': 'cli', 'model': 'gemini-4-neon'}),
    }
    receipt = {
        'profile_id': str(home), 'principal_id': 'u1', 'request_id': 'req-parent',
        'session_id': sid, 'route': route, 'entry': entry.to_dict(), 'policy': policy,
    }
    from persistence.sqlite.authority._local import commit_local_session
    epoch = store.runtime.begin_epoch(instance_id='r3-test')
    commit_local_session(
        store.bindings._store.holder(), epoch=epoch, receipt=receipt, client_request={},
        created_source='cli', model_config={_KEY: {**_PIN, 'login_history_crossed': True}},
    )
    holder = store.bindings._store.holder()

    def seed(conn):
        conn.execute(
            "INSERT INTO messages(session_id,role,content,timestamp) VALUES(?,?,?,?)",
            (sid, 'user', 'hello', now.timestamp()),
        )

    holder._execute_write(seed)
    return store_cm, store, holder, sid


def test_n3_corrupt_parent_model_config_refuses_without_child_row(tmp_path, monkeypatch, request):
    from persistence.sqlite.authority._mutation_publish import branch_in_transaction

    store_cm, _store, holder, sid = _real_branch_env(tmp_path, monkeypatch, request)
    try:
        def corrupt(conn):
            conn.execute('UPDATE sessions SET model_config=? WHERE id=?', ('{broken', sid))

        holder._execute_write(corrupt)

        def run(conn):
            return branch_in_transaction(holder, conn, sid, {}, prepared=None)

        with pytest.raises(AuthorityRefusal) as caught:
            holder._execute_write(run)
        assert (caught.value.reason, caught.value.field) == ('route_assignment_unavailable', 'branch')

        def count_children(conn):
            return conn.execute("SELECT COUNT(*) FROM sessions WHERE parent_session_id=?", (sid,)).fetchone()[0]

        assert holder._execute_write(count_children) == 0
    finally:
        store_cm.__exit__(None, None, None)


# ---------------------------------------------------------------------------
# Real command entry points: refusal happens before child creation / parent end
# ---------------------------------------------------------------------------

def test_n1_cli_branch_command_refusal_has_no_side_effects(monkeypatch, capsys):
    from hermes_cli.cli_commands_mixin import CLICommandsMixin

    parent_mc = {'api_mode': _UNREGISTERED_MODE, _KEY: {**_PIN, 'login_history_crossed': True}}
    calls = {'create': 0, 'end': 0}

    class DB:
        def get_next_title_in_lineage(self, _title):
            return 'branch'

        def get_session_title(self, _sid):
            return 'parent'

        def get_session(self, _sid):
            return {'model_config': json.dumps(parent_mc), 'system_prompt': 'sys'}

        def create_session(self, **_kwargs):
            calls['create'] += 1

        def append_messages_batch(self, *_a, **_k):
            return None

        def set_session_title(self, *_a, **_k):
            return None

        def end_session(self, *_a, **_k):
            calls['end'] += 1

    def end_current(_cli, _reason):
        calls['end'] += 1

    monkeypatch.setattr('hermes_cli.cli_commands_mixin._end_current_session', end_current)
    monkeypatch.setattr('hermes_cli.cli_commands_mixin._sync_agent_to_session', lambda *a, **k: None)
    monkeypatch.setattr('cli._sync_process_session_id', lambda _sid: None)
    agent = SimpleNamespace(api_mode=_UNREGISTERED_MODE, _cached_system_prompt='sys')
    cli = SimpleNamespace(
        _agent_running=False,
        conversation_history=[{'role': 'user', 'content': 'hello'}],
        session_id='parent-session',
        model='gemini-4-neon',
        max_turns=4,
        reasoning_config={},
        session_start=None,
        _pending_title=None,
        _resumed=False,
        agent=agent,
        _session_db=DB(),
        _new_session_id=lambda _now, **_k: 'child-session',
        _title_session_id=lambda: 'parent-session',
    )
    CLICommandsMixin._handle_branch_command(cli, '/branch')
    out = capsys.readouterr().out
    assert 'child-session' not in out
    assert cli.session_id == 'parent-session'
    assert calls == {'create': 0, 'end': 0}


@pytest.mark.asyncio
async def test_n1_messaging_branch_command_refusal_has_no_side_effects(tmp_path, monkeypatch):
    from gateway.config import GatewayConfig, Platform
    from gateway.platforms.event import MessageEvent
    from gateway.session import SessionSource, SessionStore
    from tests.fixtures.storage_holder import raw_holder
    from tests.fixtures.storage_read import session_row
    from tests.fixtures.storage_seed import seed_messages

    home = tmp_path / 'home'
    user = tmp_path / 'user'
    home.mkdir()
    user.mkdir()
    monkeypatch.setenv('HERMES_HOME', str(home))
    monkeypatch.setenv('HOME', str(user))
    config = GatewayConfig()
    store = SessionStore(sessions_dir=tmp_path, config=config)
    try:
        source = SessionSource(
            platform=Platform.TELEGRAM, user_id='170829464', chat_id='170829464',
            chat_type='dm', thread_id='544520',
        )
        parent = store.get_or_create_session(source)
        seed_messages(store.persistence, parent.session_id, {'role': 'user', 'content': 'hello'})
        parent_mc = {'api_mode': _UNREGISTERED_MODE, _KEY: {**_PIN, 'login_history_crossed': True}}
        raw_holder(store.persistence)._execute_write(lambda conn: conn.execute(
            'UPDATE sessions SET model_config=? WHERE id=?', (json.dumps(parent_mc), parent.session_id),
        ))

        from gateway.run import GatewayRunner

        class _Runner(GatewayRunner):
            persistence = None

        runner = object.__new__(_Runner)
        runner.adapters = {}
        runner.config = {}
        runner._background_tasks = set()
        runner._running_agents = {}
        runner._agent_cache_lock = None
        runner.session_store = store
        runner.persistence = store.persistence
        runner._pending_skills_reload_notes = {}
        runner._resolve_session_agent_runtime = lambda **_k: ('gemini-4-neon', {'api_mode': _UNREGISTERED_MODE})

        event = MessageEvent(text='/branch', source=source, message_id='m1')
        with pytest.raises(AuthorityRefusal) as caught:
            await runner._handle_branch_command(event)
        assert (caught.value.reason, caught.value.field) == ('route_assignment_unavailable', 'branch')
        row = session_row(store.persistence, parent.session_id)
        assert row['end_reason'] is None and row['ended_at'] is None
        with raw_holder(store.persistence)._read_ctx() as conn:
            children = conn.execute(
                'SELECT COUNT(*) FROM sessions WHERE parent_session_id=?', (parent.session_id,),
            ).fetchone()[0]
        assert children == 0
    finally:
        store.close_all_db_handles()


@pytest.mark.asyncio
async def test_n1_api_fork_endpoint_refusal_leaves_parent_and_no_child(tmp_path, api_store):
    from aiohttp import web
    from aiohttp.test_utils import TestClient, TestServer
    from gateway.config import PlatformConfig
    from gateway.platforms.api_server import APIServerAdapter
    from hermes_constants import get_hermes_home
    from persistence_assembly import open_persistence, profile_scope
    from tests.fixtures.storage_read import session_row
    from tests.fixtures.storage_seed import seed_session

    db = open_persistence(profile_scope(home=tmp_path))
    api_store(db)
    adapter = APIServerAdapter(PlatformConfig(enabled=True))
    adapter._home_stores[str(get_hermes_home())] = db
    try:
        seed_session(db, 'parent', 'api_server', model_config={
            'api_mode': _UNREGISTERED_MODE, _KEY: {**_PIN, 'login_history_crossed': True},
        })
        app = web.Application()
        app.router.add_post('/api/sessions/{session_id}/fork', adapter._handle_fork_session)
        async with TestClient(TestServer(app)) as cli:
            resp = await cli.post('/api/sessions/parent/fork', json={'id': 'child'})
            assert resp.status >= 400
        assert session_row(db, 'parent')['end_reason'] is None
        assert session_row(db, 'child') is None
    finally:
        db.close()
