"""Host-only shared projection + inline branch surface tests for temporary overrides."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from persistence.core.errors import AuthorityRefusal

_KEY = "hermes_agy_acp"
_MODE = "r4_fake_delegated"
_PIN = {"login_id": "primary", "login_root_id": "ROOT_P", "login_model": "gemini-4-neon"}
_OVERRIDE = {"login_id": "reserve", "login_root_id": "ROOT_R", "source": "grant"}


def _register_runtime(request, fork_session=None, *, key=_KEY):
    from agent.delegated_runtime import (
        DelegatedRuntimeSpec, register_delegated_runtime, unregister_delegated_runtime,
    )

    async def run_turn(agent, **kwargs):
        raise AssertionError("no turn")

    spec = DelegatedRuntimeSpec(
        api_mode=_MODE,
        run_turn=run_turn,
        owns_authoritative_thread=True,
        supports_hermes_compaction=False,
        refuses_checkpoint_required=True,
        route_assignment=lambda **kwargs: None,
        route_assignment_key=key,
        **({"fork_session": fork_session} if fork_session is not None else {}),
    )
    register_delegated_runtime(spec, replace=True)
    request.addfinalizer(lambda: unregister_delegated_runtime(_MODE, expected=spec))
    return spec


def test_projection_override_only_parent_is_restriction_only_no_authority():
    from agent.delegated_runtime import branch_projection_for_key, temporary_assignment_for_key
    parent = {"api_mode": _MODE, _KEY: {"login_override": dict(_OVERRIDE)}}
    assert temporary_assignment_for_key(_KEY, parent) is True
    assert branch_projection_for_key(_KEY, parent) == {_KEY: {"login_history_crossed": True}}


def test_projection_ordinary_pin_plus_override_keeps_pin_and_restriction_only():
    from agent.delegated_runtime import branch_projection_for_key, temporary_assignment_for_key
    parent = {
        "api_mode": _MODE,
        _KEY: {**_PIN, "login_override": dict(_OVERRIDE), "login_history_crossed": False,
               "session_id": "native-parent", "acp_session_id": "native-parent"},
    }
    assert temporary_assignment_for_key(_KEY, parent) is True
    projected = branch_projection_for_key(_KEY, parent)[_KEY]
    assert projected == {**_PIN, "login_history_crossed": True}
    assert "login_override" not in projected
    assert "session_id" not in projected and "acp_session_id" not in projected


def test_projection_ordinary_pin_without_override_preserves_ordinary_behavior():
    from agent.delegated_runtime import (
        branch_projection_for_key, branch_pin_model_config, temporary_assignment_for_key,
    )
    parent = {"api_mode": _MODE, _KEY: {**_PIN}}
    assert temporary_assignment_for_key(_KEY, parent) is False
    assert branch_projection_for_key(_KEY, parent) == {_KEY: dict(_PIN)}
    # Legacy/no-pin record with no override and no restriction stays absent as before.
    assert branch_projection_for_key(_KEY, {"api_mode": _MODE, _KEY: {"session_id": "x"}}) == {}
    # Unrelated non-delegated provider does not invent a branch assignment key.
    policy = {"config_json": json.dumps({"model": {"provider": "custom", "default": "model"}})}
    assert branch_pin_model_config({"api_mode": _MODE, _KEY: {**_PIN, "login_override": dict(_OVERRIDE)}}, policy) == {}


@pytest.mark.parametrize("raw", [
    "bad", [], {}, {"login_id": "reserve"},
    {"login_id": "", "login_root_id": "R", "source": "grant"},
    {"login_id": "reserve", "login_root_id": " ", "source": "grant"},
    {"login_id": "reserve", "login_root_id": "R", "source": "other"},
    {"login_id": "reserve", "login_root_id": "R", "source": "Grant"},
])
def test_malformed_override_rejects_branch_fail_closed(raw):
    from agent.delegated_runtime import branch_projection_for_key
    parent = {"api_mode": _MODE, _KEY: {"login_override": raw}}
    with pytest.raises(AuthorityRefusal) as caught:
        branch_projection_for_key(_KEY, parent)
    assert caught.value.reason == "route_assignment_unavailable"
    assert caught.value.field == "branch"


def test_malformed_restriction_and_partial_pin_fail_closed():
    from agent.delegated_runtime import branch_projection_for_key
    for parent_mc in (
        {"api_mode": _MODE, _KEY: {"login_override": dict(_OVERRIDE), "login_history_crossed": "true"}},
        {"api_mode": _MODE, _KEY: {"login_id": "primary", "login_root_id": "ROOT_P"}},
    ):
        with pytest.raises(AuthorityRefusal) as caught:
            branch_projection_for_key(_KEY, parent_mc)
        assert caught.value.reason == "route_assignment_unavailable"
        assert caught.value.field == "branch"


def test_fresh_native_patch_preserved_for_ordinary_parent_and_restores_restriction():
    from agent.delegated_runtime import (
        merge_branch_projection, prepared_branch_patch_is_current,
    )
    projection = {_KEY: {**_PIN, "login_history_crossed": True}}
    fresh = {_KEY: {**_PIN, "session_id": "native-child", "acp_session_id": "native-child",
                    "login_history_crossed": False}}
    assert prepared_branch_patch_is_current(fresh, projection) is True
    merged = merge_branch_projection(fresh, projection)
    assert merged[_KEY]["login_history_crossed"] is True
    assert merged[_KEY]["session_id"] == "native-child"
    # Stale mismatched pin is dropped.
    stale = {_KEY: {"login_id": "other", "login_root_id": "R2", "login_model": "m"}}
    assert prepared_branch_patch_is_current(stale, projection) is False
    # A candidate carrying an override is never current for a projection.
    with_override = {_KEY: {**_PIN, "login_override": dict(_OVERRIDE)}}
    assert prepared_branch_patch_is_current(with_override, projection) is False
    # Restriction-only projection drops any candidate runtime fields.
    restriction_only = {_KEY: {"login_history_crossed": True}}
    assert prepared_branch_patch_is_current(
        {_KEY: {**_PIN, "session_id": "stale"}}, restriction_only
    ) is False
    assert merge_branch_projection(
        {_KEY: {**_PIN, "login_override": dict(_OVERRIDE), "session_id": "stale"}},
        restriction_only,
    ) == {_KEY: {"login_history_crossed": True}}


def test_shared_inline_projection_drops_stale_override_and_native_handles(request):
    from agent.delegated_runtime_fork import branch_config_with_parent_projection
    stale = {_KEY: {**_PIN, "login_override": dict(_OVERRIDE), "session_id": "acp-stale",
                    "acp_session_id": "acp-stale", "login_history_crossed": False}}
    spec = _register_runtime(request, fork_session=lambda **kwargs: dict(stale))
    parent_mc = {"api_mode": _MODE, _KEY: {**_PIN, "login_override": dict(_OVERRIDE)}}
    projected = branch_config_with_parent_projection(spec, dict(stale), parent_mc)
    assert projected == {_KEY: {**_PIN, "login_history_crossed": True}}
    assert "login_override" not in json.dumps(projected)
    assert "acp-stale" not in json.dumps(projected)
    # Override-only parent -> restriction-only projection, no pin/authority/handles.
    parent_only = {"api_mode": _MODE, _KEY: {"login_override": dict(_OVERRIDE)}}
    projected_only = branch_config_with_parent_projection(spec, dict(stale), parent_only)
    assert projected_only == {_KEY: {"login_history_crossed": True}}


def test_cli_inline_branch_temporary_parent_drops_override_and_handles(request):
    from agent.delegated_runtime_fork import cli_branch_config
    stale = {_KEY: {**_PIN, "login_override": dict(_OVERRIDE), "session_id": "acp-stale",
                    "acp_session_id": "acp-stale"}}
    _register_runtime(request, fork_session=lambda **kwargs: dict(stale))
    parent_mc = {"api_mode": _MODE, _KEY: {**_PIN, "login_override": dict(_OVERRIDE)}}

    class Db:
        def get_session(self, sid):
            return {"model_config": json.dumps(parent_mc)}

    cli = SimpleNamespace(max_turns=4, reasoning_config={}, agent=SimpleNamespace(api_mode=_MODE),
                          _session_db=Db())
    config = cli_branch_config(cli, "parent", "child")
    assert config[_KEY] == {**_PIN, "login_history_crossed": True}
    assert "login_override" not in json.dumps(config)
    assert "acp-stale" not in json.dumps(config)


def test_messaging_inline_branch_temporary_parent_drops_override_and_handles(request):
    from gateway.slash_commands_session import GatewaySessionCommandsMixin
    stale = {_KEY: {**_PIN, "login_override": dict(_OVERRIDE), "session_id": "acp-stale"}}
    _register_runtime(request, fork_session=lambda **kwargs: dict(stale))
    parent_mc = {"api_mode": _MODE, _KEY: {**_PIN, "login_override": dict(_OVERRIDE)}}

    class Sessions:
        async def get(self, sid):
            return SimpleNamespace(model_config=json.dumps(parent_mc))

    class Persistence:
        aio = SimpleNamespace(sessions=Sessions())

    class Dummy:
        persistence = Persistence()

        def _resolve_session_agent_runtime(self, **kwargs):
            return "gemini-4-neon", {"api_mode": _MODE}

        def _cached_agent_for(self, key, lockless_fallback=False):
            return None

        async def _run_in_executor_with_context(self, fn, *args):
            return fn(*args)

    result = asyncio.run(GatewaySessionCommandsMixin._delegated_branch_model_config(
        Dummy(), source=SimpleNamespace(), session_key="k", parent_session_id="parent",
        child_session_id="child",
    ))
    assert result[_KEY] == {**_PIN, "login_history_crossed": True}
    assert "login_override" not in json.dumps(result)
    assert "acp-stale" not in json.dumps(result)


def test_api_inline_branch_temporary_parent_drops_override_and_handles(request):
    from gateway.platforms.api_server_fork import fork_patch_for_source
    stale = {_KEY: {**_PIN, "login_override": dict(_OVERRIDE), "session_id": "acp-stale"}}
    _register_runtime(request, fork_session=lambda **kwargs: dict(stale))
    parent_mc = {"api_mode": _MODE, _KEY: {**_PIN, "login_override": dict(_OVERRIDE)}}
    source = {"model": "gemini-4-neon", "model_config": parent_mc}
    patch = asyncio.run(fork_patch_for_source(source, "parent", "child", None))
    assert patch[_KEY] == {**_PIN, "login_history_crossed": True}
    assert "login_override" not in json.dumps(patch)
    assert "acp-stale" not in json.dumps(patch)
