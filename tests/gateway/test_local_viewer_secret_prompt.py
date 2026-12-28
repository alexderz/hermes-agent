"""A local viewer's turn asks for a skill's missing env var through main's masked secret panel
(``secret`` server→client request), and the gateway saves the answer in the profile ``.env``. Before,
a gateway surface only returned the "secure secret entry is not available" hint."""
import threading
import time
from types import SimpleNamespace

import pytest

from gateway.config import Platform


class _Peer:
    def __init__(self):
        self.frames = []

    def write(self, frame):
        self.frames.append(frame)
        return True

    def close(self):
        pass


def _turn(platform):
    from gateway.session_events import SessionEvents
    events, peer = SessionEvents(), _Peer()
    events.fanout.attach(peer)
    authority = SimpleNamespace(sessions={'s1': SimpleNamespace(event_stream=events)})
    turn = SimpleNamespace(_approval_owner=(authority, 's1', 1),
                           _ctx=SimpleNamespace(source=SimpleNamespace(platform=platform)))
    return turn, peer


def _wait_for(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline
        time.sleep(0.01)


def _answer_when_asked(peer, value):
    from gateway.session_server_requests import resolve
    _wait_for(lambda: any(f.get('method') == 'secret' for f in peer.frames))
    request = next(f for f in peer.frames if f.get('method') == 'secret')
    resolve({'jsonrpc': '2.0', 'id': request['id'], 'result': {'value': value}})
    return request


def test_local_viewer_turn_prompts_and_saves_the_secret(monkeypatch):
    from gateway.session_secret_prompt import secret_prompt_scope
    from tools.skills_tool_setup import _capture_required_environment_variables
    saved = []
    from hermes_cli import config
    monkeypatch.setattr(config, 'save_env_value_secure',
                        lambda key, value: saved.append((key, value)) or {'success': True, 'stored_as': key,
                                                                          'validated': False})
    monkeypatch.setenv('HERMES_GATEWAY_SESSION', '1')  # a gateway surface: the hint path before this fix
    monkeypatch.delenv('HERMES_INTERACTIVE', raising=False)
    turn, peer = _turn(Platform.LOCAL)
    out = {}
    with secret_prompt_scope(turn, SimpleNamespace()):
        # A tool worker thread, started the way the agent starts them (context propagated).
        from tools.context import propagate_context_to_thread
        worker = threading.Thread(target=propagate_context_to_thread(lambda: out.update(
            _capture_required_environment_variables('hab-skill', [{'name': 'HAB_KEY', 'prompt': 'Enter the key'}]))))
        worker.start()
        request = _answer_when_asked(peer, 'sekrit')
        worker.join(5)
    assert request['params'] == {'session_id': 's1', 'env_var': 'HAB_KEY', 'prompt': 'Enter the key',
                                 'metadata': {'skill_name': 'hab-skill'}}
    from tui_gateway.contracts.registry import SERVER_REQUESTS, validate_params
    assert validate_params(SERVER_REQUESTS['secret'], request['params'])[1] is None
    assert saved == [('HAB_KEY', 'sekrit')]
    assert out['missing_names'] == [] and out['gateway_setup_hint'] is None
    assert not any('sekrit' in repr(f) for f in peer.frames)


def test_interactive_secret_wait_has_no_deadline_and_interrupts(monkeypatch):
    from gateway import session_server_requests
    from gateway.session_finite import finite_turn_scope
    from gateway.session_secret_prompt import secret_prompt_scope
    from tools.skills_tool_setup import _capture_required_environment_variables
    from tools.context import propagate_context_to_thread

    turn, peer = _turn(Platform.LOCAL)
    agent = SimpleNamespace(_interrupt_requested=False)
    options = {}
    original = session_server_requests.ask_viewer_result

    def capture_options(*args, **kwargs):
        options.update(kwargs)
        return original(*args, **kwargs)

    monkeypatch.setattr(session_server_requests, 'ask_viewer_result', capture_options)
    out = {}
    with finite_turn_scope(False), secret_prompt_scope(turn, agent):
        worker = threading.Thread(target=propagate_context_to_thread(lambda: out.update(
            _capture_required_environment_variables('hab-skill', [{'name': 'HAB_KEY', 'prompt': 'p'}]))))
        worker.start()
        try:
            _wait_for(lambda: any(f.get('method') == 'secret' for f in peer.frames))
            request = next(f for f in peer.frames if f.get('method') == 'secret')
            assert options['timeout'] is None
            assert options['wait_for_viewer'] is True
        finally:
            agent._interrupt_requested = True
            worker.join(5)
    assert not worker.is_alive()
    assert out['setup_skipped'] is True
    _wait_for(lambda: any(
        f.get('method') == 'event'
        and f.get('params', {}).get('type') == 'request.cancel'
        and f.get('params', {}).get('session_id') == 's1'
        and f.get('params', {}).get('payload') == {
            'id': request['id'], 'method': 'secret', 'reason': 'interrupted'
        }
        for f in peer.frames
    ))


def test_interactive_secret_replays_after_viewer_reconnect():
    from gateway.session_finite import finite_turn_scope
    from gateway.session_secret_prompt import secret_prompt_scope
    from gateway.session_server_requests import open_requests, resolve
    from tools.skills_tool_setup import _capture_required_environment_variables
    from tools.context import propagate_context_to_thread

    turn, peer = _turn(Platform.LOCAL)
    events = turn._approval_owner[0].sessions['s1'].event_stream
    events.fanout.detach(peer)
    agent = SimpleNamespace(_interrupt_requested=False)
    out = {}
    with finite_turn_scope(False), secret_prompt_scope(turn, agent):
        worker = threading.Thread(target=propagate_context_to_thread(lambda: out.update(
            _capture_required_environment_variables('hab-skill', [{'name': 'HAB_KEY', 'prompt': 'p'}]))))
        worker.start()
        try:
            _wait_for(lambda: bool(open_requests(events, 's1')))
            request = open_requests(events, 's1')[0]
            assert request['method'] == 'secret'
            assert request['params']['env_var'] == 'HAB_KEY'
            events.fanout.attach(peer)
            assert resolve({'id': request['id'], 'result': {'value': ''}})
            worker.join(5)
            assert not worker.is_alive(), 'Cancel alone must release the secret worker'
            assert agent._interrupt_requested is False
        finally:
            if worker.is_alive():
                agent._interrupt_requested = True
                worker.join(5)
    assert not worker.is_alive()
    assert out['setup_skipped'] is True
    assert open_requests(events, 's1') == []


def test_finite_secret_with_no_viewer_refuses_without_waiting():
    from gateway.session_finite import finite_turn_scope
    from gateway.session_secret_prompt import secret_prompt_scope
    from tools.skills_tool_setup import _capture_required_environment_variables

    turn, peer = _turn(Platform.LOCAL)
    turn._approval_owner[0].sessions['s1'].event_stream.fanout.detach(peer)
    with finite_turn_scope(True), secret_prompt_scope(turn, SimpleNamespace()):
        out = _capture_required_environment_variables('hab-skill', [{'name': 'HAB_KEY', 'prompt': 'p'}])
    # A finite run has nobody to answer (#174895): it refuses without asking.
    assert out['missing_names'] == ['HAB_KEY'] and peer.frames == []


def test_skipped_secret_stays_missing(monkeypatch):
    from gateway.session_secret_prompt import secret_prompt_scope
    from tools.skills_tool_setup import _capture_required_environment_variables
    turn, peer = _turn(Platform.LOCAL)
    out = {}
    with secret_prompt_scope(turn, SimpleNamespace()):
        # A tool worker thread, started the way the agent starts them (context propagated).
        from tools.context import propagate_context_to_thread
        worker = threading.Thread(target=propagate_context_to_thread(lambda: out.update(
            _capture_required_environment_variables('hab-skill', [{'name': 'HAB_KEY', 'prompt': 'Enter the key'}]))))
        worker.start()
        _answer_when_asked(peer, '')
        worker.join(5)
    assert out['missing_names'] == ['HAB_KEY'] and out['setup_skipped'] is True


@pytest.mark.parametrize('platform', [Platform.TELEGRAM])
def test_messaging_turn_keeps_the_unsupported_hint(monkeypatch, platform):
    from gateway.session_secret_prompt import secret_prompt_scope
    from tools.skills_tool_setup import _capture_required_environment_variables
    monkeypatch.setenv('HERMES_GATEWAY_SESSION', '1')
    monkeypatch.delenv('HERMES_INTERACTIVE', raising=False)
    turn, peer = _turn(platform)
    with secret_prompt_scope(turn, SimpleNamespace()):
        out = _capture_required_environment_variables('hab-skill', [{'name': 'HAB_KEY', 'prompt': 'p'}])
    assert out['gateway_setup_hint'] and peer.frames == []


def test_secret_prompt_scope_uses_authority_profile_id_without_ambient_override(tmp_path, monkeypatch):
    """A secondary authority without an ambient home override still writes only to authority.profile_id."""
    import os
    from agent.runtime_scope import bind_profile_scope
    from gateway.session_secret_prompt import secret_prompt_scope
    from hermes_cli.config import load_env
    from hermes_constants import get_hermes_home_override
    from tools.skills_tool_setup import resolve_secret_capture_callback

    default_home = tmp_path / "default"
    secondary_home = tmp_path / "profiles" / "secondary"
    default_home.mkdir(parents=True)
    secondary_home.mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(default_home))
    monkeypatch.delenv("STANDALONE_SEC_KEY", raising=False)
    assert get_hermes_home_override() is None

    turn, peer = _turn(Platform.LOCAL)
    authority = turn._approval_owner[0]
    authority.profile_id = str(secondary_home)

    sentinel = "authority-" + "sec-value-81a9"
    out = {}
    with secret_prompt_scope(turn, SimpleNamespace()):
        cb = resolve_secret_capture_callback()
        assert cb is not None
        worker = threading.Thread(target=lambda: out.update(cb("STANDALONE_SEC_KEY", "Enter key")))
        worker.start()
        _answer_when_asked(peer, sentinel)
        worker.join(5)

    assert out.get("success") is True and out.get("skipped") is False
    assert not (default_home / ".env").exists()
    assert "STANDALONE_SEC_KEY" not in os.environ
    with bind_profile_scope(secondary_home, hydrate_secrets=False):
        assert load_env()["STANDALONE_SEC_KEY"] == sentinel


@pytest.mark.parametrize('run', ['finite', 'scheduled'])
def test_a_run_nobody_can_answer_never_asks_for_the_secret(monkeypatch, run):
    """``-z``, ``chat -q``, stream-json, and a scheduled job started from an open chat, which inherits the
    chat's callback: each held skill_view for the whole SECRET_TIMEOUT_S, then returned this same result."""
    from gateway import session_secret_prompt
    from gateway.session_context import _VAR_MAP
    from gateway.session_finite import finite_turn_scope
    from tools.skills_tool_setup import _capture_required_environment_variables
    monkeypatch.setattr(session_secret_prompt, 'SECRET_TIMEOUT_S', 0.5)  # base asks: fail without its 120 s
    monkeypatch.setenv('HERMES_GATEWAY_SESSION', '1')
    monkeypatch.delenv('HERMES_INTERACTIVE', raising=False)
    turn, peer = _turn(Platform.LOCAL)
    with finite_turn_scope(run == 'finite'), session_secret_prompt.secret_prompt_scope(turn, SimpleNamespace()):
        token = _VAR_MAP['HERMES_CRON_SESSION'].set('1' if run == 'scheduled' else '')
        try:
            out = _capture_required_environment_variables('hab-skill', [{'name': 'HAB_KEY', 'prompt': 'p'}])
        finally:
            _VAR_MAP['HERMES_CRON_SESSION'].reset(token)
    assert peer.frames == []
    assert out['missing_names'] == ['HAB_KEY'] and out['gateway_setup_hint']
