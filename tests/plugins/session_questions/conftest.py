"""Fixtures for the bundled ``session-questions`` plugin.

Every test runs against a throwaway ``HERMES_HOME``; the autouse fixture refuses to let a test
reach the developer's real profile. The plugin package directory name carries a hyphen, so it is
loaded the way the plugin loader loads it: by path, with ``submodule_search_locations`` set so the
package's relative imports resolve.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

PLUGIN_DIR = Path(__file__).resolve().parents[3] / "plugins" / "session-questions"
MODULE = "session_questions_g1"


class RecordingContext:
    """The ``register(ctx)`` surface the bundled plugin uses."""

    def __init__(self) -> None:
        self.tools: dict[str, dict] = {}
        self.prompt_sections: list[dict] = []

    def register_tool(self, name, toolset, schema, handler, **kwargs):
        self.tools[name] = {"toolset": toolset, "schema": schema, "handler": handler, **kwargs}

    def register_system_prompt_section(self, section_id, content, **kwargs):
        self.prompt_sections.append({"id": section_id, "content": content, **kwargs})


@pytest.fixture(autouse=True)
def hermes_home(tmp_path, monkeypatch):
    from hermes_constants import get_hermes_home

    home = tmp_path / "hermes-home"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    assert get_hermes_home().resolve() == home.resolve()
    return home


def _drop_modules() -> None:
    for name in [n for n in list(sys.modules) if n == MODULE or n.startswith(MODULE + ".")]:
        del sys.modules[name]


@pytest.fixture
def plugin():
    _drop_modules()
    spec = importlib.util.spec_from_file_location(
        MODULE, PLUGIN_DIR / "__init__.py", submodule_search_locations=[str(PLUGIN_DIR)])
    module = importlib.util.module_from_spec(spec)
    sys.modules[MODULE] = module
    try:
        spec.loader.exec_module(module)
        yield module
    finally:
        _drop_modules()


@pytest.fixture
def ctx(plugin):
    context = RecordingContext()
    plugin.register(context)
    return context


@pytest.fixture
def events(plugin, monkeypatch):
    captured: list[dict] = []

    def _emit(plugin_id, session_id, event, payload=None):
        captured.append({"plugin_id": plugin_id, "session_id": session_id,
                         "event": event, "payload": payload or {}})
        return True

    monkeypatch.setattr(plugin, "emit_plugin_session_event", _emit)
    return captured


@pytest.fixture
def store(plugin):
    return sys.modules[MODULE + ".store"].SessionQuestionStore()


@pytest.fixture
def store_module(plugin):
    return sys.modules[MODULE + ".store"]


@pytest.fixture
def extension(plugin):
    return sys.modules[MODULE + ".extension"]
