"""A2-a: the mechanical sections are cumulative across compaction epochs, and a runaway summary is bounded
deterministically without corrupting the sections the transcript contract reads."""

from __future__ import annotations

from unittest.mock import patch

import pytest

from agent.context_compressor import (
    SUMMARY_PREFIX,
    ContextCompressor,
    _ANCHOR_NOTE,
    _HISTORICAL_TASK_SECTION_RE,
    _LEAN_ANCHOR_HEADING,
    _LEAN_RECOVERY_HEADING,
    _LEAN_SESSION_LOG_HEADING,
    _LEAN_USER_MESSAGES_HEADING,
    _USER_MESSAGES_NOTE,
    _extract_lean_sections,
    _guard_summary_size,
    _summary_size_caps,
)
from agent.context_compressor import HISTORICAL_TASK_HEADING

MECHANICAL = (_LEAN_ANCHOR_HEADING, _LEAN_USER_MESSAGES_HEADING, _LEAN_RECOVERY_HEADING)


def _compressor():
    with patch("agent.context_compressor.get_model_context_length", return_value=100_000):
        compressor = ContextCompressor(model="test/model", quiet_mode=True)
        _ = compressor.context_length
    compressor._session_id = "sess-cumulative"
    return compressor


def _turns(*contents):
    turns = []
    for content in contents:
        turns.append({"role": "user", "content": content})
        turns.append({"role": "assistant", "content": "noted"})
    return turns


def _section(text, heading):
    """The heading's block body from *text*, for order assertions."""
    return _extract_lean_sections(text).get(heading, "")


# ── cumulative Anchor Index ──────────────────────────────────────────────────

def test_anchor_index_carries_a_previous_epoch_forward():
    compressor = _compressor()
    compressor._record_summary_success(
        f"## Goal\nFirst.\n\n{_LEAN_ANCHOR_HEADING}\nPRs/issues: #111\nfiles: src/old_module.py{_ANCHOR_NOTE}")

    merged = compressor._augment_summary_lean(
        "## Goal\nSecond.\n", _turns("now look at #222 in src/new_module.py"))

    anchors = _section(merged, _LEAN_ANCHOR_HEADING)
    assert "#111" in anchors and "src/old_module.py" in anchors
    assert "#222" in anchors and "src/new_module.py" in anchors
    # The current region's evidence comes first.
    assert anchors.index("#222") < anchors.index("#111")


def test_anchor_index_dedupes_a_repeated_entry_and_keeps_the_fresher_count():
    compressor = _compressor()
    compressor._record_summary_success(
        f"## Goal\nFirst.\n\n{_LEAN_ANCHOR_HEADING}\nPRs/issues: #111\nfiles: src/kept.py{_ANCHOR_NOTE}")

    merged = compressor._augment_summary_lean(
        "## Goal\nSecond.\n", _turns("#111 again, #111 twice", "src/kept.py and src/only_here.py"))

    anchors = _section(merged, _LEAN_ANCHOR_HEADING)
    values = anchors.split("PRs/issues: ", 1)[1].split("\n", 1)[0]
    assert values.count("#111") == 1
    assert anchors.count("src/kept.py") == 1
    assert "src/only_here.py" in anchors


def test_anchor_index_merge_is_capped_at_the_section_budget():
    compressor = _compressor()
    carried = "\n".join("files: " + ", ".join(f"src/pkg{n}/module_{n}.py" for n in range(200)))
    compressor._record_summary_success(f"## Goal\nFirst.\n\n{_LEAN_ANCHOR_HEADING}\n{carried}{_ANCHOR_NOTE}")

    merged = compressor._augment_summary_lean("## Goal\nSecond.\n", _turns("see src/fresh/entry.py"))

    anchors = _section(merged, _LEAN_ANCHOR_HEADING)
    assert "src/fresh/entry.py" in anchors
    assert len(anchors.split("\n", 1)[1].split(_ANCHOR_NOTE)[0]) <= 7_000


# ── cumulative User Messages ─────────────────────────────────────────────────

def test_user_messages_carry_forward_newest_first():
    compressor = _compressor()
    compressor._record_summary_success(
        f"## Goal\nFirst.\n\n{_LEAN_USER_MESSAGES_HEADING}\n> the very first ask{_USER_MESSAGES_NOTE}")

    merged = compressor._augment_summary_lean("## Goal\nSecond.\n", _turns("the second ask"))

    quotes = _section(merged, _LEAN_USER_MESSAGES_HEADING)
    assert "the second ask" in quotes and "the very first ask" in quotes
    assert quotes.index("the second ask") < quotes.index("the very first ask")


def test_user_messages_dedupe_an_exact_repeat_and_a_truncated_copy():
    compressor = _compressor()
    long_ask = "please refactor " + "the parser " * 40
    compressor._record_summary_success(
        f"## Goal\nFirst.\n\n{_LEAN_USER_MESSAGES_HEADING}\n> {long_ask}{_USER_MESSAGES_NOTE}")

    merged = compressor._augment_summary_lean("## Goal\nSecond.\n", _turns(long_ask, "unrelated ask"))

    quotes = _section(merged, _LEAN_USER_MESSAGES_HEADING)
    assert quotes.count("please refactor") == 1
    assert "unrelated ask" in quotes


def test_user_messages_merge_respects_the_budget_newest_first():
    compressor = _compressor()
    carried = "\n\n".join("> carried-" + str(n) + " " + "c" * 3_000 for n in range(20))
    compressor._record_summary_success(
        f"## Goal\nFirst.\n\n{_LEAN_USER_MESSAGES_HEADING}\n{carried}{_USER_MESSAGES_NOTE}")

    merged = compressor._augment_summary_lean("## Goal\nSecond.\n", _turns("fresh ask " + "f" * 3_000))

    quotes = _section(merged, _LEAN_USER_MESSAGES_HEADING)
    assert "fresh ask" in quotes
    quoted_chars = sum(len(line[2:]) for line in quotes.splitlines() if line.startswith("> "))
    assert quoted_chars <= 24_000
    assert quotes.count("carried-") >= 1


# ── fence safety ────────────────────────────────────────────────────────────

def test_a_fenced_fake_heading_never_seeds_or_strips_the_carry_forward():
    compressor = _compressor()
    fenced = (
        "## Goal\nReal body.\n\n"
        "```markdown\n"
        f"{_LEAN_ANCHOR_HEADING}\nPRs/issues: #999\n"
        "```\n\n"
        f"{_LEAN_ANCHOR_HEADING}\nPRs/issues: #111{_ANCHOR_NOTE}"
    )
    stripped = compressor._adopt_lean_mechanical_sections(fenced)

    # The real section is carried and stripped from the previous summary; the fenced copy stays in the prose.
    assert "#111" in compressor._carried_lean_sections().get(_LEAN_ANCHOR_HEADING, "")
    assert "#999" not in compressor._carried_lean_sections().get(_LEAN_ANCHOR_HEADING, "")
    assert "```markdown" in stripped and "#999" in stripped
    assert "\nPRs/issues: #111" not in stripped


def test_the_previous_summary_handed_to_the_llm_is_still_stripped():
    compressor = _compressor()
    seen: list[str] = []

    def fake_summary(messages, _started):
        seen.append("\n".join(message.get("content") or "" for message in messages))
        return "## Goal\nBody.\n"

    with patch.object(compressor, "_call_summary_llm", side_effect=fake_summary):
        first = compressor._generate_summary(_turns("first ask about #111")) or ""
        compressor._generate_summary(_turns("second ask"))

    assert len(seen) == 2 and "PREVIOUS SUMMARY:" in seen[1]
    for heading in MECHANICAL:
        assert heading not in seen[1].split("NEW TURNS TO INCORPORATE:")[0]
    # The stored transcript keeps the sections; the anchors still reach the next epoch.
    assert _LEAN_ANCHOR_HEADING in first and "#111" in first
    assert "#111" in compressor._carried_lean_sections()[_LEAN_ANCHOR_HEADING]


def test_a_spliced_prepared_summary_keeps_the_carried_sections():
    from agent.prepared_compaction import _SUMMARY_CALL_STATE, PreparedSummary, _worker_copy, adopt

    compressor = _compressor()
    worker = _worker_copy(compressor)
    worker._record_summary_success(
        f"## Goal\nPrepared prose.\n\n{_LEAN_ANCHOR_HEADING}\nPRs/issues: #111{_ANCHOR_NOTE}")
    prepared = PreparedSummary(
        "sess-cumulative", 0, 1, (), f"{SUMMARY_PREFIX}\n{worker._previous_summary}", worker._previous_summary,
        call_state={name: getattr(worker, name, None) for name in _SUMMARY_CALL_STATE})

    adopt(compressor, prepared)

    assert "#111" in compressor._carried_lean_sections()[_LEAN_ANCHOR_HEADING]
    merged = compressor._augment_summary_lean("## Goal\nNext.\n", _turns("next ask"))
    assert "#111" in _section(merged, _LEAN_ANCHOR_HEADING)


def test_three_epochs_keep_the_first_epoch_anchors_and_order_the_user_quotes():
    compressor = _compressor()

    def fake_summary(messages, _started):
        return "## Goal\nBody.\n"

    with patch.object(compressor, "_call_summary_llm", side_effect=fake_summary):
        for n in (1, 2, 3):
            transcript = compressor._generate_summary(_turns(f"ask number {n} about #90{n}"))

    anchors = _section(transcript, _LEAN_ANCHOR_HEADING)
    quotes = _section(transcript, _LEAN_USER_MESSAGES_HEADING)
    assert "#901" in anchors and "#902" in anchors and "#903" in anchors
    for n in (1, 2, 3):
        assert f"ask number {n}" in quotes
    assert quotes.index("ask number 3") < quotes.index("ask number 2") < quotes.index("ask number 1")


# ── post-call size guard ────────────────────────────────────────────────────

def _runaway_summary(*, user_blocks=20, log_lines=100, anchor_lines=10):
    user = "\n\n".join("> user-" + str(n) + " " + "u" * 3_000 for n in range(user_blocks))
    anchors = "\n".join("files: " + ", ".join(f"src/pkg/module_{n}_{m}.py" for m in range(20))
                        for n in range(anchor_lines))
    log = "\n".join(f"- log line {n} " + "l" * 900 for n in range(log_lines))
    actions = "\n".join(f"{n}. completed action " + "a" * 400 for n in range(50))
    return (
        f"{SUMMARY_PREFIX}\n"
        f"{HISTORICAL_TASK_HEADING}\nBuild the cumulative retrieval map and keep the task snapshot.\n\n"
        "## Goal\nShip A2-a without touching the summarizer prompt.\n\n"
        "## Active State\nWorking tree clean; tests green.\n\n"
        f"{_LEAN_USER_MESSAGES_HEADING}\n{user}{_USER_MESSAGES_NOTE}\n\n"
        f"{_LEAN_ANCHOR_HEADING}\n{anchors}{_ANCHOR_NOTE}\n\n"
        f"{_LEAN_SESSION_LOG_HEADING}\n{log}\n\n"
        f"## Completed Actions\n{actions}\n\n"
        f"{_LEAN_RECOVERY_HEADING}\nThe 400 compacted message(s) remain fully preserved in session history."
    )


def test_size_caps_scale_with_the_summary_budget():
    small_soft, small_hard = _summary_size_caps(2_000)
    large_soft, large_hard = _summary_size_caps(10_000)
    assert small_soft <= large_soft and small_hard <= large_hard
    assert small_soft >= 96_000 and small_hard >= 160_000
    assert large_soft == 120_000 and large_hard == 160_000


def test_a_normal_summary_is_returned_untouched():
    normal = (
        f"{SUMMARY_PREFIX}\n## Goal\nShip it.\n\n"
        f"{_LEAN_USER_MESSAGES_HEADING}\n> one ask{_USER_MESSAGES_NOTE}\n\n"
        f"{_LEAN_RECOVERY_HEADING}\nrecover with session_search."
    )
    normal += "\n" + "x" * 60_000  # ~60 KB: the measured median active summary
    assert _guard_summary_size(normal, 10_000) == normal


def test_the_guard_bounds_a_runaway_summary_and_keeps_the_protected_sections():
    summary = _runaway_summary()
    assert len(summary) > 180_000

    guarded = _guard_summary_size(summary, 10_000)

    assert len(guarded) <= 160_000
    assert guarded.startswith(SUMMARY_PREFIX)
    # The machine-parsed task snapshot survives verbatim and still classifies as a handoff.
    assert _HISTORICAL_TASK_SECTION_RE.search(guarded) is not None
    assert "Build the cumulative retrieval map and keep the task snapshot." in guarded
    assert ContextCompressor.classify_summary_content(guarded) is not None
    # The recovery footer and the active working sections are never trimmed.
    assert _LEAN_RECOVERY_HEADING in guarded and "session_search" in guarded
    assert "Ship A2-a without touching the summarizer prompt." in guarded
    assert "Working tree clean; tests green." in guarded
    # The newest session-log line is kept, the oldest is gone.
    assert "- log line 99" in guarded
    assert "- log line 0 " not in guarded
    # The quota-bearing sections were trimmed, not corrupted.
    assert _LEAN_ANCHOR_HEADING in _extract_lean_sections(guarded)
    assert _LEAN_USER_MESSAGES_HEADING in _extract_lean_sections(guarded)


def test_the_guard_trims_quoted_messages_before_history_when_that_is_enough():
    soft, _hard = _summary_size_caps(10_000)
    summary = (
        "## Goal\nKeep the plan.\n\n"
        f"{_LEAN_USER_MESSAGES_HEADING}\n"
        + "\n\n".join("> ask-" + str(n) + " " + "u" * 3_000 for n in range(40))
        + f"{_USER_MESSAGES_NOTE}\n\n"
        f"{_LEAN_SESSION_LOG_HEADING}\n" + "\n".join(f"- line {n} " + "l" * 900 for n in range(30))
        + f"\n\n{_LEAN_RECOVERY_HEADING}\nrecover with session_search."
    )
    assert soft < len(summary) <= _hard

    guarded = _guard_summary_size(summary, 10_000)

    # Trimming the quoted messages alone dropped it under the soft bound: the session log is untouched.
    assert len(guarded) <= soft
    assert "- line 0 " in guarded and "- line 29" in guarded
    quotes = _extract_lean_sections(guarded)[_LEAN_USER_MESSAGES_HEADING]
    assert "ask-0 " in quotes and "ask-39 " not in quotes


def test_guard_never_corrupts_a_fenced_block_that_looks_like_a_section():
    fenced = "```\n## Completed Actions\n1. fake\n```\n"
    summary = (
        f"## Goal\nReal.\n\n{fenced}\n"
        f"## Completed Actions\n" + "\n".join(f"{n}. real {n} " + "r" * 900 for n in range(120))
        + f"\n\n{_LEAN_RECOVERY_HEADING}\nfooter"
    )
    guarded = _guard_summary_size(summary, 2_000)
    assert fenced in guarded
    assert "119. real 119" in guarded
    assert "0. real 0 " not in guarded


@pytest.mark.parametrize("budget", [0, 2_000, 10_000])
def test_the_guard_is_idempotent(budget):
    summary = _runaway_summary()
    once = _guard_summary_size(summary, budget)
    assert _guard_summary_size(once, budget) == once
