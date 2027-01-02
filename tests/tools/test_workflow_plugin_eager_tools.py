"""Bundled workflow tools stay eager when tool_search deferral is active.

``deferrable=False`` on the registry entry keeps the schema in the visible
array. An explicit ``tools.tool_search.defer`` entry still wins.
"""

from __future__ import annotations

import pytest

from tools.deferral import (
    BRIDGE_TOOL_NAMES,
    ToolSearchConfig,
    assemble_tool_defs,
    classify_tools,
    is_deferrable_tool_name,
)
from tools.registry import registry

_EAGER = (
    ("session_question_register", "session_questions"),
    ("session_question_resolve", "session_questions"),
    ("session_question_withdraw", "session_questions"),
    ("intercom", "intercom"),
    ("project_role", "projects"),
    ("session_role", "session-roles"),
)
_DEFERRED = "workflow_eager_control_deferred"
_ON = ToolSearchConfig.from_raw({"enabled": "on"})


def _schema(name: str, description: str = "probe") -> dict:
    return {
        "name": name,
        "description": description,
        "parameters": {"type": "object", "properties": {}},
    }


def _td(name: str, description: str = "probe") -> dict:
    return {"type": "function", "function": _schema(name, description)}


def _handler(args, **kwargs):
    return "{}"


@pytest.fixture
def workflow_tools():
    names = [name for name, _toolset in _EAGER] + [_DEFERRED]
    previous = {name: registry.get_entry(name) for name in names}
    for name, toolset in _EAGER:
        registry.register(
            name=name, toolset=toolset, schema=_schema(name), handler=_handler,
            deferrable=False, override=True,
        )
    registry.register(
        name=_DEFERRED, toolset="workflow-eager-control", schema=_schema(_DEFERRED),
        handler=_handler, deferrable=True, override=True,
    )
    try:
        yield
    finally:
        for name in names:
            registry.deregister(name)
            saved = previous[name]
            if saved is None:
                continue
            registry.register(
                name=saved.name, toolset=saved.toolset, schema=saved.schema,
                handler=saved.handler, check_fn=saved.check_fn,
                requires_env=list(saved.requires_env or []), is_async=saved.is_async,
                description=saved.description, emoji=saved.emoji,
                max_result_size_chars=saved.max_result_size_chars,
                dynamic_schema_overrides=saved.dynamic_schema_overrides,
                override=True, execution_timeout=saved.execution_timeout,
                compat_args=saved.compat_args, self_checked_args=saved.self_checked_args,
                deadline_floor=saved.deadline_floor,
                default_platforms=saved.default_platforms, deferrable=saved.deferrable,
            )


def test_deferrable_false_stays_eager_while_tool_search_is_active(workflow_tools):
    eager = {name for name, _toolset in _EAGER}
    for name in eager:
        assert registry.get_entry(name).deferrable is False
        assert not is_deferrable_tool_name(name)
        assert not is_deferrable_tool_name(name, frozenset())

    defs = [_td(name) for name in eager] + [_td(_DEFERRED), _td("clarify", "Ask")]
    visible, deferred = classify_tools(defs, _ON.effective_defer_tools)
    visible_names = {td["function"]["name"] for td in visible}
    deferred_names = {td["function"]["name"] for td in deferred}
    assert eager <= visible_names
    assert "clarify" in visible_names
    assert _DEFERRED in deferred_names
    assert eager.isdisjoint(deferred_names)

    assembled = assemble_tool_defs(defs, context_length=200_000, config=_ON)
    shown = {td["function"]["name"] for td in assembled.tool_defs}
    assert assembled.activated
    assert eager <= shown
    assert "clarify" in shown
    assert BRIDGE_TOOL_NAMES <= shown
    assert _DEFERRED not in shown


def test_explicit_defer_list_still_hides_an_eager_opt_out(workflow_tools):
    forced = frozenset({"session_question_register", "intercom"})
    assert is_deferrable_tool_name("session_question_register", forced)
    assert is_deferrable_tool_name("intercom", forced)
    assert not is_deferrable_tool_name("session_role", forced)

    defs = [_td(name) for name, _toolset in _EAGER] + [_td(_DEFERRED)]
    config = ToolSearchConfig.from_raw({"enabled": "on", "defer": sorted(forced)})
    assembled = assemble_tool_defs(defs, context_length=200_000, config=config)
    shown = {td["function"]["name"] for td in assembled.tool_defs}
    assert assembled.activated
    assert "session_question_register" not in shown
    assert "intercom" not in shown
    assert "session_role" in shown
    assert "session_question_resolve" in shown
    assert "session_question_withdraw" in shown


def test_bridge_names_stay_eager_even_if_listed():
    for name in BRIDGE_TOOL_NAMES:
        assert not is_deferrable_tool_name(name, frozenset(BRIDGE_TOOL_NAMES))


def test_two_profile_scopes_keep_bundled_workflow_tools_eager(tmp_path):
    """Each runtime scope keeps deferrable=False on the five bundled workflow tools."""
    from agent.runtime_scope import bind_profile_scope
    from hermes_cli.plugins import PluginContext, PluginManager, PluginManifest
    from hermes_constants import hermes_home_key

    homes = [tmp_path / "default", tmp_path / "other"]
    for home in homes:
        home.mkdir()
    managers = []
    try:
        for home in homes:
            scope = hermes_home_key(home)
            manager = PluginManager(scope_key=scope, owner_home=home)
            ctx = PluginContext(PluginManifest(name=f"workflow-{home.name}", source="bundled"), manager)
            for name, toolset in _EAGER:
                handle = ctx.register_tool(
                    name=name, toolset=toolset, schema=_schema(name), handler=_handler,
                    deferrable=False, override=True,
                )
                assert handle is not None
            ctx.register_tool(
                name=_DEFERRED, toolset="workflow-eager-control", schema=_schema(_DEFERRED),
                handler=_handler, deferrable=True, override=True,
            )
            managers.append(manager)

        defs = [_td(name) for name, _toolset in _EAGER] + [_td(_DEFERRED)]
        eager = {name for name, _toolset in _EAGER}
        for home in homes:
            with bind_profile_scope(home, hydrate_secrets=False):
                assert registry.current_scope_key() == hermes_home_key(home)
                for name in eager:
                    entry = registry.get_entry(name)
                    assert entry is not None
                    assert entry.deferrable is False
                    assert not is_deferrable_tool_name(name)
                assembled = assemble_tool_defs(defs, context_length=200_000, config=_ON)
                shown = {td["function"]["name"] for td in assembled.tool_defs}
                assert assembled.activated
                assert eager <= shown
                assert _DEFERRED not in shown
    finally:
        for manager in managers:
            manager.unload()
