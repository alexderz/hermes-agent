"""Delegated runtimes are keyless by design: the plugin authenticates with its own backend login.

v1.1.0's resolution-time credential gate (``resolve_runtime_with_fallback``) must not treat a
registered delegated runtime as an uncredentialed primary and silently reroute it onto the
fallback chain.
"""

from agent.delegated_runtime import (
    DelegatedRuntimeSpec,
    register_delegated_runtime,
    unregister_delegated_runtime,
)
from hermes_cli.runtime_provider import resolve_runtime_with_fallback
from hermes_cli.runtime_readiness import runtime_has_credentials


def _dummy_turn(agent, **kwargs):
    return {
        "final_response": "ok",
        "messages": kwargs.get("messages", []),
        "completed": True,
        "interrupted": False,
        "api_calls": 1,
        "error": None,
        "exit_reason": None,
    }


def _register(mode: str) -> DelegatedRuntimeSpec:
    spec = DelegatedRuntimeSpec(api_mode=mode, run_turn=_dummy_turn)
    register_delegated_runtime(spec)
    return spec


def test_delegated_runtime_counts_as_credentialed() -> None:
    spec = _register("test_delegated_keyless")
    try:
        assert runtime_has_credentials(
            {"provider": "hermes-agy", "api_mode": "test_delegated_keyless", "api_key": ""}
        )
        assert not runtime_has_credentials(
            {"provider": "hermes-agy", "api_mode": "chat_completions", "api_key": ""}
        )
    finally:
        unregister_delegated_runtime("test_delegated_keyless", expected=spec)


def test_resolution_keeps_keyless_delegated_primary_over_fallback_chain(monkeypatch) -> None:
    spec = _register("test_delegated_keyless_primary")
    try:
        monkeypatch.setattr(
            "hermes_cli.runtime_provider.resolve_runtime_provider",
            lambda **kw: {
                "provider": "hermes-agy",
                "api_mode": "test_delegated_keyless_primary",
                "api_key": "",
                "base_url": "delegated://local",
                "source": "delegated_runtime",
            },
        )
        cfg = {"fallback_providers": [{"provider": "openrouter", "model": "deepseek/deepseek-v4.1-flash-1214"}]}
        runtime, entry = resolve_runtime_with_fallback(cfg, requested="hermes-agy", target_model="gemini-4-neon")
        assert entry is None
        assert runtime["provider"] == "hermes-agy"
        assert runtime["api_mode"] == "test_delegated_keyless_primary"
    finally:
        unregister_delegated_runtime("test_delegated_keyless_primary", expected=spec)
