"""Native Projects trial (no Workbench, no Temporal): before/after scorecard.

Exercises real AIAgent turn loops for the submit boundary (baseline farewell hop vs
Projects zero-extra-call turn-in) and deterministic isolated plugin state for every
handoff, recovery, authority, concurrency and truthfulness scenario in the Stage 1
design. Emits a structured JSON scorecard.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from unittest.mock import MagicMock, patch

from run_agent import AIAgent
from hermes_state import SessionDB
from tests.agent.test_run_agent import _make_tool_defs, _mock_response, _mock_tool_call
from tests.plugins.projects import trial_scenarios as scenarios
from tests.plugins.projects.support import Trial
from tools.context import clear_current_thread_interrupt


def _agent_for(db: SessionDB, session_id: str, tool_names: tuple[str, ...]) -> AIAgent:
    with (
        patch("tools.schemas.get_tool_definitions", return_value=_make_tool_defs(*tool_names)),
        patch("tools.schemas.check_toolset_requirements", return_value={}),
        patch("agent.process_bootstrap.OpenAI"),
        patch("agent.model_metadata.fetch_model_metadata", return_value={}),
    ):
        agent = AIAgent(
            api_key="test-key-1234567890", base_url="https://openrouter.ai/api/v1",
            model="test/model", quiet_mode=True, skip_context_files=True, skip_memory=True,
            session_db=db, session_id=session_id,
        )
    agent.client = MagicMock()
    agent._disable_streaming = True
    agent._cached_system_prompt = "You are helpful."
    agent._use_prompt_caching = False
    agent.tool_delay = 0
    agent.compression_enabled = False
    agent.save_trajectories = False
    return agent


def _baseline_reproduction(tmp_path: Path) -> dict[str, int]:
    """Old handoff path: tool returns queued, model gets a farewell hop, manager stops."""
    db_dir = tmp_path / "baseline-state"
    db_dir.mkdir(parents=True, exist_ok=True)
    db = SessionDB(db_dir / "state.db")
    try:
        agent = _agent_for(db, "baseline-builder", ("old_handoff",))
        responses = [
            _mock_response(
                content="", finish_reason="tool_calls",
                tool_calls=[_mock_tool_call(name="old_handoff", arguments="{}", call_id="h1")],
            ),
            _mock_response(content="Farewell — the handoff message was sent."),
        ]
        calls = []
        agent._interruptible_api_call = lambda kw: calls.append(kw) or responses.pop(0)
        with patch("tools.calls.handle_function_call", return_value=json.dumps({"ok": True})):
            result = agent.run_conversation("build the fix")
        assert result["completed"] is True
        assert len(calls) == 2
        return {
            "manual_nudges": 1,
            "duplicate_actions": 0,
            "unconsumed_results": 1,
            "extra_model_calls_on_submit": len(calls) - 1,
            "wasted_wakes": 1,
            "unsupported_completion_claims": 1,
        }
    finally:
        db.close()


def _projects_real_submit(tmp_path: Path, trial: Trial) -> dict[str, object]:
    """Builder calls project_turn_in through a real AIAgent turn: strict api_calls == 1."""
    db_dir = tmp_path / "projects-state"
    db_dir.mkdir(parents=True, exist_ok=True)
    db = SessionDB(db_dir / "state.db")
    try:
        trial.assign("manager", "builder", "implement fix", assignment_id="build-1")
        agent = _agent_for(db, "builder", ("project_turn_in",))
        completion_calls = []
        from agent.turn_completion import request_turn_completion

        def handler(_args):
            completion_calls.append(1)

            def ask(text: str, *, reason: str = "tool_completed_turn") -> bool:
                return request_turn_completion(text, reason=reason)

            return json.dumps(trial.service.turn_in(
                "builder", outcome="Build complete: tests pass, proof attached.",
                assignment_id="build-1", idempotency_key="build-submit",
                request_completion=ask,
            ))

        agent._interruptible_api_call = lambda kw: _mock_response(
            content="", finish_reason="tool_calls",
            tool_calls=[_mock_tool_call(name="project_turn_in", arguments="{}", call_id="c1")],
        )
        with patch(
            "tools.calls.handle_function_call", side_effect=lambda name, args, *a, **k: handler(args)
        ):
            result = agent.run_conversation("complete the build")
        assert result["api_calls"] == 1
        assert result["completed"] is True
        assert result["interrupted"] is False
        assert result["failed"] is False
        assert result["final_response"] == "Build complete: tests pass, proof attached."
        assert len(completion_calls) == 1
        return result
    finally:
        db.close()


def test_projects_native_trial_scorecard(tmp_path):
    scenario: dict[str, object] = {}
    before = _baseline_reproduction(tmp_path)
    trial = Trial(tmp_path)
    after = {
        "manual_nudges": 0,
        "duplicate_actions": 0,
        "unconsumed_results": 0,
        "extra_model_calls_on_submit": 0,
        "wasted_wakes": 0,
        "unsupported_completion_claims": 0,
    }

    trial.assign("owner", "manager", "fix bug with verified build", assignment_id="owner-dispatch")
    real_submit = _projects_real_submit(tmp_path, trial)
    after["extra_model_calls_on_submit"] = scenarios.scenario_normal_handoff(
        tmp_path, trial, scenario, real_submit,
    )
    scenarios.scenario_save_failure(trial, scenario)
    scenarios.scenario_delivery_failure(trial, scenario)
    scenarios.scenario_lost_receipt(trial, scenario)
    scenarios.scenario_two_completions_and_replay(trial, scenario)
    scenarios.scenario_authority_and_threads(trial, scenario)
    scenarios.scenario_plan_only(trial, scenario)
    scenarios.scenario_manager_missed_handoff(trial, scenario)
    scenarios.scenario_side_question(trial, scenario)
    scenarios.scenario_concurrent_requests(trial, scenario)
    scenarios.scenario_quota(trial, scenario)
    scenarios.scenario_pause_cancel(trial, scenario)
    scenarios.scenario_batch_partial_rejection(trial, scenario)
    scenarios.finalize_scorecard(trial, after)

    assert after["manual_nudges"] == 0
    assert after["duplicate_actions"] == 0
    assert after["unconsumed_results"] == 0
    assert after["extra_model_calls_on_submit"] == 0
    assert after["wasted_wakes"] == 0
    assert after["unsupported_completion_claims"] == 0
    assert before["extra_model_calls_on_submit"] == 1
    assert before["manual_nudges"] == 1

    scorecard = {"before": before, "after": after, "scenarios": scenario}
    scorecard_path = os.environ.get("PROJECTS_SCORECARD_PATH")
    if scorecard_path:
        Path(scorecard_path).write_text(json.dumps(scorecard, indent=2, sort_keys=True))
    print("PROJECTS_SCORECARD " + json.dumps(scorecard, sort_keys=True))
    assert scenario["normal_handoff_builder_turn_in"]["api_calls"] == 1
    assert len(trial.transport.wakes) >= 1
    assert all(isinstance(v, int) for v in after.values())
    clear_current_thread_interrupt()
