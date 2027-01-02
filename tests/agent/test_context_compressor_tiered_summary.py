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

from agent.compaction.context_compressor import (
    COMPRESSED_SUMMARY_METADATA_KEY,
    SUMMARY_PREFIX,
    ContextCompressor,
    _HISTORICAL_TASK_SECTION_RE,
    _LEAN_ANCHOR_HEADING,
    _LEAN_RECOVERY_HEADING,
    _LEAN_USER_MESSAGES_HEADING,
    _TIERED_ANCHOR_FLOOR_CHARS,
    _TIERED_HARD_CHARS,
    _TIERED_LEDGER_MAX_CHARS,
    _TIERED_LEDGER_MAX_LINES,
    _TIERED_LEDGER_TAIL_CHARS,
    _TIERED_LEDGER_TAIL_LINES,
    _TIERED_MILESTONE_HEADING,
    _TIERED_NEW_MILESTONES_HEADING,
    _TIERED_SOFT_CHARS,
    _TIERED_USER_MESSAGES_FLOOR_CHARS,
    _block_heading_body,
    _clamp_milestone_dates,
    _column0_headings,
    _extract_lean_sections,
    _guard_summary_size,
    _merge_milestone_lines,
    _milestone_lines,
    _split_lean_sections,
    _split_milestone_section,
    _summary_size_caps,
    _user_quote_blocks,
)
from agent.compaction.context_compressor import (
    HISTORICAL_TASK_HEADING as TASK_HEADING,
    _ANCHOR_NOTE,
    _USER_MESSAGES_NOTE,
)
from agent.compaction.conversation_compression import (
    _restore_compressor_attempt_state,
    _snapshot_compressor_attempt_state,
)

MECHANICAL = (_LEAN_ANCHOR_HEADING, _LEAN_USER_MESSAGES_HEADING, _LEAN_RECOVERY_HEADING)
EXTRA = frozenset({_TIERED_MILESTONE_HEADING})
DAY = "2026-12-06"


def _compressor(*, tiered: bool = True, tail_mode: str = "lean") -> ContextCompressor:
    with patch("agent.compaction.context_compressor.get_model_context_length", return_value=100_000):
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
    def fake_summary(messages, _started, *_args):
        if seen is not None:
            seen.append("\n".join(message.get("content") or "" for message in messages))
        return reply

    with patch.object(compressor, "_call_summary_llm", side_effect=fake_summary):
        return compressor._generate_summary(turns) or ""


# ── flag off: the flat summary template ─────────────────────────────────────


def test_config_default_is_on_while_a_direct_constructor_stays_flat() -> None:
    """The shipped config enables the tiered layout; a bare unit-test constructor keeps ``False``."""
    from hermes_cli.config import DEFAULT_CONFIG

    assert DEFAULT_CONFIG["compression"]["tiered_summary"] is True
    with patch("agent.compaction.context_compressor.get_model_context_length", return_value=100_000):
        bare = ContextCompressor(model="test/model", quiet_mode=True)
    assert bare.tiered_summary is False
    assert bare._tiered_active() is False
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
    assert "Keep the information that is still relevant" in flat_prompts[1][0]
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


def _engine_kwargs(agent, cfg):
    """Parse ``cfg`` and build a context engine, returning the compressor kwargs and the settings."""
    from agent.agent_init import _build_context_engine, _parse_compression_config

    settings = _parse_compression_config(agent, cfg)
    captured: dict = {}

    class _Recorder:
        def __init__(self, **kwargs):
            captured.update(kwargs)
            self.prepared_compaction = None

        def bind_session_state(self, **_kwargs):
            pass

        def bind_tool_names(self, *_args, **_kwargs):
            pass

    with patch("agent.agent_init.ContextCompressor", _Recorder):
        _build_context_engine(agent, cfg, settings, [], None, None, None)
    return captured, settings


def _agent():
    return SimpleNamespace(
        model="m", provider="openrouter", api_mode="chat_completions", quiet_mode=True,
        base_url="", api_key="", session_id="s", context_compressor=None, max_tokens=None,
    )


def test_config_flag_reaches_the_compressor_through_the_loader() -> None:
    """An omitted key is on; an explicit ``true`` is on; the parsed settings and the constructor agree."""
    from agent.agent_init import _parse_compression_config

    assert _parse_compression_config(_agent(), {"compression": {}}).tiered_summary is True

    cfg = {"compression": {"tiered_summary": True}}
    captured, settings = _engine_kwargs(_agent(), cfg)

    assert settings.tiered_summary is True
    assert captured["tiered_summary"] is True
    assert captured["tail_mode"] == "lean"


@pytest.mark.parametrize("opt_out", [False, "false", "off", "no", "0", 0])
def test_explicit_false_opts_out_of_the_tiered_layout(opt_out) -> None:
    """``compression.tiered_summary: false`` (or any falsy spelling) keeps the flat template."""
    cfg = {"compression": {"tiered_summary": opt_out}}
    captured, settings = _engine_kwargs(_agent(), cfg)

    assert settings.tiered_summary is False
    assert captured["tiered_summary"] is False
    assert captured["tail_mode"] == "lean"


def test_tiered_layout_requires_the_lean_tail_mode() -> None:
    """The ledger sits beside the cumulative sections only the lean layout builds; legacy stays flat."""
    legacy = _compressor(tiered=True, tail_mode="legacy")
    assert legacy.tiered_summary is True
    assert legacy._tiered_active() is False

    seen: list[str] = []
    _run(legacy, _turns("first ask"), _flat_reply())
    _run(legacy, _turns("second ask"), _flat_reply(), seen=seen)
    assert "Keep the information that is still relevant" in seen[0]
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
    assert (_TIERED_SOFT_CHARS, _TIERED_HARD_CHARS) == (32_000, 40_000)
    assert _TIERED_USER_MESSAGES_FLOOR_CHARS >= 3_000
    assert _TIERED_ANCHOR_FLOOR_CHARS >= 2_000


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
    from agent.compaction.conversation_compression import _COMPRESSOR_ATTEMPT_STATE_FIELDS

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
    from agent.compaction.modes.prepared import (
        PreparedSummary,
        _worker_copy,
        adopt,
    )
    from agent.compaction.modes.summary_call_state import SummaryCallState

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
        call_state=SummaryCallState.of(worker),
        carried_lean_sections=dict(worker._carried_lean_sections()),
        base_seq=live_seq - 1,
    )

    adopt(live, prepared)

    ledger = live._carried_milestone_lines()
    joined = "\n".join(ledger)
    assert ledger.count("- 2026-12-05 · pass · shared outcome · [same]") == 1
    assert "pass-only" in joined and "live-only" in joined
    # The pass planned before the newer live compaction, so its entries are the older end of the ledger.
    assert joined.index("pass-only") < joined.index("live-only")


# ── pure ledger helpers ─────────────────────────────────────────────────────


def test_merge_dedupes_on_the_whole_description_within_one_date() -> None:
    """Identity is the whole anchor-free description, not a truncated prefix: shared openings stay distinct."""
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


# ── milestone event dates (turn timestamps) ─────────────────────────────────


def _epoch(day: str, hour: int = 12) -> float:
    """Epoch seconds for a LOCAL wall-clock time, so the local-day round trip is timezone-independent."""
    from datetime import datetime

    return datetime.strptime(f"{day} {hour:02d}:00", "%Y-%m-%d %H:%M").timestamp()


def _stamped_turns(*stamps: float, text: str = "work in this turn") -> list[dict]:
    turns = []
    for stamp in stamps:
        turns.append({"role": "user", "content": text, "timestamp": stamp})
        turns.append({"role": "assistant", "content": "noted", "timestamp": stamp})
    return turns


TODAY = "2026-12-06"


def test_turn_timestamps_accept_seconds_milliseconds_and_iso_strings() -> None:
    from datetime import datetime

    from agent.compaction.context_compressor import _turn_date_range, _turn_local_stamp

    stamp = _epoch("2026-11-23", 9)
    expected = _turn_local_stamp({"timestamp": stamp})
    assert expected == ("2026-11-23", "2026-11-23 09:00")
    assert _turn_local_stamp({"timestamp": stamp * 1000}) == expected
    assert _turn_local_stamp({"created_at": datetime.fromtimestamp(stamp).isoformat()}) == expected
    assert _turn_date_range([{"timestamp": stamp}, {"role": "user"}]) == ("2026-11-23", "2026-11-23")
    assert _turn_date_range([{"role": "user"}]) is None
    assert _turn_local_stamp({"timestamp": "not a date"}) is None


def test_single_day_historical_window_restamps_generation_day_and_undated_entries() -> None:
    """The A/B defect: every entry defaulted to the day the summary ran instead of the event's day."""
    compressor = _compressor()
    turns = _stamped_turns(_epoch("2026-11-23", 9), _epoch("2026-11-23", 17))
    reply = _reply(
        "- 2026-12-06 · budget · reconciled the ledger · [seeds/budget.yaml]",
        "- 2026-12-06 · deploy · rolled out the dashboard",
        "- relevant undated outcome",
    )
    seen: list[str] = []
    with patch("agent.compaction.context_compressor._today_for_prompt", return_value=TODAY):
        summary = _run(compressor, turns, reply, seen=seen)

    assert _ledger(summary) == [
        "- 2026-11-23 · budget · reconciled the ledger · [seeds/budget.yaml]",
        "- 2026-11-23 · deploy · rolled out the dashboard",
        "- 2026-11-23 · relevant undated outcome",
    ]
    # The prompt carried the window and the per-turn stamp, not only today's date.
    assert "COMPACTED WINDOW DATE RANGE: 2026-11-23." in seen[0]
    assert "[2026-11-23 09:00]" in seen[0]
    assert "[2026-11-23 17:00]" in seen[0]


def test_multi_day_window_keeps_per_turn_dates_and_clamps_only_the_generation_day_leak() -> None:
    compressor = _compressor()
    turns = _stamped_turns(_epoch("2026-11-22", 9), _epoch("2026-11-24", 16))
    reply = _reply(
        "- 2026-11-22 · first day · landed the parser · [src/parser.py]",
        "- 2026-11-24 · last day · cut the release · [v2.4.0]",
        "- 2026-11-19 · earlier · referenced a date before the window",
        f"- {TODAY} · leak · stamped with the generation day",
    )
    seen: list[str] = []
    with patch("agent.compaction.context_compressor._today_for_prompt", return_value=TODAY):
        summary = _run(compressor, turns, reply, seen=seen)

    ledger = _ledger(summary)
    assert "- 2026-11-22 · first day · landed the parser · [src/parser.py]" in ledger
    assert "- 2026-11-24 · last day · cut the release · [v2.4.0]" in ledger
    assert "- 2026-11-19 · earlier · referenced a date before the window" in ledger
    assert "- 2026-11-24 · leak · stamped with the generation day" in ledger
    assert not any(TODAY in line for line in ledger), "no entry keeps the generation day"
    assert "COMPACTED WINDOW DATE RANGE: 2026-11-22 to 2026-11-24." in seen[0]
    # Oldest first: the window is a chronological record, not merge order.
    assert ledger.index("- 2026-11-19 · earlier · referenced a date before the window") < ledger.index(
        "- 2026-11-22 · first day · landed the parser · [src/parser.py]")


def test_undated_turns_keep_the_previous_prompt_and_ledger_behaviour() -> None:
    """No timestamp keys (older stores, fixtures): no window line, no header stamps, no re-stamping."""
    compressor = _compressor()
    plain = _turns("ask")
    dated_stamped = _stamped_turns(_epoch("2026-11-23"))
    seen_plain: list[str] = []
    seen_stamped: list[str] = []
    with patch("agent.compaction.context_compressor._today_for_prompt", return_value=TODAY):
        _run(_compressor(), plain, _reply("- 2026-11-23 · x · y · [a]"), seen=seen_plain)
        stamped_summary = _run(compressor, dated_stamped, _reply("- 2026-11-23 · x · y · [a]"),
                               seen=seen_stamped)

    assert "COMPACTED WINDOW DATE RANGE" in seen_stamped[0]
    assert "COMPACTED WINDOW DATE RANGE" not in seen_plain[0]
    assert "[" + TODAY not in seen_plain[0].split("TURNS TO SUMMARIZE:")[-1]
    assert _ledger(stamped_summary) == ["- 2026-11-23 · x · y · [a]"]

    # A truly undated compressor leaves a generation-day stamp alone (nothing to correct it with).
    undated = _compressor()
    with patch("agent.compaction.context_compressor._today_for_prompt", return_value=TODAY):
        summary = _run(undated, plain, _reply(f"- {TODAY} · x · y · [a]"))
    assert _ledger(summary) == [f"- {TODAY} · x · y · [a]"]


def test_flat_layout_is_byte_identical_when_turns_carry_timestamps() -> None:
    """``tiered_summary=False`` must not change one byte, even with timestamped turns."""
    stamped = [dict(message, timestamp=_epoch("2026-11-22")) for message in _turns("first ask")]
    seen_plain: list[str] = []
    seen_stamped: list[str] = []
    with patch("agent.compaction.context_compressor._today_for_prompt", return_value=TODAY):
        flat = _run(_compressor(tiered=False), _turns("first ask"), _flat_reply("Flat."), seen=seen_plain)
        flat_stamped = _run(_compressor(tiered=False), stamped, _flat_reply("Flat."), seen=seen_stamped)

    assert seen_plain == seen_stamped
    assert flat == flat_stamped
    assert "2026-11-22" not in seen_stamped[0]


# ── emission drift: numbered lists, bare dated lines, heading variants ──────


def test_numbered_bare_dated_and_bolded_headings_are_all_captured() -> None:
    compressor = _compressor()
    reply = (
        f"{TASK_HEADING}\nUser asked: keep going.\n\n"
        "## Goal\nShip it.\n\n"
        "### New Milestones\n"
        "1. 2026-11-23 · parser · accepted a numbered entry\n"
        "2) 2026-11-23 · parser · accepted paren numbering\n"
        "2026-11-23 · parser · accepted a bare dated line\n"
        "## **New Milestones**\n"
        "- 2026-11-23 · parser · bold heading copy\n"
        "### Milestone Ledger\n"
        "- 2026-11-23 · parser · level-three ledger heading\n"
    )
    summary = _run(compressor, _turns("ask"), reply)

    assert _ledger(summary) == [
        "- 2026-11-23 · parser · accepted a numbered entry",
        "- 2026-11-23 · parser · accepted paren numbering",
        "- 2026-11-23 · parser · accepted a bare dated line",
        "- 2026-11-23 · parser · bold heading copy",
        "- 2026-11-23 · parser · level-three ledger heading",
    ]
    # None of the emitted heading variants or numbered bullets leaked into the Working State.
    for heading in ("### New Milestones", "## **New Milestones**", "### Milestone Ledger"):
        assert heading not in summary
    assert "1. 2026-11-23" not in summary


# ── dedupe: distinct milestones that share an opening phrase ────────────────


def test_distinct_milestones_sharing_an_opening_phrase_both_survive() -> None:
    tilde = "- 2026-12-06 · fix · patched the parser to accept tilde fences safely · [a]"
    backtick = "- 2026-12-06 · fix · patched the parser to accept backtick fences safely · [b]"
    assert _merge_milestone_lines([tilde], [backtick]) == [tilde, backtick]

    # The old (date, first-eight-words) key collapsed these; they differ only past the opening phrase.
    first = "- 2026-12-06 · fix · patched the parser to accept fences that were broken · [a]"
    second = "- 2026-12-06 · fix · patched the parser to accept fences that are broken · [b]"
    assert _merge_milestone_lines([], [first, second]) == [first, second]

    # Exact repeats and anchor-only rewrites still dedupe (2 in -> 1 out).
    assert _merge_milestone_lines([tilde], [tilde]) == [tilde]
    assert _merge_milestone_lines(
        [tilde], ["- 2026-12-06 · fix · patched the parser to accept tilde fences safely · [different]"]) == [tilde]

    # A longer re-emission of the SAME entry keeps the richer line in the same slot, chronological.
    earlier = "- 2026-12-05 · bootstrap · set up the worktree · [w]"
    richer = "- 2026-12-06 · fix · patched the parser to accept tilde fences safely and quickly · [a]"
    assert _merge_milestone_lines([earlier, tilde], [richer]) == [earlier, richer]


# ── Tier 3 floors under the tiered caps ─────────────────────────────────────


def _realistic_max_tiered_document() -> str:
    """A 57 KB document at the tiered layout's natural maxima (6 KB Tier 1 + 12 KB ledger + Tier 3 + prefix)."""
    tier1 = "\n".join("- live state " + "s" * 390 for _ in range(75))  # ~30 KB of Tier-1 prose
    ledger = "\n".join(f"- 2026-11-{20 + (n % 8):02d} · arc {n} · outcome " + "l" * 250 for n in range(40))
    anchors = "\n".join("files: " + ", ".join(f"src/pkg/mod_{n}_{m}.py" for m in range(20)) for n in range(7))
    users = "\n\n".join("> ask-" + str(n) + " " + "u" * 900 for n in range(7))
    return (
        f"{SUMMARY_PREFIX}\n"
        f"{TASK_HEADING}\nKeep the tiered snapshot.\n\n"
        "## Goal\nShip it.\n\n"
        "## Active State\n"
        f"{tier1}\n\n"
        f"{_TIERED_MILESTONE_HEADING}\n{ledger}\n\n"
        f"{_LEAN_ANCHOR_HEADING}\n{anchors}{_ANCHOR_NOTE}\n\n"
        f"{_LEAN_USER_MESSAGES_HEADING}\n{users}{_USER_MESSAGES_NOTE}\n\n"
        f"{_LEAN_RECOVERY_HEADING}\nThe 400 compacted message(s) remain fully preserved in session history."
    )


def test_guard_keeps_tier3_floors_before_shredding_the_retrieval_map() -> None:
    summary = _realistic_max_tiered_document()
    assert 50_000 < len(summary) < 65_000

    guarded = _guard_summary_size(summary, 10_000, tiered=True)

    assert len(guarded) <= _TIERED_HARD_CHARS
    sections = _extract_lean_sections(guarded)
    assert _LEAN_USER_MESSAGES_HEADING in sections and _LEAN_ANCHOR_HEADING in sections
    quotes = _user_quote_blocks(sections[_LEAN_USER_MESSAGES_HEADING])
    assert quotes, "verbatim user quotes survive"
    assert sum(len(quote) for quote in quotes) >= 1_000
    anchor_lines = [line for line in sections[_LEAN_ANCHOR_HEADING].splitlines() if line.strip().startswith("files:")]
    assert anchor_lines, "the anchor index keeps at least one category"
    assert len(sections[_LEAN_ANCHOR_HEADING]) >= _TIERED_ANCHOR_FLOOR_CHARS // 2
    # The ledger is trimmed first, but never below its own floor.
    assert len(_ledger(guarded)) >= 20
    assert _HISTORICAL_TASK_SECTION_RE.search(guarded) is not None
    assert _LEAN_RECOVERY_HEADING in guarded


# ── bounded ledger tail, chronological order, flat prompt hygiene ───────────


def test_ledger_tail_is_char_capped_taking_the_newest_entries() -> None:
    compressor = _compressor()
    lines = [f"- 2026-12-{n % 28 + 1:02d} · arc {n} · outcome " + "x" * 900 for n in range(10)]
    _seed_ledger(compressor, *lines)

    tail = compressor._milestone_ledger_tail()

    body = tail.split(":\n", 1)[1]
    entries = [line for line in body.splitlines() if line.startswith("- ")]
    assert len("\n".join(entries)) <= _TIERED_LEDGER_TAIL_CHARS
    assert entries, "at least the newest entry survives"
    assert "arc 9" in entries[-1]
    assert "arc 0 " not in body


def test_merge_sorts_dated_entries_chronologically_and_keeps_undated_at_the_end() -> None:
    prior = [
        "- 2026-12-06 · later · third · [c]",
        "- 2026-12-01 · earliest · first · [a]",
        "- undated outcome kept in place",
    ]
    fresh = [
        "- 2026-12-03 · middle · second · [b]",
        "- another undated outcome",
    ]

    merged = _merge_milestone_lines(prior, fresh)

    assert merged[:3] == [
        "- 2026-12-01 · earliest · first · [a]",
        "- 2026-12-03 · middle · second · [b]",
        "- 2026-12-06 · later · third · [c]",
    ]
    assert merged[3:] == ["- undated outcome kept in place", "- another undated outcome"]


def test_flat_compaction_strips_a_stale_ledger_from_the_previous_summary() -> None:
    """Turning the flag off on a tiered session must not leak its ledger into the flat prompt."""
    previous = (
        f"## Goal\nKeep the flat snapshot.\n\n"
        f"{_TIERED_MILESTONE_HEADING}\n"
        "- 2026-11-23 · stale · twelve kilobytes of dated history\n\n"
        "## Active State\nWorking tree clean.\n"
    )
    flush = _compressor(tiered=False)
    flush._previous_summary = previous
    seen: list[str] = []
    _run(flush, _turns("next ask"), _flat_reply(), seen=seen)

    assert _TIERED_MILESTONE_HEADING not in seen[0]
    assert "twelve kilobytes of dated history" not in seen[0]
    assert "Keep the flat snapshot." in seen[0]

    # A flat summary that never had a ledger is handed over byte-for-byte.
    clean = _compressor(tiered=False)
    clean._previous_summary = "## Goal\nKeep the flat snapshot.\n\n## Active State\nWorking tree clean."
    expected_previous = clean._previous_summary
    seen_clean: list[str] = []
    _run(clean, _turns("next ask"), _flat_reply(), seen=seen_clean)
    assert expected_previous in seen_clean[0]


@pytest.mark.parametrize("reply", ["z" * 200_000, "HEADLINE-" + "h" * 120_000],
                         ids=["no-newline-flood", "headline-flood"])
def test_generate_summary_bounds_a_runaway_body_under_the_tiered_hard_cap(reply: str) -> None:
    compressor = _compressor()

    with patch("agent.compaction.context_compressor._today_for_prompt", return_value=TODAY):
        summary = _run(compressor, _turns("do the big thing"), reply)

    assert len(summary) <= _TIERED_HARD_CHARS
    assert summary.startswith(SUMMARY_PREFIX)
    assert _HISTORICAL_TASK_SECTION_RE.search(summary) is not None
    assert ContextCompressor.classify_summary_content(summary) is not None
    assert _LEAN_RECOVERY_HEADING in summary


# ── trim order: the retrieval map gives way, never the ledger ───────────────

# A realistic retrieval map, most-important category first, each filled to a character share.
_ANCHOR_SAMPLES = {
    "PRs/issues": lambda n: f"#{1200 + n}",
    "commits": lambda n: f"{n:04x}9f2c1ab",
    "branches": lambda n: f"feat/parser-cleanup-{n:02d}",
    "files": lambda n: f"src/pkg/module_{n:02d}.py",
    "errors": lambda n: f"ValueError: bad state token {n}",
    "handles": lambda n: f"@reviewer-{n:02d}",
    "urls": lambda n: f"https://example.test/doc/{n:03d}",
}
_ANCHOR_SHARES = {
    "PRs/issues": 700, "commits": 800, "branches": 900, "files": 1_900,
    "errors": 1_300, "handles": 700, "urls": 700,
}


def _anchor_body(shares: dict[str, int]) -> str:
    """An anchor-index body with each category filled to its share, in the renderer's own order."""
    lines = []
    for label, share in shares.items():
        values: list[str] = []
        while len(f"{label}: " + ", ".join(values)) < share:
            values.append(_ANCHOR_SAMPLES[label](len(values)))
        lines.append(f"{label}: " + ", ".join(values))
    return "\n".join(lines)


def _tier3_heavy_tiered_document() -> str:
    """A ~46 KB tiered summary: Tier 3 far over its floors, the ledger inside its own 12 KB budget.

    Composition: ~2 KB prefix, ~7 KB Working State, ~6 KB constraints, a 9 KB ledger (50 entries), a ~7 KB
    anchor index, ~15 KB of verbatim user quotes and the recovery footer.
    """
    ledger = "\n".join(
        f"- 2026-11-{20 + (n % 8):02d} · arc {n:02d} · outcome " + "l" * 150 for n in range(50)
    )
    users = "\n\n".join("> ask-" + str(n) + " " + "u" * 2_900 for n in range(5))
    active_state = "\n".join("- live state " + "s" * 130 for _ in range(52))
    constraints = "\n".join("- open question " + "q" * 128 for _ in range(46))
    return (
        f"{SUMMARY_PREFIX}\n"
        f"{TASK_HEADING}\nKeep the tiered snapshot.\n\n"
        "## Goal\nShip the tiered summary.\n\n"
        "## Active State\n"
        f"{active_state}\n\n"
        "## Open Decisions & Constraints\n"
        f"{constraints}\n\n"
        f"{_TIERED_MILESTONE_HEADING}\n{ledger}\n\n"
        f"{_LEAN_ANCHOR_HEADING}\n{_anchor_body(_ANCHOR_SHARES)}{_ANCHOR_NOTE}\n\n"
        f"{_LEAN_USER_MESSAGES_HEADING}\n{users}{_USER_MESSAGES_NOTE}\n\n"
        f"{_LEAN_RECOVERY_HEADING}\nThe 400 compacted message(s) remain fully preserved in session history."
    )


def test_guard_spends_tier3_before_it_touches_the_milestone_ledger() -> None:
    """The A/B regression: a fat quote section must never cost the ledger a single entry.

    Trimming ``## Milestone Ledger`` before the retrieval map deleted 59 of 99 emitted milestones on real
    sessions and dropped strict needle recall from 85% to 30%. User quotes and anchors go to their 4 KB floors
    first; the ledger is only touched if that is still not enough.
    """
    summary = _tier3_heavy_tiered_document()
    ledger_before = _ledger(summary)
    assert len(ledger_before) == 50
    assert 45_000 < len(summary) < 48_000
    assert len(summary) > _TIERED_SOFT_CHARS

    guarded = _guard_summary_size(summary, 10_000, tiered=True)

    assert len(guarded) <= _TIERED_SOFT_CHARS
    assert _ledger(guarded) == ledger_before, "not one of the 50 ledger entries was elided"
    sections = _extract_lean_sections(guarded, EXTRA)
    assert "elided by the summary size guard" not in sections[_TIERED_MILESTONE_HEADING]
    # Both retrieval-map sections gave way first, and both still carry real content.
    quotes = _user_quote_blocks(sections[_LEAN_USER_MESSAGES_HEADING])
    assert quotes, "at least one verbatim user quote survives"
    assert sum(len(quote) for quote in quotes) < 6_000
    anchor_body = sections[_LEAN_ANCHOR_HEADING]
    assert len(anchor_body) <= _TIERED_ANCHOR_FLOOR_CHARS + len(_ANCHOR_NOTE) + 96
    categories = [line.split(": ", 1)[0] for line in anchor_body.splitlines() if ": " in line]
    assert categories, "the anchor index keeps at least one category"
    # Whole categories are dropped from the tail, so the highest-priority ones are the ones kept.
    assert "urls" not in categories and "handles" not in categories
    assert categories[0] == "PRs/issues"
    assert _HISTORICAL_TASK_SECTION_RE.search(guarded) is not None
    assert _LEAN_RECOVERY_HEADING in guarded


def test_a_single_oversized_anchor_category_still_gives_way_to_the_ledger() -> None:
    """One ``files:`` line past the floor is still trimmable, so it cannot starve the ledger either."""
    ledger = "\n".join(
        f"- 2026-11-{20 + (n % 8):02d} · arc {n:02d} · outcome " + "l" * 150 for n in range(50)
    )
    files = "files: " + ", ".join(f"src/pkg/module_{n:03d}.py" for n in range(400))
    active_state = "\n".join("- live state " + "s" * 130 for _ in range(80))
    users = "\n\n".join("> ask-" + str(n) + " " + "u" * 2_900 for n in range(5))
    summary = (
        f"{SUMMARY_PREFIX}\n"
        f"{TASK_HEADING}\nKeep the tiered snapshot.\n\n"
        "## Active State\n"
        f"{active_state}\n\n"
        f"{_TIERED_MILESTONE_HEADING}\n{ledger}\n\n"
        f"{_LEAN_ANCHOR_HEADING}\n{files}{_ANCHOR_NOTE}\n\n"
        f"{_LEAN_USER_MESSAGES_HEADING}\n{users}{_USER_MESSAGES_NOTE}\n\n"
        f"{_LEAN_RECOVERY_HEADING}\nThe 400 compacted message(s) remain fully preserved in session history."
    )
    ledger_before = _ledger(summary)
    assert len(ledger_before) == 50
    assert len(summary) > _TIERED_SOFT_CHARS

    guarded = _guard_summary_size(summary, 10_000, tiered=True)

    assert _ledger(guarded) == ledger_before
    anchor_body = _extract_lean_sections(guarded, EXTRA)[_LEAN_ANCHOR_HEADING]
    assert len(anchor_body) <= _TIERED_ANCHOR_FLOOR_CHARS + len(_ANCHOR_NOTE) + 96
    files_line = next(line for line in anchor_body.splitlines() if line.startswith("files: "))
    assert files_line.count("src/pkg/module_") >= 100


# ── R2: grouped subheadings and fenced examples inside ``## New Milestones`` ─

GROUPED_MILESTONES = (
    f"{_TIERED_NEW_MILESTONES_HEADING}\n"
    "### Arc 1\n"
    "- 2026-11-23 · parser · landed it\n"
    "#### Details\n"
    "- 2026-11-23 · parser · narrowed the failure to the fence tracker\n"
    "### Arc 2\n"
    "- 2026-11-24 · tests · green\n"
)
GROUPED_ENTRIES = [
    "- 2026-11-23 · parser · landed it",
    "- 2026-11-23 · parser · narrowed the failure to the fence tracker",
    "- 2026-11-24 · tests · green",
]


def test_grouped_subheadings_inside_new_milestones_do_not_end_the_block() -> None:
    """``### Arc 1`` under ``## New Milestones`` is grouping, not the end of the emitted block."""
    body, entries = _split_milestone_section("## Goal\nShip it.\n\n" + GROUPED_MILESTONES)

    assert entries == GROUPED_ENTRIES
    assert body == "## Goal\nShip it.\n\n"

    reply = (
        f"{TASK_HEADING}\nUser asked: keep going.\n\n"
        "## Goal\nShip it.\n\n"
        "## Active State\nStill working.\n\n" + GROUPED_MILESTONES
    )
    summary = _run(_compressor(), _turns("ask"), reply)

    assert _ledger(summary) == GROUPED_ENTRIES
    # Nothing from the block is left behind in the Working State as orphaned prose.
    for heading in ("### Arc 1", "#### Details", "### Arc 2"):
        assert heading not in summary
    assert summary.count("landed it") == 1


def test_a_shallower_heading_still_ends_the_block() -> None:
    """The rule is level-aware in both directions: a ``## `` heading closes a ``###``-opened block."""
    summary = (
        "### New Milestones\n"
        "- 2026-11-23 · parser · landed it\n"
        "## Active State\nStill working.\n"
    )

    body, entries = _split_milestone_section(summary)

    assert entries == ["- 2026-11-23 · parser · landed it"]
    assert body == "## Active State\nStill working.\n"


def test_a_fenced_example_inside_new_milestones_is_not_harvested() -> None:
    """A format example in a code fence is prose, not a milestone."""
    summary = (
        f"{_TIERED_NEW_MILESTONES_HEADING}\n"
        "```markdown\n"
        "- 2026-11-23 · example · this line only shows the shape\n"
        "```\n"
        "- 2026-11-23 · real · harvested\n"
        "\n## Active State\nStill working.\n"
    )

    body, entries = _split_milestone_section(summary)

    assert entries == ["- 2026-11-23 · real · harvested"]
    assert "Active State" in body

    reply = f"{TASK_HEADING}\nUser asked: keep going.\n\n## Goal\nShip it.\n\n" + summary
    end_to_end = _run(_compressor(), _turns("ask"), reply)
    assert _ledger(end_to_end) == ["- 2026-11-23 · real · harvested"]
    assert "only shows the shape" not in end_to_end


# ── date clamping: multi-day windows and date-only lines ────────────────────


def test_undated_entries_take_the_windows_last_day_in_a_multi_day_window() -> None:
    """An undated entry in a finished multi-day window is stamped with the window's last day (``d_max``)."""
    assert _clamp_milestone_dates(["- undated outcome"], ("2026-11-22", "2026-11-24"),
                                  today=TODAY) == ["- 2026-11-24 · undated outcome"]
    # A window that may still include today leaves it alone rather than guessing.
    assert _clamp_milestone_dates(["- undated outcome"], ("2026-12-05", TODAY),
                                  today=TODAY) == ["- undated outcome"]

    compressor = _compressor()
    turns = _stamped_turns(_epoch("2026-11-22", 9), _epoch("2026-11-24", 16))
    reply = _reply("- undated outcome from the middle of the window")
    with patch("agent.compaction.context_compressor._today_for_prompt", return_value=TODAY):
        summary = _run(compressor, turns, reply)

    assert _ledger(summary) == ["- 2026-11-24 · undated outcome from the middle of the window"]


def test_a_date_only_line_is_not_a_milestone() -> None:
    """A bare ``- 2026-12-06`` heading must not become ``- 2026-11-23 · `` after clamping."""
    assert _milestone_lines("- 2026-12-06") == []
    assert _milestone_lines("- 2026-12-06 ·") == []
    assert _milestone_lines("2026-12-06 · ") == []
    assert _milestone_lines("1. 2026-12-06") == []
    assert _milestone_lines("- 2026-12-06 · parser · landed it") == ["- 2026-12-06 · parser · landed it"]

    compressor = _compressor()
    turns = _stamped_turns(_epoch("2026-11-23", 9))
    reply = _reply(
        "- 2026-12-06",
        "- 2026-12-06 · real · landed the parser",
    )
    with patch("agent.compaction.context_compressor._today_for_prompt", return_value=TODAY):
        summary = _run(compressor, turns, reply)

    assert _ledger(summary) == ["- 2026-11-23 · real · landed the parser"]
    assert not any(line.endswith("·") for line in _ledger(summary))


# ── the soft cap is a ceiling, not a rewrite ────────────────────────────────


def _small_tiered_document() -> str:
    """A tiered summary that already fits ``soft``, with both Tier-3 sections above their floors."""
    users = "\n\n".join("> ask-" + str(n) + " " + "u" * 900 for n in range(3))
    ledger = "\n".join(f"- 2026-11-2{n} · arc {n} · outcome " + "l" * 120 for n in range(4))
    return (
        f"{SUMMARY_PREFIX}\n"
        f"{TASK_HEADING}\nKeep the tiered snapshot.\n\n"
        "## Goal\nShip it.\n\n"
        "## Active State\nWorking tree clean.\n\n"
        f"{_TIERED_MILESTONE_HEADING}\n{ledger}\n\n"
        f"{_LEAN_ANCHOR_HEADING}\n{_anchor_body({'files': 1_400, 'commits': 900})}{_ANCHOR_NOTE}\n\n"
        f"{_LEAN_USER_MESSAGES_HEADING}\n{users}{_USER_MESSAGES_NOTE}\n\n"
        f"{_LEAN_RECOVERY_HEADING}\nThe 400 compacted message(s) remain fully preserved in session history."
    )


def test_a_tiered_summary_under_the_soft_cap_passes_through_byte_identical() -> None:
    summary = _small_tiered_document()
    assert len(summary) <= _TIERED_SOFT_CHARS

    guarded = _guard_summary_size(summary, 10_000, tiered=True)

    assert guarded is summary
    assert guarded == summary


def test_rollback_restores_the_summary_success_sequence() -> None:
    """A rolled-back attempt must not leave its success sequence advanced: a prepared pass compares
    against it to decide whether newer fallback-adopted anchors may be overwritten."""
    from types import SimpleNamespace

    from agent.compaction.attempt import (
        _claim_compressor_attempt,
        _restore_compressor_attempt_state,
        _snapshot_compressor_attempt_state,
    )

    compressor = SimpleNamespace(
        _summary_success_seq=7,
        _carried_lean_sections_state={"## Anchor Index": "PRs/issues: #111"},
    )
    snapshot = _snapshot_compressor_attempt_state(compressor)
    gen = _claim_compressor_attempt(compressor)

    compressor._summary_success_seq = 8
    compressor._carried_lean_sections_state = {"## Anchor Index": "PRs/issues: #222"}

    _restore_compressor_attempt_state(compressor, snapshot, attempt_generation=gen)

    assert compressor._summary_success_seq == 7
    assert compressor._carried_lean_sections_state == {"## Anchor Index": "PRs/issues: #111"}
