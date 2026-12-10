"""Only bundled plugins may keep a tool out of tool_search deferral."""

from __future__ import annotations

import logging

import pytest

from hermes_cli.plugins import PluginContext, PluginManager, PluginManifest
from tools.deferral import ToolSearchConfig, assemble_tool_defs, is_deferrable_tool_name
from tools.registry import registry

_ON = ToolSearchConfig.from_raw({"enabled": "on", "defer": []})


def _schema(name: str) -> dict:
    return {
        "name": name,
        "description": "probe",
        "parameters": {"type": "object", "properties": {}},
    }


def _td(name: str) -> dict:
    return {"type": "function", "function": _schema(name)}


def _register(source: str, name: str, *, deferrable: bool):
    manager = PluginManager()
    ctx = PluginContext(PluginManifest(name=f"probe-{source or 'unset'}", source=source), manager)
    handle = ctx.register_tool(
        name=name, toolset=f"probe-{source or 'unset'}", schema=_schema(name),
        handler=lambda args, **kwargs: "{}", deferrable=deferrable,
    )
    return manager, handle


@pytest.fixture
def registered():
    names: list[tuple[str, str]] = []

    def _add(source: str, name: str, *, deferrable: bool = False):
        manager, handle = _register(source, name, deferrable=deferrable)
        names.append((name, manager.scope_key))
        return manager, handle

    yield _add
    for name, scope in names:
        registry.deregister(name, scope=scope)


@pytest.mark.parametrize("source", ["user", "project", "entrypoint", ""])
def test_non_bundled_deferrable_false_is_ignored(source, registered, caplog):
    name = f"third_party_eager_{source or 'unset'}"
    with caplog.at_level(logging.DEBUG, logger="hermes_cli.plugins"):
        _manager, handle = registered(source, name, deferrable=False)
    assert handle is not None
    entry = registry.get_entry(name)
    assert entry is not None
    assert entry.deferrable is True
    assert any("deferrable=False" in record.getMessage() for record in caplog.records)
    assert is_deferrable_tool_name(name, frozenset())

    assembled = assemble_tool_defs([_td(name)], context_length=200_000, config=_ON)
    shown = {td["function"]["name"] for td in assembled.tool_defs}
    assert assembled.activated
    assert name not in shown


def test_bundled_deferrable_false_stays_visible(registered, caplog):
    eager = "bundled_eager_probe"
    deferred = "bundled_deferred_probe"
    with caplog.at_level(logging.DEBUG, logger="hermes_cli.plugins"):
        registered("bundled", eager, deferrable=False)
        registered("bundled", deferred, deferrable=True)
    assert not any("may opt out" in record.getMessage() for record in caplog.records)
    assert registry.get_entry(eager).deferrable is False
    assert registry.get_entry(deferred).deferrable is True
    assert not is_deferrable_tool_name(eager, frozenset())
    assert is_deferrable_tool_name(deferred, frozenset())
    assert is_deferrable_tool_name(eager, frozenset({eager}))

    assembled = assemble_tool_defs(
        [_td(eager), _td(deferred)], context_length=200_000, config=_ON,
    )
    shown = {td["function"]["name"] for td in assembled.tool_defs}
    assert assembled.activated
    assert eager in shown
    assert deferred not in shown
