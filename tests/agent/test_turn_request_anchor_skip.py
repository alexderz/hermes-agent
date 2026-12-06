"""Anchored assembly must not rough-count a transcript the anchor already priced."""
import logging

from agent.turn_request_assembly import assemble_api_request
from agent.usage_anchor import capture_usage_anchor


def _agent(tmp_path, monkeypatch):
    from run_agent import AIAgent

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    return AIAgent(
        platform="cli", provider="openrouter", api_key="fixture-key",
        base_url="https://openrouter.ai/api/v1", model="test-model",
        quiet_mode=True, skip_context_files=True, skip_memory=True,
        save_trajectories=False, enabled_toolsets=["file"],
    )


def _assemble(agent, messages):
    return assemble_api_request(
        agent, messages=messages, current_turn_user_idx=0, _ext_prefetch_cache="",
        _plugin_user_context="", moa_config=None, active_system_prompt="system",
        original_user_message="Hello", pending_moa_prepared_request=None,
        request_logger=logging.getLogger("test"),
    )


def test_anchor_hit_skips_rough_count_and_miss_still_counts(tmp_path, monkeypatch):
    import agent.model_metadata as metadata

    calls = []
    real = metadata.estimate_messages_tokens_rough

    def spy(messages, *args, **kwargs):
        calls.append(list(messages))
        return real(messages, *args, **kwargs)

    monkeypatch.setattr(metadata, "estimate_messages_tokens_rough", spy)
    agent = _agent(tmp_path, monkeypatch)
    agent._current_turn_timestamp = 1.0
    try:
        messages = [{"role": "user", "content": "Hello"}, {"role": "assistant", "content": "Hi"}]
        agent._usage_anchor = capture_usage_anchor(1200, 8, messages)
        calls.clear()
        hit = _assemble(agent, messages)
        assert calls == []
        assert hit.approx_tokens == 1208

        calls.clear()
        agent._usage_anchor = None
        miss = _assemble(agent, messages)
        assert calls, "a missing anchor still needs the rough count"
        assert miss.approx_tokens != 1208 or miss.approx_tokens == real(miss.api_messages)
    finally:
        agent.close()
