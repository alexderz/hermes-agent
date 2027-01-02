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


def test_plugin_status_without_keys_detects_alias_and_user_override(
    tmp_path, monkeypatch, managers
):
    home = _write_profile_home(tmp_path, monkeypatch, ["session-roles"], [])
    from hermes_cli import plugins_cmd

    assert plugins_cmd._plugin_status(
        "projects", {"session-roles"}, set(), key="projects", source="bundled"
    ) == "enabled"

    owned = home / "plugins" / "session-roles"
    owned.mkdir(parents=True)
    (owned / "plugin.yaml").write_text(
        "name: session-roles\nversion: 1.0.0\ndescription: separate plugin\n",
        encoding="utf-8",
    )
    (owned / "__init__.py").write_text("def register(ctx):\n    pass\n", encoding="utf-8")
    assert plugins_cmd._plugin_status(
        "projects", {"session-roles"}, set(), key="projects", source="bundled"
    ) == "not enabled"


def test_plugins_show_reports_alias_enabled(tmp_path, monkeypatch, managers, capsys):
    _write_profile_home(tmp_path, monkeypatch, ["session-roles"], [])
    from hermes_cli import plugins_cmd_listing

    plugins_cmd_listing.cmd_show("projects")
    assert "Status: enabled" in capsys.readouterr().out


def test_plugin_api_mount_skip_reason_short_circuits_without_active_alias(monkeypatch):
    from hermes_cli import plugins_cmd
    from hermes_cli.web_server_dashboard import _plugin_api_mount_skip_reason

    calls: list[object] = []
    monkeypatch.setattr(
        plugins_cmd,
        "_discover_all_plugins",
        lambda *args, **kwargs: calls.append(args) or [],
    )
    plugin = {"name": "projects", "source": "bundled"}
    assert _plugin_api_mount_skip_reason(plugin, set(), set()) == "not in plugins.enabled"
    assert calls == []
    assert _plugin_api_mount_skip_reason(
        plugin, {"session-roles"}, {"session-roles"}
    ) == "not in plugins.enabled"
    assert calls == []


def test_plugin_api_request_refused_checks_alias_ownership_off_loop(monkeypatch):
    import asyncio
    import threading

    from hermes_cli import plugins_cmd, web_server, web_server_dashboard, web_server_plugin_profiles

    main_thread = threading.current_thread()
    in_loop_thread: list[bool] = []

    def fake_discover(*args, **kwargs):
        in_loop_thread.append(threading.current_thread() is main_thread)
        return [
            ("projects", "1", "", "bundled", "/bundled/projects", "projects"),
            ("session-roles", "1", "", "user", "/home/plugins/session-roles", "session-roles"),
        ]

    monkeypatch.setattr(plugins_cmd, "_discover_all_plugins", fake_discover)
    monkeypatch.setattr(
        web_server, "_get_dashboard_plugins",
        lambda *args, **kwargs: [{"name": "projects", "source": "bundled"}],
    )
    monkeypatch.setattr(web_server_plugin_profiles, "secondary_profile_home", lambda: None)
    monkeypatch.setattr(
        web_server_dashboard, "_plugin_enable_sets_here",
        lambda: ({"session-roles"}, set()),
    )

    refused = asyncio.run(web_server_dashboard._plugin_api_request_refused("projects"))
    assert refused is True
    assert in_loop_thread == [False]


def test_plugin_api_request_refused_skips_discovery_without_active_alias(monkeypatch):
    import asyncio

    from hermes_cli import plugins_cmd, web_server, web_server_dashboard, web_server_plugin_profiles

    calls: list[object] = []

    def fake_discover(*args, **kwargs):
        calls.append(args)
        return []

    monkeypatch.setattr(plugins_cmd, "_discover_all_plugins", fake_discover)
    monkeypatch.setattr(
        web_server, "_get_dashboard_plugins",
        lambda *args, **kwargs: [{"name": "projects", "source": "bundled"}],
    )
    monkeypatch.setattr(web_server_plugin_profiles, "secondary_profile_home", lambda: None)
    monkeypatch.setattr(
        web_server_dashboard, "_plugin_enable_sets_here", lambda: (set(), set())
    )
    assert asyncio.run(web_server_dashboard._plugin_api_request_refused("projects")) is True
    assert calls == []


def test_secondary_profile_alias_hot_mount_ignores_launch_profile_override(
    tmp_path, monkeypatch, managers
):
    import sys

    from hermes_cli import plugins as plugins_mod
    from hermes_cli import plugins_cmd, profiles as profiles_mod, web_server, web_server_dashboard
    from hermes_cli import web_server_plugin_profiles
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override

    launch = _write_profile_home(tmp_path, monkeypatch, [], [])
    owned = launch / "plugins" / "session-roles"
    owned.mkdir(parents=True)
    (owned / "plugin.yaml").write_text(
        "name: session-roles\nversion: 1.0.0\ndescription: separate plugin\n",
        encoding="utf-8",
    )
    (owned / "__init__.py").write_text("def register(ctx):\n    pass\n", encoding="utf-8")
    p2 = launch / "profiles" / "p2"
    (p2 / "plugins").mkdir(parents=True)
    (p2 / "config.yaml").write_text(
        json.dumps({"plugins": {"enabled": ["session-roles"], "disabled": []}}),
        encoding="utf-8",
    )
    bundled = tmp_path / "bundled"
    (bundled / "projects" / "dashboard").mkdir(parents=True)
    (bundled / "projects" / "plugin.yaml").write_text(
        "name: projects\nversion: 1.0.0\ndescription: bundled projects\n",
        encoding="utf-8",
    )
    (bundled / "projects" / "dashboard" / "manifest.json").write_text(
        json.dumps({"name": "projects", "api": "plugin_api.py"}), encoding="utf-8"
    )
    (bundled / "projects" / "dashboard" / "plugin_api.py").write_text(
        "from fastapi import APIRouter\n"
        "router = APIRouter()\n"
        "@router.get('/ping')\n"
        "async def ping():\n"
        "    return {'pong': True}\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(plugins_mod, "get_bundled_plugins_dir", lambda: bundled)
    monkeypatch.setattr(web_server, "get_bundled_plugins_dir", lambda: bundled, raising=False)
    monkeypatch.setattr(profiles_mod, "_get_default_hermes_home", lambda: launch)
    routes = list(web_server.app.router.routes)
    web_server._dashboard_plugins_cache = None
    web_server_plugin_profiles._profile_plugins.clear()
    sys.modules.pop("hermes_dashboard_plugin_projects", None)
    token = set_hermes_home_override(str(p2))
    try:
        mounted = web_server_dashboard._try_hot_mount_plugin_api("projects")
        assert mounted is True
        assert web_server_dashboard._plugin_api_mounted(web_server.app, "projects")
    finally:
        reset_hermes_home_override(token)
        web_server.app.router.routes[:] = routes
        web_server._dashboard_plugins_cache = None
        web_server_plugin_profiles._profile_plugins.clear()
        sys.modules.pop("hermes_dashboard_plugin_projects", None)
