"""Absorbed bundled plugin enablement aliases keep old profiles loading the successor."""

from __future__ import annotations

import json

import pytest

from hermes_cli.plugin_identity import (
    ABSORBED_PLUGIN_ALIASES,
    absorbed_enablement_aliases,
    absorbed_enablement_active,
)


@pytest.fixture
def managers():
    from hermes_cli.plugins import _reset_plugin_managers_for_tests

    _reset_plugin_managers_for_tests()
    yield
    _reset_plugin_managers_for_tests()


def _write_profile_home(tmp_path, monkeypatch, enabled, disabled):
    home = tmp_path / "profile-home"
    (home / "plugins").mkdir(parents=True)
    (home / "config.yaml").write_text(
        json.dumps(
            {"plugins": {"enabled": list(enabled), "disabled": list(disabled)}}
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("HERMES_HOME", str(home))
    return home


def _load_manager():
    from hermes_cli.plugins import PluginManager

    manager = PluginManager()
    manager.discover_and_load()
    return manager


def _loaded(manager, key):
    plugin = manager._plugins.get(key)
    return bool(plugin is not None and plugin.enabled and not plugin.error)


def _keys():
    from hermes_cli.plugins_cmd import _discover_all_plugins

    return {entry[5] for entry in _discover_all_plugins()}


def test_absorbed_alias_table_and_ownership():
    assert ABSORBED_PLUGIN_ALIASES["projects"] == frozenset({"session-roles"})
    assert absorbed_enablement_aliases("projects") == frozenset({"session-roles"})
    assert absorbed_enablement_aliases("projects", {"session-roles"}) == frozenset()
    assert absorbed_enablement_aliases("other") == frozenset()
    assert absorbed_enablement_active("projects", {"session-roles"}, set())
    assert not absorbed_enablement_active(
        "projects", {"session-roles"}, {"session-roles"}
    )
    assert not absorbed_enablement_active(
        "projects", {"session-roles"}, set(), {"session-roles"}
    )


def test_old_session_roles_enable_loads_bundled_projects_and_migrates(
    tmp_path, monkeypatch, managers, caplog
):
    home = _write_profile_home(tmp_path, monkeypatch, ["session-roles"], [])
    legacy = home / "plugin-data" / "session-roles"
    legacy.mkdir(parents=True)
    (legacy / "assignments.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "assignments": {
                    "legacy-chat": {
                        "role": "chief",
                        "source": "explicit",
                        "updated_at": 1,
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    manager = _load_manager()

    assert _loaded(manager, "projects")
    assert {"project_role", "session_role"} <= set(manager._plugin_tool_names)
    assert "role" in manager._plugin_commands
    assert "Removed Hermes plugin session-roles" not in caplog.text
    projects_module = manager._plugins["projects"].module
    payload = json.loads(projects_module.handle_session_role({"action": "list"}))
    assert payload["ok"] is True
    from plugins.projects.roles_store import MIGRATION_KEY
    from plugins.projects.store import ProjectStore

    store = ProjectStore(home / "plugin-data" / "projects" / "projects.db")
    assert store.get_meta(MIGRATION_KEY) is not None
    assert store.get_role("legacy-chat")["role"] == "chief"

    from hermes_cli import plugins_cmd
    from hermes_cli.web_server_dashboard import (
        _plugin_api_mount_skip_reason,
        _plugin_runtime_status,
    )

    keys = _keys()
    assert plugins_cmd._plugin_status(
        "projects", {"session-roles"}, set(), key="projects", source="bundled", keys=keys
    ) == "enabled"
    assert _plugin_runtime_status(
        {"projects"}, {"session-roles"}, set(), keys=keys, source="bundled"
    ) == "enabled"
    assert _plugin_api_mount_skip_reason(
        {"name": "projects", "source": "bundled"},
        {"session-roles"},
        set(),
        keys=keys,
    ) is None


def test_old_session_roles_enabled_and_disabled_does_not_load_projects(
    tmp_path, monkeypatch, managers
):
    _write_profile_home(tmp_path, monkeypatch, ["session-roles"], ["session-roles"])
    manager = _load_manager()
    assert not _loaded(manager, "projects")

    from hermes_cli import plugins_cmd
    from hermes_cli.web_server_dashboard import (
        _plugin_api_mount_skip_reason,
        _plugin_runtime_status,
    )

    keys = _keys()
    assert plugins_cmd._plugin_status(
        "projects", {"session-roles"}, {"session-roles"}, key="projects",
        source="bundled", keys=keys,
    ) == "not enabled"
    assert _plugin_runtime_status(
        {"projects"}, {"session-roles"}, {"session-roles"}, keys=keys, source="bundled"
    ) == "inactive"
    assert _plugin_api_mount_skip_reason(
        {"name": "projects", "source": "bundled"},
        {"session-roles"},
        {"session-roles"},
        keys=keys,
    ) is not None


def test_explicit_projects_disable_wins_over_old_alias(tmp_path, monkeypatch, managers):
    _write_profile_home(tmp_path, monkeypatch, ["session-roles"], ["projects"])
    manager = _load_manager()
    assert not _loaded(manager, "projects")

    from hermes_cli import plugins_cmd
    from hermes_cli.web_server_dashboard import (
        _plugin_api_mount_skip_reason,
        _plugin_runtime_status,
    )

    keys = _keys()
    assert plugins_cmd._plugin_status(
        "projects", {"session-roles"}, {"projects"}, key="projects",
        source="bundled", keys=keys,
    ) == "disabled"
    assert _plugin_runtime_status(
        {"projects"}, {"session-roles"}, {"projects"}, keys=keys, source="bundled"
    ) == "disabled"
    assert _plugin_api_mount_skip_reason(
        {"name": "projects", "source": "bundled"},
        {"session-roles"},
        {"projects"},
        keys=keys,
    ) == "explicitly disabled"


def test_projects_enabled_with_retired_name_disabled_still_loads(
    tmp_path, monkeypatch, managers
):
    _write_profile_home(tmp_path, monkeypatch, ["projects"], ["session-roles"])
    manager = _load_manager()
    assert _loaded(manager, "projects")


def test_empty_enabled_keeps_projects_opt_in(tmp_path, monkeypatch, managers):
    _write_profile_home(tmp_path, monkeypatch, [], [])
    manager = _load_manager()
    assert not _loaded(manager, "projects")

    from hermes_cli import plugins_cmd
    from hermes_cli.web_server_dashboard import (
        _plugin_api_mount_skip_reason,
        _plugin_runtime_status,
    )

    keys = _keys()
    assert plugins_cmd._plugin_status(
        "projects", set(), set(), key="projects", source="bundled", keys=keys
    ) == "not enabled"
    assert _plugin_runtime_status(
        {"projects"}, set(), set(), keys=keys, source="bundled"
    ) == "inactive"
    assert _plugin_api_mount_skip_reason(
        {"name": "projects", "source": "bundled"}, set(), set(), keys=keys
    ) is not None


def test_separate_user_session_roles_plugin_owns_the_alias(
    tmp_path, monkeypatch, managers
):
    home = _write_profile_home(tmp_path, monkeypatch, ["session-roles"], [])
    owned = home / "plugins" / "session-roles"
    owned.mkdir(parents=True)
    (owned / "plugin.yaml").write_text(
        "name: session-roles\nversion: 1.0.0\ndescription: separate plugin\n",
        encoding="utf-8",
    )
    (owned / "__init__.py").write_text(
        "def register(ctx):\n    pass\n", encoding="utf-8"
    )

    manager = _load_manager()

    assert _loaded(manager, "session-roles")
    assert not _loaded(manager, "projects")
    assert absorbed_enablement_aliases("projects", _keys()) == frozenset()

    from hermes_cli import plugins_cmd
    from hermes_cli.web_server_dashboard import (
        _plugin_api_mount_skip_reason,
        _plugin_runtime_status,
    )

    keys = _keys()
    assert plugins_cmd._plugin_status(
        "projects", {"session-roles"}, set(), key="projects", source="bundled", keys=keys
    ) == "not enabled"
    assert _plugin_runtime_status(
        {"projects"}, {"session-roles"}, set(), keys=keys, source="bundled"
    ) == "inactive"
    assert _plugin_api_mount_skip_reason(
        {"name": "projects", "source": "bundled"},
        {"session-roles"},
        set(),
        keys=keys,
    ) is not None
