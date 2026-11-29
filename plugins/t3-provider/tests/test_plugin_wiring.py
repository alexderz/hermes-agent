"""Plugin lifecycle, provider resolution, and validator wiring tests for t3-provider."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent.delegated_runtime import get_delegated_runtime, is_delegated_runtime
from hermes_cli.plugin_validate import validate_plugin_dir
from hermes_cli.plugins import LoadedPlugin, PluginContext, PluginManager
from hermes_cli.plugins_manifest import parse_manifest_file
from providers import get_provider_profile

_PLUGIN_DIR = Path(__file__).resolve().parents[1]


def _load_plugin_module(module_name: str = "t3_provider_test_pkg"):
    spec = importlib.util.spec_from_file_location(
        module_name,
        _PLUGIN_DIR / "__init__.py",
        submodule_search_locations=[str(_PLUGIN_DIR)],
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    mod.__path__ = [str(_PLUGIN_DIR)]
    sys.modules[module_name] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture()
def loaded_t3_plugin(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes_home"))
    manifest = parse_manifest_file(
        _PLUGIN_DIR / "plugin.yaml", _PLUGIN_DIR, source="bundled", prefix=""
    )
    assert manifest is not None
    manager = PluginManager(scope_key=str(tmp_path / "hermes_home"))
    ctx = PluginContext(manifest, manager)
    mod = _load_plugin_module("hermes_plugins_test_t3_provider")
    try:
        mod.register(ctx)
        manager._plugins[manifest.key] = LoadedPlugin(manifest=manifest, module=mod)
        yield manager, manifest, mod
    finally:
        manager.unload(manifest.key)
        sys.modules.pop("hermes_plugins_test_t3_provider", None)


def test_manifest_parses_as_opt_in_standalone_with_delegated_runtime() -> None:
    manifest = parse_manifest_file(
        _PLUGIN_DIR / "plugin.yaml", _PLUGIN_DIR, source="bundled", prefix=""
    )
    assert manifest is not None
    assert manifest.name == "t3-provider"
    assert manifest.version == "0.1.0"
    assert manifest.kind == "standalone"
    assert manifest.capabilities == ["delegated_runtime"]
    assert "t3_provider.primary_url" in manifest.config_keys
    assert "t3_provider.runtime_mode" in manifest.config_keys


def test_plugin_register_and_unload_lifecycle(loaded_t3_plugin) -> None:
    manager, manifest, _mod = loaded_t3_plugin

    profile = get_provider_profile("t3")
    assert profile is not None
    assert profile.name == "t3"
    assert profile.api_mode == "t3_delegated"
    assert profile.env_vars == ()
    assert profile.auth_type == "oauth_external"

    spec = get_delegated_runtime("t3_delegated")
    assert spec is not None
    assert is_delegated_runtime("t3_delegated") is True
    assert spec.owns_authoritative_thread is True
    assert spec.supports_hermes_compaction is False
    assert spec.refuses_checkpoint_required is True
    assert spec.background_review_fallback_mode is None
    assert callable(spec.run_turn)
    assert callable(spec.activate_fallback)
    assert callable(spec.close_session)

    assert "t3" in manager._cli_commands
    cli_entry = manager._cli_commands["t3"]
    assert callable(cli_entry["setup_fn"])
    assert callable(cli_entry["handler_fn"])

    # Unload must remove delegated runtime, CLI command, and provider profile.
    manager.unload(manifest.key)
    assert get_delegated_runtime("t3_delegated") is None
    assert is_delegated_runtime("t3_delegated") is False
    assert get_provider_profile("t3") is None
    assert "t3" not in manager._cli_commands


def test_agent_init_resolves_t3_provider_without_api_key(loaded_t3_plugin, tmp_path, monkeypatch) -> None:
    from agent.agent_init import _resolve_api_mode
    from hermes_cli.providers import determine_api_mode
    from hermes_cli.runtime_provider import resolve_runtime_provider
    from run_agent import AIAgent

    # Clear common API key env vars to prove t3 never demands an external API key.
    for var in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "OPENROUTER_API_KEY", "XAI_API_KEY"):
        monkeypatch.delenv(var, raising=False)

    assert determine_api_mode("t3") == "t3_delegated"

    runtime = resolve_runtime_provider(requested="t3", target_model="t3/omp/gpt-5.4")
    assert runtime["provider"] == "t3"
    assert runtime["api_mode"] == "t3_delegated"
    assert runtime["source"] == "delegated_runtime"

    # Direct _resolve_api_mode with api_mode=None resolves from registered profile.
    stub = SimpleNamespace(
        provider="t3",
        model="t3/omp/gpt-5.4",
        _base_url_hostname="127.0.0.1",
        _base_url_lower="http://127.0.0.1:3773",
        api_mode=None,
    )
    _resolve_api_mode(stub, None, "t3", "http://127.0.0.1:3773")
    assert stub.api_mode == "t3_delegated"

    # Full AIAgent construction succeeds without API keys and wires api_mode=t3_delegated.
    agent = AIAgent(
        provider="t3",
        model="t3/omp/gpt-5.4",
        quiet_mode=True,
        skip_context_files=True,
        skip_memory=True,
        skip_background_review=True,
        enabled_toolsets=[],
        cwd=str(tmp_path),
    )
    try:
        assert getattr(agent, "provider", None) == "t3"
        assert agent.api_mode == "t3_delegated"
        assert agent.client is None
    finally:
        agent.close()


def test_validate_plugin_dir_zero_errors_and_zero_warnings() -> None:
    report = validate_plugin_dir(_PLUGIN_DIR)
    assert report.ok is True, f"Validation failures: {report.failures}"
    assert report.warnings == [], f"Unexpected validation warnings: {report.warnings}"
