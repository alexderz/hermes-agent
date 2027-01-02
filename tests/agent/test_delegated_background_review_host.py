"""Host-side regression tests for opted-in native delegated background review (DER-1040).

Covers:
- Trailing optional ``DelegatedRuntimeSpec.supports_forked_background_review`` field
  and validation without broadening ``_parent_can_emit_tool_calls`` or side questions.
- Opted-in same-model review marker handoff (``_delegated_review_parent``,
  ``_delegated_review_tools``) after hook vetoes and effective host permission
  intersection, ignoring a delegated session's narrow advertised MCP schema.
- Preservation of parent ``session_id``, ``_persist_disabled=True``,
  ``_memory_write_origin='background_review'``, ``_review_attended``, and
  ``skip_background_review=True`` (no recursion / no cross-model fallback).
- Fail-closed guards when routed to a runtime requiring native same-model review
  or on mismatched/non-review paths.
- Skip-latch release, parent-reference cleanup on success and failure, delegated
  ``result["messages"]`` summary extraction, no-result guard, and refusing to mark
  failed/interrupted/partial forks as ``examined``.
"""

from __future__ import annotations

import contextvars
import datetime as dt
import json
import threading
from dataclasses import fields
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from agent import background_review as br
from agent.delegated_runtime import (
    DelegatedRuntimeSpec,
    get_delegated_runtime,
    register_delegated_runtime,
    unregister_delegated_runtime,
)


def _dummy_turn(_agent, **_kwargs):
    return {"final_response": "ok", "messages": [], "completed": True, "api_calls": 1}


def _run_review_in_isolated_context(*args, **kwargs):
    """Run ``br._run_review_in_thread`` in a copied ContextVar context, matching production's worker thread."""
    return contextvars.copy_context().run(br._run_review_in_thread, *args, **kwargs)


@pytest.fixture
def register_mode():
    specs: list[DelegatedRuntimeSpec] = []

    def _register(spec: DelegatedRuntimeSpec) -> DelegatedRuntimeSpec:
        unregister_delegated_runtime(spec.api_mode)
        registered = register_delegated_runtime(spec)
        specs.append(registered)
        return registered

    try:
        yield _register
    finally:
        for spec in reversed(specs):
            unregister_delegated_runtime(spec.api_mode, expected=spec)


@pytest.fixture
def isolated_home(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    (home / "config.yaml").write_text(
        "memory:\n  memory_enabled: true\n  user_profile_enabled: true\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("HERMES_HOME", str(home))
    from hermes_cli import config as config_module

    config_module._LOAD_CONFIG_CACHE.clear()
    config_module._RAW_CONFIG_CACHE.clear()
    yield home
    config_module._LOAD_CONFIG_CACHE.clear()
    config_module._RAW_CONFIG_CACHE.clear()


def _make_parent(
    *,
    api_mode: str = "agy_review_test",
    provider: str = "hermes-agy",
    model: str = "gemini-4-neon-high",
    enabled_toolsets=None,
    disabled_toolsets=None,
    memory_enabled: bool = True,
    user_profile_enabled: bool = False,
):
    parent = SimpleNamespace(
        provider=provider,
        model=model,
        api_mode=api_mode,
        base_url="",
        platform="cli",
        session_id="parent-session-123",
        session_start=dt.datetime(2026, 12, 31, 12, 0, 0),
        client=None,
        quiet_mode=True,
        _memory_store=None,
        _memory_enabled=memory_enabled,
        _user_profile_enabled=user_profile_enabled,
        _memory_nudge_interval=0,
        _skill_nudge_interval=0,
        _cached_system_prompt="system",
        _cached_system_prompt_static=None,
        _static_rebuild_failed_for=None,
        _cache_ttl="5m",
        _cache_ttl_adaptive=False,
        _context_cwd_is_launch_artifact=False,
        _background_review_lock=threading.Lock(),
        _background_review_run=None,
        _background_review_agent=None,
        _active_children_lock=threading.Lock(),
        _active_children=[],
        _session_db=None,
        persistence=None,
        _parent_session_id=None,
        reasoning_config={"effort": "high"},
        ephemeral_system_prompt=None,
        prefill_messages=None,
        request_overrides={},
        max_tokens=None,
        acp_command=None,
        acp_args=[],
        _credential_pool=None,
        enabled_toolsets=enabled_toolsets,
        disabled_toolsets=disabled_toolsets,
        # Simulate a delegated session advertising only one narrow MCP tool.
        tools=[{"type": "function", "function": {"name": "mcp__hermes-tools__web_search"}}],
        valid_tool_names={"mcp__hermes-tools__web_search"},
        memory_notifications="on",
        background_review_callback=None,
        _MEMORY_REVIEW_PROMPT="review memory",
        _SKILL_REVIEW_PROMPT="review skills",
        _COMBINED_REVIEW_PROMPT="review both",
        _safe_print=lambda _msg: None,
        _emit_warning=lambda _msg: None,
        _emit_auxiliary_failure=lambda _label, _exc: None,
        _conversation_root_id=lambda: "parent-root-123",
    )
    parent._current_main_runtime = lambda: {
        "api_mode": parent.api_mode,
        "api_key": "",
        "base_url": "",
    }
    return parent


class _FakeFork:
    def __init__(self, init_kwargs: dict, *, run_fn=None):
        self.init_kwargs = dict(init_kwargs)
        self.provider = init_kwargs.get("provider")
        self.model = init_kwargs.get("model")
        self.api_mode = init_kwargs.get("api_mode")
        self.platform = init_kwargs.get("platform")
        self.skip_background_review = init_kwargs.get("skip_background_review", False)
        self._session_messages = []
        self.session_input_tokens = 0
        self.session_output_tokens = 0
        self.session_cache_read_tokens = 0
        self.session_cache_write_tokens = 0
        self.session_reasoning_tokens = 0
        self.session_api_calls = 0
        self.session_estimated_cost_usd = None
        self.base_url = init_kwargs.get("base_url")
        self.context_compressor = SimpleNamespace(
            context_length=100_000,
            bind_session_state=lambda **_kw: None,
        )
        self.released = False
        self.run_called = False
        self.observed = {}
        self._run_fn = run_fn

    def run_conversation(self, *, user_message, conversation_history):
        self.run_called = True
        self.observed = {
            "user_message": user_message,
            "conversation_history": conversation_history,
            "has_review_parent": hasattr(self, "_delegated_review_parent"),
            "review_parent": getattr(self, "_delegated_review_parent", None),
            "has_review_tools": hasattr(self, "_delegated_review_tools"),
            "review_tools": getattr(self, "_delegated_review_tools", None),
            "session_id": self.session_id,
            "persist_disabled": self._persist_disabled,
            "memory_write_origin": self._memory_write_origin,
            "review_attended": getattr(self, "_review_attended", None),
            "skip_background_review": self.skip_background_review,
            "model": self.model,
            "provider": self.provider,
            "api_mode": self.api_mode,
        }
        if self._run_fn is not None:
            return self._run_fn(self)
        return {"completed": True, "messages": [], "final_response": "Nothing to save."}

    def release_clients(self):
        self.released = True


def _patch_fake_fork(captured: list[_FakeFork], *, run_fn=None):
    def _build(_agent, task_cfg=None, *, max_iterations, write_origin="background_review"):
        rt = br._resolve_review_runtime(_agent, task_cfg)
        routed = bool(rt.get("routed"))
        init_kwargs = br._fork_init_kwargs(_agent, rt, routed, max_iterations, task_cfg)
        fork = _FakeFork(init_kwargs, run_fn=run_fn)
        fork._memory_write_origin = fork._memory_write_context = write_origin
        fork._turn_origin = write_origin
        fork._persist_disabled = True
        fork._end_session_on_close = False
        fork._session_db = fork.persistence = None
        fork._memory_store = _agent._memory_store
        fork._memory_enabled = _agent._memory_enabled
        fork._user_profile_enabled = _agent._user_profile_enabled
        fork._memory_nudge_interval = fork._skill_nudge_interval = 0
        fork.session_id = _agent.session_id
        captured.append(fork)
        return fork, rt, routed

    return patch.object(br, "build_cache_parity_fork", side_effect=_build)


class TestDelegatedReviewSpec:
    def test_legacy_positional_signature_and_keyword_only_route_fields(self):
        import inspect

        old_names = [
            "api_mode", "run_turn", "activate_fallback", "owns_authoritative_thread",
            "supports_hermes_compaction", "refuses_checkpoint_required",
            "background_review_fallback_mode", "close_session", "lease_host_id",
            "compact_session", "fork_session", "list_commands",
            "supports_forked_background_review",
        ]
        spec_fields = fields(DelegatedRuntimeSpec)
        assert spec_fields[-1].name == "supports_forked_background_review"
        assert [f.name for f in spec_fields if not f.kw_only] == old_names
        assert [f.name for f in spec_fields if f.kw_only] == [
            "route_assignment", "route_assignment_key",
        ]
        sig = inspect.signature(DelegatedRuntimeSpec)
        assert [p.name for p in sig.parameters.values()
                if p.kind is inspect.Parameter.POSITIONAL_OR_KEYWORD] == old_names
        assert [p.name for p in sig.parameters.values()
                if p.kind is inspect.Parameter.KEYWORD_ONLY] == [
            "route_assignment", "route_assignment_key",
        ]
        defaults = {f.name: f.default for f in spec_fields}
        assert defaults["activate_fallback"] is None
        assert defaults["owns_authoritative_thread"] is True
        assert defaults["supports_hermes_compaction"] is False
        assert defaults["refuses_checkpoint_required"] is True
        assert defaults["background_review_fallback_mode"] is None
        assert defaults["close_session"] is None
        assert defaults["lease_host_id"] is None
        assert defaults["compact_session"] is None
        assert defaults["fork_session"] is None
        assert defaults["list_commands"] is None
        assert defaults["supports_forked_background_review"] is False
        assert defaults["route_assignment"] is None
        assert defaults["route_assignment_key"] is None

        legacy_true = DelegatedRuntimeSpec(
            "compat_probe", _dummy_turn, None, True, False, True,
            None, None, None, None, None, None, True,
        )
        assert legacy_true.supports_forked_background_review is True
        assert legacy_true.route_assignment is None
        assert legacy_true.route_assignment_key is None
        legacy_false = DelegatedRuntimeSpec(
            "compat_probe_false", _dummy_turn, None, True, False, True,
            None, None, None, None, None, None, False,
        )
        assert legacy_false.supports_forked_background_review is False
        assert legacy_false.route_assignment is None
        assert legacy_false.route_assignment_key is None

        callback = lambda **kwargs: None
        keyword_spec = DelegatedRuntimeSpec(
            "compat_probe_keyword", _dummy_turn,
            route_assignment=callback, route_assignment_key="compat_key",
        )
        assert keyword_spec.supports_forked_background_review is False
        assert keyword_spec.route_assignment is callback
        assert keyword_spec.route_assignment_key == "compat_key"

    def test_trailing_optional_field_defaults_and_validation(self, register_mode):
        spec_fields = fields(DelegatedRuntimeSpec)
        assert spec_fields[-1].name == "supports_forked_background_review"
        assert spec_fields[-1].default is False

        codex = get_delegated_runtime("codex_app_server")
        assert codex is not None
        assert codex.supports_forked_background_review is False
        assert codex.background_review_fallback_mode == "codex_responses"

        with pytest.raises(TypeError, match="supports_forked_background_review"):
            DelegatedRuntimeSpec(
                api_mode="bad_flag",
                run_turn=_dummy_turn,
                supports_forked_background_review="yes",  # type: ignore[arg-type]
            )

        spec_a = register_mode(
            DelegatedRuntimeSpec(
                api_mode="agy_reload_test",
                run_turn=_dummy_turn,
                background_review_fallback_mode=None,
                supports_forked_background_review=True,
            )
        )
        # Re-registering with matching bool is a no-op.
        spec_b = DelegatedRuntimeSpec(
            api_mode="agy_reload_test",
            run_turn=lambda agent, **kw: _dummy_turn(agent, **kw),
            background_review_fallback_mode=None,
            supports_forked_background_review=True,
        )
        assert register_delegated_runtime(spec_b) is spec_a

        # Differing bool conflicts.
        with pytest.raises(ValueError, match="already registered"):
            register_delegated_runtime(
                DelegatedRuntimeSpec(
                    api_mode="agy_reload_test",
                    run_turn=_dummy_turn,
                    background_review_fallback_mode=None,
                    supports_forked_background_review=False,
                )
            )


class TestOptInAndSkipLatch:
    def test_opt_in_does_not_broaden_parent_can_emit_or_side_questions(self, register_mode):
        from agent.side_question_request import _agent_provider_refusal

        register_mode(
            DelegatedRuntimeSpec(
                api_mode="agy_opted_in",
                run_turn=_dummy_turn,
                background_review_fallback_mode=None,
                supports_forked_background_review=True,
            )
        )
        register_mode(
            DelegatedRuntimeSpec(
                api_mode="agy_opted_out",
                run_turn=_dummy_turn,
                background_review_fallback_mode=None,
                supports_forked_background_review=False,
            )
        )
        opted_in = _make_parent(api_mode="agy_opted_in")
        opted_out = _make_parent(api_mode="agy_opted_out")

        assert br._parent_can_emit_tool_calls(opted_in) is False
        assert _agent_provider_refusal(opted_in) == "agent_provider"
        assert br._parent_supports_forked_background_review(opted_in) is True
        assert br._parent_supports_forked_background_review(opted_out) is False

    def test_unopted_skip_releases_review_slot_for_retry(self, register_mode):
        register_mode(
            DelegatedRuntimeSpec(
                api_mode="agy_skip_latch",
                run_turn=_dummy_turn,
                background_review_fallback_mode=None,
                supports_forked_background_review=False,
            )
        )
        parent = _make_parent(api_mode="agy_skip_latch")
        run1 = br.prepare_background_review_run(parent)
        assert run1 is not None

        _run_review_in_isolated_context(parent, [], "review", task_cfg={}, review_run=run1)

        assert run1.request_done.is_set()
        assert parent._background_review_run is None
        run2 = br.prepare_background_review_run(parent)
        assert run2 is not None
        br.finish_background_review_run(parent, run2)


class TestNativeReviewMarkersAndPermissions:
    def test_sets_markers_ignores_narrow_mcp_schema_and_clears_parent_ref(
        self, register_mode, isolated_home
    ):
        register_mode(
            DelegatedRuntimeSpec(
                api_mode="agy_review_test",
                run_turn=_dummy_turn,
                background_review_fallback_mode=None,
                supports_forked_background_review=True,
            )
        )
        parent = _make_parent(api_mode="agy_review_test", memory_enabled=True)
        run = br.prepare_background_review_run(parent)
        forks: list[_FakeFork] = []

        with _patch_fake_fork(forks):
            _run_review_in_isolated_context(
                parent,
                [{"role": "user", "content": "hi"}],
                "review both",
                task_cfg={},
                review_run=run,
                review_memory=True,
                explicit=True,
                review_skills=True,
            )

        assert len(forks) == 1
        fork = forks[0]
        assert fork.run_called is True
        obs = fork.observed
        assert obs["review_parent"] is parent
        assert isinstance(obs["review_tools"], frozenset)
        assert {"skills_list", "skill_view", "skill_manage", "memory", "read_file", "search_files"} <= obs["review_tools"]
        for forbidden in ("terminal", "write_file", "patch", "delegate_task", "web_search"):
            assert forbidden not in obs["review_tools"]
        assert obs["session_id"] == parent.session_id
        assert obs["persist_disabled"] is True
        assert obs["memory_write_origin"] == "background_review"
        assert obs["review_attended"] is True
        assert obs["skip_background_review"] is True
        assert "fallback_model" not in fork.init_kwargs
        assert "fallback_providers" not in fork.init_kwargs
        assert obs["model"] == parent.model
        assert obs["provider"] == parent.provider
        assert obs["api_mode"] == parent.api_mode

        # Parent reference must not remain retained after completion.
        assert fork._delegated_review_parent is None
        assert fork._delegated_review_tools == frozenset()
        assert fork.released is True
        assert run.request_done.is_set()
        assert run.examined is True

    def test_clears_parent_ref_when_review_raises(self, register_mode, isolated_home):
        register_mode(
            DelegatedRuntimeSpec(
                api_mode="agy_review_test",
                run_turn=_dummy_turn,
                background_review_fallback_mode=None,
                supports_forked_background_review=True,
            )
        )
        parent = _make_parent(api_mode="agy_review_test", memory_enabled=True)
        run = br.prepare_background_review_run(parent)
        forks: list[_FakeFork] = []

        def _boom(_fork):
            raise RuntimeError("boom")

        with _patch_fake_fork(forks, run_fn=_boom):
            _run_review_in_isolated_context(
                parent,
                [],
                "review skills",
                task_cfg={},
                review_run=run,
                review_memory=False,
                review_skills=True,
            )

        assert len(forks) == 1
        fork = forks[0]
        assert fork.observed["review_parent"] is parent
        assert fork._delegated_review_parent is None
        assert fork._delegated_review_tools == frozenset()
        assert fork.released is True
        assert run.request_done.is_set()
        assert run.examined is False

    @pytest.mark.parametrize(
        ("enabled_toolsets", "disabled_toolsets", "review_memory", "expected_present", "expected_absent"),
        [
            (None, ["memory"], True, {"skills_list", "skill_view", "skill_manage", "read_file", "search_files"}, {"memory"}),
            (None, ["file"], False, {"skills_list", "skill_view", "skill_manage"}, {"read_file", "search_files"}),
            (None, ["skills"], True, {"memory", "read_file", "search_files"}, {"skills_list", "skill_view", "skill_manage"}),
            (["skills"], None, True, {"skills_list", "skill_view", "skill_manage"}, {"memory", "read_file", "search_files"}),
        ],
    )
    def test_intersects_effective_tool_permissions_and_disabled_settings(
        self,
        register_mode,
        isolated_home,
        enabled_toolsets,
        disabled_toolsets,
        review_memory,
        expected_present,
        expected_absent,
    ):
        register_mode(
            DelegatedRuntimeSpec(
                api_mode="agy_review_test",
                run_turn=_dummy_turn,
                background_review_fallback_mode=None,
                supports_forked_background_review=True,
            )
        )
        parent = _make_parent(
            api_mode="agy_review_test",
            enabled_toolsets=enabled_toolsets,
            disabled_toolsets=disabled_toolsets,
            memory_enabled=True,
        )
        run = br.prepare_background_review_run(parent)
        forks: list[_FakeFork] = []

        with _patch_fake_fork(forks):
            _run_review_in_isolated_context(
                parent,
                [],
                "review",
                task_cfg={},
                review_run=run,
                review_memory=review_memory,
                review_skills=True,
            )

        assert len(forks) == 1
        tools = forks[0].observed["review_tools"]
        assert expected_present <= tools
        assert expected_absent.isdisjoint(tools)

    def test_hosted_tool_refusal_and_disabled_memory_flag_are_respected(
        self, register_mode, isolated_home
    ):
        register_mode(
            DelegatedRuntimeSpec(
                api_mode="agy_review_test",
                run_turn=_dummy_turn,
                background_review_fallback_mode=None,
                supports_forked_background_review=True,
            )
        )
        parent = _make_parent(
            api_mode="agy_review_test",
            memory_enabled=False,
            user_profile_enabled=False,
        )
        run = br.prepare_background_review_run(parent)
        forks: list[_FakeFork] = []

        with _patch_fake_fork(forks), patch(
            "tools.context.hosted_tool_refusal",
            side_effect=lambda name: "refused" if name == "skill_manage" else None,
        ):
            filtered = br._effective_delegated_review_tools(
                parent,
                parent,
                {"memory", "skill_manage", "skill_view", "skills_list", "read_file", "search_files"},
            )
            assert "memory" not in filtered
            assert "skill_manage" not in filtered
            assert "skill_view" in filtered
            _run_review_in_isolated_context(
                parent,
                [],
                "review",
                task_cfg={"extra_tools": ["memory"]},
                review_run=run,
                review_memory=True,
                review_skills=True,
            )

        # With both memory disabled and skill_manage refused, Note 1 skips cold dispatch.
        assert forks[0].run_called is False
        assert forks[0].released is True
        assert run.request_done.is_set()
        assert run.examined is False

    def test_all_review_tools_disabled_skips_dispatch_cleanly(self, register_mode, isolated_home):
        register_mode(
            DelegatedRuntimeSpec(
                api_mode="agy_review_test",
                run_turn=_dummy_turn,
                background_review_fallback_mode=None,
                supports_forked_background_review=True,
            )
        )
        parent = _make_parent(
            api_mode="agy_review_test",
            disabled_toolsets=["skills", "file", "memory"],
            memory_enabled=True,
        )
        run = br.prepare_background_review_run(parent)
        forks: list[_FakeFork] = []

        with _patch_fake_fork(forks):
            _run_review_in_isolated_context(
                parent,
                [],
                "review",
                task_cfg={},
                review_run=run,
                review_memory=True,
                review_skills=True,
            )

        assert len(forks) == 1
        assert forks[0].run_called is False
        assert forks[0].released is True
        assert getattr(forks[0], "_delegated_review_parent", None) is None
        assert run.request_done.is_set()
        assert run.examined is False

    def test_hook_veto_skips_skill_only_without_markers_or_dispatch(
        self, register_mode, isolated_home
    ):
        register_mode(
            DelegatedRuntimeSpec(
                api_mode="agy_review_test",
                run_turn=_dummy_turn,
                background_review_fallback_mode=None,
                supports_forked_background_review=True,
            )
        )
        parent = _make_parent(api_mode="agy_review_test", memory_enabled=False)
        run = br.prepare_background_review_run(parent)
        forks: list[_FakeFork] = []

        with _patch_fake_fork(forks), patch.object(
            br, "_plugin_skips_skill_review", return_value=True
        ):
            _run_review_in_isolated_context(
                parent,
                [],
                "review skills",
                task_cfg={},
                review_run=run,
                review_memory=False,
                review_skills=True,
            )

        assert len(forks) == 1
        assert forks[0].run_called is False
        assert not hasattr(forks[0], "_delegated_review_parent")
        assert not hasattr(forks[0], "_delegated_review_tools")
        assert forks[0].released is True
        assert run.request_done.is_set()

    def test_hook_veto_narrows_combined_review_before_markers(
        self, register_mode, isolated_home
    ):
        register_mode(
            DelegatedRuntimeSpec(
                api_mode="agy_review_test",
                run_turn=_dummy_turn,
                background_review_fallback_mode=None,
                supports_forked_background_review=True,
            )
        )
        parent = _make_parent(api_mode="agy_review_test", memory_enabled=True)
        run = br.prepare_background_review_run(parent)
        forks: list[_FakeFork] = []

        with _patch_fake_fork(forks), patch.object(
            br, "_plugin_skips_skill_review", return_value=True
        ):
            _run_review_in_isolated_context(
                parent,
                [],
                "review both",
                task_cfg={},
                review_run=run,
                review_memory=True,
                review_skills=True,
            )

        assert len(forks) == 1
        assert forks[0].run_called is True
        tools = forks[0].observed["review_tools"]
        assert "memory" in tools
        assert "skill_manage" not in tools


class TestFailClosedRoutingAndIsolation:
    def test_routed_non_native_review_does_not_receive_markers(self, register_mode, isolated_home):
        register_mode(
            DelegatedRuntimeSpec(
                api_mode="agy_review_test",
                run_turn=_dummy_turn,
                background_review_fallback_mode=None,
                supports_forked_background_review=True,
            )
        )
        parent = _make_parent(api_mode="agy_review_test")
        run = br.prepare_background_review_run(parent)
        forks: list[_FakeFork] = []

        with _patch_fake_fork(forks), patch(
            "hermes_cli.runtime_provider.resolve_runtime_provider",
            return_value={
                "provider": "openai",
                "model": "other-model",
                "api_mode": "chat_completions",
                "api_key": "k",
                "base_url": "https://example.test/v1",
            },
        ):
            _run_review_in_isolated_context(
                parent,
                [],
                "review",
                task_cfg={"provider": "openai", "model": "other-model"},
                review_run=run,
                review_memory=True,
                review_skills=True,
            )

        assert len(forks) == 1
        assert forks[0].run_called is True
        assert forks[0].observed["has_review_parent"] is False
        assert forks[0].observed["has_review_tools"] is False

    def test_routed_onto_native_delegated_runtime_fails_closed(self, register_mode, isolated_home):
        register_mode(
            DelegatedRuntimeSpec(
                api_mode="agy_review_test",
                run_turn=_dummy_turn,
                background_review_fallback_mode=None,
                supports_forked_background_review=True,
            )
        )
        parent = _make_parent(api_mode="agy_review_test", model="model-a")
        run = br.prepare_background_review_run(parent)
        forks: list[_FakeFork] = []

        with _patch_fake_fork(forks), patch(
            "hermes_cli.runtime_provider.resolve_runtime_provider",
            return_value={
                "provider": "hermes-agy",
                "model": "model-b",
                "api_mode": "agy_review_test",
                "api_key": "",
                "base_url": "",
            },
        ):
            _run_review_in_isolated_context(
                parent,
                [],
                "review",
                task_cfg={"provider": "hermes-agy", "model": "model-b"},
                review_run=run,
                review_memory=True,
                review_skills=True,
            )

        assert len(forks) == 1
        assert forks[0].run_called is False
        assert not hasattr(forks[0], "_delegated_review_parent")
        assert forks[0].released is True
        assert run.request_done.is_set()
        assert run.examined is False

    def test_mismatched_parent_and_fork_native_mode_fails_closed(self, register_mode, isolated_home):
        register_mode(
            DelegatedRuntimeSpec(
                api_mode="agy_review_test",
                run_turn=_dummy_turn,
                background_review_fallback_mode=None,
                supports_forked_background_review=True,
            )
        )
        parent = _make_parent(api_mode="chat_completions", provider="openai")
        run = br.prepare_background_review_run(parent)
        forks: list[_FakeFork] = []

        def _build_mismatched(_agent, task_cfg=None, *, max_iterations, write_origin="background_review"):
            fork = _FakeFork({"provider": "hermes-agy", "model": "m", "api_mode": "agy_review_test"})
            fork._memory_write_origin = write_origin
            fork._persist_disabled = True
            fork.session_id = _agent.session_id
            fork._memory_enabled = True
            fork._user_profile_enabled = False
            forks.append(fork)
            return fork, {"routed": False}, False

        with patch.object(br, "build_cache_parity_fork", side_effect=_build_mismatched):
            _run_review_in_isolated_context(parent, [], "review", task_cfg={}, review_run=run)

        assert len(forks) == 1
        assert forks[0].run_called is False
        assert forks[0].released is True
        assert run.request_done.is_set()
        assert run.examined is False

    def test_side_question_fork_never_gets_review_markers_and_skips_recursion(self, isolated_home):
        parent = _make_parent(api_mode="chat_completions", provider="openai")
        captured = {}

        def _capture_init(self, *args, **kwargs):
            captured.update(kwargs)
            self.context_compressor = SimpleNamespace(
                context_length=100_000,
                bind_session_state=lambda **_kw: None,
            )

        import run_agent

        with patch.object(run_agent.AIAgent, "__init__", _capture_init):
            fork, _rt, _routed = br.build_cache_parity_fork(
                parent, {}, max_iterations=1, write_origin="side_question"
            )

        assert captured.get("skip_background_review") is True
        assert not hasattr(fork, "_delegated_review_parent")
        assert not hasattr(fork, "_delegated_review_tools")


class TestDelegatedSummariesAndExamined:
    def test_summarizes_delegated_result_messages_when_session_messages_empty(
        self, register_mode, isolated_home
    ):
        register_mode(
            DelegatedRuntimeSpec(
                api_mode="agy_review_test",
                run_turn=_dummy_turn,
                background_review_fallback_mode=None,
                supports_forked_background_review=True,
            )
        )
        summaries: list[str] = []
        parent = _make_parent(api_mode="agy_review_test", memory_enabled=True)
        parent.background_review_callback = summaries.append
        run = br.prepare_background_review_run(parent)
        forks: list[_FakeFork] = []

        def _delegated_run(fork):
            fork._session_messages = []
            return {
                "completed": True,
                "messages": [
                    {
                        "role": "assistant",
                        "content": "",
                        "tool_calls": [
                            {
                                "id": "tc-mem-1",
                                "type": "function",
                                "function": {
                                    "name": "memory",
                                    "arguments": json.dumps(
                                        {"action": "add", "target": "memory", "content": "Fact"}
                                    ),
                                },
                            }
                        ],
                    },
                    {
                        "role": "tool",
                        "tool_call_id": "tc-mem-1",
                        "content": json.dumps(
                            {"success": True, "target": "memory", "message": "Entry added"}
                        ),
                    },
                ],
            }

        with _patch_fake_fork(forks, run_fn=_delegated_run):
            _run_review_in_isolated_context(
                parent,
                [],
                "review memory",
                task_cfg={},
                review_run=run,
                review_memory=True,
                review_skills=False,
            )

        assert run.examined is True
        assert summaries
        assert "Memory updated" in summaries[0]

    @pytest.mark.parametrize(
        "result",
        [
            None,
            {"completed": False, "error": "fork failed", "messages": []},
            {"completed": True, "error": "partial error", "messages": []},
            {"completed": True, "failed": True, "messages": []},
            {"completed": True, "interrupted": True, "messages": []},
            {"completed": True, "partial": True, "messages": []},
        ],
    )
    def test_failed_or_missing_result_is_never_marked_examined(
        self, register_mode, isolated_home, result
    ):
        register_mode(
            DelegatedRuntimeSpec(
                api_mode="agy_review_test",
                run_turn=_dummy_turn,
                background_review_fallback_mode=None,
                supports_forked_background_review=True,
            )
        )
        parent = _make_parent(api_mode="agy_review_test", memory_enabled=True)
        run = br.prepare_background_review_run(parent)
        forks: list[_FakeFork] = []

        with _patch_fake_fork(forks, run_fn=lambda _f: result):
            _run_review_in_isolated_context(
                parent, [], "review", task_cfg={}, review_run=run, review_memory=True
            )

        assert run.examined is False
        assert run.request_done.is_set()

    def test_begin_request_false_no_result_path_does_not_raise(self, register_mode, isolated_home):
        register_mode(
            DelegatedRuntimeSpec(
                api_mode="agy_review_test",
                run_turn=_dummy_turn,
                background_review_fallback_mode=None,
                supports_forked_background_review=True,
            )
        )
        parent = _make_parent(api_mode="agy_review_test", memory_enabled=True)
        run = br.prepare_background_review_run(parent)
        forks: list[_FakeFork] = []

        with _patch_fake_fork(forks), patch.object(run, "begin_request", return_value=False):
            _run_review_in_isolated_context(
                parent, [], "review", task_cfg={}, review_run=run, review_memory=True
            )

        assert len(forks) == 1
        assert forks[0].run_called is False
        assert forks[0]._delegated_review_parent is None
        assert forks[0]._delegated_review_tools == frozenset()
        assert run.examined is False
        assert run.request_done.is_set()

    def test_retry_after_failed_delegated_review_succeeds(self, register_mode, isolated_home):
        register_mode(
            DelegatedRuntimeSpec(
                api_mode="agy_review_test",
                run_turn=_dummy_turn,
                background_review_fallback_mode=None,
                supports_forked_background_review=True,
            )
        )
        parent = _make_parent(api_mode="agy_review_test", memory_enabled=True)
        run1 = br.prepare_background_review_run(parent)
        forks: list[_FakeFork] = []

        with _patch_fake_fork(forks, run_fn=lambda _f: {"completed": False, "error": "boom"}):
            _run_review_in_isolated_context(
                parent, [], "review", task_cfg={}, review_run=run1, review_memory=True
            )

        assert run1.examined is False
        assert run1.request_done.is_set()
        assert parent._background_review_run is None

        run2 = br.prepare_background_review_run(parent)
        assert run2 is not None
        with _patch_fake_fork(forks, run_fn=lambda _f: {"completed": True, "messages": []}):
            _run_review_in_isolated_context(
                parent, [], "review", task_cfg={}, review_run=run2, review_memory=True
            )

        assert run2.examined is True
        assert run2.request_done.is_set()
        assert parent._background_review_run is None


class TestRealAgentR1Regressions:
    """Real-AIAgent (no build_cache_parity_fork mock) regressions for R1 B1-B3 and notes."""

    def _make_real_parent(
        self,
        isolated_home,
        *,
        api_mode: str = "agy_real_r1",
        provider: str = "hermes-agy",
        model: str = "gemini-4-neon-high",
        cwd: str | None = None,
        disabled_toolsets=None,
        enabled_toolsets=None,
        side_agent: bool = False,
        launch_artifact: bool = False,
    ):
        import run_agent

        kwargs = dict(
            model=model,
            provider=provider,
            api_mode=api_mode,
            platform="cli",
            session_id="real-parent-r1",
            quiet_mode=True,
            skip_memory=False,
            skip_background_review=True,
            enabled_toolsets=enabled_toolsets,
            disabled_toolsets=disabled_toolsets,
            side_agent=side_agent,
        )
        if cwd is not None:
            kwargs["cwd"] = cwd
        parent = run_agent.AIAgent(**kwargs)
        parent._context_cwd_is_launch_artifact = launch_artifact
        parent._memory_enabled = True
        parent._user_profile_enabled = True
        return parent

    def test_b1_fresh_result_messages_summarizes_past_stale_session_messages_without_duplicates(
        self, register_mode, isolated_home, tmp_path
    ):
        prior_tool_msg = {
            "role": "tool",
            "tool_call_id": "tc-prior-1",
            "content": json.dumps({"success": True, "target": "memory", "message": "Entry added"}),
        }
        prior_history = [
            {"role": "user", "content": "remember old"},
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "tc-prior-1",
                        "type": "function",
                        "function": {
                            "name": "memory",
                            "arguments": json.dumps({"action": "add", "target": "memory", "content": "Old"}),
                        },
                    }
                ],
            },
            prior_tool_msg,
            {"role": "assistant", "content": "done"},
        ]

        def _fresh_return_turn(_agent, *, messages, **_kw):
            # Intentionally do NOT mutate ``messages`` in place (mirrors codex_runtime / R1 Probe 1).
            new_messages = list(messages) + [
                {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {
                            "id": "tc-new-1",
                            "type": "function",
                            "function": {
                                "name": "memory",
                                "arguments": json.dumps({"action": "add", "target": "memory", "content": "New fact"}),
                            },
                        }
                    ],
                },
                {
                    "role": "tool",
                    "tool_call_id": "tc-new-1",
                    "content": json.dumps({"success": True, "target": "memory", "message": "Entry added"}),
                },
            ]
            return {"completed": True, "api_calls": 1, "messages": new_messages, "final_response": "Saved."}

        register_mode(
            DelegatedRuntimeSpec(
                api_mode="agy_real_b1_fresh",
                run_turn=_fresh_return_turn,
                background_review_fallback_mode=None,
                supports_forked_background_review=True,
            )
        )
        summaries: list[str] = []
        parent = self._make_real_parent(
            isolated_home, api_mode="agy_real_b1_fresh", cwd=str(tmp_path)
        )
        parent.background_review_callback = summaries.append
        try:
            run = br.prepare_background_review_run(parent)
            _run_review_in_isolated_context(
                parent,
                prior_history,
                "review memory",
                task_cfg={},
                review_run=run,
                review_memory=True,
                review_skills=False,
            )
            assert run.examined is True
            assert len(summaries) == 1
            assert "Memory updated" in summaries[0]
            # Confirm inherited prior tool result was not duplicated.
            assert summaries[0].count("Memory updated") == 1
        finally:
            parent.close()

    def test_b1_inplace_mutating_runtime_still_summarizes_cleanly(
        self, register_mode, isolated_home, tmp_path
    ):
        def _inplace_turn(_agent, *, messages, **_kw):
            messages.extend(
                [
                    {
                        "role": "assistant",
                        "content": "",
                        "tool_calls": [
                            {
                                "id": "tc-ip-1",
                                "type": "function",
                                "function": {
                                    "name": "skill_manage",
                                    "arguments": json.dumps(
                                        {"operations": [{"action": "patch", "name": "demo"}]}
                                    ),
                                },
                            }
                        ],
                    },
                    {
                        "role": "tool",
                        "tool_call_id": "tc-ip-1",
                        "content": json.dumps(
                            {
                                "success": True,
                                "operations_applied": 1,
                                "results": [{"name": "demo", "action": "patch", "file_path": None, "success": True}],
                            }
                        ),
                    },
                ]
            )
            return {"completed": True, "api_calls": 1, "messages": messages, "final_response": "Patched."}

        register_mode(
            DelegatedRuntimeSpec(
                api_mode="agy_real_b1_inplace",
                run_turn=_inplace_turn,
                background_review_fallback_mode=None,
                supports_forked_background_review=True,
            )
        )
        summaries: list[str] = []
        parent = self._make_real_parent(
            isolated_home, api_mode="agy_real_b1_inplace", cwd=str(tmp_path)
        )
        parent.background_review_callback = summaries.append
        try:
            run = br.prepare_background_review_run(parent)
            _run_review_in_isolated_context(
                parent, [], "review skills", task_cfg={}, review_run=run, review_memory=False, review_skills=True
            )
            assert run.examined is True
            assert summaries and "demo" in summaries[0]
        finally:
            parent.close()

    @pytest.mark.parametrize("exit_mode", ["normal", "raise", "cancel", "close_raises"])
    def test_b2_close_session_runs_once_with_markers_intact_then_clears_markers(
        self, register_mode, isolated_home, tmp_path, exit_mode
    ):
        close_observations: list[dict] = []
        fork_refs: list = []

        def _turn(agent, *, messages, **_kw):
            fork_refs.append(agent)
            if exit_mode == "raise":
                raise RuntimeError("turn exploded")
            if exit_mode == "cancel":
                return {"completed": False, "interrupted": True, "api_calls": 1, "messages": list(messages)}
            return {"completed": True, "api_calls": 1, "messages": list(messages), "final_response": "ok"}

        def _close(agent):
            if agent in fork_refs or getattr(agent, "_memory_write_origin", None) == "background_review":
                close_observations.append(
                    {
                        "parent": getattr(agent, "_delegated_review_parent", None),
                        "tools": getattr(agent, "_delegated_review_tools", None),
                        "origin": getattr(agent, "_memory_write_origin", None),
                        "persist_disabled": getattr(agent, "_persist_disabled", None),
                    }
                )
                if exit_mode == "close_raises":
                    raise RuntimeError("close boom")

        register_mode(
            DelegatedRuntimeSpec(
                api_mode="agy_real_b2",
                run_turn=_turn,
                close_session=_close,
                background_review_fallback_mode=None,
                supports_forked_background_review=True,
            )
        )
        parent = self._make_real_parent(isolated_home, api_mode="agy_real_b2", cwd=str(tmp_path))
        try:
            run = br.prepare_background_review_run(parent)
            _run_review_in_isolated_context(
                parent, [], "review", task_cfg={}, review_run=run, review_memory=True, review_skills=True
            )
            assert len(fork_refs) == 1
            fork = fork_refs[0]
            assert len(close_observations) == 1
            obs = close_observations[0]
            assert obs["parent"] is parent
            assert isinstance(obs["tools"], frozenset) and len(obs["tools"]) > 0
            assert obs["origin"] == "background_review"
            assert obs["persist_disabled"] is True
            # Markers must ALWAYS be cleared after close_session completes (or raises).
            assert fork._delegated_review_parent is None
            assert fork._delegated_review_tools == frozenset()
            assert run.request_done.is_set()
        finally:
            parent.close()

    def test_b3_side_agent_drops_and_hosted_scope_are_enforced(
        self, register_mode, isolated_home, tmp_path
    ):
        dispatched: list = []
        register_mode(
            DelegatedRuntimeSpec(
                api_mode="agy_real_b3",
                run_turn=lambda agent, **kw: dispatched.append(agent) or {"completed": True, "api_calls": 1, "messages": []},
                background_review_fallback_mode=None,
                supports_forked_background_review=True,
            )
        )
        side_parent = self._make_real_parent(
            isolated_home,
            api_mode="agy_real_b3",
            cwd=str(tmp_path),
            side_agent=True,
        )
        try:
            assert "manage_connections" not in side_parent.valid_tool_names
            permitted = br._effective_delegated_review_tools(
                side_parent,
                side_parent,
                {"memory", "skill_view", "read_file", "manage_connections"},
            )
            assert "manage_connections" not in permitted
            assert "memory" in permitted

            from agent.runtime_scope import bind_state
            from terminal_backends.conformance import hosted_scope_for

            with bind_state(hosted_scope_for("agent-1")):
                assert (
                    br._effective_delegated_review_tools(
                        side_parent, side_parent, {"memory", "skill_view", "read_file", "search_files"}
                    )
                    == frozenset()
                )
                run = br.prepare_background_review_run(side_parent)
                _run_review_in_isolated_context(
                    side_parent, [], "review", task_cfg={}, review_run=run, review_memory=True, review_skills=True
                )
                assert dispatched == []
                assert run.request_done.is_set()
                assert run.examined is False
        finally:
            side_parent.close()

    def test_note1_read_only_tools_alone_do_not_dispatch_cold_review_fork(
        self, register_mode, isolated_home, tmp_path
    ):
        dispatched: list = []
        close_calls: list = []
        register_mode(
            DelegatedRuntimeSpec(
                api_mode="agy_real_n1",
                run_turn=lambda agent, **kw: dispatched.append(agent) or {"completed": True, "api_calls": 1, "messages": []},
                close_session=lambda agent: close_calls.append(getattr(agent, "_memory_write_origin", None)),
                background_review_fallback_mode=None,
                supports_forked_background_review=True,
            )
        )
        parent = self._make_real_parent(
            isolated_home, api_mode="agy_real_n1", cwd=str(tmp_path), disabled_toolsets=["skills"]
        )
        try:
            run = br.prepare_background_review_run(parent)
            _run_review_in_isolated_context(
                parent, [], "review skills", task_cfg={}, review_run=run, review_memory=False, review_skills=True
            )
            assert dispatched == []
            assert "background_review" in close_calls
            assert run.request_done.is_set()
            assert run.examined is False
        finally:
            parent.close()

    def test_note2_unrouted_fork_forwards_parent_workspace_unless_launch_artifact(
        self, register_mode, isolated_home, tmp_path
    ):
        observed_cwds: list[tuple[bool, object, object]] = []

        def _turn(agent, **_kw):
            lease = getattr(agent, "_delegated_mcp_lease", None)
            observed_cwds.append(
                (
                    bool(getattr(agent, "_context_cwd_is_launch_artifact", False)),
                    getattr(agent, "session_cwd", None),
                    getattr(lease, "cwd", None),
                )
            )
            return {"completed": True, "api_calls": 1, "messages": []}

        register_mode(
            DelegatedRuntimeSpec(
                api_mode="agy_real_n2",
                run_turn=_turn,
                background_review_fallback_mode=None,
                supports_forked_background_review=True,
            )
        )
        workspace = tmp_path / "real-ws"
        workspace.mkdir()
        p_real = self._make_real_parent(
            isolated_home, api_mode="agy_real_n2", cwd=str(workspace), launch_artifact=False
        )
        p_launch = self._make_real_parent(
            isolated_home, api_mode="agy_real_n2", cwd=str(workspace), launch_artifact=True
        )
        try:
            r1 = br.prepare_background_review_run(p_real)
            _run_review_in_isolated_context(p_real, [], "review", task_cfg={}, review_run=r1, review_memory=True)
            r2 = br.prepare_background_review_run(p_launch)
            _run_review_in_isolated_context(p_launch, [], "review", task_cfg={}, review_run=r2, review_memory=True)
            assert observed_cwds[0] == (False, str(workspace), str(workspace))
            assert observed_cwds[1][0] is True
            assert observed_cwds[1][1] != str(workspace)
        finally:
            p_real.close()
            p_launch.close()

    @pytest.mark.parametrize(
        "result",
        [
            {"completed": True, "api_calls": 0, "messages": []},
            {"completed": True, "api_calls": False, "messages": []},
            {"completed": True, "aborted": True, "api_calls": 1, "messages": []},
        ],
    )
    def test_note3_zero_call_or_aborted_fork_is_not_examined(self, register_mode, isolated_home, result):
        register_mode(
            DelegatedRuntimeSpec(
                api_mode="agy_review_test",
                run_turn=_dummy_turn,
                background_review_fallback_mode=None,
                supports_forked_background_review=True,
            )
        )
        parent = _make_parent(api_mode="agy_review_test", memory_enabled=True)
        run = br.prepare_background_review_run(parent)
        forks: list[_FakeFork] = []
        with _patch_fake_fork(forks, run_fn=lambda _f: result):
            _run_review_in_isolated_context(parent, [], "review", task_cfg={}, review_run=run, review_memory=True)
        assert run.examined is False
        assert run.request_done.is_set()

    def test_note5_routed_onto_unopted_no_fallback_delegated_runtime_fails_closed(
        self, register_mode, isolated_home
    ):
        register_mode(
            DelegatedRuntimeSpec(
                api_mode="unopted_no_fb",
                run_turn=_dummy_turn,
                background_review_fallback_mode=None,
                supports_forked_background_review=False,
            )
        )
        parent = _make_parent(api_mode="chat_completions", provider="openai", model="m-a")
        run = br.prepare_background_review_run(parent)
        forks: list[_FakeFork] = []
        with _patch_fake_fork(forks), patch(
            "hermes_cli.runtime_provider.resolve_runtime_provider",
            return_value={
                "provider": "other-delegated",
                "model": "m-b",
                "api_mode": "unopted_no_fb",
                "api_key": "",
                "base_url": "",
            },
        ):
            _run_review_in_isolated_context(
                parent,
                [],
                "review",
                task_cfg={"provider": "other-delegated", "model": "m-b"},
                review_run=run,
                review_memory=True,
                review_skills=True,
            )
        assert len(forks) == 1
        assert forks[0].run_called is False
        assert forks[0].released is True
        assert run.examined is False
        assert run.request_done.is_set()

    def test_note6_extra_tools_cannot_revive_memory_on_skill_only_review(
        self, register_mode, isolated_home
    ):
        register_mode(
            DelegatedRuntimeSpec(
                api_mode="agy_review_test",
                run_turn=_dummy_turn,
                background_review_fallback_mode=None,
                supports_forked_background_review=True,
            )
        )
        parent = _make_parent(api_mode="agy_review_test", memory_enabled=True)
        run = br.prepare_background_review_run(parent)
        forks: list[_FakeFork] = []
        with _patch_fake_fork(forks):
            _run_review_in_isolated_context(
                parent,
                [],
                "review skills",
                task_cfg={"extra_tools": ["memory"]},
                review_run=run,
                review_memory=False,
                review_skills=True,
            )
        assert "memory" not in forks[0].observed["review_tools"]
        assert "skill_manage" in forks[0].observed["review_tools"]

    @pytest.mark.parametrize(
        ("api_calls", "expected_examined"),
        [
            (None, True),
            (1, True),
            (2, True),
            (0, False),
            (-1, False),
            (True, False),
            (False, False),
            (1.0, False),
            (1.5, False),
            ("1", False),
            (float("nan"), False),
            (float("inf"), False),
            (float("-inf"), False),
        ],
    )
    def test_n1_api_calls_requires_strict_positive_int(
        self, register_mode, isolated_home, api_calls, expected_examined
    ):
        register_mode(
            DelegatedRuntimeSpec(
                api_mode="agy_review_test",
                run_turn=_dummy_turn,
                background_review_fallback_mode=None,
                supports_forked_background_review=True,
            )
        )
        parent = _make_parent(api_mode="agy_review_test", memory_enabled=True)
        run = br.prepare_background_review_run(parent)
        forks: list[_FakeFork] = []
        result = {"completed": True, "messages": [], "api_calls": api_calls}
        with _patch_fake_fork(forks, run_fn=lambda _f: result):
            _run_review_in_isolated_context(
                parent, [], "review", task_cfg={}, review_run=run, review_memory=True
            )
        assert run.examined is expected_examined
        assert run.request_done.is_set()

    @pytest.mark.parametrize("extra_name", ["read_file", "terminal"])
    def test_n2_readonly_or_non_bridge_extra_alone_skips_cold_native_review(
        self, register_mode, isolated_home, tmp_path, extra_name
    ):
        dispatched: list = []
        close_calls: list = []
        register_mode(
            DelegatedRuntimeSpec(
                api_mode="agy_real_n2_extra",
                run_turn=lambda agent, **kw: dispatched.append(agent) or {"completed": True, "api_calls": 1, "messages": []},
                close_session=lambda agent: close_calls.append(getattr(agent, "_memory_write_origin", None)),
                background_review_fallback_mode=None,
                supports_forked_background_review=True,
            )
        )
        parent = self._make_real_parent(
            isolated_home,
            api_mode="agy_real_n2_extra",
            cwd=str(tmp_path),
            disabled_toolsets=["skills"],
        )
        try:
            run = br.prepare_background_review_run(parent)
            _run_review_in_isolated_context(
                parent,
                [],
                "review skills",
                task_cfg={"extra_tools": [extra_name]},
                review_run=run,
                review_memory=False,
                review_skills=True,
            )
            assert dispatched == []
            assert "background_review" in close_calls
            assert run.request_done.is_set()
            assert run.examined is False
        finally:
            parent.close()

    def test_n2_non_bridge_extra_dropped_from_native_grant_and_prompt(
        self, register_mode, isolated_home, tmp_path
    ):
        observed: list[dict] = []

        def _turn(agent, *, user_message, **_kw):
            observed.append(
                {
                    "tools": getattr(agent, "_delegated_review_tools", None),
                    "prompt": user_message,
                }
            )
            return {"completed": True, "api_calls": 1, "messages": []}

        register_mode(
            DelegatedRuntimeSpec(
                api_mode="agy_real_n2_drop",
                run_turn=_turn,
                background_review_fallback_mode=None,
                supports_forked_background_review=True,
            )
        )
        parent = self._make_real_parent(
            isolated_home, api_mode="agy_real_n2_drop", cwd=str(tmp_path)
        )
        try:
            run = br.prepare_background_review_run(parent)
            _run_review_in_isolated_context(
                parent,
                [],
                "review skills",
                task_cfg={"extra_tools": ["terminal"]},
                review_run=run,
                review_memory=False,
                review_skills=True,
            )
            assert len(observed) == 1
            assert "skill_manage" in observed[0]["tools"]
            assert "terminal" not in observed[0]["tools"]
            assert "terminal" not in observed[0]["prompt"]
            assert run.examined is True
        finally:
            parent.close()

    def test_direct_review_worker_does_not_leak_write_origin_or_review_attended(
        self, register_mode, isolated_home, tmp_path
    ):
        from tools import skill_provenance as sp

        inside_states: list[tuple[str, bool, bool, bool]] = []

        def _turn(_agent, **_kw):
            inside_states.append(
                (
                    sp.get_current_write_origin(),
                    sp.is_background_review(),
                    sp.is_unattended_review(),
                    sp._review_attended.get(),
                )
            )
            return {"completed": True, "api_calls": 1, "messages": []}

        register_mode(
            DelegatedRuntimeSpec(
                api_mode="agy_real_ctx_isolation",
                run_turn=_turn,
                background_review_fallback_mode=None,
                supports_forked_background_review=True,
            )
        )

        assert sp.get_current_write_origin() == "foreground"
        assert sp.is_background_review() is False
        assert sp.is_unattended_review() is False
        assert sp._review_attended.get() is False

        parent = self._make_real_parent(
            isolated_home, api_mode="agy_real_ctx_isolation", cwd=str(tmp_path)
        )
        try:
            run_unattended = br.prepare_background_review_run(parent)
            _run_review_in_isolated_context(
                parent,
                [],
                "review memory",
                task_cfg={},
                review_run=run_unattended,
                review_memory=True,
                review_skills=False,
                explicit=False,
            )
            assert run_unattended.examined is True
            assert sp.get_current_write_origin() == "foreground"
            assert sp.is_background_review() is False
            assert sp.is_unattended_review() is False
            assert sp._review_attended.get() is False

            run_attended = br.prepare_background_review_run(parent)
            _run_review_in_isolated_context(
                parent,
                [],
                "review memory",
                task_cfg={},
                review_run=run_attended,
                review_memory=True,
                review_skills=False,
                explicit=True,
            )
            assert run_attended.examined is True
            assert sp.get_current_write_origin() == "foreground"
            assert sp.is_background_review() is False
            assert sp.is_unattended_review() is False
            assert sp._review_attended.get() is False

            # Also verify a non-default caller review_attended value is not clobbered by an unattended worker.
            caller_tok = sp.set_review_attended(True)
            try:
                run_preserve = br.prepare_background_review_run(parent)
                _run_review_in_isolated_context(
                    parent,
                    [],
                    "review memory",
                    task_cfg={},
                    review_run=run_preserve,
                    review_memory=True,
                    review_skills=False,
                    explicit=False,
                )
                assert run_preserve.examined is True
                assert sp.get_current_write_origin() == "foreground"
                assert sp._review_attended.get() is True
            finally:
                sp.reset_review_attended(caller_tok)
        finally:
            parent.close()

        assert inside_states == [
            ("background_review", True, True, False),
            ("background_review", True, False, True),
            ("background_review", True, True, False),
        ]
