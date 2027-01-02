"""A completed prepared summary survives its chat closing (``compression.prepare_ahead``).

Closing the agent, or switching it to another chat, saves the summary on the session row; the next agent of
that session (or the same agent switched back) splices it at its
first automatic compaction, with no new summary call and none of the closed agent's per-call summary state
(its summary model, its aux failure), and the row is consumed. /new deletes it, and a transcript that no
longer matches refuses it.
"""
from __future__ import annotations

import threading
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from agent.compaction.modes import prepared as pc
from agent.compaction.context_compressor import COMPRESSED_SUMMARY_METADATA_KEY
from tests.agent.test_prepared_compaction import _grow, _messages
from tests.agent.test_prepared_compaction_would_grow import _agent
from tests.fixtures.storage_seed import seed_session
from tests.gateway.fixtures.storage_handles import close_storage_handles, storage_handle


def _stub_summaries(agent, calls: list) -> None:
    cc = agent.context_compressor

    def summarise(turns, focus_topic=None, **_):
        worker = threading.current_thread().name == "compaction-prepare"
        calls.append(worker)
        return cc._with_summary_prefix(("PREPARED" if worker else "INLINE") + f" summary of {len(turns)} turns.")

    cc._generate_summary = summarise


def _close_with_ready_summary(db, msgs):
    first, calls = _agent(db, "S-SAVED"), []
    _stub_summaries(first, calls)
    # The closed agent's summary call state: a configured model that failed over to the main model.
    first_cc = first.context_compressor
    first_cc.summary_model, first_cc._last_aux_model_failure_model = "", "old/aux"
    first_cc._last_aux_model_failure_error = "old/aux failed"
    pc.maybe_prepare(first, msgs, origin="tool-batch").join(5.0)
    assert calls == [True]
    return first


def _saved(db):
    return db.sessions.get_model_config_value("S-SAVED", pc.SAVED_SUMMARY_KEY)


def _record_into(events):
    return patch.object(pc, "_record", side_effect=lambda event, **d: events.append((event, d.get("reason"), d.get("origin"))))


@pytest.mark.parametrize("leave", ["close", "switch"])
def test_a_closed_chat_s_summary_is_spliced_by_the_next_agent_of_the_session(tmp_path, leave):
    from hermes_cli.cli_session_switch import _sync_agent_to_session

    db = storage_handle(tmp_path)
    seed_session(db, "S-SAVED", "test")
    seed_session(db, "S-OTHER", "test")
    msgs, events = _messages(30)[1:], []
    with _record_into(events):
        first = _close_with_ready_summary(db, msgs)
        if leave == "close":
            first.close()
        else:  # classic CLI /resume onto another chat, on the same agent
            cli = SimpleNamespace(agent=first, conversation_history=[])
            _sync_agent_to_session(cli, "S-OTHER", parent_session_id="S-SAVED", reason="resume")
        assert _saved(db) is not None
        if leave == "close":
            second = _agent(db, "S-SAVED")
        else:  # ... and /resume back to the original
            _sync_agent_to_session(cli, "S-SAVED", parent_session_id="S-OTHER", reason="resume")
            second = first
        calls = []
        _stub_summaries(second, calls)
        second.context_compressor.summary_model = "new/aux"
        compressed, _ = second._compress_context(_grow(msgs, 6), "sys", approx_tokens=21_000, task_id="S-SAVED")

    cc = second.context_compressor
    assert (cc.summary_model, cc._last_aux_model_failure_model, cc._last_aux_model_failure_error) == (
        "new/aux", None, None)
    summaries = [m["content"] for m in compressed if m.get(COMPRESSED_SUMMARY_METADATA_KEY)]
    assert len(summaries) == 1 and "PREPARED summary" in summaries[0]
    assert calls == []  # no new summary call
    assert second.context_compressor._last_compression_telemetry.get("prepared_summary") is True
    assert ("used", None, "restored") in events and _saved(db) is None  # consumed once


@pytest.mark.parametrize("end", ["new_chat", "reset_hook", "rewound"])
def test_new_chat_deletes_the_saved_summary_and_a_changed_transcript_refuses_it(tmp_path, end):
    db = storage_handle(tmp_path)
    seed_session(db, "S-SAVED", "test")
    msgs, events = _messages(30)[1:], []
    with _record_into(events):
        first = _close_with_ready_summary(db, msgs)
        if end == "new_chat":
            pc.forget_for_agent(first)  # /new or /reset
        elif end == "reset_hook":
            first.reset_session_state()  # ACP /reset: same session id, the engine's on_session_reset
        first.close()
        assert (_saved(db) is None) is (end != "rewound")
        second, calls = _agent(db, "S-SAVED"), []
        _stub_summaries(second, calls)
        history = _grow(msgs, 6)
        if end == "rewound":
            history[4] = {**history[4], "content": "an edited message"}
        compressed, _ = second._compress_context(history, "sys", approx_tokens=21_000, task_id="S-SAVED")

    summaries = [m["content"] for m in compressed if m.get(COMPRESSED_SUMMARY_METADATA_KEY)]
    assert len(summaries) == 1 and "INLINE summary" in summaries[0] and calls == [False]
    assert not [e for e in events if e[0] == "used"] and _saved(db) is None
    terminal = ("discarded", "text_changed", "restored") if end == "rewound" else ("discarded", "user_reset", None)
    assert terminal in events


def test_saved_summary_round_trip_preserves_carried_milestone_ledger_and_anchors(tmp_path, monkeypatch):
    """Save -> close -> reopen -> splice preserves carried mechanical sections (milestone ledger,
    anchor index, user messages) while still dropping the closed agent's per-call summary state."""
    from agent.compaction.context_compressor import (
        _ANCHOR_NOTE,
        _LEAN_ANCHOR_HEADING,
        _LEAN_USER_MESSAGES_HEADING,
        _TIERED_MILESTONE_HEADING,
    )

    db = storage_handle(tmp_path)
    seed_session(db, "S-SAVED", "test")
    msgs, calls = _messages(30)[1:], []
    first = _agent(db, "S-SAVED")
    first_cc = first.context_compressor
    first_cc.summary_model, first_cc._last_aux_model_failure_model = "", "old/aux"
    first_cc._last_aux_model_failure_error = "old/aux failed"

    milestone = "- 2026-12-10 · compaction · wired saved ledger round-trip · [agent/prepared_compaction.py]"
    full_body = (
        "## Goal\nKeep carried sections alive across restarts.\n\n"
        f"{_TIERED_MILESTONE_HEADING}\n{milestone}\n\n"
        f"{_LEAN_ANCHOR_HEADING}\nfiles: agent/prepared_compaction.py{_ANCHOR_NOTE}\n\n"
        f"{_LEAN_USER_MESSAGES_HEADING}\n- keep the milestone ledger across restarts\n"
    )

    # Patch on ContextCompressor so the shallow worker copy receives itself as self_cc (just like production).
    def _gen(self_cc, turns, focus_topic=None, **_):
        worker = threading.current_thread().name == "compaction-prepare"
        calls.append(worker)
        body = ("PREPARED\n" if worker else "INLINE\n") + full_body
        self_cc._record_summary_success(body)
        return self_cc._with_summary_prefix(body)

    monkeypatch.setattr(type(first_cc), "_generate_summary", _gen)
    pc.maybe_prepare(first, msgs, origin="tool-batch").join(5.0)
    assert calls == [True]
    first.close()

    saved = _saved(db)
    assert saved is not None
    assert saved["base_seq"] == 0
    assert _TIERED_MILESTONE_HEADING in saved["carried_lean_sections"]
    assert milestone in saved["carried_lean_sections"][_TIERED_MILESTONE_HEADING]
    assert "summary_model" not in saved and "_last_aux_model_failure_model" not in saved

    second, second_calls = _agent(db, "S-SAVED"), []
    _stub_summaries(second, second_calls)
    cc = second.context_compressor
    cc.summary_model = "new/aux"
    # Direct compressor.compress() splice: immediately verifies adopt() restored _carried_lean_sections_state
    # from the saved row without copying the closed agent's per-call summary_model / aux failure state.
    spliced = cc.compress(_grow(msgs, 6))

    assert second_calls == []
    assert (cc.summary_model, cc._last_aux_model_failure_model, cc._last_aux_model_failure_error) == (
        "new/aux", None, None,
    )
    assert any("PREPARED" in m["content"] for m in spliced if m.get(COMPRESSED_SUMMARY_METADATA_KEY))
    assert cc._carried_milestone_lines() == [milestone]
    assert "agent/prepared_compaction.py" in cc._carried_lean_sections()[_LEAN_ANCHOR_HEADING]
    assert "keep the milestone ledger" in cc._carried_lean_sections()[_LEAN_USER_MESSAGES_HEADING]
    assert _saved(db) is None
    # A subsequent compaction epoch still inherits the carried ledger rather than starting empty.
    next_epoch = cc._with_milestone_ledger("## Goal\nNext epoch.\n", [
        "- 2026-12-11 · verify · confirmed carried history · [tests/agent/test_prepared_compaction_saved.py]",
    ])
    assert milestone in next_epoch

    # Full agent._compress_context() save -> close -> reopen -> commit round-trip also keeps the ledger intact.
    db.sessions.patch_model_config("S-SAVED", {pc.SAVED_SUMMARY_KEY: saved})
    third, third_calls = _agent(db, "S-SAVED"), []
    _stub_summaries(third, third_calls)
    third.context_compressor.summary_model = "third/aux"
    compressed, _ = third._compress_context(_grow(msgs, 6), "sys", approx_tokens=21_000, task_id="S-SAVED")
    assert third_calls == []
    assert third.context_compressor.summary_model == "third/aux"
    # After commit_memory_session resets in-memory session state, epoch 2 rehydrates the carried ledger from the committed row.
    third.context_compressor._scan_window_handoffs(compressed, 0, len(compressed), compressed)
    assert third.context_compressor._carried_milestone_lines() == [milestone]
    assert "agent/prepared_compaction.py" in third.context_compressor._carried_lean_sections()[_LEAN_ANCHOR_HEADING]


def test_restored_stale_pass_does_not_clobber_newer_compaction_carried_ledger(tmp_path):
    """A restored pass whose base_seq is older than a live compaction — or restored onto an agent that
    already ran a newer compaction — never clobbers the live compaction's carried ledger/anchors; and a
    committed newer compaction rejects the stale pass at take() time."""
    from agent.compaction.context_compressor import (
        SUMMARY_PREFIX,
        _ANCHOR_NOTE,
        _LEAN_ANCHOR_HEADING,
        _TIERED_MILESTONE_HEADING,
    )

    db = storage_handle(tmp_path)
    seed_session(db, "S-SAVED", "test")

    old_milestone = "- 2026-12-09 · older · earlier pass milestone · [old.py]"
    new_milestone = "- 2026-12-10 · newer · newer live milestone · [new.py]"

    # Case 1: Same-generation / lower base_seq (base_seq=0, live_seq=1) -> live wins first, merged monotonically.
    saved_older = pc._saved_row(pc.PreparedSummary(
        "S-SAVED", 0, 1, (("user", None, "d"),), f"{SUMMARY_PREFIX}\nPrepared.", "Prepared.",
        call_state={"_carried_lean_sections_state": {
            _TIERED_MILESTONE_HEADING: old_milestone,
            _LEAN_ANCHOR_HEADING: f"PRs/issues: #111{_ANCHOR_NOTE}",
        }},
        base_seq=0,
    ))
    restored_older = pc._from_saved_row(saved_older)
    assert restored_older is not None and restored_older.restored is True and restored_older.base_seq == 0

    live = _agent(db, "S-SAVED").context_compressor
    live._record_summary_success(
        f"## Goal\nNewer.\n\n{_TIERED_MILESTONE_HEADING}\n{new_milestone}\n\n"
        f"{_LEAN_ANCHOR_HEADING}\nPRs/issues: #444{_ANCHOR_NOTE}"
    )
    assert live._summary_success_seq == 1

    pc.adopt(live, restored_older)
    anchors = live._carried_lean_sections()[_LEAN_ANCHOR_HEADING]
    assert "#444" in anchors and "#111" in anchors and anchors.index("#444") < anchors.index("#111")
    ledger_text = "\n".join(live._carried_milestone_lines())
    assert new_milestone in ledger_text and old_milestone in ledger_text
    assert ledger_text.index(old_milestone) < ledger_text.index(new_milestone)

    # Case 2: Cross-agent restart where closed agent had higher base_seq=5, new agent ran 1 newer compaction (live_seq=1).
    saved_high_seq = pc._saved_row(pc.PreparedSummary(
        "S-SAVED", 0, 1, (("user", None, "d"),), f"{SUMMARY_PREFIX}\nPrepared.", "Prepared.",
        call_state={"_carried_lean_sections_state": {
            _TIERED_MILESTONE_HEADING: old_milestone,
            _LEAN_ANCHOR_HEADING: f"PRs/issues: #222{_ANCHOR_NOTE}",
        }},
        base_seq=5,
    ))
    restored_high_seq = pc._from_saved_row(saved_high_seq)
    assert restored_high_seq is not None and restored_high_seq.base_seq == 5

    live2 = _agent(db, "S-SAVED").context_compressor
    live2._record_summary_success(
        f"## Goal\nNewer2.\n\n{_TIERED_MILESTONE_HEADING}\n{new_milestone}\n\n"
        f"{_LEAN_ANCHOR_HEADING}\nPRs/issues: #555{_ANCHOR_NOTE}"
    )
    assert live2._summary_success_seq == 1

    pc.adopt(live2, restored_high_seq)
    anchors2 = live2._carried_lean_sections()[_LEAN_ANCHOR_HEADING]
    assert "#555" in anchors2 and "#222" in anchors2 and anchors2.index("#555") < anchors2.index("#222")
    assert new_milestone in "\n".join(live2._carried_milestone_lines())

    # Case 3: Committed newer compaction already replaced the transcript prefix -> take() rejects the stale pass.
    msgs = _messages(30)[1:]
    stale_entry = pc._from_saved_row(pc._saved_row(pc.PreparedSummary(
        "S-SAVED", 1, 10, pc.prefix_identities(msgs, 10), f"{SUMMARY_PREFIX}\nStale.", "Stale.",
        call_state={"_carried_lean_sections_state": {_TIERED_MILESTONE_HEADING: old_milestone}},
        base_seq=0,
    )))
    assert stale_entry is not None
    state = pc.PreparedCompaction()
    state._entry = stale_entry
    compacted_transcript = [msgs[0], {"role": "user", "content": f"{SUMMARY_PREFIX}\nNewer committed."}, *msgs[10:]]
    assert state.take(compacted_transcript, "S-SAVED", 1, eligible=True) is None
    assert state._entry is None


def test_legacy_saved_row_without_carried_sections_or_base_seq_deserializes_safely(tmp_path):
    """Legacy v1 saved rows lacking carried_lean_sections/base_seq — and malformed optional fields —
    deserialize without crashing, recover mechanical sections from summary text when present, and stay bounded."""
    from agent.compaction.context_compressor import (
        SUMMARY_PREFIX,
        _ANCHOR_NOTE,
        _LEAN_ANCHOR_HEADING,
        _TIERED_MILESTONE_HEADING,
    )

    db = storage_handle(tmp_path)
    seed_session(db, "S-SAVED", "test")
    msgs = _messages(30)[1:]
    milestone = "- 2026-12-08 · legacy · survived upgrade · [legacy.py]"
    legacy_summary = (
        f"{SUMMARY_PREFIX}\n## Goal\nLegacy summary.\n\n"
        f"{_TIERED_MILESTONE_HEADING}\n{milestone}\n\n"
        f"{_LEAN_ANCHOR_HEADING}\nfiles: legacy.py{_ANCHOR_NOTE}\n"
    )
    legacy_row = {
        "version": 1,
        "session_id": "S-SAVED",
        "compress_start": 0,
        "compress_end": 1,
        "identities": [list(i) for i in pc.prefix_identities(msgs, 1)],
        "summary": legacy_summary,
        "body": "## Goal\nLegacy summary.",
        "telemetry": {},
    }

    entry = pc._from_saved_row(legacy_row)
    assert entry is not None
    assert entry.restored is True and entry.base_seq == 0 and entry.call_state == {}

    cc = _agent(db, "S-SAVED").context_compressor
    pc.adopt(cc, entry)
    assert cc._carried_milestone_lines() == [milestone]
    assert "legacy.py" in cc._carried_lean_sections()[_LEAN_ANCHOR_HEADING]

    # Corrupt / oversized optional fields are sanitized defensively instead of crashing.
    corrupt_row = {
        **legacy_row,
        "base_seq": "not-an-int",
        "carried_lean_sections": {
            "": "drop empty key",
            "## BadValue": 12345,
            **{f"## Section {i}": "x" * (pc._MAX_SAVED_CARRIED_SECTION_CHARS + 500) for i in range(25)},
        },
    }
    sanitized = pc._from_saved_row(corrupt_row)
    assert sanitized is not None and sanitized.base_seq == 0
    carried = sanitized.call_state["_carried_lean_sections_state"]
    assert len(carried) == pc._MAX_SAVED_CARRIED_SECTIONS
    assert all(len(v) <= pc._MAX_SAVED_CARRIED_SECTION_CHARS for v in carried.values())

    corrupt_type_row = {**legacy_row, "base_seq": True, "carried_lean_sections": ["not", "a", "dict"]}
    sanitized_type = pc._from_saved_row(corrupt_type_row)
    assert sanitized_type is not None and sanitized_type.base_seq == 0 and sanitized_type.call_state == {}
