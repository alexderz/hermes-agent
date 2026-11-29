"""The gateway model picker discovers plugins before it builds its options payload.

A standalone provider plugin registers its picker source at load time and nothing else on this path
imports ``model_tools``, so without an explicit ``discover_plugins()`` its provider is missing from
every gateway-built picker (Webapp, Desktop, TUI).
"""
from types import SimpleNamespace

import pytest


def _connection(home):
    return SimpleNamespace(
        authority=SimpleNamespace(profile_id=str(home), agent=lambda ref: None),
    )


def _ctx():
    ctx = SimpleNamespace(current_provider='', with_overrides=lambda **kwargs: ctx)
    return ctx


@pytest.fixture
def home(monkeypatch):
    """The profile home real ``_profile_runtime_scope`` binds, pinned to the test's HERMES_HOME."""
    from gateway import run
    from hermes_constants import get_hermes_home

    profile = get_hermes_home()
    profile.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(run, '_hermes_home', profile)
    return profile


@pytest.mark.asyncio
async def test_model_options_discovers_plugins_before_building_the_picker(home, monkeypatch):
    from gateway import session_config

    order: list[str] = []
    ctx = _ctx()
    monkeypatch.setattr(session_config, '_authorize', lambda connection, ref, params: None)
    monkeypatch.setattr('hermes_cli.plugins.discover_plugins', lambda: order.append('discover'))
    monkeypatch.setattr('hermes_cli.inventory.load_picker_context',
                        lambda: (order.append('picker'), ctx)[1])
    monkeypatch.setattr('hermes_cli.inventory.build_model_options_payload',
                        lambda context, **kwargs: {'order': list(order)})

    result = await session_config.model_options(
        _connection(home), SimpleNamespace(session_id='s'), {'include_unconfigured': True})
    assert result == {'order': ['discover', 'picker']}


@pytest.mark.asyncio
async def test_a_failing_plugin_load_does_not_break_the_model_picker(home, monkeypatch):
    from gateway import session_config

    monkeypatch.setattr(session_config, '_authorize', lambda connection, ref, params: None)

    def _boom():
        raise RuntimeError('plugin import exploded')

    monkeypatch.setattr('hermes_cli.plugins.discover_plugins', _boom)
    monkeypatch.setattr('hermes_cli.inventory.load_picker_context', _ctx)
    monkeypatch.setattr('hermes_cli.inventory.build_model_options_payload',
                        lambda context, **kwargs: {'provider': context.current_provider or 'default'})

    result = await session_config.model_options(_connection(home), SimpleNamespace(session_id='s'), {})
    assert result == {'provider': 'default'}
