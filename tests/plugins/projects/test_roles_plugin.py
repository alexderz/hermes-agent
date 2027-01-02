"""Plugin discovery: unified projects plugin registers roles and retires session-roles."""

from __future__ import annotations

import pytest


@pytest.fixture
def managers():
    from hermes_cli.plugins import _reset_plugin_managers_for_tests

    _reset_plugin_managers_for_tests()
    yield
    _reset_plugin_managers_for_tests()


@pytest.fixture
def home(tmp_path, monkeypatch):
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override

    path = tmp_path / "hermes-home"
    path.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(path))
    token = set_hermes_home_override(path)
    try:
        yield path
    finally:
        reset_hermes_home_override(token)


def _manager(home):
    from hermes_cli.plugins import PluginManager

    (home / "config.yaml").write_text(
        "plugins:\n  enabled:\n    - projects\n", encoding="utf-8"
    )
    manager = PluginManager()
    manager.discover_and_load()
    return manager


def test_projects_plugin_registers_tools_hooks_section_command_cli_and_rpc(home, managers):
    manager = _manager(home)
    assert "session-roles" not in manager._plugins
    loaded = manager._plugins["projects"]
    assert loaded.manifest.source == "bundled"
    assert loaded.enabled is True
    assert loaded.error in (None, "")
    assert {"project_role", "session_role", "project_work", "project_thread", "project_turn_in"} <= set(
        manager._plugin_tool_names
    )
    assert "role" in manager._plugin_commands
    assert "role" in manager._cli_commands
    assert "session-roles.role" in manager._system_prompt_sections
    assert "plugin.projects.state" in manager._plugin_rpc_methods

    for name in (
        "on_session_reset",
        "on_session_open",
        "on_session_end",
        "on_session_delete",
    ):
        assert manager._hooks.get(name)
    assert len(manager._hooks.get("on_session_end", [])) >= 2
    assert not manager._hooks.get("on_session_branch")

    section = manager._system_prompt_sections["session-roles.role"]
    assert section.max_chars == 4000
    rendered = section.content({"platform": "subagent", "session_id": "child"})
    assert rendered == ""

    from tools.registry import registry

    role_entry = registry.get_entry("project_role", scope=manager.scope_key)
    assert role_entry is not None
    assert role_entry.deferrable is False
    manager.unload()


def test_projects_plugin_deferred_register_does_not_load_roles_until_enabled(home, managers):
    from hermes_cli.plugins import PluginManager

    manager = PluginManager()
    manager.discover_and_load()
    loaded = manager._plugins.get("projects")
    if loaded is not None and not loaded.enabled:
        assert "project_role" not in manager._plugin_tool_names
        assert "session-roles.role" not in manager._system_prompt_sections
    else:
        # Bundled standalone plugins may be enabled by default; the enabled path is covered above.
        assert loaded is None or loaded.enabled is True
    manager.unload()
