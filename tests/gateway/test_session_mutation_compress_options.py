"""Gateway ``/compress`` builds its native compressor with the session's own compression options.

``prepare_compress`` used to pass only protection counts into ``ContextCompressor``, so a manual ``/compress``
on a session configured for the 3-tier summary silently produced the flat layout (and the legacy tail) while
every automatic compaction used the configured one. These are unit-level checks: no gateway daemon is started.
"""
import asyncio
import contextlib
from types import SimpleNamespace
from unittest.mock import patch

from gateway import session_mutation_compress


class _Message:
    def __init__(self, role, content):
        self._message = {'role': role, 'content': content}

    def as_openai_message(self):
        return dict(self._message)


class _Store:
    def __init__(self, messages):
        self.messages = SimpleNamespace(read_conversation=lambda session_id: messages)
        self.sessions = SimpleNamespace(get=lambda session_id: None)


def _run_prepare(compression_options, captured):
    """Drive ``prepare_compress`` end to end with a fake authority, store and compressor factory."""
    messages = [_Message('user', 'early ask'), _Message('assistant', 'note'),
                _Message('user', 'later ask'), _Message('assistant', 'done')]
    config = {'compression': dict(compression_options), 'custom_providers': None}
    policy = SimpleNamespace(safe_mode=False, config=lambda authority: config)
    runtime = {'base_url': 'http://127.0.0.1:1/v1', 'api_key': 'k', 'provider': 'custom', 'api_mode': 'chat'}

    class _Compressor:
        def __init__(self, model, **kwargs):
            captured.update(kwargs)
            self.model = model
            self._last_summary_error = None
            self._last_compress_aborted = False
            self._last_compress_refused_would_grow = False
            self._last_summary_fallback_used = False

        def compress(self, head, **_kwargs):
            return [{'role': 'user', 'content': 'SUMMARY', '_compressed_summary': True}, *head[-2:]]

    authority = SimpleNamespace(runner=SimpleNamespace(
        _resolve_session_agent_runtime=lambda **kwargs: ('test/model', runtime)))
    live = SimpleNamespace(source=SimpleNamespace(platform='cli'), route='sess-1')
    prepared = {'snapshot': {'target': 'sess-1', 'receipt': {'policy': 'stored-policy'}}}

    async def _no_delegation(*_args, **_kwargs):
        return None

    with patch('gateway.session_policy.restore_policy', return_value=policy), \
            patch('gateway.session_policy.policy_scope', lambda *_a, **_k: contextlib.nullcontext()), \
            patch('gateway.session_persistence.authority_persistence', lambda _authority: _Store(messages)), \
            patch.object(session_mutation_compress, 'prepare_delegated_compress', _no_delegation), \
            patch.object(session_mutation_compress, '_plugin_engine', lambda *_a, **_k: None), \
            patch('agent.context_compressor.ContextCompressor', _Compressor):
        return asyncio.run(session_mutation_compress.prepare_compress(authority, live, {}, prepared))


def test_compress_forwards_tiered_summary_and_tail_mode() -> None:
    captured: dict = {}
    result = _run_prepare({'tiered_summary': True, 'tail_mode': 'legacy'}, captured)

    assert 'messages' in result, 'the compressed transcript is published'
    assert captured['tiered_summary'] is True
    assert captured['tail_mode'] == 'legacy'


def test_compress_uses_the_agent_init_defaults_when_the_keys_are_absent() -> None:
    captured: dict = {}
    _run_prepare({}, captured)

    assert captured['tiered_summary'] is True
    assert captured['tail_mode'] == 'lean'


def test_compress_honors_an_explicit_tiered_summary_opt_out() -> None:
    captured: dict = {}
    _run_prepare({'tiered_summary': False}, captured)

    assert captured['tiered_summary'] is False
    assert captured['tail_mode'] == 'lean'


def test_compress_parses_the_tiered_flag_the_way_agent_init_does() -> None:
    captured: dict = {}
    _run_prepare({'tiered_summary': 'yes', 'tail_mode': ' LEGACY '}, captured)

    assert captured['tiered_summary'] is True
    assert captured['tail_mode'] == 'legacy'
