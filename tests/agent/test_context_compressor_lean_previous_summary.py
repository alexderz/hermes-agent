"""Lean compaction must not feed its mechanical sections back into the next summary."""

from unittest.mock import patch

from agent.compaction.context_compressor import (
    SUMMARY_PREFIX,
    ContextCompressor,
    _LEAN_ANCHOR_HEADING,
    _LEAN_RECOVERY_HEADING,
    _LEAN_USER_MESSAGES_HEADING,
)
from agent.compaction.modes.prepared import PreparedSummary, adopt

_MECHANICAL = (_LEAN_ANCHOR_HEADING, _LEAN_USER_MESSAGES_HEADING, _LEAN_RECOVERY_HEADING)


def _compressor():
    with patch("agent.compaction.context_compressor.get_model_context_length", return_value=100000):
        compressor = ContextCompressor(model="test/model", quiet_mode=True)
        _ = compressor.context_length
    compressor._session_id = "sess-lean"
    return compressor


def _heading_lines(text: str) -> list[str]:
    return [line.strip() for line in (text or "").splitlines() if line.startswith("## ")]


def _turns():
    return [
        {"role": "user", "content": "Please keep src/agent/context_compressor.py in the summary."},
        {"role": "assistant", "content": "Noted the file."},
    ]


def test_record_summary_success_strips_mechanical_sections_only_from_previous():
    compressor = _compressor()
    transcript = (
        "## Goal\nShip the widget.\n\n"
        "The note mentions ## Anchor Index (mechanically extracted, exact) inline.\n\n"
        f"{_LEAN_ANCHOR_HEADING}\nfiles: src/agent/context_compressor.py\n\n"
        "## Decisions\nKeep the cache.\n\n"
        f"{_LEAN_USER_MESSAGES_HEADING}\n> hello\n\n"
        f"{_LEAN_RECOVERY_HEADING}\nstale recovery\n"
    )
    compressor._record_summary_success(transcript)
    stored = compressor._previous_summary
    assert "Ship the widget." in stored
    assert "Keep the cache." in stored
    assert "mentions ## Anchor Index" in stored
    assert not any(heading in _heading_lines(stored) for heading in _MECHANICAL)
    assert _LEAN_ANCHOR_HEADING in transcript


def test_lean_rounds_keep_fresh_sections_in_the_transcript_only():
    compressor = _compressor()
    seen = []

    def fake_summary(messages, _started, *_args):
        seen.append("\n".join(message.get("content") or "" for message in messages))
        return "## Goal\nShip the widget.\n"

    turns = _turns()
    with patch.object(compressor, "_call_summary_llm", side_effect=fake_summary):
        first = compressor._generate_summary(turns)
        second = compressor._generate_summary(turns)
        third = compressor._generate_summary(turns)

    for transcript in (first, second, third):
        headings = _heading_lines(transcript)
        for heading in _MECHANICAL:
            assert heading in headings
    for previous in seen[1:]:
        assert "PREVIOUS SUMMARY:" in previous
        assert not any(heading in _heading_lines(previous) for heading in _MECHANICAL)
    assert not any(heading in _heading_lines(compressor._previous_summary) for heading in _MECHANICAL)


def test_echoed_mechanical_sections_do_not_suppress_a_fresh_transcript():
    compressor = _compressor()
    echoed = (
        "## Goal\nShip the widget.\n\n"
        "See the ## Anchor Index (mechanically extracted, exact) note inline.\n\n"
        f"{_LEAN_ANCHOR_HEADING}\nstale anchors\n\n"
        "## Decisions\nKeep the cache.\n\n"
        f"{_LEAN_USER_MESSAGES_HEADING}\n> stale user\n\n"
        f"{_LEAN_RECOVERY_HEADING}\nSTALE RECOVERY\n"
    )

    def fake_summary(_messages, _started, *_args):
        return echoed

    with patch.object(compressor, "_call_summary_llm", side_effect=fake_summary):
        transcript = compressor._generate_summary(_turns())

    assert "STALE RECOVERY" not in transcript
    assert "sess-lean" in transcript
    assert _LEAN_RECOVERY_HEADING in _heading_lines(transcript)
    stored = compressor._previous_summary
    assert "Keep the cache." in stored
    assert "mentions" not in stored or "See the ## Anchor Index" in stored
    assert "See the ## Anchor Index" in stored
    assert not any(heading in _heading_lines(stored) for heading in _MECHANICAL)


def test_prepared_adoption_strips_mechanical_sections_from_previous_only():
    compressor = _compressor()
    body = (
        "## Goal\nPrepared prose.\n\n"
        f"{_LEAN_ANCHOR_HEADING}\nstale anchors\n"
    )
    prepared = PreparedSummary("sess-lean", 0, 1, (), f"{SUMMARY_PREFIX}\n{body}", body)
    adopt(compressor, prepared)
    assert "Prepared prose." in compressor._previous_summary
    assert _LEAN_ANCHOR_HEADING not in _heading_lines(compressor._previous_summary)
    assert _LEAN_ANCHOR_HEADING in prepared.summary


def test_resumed_handoff_does_not_seed_mechanical_sections():
    compressor = _compressor()
    body = (
        "## Goal\nResumed prose.\n\n"
        f"{_LEAN_USER_MESSAGES_HEADING}\n> old words\n\n"
        "## Decisions\nStill relevant.\n"
    )
    messages = [
        {"role": "system", "content": "You are a helper."},
        {"role": "user", "content": f"{SUMMARY_PREFIX}\n{body}"},
        {"role": "user", "content": "Continue."},
    ]
    compressor._scan_window_handoffs(messages, 1, len(messages), messages[1:])
    stored = compressor._previous_summary or ""
    assert "Resumed prose." in stored
    assert "Still relevant." in stored
    assert _LEAN_USER_MESSAGES_HEADING not in _heading_lines(stored)


def _column0_headings(text: str) -> list[str]:
    """``## `` headings at column 0 that are not inside a fenced block."""
    found = []
    fenced = False
    for line in (text or "").splitlines():
        body = line.rstrip("\r\n")
        stripped = body.lstrip()
        if stripped.startswith("```"):
            fenced = not fenced
            continue
        if fenced or not body.startswith("## "):
            continue
        found.append(body.strip())
    return found


def test_inline_and_fenced_mentions_do_not_suppress_fresh_anchor_section():
    compressor = _compressor()
    echoed = (
        "## Goal\nShip the widget.\n\n"
        "See the ## Anchor Index (mechanically extracted, exact) note inline.\n\n"
        "```\n"
        "## Anchor Index (mechanically extracted, exact)\n"
        "files: stale.py\n"
        "```\n\n"
        "## Decisions\nKeep the cache.\n"
    )

    def fake_summary(_messages, _started, *_args):
        return echoed

    with patch.object(compressor, "_call_summary_llm", side_effect=fake_summary):
        transcript = compressor._generate_summary(_turns())

    assert _LEAN_ANCHOR_HEADING in _column0_headings(transcript)
    assert "src/agent/context_compressor.py" in transcript
    stored = compressor._previous_summary or ""
    assert "See the ## Anchor Index" in stored
    assert "files: stale.py" in stored
    assert _LEAN_ANCHOR_HEADING not in _column0_headings(stored)


def test_resume_strips_each_handoff_body_before_joining():
    compressor = _compressor()
    body1 = "## Goal\nfirst prose\n\n" + _LEAN_ANCHOR_HEADING + "\nstale anchors"
    body2 = "second prose that must survive\n\n## Decisions\nkeep this"
    messages = [
        {"role": "system", "content": "helper"},
        {"role": "user", "content": f"{SUMMARY_PREFIX}\n{body1}"},
        {"role": "user", "content": f"{SUMMARY_PREFIX}\n{body2}"},
        {"role": "user", "content": "Continue."},
    ]
    compressor._scan_window_handoffs(messages, 1, len(messages), messages[1:])
    stored = compressor._previous_summary or ""
    assert "first prose" in stored
    assert "second prose that must survive" in stored
    assert "keep this" in stored
    assert _LEAN_ANCHOR_HEADING not in _heading_lines(stored)
