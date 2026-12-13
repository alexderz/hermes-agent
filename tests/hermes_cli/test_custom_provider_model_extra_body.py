"""Per-model ``extra_body`` overrides on a custom provider entry.

One ``providers.<name>`` entry can serve models that disagree about a request field: a
provider-level ``extra_body`` (e.g. a ``zdr`` zero-data-retention opt-in) applies to the
models that accept it, while ``models.<id>.extra_body`` adds keys, drops an inherited one
with ``null``, or clears the whole body.
"""

import copy

import pytest

from hermes_cli import runtime_provider as rp
from hermes_cli.runtime_provider_custom import (
    _custom_provider_request_overrides,
    custom_provider_extra_body,
    merge_model_extra_body,
)

BASE = "https://cheaper.example.test/v1"

PLAIN = "deepseek-v4.1-flash-1017"
UNCENSORED = "glm-5.3-flash-uncensored"


def _provider_entry(**over):
    entry = {
        "name": "Cheaper Inference",
        "base_url": BASE,
        "key_env": "CHEAPER_TEST_KEY",
        "extra_body": {"zdr": True},
        "models": {
            PLAIN: {},
            UNCENSORED: {"extra_body": {"zdr": None}},
        },
    }
    entry.update(over)
    return entry


class TestMerge:
    def test_provider_body_applies_to_a_plain_model(self):
        assert merge_model_extra_body({"zdr": True}, {}) == {"zdr": True}

    def test_null_drops_the_inherited_key_instead_of_sending_false(self):
        assert merge_model_extra_body({"zdr": True}, {"extra_body": {"zdr": None}}) == {}

    def test_null_drops_only_that_key(self):
        merged = merge_model_extra_body(
            {"zdr": True, "tier": "discount"}, {"extra_body": {"zdr": None}})
        assert merged == {"tier": "discount"}

    def test_row_adds_keys_and_drops_others(self):
        merged = merge_model_extra_body({"zdr": True}, {"extra_body": {"zdr": None, "custom_flag": 1}})
        assert merged == {"custom_flag": 1}

    def test_null_body_clears_everything_inherited(self):
        assert merge_model_extra_body({"zdr": True, "tier": "discount"}, {"extra_body": None}) == {}

    def test_row_without_extra_body_keeps_the_provider_body(self):
        assert merge_model_extra_body({"zdr": True}, {"context_length": 128000}) == {"zdr": True}

    def test_false_is_a_value_not_an_opt_out(self):
        assert merge_model_extra_body({"zdr": True}, {"extra_body": {"zdr": False}}) == {"zdr": False}

    def test_no_provider_body_and_no_row_is_empty(self):
        assert merge_model_extra_body(None, None) == {}


class TestRequestOverrides:
    def test_plain_model_keeps_provider_extra_body(self):
        assert _custom_provider_request_overrides(_provider_entry(), PLAIN) == {
            "extra_body": {"zdr": True}}

    def test_uncensored_model_omits_extra_body_completely(self):
        overrides = _custom_provider_request_overrides(_provider_entry(), UNCENSORED)
        assert overrides == {}

    def test_other_provider_keys_survive_the_opt_out(self):
        entry = _provider_entry(extra_body={"zdr": True, "tier": "discount"})
        assert _custom_provider_request_overrides(entry, UNCENSORED) == {
            "extra_body": {"tier": "discount"}}

    def test_row_clears_the_whole_provider_body(self):
        entry = _provider_entry(extra_body={"zdr": True, "tier": "discount"},
                                models={PLAIN: {"extra_body": None}})
        assert _custom_provider_request_overrides(entry, PLAIN) == {}

    def test_entry_default_model_selects_its_own_row(self):
        entry = _provider_entry(model=UNCENSORED)
        assert _custom_provider_request_overrides(entry) == {}

    def test_unknown_model_keeps_the_provider_body(self):
        assert _custom_provider_request_overrides(_provider_entry(), "not-configured") == {
            "extra_body": {"zdr": True}}

    def test_explicit_target_model_beats_the_entry_default(self):
        entry = _provider_entry(model=UNCENSORED)
        assert _custom_provider_request_overrides(entry, PLAIN) == {"extra_body": {"zdr": True}}

    def test_list_of_dicts_rows_behave_like_the_mapping(self):
        entry = _provider_entry(models=[
            {"id": PLAIN},
            {"id": UNCENSORED, "extra_body": {"zdr": None}},
        ])
        assert custom_provider_extra_body(entry, PLAIN) == {"zdr": True}
        assert custom_provider_extra_body(entry, UNCENSORED) == {}

    def test_plain_id_list_keeps_the_provider_body(self):
        entry = _provider_entry(models=[PLAIN, UNCENSORED])
        assert custom_provider_extra_body(entry, PLAIN) == {"zdr": True}
        assert custom_provider_extra_body(entry, UNCENSORED) == {"zdr": True}

    def test_capabilities_ignore_the_extra_body_row(self):
        # ``_filter_capabilities`` keeps booleans only, so a body in the same row is not a capability.
        from hermes_cli.runtime_provider_custom import _lift_model_capabilities
        entry = _provider_entry(models={PLAIN: {"extra_body": {"zdr": None}, "vision": True}})
        result: dict = {}
        _lift_model_capabilities(entry, PLAIN, result)
        assert result["capabilities"] == {"vision": True}


class TestNoMutation:
    def test_merge_and_overrides_leave_the_config_entry_untouched(self):
        entry = _provider_entry()
        snapshot = copy.deepcopy(entry)
        merge_model_extra_body(entry["extra_body"], entry["models"][UNCENSORED])
        _custom_provider_request_overrides(entry, UNCENSORED)
        _custom_provider_request_overrides(entry, PLAIN)
        assert entry == snapshot

    def test_overrides_do_not_alias_the_config_dict(self):
        entry = _provider_entry()
        overrides = _custom_provider_request_overrides(entry, PLAIN)
        overrides["extra_body"]["zdr"] = "mutated"
        assert entry["extra_body"] == {"zdr": True}


@pytest.fixture
def custom_route(monkeypatch):
    """Resolve the entry through the real ``resolve_runtime_provider`` with a frozen config."""

    def _install(entry):
        config = {"providers": {"cheaperinference": entry},
                  "model": {"provider": "custom:cheaperinference", "default": PLAIN}}
        monkeypatch.setattr(rp, "load_config", lambda *a, **k: config)
        monkeypatch.setattr(rp, "load_pool", lambda *a, **k: _NoPool())
        monkeypatch.setattr(rp, "has_usable_secret", lambda value: bool(value))
        return config

    return _install


class _NoPool:
    def has_credentials(self):
        return False


def test_resolution_keeps_zdr_for_a_plain_model(custom_route):
    custom_route(_provider_entry())
    runtime = rp.resolve_runtime_provider(requested="cheaperinference", target_model=PLAIN)
    assert runtime["request_overrides"] == {"extra_body": {"zdr": True}}


def test_resolution_omits_zdr_for_the_uncensored_model(custom_route):
    custom_route(_provider_entry())
    runtime = rp.resolve_runtime_provider(requested="cheaperinference", target_model=UNCENSORED)
    assert "request_overrides" not in runtime


def test_runtime_dict_carries_no_models_key(custom_route):
    custom_route(_provider_entry())
    runtime = rp.resolve_runtime_provider(requested="cheaperinference", target_model=UNCENSORED)
    assert "models" not in runtime


def test_name_lookup_exposes_per_model_rows_without_mutating_config(custom_route):
    config = custom_route(_provider_entry())
    snapshot = copy.deepcopy(config)
    entry = rp._get_named_custom_provider("cheaperinference")
    assert entry is not None
    assert entry["models"][UNCENSORED] == {"extra_body": {"zdr": None}}
    assert config == snapshot


def test_fallback_entry_applies_the_per_model_override(custom_route):
    from hermes_cli.fallback_config import fallback_entry_runtime_kwargs
    custom_route(_provider_entry())
    kwargs = fallback_entry_runtime_kwargs(
        {"provider": "cheaperinference", "model": UNCENSORED})
    runtime = rp.resolve_runtime_provider(**kwargs)
    assert runtime.get("request_overrides", {}).get("extra_body") is None
    kwargs = fallback_entry_runtime_kwargs(
        {"provider": "cheaperinference", "model": PLAIN})
    assert rp.resolve_runtime_provider(**kwargs)["request_overrides"] == {"extra_body": {"zdr": True}}


def test_normalized_entry_and_doctor_lookup_keep_the_rows(caplog):
    from hermes_cli.config_providers import _normalize_custom_provider_entry
    from hermes_cli.runtime_provider_custom import named_custom_provider_config_path
    config = {"providers": {"cheaperinference": _provider_entry()},
              "model": {"provider": "custom:cheaperinference", "default": PLAIN}}
    normalized = _normalize_custom_provider_entry(_provider_entry(), provider_key="cheaperinference")
    assert normalized is not None
    assert normalized["models"][UNCENSORED] == {"extra_body": {"zdr": None}}
    assert named_custom_provider_config_path("cheaperinference", config) == ("providers", "cheaperinference")
    assert [r for r in caplog.records if r.levelname == "WARNING"] == []


def test_model_picker_lists_dict_shaped_models(monkeypatch):
    import hermes_cli.providers as providers_mod
    monkeypatch.setattr("agent.models_dev.fetch_models_dev", dict)
    monkeypatch.setattr(providers_mod, "HERMES_OVERLAYS", {})
    monkeypatch.setattr("hermes_cli.models.fetch_api_models", lambda *a, **k: [])
    monkeypatch.setattr("hermes_cli.models.cached_provider_model_ids", lambda *a, **k: [])
    monkeypatch.setattr("hermes_cli.models.provider_model_ids", lambda *a, **k: [])
    from hermes_cli.model_switch import list_authenticated_providers
    entry = {**_provider_entry(), "discover_models": False}
    rows = list_authenticated_providers(
        current_provider="cheaperinference", user_providers={"cheaperinference": entry},
        custom_providers=[], max_models=50,
    )
    row = next(r for r in rows if "cheaperinference" in str(r["slug"]))
    assert {PLAIN, UNCENSORED} <= set(row["models"])


def test_custom_endpoint_panel_lists_every_models_shape():
    from hermes_cli.web_routers.config_env import _models_from_custom_endpoint_entry
    assert _models_from_custom_endpoint_entry(
        {"models": {PLAIN: {}, UNCENSORED: {"extra_body": {"zdr": None}}}}) == [PLAIN, UNCENSORED]
    assert _models_from_custom_endpoint_entry(
        {"models": [{"id": PLAIN}, {"id": UNCENSORED, "extra_body": {"zdr": None}}]}
    ) == [PLAIN, UNCENSORED]
    assert _models_from_custom_endpoint_entry({"models": [PLAIN, UNCENSORED]}) == [PLAIN, UNCENSORED]


class TestImmutabilityAndMatching:
    def test_normalized_models_is_a_copy_with_sentinels_stripped(self):
        from hermes_cli.runtime_provider_custom import _normalized_entry_models
        entry = _provider_entry(models={
            "__discovered_model_catalog__": True, "__explicit_model_allowlist__": True, PLAIN: {}})
        models = _normalized_entry_models(entry)
        assert models == {PLAIN: {}}
        models["injected"] = {}
        assert "injected" not in entry["models"]

    def test_provider_level_nested_values_are_deep_copied(self):
        nested = {"chat_template_kwargs": {"enable_thinking": True}}
        entry = _provider_entry(extra_body=nested)
        body = custom_provider_extra_body(entry, PLAIN)
        body["chat_template_kwargs"]["enable_thinking"] = False
        assert nested == {"chat_template_kwargs": {"enable_thinking": True}}

    def test_model_row_nested_values_are_deep_copied(self):
        row_body = {"provider": {"order": ["a"]}}
        entry = _provider_entry(extra_body={}, models={PLAIN: {"extra_body": row_body}})
        body = custom_provider_extra_body(entry, PLAIN)
        body["provider"]["order"].append("b")
        assert row_body == {"provider": {"order": ["a"]}}

    def test_case_and_whitespace_insensitive_row_lookup(self):
        entry = _provider_entry(models={f"  {UNCENSORED}  ": {"extra_body": {"zdr": None}}})
        assert custom_provider_extra_body(entry, UNCENSORED.upper()) == {}
        assert _custom_provider_request_overrides(entry, f" {UNCENSORED}") == {}

    def test_capabilities_match_a_padded_row_case_insensitively(self):
        from hermes_cli.runtime_provider_custom import _lift_model_capabilities
        entry = _provider_entry(models={f"{PLAIN.title()} ": {"vision": True}})
        result: dict = {}
        _lift_model_capabilities(entry, PLAIN, result)
        assert result["capabilities"] == {"vision": True}


def test_entry_without_a_default_model_never_reports_the_profiles_default(monkeypatch):
    """``model.default`` belongs to another route: never stamp it on this custom runtime."""
    def _no_pool(*_a, **_k):
        return _NoPool()

    monkeypatch.setattr(rp, "load_pool", _no_pool)
    monkeypatch.setattr(rp, "has_usable_secret", lambda value: bool(value))
    monkeypatch.setattr(rp, "_get_model_config", lambda: {"provider": "openai-codex",
                                                          "default": "gpt-6.1-sol-900k"})
    config = {"providers": {"cheaperinference": {"name": "Cheaper Inference", "base_url": BASE,
                                                 "key_env": "CHEAPER_TEST_KEY",
                                                 "extra_body": {"zdr": True}}},
              "model": {"provider": "openai-codex", "default": "gpt-6.1-sol-900k"}}
    monkeypatch.setattr(rp, "load_config", lambda *a, **k: config)
    runtime = rp.resolve_runtime_provider(requested="cheaperinference")
    assert runtime.get("model") is None
    assert runtime["request_overrides"] == {"extra_body": {"zdr": True}}


def test_route_default_is_a_lookup_when_the_profile_runs_this_entry(monkeypatch):
    """The profile default still selects the per-model row when it IS this entry's model."""
    monkeypatch.setattr(rp, "load_pool", lambda *a, **k: _NoPool())
    monkeypatch.setattr(rp, "has_usable_secret", lambda value: bool(value))
    entry = _provider_entry(models={PLAIN: {"context_length": 200000}, UNCENSORED: {"extra_body": {"zdr": None}}})
    entry["model"] = ""
    monkeypatch.setattr(rp, "_get_model_config",
                        lambda: {"provider": "custom:cheaperinference", "default": UNCENSORED})
    config = {"providers": {"cheaperinference": entry},
              "model": {"provider": "custom:cheaperinference", "default": UNCENSORED}}
    monkeypatch.setattr(rp, "load_config", lambda *a, **k: config)
    runtime = rp.resolve_runtime_provider(requested="cheaperinference")
    # The opt-out row is still found for lookups, and the unrelated default is not stamped as the model.
    assert runtime.get("model") is None
    assert "request_overrides" not in runtime
