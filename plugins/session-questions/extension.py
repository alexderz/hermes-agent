"""Extension schemas owned by the session-questions plugin.

Native clarify owns the base question (``question``, ``choices``, ``multi_select`` and the
per-call limits) through ``clarify_question_base_v1()``. These two objects are the plugin's:
``session_question_ext_v1`` is the question-level explanation and the recommendation sentence;
``session_question_ext_v2`` keeps those two fields and adds ``choice_explanations``, one string per
base choice in the same order (an empty list for a free-text question). Native clarify does not
gain either field.
"""

from __future__ import annotations

from typing import Any, Iterable, Mapping, Sequence

EXT_V1 = "session_question_ext_v1"
EXT_V2 = "session_question_ext_v2"
V1_FIELDS = ("explanation", "recommendation")
V2_FIELDS = V1_FIELDS + ("choice_explanations",)


def _text(value: Any, field: str) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError(f"{field} must be a string")
    return value


def choice_explanations_for(choices: Sequence[str] | None,
                            values: Iterable[str] | None) -> list[str]:
    """One paragraph string per base choice, in order; absent paragraphs become ``""``.

    A free-text question (no choices) stores an empty list. A longer list is refused rather than
    silently dropped, because that would attach a paragraph to the wrong option.
    """
    count = len(choices or ())
    if values is None:
        return [""] * count
    if isinstance(values, (str, bytes)) or not isinstance(values, (list, tuple)):
        raise ValueError("choice_explanations must be a list of strings")
    if len(values) > count:
        raise ValueError(f"choice_explanations has {len(values)} entries for {count} choices")
    cleaned: list[str] = []
    for index, value in enumerate(values):
        cleaned.append(_text(value, f"choice_explanations[{index}]"))
    return cleaned + [""] * (count - len(cleaned))


def ext_v1(explanation: Any = "", recommendation: Any = "") -> dict[str, Any]:
    return {
        "schema": EXT_V1,
        "explanation": _text(explanation, "explanation"),
        "recommendation": _text(recommendation, "recommendation"),
    }


def ext_v2(explanation: Any = "", recommendation: Any = "",
           choice_explanations: Iterable[str] | None = None,
           choices: Sequence[str] | None = None) -> dict[str, Any]:
    v1 = ext_v1(explanation, recommendation)
    return {
        "schema": EXT_V2,
        "explanation": v1["explanation"],
        "recommendation": v1["recommendation"],
        "choice_explanations": choice_explanations_for(choices, choice_explanations),
    }


def extension_objects(row: Mapping[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    """The two stored extension objects for one question row, as written at register time."""
    choices = row.get("choices") or ()
    return (
        ext_v1(row.get("explanation"), row.get("recommendation")),
        ext_v2(row.get("explanation"), row.get("recommendation"),
               row.get("choice_explanations"), choices),
    )
