"""Duplicate plugin loads must not drop a provider another home already registered."""

from __future__ import annotations

import logging
import textwrap
from pathlib import Path

import pytest

from agent.delegated_runtime import (
    get_delegated_runtime,
    unregister_delegated_runtime,
)
from hermes_constants import hermes_home_key
from providers import get_provider_profile, list_providers, unregister_provider
from providers.base import ProviderProfile


def _plugin_source(*, description: str, fail: bool) -> str:
    return textwrap.dedent(
        f"""
        def register(ctx):
            from providers import ProviderProfile, register_provider, unregister_provider
            from agent.delegated_runtime import DelegatedRuntimeSpec

            profile = ProviderProfile(name="scope-demo", description={description!r})
            register_provider(profile)
            ctx.on_unload(lambda: unregister_provider("scope-demo", expected=profile))

            def run_turn(agent, **kwargs):
                return {{
                    "final_response": {description!r},
                    "messages": kwargs.get("messages", []),
                    "completed": True,
                    "interrupted": False,
                    "api_calls": 1,
                    "error": None,
                    "exit_reason": None,
                }}

            ctx.register_delegated_runtime(
                DelegatedRuntimeSpec(api_mode="scope_demo", run_turn=run_turn)
            )
            if {fail}:
                raise RuntimeError("scope load failed")
        """
    )


def _write_plugin(home: Path, *, description: str, fail: bool) -> None:
    plugin_dir = home / "plugins" / "scope-demo"
    plugin_dir.mkdir(parents=True)
    (plugin_dir / "plugin.yaml").write_text(
        "name: scope-demo\nversion: '0.0.1'\ndescription: synthetic\n",
        encoding="utf-8",
    )
    (plugin_dir / "__init__.py").write_text(
        _plugin_source(description=description, fail=fail),
        encoding="utf-8",
    )
    (home / "config.yaml").write_text(
        textwrap.dedent(
            """
            plugins:
              enabled:
                - scope-demo
              disabled: []
              isolation: in_process
              entries:
                scope-demo:
                  granted_capabilities:
                    - delegated_runtime
            """
        ).lstrip(),
        encoding="utf-8",
    )


@pytest.fixture
def two_homes(tmp_path, monkeypatch):
    launch = tmp_path / "launch"
    other = tmp_path / "other"
    launch.mkdir()
    other.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(launch))
    from hermes_cli.plugins import _reset_plugin_managers_for_tests

    _reset_plugin_managers_for_tests()
    yield launch, other
    _reset_plugin_managers_for_tests()
    unregister_provider("scope-demo")
    unregister_delegated_runtime("scope_demo")


def _manifest(home: Path):
    from hermes_cli.plugins_manifest import PluginManifest

    return PluginManifest(
        name="scope-demo",
        version="0.0.1",
        description="synthetic",
        source="user",
        path=str(home / "plugins" / "scope-demo"),
        key="scope-demo",
    )


def _bind_managers(launch: Path, other: Path, monkeypatch):
    """Two managers, with the launch path treated as the process home.

    Full discovery does not load this synthetic plugin (it is gated out of the
    bundled sweep), so the tests call the loader directly.
    """
    from hermes_cli.plugins import PluginManager, _plugin_managers_by_home
    from hermes_cli.plugins_context import PluginContext
    import hermes_cli.plugins_loader as loader

    launch_key = hermes_home_key(launch)
    other_key = hermes_home_key(other)
    launch_mgr = PluginManager(scope_key=launch_key, owner_home=launch)
    other_mgr = PluginManager(scope_key=other_key, owner_home=other)
    _plugin_managers_by_home[launch_key] = launch_mgr
    _plugin_managers_by_home[other_key] = other_mgr
    monkeypatch.setattr(loader, "get_process_hermes_home", lambda: launch)
    monkeypatch.setattr(PluginContext, "_delegated_runtime_allowed", lambda self: True)
    return launch_mgr, other_mgr


def test_duplicate_plugin_is_skipped_for_the_non_launch_home(two_homes, caplog, monkeypatch):
    launch, other = two_homes
    _write_plugin(launch, description="launch", fail=False)
    _write_plugin(other, description="other", fail=False)
    launch_manager, other_manager = _bind_managers(launch, other, monkeypatch)

    launch_manager._load_plugin(_manifest(launch))
    with caplog.at_level(logging.INFO, logger="hermes_cli.plugins"):
        other_manager._load_plugin(_manifest(other))

    assert any(
        "scope-demo" in rec.message and "duplicate" in rec.message and "launch scope" in rec.message
        for rec in caplog.records
    )
    skipped = other_manager._plugins.get("scope-demo")
    assert skipped is not None
    assert skipped.enabled is False
    assert skipped.load_failed is False
    profile = get_provider_profile("scope-demo")
    assert profile is not None and profile.description == "launch"
    runtime = get_delegated_runtime("scope_demo")
    assert runtime is not None
    assert runtime.run_turn(None)["final_response"] == "launch"
    assert launch_manager._plugins["scope-demo"].enabled is True
    assert not other_manager._ownership_ledger.get("scope-demo")


def test_failed_second_scope_keeps_the_first_provider(two_homes, monkeypatch):
    from hermes_cli.plugins import PluginManager

    launch, other = two_homes
    _write_plugin(launch, description="launch", fail=False)
    _write_plugin(other, description="other", fail=True)
    launch_manager, other_manager = _bind_managers(launch, other, monkeypatch)
    monkeypatch.setattr(PluginManager, "_skip_duplicate_plugin", lambda self, plugin_key: False)

    launch_manager._load_plugin(_manifest(launch))
    other_manager._load_plugin(_manifest(other))

    failed = other_manager._plugins.get("scope-demo")
    assert failed is not None and failed.load_failed is True
    profile = get_provider_profile("scope-demo")
    assert profile is not None and profile.description == "launch"
    runtime = get_delegated_runtime("scope_demo")
    assert runtime is not None
    assert runtime.run_turn(None)["final_response"] == "launch"


def test_non_launch_skips_bundled_before_launch_loads(two_homes, caplog, monkeypatch):
    from hermes_cli.plugins_manifest import PluginManifest

    launch, other = two_homes
    launch_manager, other_manager = _bind_managers(launch, other, monkeypatch)
    missing = other / "plugins" / "not-here"
    bundled = PluginManifest(
        name="not-here",
        source="bundled",
        path=str(missing),
        key="not-here",
        kind="model-provider",
    )
    with caplog.at_level(logging.INFO, logger="hermes_cli.plugins"):
        other_manager._load_plugin(bundled)
    skipped = other_manager._plugins["not-here"]
    assert skipped.enabled is False and skipped.load_failed is False
    assert any(
        "not-here" in rec.message and "duplicate" in rec.message and "launch scope" in rec.message
        for rec in caplog.records
    )
    _write_plugin(launch, description="launch", fail=False)
    launch_manager._load_plugin(_manifest(launch))
    profile = get_provider_profile("scope-demo")
    assert profile is not None and profile.description == "launch"


def _command_source() -> str:
    return textwrap.dedent(
        """
        def register(ctx):
            def handle(raw_args):
                return "ok"
            ctx.register_command("role", handle, description="set role")
        """
    )


def _write_command_plugin(home: Path, name: str = "home-role") -> None:
    plugin_dir = home / "plugins" / name
    plugin_dir.mkdir(parents=True)
    (plugin_dir / "plugin.yaml").write_text(
        f"name: {name}\nversion: '0.0.1'\ndescription: per-home command\n",
        encoding="utf-8",
    )
    (plugin_dir / "__init__.py").write_text(_command_source(), encoding="utf-8")


def _command_manifest(home: Path, *, source: str, name: str = "home-role"):
    from hermes_cli.plugins_manifest import PluginManifest

    return PluginManifest(
        name=name,
        version="0.0.1",
        description="per-home command",
        source=source,
        path=str(home / "plugins" / name),
        key=name,
    )


def test_bundled_per_home_command_loads_on_both_homes(two_homes, monkeypatch):
    launch, other = two_homes
    _write_command_plugin(launch)
    _write_command_plugin(other)
    launch_manager, other_manager = _bind_managers(launch, other, monkeypatch)

    launch_manager._load_plugin(_command_manifest(launch, source="bundled"))
    other_manager._load_plugin(_command_manifest(other, source="bundled"))

    launch_loaded = launch_manager._plugins["home-role"]
    other_loaded = other_manager._plugins["home-role"]
    assert launch_loaded.enabled is True and launch_loaded.load_failed is False
    assert other_loaded.enabled is True and other_loaded.load_failed is False
    assert "role" in launch_manager._plugin_commands
    assert "role" in other_manager._plugin_commands
    assert launch_manager._plugin_commands is not other_manager._plugin_commands


def test_user_per_home_plugin_loads_when_installed_in_both_homes(two_homes, monkeypatch):
    launch, other = two_homes
    _write_command_plugin(launch, "shared-note")
    _write_command_plugin(other, "shared-note")
    launch_manager, other_manager = _bind_managers(launch, other, monkeypatch)

    launch_manager._load_plugin(_command_manifest(launch, source="user", name="shared-note"))
    other_manager._load_plugin(_command_manifest(other, source="user", name="shared-note"))

    other_loaded = other_manager._plugins["shared-note"]
    assert other_loaded.enabled is True and other_loaded.load_failed is False
    assert "role" in other_manager._plugin_commands
    assert "role" in launch_manager._plugin_commands
    assert launch_manager._plugin_commands is not other_manager._plugin_commands


def test_non_launch_skips_bundled_delegated_runtime_before_launch_loads(
    two_homes, caplog, monkeypatch,
):
    from hermes_cli.plugins_manifest import PluginManifest

    launch, other = two_homes
    _, other_manager = _bind_managers(launch, other, monkeypatch)
    missing = other / "plugins" / "runtime-only"
    bundled = PluginManifest(
        name="runtime-only",
        source="bundled",
        path=str(missing),
        key="runtime-only",
        capabilities=["delegated_runtime"],
    )
    with caplog.at_level(logging.INFO, logger="hermes_cli.plugins"):
        other_manager._load_plugin(bundled)
    skipped = other_manager._plugins["runtime-only"]
    assert skipped.enabled is False and skipped.load_failed is False
    assert any(
        "runtime-only" in rec.message
        and "duplicate" in rec.message
        and "launch scope" in rec.message
        for rec in caplog.records
    )


def test_local_register_provider_helper_is_not_a_global_provider(tmp_path):
    from hermes_cli.plugins_loader import _registers_global_provider_or_runtime
    from hermes_cli.plugins_manifest import PluginManifest

    plugin = tmp_path / "dash-auth"
    plugin.mkdir()
    (plugin / "__init__.py").write_text(
        "def register_provider(ctx, provider):\n"
        "    ctx.register_dashboard_auth_provider(provider)\n",
        encoding="utf-8",
    )
    manifest = PluginManifest(
        name="dash-auth", source="bundled", path=str(plugin), key="dash-auth",
    )
    assert _registers_global_provider_or_runtime(manifest) is False

    (plugin / "__init__.py").write_text(
        "from providers import register_provider\n"
        "from providers.base import ProviderProfile\n"
        "register_provider(ProviderProfile(name='x'))\n",
        encoding="utf-8",
    )
    assert _registers_global_provider_or_runtime(manifest) is True


def test_import_records_disabled_names(tmp_path, monkeypatch):
    import providers

    home = tmp_path / "launch"
    home.mkdir()
    _write_plugin(home, description="launch", fail=False)
    plugin_dir = home / "plugins" / "scope-demo"
    seen = {}

    def capture(plugin_dir, source, module_name):
        seen["idents"] = providers._PROFILE_IDENTS.get()

    monkeypatch.setattr(providers, "_import_user_plugin_dir", capture)
    providers._import_plugin_dir(plugin_dir, "user", home_key=hermes_home_key(home))
    assert seen["idents"] is not None
    assert "model-providers/scope-demo" in seen["idents"]

    layer = providers._HomeLayer()
    staging = providers._HomeLayer()
    staging.registry["scope-demo"] = ProviderProfile(name="scope-demo", description="launch")
    staging.profile_idents["scope-demo"] = seen["idents"]
    from providers.plugin_reload import _publish

    _publish(layer, "scope-demo", "mod", "fp", staging, replacing=False)
    assert layer.profile_idents["scope-demo"] == seen["idents"]


def test_disabling_a_provider_plugin_drops_it_from_the_picker(tmp_path, monkeypatch):
    """A disabled provider leaves the layer the model picker reads, in this process."""
    launch = tmp_path / "launch"
    launch.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(launch))
    monkeypatch.setenv("SCOPE_DEMO_KEY", "present")
    (launch / "config.yaml").write_text(
        "plugins:\n  enabled: []\n  disabled: []\n  isolation: in_process\n",
        encoding="utf-8",
    )
    monkeypatch.setattr("agent.models_dev.fetch_models_dev", lambda *a, **k: {})
    monkeypatch.setattr("hermes_cli.inventory._prewarm_pricing_async", lambda *a, **k: None)

    from hermes_cli.inventory import ConfigContext, build_model_options_payload
    from hermes_constants import hermes_home_key
    import providers
    from providers import _PROFILE_IDENTS, _REGISTRATION_TARGET

    profile = ProviderProfile(
        name="scope-picker",
        description="scope picker",
        fallback_models=("scope-picker-model",),
        account_card={
            "name": "Scope Picker",
            "flow": "api_key",
            "docs_url": "https://example.invalid/docs",
        },
        provider_overlay={
            "auth_type": "api_key",
            "extra_env_vars": ("SCOPE_DEMO_KEY",),
            "base_url_override": "https://example.invalid/v1",
        },
    )
    key = hermes_home_key(launch)
    layer = providers._HOME_LAYERS.setdefault(key, providers._HomeLayer())
    layer_token = _REGISTRATION_TARGET.set(layer)
    ident_token = _PROFILE_IDENTS.set(
        frozenset({"scope-picker", "model-providers/scope-picker"})
    )
    try:
        providers.register_provider(profile)
    finally:
        _REGISTRATION_TARGET.reset(layer_token)
        _PROFILE_IDENTS.reset(ident_token)

    def _slugs(payload: dict) -> set[str]:
        return {str(row.get("slug") or "") for row in payload.get("providers") or []}

    ctx = ConfigContext(
        current_provider="",
        current_model="",
        current_base_url="",
        user_providers={},
        custom_providers=[],
        excluded_providers=[],
    )
    try:
        assert get_provider_profile("scope-picker") is profile
        assert any(item.name == "scope-picker" for item in list_providers())
        assert any(
            (item.account_card or {}).get("name") == "Scope Picker" for item in list_providers()
        )
        before = build_model_options_payload(ctx, refresh=False)
        assert "scope-picker" in _slugs(before)

        (launch / "config.yaml").write_text(
            "plugins:\n  enabled: []\n  disabled:\n    - scope-picker\n"
            "    - model-providers/scope-picker\n  isolation: in_process\n",
            encoding="utf-8",
        )
        from hermes_cli.config import load_config

        load_config.cache_clear() if hasattr(load_config, "cache_clear") else None
        assert get_provider_profile("scope-picker") is None
        assert all(item.name != "scope-picker" for item in list_providers())
        assert all(
            (item.account_card or {}).get("name") != "Scope Picker" for item in list_providers()
        )
        after = build_model_options_payload(ctx, refresh=False)
        assert "scope-picker" not in _slugs(after)
    finally:
        layer.registry.pop("scope-picker", None)
        layer.profile_idents.pop("scope-picker", None)
        unregister_provider("scope-picker")
