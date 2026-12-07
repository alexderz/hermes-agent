"""Load the hyphenated plugin and give every test its own Hermes home."""

from __future__ import annotations

import importlib.util
import sys
import types
from pathlib import Path

import pytest

PLUGIN_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = PLUGIN_DIR.parents[1]
TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))


def _load_plugin() -> types.ModuleType:
    if "hermes_plugins" not in sys.modules:
        namespace = types.ModuleType("hermes_plugins")
        namespace.__path__ = []
        sys.modules["hermes_plugins"] = namespace
    name = "hermes_plugins.session_roles"
    spec = importlib.util.spec_from_file_location(
        name,
        PLUGIN_DIR / "__init__.py",
        submodule_search_locations=[str(PLUGIN_DIR)],
    )
    if spec is None or spec.loader is None:
        raise RuntimeError("session-roles plugin could not be loaded")
    module = importlib.util.module_from_spec(spec)
    module.__package__ = name
    module.__path__ = [str(PLUGIN_DIR)]
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


PLUGIN = _load_plugin()

# The canonical plugin modules as conftest loaded them. A test that drives the
# core plugin manager (discovery) evicts ``hermes_plugins.session_roles*`` from
# ``sys.modules`` on teardown, so later modules would re-import a second copy of
# the plugin and compare classes across two module objects. Snapshot here and
# restore after every test.
_CANONICAL_MODULES = {
    name: module
    for name, module in sys.modules.items()
    if name == "hermes_plugins" or name.startswith("hermes_plugins.")
}


def _restore_plugin_modules() -> None:
    for name in list(sys.modules):
        if (name == "hermes_plugins" or name.startswith("hermes_plugins.")) and (
            name not in _CANONICAL_MODULES
        ):
            del sys.modules[name]
    sys.modules.update(_CANONICAL_MODULES)


@pytest.fixture(autouse=True)
def hermes_home(tmp_path, monkeypatch):
    """Point profile storage at a disposable directory for this test only."""
    home = tmp_path / "hermes-home"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    # The multiplex reader honors this process-wide override. A host value must
    # not turn sibling merge on for an isolated home.
    monkeypatch.delenv("GATEWAY_MULTIPLEX_PROFILES", raising=False)
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override

    from hermes_plugins.session_roles.tool import install

    token = set_hermes_home_override(home)
    install(None)
    try:
        yield home
    finally:
        install(None)
        reset_hermes_home_override(token)
        _restore_plugin_modules()


@pytest.fixture
def db(hermes_home):
    from hermes_plugins.session_roles.lineage import open_profile_persistence

    handle = open_profile_persistence()
    try:
        yield handle
    finally:
        handle.close()
