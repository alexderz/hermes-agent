"""The session-questions prompt section: interactive sessions only, and short."""

from __future__ import annotations

import pytest

_INTERACTIVE = ("cli", "tui", "desktop", "api_server", "telegram", "discord", "slack", "")


def test_register_publishes_eager_tools_and_the_guidance_section(ctx):
    section, = ctx.prompt_sections
    assert section["id"] == "session-questions.guidance"
    assert section["position"] == "after_memory"
    assert section["max_chars"] == 800
    for name in (
        "session_question_register", "session_question_resolve", "session_question_withdraw",
    ):
        assert ctx.tools[name]["deferrable"] is False


def test_guidance_renders_on_interactive_sessions(ctx, plugin):
    render = ctx.prompt_sections[0]["content"]
    expected = plugin._QUESTIONS_GUIDANCE
    for platform in _INTERACTIVE:
        info = {"platform": platform, "session_id": "session-1", "profile_name": "default"}
        assert render(info) == expected
        assert plugin._render_guidance(info) == expected
    assert "session_question_register" in expected
    assert "clarify" in expected
    assert "Q1, Q2" in expected
    assert "explanation" in expected
    assert "recommendation" in expected
    assert "choice_explanations" in expected
    assert "session_question_resolve" in expected
    assert "session_question_withdraw" in expected
    assert "secret_kind" in expected
    assert "secret_capture" in expected
    assert "plain question" in expected


@pytest.mark.parametrize("platform", ["subagent", "cron", "webhook", "curator", "batch", "kanban"])
def test_guidance_skips_headless_platforms(plugin, platform):
    assert plugin._render_guidance({"platform": platform, "session_id": "s"}) == ""


def test_guidance_skips_delegated_child_fork_and_cron_probe(plugin):
    class Child:
        def in_delegated_child(self):
            return True

        def fork_origin(self):
            return ""

    class Fork:
        def in_delegated_child(self):
            return False

        def fork_origin(self):
            return "background_review"

    class Cron:
        def current_cron_execution(self):
            return {"id": "job-1"}

    info = {"platform": "cli", "session_id": "session-1"}
    assert plugin._render_guidance(info, Child()) == ""
    assert plugin._render_guidance(info, Fork()) == ""
    assert plugin._render_guidance(info, Cron()) == ""
    assert plugin._render_guidance(
        {"platform": "cli", "tool_names": ["clarify", "terminal"]},
    ) == ""
    assert plugin._render_guidance({"platform": "cli", "tool_names": ()}) == ""
    assert plugin._render_guidance({"platform": "cli", "tool_names": []}) == ""
    # Absent or None means tools are not loaded yet — do not skip on that alone.
    assert plugin._render_guidance({"platform": "cli", "tool_names": None}) == plugin._QUESTIONS_GUIDANCE
    assert plugin._render_guidance({"platform": "cli"}) == plugin._QUESTIONS_GUIDANCE


def test_guidance_skips_kanban_workers_on_cli(plugin, monkeypatch):
    info = {
        "platform": "cli",
        "session_id": "worker",
        "tool_names": ["session_question_register", "terminal"],
    }
    assert plugin._render_guidance({**info, "source": "kanban"}) == ""
    assert plugin._render_guidance({**info, "source": "cron"}) == ""
    assert plugin._render_guidance({**info, "source": "webhook"}) == ""
    monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
    assert plugin._render_guidance(info) == plugin._QUESTIONS_GUIDANCE
    monkeypatch.setenv("HERMES_KANBAN_TASK", "task-9")
    assert plugin._render_guidance(info) == ""
    monkeypatch.setenv("HERMES_KANBAN_TASK", "   ")
    assert plugin._render_guidance(info) == plugin._QUESTIONS_GUIDANCE


def test_tool_is_not_a_platform_and_does_not_skip(plugin):
    info = {"platform": "tool", "tool_names": ["session_question_register"]}
    assert plugin._render_guidance(info) == plugin._QUESTIONS_GUIDANCE


def test_guidance_stays_when_the_tool_is_present_and_probes_fail_open(plugin):
    class Boom:
        def in_delegated_child(self):
            raise RuntimeError("probe down")

        def fork_origin(self):
            raise RuntimeError("probe down")

    info = {"platform": "api_server", "tool_names": ["session_question_register"]}
    assert plugin._render_guidance(info, Boom()) == plugin._QUESTIONS_GUIDANCE


def test_guidance_is_short_and_profile_agnostic(plugin):
    text = plugin._QUESTIONS_GUIDANCE
    assert text == text.strip()
    assert 350 <= len(text) <= 450
    assert len(text) <= plugin._GUIDANCE_MAX_CHARS
    assert "@" not in text
    assert "http" not in text.lower()


def _guidance_ids(agent) -> set[str]:
    from agent.system_prompt import _frozen_plugin_prompt_sections

    return {section.id for section in _frozen_plugin_prompt_sections(agent)}


def test_plugin_session_info_gates_questions_guidance(plugin, monkeypatch):
    """Guidance follows tools and source exposed by ``_plugin_session_info``."""
    from types import SimpleNamespace

    from agent.coding_context import CODING_TOOLSET
    from agent.system_prompt import _plugin_session_info
    from hermes_cli import plugins as plugins_mod
    from hermes_cli.plugins import PluginContext, PluginManager, PluginManifest
    from tools.registry import registry
    from tools.toolsets import _get_platform_tools, _select_tool_names

    manager = PluginManager()
    manager._discovered = True
    ctx = PluginContext(
        PluginManifest(name="session-questions", source="bundled"), manager,
    )
    monkeypatch.setattr(plugins_mod, "_plugin_manager", manager)
    monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
    monkeypatch.delenv("HERMES_SESSION_SOURCE", raising=False)
    registered = []
    try:
        plugin.register(ctx)
        for name in (
            "session_question_register", "session_question_resolve", "session_question_withdraw",
        ):
            if registry.get_entry(name) is None:
                registry.register(
                    name=name, toolset="session_questions",
                    schema={"name": name, "description": "probe", "parameters": {"type": "object"}},
                    handler=lambda args, **kwargs: "{}", override=True,
                )
                registered.append(name)

        def agent(**extra):
            fields = dict(session_id="s", model="m", provider="p", platform="cli")
            fields.update(extra)
            return SimpleNamespace(**fields)

        selected = _select_tool_names(None, None, quiet_mode=True)
        assert "session_question_register" in selected
        present = agent(valid_tool_names=set(selected))
        info = _plugin_session_info(present)
        assert isinstance(info["tool_names"], tuple)
        assert info["tool_names"] == tuple(sorted(selected))
        assert "session_question_register" in info["tool_names"]
        assert "session-questions.guidance" in _guidance_ids(present)

        disabled = _select_tool_names(None, ["session_questions"], quiet_mode=True)
        assert "session_question_register" not in disabled
        dropped = agent(valid_tool_names=set(disabled))
        assert "session_question_register" not in _plugin_session_info(dropped)["tool_names"]
        assert "session-questions.guidance" not in _guidance_ids(dropped)

        focus = _select_tool_names([CODING_TOOLSET], None, quiet_mode=True)
        assert "session_question_register" not in focus
        coding = agent(valid_tool_names=set(focus))
        assert "session-questions.guidance" not in _guidance_ids(coding)

        enabled = _get_platform_tools({
            "platform_toolsets": {"cli": ["hermes-cli"]},
            "known_plugin_toolsets": {"cli": ["session_questions"]},
        }, "cli")
        assert "session_questions" not in enabled
        platform_names = _select_tool_names(sorted(enabled), None, quiet_mode=True)
        assert "session_question_register" not in platform_names
        platform_agent = agent(valid_tool_names=set(platform_names))
        assert "session-questions.guidance" not in _guidance_ids(platform_agent)

        empty = agent(valid_tool_names=set())
        assert _plugin_session_info(empty)["tool_names"] == ()
        assert "session-questions.guidance" not in _guidance_ids(empty)

        unloaded = agent()
        assert "tool_names" not in _plugin_session_info(unloaded)

        kanban = agent(valid_tool_names={"session_question_register"}, source="kanban")
        assert _plugin_session_info(kanban)["source"] == "kanban"
        assert _plugin_session_info(kanban)["platform"] == "cli"
        assert "session-questions.guidance" not in _guidance_ids(kanban)

        monkeypatch.setenv("HERMES_SESSION_SOURCE", "kanban")
        from_env = agent(valid_tool_names={"session_question_register"})
        assert _plugin_session_info(from_env)["source"] == "kanban"
        assert "session-questions.guidance" not in _guidance_ids(from_env)
        monkeypatch.delenv("HERMES_SESSION_SOURCE", raising=False)

        monkeypatch.setenv("HERMES_KANBAN_TASK", "task-1")
        tasked = agent(valid_tool_names={"session_question_register"}, source="cli")
        assert "session-questions.guidance" not in _guidance_ids(tasked)
    finally:
        manager.unload()
        for name in registered:
            registry.deregister(name)
