"""Tests for custom-provider model matching (extra_body / service_tier drop bug).

July 2026 incident: a custom provider with a multi-model catalog
(``models: {gpt-5.5: {}, gpt-5.6-terra: {}, ...}``) and a ``model``/
``default_model`` differing from the session model failed
``_custom_provider_model_matches``, so ``extra_body: {service_tier: flex}``
was silently dropped — every request billed at standard tier (~2.3x).
"""

import pytest

from agent.agent_init import (
    _custom_provider_extra_body_for_agent,
    _custom_provider_model_matches,
)

BASE = "https://api.openai.com/v1"


def _entry(**over):
    e = {
        "name": "openai",
        "base_url": BASE,
        "extra_body": {"service_tier": "flex"},
    }
    e.update(over)
    return e


class TestModelMatches:


    def test_catalog_miss_falls_back_to_model_field(self):
        e = _entry(model="gpt-5.5", models={"gpt-5.5": {}})
        assert _custom_provider_model_matches("gpt-5.5", e)
        assert not _custom_provider_model_matches("gpt-4o", e)


    def test_catalog_case_insensitive(self):
        e = _entry(models={"GPT-5.6-Terra": {}})
        assert _custom_provider_model_matches("gpt-5.6-terra", e)


class TestExtraBodyResolution:
    def test_multi_model_provider_yields_extra_body(self):
        # The exact sweeper-profile shape that failed in production.
        entry = _entry(
            model="gpt-5.5",
            models={"gpt-5.5": {}, "gpt-5.6-sol": {}, "gpt-5.6-terra": {}},
        )
        got = _custom_provider_extra_body_for_agent(
            provider="custom", model="gpt-5.6-terra",
            base_url=BASE, custom_providers=[entry],
        )
        assert got == {"service_tier": "flex"}

    def test_non_catalog_model_gets_no_override(self):
        entry = _entry(model="gpt-5.5", models={"gpt-5.5": {}})
        got = _custom_provider_extra_body_for_agent(
            provider="custom", model="gpt-4o",
            base_url=BASE, custom_providers=[entry],
        )
        assert got is None

    def test_non_custom_provider_unaffected(self):
        entry = _entry(models={"gpt-5.6-terra": {}})
        got = _custom_provider_extra_body_for_agent(
            provider="openrouter", model="gpt-5.6-terra",
            base_url=BASE, custom_providers=[entry],
        )
        assert got is None


class TestPerModelOverrides:
    """``models.<id>.extra_body`` decides the body for the session's own model."""

    def _entry(self, **over):
        e = {
            "name": "cheaper",
            "provider_key": "cheaperinference",
            "base_url": BASE,
            "extra_body": {"zdr": True},
            "models": {"plain-model": {}, "uncensored-model": {"extra_body": {"zdr": None}}},
        }
        e.update(over)
        return e

    def test_compliant_model_keeps_the_provider_body(self):
        got = _custom_provider_extra_body_for_agent(
            provider="custom:cheaperinference", model="plain-model",
            base_url=BASE, custom_providers=[self._entry()],
        )
        assert got == {"zdr": True}

    def test_opted_out_model_gets_no_body_at_all(self):
        # Not ``{"zdr": False}`` and not the provider body: nothing is sent.
        got = _custom_provider_extra_body_for_agent(
            provider="custom:cheaperinference", model="uncensored-model",
            base_url=BASE, custom_providers=[self._entry()],
        )
        assert got is None

    def test_partially_opted_out_model_keeps_the_other_keys(self):
        entry = self._entry(extra_body={"zdr": True, "tier": "discount"})
        got = _custom_provider_extra_body_for_agent(
            provider="custom:cheaperinference", model="uncensored-model",
            base_url=BASE, custom_providers=[entry],
        )
        assert got == {"tier": "discount"}

    def test_row_clears_the_whole_provider_body(self):
        entry = self._entry(models={"plain-model": {"extra_body": None}})
        got = _custom_provider_extra_body_for_agent(
            provider="custom:cheaperinference", model="plain-model",
            base_url=BASE, custom_providers=[entry],
        )
        assert got is None

    def test_config_is_not_mutated(self):
        import copy
        entry = self._entry()
        snapshot = copy.deepcopy(entry)
        _custom_provider_extra_body_for_agent(
            provider="custom:cheaperinference", model="uncensored-model",
            base_url=BASE, custom_providers=[entry],
        )
        assert entry == snapshot

    def test_list_of_dicts_catalog_matches_its_model_ids(self):
        entry = self._entry(models=[{"id": "plain-model"}, {"id": "uncensored-model",
                                                             "extra_body": {"zdr": None}}])
        assert _custom_provider_model_matches("uncensored-model", entry)
        got = _custom_provider_extra_body_for_agent(
            provider="custom:cheaperinference", model="uncensored-model",
            base_url=BASE, custom_providers=[entry],
        )
        assert got is None

    def test_merge_keeps_the_model_body_over_runtime_overrides(self):
        # The init-time merge starts from the provider body; the model row must win, or an opt-out
        # re-adds the inherited key the resolver already dropped.
        from types import SimpleNamespace
        from agent.agent_init import _merge_custom_provider_extra_body
        agent = SimpleNamespace(
            provider="custom:cheaperinference", model="uncensored-model", base_url=BASE,
            request_overrides={"extra_body": {"caller_only": True}},
        )
        _merge_custom_provider_extra_body(agent, [self._entry()])
        assert agent.request_overrides["extra_body"] == {"caller_only": True}


class TestRouteResolution:
    """Which entry owns the route, and whether its empty body may fall through."""

    def _entry(self, **over):
        e = {
            "provider_key": "cheaperinference",
            "name": "Cheaper Inference",
            "base_url": BASE,
            "extra_body": {"zdr": True},
            "models": {"plain-model": {}, "uncensored-model": {"extra_body": {"zdr": None}}},
        }
        e.update(over)
        return e

    def _body(self, **kw):
        return _custom_provider_extra_body_for_agent(
            model=kw.pop("model"), base_url=kw.pop("base_url", BASE), custom_providers=kw.pop("entries"), **kw)

    def test_opted_out_entry_never_falls_through_to_a_sibling(self):
        shared = "https://shared.example.test/v1"
        opted_out = {"name": "first", "base_url": shared, "models": {"m": {"extra_body": None}}}
        sibling = {"name": "second", "base_url": shared, "extra_body": {"zdr": True}}
        assert self._body(provider="custom", model="m", base_url=shared,
                          entries=[opted_out, sibling]) is None

    def test_sibling_declared_for_other_models_is_never_lent(self):
        shared = "https://shared.example.test/v1"
        other = {"name": "other", "base_url": shared, "model": "x", "extra_body": {"zdr": True}}
        assert self._body(provider="custom", model="m", base_url=shared, entries=[other]) is None

    def test_bare_provider_name_resolves_the_entry(self):
        entries = [self._entry()]
        assert self._body(provider="cheaperinference", model="plain-model", entries=entries) == {"zdr": True}
        assert self._body(provider="cheaperinference", model="uncensored-model", entries=entries) is None

    def test_bare_display_name_resolves_the_entry(self):
        entries = [self._entry()]
        assert self._body(provider="Cheaper Inference", model="plain-model", entries=entries) == {"zdr": True}

    def test_unknown_bare_name_stays_a_non_custom_route(self):
        assert self._body(provider="openrouter", model="plain-model", entries=[self._entry()]) is None


class TestProviderSpellings:
    """Every spelling the runtime accepts for an entry must find it here too."""

    LEGACY = {
        "name": "Cheaper Inference",  # legacy entry: no provider_key
        "base_url": BASE,
        "extra_body": {"zdr": True},
        "models": {"plain-model": {}, "uncensored-model": {"extra_body": {"zdr": None}}},
    }
    KEYED = dict(LEGACY, provider_key="cheaperinference")

    @pytest.mark.parametrize("provider", ["Cheaper Inference", "cheaper-inference", "custom:cheaper-inference",
                                          "CHEAPER INFERENCE"])
    def test_legacy_space_named_entry_is_found(self, provider):
        for model, expected in (("plain-model", {"zdr": True}), ("uncensored-model", None)):
            assert _custom_provider_extra_body_for_agent(
                provider=provider, model=model, base_url=BASE, custom_providers=[self.LEGACY]) == expected

    @pytest.mark.parametrize("provider", ["custom:cheaper-inference", "custom:cheaperinference", "cheaper-inference"])
    def test_keyed_entry_is_found_by_slug_spellings(self, provider):
        assert _custom_provider_extra_body_for_agent(
            provider=provider, model="plain-model", base_url=BASE, custom_providers=[self.KEYED]) == {"zdr": True}

    def test_fallback_scrub_resolves_a_space_named_entry(self):
        import types
        from agent.chat_completion_helpers import _rescope_fallback_extra_body
        agent = types.SimpleNamespace(model="uncensored-model", provider="Cheaper Inference", base_url=BASE,
                                      request_overrides={"extra_body": {"zdr": True}},
                                      _custom_providers=[self.LEGACY])
        _rescope_fallback_extra_body(agent, old_model="plain-model", old_provider="Cheaper Inference",
                                     old_base_url=BASE)
        assert "extra_body" not in agent.request_overrides


class TestEntryServesModel:
    """One ``models:`` reader: every shape, the id/name fallback, and no empty-model match."""

    def test_tuple_catalog(self):
        from hermes_cli.runtime_provider_custom import _entry_serves_model
        entry = {"base_url": BASE, "extra_body": {"zdr": True}, "models": ("plain-model", "other-model")}
        assert _entry_serves_model(entry, "plain-model")
        assert not _entry_serves_model(entry, "absent-model")
        assert _custom_provider_extra_body_for_agent(
            provider="custom", model="plain-model", base_url=BASE, custom_providers=[entry]) == {"zdr": True}

    def test_whitespace_only_id_falls_back_to_name(self):
        from hermes_cli.runtime_provider_custom import _entry_serves_model
        entry = {"base_url": BASE, "extra_body": {"zdr": True},
                 "models": [{"id": "   ", "name": "plain-model"}]}
        assert _entry_serves_model(entry, "plain-model")

    def test_empty_model_matches_nothing(self):
        from hermes_cli.runtime_provider_custom import _entry_serves_model
        assert not _entry_serves_model({"model": "", "base_url": BASE}, "")
        assert not _entry_serves_model({"default_model": "", "base_url": BASE}, "")
