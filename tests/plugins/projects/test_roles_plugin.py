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


def _seed_role_home(home, assignment_id="parent"):
    from plugins.projects.roles_store import explicit_entry, put_assignment, role_scope, write_role_file
    from tests.plugins.projects.roles_support import home_scope

    data_dir = home / "plugin-data" / "projects"
    with home_scope(home) as sessions:
        with role_scope(data_dir, home, sessions=sessions, emit=lambda *_: None):
            write_role_file("owner", "Own the project.")
            put_assignment(assignment_id, explicit_entry("owner"))
    return data_dir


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


def test_projects_prompt_section_excludes_fork_and_delegated_child_facts(home, managers):
    from agent.delegation_context import _DELEGATED_CHILD_CONTEXT
    from agent.turn_facade import _FORK_ORIGIN

    _seed_role_home(home)
    manager = _manager(home)
    section = manager._system_prompt_sections["session-roles.role"]
    try:
        assert "Own the project." in section.content(
            {"platform": "cli", "session_id": "parent"}
        )
        for origin in ("background_review", "side_question", "plugin_fork:demo"):
            token = _FORK_ORIGIN.set(origin)
            try:
                assert section.content({"platform": "cli", "session_id": "parent"}) == ""
            finally:
                _FORK_ORIGIN.reset(token)
        token = _DELEGATED_CHILD_CONTEXT.set(True)
        try:
            assert section.content({"platform": "cli", "session_id": "parent"}) == ""
        finally:
            _DELEGATED_CHILD_CONTEXT.reset(token)
    finally:
        manager.unload()


def test_render_role_prompt_honors_prompt_fork_and_delegated_fields(home):
    from types import SimpleNamespace

    from hermes_sdk.surface import PromptSession
    from plugins.projects import _render_role_prompt
    from tests.plugins.projects.roles_support import home_scope

    data_dir = _seed_role_home(home)
    with home_scope(home) as sessions:
        services = SimpleNamespace(
            data_dir=data_dir,
            profile_home=home,
            sessions=sessions,
            llm=None,
            events=SimpleNamespace(emit=lambda *_: True),
            profiles=SimpleNamespace(names=("default",), active="default"),
        )
        assert "Own the project." in _render_role_prompt(
            PromptSession(session_id="parent", platform="cli"), services
        )
        for origin in ("background_review", "side_question", "plugin_fork:demo"):
            assert (
                _render_role_prompt(
                    PromptSession(
                        session_id="parent",
                        platform="cli",
                        fork_origin=origin,
                    ),
                    services,
                )
                == ""
            )
        assert (
            _render_role_prompt(
                PromptSession(
                    session_id="parent",
                    platform="cli",
                    in_delegated_child=True,
                ),
                services,
            )
            == ""
        )


def test_multi_profile_roles_keep_per_profile_scope_and_survive_sibling_unload(
    tmp_path, managers
):
    import json
    from types import SimpleNamespace

    from hermes_constants import reset_hermes_home_override, set_hermes_home_override
    from plugins.projects import plugin as projects_plugin
    from plugins.projects import roles_store
    import plugins.projects as projects_module
    from plugins.projects.roles_resolver import render_section
    from plugins.projects.roles_store import get_assignment, role_scope, write_role_file
    from plugins.projects.roles_tool import project_role
    from tests.plugins.projects.roles_support import (
        DbSessions,
        create_session,
        open_profile_persistence,
    )

    home_a = tmp_path / "profile-a"
    home_b = tmp_path / "profile-b"
    home_a.mkdir()
    home_b.mkdir()
    db_a = open_profile_persistence(home_a)
    db_b = open_profile_persistence(home_b)
    cleanups = []
    try:
        sessions_a = DbSessions(db_a)
        sessions_b = DbSessions(db_b)
        create_session(db_a, "sess-a")
        create_session(db_b, "sess-b")
        data_a = home_a / "plugin-data" / "projects"
        data_b = home_b / "plugin-data" / "projects"
        with role_scope(data_a, home_a, sessions=sessions_a, emit=lambda *_: None):
            write_role_file("alpha", "Alpha role.")
        with role_scope(data_b, home_b, sessions=sessions_b, emit=lambda *_: None):
            write_role_file("beta", "Beta role.")

        def services(home, data_dir, sessions, active):
            return SimpleNamespace(
                data_dir=data_dir,
                profile_home=home,
                sessions=sessions,
                llm=None,
                events=SimpleNamespace(emit=lambda *_: True),
                profiles=SimpleNamespace(names=("default", active), active=active),
            )

        services_a = services(home_a, data_a, sessions_a, "a")
        services_b = services(home_b, data_b, sessions_b, "b")
        cleanup_a = projects_plugin.initializer(SimpleNamespace(services=services_a))
        cleanup_b = projects_plugin.initializer(SimpleNamespace(services=services_b))
        cleanups.extend([cleanup_a, cleanup_b])

        session_a = SimpleNamespace(
            in_delegated_child=lambda: False,
            fork_origin="",
            cron=None,
            turn_origin=None,
            source="cli",
        )
        call_a = SimpleNamespace(
            session_id="sess-a", services=services_a, session=session_a
        )

        token_b = set_hermes_home_override(home_b)
        try:
            listed_a = json.loads(project_role(call_a, action="list"))
            assert listed_a["ok"] and {r["name"] for r in listed_a["roles"]} == {"alpha"}
            listed_b = json.loads(
                projects_module.handle_session_role({"action": "list"})
            )
            assert listed_b["ok"] and {r["name"] for r in listed_b["roles"]} == {"beta"}

            assigned = json.loads(
                project_role(call_a, action="set", name="alpha", session_id="sess-a")
            )
            assert assigned["ok"], assigned
            with role_scope(data_a, home_a, sessions=sessions_a):
                assert get_assignment("sess-a")["role"] == "alpha"
            with role_scope(data_b, home_b, sessions=sessions_b):
                assert get_assignment("sess-a") is None

            # While B is still loaded, A's delegated compatibility calls stay on A.
            token_a_loaded = set_hermes_home_override(home_a)
            try:
                listed_a_delegated = json.loads(
                    projects_module.handle_session_role({"action": "list"})
                )
                assert {r["name"] for r in listed_a_delegated["roles"]} == {"alpha"}
                assert "Alpha role." in projects_module.render_section(
                    {"session_id": "sess-a"}
                )
                assert projects_module.require_operator("sess-a") is None
            finally:
                reset_hermes_home_override(token_a_loaded)

            cleanup_b()
            cleanups.remove(cleanup_b)

            token_a = set_hermes_home_override(home_a)
            try:
                listed_after = json.loads(
                    projects_module.handle_session_role({"action": "list"})
                )
                assert {r["name"] for r in listed_after["roles"]} == {"alpha"}
                assert "Alpha role." in projects_module.render_section(
                    {"session_id": "sess-a"}
                )
                assert render_section({"session_id": "sess-a"}) != ""
                assert projects_module.require_operator("sess-a") is None
            finally:
                reset_hermes_home_override(token_a)
        finally:
            reset_hermes_home_override(token_b)
    finally:
        for cleanup in reversed(cleanups):
            cleanup()
        roles_store.set_fallback_scope(None)
        db_a.close()
        db_b.close()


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
