"""The review fork's memory access must follow the trigger that fired (#105921).

``spawn_background_review_thread`` already received ``review_memory`` /
``review_skills`` but used them only to pick the prompt — the tool whitelist
granted the whole ``memory`` toolset whenever the profile had memory enabled,
so a skill-nudge fork held ``remove``/``replace`` on MEMORY.md it was never
asked to use. These tests pin the scope-aware whitelist and the pass-through
from ``spawn_background_review_thread`` down to it.
"""

from __future__ import annotations

import os
import sys
import pytest
from types import SimpleNamespace
from unittest.mock import patch

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

import agent.background_review as bg


def _review_agent(memory_enabled=True, user_profile_enabled=False) -> SimpleNamespace:
    """The whitelist only reads the profile's memory flags off the fork."""
    return SimpleNamespace(_memory_enabled=memory_enabled, _user_profile_enabled=user_profile_enabled)


class TestReviewToolWhitelistScope:
    def test_skill_only_review_omits_memory_tool(self):
        whitelist, _extra = bg._review_tool_whitelist(_review_agent(), None, review_memory=False)
        assert "memory" not in whitelist
        assert "skill_manage" in whitelist  # the skill review keeps its own surface

    def test_memory_review_keeps_memory_tool(self):
        whitelist, _extra = bg._review_tool_whitelist(_review_agent(), None, review_memory=True)
        assert "memory" in whitelist

    def test_memory_disabled_profile_stays_memory_free(self):
        whitelist, _extra = bg._review_tool_whitelist(
            _review_agent(memory_enabled=False, user_profile_enabled=False), None, review_memory=True)
        assert "memory" not in whitelist

    def test_default_scope_is_memoryless_fail_closed(self):
        # Unknown trigger (default) must not grant memory: the incident fork was a
        # skill review that used memory nobody asked it to touch.
        whitelist, _extra = bg._review_tool_whitelist(_review_agent(), None)
        assert "memory" not in whitelist


class TestSpawnForwardsScope:
    def test_target_passes_review_memory_to_worker(self):
        captured = {}

        def fake_worker(agent, messages_snapshot, prompt, task_cfg=None, review_run=None,
                        review_memory=False, explicit=False, review_skills=True):
            captured["review_memory"] = review_memory
            captured["review_skills"] = review_skills

        agent = SimpleNamespace()
        with patch.object(bg, "_active_project_tier3_skills",
                          lambda: (SimpleNamespace(name="Demo", slug="demo"), [{"name": "skill-a"}])), \
                patch.object(bg, "_run_review_in_thread", fake_worker):
            target, _prompt = bg.spawn_background_review_thread(
                agent, [], review_memory=False, review_skills=True)
            target()
            assert captured["review_memory"] is False
            assert captured["review_skills"] is True

            target, _prompt = bg.spawn_background_review_thread(
                agent, [], review_memory=True, review_skills=False)
            target()
            assert captured["review_memory"] is True
            assert captured["review_skills"] is False


class TestExplicitRefineOrigin:
    """``/refine`` (explicit) must not inherit the unattended-review origin: the user asked
    for that review, so its fork keeps the full memory operation set and the delete gate
    does not apply (#105921 review follow-up)."""

    def test_target_passes_explicit_to_worker(self):
        captured = {}

        def fake_worker(agent, messages_snapshot, prompt, task_cfg=None, review_run=None,
                        review_memory=False, explicit=False, review_skills=True):
            captured["explicit"] = explicit
            captured["review_skills"] = review_skills

        with patch.object(bg, "_run_review_in_thread", fake_worker):
            target, _prompt = bg.spawn_background_review_thread(
                SimpleNamespace(), [], review_memory=True, explicit=True)
            target()
            assert captured["explicit"] is True

    @pytest.mark.parametrize("explicit", [True, False])
    def test_fork_keeps_background_review_origin_and_carries_attendedness(self, explicit):
        """Every curator/skill guard keys on the background_review origin, so an explicit /refine
        must NOT change the origin; attendedness rides on the fork as its own flag."""
        forks = []

        def fake_build(agent, task_cfg=None, *, max_iterations, write_origin="background_review"):
            fork = SimpleNamespace(
                _memory_enabled=True, _user_profile_enabled=False, _memory_write_origin=write_origin,
                run_conversation=lambda **kw: None, _session_messages=[])
            forks.append(fork)
            return fork, {}, False

        noop = lambda *a, **k: None
        with patch.object(bg, "build_cache_parity_fork", fake_build), \
                patch.object(bg, "_track_review_fork", noop), \
                patch.object(bg, "_snapshot_review_usage", lambda a: {}), \
                patch.object(bg, "_record_review_usage_to_parent", noop), \
                patch.object(bg, "finish_background_review_run", noop), \
                patch.object(bg, "_release_fork_clients", noop):
            bg._run_review_fork(SimpleNamespace(), [], "p", None, None, bg._ReviewForkState(), True, explicit)
        (fork,) = forks
        assert fork._memory_write_origin == "background_review"
        assert fork._review_attended is explicit


class TestConsolidationProposalSurfaces:
    """The fork's own review summary is never published back, so a consolidation the delete
    gate staged must surface through ``summarize_background_review_actions`` — otherwise the
    near-limit denial path drops both the requested update and the proposal, silently (#105921)."""

    def _store(self, tmp_path, monkeypatch):
        import json as _json
        from tools.memory_tool_store import MemoryStore

        monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
        monkeypatch.setattr("tools.memory_tool.get_memory_dir", lambda: tmp_path)
        store = MemoryStore(memory_char_limit=500, user_char_limit=300)
        store.load_from_disk()
        return store

    def test_staged_proposal_surfaces_in_summary(self, tmp_path, monkeypatch):
        import json

        from tools.memory_tool import memory_tool
        from tools.skill_provenance import set_current_write_origin, reset_current_write_origin

        store = self._store(tmp_path, monkeypatch)
        assert store.add("memory", "standing rule entry")["success"] is True

        token = set_current_write_origin("background_review")
        try:
            raw = memory_tool(
                action="remove", old_text="standing rule", store=store)
        finally:
            reset_current_write_origin(token)
        result = json.loads(raw)
        assert result["staged"] is True and result["proposal_staged"] is True

        review_messages = [
            {"role": "assistant", "tool_calls": [{"id": "c1", "function": {"name": "memory", "arguments": json.dumps(
                {"action": "remove", "old_text": "standing rule"})}}]},
            {"role": "tool", "tool_call_id": "c1", "content": raw},
        ]
        actions = bg.summarize_background_review_actions(review_messages, [])
        assert any("staged for your approval" in a for a in actions)

    def test_near_limit_denial_end_to_end(self, tmp_path, monkeypatch):
        """add rejected by the budget -> fork follows the 'consolidate now' hint with a
        remove+add batch -> the delete gate stages it -> the proposal surfaces; the store
        never changed and nothing was silently lost."""
        import json

        from tools.memory_tool import memory_tool
        from tools.skill_provenance import set_current_write_origin, reset_current_write_origin

        store = self._store(tmp_path, monkeypatch)
        assert store.add("memory", "seed entry one")["success"] is True
        # Near-limit: a further add is rejected and the store's hint says to consolidate.
        assert store.add("memory", "x" * 600)["success"] is False

        batch_ops = [
            {"action": "remove", "old_text": "seed entry one"},
            {"action": "add", "content": "merged entry"},
        ]
        token = set_current_write_origin("background_review")
        try:
            add_raw = memory_tool(action="add", content="y" * 600, store=store)
            batch_raw = memory_tool(operations=batch_ops, store=store)
        finally:
            reset_current_write_origin(token)
        assert json.loads(add_raw)["success"] is False  # the budget still rejects the add
        batch_result = json.loads(batch_raw)
        assert batch_result["staged"] is True and batch_result["proposal_staged"] is True

        # Fail-closed: nothing was applied or dropped.
        assert "seed entry one" in store._entries_for("memory")
        assert "merged entry" not in store._entries_for("memory")

        review_messages = [
            {"role": "assistant", "tool_calls": [
                {"id": "c1", "function": {"name": "memory", "arguments": json.dumps(
                    {"action": "add", "content": "y" * 600})}},
                {"id": "c2", "function": {"name": "memory", "arguments": json.dumps(
                    {"target": "memory", "operations": batch_ops})}},
            ]},
            {"role": "tool", "tool_call_id": "c1", "content": add_raw},
            {"role": "tool", "tool_call_id": "c2", "content": batch_raw},
        ]
        actions = bg.summarize_background_review_actions(review_messages, [])
        assert any("staged for your approval" in a for a in actions)

    def test_unattended_patch_applies_directly_and_surfaces_in_summary(self, tmp_path, monkeypatch):
        """Unattended background review may patch spans directly and report the update."""
        import json

        from tools.memory_tool import memory_tool
        from tools.skill_provenance import set_current_write_origin, reset_current_write_origin

        store = self._store(tmp_path, monkeypatch)
        assert store.add("memory", "standing rule: v1")["success"] is True

        token = set_current_write_origin("background_review")
        try:
            raw = memory_tool(
                action="patch", old_text="v1", content="v2", store=store)
        finally:
            reset_current_write_origin(token)
        result = json.loads(raw)
        assert result["success"] is True and result.get("staged") is None
        assert store._entries_for("memory") == ["standing rule: v2"]

        review_messages = [
            {"role": "assistant", "tool_calls": [{"id": "c1", "function": {"name": "memory", "arguments": json.dumps(
                {"target": "memory", "action": "patch", "old_text": "v1", "content": "v2"})}}]},
            {"role": "tool", "tool_call_id": "c1", "content": raw},
        ]
        actions = bg.summarize_background_review_actions(review_messages, [])
        assert actions, f"expected single-op patch to surface in summary, got {actions!r}"


class TestRoutedForkProjectCwd:
    """A routed review fork builds its own prompt, so it must inherit the parent session's
    workspace to load the same project context files (AGENTS.md, ...)."""

    def _parent(self, session_cwd=None):
        return SimpleNamespace(
            model="parent-model", provider="openai", platform="cli", session_id="sess-1",
            enabled_toolsets=None, disabled_toolsets=None, session_cwd=session_cwd,
            reasoning_config=None, ephemeral_system_prompt=None, prefill_messages=[],
        )

    def _rt(self, routed: bool):
        return {
            "model": "aux-model", "provider": "custom", "routed": routed, "api_mode": None,
            "base_url": None, "api_key": None, "credential_pool": None,
            "request_overrides": {}, "max_tokens": None, "command": None, "args": [],
        }

    def test_routed_fork_forwards_session_cwd(self, tmp_path):
        kwargs = bg._fork_init_kwargs(self._parent(str(tmp_path)), self._rt(True), True, 5, {})
        assert kwargs["cwd"] == str(tmp_path)

    def test_routed_fork_strips_session_cwd(self, tmp_path):
        kwargs = bg._fork_init_kwargs(self._parent(f"  {tmp_path}  "), self._rt(True), True, 5, {})
        assert kwargs["cwd"] == str(tmp_path)

    @pytest.mark.parametrize("bad_cwd", [123, "   ", object()])
    def test_routed_fork_ignores_invalid_session_cwd(self, bad_cwd):
        kwargs = bg._fork_init_kwargs(self._parent(bad_cwd), self._rt(True), True, 5, {})
        assert "cwd" not in kwargs

    def test_routed_fork_omits_cwd_for_launch_artifact(self, tmp_path):
        parent = self._parent(str(tmp_path))
        parent._context_cwd_is_launch_artifact = True
        kwargs = bg._fork_init_kwargs(parent, self._rt(True), True, 5, {})
        assert "cwd" not in kwargs

    def test_routed_fork_omits_cwd_without_session_cwd(self):
        assert "cwd" not in bg._fork_init_kwargs(self._parent(None), self._rt(True), True, 5, {})
        parent = self._parent(None)
        del parent.session_cwd
        assert "cwd" not in bg._fork_init_kwargs(parent, self._rt(True), True, 5, {})

    def test_same_model_fork_keeps_cache_parity_kwargs(self, tmp_path):
        kwargs = bg._fork_init_kwargs(self._parent(str(tmp_path)), self._rt(False), False, 5, {})
        assert "cwd" not in kwargs
        assert kwargs["reasoning_config"] is None
        assert kwargs["ephemeral_system_prompt"] is None

    def test_routed_fork_loads_project_context_from_session_cwd(self, tmp_path):
        project = tmp_path / "project"
        project.mkdir()
        (project / "AGENTS.md").write_text("# Project rules\nPROJECT-CONTEXT-MARKER\n", encoding="utf-8")
        kwargs = bg._fork_init_kwargs(self._parent(str(project)), self._rt(True), True, 5, {})
        from agent.system_prompt import _context_files_part

        fork = SimpleNamespace(
            session_cwd=kwargs["cwd"], skip_context_files=False, platform="cli",
            _context_cwd_is_launch_artifact=False,
        )
        context = "\n".join(_context_files_part(fork, None, True))
        assert "PROJECT-CONTEXT-MARKER" in context


class TestRoutedForkProjectContextEndToEnd:
    """Exercise build_cache_parity_fork with a real AIAgent."""

    ROUTED_RUNTIME = {
        "routed": True, "provider": "custom", "model": "aux-model",
        "api_key": "fake-key", "base_url": "http://127.0.0.1:9/v1",
        "api_mode": None, "credential_pool": None, "request_overrides": {},
        "max_tokens": None, "command": None, "args": [],
    }

    def _make_parent(self, cwd, *, launch_artifact=False, platform="desktop"):
        from run_agent import AIAgent

        agent = AIAgent(
            model="test-model", provider="custom", base_url="http://127.0.0.1:9/v1",
            api_key="fake-key", quiet_mode=True, skip_memory=True,
            skip_background_review=True, platform=platform, cwd=str(cwd),
        )
        agent.__dict__["_context_cwd_is_launch_artifact"] = launch_artifact
        return agent

    def _routed_fork(self, parent):
        from agent.background_review import build_cache_parity_fork

        with patch("agent.background_review._resolve_review_runtime",
                   return_value=dict(self.ROUTED_RUNTIME)):
            fork, _rt, routed = build_cache_parity_fork(parent, {}, max_iterations=5)
        assert routed
        return fork

    def test_routed_fork_loads_project_agents_md(self, tmp_path):
        from agent.system_prompt import _context_files_part

        project = tmp_path / "project"
        project.mkdir()
        (project / "AGENTS.md").write_text("PROJECT-MARKER\n", encoding="utf-8")
        fork = self._routed_fork(self._make_parent(project))
        assert fork.session_cwd == str(project)
        context = "\n".join(_context_files_part(fork, None, True))
        assert "PROJECT-MARKER" in context

    def test_launch_artifact_fork_ignores_session_cwd_and_keeps_terminal_cwd(
        self, tmp_path, monkeypatch
    ):
        from agent import runtime_cwd
        from agent.system_prompt import _context_files_part

        launch, workspace = tmp_path / "launch", tmp_path / "workspace"
        launch.mkdir()
        workspace.mkdir()
        (launch / "AGENTS.md").write_text("LAUNCH-MARKER\n", encoding="utf-8")
        (workspace / "AGENTS.md").write_text("WORKSPACE-MARKER\n", encoding="utf-8")
        monkeypatch.setenv("TERMINAL_CWD", str(workspace))
        token = runtime_cwd.set_session_cwd(str(launch))
        try:
            fork = self._routed_fork(self._make_parent(launch, launch_artifact=True))
            assert fork._context_cwd_is_launch_artifact is True
            assert fork.session_cwd is None
            context = "\n".join(_context_files_part(fork, None, True))
            assert "WORKSPACE-MARKER" in context
            assert "LAUNCH-MARKER" not in context
        finally:
            runtime_cwd.reset_session_cwd(token)

    def test_launch_artifact_fork_suppresses_install_tree_agents_md(
        self, tmp_path, monkeypatch
    ):
        from agent import runtime_cwd
        from agent.system_prompt import _context_files_part

        launch = tmp_path / "launch"
        launch.mkdir()
        (launch / "AGENTS.md").write_text("BUNDLED-MARKER\n", encoding="utf-8")
        monkeypatch.setattr(runtime_cwd, "_PACKAGE_ROOT", launch.resolve())
        monkeypatch.delenv("TERMINAL_CWD", raising=False)
        token = runtime_cwd.set_session_cwd(str(launch))
        try:
            fork = self._routed_fork(self._make_parent(launch, launch_artifact=True))
            context = "\n".join(_context_files_part(fork, None, True))
            assert "BUNDLED-MARKER" not in context
        finally:
            runtime_cwd.reset_session_cwd(token)


class TestGlobalVsProjectMemoryGuidance:
    def test_memory_routing_block_has_project_scope_boundary(self):
        block = bg._MEMORY_ROUTING_BLOCK
        assert "project conventions" not in block
        assert "Global vs. project scope" in block
        assert "MEMORY.md and USER.md load into EVERY session across ALL projects" in block
        assert "NEVER save project-specific paths" in block

    @pytest.mark.parametrize("prompt", [
        bg._MEMORY_REVIEW_PROMPT, bg._SKILL_REVIEW_PROMPT, bg._COMBINED_REVIEW_PROMPT,
    ])
    def test_review_prompts_do_not_advertise_project_conventions(self, prompt):
        assert "project conventions" not in prompt

    def test_skill_prompts_route_project_procedures_to_domain_skill(self):
        assert "domain-scoped skill" in bg._SKILL_REVIEW_PROMPT
        assert "domain-scoped skill" in bg._COMBINED_REVIEW_PROMPT

    def test_combined_review_prompt_carries_project_scope_boundary(self):
        assert "Global vs. project scope" in bg._COMBINED_REVIEW_PROMPT

    def test_review_whitelist_stays_read_only_for_project_files(self):
        whitelist, _extra = bg._review_tool_whitelist(_review_agent(), None, review_memory=True)
        assert not {"write_file", "patch", "terminal"} & whitelist

    def test_memory_schema_names_project_context_boundary(self):
        from tools.memory_tool import MEMORY_SCHEMA

        desc = MEMORY_SCHEMA["description"]
        assert "project's own context or documentation files" in desc
        assert "never in MEMORY.md or USER.md" in desc

    def test_build_memory_guidance_names_project_context_boundary(self):
        from agent.prompt_builder import build_memory_guidance

        guidance = build_memory_guidance(True, True)
        assert "project's own context or documentation files" in guidance
        assert "never in MEMORY.md or USER.md" in guidance
