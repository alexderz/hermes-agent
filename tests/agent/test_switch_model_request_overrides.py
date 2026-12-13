"""Regression tests for the in-place /model switch (CLI/TUI) carrying a custom
provider's request_overrides (extra_body) — _apply_switched_provider_request_overrides.

Before the fix, agent_runtime_helpers.switch_model() swapped model/provider/
base_url/api_key in place but never touched request_overrides, so a /model
switch to a thinking-enabled custom provider in the TUI/CLI kept the old
provider's extra_body.

The switched-to entry is matched by provider key + base_url + model (the same
condition agent_init._merge_custom_provider_extra_body uses at build time), so a
*different* model selected at the same named endpoint does not inherit an
extra_body configured for another model.
"""

import agent.agent_runtime_helpers as arh


class _Agent:
    pass


# Two entries share the same named endpoint / base_url but pin different models —
# the exact case a name-only match got wrong.
CUSTOM_PROVIDERS = [
    {
        "name": "main-think",
        "base_url": "http://10.0.0.1:8000/v1",
        "model": "think-model",
        "extra_body": {"chat_template_kwargs": {"enable_thinking": True}},
    },
    {
        "name": "main-plain",
        "base_url": "http://10.0.0.1:8000/v1",
        "model": "plain-model",
        "extra_body": {"chat_template_kwargs": {"enable_thinking": False}},
    },
]


def _agent(*, model, base_url, request_overrides, custom_providers=CUSTOM_PROVIDERS):
    a = _Agent()
    # switch_model() sets these on the live agent before calling the helper.
    a.model = model
    a.base_url = base_url
    a.provider = "custom"
    a.request_overrides = request_overrides
    a._custom_providers = custom_providers  # init-time cache the helper reads
    return a


def test_switch_applies_matched_provider_extra_body():
    """Switching to the matching provider+model applies its extra_body and
    preserves non-provider overrides (service_tier/speed from /fast)."""
    a = _agent(
        model="think-model",
        base_url="http://10.0.0.1:8000/v1",
        request_overrides={"service_tier": "priority"},
    )
    arh._apply_switched_provider_request_overrides(a, "custom:main-think")
    assert a.request_overrides["extra_body"] == {"chat_template_kwargs": {"enable_thinking": True}}
    assert a.request_overrides["service_tier"] == "priority"  # preserved


def test_switch_to_noncustom_clears_stale_extra_body():
    """Switching to a built-in provider clears the previous provider's extra_body."""
    a = _agent(
        model="claude-x",
        base_url="https://api.anthropic.com",
        request_overrides={
            "extra_body": {"chat_template_kwargs": {"enable_thinking": True}},
            "service_tier": "priority",
        },
    )
    arh._apply_switched_provider_request_overrides(a, "anthropic")
    assert "extra_body" not in a.request_overrides  # stale extra_body cleared
    assert a.request_overrides["service_tier"] == "priority"  # preserved


def test_switch_from_none_overrides():
    """A None request_overrides is handled and gets the matched extra_body."""
    a = _agent(
        model="plain-model",
        base_url="http://10.0.0.1:8000/v1",
        request_overrides=None,
    )
    arh._apply_switched_provider_request_overrides(a, "custom:main-plain")
    assert a.request_overrides == {"extra_body": {"chat_template_kwargs": {"enable_thinking": False}}}


def test_switch_to_different_model_same_endpoint_does_not_inherit():
    """Review regression: selecting a *different* model while naming a custom
    provider must NOT inherit that provider's extra_body when the models differ.

    'main-think' pins 'think-model'. Selecting 'plain-model' under
    custom:main-think must not carry enable_thinking=True — the model-aware
    matcher rejects the mismatch and the stale extra_body is cleared. (A
    name-only match would have wrongly carried it over.)
    """
    a = _agent(
        model="plain-model",  # differs from main-think's pinned 'think-model'
        base_url="http://10.0.0.1:8000/v1",
        request_overrides={"extra_body": {"chat_template_kwargs": {"enable_thinking": True}}},
    )
    arh._apply_switched_provider_request_overrides(a, "custom:main-think")
    assert "extra_body" not in a.request_overrides  # not inherited; stale cleared


def test_switch_endpoint_mismatch_does_not_inherit():
    """A matching provider *name* but a different base_url must not match either
    (endpoint identity is part of the condition)."""
    a = _agent(
        model="think-model",
        base_url="http://10.9.9.9:8000/v1",  # different endpoint than the entry
        request_overrides={"extra_body": {"chat_template_kwargs": {"enable_thinking": True}}},
    )
    arh._apply_switched_provider_request_overrides(a, "custom:main-think")
    assert "extra_body" not in a.request_overrides  # base_url mismatch -> cleared


# ── the switch's own snapshot must carry the switched-to model's body ─────────────────────
#
# ``switch_model`` re-derives ``request_overrides`` for the target model in ``_finish_switch``
# and then records ``_primary_runtime`` — the route a fallback turn / recovery / ``--once``
# restores. Taking the snapshot first recorded the PRE-switch body, so a switch to a model that
# opts out of ``zdr`` cleared ``agent.request_overrides`` but left ``zdr: true`` in the snapshot
# for the next restore to resurrect.

import types

BASE_URL = "https://cheaper.example.test/v1"
PLAIN_MODEL = "deepseek-v4.1-flash-1017"
UNCENSORED_MODEL = "glm-5.3-flash-uncensored"

ZDR_ENTRY = {
    "provider_key": "cheaperinference",
    "name": "Cheaper Inference",
    "base_url": BASE_URL,
    "extra_body": {"zdr": True},
    "models": {PLAIN_MODEL: {}, UNCENSORED_MODEL: {"extra_body": {"zdr": None}}},
}


def _switch_agent(model, overrides):
    a = types.SimpleNamespace(
        model=model, provider="custom", requested_provider="custom:cheaperinference",
        base_url=BASE_URL, api_mode="chat_completions", api_key="sk-test",
        _client_kwargs={"base_url": BASE_URL}, _use_prompt_caching=False, _use_native_cache_layout=False,
        reasoning_config=None, _reasoning_echo_flag=False, request_overrides=overrides,
        runtime_capabilities={}, _custom_providers=[ZDR_ENTRY], _fallback_chain=[], _fallback_model=None,
        _anthropic_prompt_cache_policy=lambda **_k: (False, False),
        _reconcile_credits_after_switch=lambda: None,
    )
    return a


def _install_switch_stubs(monkeypatch):
    """Keep the real override derivation + snapshot; stub the unrelated heavy steps."""
    def _swap(agent, new_model, new_provider, api_key, base_url, api_mode, old_provider, old_norm, new_norm):
        agent.model, agent.provider, agent.requested_provider = new_model, new_provider, new_provider
        agent.base_url, agent.api_mode, agent.api_key = base_url, api_mode, api_key

    monkeypatch.setattr(arh, "_resolve_switch_destination", lambda *a, **k: ("chat_completions", BASE_URL, {}))
    monkeypatch.setattr(arh, "_snapshot_switch_state", lambda agent: {})
    monkeypatch.setattr(arh, "_swap_switch_runtime", _swap)
    monkeypatch.setattr(arh, "_resolve_switch_context_length", lambda agent, snapshot: (None, None))
    monkeypatch.setattr(arh, "_persist_switch_billing_route", lambda agent: None)
    monkeypatch.setattr("agent.chat_completion_helpers._reset_stale_streak", lambda agent: None)
    monkeypatch.setattr("hermes_constants.resolve_reasoning_config", lambda cfg, model: None)
    monkeypatch.setattr("hermes_cli.config.load_config", lambda *a, **k: {})
    monkeypatch.setattr("agent.primary_runtime_snapshot.runtime_entry_owner", lambda *a, **k: None)


def test_switch_snapshot_carries_the_target_models_opt_out(monkeypatch):
    _install_switch_stubs(monkeypatch)
    a = _switch_agent(PLAIN_MODEL, {"extra_body": {"zdr": True}})

    arh.switch_model(a, new_model=UNCENSORED_MODEL, new_provider="custom:cheaperinference",
                     api_key="sk-test", base_url=BASE_URL, api_mode="chat_completions")

    assert "extra_body" not in a.request_overrides
    assert "extra_body" not in a._primary_runtime["request_overrides"]
    # A restore reads the snapshot back onto the agent (what a later fallback/--once turn does).
    arh._apply_primary_runtime_fields(a, a._primary_runtime)
    assert "extra_body" not in a.request_overrides


def test_switch_snapshot_restores_the_body_on_the_way_back(monkeypatch):
    _install_switch_stubs(monkeypatch)
    a = _switch_agent(UNCENSORED_MODEL, {})

    arh.switch_model(a, new_model=PLAIN_MODEL, new_provider="custom:cheaperinference",
                     api_key="sk-test", base_url=BASE_URL, api_mode="chat_completions")

    assert a.request_overrides["extra_body"] == {"zdr": True}
    assert a._primary_runtime["request_overrides"]["extra_body"] == {"zdr": True}
    arh._apply_primary_runtime_fields(a, a._primary_runtime)
    assert a.request_overrides["extra_body"] == {"zdr": True}


def test_switch_snapshot_without_a_custom_entry_keeps_other_overrides(monkeypatch):
    _install_switch_stubs(monkeypatch)
    a = _switch_agent(PLAIN_MODEL, {"extra_body": {"zdr": True}, "service_tier": "priority"})

    arh.switch_model(a, new_model=UNCENSORED_MODEL, new_provider="custom:cheaperinference",
                     api_key="sk-test", base_url=BASE_URL, api_mode="chat_completions")

    assert a._primary_runtime["request_overrides"] == {"service_tier": "priority"}
