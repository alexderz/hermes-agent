"""Wave 3B-2: the opt-in 3-tier compaction summary (``compression.tiered_summary``).

The stored summary keeps one ``_compressed_summary`` row at the head of the prefix. With the flag on it holds
three tiers: an LLM-authored Working State that is rewritten every compaction, a code-managed dated
``## Milestone Ledger`` that only ever grows at the tail, and the cumulative retrieval map. With the flag off
every path below is bypassed, so the flat summary is byte-identical.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch

import pytest

from agent.context_compressor import (
    COMPRESSED_SUMMARY_METADATA_KEY,
    SUMMARY_PREFIX,
    ContextCompressor,
    _HISTORICAL_TASK_SECTION_RE,
    _LEAN_ANCHOR_HEADING,
    _LEAN_RECOVERY_HEADING,
    _LEAN_USER_MESSAGES_HEADING,
    _TIERED_HARD_CHARS,
    _TIERED_LEDGER_MAX_CHARS,
    _TIERED_LEDGER_MAX_LINES,
    _TIERED_LEDGER_TAIL_LINES,
    _TIERED_MILESTONE_HEADING,
    _TIERED_NEW_MILESTONES_HEADING,
    _TIERED_SOFT_CHARS,
    _block_heading_body,
    _column0_headings,
    _extract_lean_sections,
    _guard_summary_size,
    _merge_milestone_lines,
    _milestone_lines,
    _split_lean_sections,
    _summary_size_caps,
)
from agent.context_compressor import (
    HISTORICAL_TASK_HEADING as TASK_HEADING,
    _ANCHOR_NOTE,
    _USER_MESSAGES_NOTE,
)
from agent.conversation_compression import (
    _restore_compressor_attempt_state,
    _snapshot_compressor_attempt_state,
)

MECHANICAL = (_LEAN_ANCHOR_HEADING, _LEAN_USER_MESSAGES_HEADING, _LEAN_RECOVERY_HEADING)
EXTRA = frozenset({_TIERED_MILESTONE_HEADING})
DAY = "2026-12-06"


def _compressor(*, tiered: bool = True, tail_mode: str = "lean") -> ContextCompressor:
    with patch("agent.context_compressor.get_model_context_length", return_value=100_000):
        compressor = ContextCompressor(model="test/model", quiet_mode=True, tiered_summary=tiered,
                                       tail_mode=tail_mode)
        _ = compressor.context_length
    compressor._session_id = "sess-tiered"
    return compressor


def _turns(*contents):
    turns = []
    for content in contents:
        turns.append({"role": "user", "content": content})
        turns.append({"role": "assistant", "content": "noted"})
    return turns


def _reply(*milestones: str, goal: str = "Ship the tiered summary.") -> str:
    return (
        f"{TASK_HEADING}\nUser asked: keep going.\n\n"
        f"## Goal\n{goal}\n\n"
        "## Active State\nWorking tree clean.\n\n"
        "## Active Files & Paths\n- agent/context_compressor.py\n\n"
        f"{_TIERED_NEW_MILESTONES_HEADING}\n"
        + "\n".join(milestones)
        + "\n"
    )


def _ledger(summary: str) -> list[str]:
    return _milestone_lines(_extract_lean_sections(summary, EXTRA).get(_TIERED_MILESTONE_HEADING, ""))


def _previous_block(prompt: str) -> str:
    """The ``PREVIOUS SUMMARY`` region of a captured iterative prompt, up to the new turns."""
    return prompt.split("PREVIOUS SUMMARY:", 1)[1].split("NEW TURNS TO INCORPORATE:", 1)[0]


def _flat_reply(goal: str = "Ship the flat summary.") -> str:
    """A summarizer reply in the flat template's shape (no tiered headings)."""
    return (
        f"{TASK_HEADING}\nUser asked: keep going.\n\n"
        f"## Goal\n{goal}\n\n"
        "## Completed Actions\n1. READ config.py — found the flag [tool: read_file]\n\n"
        "## Active State\nWorking tree clean.\n"
    )


def _run(compressor: ContextCompressor, turns, reply: str, *, seen: list | None = None) -> str:
    def fake_summary(messages, _started):
        if seen is not None:
            seen.append("\n".join(message.get("content") or "" for message in messages))
        return reply

    with patch.object(compressor, "_call_summary_llm", side_effect=fake_summary):
        return compressor._generate_summary(turns) or ""


# ── flag off: byte-identical flat behaviour ─────────────────────────────────


def test_default_flag_is_off_and_reaches_the_compressor() -> None:
    from hermes_cli.config import DEFAULT_CONFIG

    assert DEFAULT_CONFIG["compression"]["tiered_summary"] is False
    default_compressor = _compressor(tiered=False)
    assert default_compressor.tiered_summary is False
    assert default_compressor._tiered_active() is False
    assert _compressor(tiered=True).tiered_summary is True


def test_flag_off_keeps_the_flat_summary_byte_identical() -> None:
    """A default compressor and an explicit-off one produce the same prompt and the same stored summary."""
    default = _compressor(tiered=False)
    explicit = _compressor(tiered=False)
    assert default.tiered_summary is False
    assert explicit.tiered_summary is False

    flat_prompts: list[list[str]] = [[], []]
    flat_outputs = [
        _run(default, _turns("first ask"), _flat_reply("Flat."), seen=flat_prompts[0]),
        _run(default, _turns("second ask"), _flat_reply("Flat again."), seen=flat_prompts[1]),
    ]
    explicit_prompts: list[list[str]] = [[], []]
    explicit_outputs = [
        _run(explicit, _turns("first ask"), _flat_reply("Flat."), seen=explicit_prompts[0]),
        _run(explicit, _turns("second ask"), _flat_reply("Flat again."), seen=explicit_prompts[1]),
    ]

    assert flat_prompts == explicit_prompts
    assert flat_outputs == explicit_outputs
    # The flat layout keeps its cumulative wording and never grows a ledger.
    assert "PRESERVE all existing information" in flat_prompts[1][0]
    assert "continue numbering" in flat_prompts[1][0]
    assert "## Completed Actions" in flat_prompts[0][0]
    assert _TIERED_MILESTONE_HEADING not in flat_outputs[1]
    assert _TIERED_NEW_MILESTONES_HEADING not in flat_outputs[1]


def test_flag_off_ignores_the_milestone_helpers_entirely() -> None:
    compressor = _compressor(tiered=False)

    def boom(_summary):
        raise AssertionError("tiered path must not run with the flag off")

    with patch.object(compressor, "_apply_tiered_milestones", side_effect=boom):
        summary = _run(compressor, _turns("ask"), _flat_reply())

    assert "## Completed Actions" in summary  # the flat template's section, untouched
    assert compressor._carried_milestone_lines() == []


# ── config plumbing ─────────────────────────────────────────────────────────


def test_config_flag_reaches_the_compressor_through_the_loader() -> None:
    from agent.agent_init import _build_context_engine, _parse_compression_config

    agent = SimpleNamespace(
        model="m", provider="openrouter", api_mode="chat_completions", quiet_mode=True,
        base_url="", api_key="", session_id="s", context_compressor=None, max_tokens=None,
    )
    assert _parse_compression_config(agent, {"compression": {}}).tiered_summary is False

    cfg = {"compression": {"tiered_summary": True}}
    settings = _parse_compression_config(agent, cfg)
    assert settings.tiered_summary is True

    captured: dict = {}

    class _Recorder:
        def __init__(self, **kwargs):
            captured.update(kwargs)
            self.prepared_compaction = None

        def bind_session_state(self, **_kwargs):
            pass

    with patch("agent.agent_init.ContextCompressor", _Recorder):
        _build_context_engine(agent, cfg, settings, [], None, None, None)

    assert captured["tiered_summary"] is True
    assert captured["tail_mode"] == "lean"


def test_tiered_layout_requires_the_lean_tail_mode() -> None:
    """The ledger sits beside the cumulative sections only the lean layout builds; legacy stays flat."""
    legacy = _compressor(tiered=True, tail_mode="legacy")
    assert legacy.tiered_summary is True
    assert legacy._tiered_active() is False

    seen: list[str] = []
    _run(legacy, _turns("first ask"), _flat_reply())
    _run(legacy, _turns("second ask"), _flat_reply(), seen=seen)
    assert "PRESERVE all existing information" in seen[0]
    assert _TIERED_MILESTONE_HEADING not in legacy._carried_lean_sections()
    assert legacy._carried_milestone_lines() == []


# ── 12-epoch ledger ─────────────────────────────────────────────────────────


def test_twelve_epochs_keep_one_chronological_deduplicated_ledger() -> None:
    compressor = _compressor()
    seen: list[str] = []
    emitted: list[str] = []

    for epoch in range(1, 13):
        date = f"2026-12-{epoch:02d}"
        new = [
            f"- {date} · epoch {epoch} · landed slice {epoch}a · [src/ep{epoch}_a.py]",
            f"- {date} · epoch {epoch} · landed slice {epoch}b · [src/ep{epoch}_b.py]",
            f"- {date} · epoch {epoch} · landed slice {epoch}c · [src/ep{epoch}_c.py]",
        ]
        emitted.extend(new)
        reply = _reply(*new)
        if epoch > 1:
            # A model re-emitting the previous epoch's first entry must not duplicate it.
            reply = _reply(emitted[-4], *new)
        summary = _run(compressor, _turns(f"epoch {epoch} work"), reply, seen=seen)

    ledger = _ledger(summary)
    assert ledger == emitted, "one entry per outcome, in the order the epochs produced them"
    assert len(ledger) == 36
    # Chronological: dates never go backwards.
    dates = [line.split(" · ", 1)[0].removeprefix("- ") for line in ledger]
    assert dates == sorted(dates)

    # Every iterative prompt: the previous summary is stripped of the ledger and the mechanical sections,
    # and only a short read-only tail is shown.
    for prompt in seen[1:]:
        previous = _previous_block(prompt)
        assert _TIERED_MILESTONE_HEADING not in previous
        for heading in MECHANICAL:
            assert heading not in previous
        tail_start = previous.index("RECENT MILESTONE LEDGER TAIL")
        tail_lines = [line for line in previous[tail_start:].splitlines() if line.startswith("- ")]
        assert 0 < len(tail_lines) <= _TIERED_LEDGER_TAIL_LINES
        # The rewrite instruction replaces the additive wording.
        assert "REWRITE the summary from scratch" in prompt
        assert "PRESERVE all existing information" not in prompt
        assert "continue numbering" not in prompt


@pytest.mark.parametrize("padding", [0, 400])
def test_ledger_caps_at_its_line_and_char_budgets_dropping_oldest(padding: int) -> None:
    compressor = _compressor()
    epochs = 60 if padding == 0 else 20
    for epoch in range(epochs):
        date = f"2026-{(epoch // 28) + 1:02d}-{(epoch % 28) + 1:02d}"
        lines = [
            f"- {date} · epoch {epoch} · outcome {slot} " + ("x" * padding) + f" · [anchor-{epoch}-{slot}]"
            for slot in range(3)
        ]
        summary = _run(compressor, _turns(f"epoch {epoch}"), _reply(*lines))

    ledger = _ledger(summary)
    assert len(ledger) <= _TIERED_LEDGER_MAX_LINES
    assert len("\n".join(ledger)) <= _TIERED_LEDGER_MAX_CHARS
    # Newest kept, oldest dropped first.
    assert f"epoch {epochs - 1}" in ledger[-1]
    assert "epoch 0 " not in ledger[0]


# ── fences ──────────────────────────────────────────────────────────────────


def test_backtick_and_tilde_fences_never_corrupt_milestone_parsing() -> None:
    compressor = _compressor()
    reply = (
        f"{TASK_HEADING}\nUser asked: keep going.\n\n"
        "## Goal\nShip it.\n\n"
        "```markdown\n"
        f"{_TIERED_NEW_MILESTONES_HEADING}\n- 2026-01-01 · fake · backtick · [nope]\n"
        "```\n\n"
        "~~~\n"
        f"{_TIERED_MILESTONE_HEADING}\n- 2026-01-02 · fake · tilde · [nope]\n"
        "```\n"
        "~~~\n\n"
        f"{_TIERED_NEW_MILESTONES_HEADING}\n"
        "- 2026-12-06 · real · first · [src/real_one.py]\n"
        "- 2026-12-06 · real · second · [src/real_two.py]\n"
    )
    summary = _run(compressor, _turns("ask"), reply)

    ledger = _ledger(summary)
    assert ledger == [
        "- 2026-12-06 · real · first · [src/real_one.py]",
        "- 2026-12-06 · real · second · [src/real_two.py]",
    ]
    # Both fenced copies stay in the Working State as prose, with their fences intact.
    assert "```markdown" in summary and "~~~" in summary
    assert "backtick" in summary and "tilde" in summary
    # The fenced copy is prose, never a section: the iterative base carries no real ledger heading.
    assert _TIERED_MILESTONE_HEADING not in _column0_headings(compressor._previous_summary or "")


# ── size guard ──────────────────────────────────────────────────────────────


def _runaway_tiered(*, ledger_lines: int = 40, tier1_lines: int = 20) -> str:
    ledger = "\n".join(
        f"- 2026-12-01 · arc {n} · outcome " + "l" * 900 for n in range(ledger_lines)
    )
    tier1 = "\n".join("- state line " + "s" * 900 for _ in range(tier1_lines))
    users = "\n\n".join("> ask-" + str(n) + " " + "u" * 3_000 for n in range(20))
    anchors = "\n".join("files: " + ", ".join(f"src/pkg/mod_{n}_{m}.py" for m in range(20)) for n in range(10))
    return (
        f"{SUMMARY_PREFIX}\n"
        f"{TASK_HEADING}\nKeep the tiered snapshot.\n\n"
        f"## Goal\nShip it.\n\n"
        "## Active State\n"
        f"{tier1}\n\n"
        f"{_TIERED_MILESTONE_HEADING}\n{ledger}\n\n"
        f"{_LEAN_ANCHOR_HEADING}\n{anchors}{_ANCHOR_NOTE}\n\n"
        f"{_LEAN_USER_MESSAGES_HEADING}\n{users}{_USER_MESSAGES_NOTE}\n\n"
        f"{_LEAN_RECOVERY_HEADING}\nThe 400 compacted message(s) remain fully preserved in session history."
    )


def test_tiered_size_caps_are_fixed() -> None:
    assert _summary_size_caps(10_000, tiered=True) == (_TIERED_SOFT_CHARS, _TIERED_HARD_CHARS)
    assert (_TIERED_SOFT_CHARS, _TIERED_HARD_CHARS) == (28_000, 38_000)


def test_guard_bounds_a_runaway_tiered_summary_and_keeps_every_contract_section() -> None:
    summary = _runaway_tiered()
    assert len(summary) > 100_000

    guarded = _guard_summary_size(summary, 10_000, tiered=True)

    assert len(guarded) <= _TIERED_HARD_CHARS
    assert guarded.startswith(SUMMARY_PREFIX)
    assert _HISTORICAL_TASK_SECTION_RE.search(guarded) is not None
    assert "Keep the tiered snapshot." in guarded
    assert ContextCompressor.classify_summary_content(guarded) is not None
    assert _LEAN_RECOVERY_HEADING in guarded and "session_search" in guarded
    # The ledger is trimmed oldest-first but never emptied.
    ledger = _ledger(guarded)
    assert len(ledger) >= 20
    assert "arc 39" in guarded
    assert "arc 0 " not in guarded
    # The quota-bearing sections stay parseable.
    sections = _extract_lean_sections(guarded)
    assert _LEAN_ANCHOR_HEADING in sections and _LEAN_USER_MESSAGES_HEADING in sections


def test_guard_bounds_a_single_line_runaway_through_generate_summary() -> None:
    compressor = _compressor()
    runaway = (
        f"{TASK_HEADING}\nUser asked: keep going.\n\n"
        "## Goal\n" + ("g" * 60_000) + "\n\n"
        f"{_TIERED_NEW_MILESTONES_HEADING}\n- 2026-12-06 · runaway · one line · " + ("y" * 60_000) + "\n"
    )

    summary = _run(compressor, _turns("do the big thing"), runaway)

    assert len(summary) <= _TIERED_HARD_CHARS
    assert summary.startswith(SUMMARY_PREFIX)
    assert _HISTORICAL_TASK_SECTION_RE.search(summary) is not None
    assert ContextCompressor.classify_summary_content(summary) is not None
    assert _LEAN_RECOVERY_HEADING in summary
    assert _ledger(summary), "the ledger never disappears entirely"


# ── lifecycle ───────────────────────────────────────────────────────────────


def _seed_ledger(compressor: ContextCompressor, *lines: str) -> None:
    body = "\n".join(lines)
    compressor._record_summary_success(f"## Goal\nSeed.\n\n{_TIERED_MILESTONE_HEADING}\n{body}")


def test_fallback_keeps_the_carried_ledger_and_advances_the_sequence() -> None:
    compressor = _compressor()
    _seed_ledger(
        compressor,
        "- 2026-12-06 · earlier · first outcome · [a]",
        "- 2026-12-06 · earlier · second outcome · [b]",
    )
    seq = compressor._summary_success_seq

    fallback = compressor._fallback_summary_for_window({}, _turns("something broke"), 12, False)

    assert _TIERED_MILESTONE_HEADING in fallback
    assert _ledger(fallback) == [
        "- 2026-12-06 · earlier · first outcome · [a]",
        "- 2026-12-06 · earlier · second outcome · [b]",
    ]
    # A fallback epoch publishes like a real summary: sequence advanced, previous stripped, ledger carried.
    assert compressor._summary_success_seq == seq + 1
    assert _TIERED_MILESTONE_HEADING not in (compressor._previous_summary or "")
    assert len(compressor._carried_milestone_lines()) == 2
    assert len(fallback) <= _TIERED_HARD_CHARS


def test_an_epoch_without_new_milestones_keeps_the_carried_ledger() -> None:
    """A trivial turn (nothing worth recording) must not drop the dated history."""
    compressor = _compressor()
    _seed_ledger(compressor, "- 2026-12-06 · earlier · kept outcome · [kept]")

    reply = (
        f"{TASK_HEADING}\nUser asked: keep going.\n\n"
        "## Goal\nNothing new.\n\n"
        "## New Milestones\n"
    )
    summary = _run(compressor, _turns("just checking in"), reply)

    assert _ledger(summary) == ["- 2026-12-06 · earlier · kept outcome · [kept]"]
    assert compressor._carried_milestone_lines() == ["- 2026-12-06 · earlier · kept outcome · [kept]"]


def test_session_reset_forgets_the_ledger() -> None:
    compressor = _compressor()
    _seed_ledger(compressor, "- 2026-12-06 · earlier · kept outcome · [kept]")
    assert compressor._carried_milestone_lines()

    compressor._reset_session_compaction_state()

    assert compressor._carried_milestone_lines() == []
    assert compressor._carried_lean_sections() == {}


def test_attempt_state_allow_list_covers_the_carried_ledger() -> None:
    """The ledger rides in the carried-sections dict, which the rollback allow-list already snapshots."""
    from agent.conversation_compression import _COMPRESSOR_ATTEMPT_STATE_FIELDS

    assert "_carried_lean_sections_state" in _COMPRESSOR_ATTEMPT_STATE_FIELDS
    assert "_summary_success_seq" in _COMPRESSOR_ATTEMPT_STATE_FIELDS


def test_attempt_rollback_restores_the_carried_ledger() -> None:
    compressor = _compressor()
    _seed_ledger(compressor, "- 2026-12-06 · before · kept outcome · [old]")
    snapshot = _snapshot_compressor_attempt_state(compressor)

    _seed_ledger(compressor, "- 2026-12-06 · after · speculative outcome · [new]")
    assert "speculative" in compressor._carried_lean_sections()[_TIERED_MILESTONE_HEADING]

    _restore_compressor_attempt_state(compressor, snapshot)

    ledger = compressor._carried_milestone_lines()
    assert ledger == ["- 2026-12-06 · before · kept outcome · [old]"]
    assert "speculative" not in " ".join(ledger)


def test_handoff_scan_recovers_a_stored_tiered_summary() -> None:
    """A resumed session rebuilds the ledger from the summary row already in the transcript."""
    stored_summary = (
        f"{SUMMARY_PREFIX}\n{TASK_HEADING}\nUser asked: keep going.\n\n"
        f"## Goal\nShip.\n\n"
        f"{_TIERED_MILESTONE_HEADING}\n- 2026-12-06 · stored · recovered outcome · [path/file.py]\n\n"
        f"{_LEAN_ANCHOR_HEADING}\nfiles: src/recovered.py{_ANCHOR_NOTE}\n\n"
        f"{_LEAN_RECOVERY_HEADING}\nrecover with session_search."
    )

    fresh = _compressor()
    messages = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "hello"},
        {"role": "assistant", "content": "hi"},
        {"role": "user", "content": stored_summary, COMPRESSED_SUMMARY_METADATA_KEY: True},
        {"role": "user", "content": "new ask"},
        {"role": "assistant", "content": "ok"},
    ]

    scan = fresh._scan_window_handoffs(messages, 0, 4, messages[:4])

    assert _TIERED_MILESTONE_HEADING not in (fresh._previous_summary or "")
    assert "recovered outcome" in fresh._carried_lean_sections()[_TIERED_MILESTONE_HEADING]
    assert "src/recovered.py" in fresh._carried_lean_sections()[_LEAN_ANCHOR_HEADING]
    assert scan.turns_to_summarize, "the window is still summarizable"


def test_prepared_summary_adoption_merges_the_ledger_monotonically() -> None:
    from agent.prepared_compaction import (
        _SUMMARY_CALL_STATE,
        PreparedSummary,
        _worker_copy,
        adopt,
    )

    live = _compressor()
    _seed_ledger(
        live,
        "- 2026-12-06 · live · shared outcome · [same]",
        "- 2026-12-06 · live · live-only outcome · [live]",
    )
    live_seq = live._summary_success_seq

    worker = _worker_copy(live)
    _seed_ledger(
        worker,
        "- 2026-12-05 · pass · shared outcome · [same]",
        "- 2026-12-06 · pass · pass-only outcome · [pass]",
    )
    prepared = PreparedSummary(
        "sess-tiered", 0, 1, (), f"{SUMMARY_PREFIX}\n{worker._previous_summary}", worker._previous_summary,
        call_state={name: getattr(worker, name, None) for name in _SUMMARY_CALL_STATE}, base_seq=live_seq - 1,
    )

    adopt(live, prepared)

    ledger = live._carried_milestone_lines()
    joined = "\n".join(ledger)
    assert ledger.count("- 2026-12-05 · pass · shared outcome · [same]") == 1
    assert "pass-only" in joined and "live-only" in joined
    # The pass planned before the newer live compaction, so its entries are the older end of the ledger.
    assert joined.index("pass-only") < joined.index("live-only")


# ── pure ledger helpers ─────────────────────────────────────────────────────


def test_merge_dedupes_on_the_full_line_and_the_date_prefix_key() -> None:
    prior = ["- 2026-12-06 · release · cut the tag · [v1]"]
    fresh = [
        "- 2026-12-06 · release · cut the tag · [v1]",          # exact repeat
        "- 2026-12-06 · release · cut the tag · [v1-extra]",    # same date + opening words
        "- 2026-12-07 · release · cut the tag · [v2]",          # different date: a new milestone
    ]

    assert _merge_milestone_lines(prior, fresh) == [
        "- 2026-12-06 · release · cut the tag · [v1]",
        "- 2026-12-07 · release · cut the tag · [v2]",
    ]


def test_ledger_sits_between_the_working_state_and_the_retrieval_map() -> None:
    compressor = _compressor()
    summary = _run(compressor, _turns("touch src/a.py #123"), _reply("- 2026-12-06 · x · y · [src/a.py]"))

    headings = [_block_heading_body(block)[0] for block in _split_lean_sections(summary)]
    assert headings.index(TASK_HEADING) < headings.index("## Goal")
    assert headings.index("## Goal") < headings.index(_TIERED_MILESTONE_HEADING)
    assert headings.index(_TIERED_MILESTONE_HEADING) < headings.index(_LEAN_ANCHOR_HEADING)
    assert headings.index(_LEAN_ANCHOR_HEADING) < headings.index(_LEAN_USER_MESSAGES_HEADING)
    assert headings.index(_LEAN_USER_MESSAGES_HEADING) < headings.index(_LEAN_RECOVERY_HEADING)
