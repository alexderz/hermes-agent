"""PluginManager discovers session-roles and loads it only when enabled."""

from __future__ import annotations

import pytest


@pytest.fixture
def managers():
    from hermes_cli.plugins import _reset_plugin_managers_for_tests

    _reset_plugin_managers_for_tests()
    yield
    _reset_plugin_managers_for_tests()


def _manager():
    from hermes_cli.plugins import PluginManager

    manager = PluginManager()
    manager.discover_and_load()
    return manager


def test_discovered_but_not_loaded_until_enabled(hermes_home, managers):
    manager = _manager()
    loaded = manager._plugins["session-roles"]
    assert loaded.manifest.source == "bundled"
    assert loaded.enabled is False
    assert "session_role" not in manager._plugin_tool_names
    assert "session-roles.role" not in manager._system_prompt_sections
    assert "plugin.session-roles.state" not in manager._plugin_rpc_methods


def test_enabled_plugin_registers_only_real_hooks(hermes_home, managers):
    (hermes_home / "config.yaml").write_text(
        "plugins:\n  enabled:\n    - session-roles\n",
        encoding="utf-8",
    )
    manager = _manager()
    loaded = manager._plugins["session-roles"]
    assert loaded.enabled is True
    assert loaded.error in (None, "")
    assert "session_role" in manager._plugin_tool_names
    assert "role" in manager._plugin_commands
    assert "role" in manager._cli_commands
    assert "session-roles.role" in manager._system_prompt_sections
    assert "plugin.session-roles.state" in manager._plugin_rpc_methods

    def ours(name):
        return [
            fn
            for fn in manager._hooks.get(name, [])
            if "session_roles" in getattr(fn, "__module__", "")
        ]

    assert ours("on_session_reset")
    assert ours("on_session_open")
    assert ours("on_session_end")
    assert ours("on_session_delete")
    assert ours("on_session_branch") == []
    section = manager._system_prompt_sections["session-roles.role"]
    rendered = section.content({"platform": "subagent", "session_id": "child"})
    assert rendered == ""
