"""Unit tests for T3 model route grammar and validation."""

from __future__ import annotations

import sys
from dataclasses import FrozenInstanceError
from pathlib import Path

import pytest

_PLUGIN_DIR = str(Path(__file__).resolve().parents[1])
if _PLUGIN_DIR not in sys.path:
    sys.path.insert(0, _PLUGIN_DIR)

from model_route import DEFAULT_KNOWN_PROVIDERS, T3ModelRoute, T3RouteError, parse_t3_model_route


def test_three_part_shorthand_with_and_without_t3_prefix() -> None:
    r1 = parse_t3_model_route("t3/antigravity/gemini-4-neon")
    assert r1 == T3ModelRoute(
        host="local",
        provider="antigravity",
        instance_id="antigravity-hermes",
        model="gemini-4-neon",
        raw="t3/antigravity/gemini-4-neon",
    )

    r2 = parse_t3_model_route("codex/gpt-5.6", local_host_alias="primary")
    assert r2 == T3ModelRoute(
        host="primary",
        provider="codex",
        instance_id="codex-hermes",
        model="gpt-5.6",
        raw="codex/gpt-5.6",
    )


def test_shorthand_preserves_slashes_inside_model_id() -> None:
    route = parse_t3_model_route(
        "t3/omp/cheaperinference/deepseek-v4.1-flash-1017",
        local_host_alias="primary",
        known_hosts=("primary", "peer-1"),
    )
    assert route.host == "primary"
    assert route.provider == "omp"
    assert route.instance_id == "omp-hermes"
    assert route.model == "cheaperinference/deepseek-v4.1-flash-1017"


def test_four_part_explicit_host_with_known_hosts_and_nested_model() -> None:
    route = parse_t3_model_route(
        "t3/peer-1/omp/cheaperinference/deepseek-v4.1-flash-1017",
        local_host_alias="primary",
        known_hosts=("primary", "peer-1"),
    )
    assert route == T3ModelRoute(
        host="peer-1",
        provider="omp",
        instance_id="omp-hermes",
        model="cheaperinference/deepseek-v4.1-flash-1017",
        raw="t3/peer-1/omp/cheaperinference/deepseek-v4.1-flash-1017",
    )


def test_four_part_explicit_host_when_known_hosts_omitted() -> None:
    route = parse_t3_model_route("t3/workstation-2/codex/gpt-5.6")
    assert route.host == "workstation-2"
    assert route.provider == "codex"
    assert route.instance_id == "codex-hermes"
    assert route.model == "gpt-5.6"


def test_four_part_local_host_alias_explicit() -> None:
    route = parse_t3_model_route("t3/local/grok/grok-4")
    assert route.host == "local"
    assert route.provider == "grok"
    assert route.instance_id == "grok-hermes"
    assert route.model == "grok-4"


def test_instance_map_override_and_custom_provider() -> None:
    imap = {"codex": "codex-custom", "myprov": "myprov-builder"}
    r1 = parse_t3_model_route("t3/codex/gpt-5.6", instance_map=imap)
    assert r1.instance_id == "codex-custom"

    r2 = parse_t3_model_route("t3/myprov/vendor/model-x", instance_map=imap)
    assert r2.host == "local"
    assert r2.provider == "myprov"
    assert r2.instance_id == "myprov-builder"
    assert r2.model == "vendor/model-x"


def test_route_is_frozen_and_error_is_value_error() -> None:
    assert issubclass(T3RouteError, ValueError)
    route = parse_t3_model_route("t3/claude/claude-sonnet-4-6")
    with pytest.raises(FrozenInstanceError):
        route.host = "other"  # type: ignore[misc]


@pytest.mark.parametrize("provider", sorted(DEFAULT_KNOWN_PROVIDERS))
def test_all_default_providers_accepted(provider: str) -> None:
    route = parse_t3_model_route(f"t3/{provider}/demo-model")
    assert route.provider == provider
    assert route.instance_id == f"{provider}-hermes"


@pytest.mark.parametrize(
    "bad_route",
    [
        "",
        "   ",
        "t3",
        "t3/",
        "t3/codex",
        "t3/codex/",
        "t3//codex/gpt-5",
        "t3/local/codex",
        "t3/local/codex/",
        "t3/codex//gpt-5",
        "t3/codex/gpt 5",
        "t3/codex/gpt\n5",
        " t3/codex/gpt-5",
        "t3/codex/gpt-5 ",
        "t3/../codex/gpt-5",
        "t3/UPPER/codex/gpt-5",
        "t3/bad_host/codex/gpt-5",
        "t3/unknownprov/gpt-5",
        "t3/local/unknownprov/gpt-5",
        "t3/peer-a/unknownprov/gpt-5",
    ],
)
def test_malformed_or_unknown_routes_rejected(bad_route: str) -> None:
    with pytest.raises(T3RouteError):
        parse_t3_model_route(bad_route)


def test_unknown_host_rejected_when_known_hosts_provided() -> None:
    with pytest.raises(T3RouteError, match="Unknown T3 host"):
        parse_t3_model_route(
            "t3/rogue-host/codex/gpt-5.6",
            local_host_alias="primary",
            known_hosts=("primary", "peer-1"),
        )


def test_invalid_local_host_alias_or_instance_map_rejected() -> None:
    with pytest.raises(T3RouteError):
        parse_t3_model_route("t3/codex/gpt-5", local_host_alias="../bad")
    with pytest.raises(T3RouteError):
        parse_t3_model_route("t3/codex/gpt-5", instance_map={"codex": ""})
