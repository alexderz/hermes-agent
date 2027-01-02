"""A2-a: the mechanical sections are cumulative across compaction epochs, and a runaway summary is bounded
deterministically without corrupting the sections the transcript contract reads."""

from __future__ import annotations

from unittest.mock import patch

import pytest

from agent.compaction.context_compressor import (
    SUMMARY_PREFIX,
    ContextCompressor,
    _ANCHOR_NOTE,
    _HISTORICAL_TASK_SECTION_RE,
    _LEAN_ANCHOR_HEADING,
    _LEAN_RECOVERY_HEADING,
    _LEAN_SESSION_LOG_HEADING,
    _LEAN_USER_MESSAGES_HEADING,
    _USER_MESSAGES_NOTE,
    _column0_headings,
    _extract_lean_sections,
    _guard_summary_size,
    _merge_anchor_sections,
    _section_body_for,
    _split_lean_sections,
    _summary_size_caps,
)
from agent.compaction.context_compressor import HISTORICAL_TASK_HEADING

MECHANICAL = (_LEAN_ANCHOR_HEADING, _LEAN_USER_MESSAGES_HEADING, _LEAN_RECOVERY_HEADING)


def _compressor():
    with patch("agent.compaction.context_compressor.get_model_context_length", return_value=100_000):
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

    def fake_summary(messages, _started, *_args):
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
    from agent.compaction.modes.prepared import PreparedSummary, _worker_copy, adopt
    from agent.compaction.modes.summary_call_state import SummaryCallState

    compressor = _compressor()
    worker = _worker_copy(compressor)
    worker._record_summary_success(
        f"## Goal\nPrepared prose.\n\n{_LEAN_ANCHOR_HEADING}\nPRs/issues: #111{_ANCHOR_NOTE}")
    prepared = PreparedSummary(
        "sess-cumulative", 0, 1, (), f"{SUMMARY_PREFIX}\n{worker._previous_summary}", worker._previous_summary,
        call_state=SummaryCallState.of(worker),
        carried_lean_sections=dict(worker._carried_lean_sections()))

    adopt(compressor, prepared)

    assert "#111" in compressor._carried_lean_sections()[_LEAN_ANCHOR_HEADING]
    merged = compressor._augment_summary_lean("## Goal\nNext.\n", _turns("next ask"))
    assert "#111" in _section(merged, _LEAN_ANCHOR_HEADING)


def test_three_epochs_keep_the_first_epoch_anchors_and_order_the_user_quotes():
    compressor = _compressor()

    def fake_summary(messages, _started, *_args):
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

def _runaway_summary(*, user_blocks=21, log_lines=100, anchor_lines=10):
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
    assert (small_soft, small_hard) == (36_000, 56_000)
    assert (large_soft, large_hard) == (64_000, 92_000)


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

    assert len(guarded) <= 92_000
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
    soft, hard = _summary_size_caps(10_000)
    summary = (
        "## Goal\nKeep the plan.\n\n"
        f"{_LEAN_USER_MESSAGES_HEADING}\n"
        + "\n\n".join("> ask-" + str(n) + " " + "u" * 3_000 for n in range(20))
        + f"{_USER_MESSAGES_NOTE}\n\n"
        f"{_LEAN_SESSION_LOG_HEADING}\n" + "\n".join(f"- line {n} " + "l" * 900 for n in range(20))
        + f"\n\n{_LEAN_RECOVERY_HEADING}\nrecover with session_search."
    )
    assert soft < len(summary) <= hard

    guarded = _guard_summary_size(summary, 10_000)

    # Trimming the quoted messages alone dropped it under the soft bound: the session log is untouched.
    assert len(guarded) <= soft
    assert "- line 0 " in guarded and "- line 19" in guarded
    quotes = _extract_lean_sections(guarded)[_LEAN_USER_MESSAGES_HEADING]
    assert "ask-0 " in quotes and "ask-19 " not in quotes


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


# ── Round-1 review regressions ──────────────────────────────────────────────

def test_anchor_index_survives_epochs_with_an_over_budget_carried_files_line():
    """A carried category larger than the whole budget used to end the render loop and return ""."""
    compressor = _compressor()
    # This carried files: line alone is far longer than the 7 KB anchor budget.
    congested = ", ".join(f"legacy/pkg{n}/module_{n}.py" for n in range(400))
    compressor._record_summary_success(
        f"## Goal\nSeed.\n\n{_LEAN_ANCHOR_HEADING}\nfiles: {congested}{_ANCHOR_NOTE}")

    def fake_summary(messages, _started, *_args):
        return "## Goal\nBody.\n"

    anchors = ""
    with patch.object(compressor, "_call_summary_llm", side_effect=fake_summary):
        for epoch in range(6):
            paths = " ".join(f"src/epoch{epoch}/mod_{n}.py" for n in range(60))
            summary = compressor._generate_summary(_turns(f"epoch {epoch} touched {paths}")) or ""
            anchors = _section(summary, _LEAN_ANCHOR_HEADING)
            assert anchors.strip(), f"anchor section vanished at epoch {epoch}"
            assert f"src/epoch{epoch}/mod_0.py" in anchors
            carried = compressor._carried_lean_sections().get(_LEAN_ANCHOR_HEADING, "")
            assert f"src/epoch{epoch}/mod_0.py" in carried

    # Newest epoch kept, oldest rotated out, and the section stays bounded.
    assert "src/epoch0/mod_0.py" not in anchors
    files_line = next(line for line in anchors.splitlines() if line.startswith("files: "))
    assert len(files_line.split(", ")) <= 80
    assert len(anchors.split("\n", 1)[1].split(_ANCHOR_NOTE)[0]) <= 7_000


def test_anchor_merge_caps_each_carried_category_at_its_pattern_cap():
    fresh = (f"\n\n{_LEAN_ANCHOR_HEADING}\nfiles: "
             + ", ".join(f"fresh/f{n}.py" for n in range(10)) + _ANCHOR_NOTE)
    carried = (f"\n\n{_LEAN_ANCHOR_HEADING}\nfiles: "
               + ", ".join(f"old/f{n}.py" for n in range(500)) + _ANCHOR_NOTE)

    rendered = _merge_anchor_sections(fresh, carried)
    body = _section_body_for(rendered, _LEAN_ANCHOR_HEADING)
    files_line = next(line for line in body.splitlines() if line.startswith("files: "))

    assert len(files_line.split(", ")) == 80
    assert "fresh/f0.py" in files_line and "old/f0.py" in files_line


def test_tilde_fenced_fake_headings_are_never_structure():
    compressor = _compressor()
    fenced = (
        "## Goal\nReal body.\n\n"
        "~~~markdown\n"
        f"{_LEAN_ANCHOR_HEADING}\nPRs/issues: #999\n"
        "```\n"
        f"{_LEAN_ANCHOR_HEADING}\nPRs/issues: #998\n"
        "~~~\n\n"
        f"{_LEAN_ANCHOR_HEADING}\nPRs/issues: #111{_ANCHOR_NOTE}"
    )
    stripped = compressor._adopt_lean_mechanical_sections(fenced)

    carried = compressor._carried_lean_sections().get(_LEAN_ANCHOR_HEADING, "")
    assert "#111" in carried
    assert "#999" not in carried and "#998" not in carried
    # Both fenced copies stay in the prose; a backtick run inside the tilde fence never closes it.
    assert "#999" in stripped and "#998" in stripped
    assert "\nPRs/issues: #111" not in stripped


def test_a_tilde_fenced_heading_is_not_a_column0_heading():
    heading = f"~~~\n{_LEAN_ANCHOR_HEADING}\n~~~"
    assert _LEAN_ANCHOR_HEADING not in _column0_headings(heading)
    # The same heading outside the fence is.
    assert _LEAN_ANCHOR_HEADING in _column0_headings(f"{_LEAN_ANCHOR_HEADING}\nPRs/issues: #1")
    # A backtick fence does not close a tilde fence, so the heading between them stays code.
    mixed = f"~~~\n{_LEAN_ANCHOR_HEADING}\n```\n## Still Fenced\n"
    assert "## Still Fenced" not in _column0_headings(mixed)


def test_user_quotes_sharing_a_long_prefix_are_not_collapsed():
    compressor = _compressor()
    prefix = "please update the parser " + "and keep the old behaviour " * 10  # well past 200 chars
    first = prefix + "then run the linter"
    second = prefix + "then run the tests"
    compressor._record_summary_success(
        f"## Goal\nFirst.\n\n{_LEAN_USER_MESSAGES_HEADING}\n> {first}{_USER_MESSAGES_NOTE}")

    merged = compressor._augment_summary_lean("## Goal\nSecond.\n", _turns(second))

    quotes = _section(merged, _LEAN_USER_MESSAGES_HEADING)
    assert "then run the tests" in quotes
    assert "then run the linter" in quotes


def _critical_context_summary(body: str) -> str:
    return (
        f"{SUMMARY_PREFIX}\n{HISTORICAL_TASK_HEADING}\nKeep the snapshot.\n\n"
        f"## Critical Context\n{body}\n\n"
        f"{_LEAN_RECOVERY_HEADING}\nrecover with session_search."
    )


def test_the_guard_squeezes_critical_context_and_keeps_the_protected_sections():
    body = "\n".join(f"- critical line {n} " + "c" * 1_000 for n in range(120))
    summary = _critical_context_summary(body)
    hard = _summary_size_caps(10_000)[1]
    assert len(summary) > hard

    guarded = _guard_summary_size(summary, 10_000)

    assert len(guarded) <= hard
    assert guarded.startswith(SUMMARY_PREFIX)
    assert _HISTORICAL_TASK_SECTION_RE.search(guarded) is not None
    assert "Keep the snapshot." in guarded
    assert ContextCompressor.classify_summary_content(guarded) is not None
    assert _LEAN_RECOVERY_HEADING in guarded and "session_search" in guarded
    # Head and tail survive the squeeze, and the elided middle is marked.
    assert "critical line 0" in guarded and "critical line 119" in guarded
    assert "character(s) elided by the summary size guard" in guarded
    assert _guard_summary_size(guarded, 10_000) == guarded


def test_the_guard_squeezes_a_single_very_long_line():
    summary = _critical_context_summary("z" * 200_000)
    hard = _summary_size_caps(10_000)[1]

    guarded = _guard_summary_size(summary, 10_000)

    assert len(guarded) <= hard
    assert "character(s) elided by the summary size guard" in guarded
    assert guarded.startswith(SUMMARY_PREFIX)
    assert _HISTORICAL_TASK_SECTION_RE.search(guarded) is not None
    assert _LEAN_RECOVERY_HEADING in guarded
    assert _guard_summary_size(guarded, 10_000) == guarded


def test_the_guard_keeps_the_legacy_task_snapshot_heading():
    summary = (
        f"{SUMMARY_PREFIX}\n## Active Task\nUser asked: keep me.\n\n"
        "## Critical Context\n" + "\n".join(f"- c{n} " + "c" * 900 for n in range(120))
        + f"\n\n{_LEAN_RECOVERY_HEADING}\nrecover."
    )
    assert len(summary) > _summary_size_caps(10_000)[1]

    guarded = _guard_summary_size(summary, 10_000)

    assert "## Active Task" in guarded and "keep me." in guarded
    assert _HISTORICAL_TASK_SECTION_RE.search(guarded) is not None
    assert len(guarded) <= _summary_size_caps(10_000)[1]


def test_history_headings_match_case_and_qualifier_variants():
    soft, hard = _summary_size_caps(10_000)
    summary = (
        "## Goal\nKeep.\n\n"
        "## detailed session log\n"
        + "\n".join(f"- old {n} " + "l" * 900 for n in range(45))
        + "\n\n## completed actions (oldest first)\n"
        + "\n".join(f"{n}. done {n} " + "a" * 900 for n in range(30))
        + f"\n\n{_LEAN_RECOVERY_HEADING}\nrecover with session_search."
    )
    assert soft < len(summary) <= hard

    guarded = _guard_summary_size(summary, 10_000)

    assert len(guarded) <= soft
    assert "- old 44" in guarded and "- old 0 " not in guarded
    assert "29. done 29" in guarded


def test_the_completed_actions_variant_is_trimmed_even_when_the_log_is_short():
    soft, _hard = _summary_size_caps(2_000)
    summary = (
        "## Goal\nKeep.\n\n"
        "## detailed session log\n- one line\n\n"
        "## Completed Actions (oldest first)\n"
        + "\n".join(f"{n}. action {n} " + "a" * 900 for n in range(70))
        + f"\n\n{_LEAN_RECOVERY_HEADING}\nrecover."
    )
    assert len(summary) > soft

    guarded = _guard_summary_size(summary, 2_000)

    assert len(guarded) <= soft
    assert "69. action 69" in guarded and "0. action 0 " not in guarded


def test_the_10k_budget_trims_100kb_to_hard_80kb_to_soft_and_keeps_30kb():
    soft, hard = _summary_size_caps(10_000)
    assert (soft, hard) == (64_000, 92_000)

    # 100 KB: over the hard bound, squeezed by the catch-all on its ## Critical Context body.
    big = _critical_context_summary("\n".join(f"- line {n} " + "b" * 900 for n in range(110)))
    assert len(big) > hard
    assert len(_guard_summary_size(big, 10_000)) <= hard

    # 80 KB: between soft and hard, trimmed by the soft-stage history trimmer.
    medium = (
        f"{SUMMARY_PREFIX}\n{HISTORICAL_TASK_HEADING}\nKeep.\n\n"
        f"{_LEAN_SESSION_LOG_HEADING}\n" + "\n".join(f"- log {n} " + "l" * 900 for n in range(80))
        + f"\n\n{_LEAN_RECOVERY_HEADING}\nrecover."
    )
    assert soft < len(medium) <= hard
    trimmed = _guard_summary_size(medium, 10_000)
    assert len(trimmed) <= soft
    assert "- log 79" in trimmed

    # A normal 30 KB summary is byte-identical.
    normal = "## Goal\n" + "n" * 30_000
    assert _guard_summary_size(normal, 10_000) == normal


def test_the_deterministic_fallback_carries_its_anchors_into_the_next_epoch():
    compressor = _compressor()

    compressor._fallback_summary_for_window(
        {}, _turns("please fix #451 in src/fallback_target.py"), 4, feasibility_skip=True)

    carried = compressor._carried_lean_sections()
    assert "#451" in carried.get(_LEAN_ANCHOR_HEADING, "")
    assert "src/fallback_target.py" in carried.get(_LEAN_ANCHOR_HEADING, "")
    assert "fix #451" in carried.get(_LEAN_USER_MESSAGES_HEADING, "")
    # The next epoch's summary still carries the fallback epoch's anchor.
    merged = compressor._augment_summary_lean("## Goal\nNext.\n", _turns("next ask"))
    assert "#451" in _section(merged, _LEAN_ANCHOR_HEADING)


def test_adopting_a_prepared_pass_merges_newer_carried_sections():
    from agent.compaction.modes.prepared import PreparedSummary, adopt

    compressor = _compressor()
    pass_state = f"PRs/issues: #222{_ANCHOR_NOTE}"
    prepared = PreparedSummary(
        "sess-cumulative", 0, 1, (), f"{SUMMARY_PREFIX}\nPrepared.", "Prepared.",
        call_state={"_carried_lean_sections_state": {_LEAN_ANCHOR_HEADING: pass_state}}, base_seq=0)
    # A newer compaction finished while the pass was in flight: it carries #333.
    compressor._record_summary_success(
        f"## Goal\nNewer.\n\n{_LEAN_ANCHOR_HEADING}\nPRs/issues: #333{_ANCHOR_NOTE}")

    adopt(compressor, prepared)

    carried = compressor._carried_lean_sections()[_LEAN_ANCHOR_HEADING]
    assert "#333" in carried and "#222" in carried
    assert carried.index("#333") < carried.index("#222")


# ── Round-2 review regressions ──────────────────────────────────────────────

def test_a_heading_less_single_long_line_keeps_its_head_and_tail():
    """Line 1 of a heading-less block is content: splitting it off left body ``""`` and stored the doc whole."""
    hard = _summary_size_caps(2_000)[1]
    tail = "\n".join(f"tail line {n}" for n in range(10))
    summary = (f"{SUMMARY_PREFIX}\n" + "h" * 150_000 + "\n" + tail
               + f"\n\n{_LEAN_RECOVERY_HEADING}\nrecover with session_search.")
    assert len(summary) > hard

    guarded = _guard_summary_size(summary, 2_000)

    assert len(guarded) <= hard
    assert guarded.startswith(SUMMARY_PREFIX)
    assert "h" * 1_000 in guarded
    for n in range(10):
        assert f"tail line {n}" in guarded
    assert "character(s) elided by the summary size guard" in guarded
    assert _guard_summary_size(guarded, 2_000) == guarded


def test_a_heading_less_multiline_prose_block_keeps_line_zero_and_the_tail():
    hard = _summary_size_caps(2_000)[1]
    lines = [f"prose line {n} " + "p" * 1_000 for n in range(181)]  # ~181 KB
    summary = "\n".join(lines)
    assert len(summary) > hard

    guarded = _guard_summary_size(summary, 2_000)

    assert len(guarded) <= hard
    assert guarded.startswith("prose line 0 ")
    assert "prose line 180" in guarded
    assert "character(s) elided by the summary size guard" in guarded


def test_a_heading_less_newline_free_block_is_squeezed_head_and_tail():
    hard = _summary_size_caps(2_000)[1]
    summary = "z" * 200_000

    guarded = _guard_summary_size(summary, 2_000)

    assert len(guarded) <= hard
    assert guarded.startswith("z") and guarded.endswith("z")
    assert "character(s) elided by the summary size guard" in guarded


def _generate_with_reply(reply: str) -> tuple[str, list[dict]]:
    """Drive the real ``_generate_summary`` entry point over four real user turns."""
    compressor = _compressor()
    turns = _turns("first ask", "second ask", "third ask", "fourth ask")
    assert compressor._compute_summary_budget(turns) == 2_000
    with patch.object(compressor, "_call_summary_llm", side_effect=lambda *_args: reply):
        return compressor._generate_summary(turns) or "", turns


def test_a_runaway_heading_less_reply_grounded_into_the_task_snapshot_still_bounds():
    hard = _summary_size_caps(2_000)[1]
    summary, _turns_used = _generate_with_reply("z" * 200_000)

    assert len(summary) <= hard
    assert summary.startswith(SUMMARY_PREFIX)
    section = _HISTORICAL_TASK_SECTION_RE.search(summary)
    assert section is not None
    assert "User asked (deterministic, from compacted turns):" in section.group(0)
    assert ContextCompressor.classify_summary_content(summary) == "standalone"
    assert _LEAN_RECOVERY_HEADING in summary


def test_a_runaway_headline_reply_keeps_the_snapshot_lines_and_recovery_footer():
    hard = _summary_size_caps(2_000)[1]
    summary, _turns_used = _generate_with_reply("HEADLINE-" + "x" * 120_000 + "\ntrailing prose")

    assert len(summary) <= hard
    assert summary.startswith(SUMMARY_PREFIX)
    assert "## Historical Task Snapshot" in summary
    section = _HISTORICAL_TASK_SECTION_RE.search(summary)
    assert section is not None
    assert "User asked (deterministic, from compacted turns):" in section.group(0)
    assert "Historical only; newer protected-tail messages after this summary win." in section.group(0)
    assert "HEADLINE-" in summary
    assert _LEAN_RECOVERY_HEADING in summary


def test_the_deterministic_fallback_advances_the_summary_success_sequence():
    """An in-flight prepared pass must see the fallback as a newer success, not overwrite its anchors."""
    compressor = _compressor()
    before = compressor._summary_success_seq

    compressor._fallback_summary_for_window(
        {}, _turns("please fix #451 in src/fallback_target.py"), 4, feasibility_skip=True)

    assert compressor._summary_success_seq == before + 1
