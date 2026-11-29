"""The versioned clarify base export a plugin validates against (LLD § Seam 1)."""

from __future__ import annotations

from tools import clarify_tool


def test_export_reports_the_live_limits_and_base_fields():
    base = clarify_tool.clarify_question_base_v1()

    assert base["version"] == 1
    assert base["max_questions"] == clarify_tool.MAX_QUESTIONS == 5
    assert base["max_choices"] == clarify_tool.MAX_CHOICES == 4
    assert base["fields"] == ("question", "choices", "multi_select")
    assert base["required"] == ("question",)


def test_export_reads_the_same_constants_and_schema_the_tool_uses(monkeypatch):
    questions = clarify_tool.CLARIFY_SCHEMA["parameters"]["properties"]["questions"]
    base = clarify_tool.clarify_question_base_v1()
    assert base["fields"] == tuple(questions["items"]["properties"])
    assert base["max_choices"] == questions["items"]["properties"]["choices"]["maxItems"]

    monkeypatch.setattr(clarify_tool, "MAX_QUESTIONS", 7)
    monkeypatch.setattr(clarify_tool, "MAX_CHOICES", 9)
    live = clarify_tool.clarify_question_base_v1()
    assert live["max_questions"] == 7
    assert live["max_choices"] == 9
    assert live["fields"] == base["fields"]


def test_export_does_not_add_plugin_extension_fields():
    base = clarify_tool.clarify_question_base_v1()
    assert "explanation" not in base["fields"]
    assert "recommendation" not in base["fields"]
    assert "choice_explanations" not in base["fields"]
