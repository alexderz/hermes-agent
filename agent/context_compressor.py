"""Automatic context window compression: a cheap auxiliary model summarizes middle turns while head and
tail are protected (iterative summaries, token-budget tail, tool-output pruning first, scaled budgets)."""

import contextlib
import contextvars
import hashlib
import json
import logging
import sqlite3
import re
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

from agent.image_eviction_policy import outbound_image_retire_count, outbound_retired_image_ids
from agent.audio_eviction_policy import AUDIO_PART_TYPES, audio_part_context_tokens, strip_stale_audio_and_video
from agent.compaction.stubs import (
    ELISION_MARKER_MAX_LEN, elide, elide_middle, SKILL_PRUNED_MARKER_PREFIX, _MAX_PRUNED_SKILL_MARKERS,
    _PRUNED_TOOL_PLACEHOLDER, _PRUNE_MIN_CHARS, _extract_pruned_skill_names, _is_demotable_text,
    _is_protected_skill_row, _is_summary_stub, _skill_pruned_marker, _skill_view_failed, _str_arg, _sum_clarify,
    _summarize_tool_result, _summarize_tool_result_unguarded, _json_dict, _result_failure_suffix, ProactivePruneMixin,
    unfinished_outcome, fallback_tool_action, tool_output_text,
)
from agent.compaction.anchors import _LEAN_ANCHOR_HEADING
from agent.auxiliary_client import (
    CODEX_STREAM_STALL_MARKER,
    AuxiliaryExplicitCancellation,
    _coerce_llm_message,
    _message_field,
    aux_interrupt_protection,
    call_llm,
    extract_content_or_reasoning,
)
from agent.context_engine import ContextEngine, sanitize_memory_context
from agent.compaction.attempt import (
    DurableStateMixin, _GATEWAY_REPLY_POINTER_RE, _MEDIA_DIRECTIVE_RE, _NEWEST_TURN_ONLY_BUDGET_KEYS,
    _append_text_to_content, _authored_request_text, _bullets, _collect_path_mentions, _collect_paths_from_jsonish,
    _compact_fallback_turn, _content_length_for_budget, _estimate_msg_budget_tokens, _extract_tool_call_name_and_args,
    _last_assistant_index, _last_index_with_role, _memory_provider_section, _model_threshold_key_rank,
    _pending_tool_round, _reasoning_details_text_chars, _redact_compaction_text, _tc_get, _tool_calls_by_id,
    resolve_model_threshold, RAPID_REFILL_REASON, RefillWatch, CompactionWindowMixin, summary_tail_offset, summary_view,
    demote_stale_tail_tools, lean_tail_budget, lean_trigger_limit, is_demoted_stub, elide_keeping_skill_safety_rule,
    with_skill_safety_rule, without_skill_safety_rule, tail_cut_progress_floor,
)
from agent.compaction.media import (
    _MAX_KEEP_TOOL_IMAGES,
    _content_has_images,
    _image_payload,
    _is_image_part,
    _retire_stale_tool_result_images,
    _rewritten,
    _strip_historical_media,
    _strip_images_from_tool_msg,
    _summary_part_text,
    _tool_content_has_images,
    evict_stale_outbound_tool_images,
)
from agent.compaction.assembly import (
    OLD_QUOTE_LABEL, _COMPACTION_TAIL_MARKER, _NO_USER_TASK_SENTINEL,
    HandoffAndInflightMixin, _HandoffScan, _typed_user_text, _fresh_compaction_message_copy, _last_template_visible_role,
    _template_visible_role, is_before_summary, mark_rows_before_summary,
)
from agent.compaction.skills import (
    LEAN_TAIL_CAP_TOKENS, LEAN_TAIL_FLOOR_TOKENS, TAIL_MAX_CONTEXT_FRACTION, _LEAN_RECOVERY_HEADING,
    _LEAN_SESSION_LOG_HEADING, _LEAN_SESSION_LOG_SECTION, _LEAN_USER_MESSAGES_HEADING, _PRUNED_SKILLS_SECTION_HEADING,
    _SKILL_PRUNE_RECENT_WINDOW, _SYNTHETIC_USER_ROW_PREFIXES, _build_anchor_index, _build_recovery_footer,
    _build_verbatim_user_section, _collect_ghosted_skill_names, _collect_protected_skill_names,
    _reinject_pruned_skill_markers, _skill_view_call_sites, _synthetic_user_row, skill_view_names_by_call_id,
)
from agent.compaction.summary import (
    _TERMINAL_SUMMARY_FAILURES, _TRUNCATED_SUMMARY_MARKER, _classify_summary_failure, _today_for_prompt,
    _is_hygiene_preagent_only_cooldown, _is_refusal_response, _is_summary_access_or_quota_error, _is_summary_refusal,
    _next_timeout_cooldown, _response_finish_reason, _short_error_text, PROACTIVE_PRUNE_MODEL_CONFIG_CLEAR,
    StaleHeldHistory, _archive_watermark_for, _prune_stale_reasoning_replay, _strip_persistence_markers,
    drop_shadowed_checkpoints, salvage_grown_transcript, stamp_db_persisted_markers, EPISTEMIC_STANCE_RULE,
    UNVERIFIED_HYPOTHESES_SECTION, carried_task, label_records_before_summary, SummaryDispatchMixin,
    SummaryGenerationMixin, format_tool_result_for_summary, render_tool_call_for_summary, render_tool_calls_for_summary,
)
from agent.compaction.summary_input import (
    TYPED_TURNS_POINTER, PreLlmSkipMixin, SummaryInputSamplingMixin, typed_summary_messages,
)
from agent.compaction.context_compressor_telemetry import CompressionTelemetryMixin
from agent.compaction.cut_plan import (
    walk_tail_budget as _cut_walk_tail_budget,
)
from agent.compaction.guard import (
    GuardDecision, GuardSnapshot, Trigger, TriggerClass, block_reason as _guard_block_reason,
    is_tripped as _guard_is_tripped, trigger_class as _guard_trigger_class,
)
from agent.compaction.session import CompactionSession
from agent.compaction.policy import (
    DEFAULT_IMAGE_COST as _POLICY_DEFAULT_IMAGE_COST,
    CompactionPolicy,
    compute_threshold as _policy_compute_threshold,
)
from agent.error_classifier import ClassifiedError, FailoverReason, classify_api_error
from agent.message_metadata import data_use_requirement, stamp_data_use
from agent.prompt_builder import STEER_DISPLAY_KIND
from agent.model_metadata import (
    CHARS_PER_TOKEN, MINIMUM_CONTEXT_LENGTH, get_model_context_length, estimate_messages_tokens_rough, estimate_tokens_rough,
)
from agent.replayed_reasoning import codex_reasoning_replay_tokens, strip_opaque_replay_items
from agent.context_default_record import last_defaulted_context_length
from agent.redact import redact_derived_text, redact_sensitive_text
from session_rules import turns as _turns, voice_transcripts as _voice_transcripts
from session_rules.checkpoints import newest_checkpoint_carrier, without_checkpoints
from session_rules.turns import carry_summary_into_replay_sidecars, drop_stale_api_content
from persistence.core.errors import PersistenceError
from persistence.workers.vocabulary import PROACTIVE_PRUNE_COLD_CREDIT_MODEL_CONFIG_KEY, PROACTIVE_PRUNE_REARM_MODEL_CONFIG_KEY
from tools.todo_tool import TODO_INJECTION_HEADER
from tools.builtin.files.v4a import patch_shape
from tools.results import strip_archive_list
from session_rules.turns import (
    MODEL_ONLY_DISPLAY_METADATA_KEY, _content_text_for_contains, is_compaction_summary_message, is_compression_continuation_marker,
    split_user_originated_turn, user_originated_turn_view,
)
from session_rules.turns import (
    COMPRESSED_SUMMARY_HAS_USER_TURN_KEY, COMPRESSED_SUMMARY_METADATA_KEY, COMPRESSION_CONTINUATION_USER_CONTENT,
    HISTORICAL_TASK_HEADING, LEGACY_SUMMARY_PREFIX, MAX_ITERATIONS_SUMMARY_REQUEST, SUMMARY_PREFIX,
    _DB_PERSISTED_MARKER, _HANDOFF_MARKER_PREFIX, _HISTORICAL_SUMMARY_PREFIXES, _HISTORICAL_TASK_SECTION_RE,
    _IMAGE_PART_TYPES, _INFLIGHT_TASK_REPLAY_HEADER, _LEGACY_ACTIVE_TASK_HEADING, _LEGACY_COMPRESSION_CONTINUATION_USER_CONTENT,
    _MERGED_PRIOR_CONTEXT_HEADER, _MERGED_SUMMARY_DELIMITER, _SUMMARY_END_MARKER,
)


# Newest-first budget, straddler truncated; lives inside the single summary message.
_LEAN_USER_MESSAGES_BUDGET_CHARS = 24_000  # ~6K tokens
_LEAN_USER_MESSAGE_MAX_CHARS = 4_000
# The closing note of each mechanical section; shared with the cumulative merge so re-rendering never drifts.
_USER_MESSAGES_NOTE = (
    "\n(Every real user message from the compacted region, quoted "
    "verbatim. These are the user's actual words and override any "
    "paraphrase of them above.)")

# Anchor ledger: mechanically harvested exact identifiers, no LLM, so needle facts
# (SHAs, ids, error strings) cannot be paraphrased away; also a session_search map.
# The Anchor Index heading and section builder live in agent.anchors.
_LEAN_MECHANICAL_HEADINGS = frozenset({
    _LEAN_ANCHOR_HEADING,
    _LEAN_USER_MESSAGES_HEADING,
    _LEAN_RECOVERY_HEADING,
})
_LEAN_ANCHOR_BUDGET_CHARS = 7_000

# ── tiered summary (``compression.tiered_summary``) ──────────────────────────
# One stored summary row, three tiers: an LLM-authored Working State that is REWRITTEN every compaction
# (never appended to), a code-managed append-only Milestone Ledger of dated one-line entries, and the
# cumulative retrieval map. Only the ledger is new state; every heading below is added by the compressor,
# so the summarizer can never echo or drop it. Off by default: with the flag unset, every function here is
# bypassed and the stored summary is byte-identical to the flat layout.
_TIERED_MILESTONE_HEADING = "## Milestone Ledger"
_TIERED_NEW_MILESTONES_HEADING = "## New Milestones"
# The block a model may emit for the new entries, in any of the shapes models actually produce: heading level
# 2 or 3, optional ``**`` bold, any case. The code owns the canonical heading, so every variant is folded in.
_MILESTONE_SECTION_HEADING_RE = re.compile(
    r"^#{2,3}[ \t]+\*{0,2}[ \t]*(?:new[ \t]+milestones?|milestone[ \t]+ledger|milestones?)\*{0,2}"
    r"(?:[ \t]*\([^)\n]*\))?[ \t]*$",
    re.IGNORECASE)
_ANY_MARKDOWN_HEADING_RE = re.compile(r"^#{1,6}[ \t]+\S")
# Canonical tier/mechanical sections a milestone block must always hand over to, whatever level opened it.
# A deeper opener (``### New Milestones``) still ends on these, so a ``### Anchor Index`` echo cannot swallow
# the rest of the summary into the harvest.
_MILESTONE_BLOCK_STOP_HEADINGS = frozenset({
    "anchor index", "user messages", "context recovery", "milestone ledger",
    "historical task snapshot", "detailed session log", "completed actions",
})
# Ledger budget: characters and lines both bound it, newest entries kept.
_TIERED_LEDGER_MAX_CHARS = 12_000
_TIERED_LEDGER_MAX_LINES = 150
# Read-only continuity tail handed to the summarizer (a delimited reminder, never a copy to re-emit).
_TIERED_LEDGER_TAIL_LINES = 10
_TIERED_LEDGER_TAIL_CHARS = 2_500
# The size guard never empties the ledger: the newest entries survive every trim.
_TIERED_LEDGER_FLOOR_LINES = 20
# Tier-3 floors: ~2 KB prefix + ~7 KB Tier 1 + a full 12 KB ledger + 4 KB anchors + 4 KB user quotes + 0.5 KB
# recovery is ~29 KB, under the 32 KB soft cap, so a full ledger is never trimmed while both Tier-3 sections
# keep a healthy floor. They are trimmed first (they are the most recoverable tier), but never past these.
_TIERED_USER_MESSAGES_FLOOR_CHARS = 4_000
_TIERED_ANCHOR_FLOOR_CHARS = 4_000
# Post-call bounds for the tiered layout (the flat layout keeps its budget-derived caps).
_TIERED_SOFT_CHARS = 32_000
_TIERED_HARD_CHARS = 40_000
# Prompt-side target for the LLM-authored Working State; the ledger and retrieval map are appended after.
_TIERED_WORKING_STATE_TARGET_CHARS = 6_000
_MILESTONE_DATE_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})\b")
# One entry, in any of the shapes a summarizer emits: bullet, numbered item, or a bare dated line.
_MILESTONE_BULLET_RE = re.compile(r"^\s*(?:[-*]|\d{1,2}[.)])\s+")
_MILESTONE_BARE_DATE_RE = re.compile(r"^\s*\d{4}-\d{2}-\d{2}\s*[·\-|:]")
# A ledger entry's leading date (and the separator that follows it), for deterministic re-stamping.
_MILESTONE_LEAD_DATE_RE = re.compile(r"^- (?P<date>\d{4}-\d{2}-\d{2})(?=[\s·\-|:]|$)")
# Turn timestamps ride on these keys; ``timestamp`` is the stored epoch float (seconds).
_TURN_TIMESTAMP_KEYS = ("timestamp", "created_at")

# Closing note of the anchor section; shared with the cumulative merge so re-rendering never drifts.
_ANCHOR_NOTE = (
    "\n(Exact identifiers from the compacted region — use these verbatim, "
    "and as session_search query anchors to recover their full context.)")
_ANCHOR_PATTERNS: list[tuple[str, re.Pattern[str], int]] = [
    ("PRs/issues", re.compile(r"#\d{3,6}\b"), 120),
    ("commits", re.compile(r"\b[0-9a-f]{9,40}\b"), 40),
    ("branches", re.compile(r"\b(?:fix|feat|docs|refactor|chore|salvage|ent)/[A-Za-z0-9._/-]{3,60}"), 40),
    ("files", re.compile(r"\b[\w./-]+/[\w.-]+\.(?:py|ts|tsx|js|rs|md|yaml|yml|json|toml|sh)\b"), 80),
    ("errors", re.compile(r"\b(?:[A-Z][a-zA-Z]*Error|Exception|ENOSPC|EACCES|SIGKILL|Traceback)\b[^\n]{0,90}"), 40),
    ("handles", re.compile(r"@[A-Za-z0-9-]{3,30}\b"), 40),
    ("urls", re.compile(r"https?://[^\s)\"']{10,110}"), 30),
]
_FENCE_LINE_RE = re.compile(r"^\s*(`{3,}|~{3,})")


def _fence_marker(line: str) -> str:
    """The fence run a line opens or closes with: a backtick or tilde run of at least three, else ``""``."""
    match = _FENCE_LINE_RE.match(line)
    return match.group(1) if match else ""


def _fence_after(open_fence: str, marker: str) -> str:
    """The open fence after a line carrying *marker*.

    CommonMark-style: the closing run must use the opener's character and be at least as long. Tracking the
    character (not just "inside a fence") keeps a tilde-fenced fake heading out of the structure, and keeps a
    backtick line inside a tilde fence from closing it early.
    """
    if not marker:
        return open_fence
    if not open_fence:
        return marker
    if marker[0] == open_fence[0] and len(marker) >= len(open_fence):
        return ""
    return open_fence


def _column0_headings(summary: str) -> set[str]:
    """``## `` headings at column 0 that are not inside a fenced code block (backtick or tilde)."""
    found: set[str] = set()
    if not summary:
        return found
    open_fence = ""
    for line in summary.splitlines():
        body = line.rstrip("\r\n")
        marker = _fence_marker(body)
        if marker:
            open_fence = _fence_after(open_fence, marker)
            continue
        if open_fence or not body.startswith("## "):
            continue
        found.add(body.strip())
    return found


def _strip_named_sections(summary: str, headings: frozenset[str]) -> str:
    """*summary* without the column-0 ``## `` sections named in *headings* (fence-aware, exact identity)."""
    if not summary or not any(heading in summary for heading in headings):
        return summary
    kept: list[str] = []
    skipping = False
    open_fence = ""
    for line in summary.splitlines(keepends=True):
        body = line.rstrip("\r\n")
        marker = _fence_marker(body)
        if marker:
            open_fence = _fence_after(open_fence, marker)
            if not skipping:
                kept.append(line)
            continue
        if not open_fence and body.startswith("## "):
            if body.strip() in headings:
                skipping = True
                continue
            skipping = False
        if not skipping:
            kept.append(line)
    return "".join(kept).rstrip()


def _strip_lean_mechanical_sections(summary: str, extra_headings: Iterable[str] = ()) -> str:
    """Drop lean mechanical sections so the next compaction does not see them.

    A section starts at a column-0 ``## `` heading (not inside a fence) that is
    one of the three mechanical headings, and ends at the next such heading or
    the end of the text. Prose headings, inline mentions, and fenced copies are kept.
    *extra_headings* adds tiered-only headings (the code-managed Milestone Ledger) without changing the
    default set, so a compressor with the flag off sees exactly the sections it always did.
    """
    headings = _LEAN_MECHANICAL_HEADINGS | frozenset(extra_headings) if extra_headings else _LEAN_MECHANICAL_HEADINGS
    return _strip_named_sections(summary, headings)


def _strip_milestone_ledger_section(summary: str) -> str:
    """*summary* without a ``## Milestone Ledger`` section, and nothing else.

    The ledger is code-managed state: handing it back to the summarizer invites an echo that compounds every
    epoch. This runs on the previous summary whether or not the tiered flag is on now, so turning the flag off
    on a session that already has a ledger cannot leak 12 KB of dated history into a flat prompt. It is a
    byte-for-byte no-op for a summary that never had the heading.
    """
    return _strip_named_sections(summary, frozenset({_TIERED_MILESTONE_HEADING}))



# ── cumulative mechanical sections ───────────────────────────────────────────
# The mechanical sections are rebuilt from THIS compaction's region, so a previous epoch's exact
# identifiers and the user's verbatim words vanished at the next compaction unless the summarizer
# happened to echo them. They are now carried forward and merged here — deterministically, with the
# current region first (it is the fresher evidence) and the existing char caps re-applied.
_ANCHOR_LINE_RE = re.compile(r"^([A-Za-z][A-Za-z0-9 /&+_-]{0,40}): (.+)$")
_ANCHOR_COUNT_RE = re.compile(r"\(x\d+\)$")


def _split_lean_sections(summary: str) -> list[str]:
    """Split *summary* into blocks, each starting at a column-0 ``## `` heading outside a fence.

    Text before the first heading is its own (heading-less) block. Fenced copies of a heading (backtick or
    tilde) stay inside their block, so extraction and trimming never mistake code for structure.
    """
    blocks: list[str] = []
    current: list[str] = []
    open_fence = ""
    for line in (summary or "").splitlines(keepends=True):
        body = line.rstrip("\r\n")
        marker = _fence_marker(body)
        if marker:
            open_fence = _fence_after(open_fence, marker)
        elif not open_fence and body.startswith("## "):
            if current:
                blocks.append("".join(current))
            current = [line]
            continue
        current.append(line)
    if current:
        blocks.append("".join(current))
    return blocks


def _block_heading_body(block: str) -> tuple[str, str]:
    """``(heading line, body)`` for one block; the body keeps everything after the heading's newline."""
    heading, _, body = block.partition("\n")
    return (heading.strip() if heading.startswith("## ") else ""), body


def _extract_lean_sections(summary: str, extra_headings: Iterable[str] = ()) -> dict[str, str]:
    """The body of each mechanical section *summary* carries, keyed by heading (first occurrence wins).

    *extra_headings* lets a tiered compressor carry the code-managed Milestone Ledger alongside the three
    fixed mechanical sections; with the flag off the default set is unchanged.
    """
    headings = _LEAN_MECHANICAL_HEADINGS | frozenset(extra_headings) if extra_headings else _LEAN_MECHANICAL_HEADINGS
    found: dict[str, str] = {}
    for block in _split_lean_sections(summary):
        heading, body = _block_heading_body(block)
        if heading in headings and heading not in found:
            found[heading] = body
    return found


# ── Milestone Ledger (tiered summary) ────────────────────────────────────────
# The LLM emits only the entries for the newly compacted turns; the compressor owns the full ledger. Every
# helper below is pure, so a merge is reproducible from the same two inputs and a test can pin it exactly.


def _turn_instant(msg: Any) -> float | None:
    """Epoch seconds from a turn's timestamp, or ``None`` when it carries none.

    Accepts what the stores actually hold: epoch seconds (the persisted ``timestamp``), epoch milliseconds
    (some importers), and ISO-8601 text (``created_at``). A naive ISO string is read as local time, exactly
    like ``datetime.timestamp()`` does, so a date never shifts a day across the user's calendar boundary.
    """
    if not isinstance(msg, dict):
        return None
    for key in _TURN_TIMESTAMP_KEYS:
        value = msg.get(key)
        if value is None or isinstance(value, bool):
            continue
        if isinstance(value, (int, float)):
            stamp = float(value)
            if stamp > 1e12:  # milliseconds
                stamp /= 1_000.0
            if stamp > 0:
                return stamp
            continue
        if isinstance(value, str) and value.strip():
            text = value.strip()
            try:
                # Python 3.11+ parses a trailing "Z" itself.
                parsed = datetime.fromisoformat(text)
            except ValueError:
                continue
            try:
                return parsed.timestamp()
            except (OverflowError, OSError, ValueError):
                continue
    return None


def _turn_local_stamp(msg: Any) -> tuple[str, str] | None:
    """``(YYYY-MM-DD, "YYYY-MM-DD HH:MM")`` for a turn in the LOCAL calendar, or ``None``."""
    instant = _turn_instant(msg)
    if instant is None:
        return None
    try:
        local = time.localtime(instant)
    except (OverflowError, OSError, ValueError):
        return None
    return time.strftime("%Y-%m-%d", local), time.strftime("%Y-%m-%d %H:%M", local)


def _turn_date_range(turns: Iterable[dict[str, Any]]) -> tuple[str, str] | None:
    """``(earliest, latest)`` local day over the turns that carry a timestamp, or ``None`` when none do."""
    days = [stamp[0] for msg in (turns or []) if (stamp := _turn_local_stamp(msg))]
    return (min(days), max(days)) if days else None


def _milestone_line(text: str) -> str:
    """*text* as one canonical ledger bullet (``- ...``), or ``""`` for a non-entry line.

    Models emit the ledger block in several shapes: ``- ...``, ``* ...``, ``1. ...``/``1) ...`` numbered items,
    and bare dated lines (``2026-11-23 · ...``). All of them are the same entry; normalizing here is what keeps
    a numbered or date-only emission from being silently dropped.

    A line that carries only a date (``- 2026-12-06`` or ``- 2026-12-06 ·``) is a heading the model emitted by
    mistake, not a milestone: re-stamping it would store a dangling ``- YYYY-MM-DD · `` with no outcome.
    """
    line = " ".join((text or "").split())
    if not line:
        return ""
    if _MILESTONE_BULLET_RE.match(line):
        body = _MILESTONE_BULLET_RE.sub("", line).strip()
    elif _MILESTONE_BARE_DATE_RE.match(line):
        body = line
    else:
        return ""
    date_only = _MILESTONE_DATE_RE.match(body)
    if date_only and not body[date_only.end():].strip(" ·-|:"):
        return ""
    return "- " + body if body else ""


def _milestone_lines(body: str) -> list[str]:
    """The ledger entries of a section body, in file order (oldest first), canonically bulleted."""
    lines: list[str] = []
    for raw in (body or "").splitlines():
        line = _milestone_line(raw)
        if line and line != "-":
            lines.append(line)
    return lines


def _milestone_identity(line: str) -> str:
    """A ledger entry's identity: whitespace-collapsed, case-folded, bullet dropped."""
    return " ".join(_MILESTONE_BULLET_RE.sub("", line or "").split()).casefold()


_MILESTONE_ANCHOR_TAIL_RE = re.compile(r"\s*\[[^\]]*\]\s*$")


def _milestone_description(line: str) -> tuple[str, str]:
    """``(date, normalized description)`` for an entry; the trailing ``[anchors]`` group is dropped.

    The anchor suffix is the part a re-emission most often edits, so it must not distinguish two otherwise
    identical entries. Unlike the old ``(date, first eight words)`` key it keeps the WHOLE description: two
    distinct outcomes that merely share an opening phrase stay distinct milestones.
    """
    text = " ".join(_MILESTONE_BULLET_RE.sub("", line or "").split())
    match = _MILESTONE_DATE_RE.match(text)
    date = match.group(1) if match else ""
    if match:
        text = text[match.end():].lstrip(" ·-|:")
    text = _MILESTONE_ANCHOR_TAIL_RE.sub("", text).strip()
    # The separator that introduced the stripped anchor group is not part of the description either.
    return date, " ".join(text.rstrip(" ·-|:").split()).casefold()


def _clamp_milestone_dates(
    lines: list[str], date_range: tuple[str, str] | None, today: str | None = None,
) -> list[str]:
    """Re-stamp newly emitted entries that carry no trustworthy date onto the compacted window's last day.

    Only runs when the compacted turns carry timestamps (*date_range*). An entry whose leading date is inside
    the window, or is an earlier date the turn text itself refers to, is never touched; only an entry stamped
    with *today* while the window excludes today is re-stamped to the window's last day. An entry with no date
    at all is stamped with the window's last day (``d_max``) when that day is knowable — always for a
    single-day window, and for a multi-day window only once it is history (its last day is before *today*;
    an open-ended window that may still include today leaves undated entries alone rather than guess).
    """
    if not date_range or not lines:
        return list(lines)
    first, last = date_range
    today = today if today is not None else _today_for_prompt()
    undated_stamp = last if first == last or (today and last < today) else ""
    out: list[str] = []
    for line in lines:
        match = _MILESTONE_LEAD_DATE_RE.match(line)
        if match:
            date = match.group("date")
            if today and date == today and not (first <= date <= last):
                out.append(f"- {last} · {line[match.end():].lstrip(' ·-|:')}")
                continue
            out.append(line)
            continue
        out.append(f"- {undated_stamp} · {line.removeprefix('- ').lstrip()}" if undated_stamp else line)
    return out


def _merge_milestone_lines(prior: list[str], fresh: list[str]) -> list[str]:
    """*prior* + *fresh*, deduped on the normalized description, then sorted chronologically (stable).

    Two entries are the same milestone when their (anchor-free, case-folded) descriptions are equal, or when one
    is a clean word-prefix of the other AND they share a date (or are both undated) — the case a re-emission with
    a longer tail produces. The richer (longer) description wins its slot. Dated entries are sorted oldest-first,
    undated entries keep their relative order at the end, so the carried ledger and this epoch's entries always
    read as one chronological record.
    """
    merged: list[list[str]] = []  # [line, date, description]
    for line in (*prior, *fresh):
        date, description = _milestone_description(line)
        description = description or _milestone_identity(line)
        if not description:
            continue
        for slot in merged:
            if slot[1] != date:
                continue
            existing = slot[2]
            if (description == existing
                    or description.startswith(existing + " ")
                    or existing.startswith(description + " ")):
                if len(description) > len(existing):
                    slot[0], slot[2] = line, description
                break
        else:
            merged.append([line, date, description])
    dated = sorted((slot for slot in merged if slot[1]), key=lambda slot: slot[1])
    undated = [slot for slot in merged if not slot[1]]
    return [slot[0] for slot in (*dated, *undated)]


def _cap_milestone_lines(
    lines: list[str], max_chars: int = _TIERED_LEDGER_MAX_CHARS, max_lines: int = _TIERED_LEDGER_MAX_LINES,
) -> list[str]:
    """*lines* trimmed oldest-first until it fits *max_chars* and *max_lines*; the newest always survive.

    A single oversized entry is truncated rather than dropped: the cap is a hard budget, and losing the
    newest milestone entirely would defeat the ledger's purpose.
    """
    kept = [line for line in lines if line]
    while kept and (len(kept) > max_lines or len("\n".join(kept)) > max_chars):
        if len(kept) == 1:
            kept = [kept[0][:max_chars]] if max_chars > 0 else []
            break
        kept.pop(0)
    return kept


def _render_milestone_section(lines: list[str]) -> str:
    """A complete ``## Milestone Ledger`` section (leading blank line), or ``""`` when empty."""
    kept = [line for line in lines if line]
    if not kept:
        return ""
    return "\n\n" + _TIERED_MILESTONE_HEADING + "\n" + "\n".join(kept)


def _heading_level_and_name(body: str) -> tuple[int, str]:
    """``(level, name)`` for a markdown heading line: the ``#`` run length and the folded heading text.

    The name drops the markers, folds whitespace and case, and drops a trailing ``(...)`` qualifier, so
    ``### Anchor Index (mechanically extracted, exact)`` matches the same canonical section as ``## Anchor
    Index``. Only meaningful for a line ``_ANY_MARKDOWN_HEADING_RE`` matched.
    """
    text = body.lstrip("# \t")
    return len(body) - len(body.lstrip("#")), re.sub(r"\s*\([^)]*\)\s*$", "", " ".join(text.split()).lower())


def _split_milestone_section(summary: str) -> tuple[str, list[str]]:
    """``(summary without its emitted milestone block, the entries it carried)`` — fence-aware.

    The model is asked for ``## New Milestones`` but answers with whatever it likes: ``### New Milestones``,
    ``## **New Milestones**``, ``## Milestone Ledger``, ``## Milestones``. All of them are the same block, at
    heading level 2 or 3, with or without bold markers and in any case. A fenced copy is prose, never structure.

    The block runs until a non-fenced heading at or above the level that opened it, or any canonical
    tier/mechanical section. Subheadings a model groups its entries under (``### Arc 1`` under ``## New
    Milestones``, ``#### Details`` under either) therefore stay INSIDE the block: ending the harvest on them
    left the rest of the arc's entries in the Working State as orphaned prose. Fenced lines inside the block are
    illustrative code, not entries, and are never harvested.
    """
    kept: list[str] = []
    lines: list[str] = []
    skipping = False
    opener_level = 0
    open_fence = ""
    for line in (summary or "").splitlines(keepends=True):
        body = line.rstrip("\r\n")
        marker = _fence_marker(body)
        if marker:
            open_fence = _fence_after(open_fence, marker)
            if not skipping:
                kept.append(line)
            continue
        if not open_fence and _ANY_MARKDOWN_HEADING_RE.match(body):
            level, name = _heading_level_and_name(body)
            if _MILESTONE_SECTION_HEADING_RE.match(body):
                skipping = True  # the canonical heading is code-owned; this copy is dropped
                opener_level = level
                continue
            if skipping and level > opener_level and name not in _MILESTONE_BLOCK_STOP_HEADINGS:
                continue  # a deeper subheading stays inside the block and keeps the harvest open
            skipping = False
            kept.append(line)
            continue
        if skipping:
            if not open_fence:
                lines.extend(_milestone_lines(body))
            continue
        kept.append(line)
    return "".join(kept), lines


def _anchor_entries(section_body: str) -> dict[str, list[str]]:
    """``label -> [value, ...]`` from an anchor section's ``label: v1, v2`` lines, in order."""
    entries: dict[str, list[str]] = {}
    for line in (section_body or "").splitlines():
        match = _ANCHOR_LINE_RE.match(line.strip())
        if match is None:
            continue
        values = [value.strip() for value in match.group(2).split(", ") if value.strip()]
        entries.setdefault(match.group(1), []).extend(values)
    return entries


def _anchor_key(value: str) -> str:
    """A value without its ``(xN)`` frequency suffix: the identity used for dedupe."""
    return _ANCHOR_COUNT_RE.sub("", value)


_ANCHOR_CAPS = {label: cap for label, _pattern, cap in _ANCHOR_PATTERNS}
_ANCHOR_DEFAULT_CAP = max(_ANCHOR_CAPS.values())


def _anchor_cap(label: str) -> int:
    """The most values one category may carry; an unknown label gets the largest known cap."""
    return _ANCHOR_CAPS.get(label, _ANCHOR_DEFAULT_CAP)


def _fit_anchor_line(prefix: str, values: list[str], remaining: int, *, allow_truncate: bool) -> str:
    """*prefix* plus as many of *values* as fit in *remaining* chars.

    When even the first value overflows and *allow_truncate* is set, that value is truncated with an ellipsis
    instead of dropped, so a single runaway value can never empty the whole category. Later values that do not
    fit are dropped (never truncated): the list keeps its most important entries intact.
    """
    room = remaining - len(prefix)
    if room < 1:
        if not allow_truncate:
            return ""
        room = 2  # one kept character plus the ellipsis
    kept: list[str] = []
    used = 0
    for value in values:
        cost = len(value) + (2 if kept else 0)
        if used + cost <= room:
            kept.append(value)
            used += cost
            continue
        if not kept:
            kept.append(value[:max(1, room - 1)] + "…")
        break
    return prefix + ", ".join(kept) if kept else ""


def _render_anchor_section(entries: dict[str, list[str]], budget: int = _LEAN_ANCHOR_BUDGET_CHARS) -> str:
    """An anchor section from ordered entries, fitting as much of every category as *budget* allows.

    A category that would overflow the remaining budget keeps the values that fit (its first value truncated
    when even that overflows) instead of ending the whole section. A carried ``files:`` line can grow past the
    budget; breaking there used to erase every other anchor and the section itself. The loop ends only when the
    budget is genuinely spent, and non-empty *entries* always renders at least one line.
    """
    order = [label for label, _pattern, _cap in _ANCHOR_PATTERNS]
    order += [label for label in entries if label not in order]
    lines: list[str] = []
    used = 0
    for label in order:
        values = [value for value in (entries.get(label) or []) if value]
        if not values:
            continue
        line = _fit_anchor_line(f"{label}: ", values, budget - used, allow_truncate=not lines)
        if not line:
            if lines:
                break  # the budget is spent: no later category can fit either
            continue
        lines.append(line)
        used += len(line)
    if not lines:
        return ""
    return "\n\n" + _LEAN_ANCHOR_HEADING + "\n" + "\n".join(lines) + _ANCHOR_NOTE


def _merge_anchor_sections(fresh: str, carried: str) -> str:
    """Union of this region's anchor section and a previous epoch's: current entries first, deduped, re-capped."""
    entries: dict[str, list[str]] = {}
    seen: dict[str, set[str]] = {}
    for section in (fresh, carried):
        for label, values in _anchor_entries(_section_body_for(section, _LEAN_ANCHOR_HEADING)).items():
            kept = entries.setdefault(label, [])
            keys = seen.setdefault(label, set())
            cap = _anchor_cap(label)
            for value in values:
                if len(kept) >= cap:
                    break  # a carried category can never grow past its per-category cap
                key = _anchor_key(value)
                if key in keys:
                    continue
                keys.add(key)
                kept.append(value)
    return _render_anchor_section(entries)


def _section_body_for(section: str, heading: str) -> str:
    """The body of a section that may arrive as a whole section or as its body alone."""
    if not section:
        return ""
    text = section.lstrip("\r\n")
    head, body = _block_heading_body(text)
    return body if head == heading else text


def _user_quote_blocks(section_body: str) -> list[str]:
    """The quoted user messages of a section, newest first, without the ``> `` markers."""
    blocks: list[str] = []
    for chunk in (section_body or "").split("\n\n"):
        lines = [line[2:] for line in chunk.splitlines() if line.startswith("> ")]
        text = "\n".join(lines).strip()
        if text:
            blocks.append(text)
    return blocks


def _render_user_message_section(blocks: list[str], budget: int = _LEAN_USER_MESSAGES_BUDGET_CHARS) -> str:
    """A user-message section from newest-first *blocks*, kept while the quoted text fits *budget*."""
    kept: list[str] = []
    used = 0
    for text in blocks:
        if used + len(text) > budget:
            break
        kept.append(text)
        used += len(text)
    if not kept:
        return ""
    return ("\n\n" + _LEAN_USER_MESSAGES_HEADING + "\n"
            + "\n\n".join("> " + text.replace("\n", "\n> ") for text in kept)
            + _USER_MESSAGES_NOTE)


def _normalized_quote(text: str) -> str:
    """A quote's identity: every run of whitespace collapsed and case folded."""
    return " ".join((text or "").split()).casefold()


def _user_quote_duplicate(kept: list[str], text: str) -> bool:
    """Whether *text* repeats a quote already in *kept*: the same words after whitespace and case folding.

    Comparison is on the full normalized text, never on a fixed-length prefix: two distinct asks that merely
    open with the same 200 characters stay distinct, so the newer instruction is not silently dropped.
    """
    folded = _normalized_quote(text)
    return any(_normalized_quote(existing) == folded for existing in kept)


def _merge_user_message_sections(fresh: str, carried: str) -> str:
    """This region's quoted user messages, then the previous epochs' not already present, re-capped."""
    fresh_blocks = _user_quote_blocks(_section_body_for(fresh, _LEAN_USER_MESSAGES_HEADING))
    blocks = list(fresh_blocks)
    for text in _user_quote_blocks(_section_body_for(carried, _LEAN_USER_MESSAGES_HEADING)):
        if not _user_quote_duplicate(blocks, text):
            blocks.append(text)
    return _render_user_message_section(blocks)


# ── post-call summary size guard ─────────────────────────────────────────────
# The summarizer is asked for ``summary_budget`` tokens and nothing enforced it: a 10 K-token ask
# routinely stored 25-60 K tokens after accumulation, and a runaway reply arrived as a 50-250 KB
# document. Bounds are derived from the ask plus a flat mechanical allowance for the sections the compressor
# appends (anchor, user quotes, recovery). The allowance is deliberately below a fully maxed-out mechanical set
# (about 7 K + 24 K + recovery), so at the 2 K-token floor a maxed-out set still trips the soft bound and the
# oldest appended lines are trimmed — the guard only ever drops appended lines, never a caller's prose.
# A healthy summary stays under the soft bound; past it the append-heavy sections are trimmed oldest-first,
# past the hard bound a catch-all squeezes the largest remaining non-protected section.
# 2 K tok -> 36 K/56 K chars, 10 K tok -> 64 K/92 K.
_SUMMARY_MECHANICAL_ALLOWANCE_CHARS = 24_000
_SUMMARY_SIZE_HARD_FACTOR = 1.5
_SUMMARY_SIZE_HARD_ALLOWANCE_CHARS = 32_000
_SUMMARY_SIZE_SOFT_FLOOR_CHARS = 36_000
_SUMMARY_SIZE_HARD_FLOOR_CHARS = 56_000
# Floors: trimming never leaves a section emptier than this (except the last-resort hard clamp).
_SUMMARY_USER_MESSAGES_FLOOR_CHARS = 4_000
_SUMMARY_ANCHOR_FLOOR_CHARS = 1_500
_SUMMARY_HISTORY_FLOOR_CHARS = 2_000
# Sections the summarizer grows by appending; only their oldest lines are dropped. The detailed log absorbs the
# trim first, then the numbered completed-actions list. Heading identity is case-insensitive, whitespace-collapsed
# and drops a trailing qualifier, so a summarizer that writes ``## detailed session log`` or
# ``## Completed Actions (oldest first)`` is still the same section. Ordered: each key owns exactly one trimmer.
_SUMMARY_HISTORY_HEADING_KEYS = ("## detailed session log", "## completed actions")
# Sections no trimmer may touch: the preamble, the machine-parsed task snapshot (both its current and legacy
# headings, which ``HISTORICAL_TASK_SECTION_RE`` accepts) and the recovery footer.
_SUMMARY_PROTECTED_HEADINGS = frozenset({HISTORICAL_TASK_HEADING, _LEGACY_ACTIVE_TASK_HEADING, _LEAN_RECOVERY_HEADING})
_GUARD_MARKER = "[... {count} older line(s) elided by the summary size guard ...]\n"
_GUARD_CHAR_MARKER = "\n[... {count} character(s) elided by the summary size guard ...]\n"
# The task snapshot is machine-parsed and can never be dropped, but ``_ground_historical_task_snapshot``
# prepends its heading to a reply that may have no heading of its own, so a whole runaway reply can ride inside
# the protected block. This final fallback keeps the heading and this many chars of the leading grounded
# snapshot lines (the deterministic ``User asked ...`` lines are short), then elides the rest head+tail.
_SUMMARY_TASK_SNAPSHOT_PRESERVE_CHARS = 2_000
_SUMMARY_PROTECTED_TASK_HEADINGS = frozenset({HISTORICAL_TASK_HEADING, _LEGACY_ACTIVE_TASK_HEADING})


def _summary_heading_key(heading: str) -> str:
    """A heading's identity: lower-cased, whitespace collapsed, a trailing ``(...)`` qualifier dropped."""
    return re.sub(r"\s*\([^)]*\)\s*$", "", " ".join((heading or "").strip().lower().split()))


def _heading_key_is(key: str):
    """A matcher for one history-heading identity, tolerant of case and a trailing qualifier."""
    return lambda heading: bool(heading) and _summary_heading_key(heading) == key


def _summary_size_caps(summary_budget: int, *, tiered: bool = False) -> tuple[int, int]:
    """``(soft, hard)`` character bounds for a summary whose LLM body was asked to fit *summary_budget* tokens.

    The tiered layout carries fixed section budgets (a <=6 KB working state, a <=12 KB ledger, the retrieval
    map), so its bounds are fixed too instead of scaling with a summary budget the model never respected.
    """
    if tiered:
        return _TIERED_SOFT_CHARS, _TIERED_HARD_CHARS
    budget_chars = max(0, int(summary_budget or 0)) * _CHARS_PER_TOKEN
    soft = max(_SUMMARY_SIZE_SOFT_FLOOR_CHARS, budget_chars + _SUMMARY_MECHANICAL_ALLOWANCE_CHARS)
    hard = max(_SUMMARY_SIZE_HARD_FLOOR_CHARS,
               int(budget_chars * _SUMMARY_SIZE_HARD_FACTOR) + _SUMMARY_SIZE_HARD_ALLOWANCE_CHARS)
    return soft, hard


def _keep_block_trailer(original: str, rebuilt: str) -> str:
    """*rebuilt* with the blank lines that separated *original* from the next block (they ride the block)."""
    stripped = original.rstrip("\r\n")
    return rebuilt + original[len(stripped):]


def _trim_quoted_blocks(block: str, excess: int, floor: int, *, keep_at_least_one: bool = True) -> str:
    """*block* without its oldest quoted user messages, dropping until *excess* is covered or *floor* reached."""
    heading, body = _block_heading_body(block)
    blocks = _user_quote_blocks(body)
    if not blocks:
        return block
    target = max(floor if keep_at_least_one else 0, len(body) - max(0, excess))
    while len(blocks) > (1 if keep_at_least_one else 0) and len(_render_user_body(blocks)) > target:
        blocks.pop()
    if not blocks:
        return ""
    return _keep_block_trailer(block, heading + _render_user_body(blocks))


def _render_user_body(blocks: list[str]) -> str:
    """The inside of a user-message section (leading newline, quotes, note) for *blocks*."""
    return ("\n" + "\n\n".join("> " + text.replace("\n", "\n> ") for text in blocks)
            + _USER_MESSAGES_NOTE) if blocks else ""


def _trim_anchor_lines(block: str, excess: int, floor: int, *, keep_at_least_one: bool = True) -> str:
    """*block* without its tail (least important) anchor lines, until *excess* is covered or *floor* reached.

    When one category alone is over the target (a ``files:`` line with hundreds of paths), its value list is
    cut at the tail instead. Dropping lines cannot shrink that case, and a Tier-3 section that cannot give way
    would push the next trimmer — the append-only ledger — below its floor.
    """
    heading, body = _block_heading_body(block)
    lines = list(_anchor_entries(body).items())
    rendered = [f"{label}: " + ", ".join(values) for label, values in lines if values]
    if not rendered:
        return block
    target = max(floor if keep_at_least_one else 0, sum(len(line) + 1 for line in rendered) - max(0, excess))
    while len(rendered) > (1 if keep_at_least_one else 0) and sum(len(line) + 1 for line in rendered) > target:
        rendered.pop()
    if len(rendered) == 1 and len(rendered[0]) > target:
        # One category alone can exceed the target: keep its highest-priority values (a single runaway value is
        # truncated, never dropped) so the retrieval map can always make room for the ledger.
        label, _, values = rendered[0].partition(": ")
        line = _fit_anchor_line(f"{label}: ", values.split(", "), target, allow_truncate=True)
        rendered = [line] if line else []
    if not rendered:
        return ""
    return _keep_block_trailer(block, heading + "\n" + "\n".join(rendered) + _ANCHOR_NOTE)


def _trim_history_block(block: str, excess: int, floor: int, *, keep_at_least_one: bool = True) -> str:
    """*block* keeping only its newest tail lines, until *excess* is covered or *floor* reached.

    ``## Detailed Session Log`` is oldest-first and ``## Completed Actions`` numbers upward, so the tail is
    the newest work; the active working sections are never trimmed at all."""
    heading, body = _block_heading_body(block)
    lines = body.splitlines(keepends=True)
    if not lines:
        return block
    # Reserve the marker's own length: dropping lines must cover the excess plus the note that says so,
    # otherwise a trim lands a few dozen chars over its target and the guard never reaches the bound.
    marker_allowance = len(_GUARD_MARKER.format(count=len(lines)))
    target = max(floor if keep_at_least_one else 0,
                 len(body) - max(0, excess) - marker_allowance)
    kept: list[str] = []
    used = 0
    for line in reversed(lines):
        if keep_at_least_one and not kept and len(line) > target:
            kept.append(line)  # never drop the newest line itself
            break
        if used + len(line) > target:
            break
        kept.append(line)
        used += len(line)
    kept.reverse()
    dropped = len(lines) - len(kept)
    if not kept:
        return ""
    return _keep_block_trailer(block, heading + "\n\n" + (_GUARD_MARKER.format(count=dropped) if dropped else "") + "".join(kept))


def _clip_milestone(line: str, limit: int) -> str:
    """*line* shortened to *limit* characters while keeping its ``- `` bullet (the ledger's structure)."""
    if len(line) <= limit:
        return line
    body = line.removeprefix("- ")
    return "- " + body[: max(1, limit - 3)].rstrip() + "…"


def _trim_milestone_lines(block: str, excess: int, floor_lines: int, *, keep_at_least_one: bool = True) -> str:
    """*block* keeping only its newest ledger entries, until *excess* is covered or *floor_lines* reached.

    The ledger is append-only and oldest-first, so the tail is the newest history. Entries are dropped from
    the front; if a floor is reached while the section is still oversized (one runaway bullet), the kept
    entries are shortened in place instead — the newest milestone never disappears.
    """
    heading, body = _block_heading_body(block)
    lines = _milestone_lines(body)
    if not lines:
        return block
    floor = int(floor_lines or 0)
    if keep_at_least_one:
        floor = max(1, floor)
    floor = min(floor, len(lines))
    marker_allowance = len(_GUARD_MARKER.format(count=len(lines)))
    target = max(0, len(body) - max(0, excess) - marker_allowance)
    kept = list(lines)
    while len(kept) > floor and len("\n".join(kept)) > target:
        kept.pop(0)
    if kept and target > 0 and len("\n".join(kept)) > target:
        # A floor of meaningful entries outranks the byte target: shorten each entry, never drop the bullet.
        per_line = max(200, target // max(1, len(kept)))
        kept = [_clip_milestone(line, per_line) for line in kept]
    if not kept:
        return ""
    dropped = len(lines) - len(kept)
    note = _GUARD_MARKER.format(count=dropped) if dropped else ""
    return _keep_block_trailer(block, heading + "\n" + note + "\n".join(kept))


def _trim_flood_body(body: str, target: int) -> str:
    """*body* cut to about *target* characters, keeping its head and tail and marking the elided middle.

    Works on characters, not lines: a single very long line with no newline is sliced the same way a long
    paragraph is, so the catch-all can always make progress.
    """
    if len(body) <= target:
        return body
    if target <= 0:
        return ""
    keep = max(0, target - len(_GUARD_CHAR_MARKER.format(count=len(body))))
    for _ in range(4):
        head = keep * 2 // 3
        tail = keep - head
        dropped = len(body) - head - tail
        marker = _GUARD_CHAR_MARKER.format(count=dropped)
        lowered = max(0, target - len(marker))
        if lowered == keep:
            break
        keep = lowered
    head = keep * 2 // 3
    tail = keep - head
    dropped = len(body) - head - tail
    marker = _GUARD_CHAR_MARKER.format(count=dropped)
    out = body[:head] + marker + (body[-tail:] if tail else "")
    return out if len(out) <= target else out[:target]


def _catchall_body(block: str, protected: frozenset[str] = _SUMMARY_PROTECTED_HEADINGS) -> str:
    """The trimmable body of *block*: ``""`` for a protected heading or an empty block.

    A heading-less block has no heading line to split off — its first line is content, so the whole block is
    its body. Splitting on the first newline instead used to drop line 1 and collapse a single-line block to
    ``""``, which made the catch-all unable to shrink it.
    """
    block = block.removeprefix(SUMMARY_PREFIX)
    heading, body = _block_heading_body(block)
    if heading in protected:
        return ""
    if not heading:
        body = block
    return body if body.strip() else ""


def _trim_catchall_block(
    block: str, excess: int, protected: frozenset[str] = _SUMMARY_PROTECTED_HEADINGS,
) -> str:
    """*block* with *excess* characters removed from its non-protected body, head and tail kept.

    The ``SUMMARY_PREFIX`` preamble is kept verbatim and only the prose after it is trimmed; a heading rides
    with its body. A heading-less block keeps its first line as content rather than treating it as a heading.
    A protected section is returned unchanged.
    """
    if not block or excess <= 0:
        return block
    if block.startswith(SUMMARY_PREFIX):
        rest = block.removeprefix(SUMMARY_PREFIX)
        return SUMMARY_PREFIX + _trim_catchall_block(rest, excess, protected)
    heading, body = _block_heading_body(block)
    if heading in protected:
        return block
    if not heading:
        # Never split off line 1: for heading-less prose it is content, not a heading.
        body = block.rstrip("\r\n")
    trimmed = _trim_flood_body(body, max(0, len(body) - excess))
    if not trimmed.strip():
        return ""
    if heading:
        trailer = block[len(block.rstrip("\r\n")):]
        return heading + "\n" + trimmed.rstrip("\r\n") + trailer
    return _keep_block_trailer(block, trimmed)


def _trim_protected_task_block(block: str, excess: int) -> str:
    """*block* with *excess* characters squeezed out of an oversized task-snapshot body.

    ``_ground_historical_task_snapshot`` prepends ``## Historical Task Snapshot`` to the summarizer's reply, so a
    heading-less runaway reply is attached to the protected block and no other trimmer may touch it. Keep the
    heading and the leading deterministic snapshot lines verbatim, then elide the remaining body head+tail. The
    body always stays non-empty so ``HISTORICAL_TASK_SECTION_RE`` and ``classify_summary_content`` still pass.
    """
    heading, body = _block_heading_body(block)
    if heading not in _SUMMARY_PROTECTED_TASK_HEADINGS or excess <= 0:
        return block
    trailer = block[len(block.rstrip("\r\n")):]
    body = body.rstrip("\r\n")
    preserved = body[:min(len(body), _SUMMARY_TASK_SNAPSHOT_PRESERVE_CHARS)]
    rest = body[len(preserved):]
    budget = len(block) - excess - (len(heading) + 1 + len(preserved) + len(trailer))
    if budget <= 0:
        # Even the grounded prefix does not fit: keep the heading and a one-character body so it still parses.
        return heading + "\n" + (preserved[:1] or "…") + trailer
    squeezed = _trim_flood_body(rest, budget)
    rebuilt = heading + "\n" + preserved + squeezed
    return (rebuilt if rebuilt[len(heading) + 1:].strip() else rebuilt + "…") + trailer


def _guard_summary_size(summary: str, summary_budget: int, *, tiered: bool = False) -> str:
    """Bound a summary the summarizer let run away, without touching the sections the transcript contract needs.

    Never modified: the ``SUMMARY_PREFIX`` preamble and the ``## Context Recovery`` footer. Trimmed in order,
    oldest first, only as far as needed: quoted user messages, anchor lines, then the append-heavy history
    sections. If the document is still over the hard bound, a catch-all squeezes the largest remaining
    non-protected body section (``## Critical Context``, heading-less prose, ...). A heading-less runaway reply
    can also ride inside ``## Historical Task Snapshot`` (machine-parsed by the restore path), so a final
    fallback keeps that heading and its grounded snapshot lines and elides only the excess body — the hard
    bound always holds and an oversized summary can never be stored.

    *tiered* applies the tiered layout's fixed bounds and its own trim order. Tier 3 is spent first: the
    quoted user messages and then the ``## Anchor Index`` are trimmed down to their floors
    (``_TIERED_USER_MESSAGES_FLOOR_CHARS`` / ``_TIERED_ANCHOR_FLOOR_CHARS``, and never below one quote / one
    category). Only if the document is STILL over ``soft`` once both sit at their floors is the code-managed
    ``## Milestone Ledger`` trimmed, oldest entries first and never below ``_TIERED_LEDGER_FLOOR_LINES``. The
    sum of the fixed budgets (``soft``) is what makes a ledger inside its own budget survive untouched. Only
    after that fallback pass, and only if the document is still over ``hard``, may Tier 3 drop below its
    floors.
    """
    if not summary:
        return summary
    soft, hard = _summary_size_caps(summary_budget, tiered=tiered)
    if len(summary) <= soft:
        return summary
    blocks = _split_lean_sections(summary)

    def heading_is(block: str) -> str:
        return _block_heading_body(block)[0]

    def user_messages(heading: str) -> bool:
        return heading == _LEAN_USER_MESSAGES_HEADING

    def anchor_index(heading: str) -> bool:
        return heading == _LEAN_ANCHOR_HEADING

    if tiered:
        # Trim order = what gives up first. Tier 3 (the retrieval map) goes first: it is the only tier whose
        # content can be rebuilt with session_search, so it gives way before the append-only ledger. The
        # ledger is trimmed third and only after both Tier-3 sections have reached their 4 KB floors — with
        # those floors the whole layout fits under the soft cap, so a ledger inside its own budget is never
        # elided at all. That order is what the A/B replay showed: trimming the ledger first cost 60% of the
        # emitted milestones and dropped strict needle recall from 85% to 30%.
        tier3_trimmers: list[tuple] = [
            (user_messages, _trim_quoted_blocks, _TIERED_USER_MESSAGES_FLOOR_CHARS),
            (anchor_index, _trim_anchor_lines, _TIERED_ANCHOR_FLOOR_CHARS),
        ]
        trimmers: list[tuple] = [
            *tier3_trimmers,
            (lambda heading: heading == _TIERED_MILESTONE_HEADING,
             _trim_milestone_lines, _TIERED_LEDGER_FLOOR_LINES),
        ]
    else:
        tier3_trimmers = []
        trimmers = [
            (user_messages, _trim_quoted_blocks, _SUMMARY_USER_MESSAGES_FLOOR_CHARS),
            (anchor_index, _trim_anchor_lines, _SUMMARY_ANCHOR_FLOOR_CHARS),
        ]
    trimmers.extend((_heading_key_is(key), _trim_history_block, _SUMMARY_HISTORY_FLOOR_CHARS)
                    for key in _SUMMARY_HISTORY_HEADING_KEYS)

    def total() -> int:
        return sum(len(block) for block in blocks)

    for matches, trim, floor in tier3_trimmers:
        # Tier 3 gives way first, all the way to its floors. The retrieval map is the only tier whose content is
        # rebuildable with session_search, and with both floors in place the rest of the layout fits the soft
        # cap — so a ledger inside its own budget must never lose an entry to a fat quote section. This runs as
        # its own pass (not as part of the loop below, which only trims by the current excess) so the order is
        # not "every section gives up a proportional slice".
        if total() <= soft:
            break
        for index, block in enumerate(blocks):
            if matches(heading_is(block)):
                blocks[index] = trim(block, len(block), floor)
                break

    for target in (soft, hard):
        # Converge: one trimmer pass can stop a few chars short (a section's own note, a block trailer), so
        # repeat while the document still shrinks. Bounded, and a pass that changes nothing ends it (floors).
        for _pass in range(4):
            pass_total = total()
            for matches, trim, floor in trimmers:
                excess = total() - target
                if excess <= 0:
                    break
                for index, block in enumerate(blocks):
                    if matches(heading_is(block)):
                        blocks[index] = trim(block, excess, floor)
                        break
            if total() <= target or total() == pass_total:
                break
    tier3_trims = (_trim_quoted_blocks, _trim_anchor_lines)
    if total() > hard:
        # Still over the hard bound after the floor pass: the protected sections alone cannot fit, so each
        # trimmable section gives up everything past its floor (and then its last line) rather than overrun.
        # The Milestone Ledger keeps its line floor (code-managed dated history), and in the tiered layout so
        # does Tier 3, so the catch-all below squeezes the Tier-1 prose first.
        for matches, trim, _floor in trimmers:
            if trim is _trim_milestone_lines or (tiered and trim in tier3_trims):
                continue
            excess = total() - hard
            if excess <= 0:
                break
            for index, block in enumerate(blocks):
                if matches(heading_is(block)):
                    blocks[index] = trim(block, excess, 0, keep_at_least_one=False)
                    break

    tier3_headings = frozenset({_LEAN_USER_MESSAGES_HEADING, _LEAN_ANCHOR_HEADING})
    history_protected = _SUMMARY_PROTECTED_HEADINGS | ({_TIERED_MILESTONE_HEADING} if tiered else set())

    def catchall(protected: frozenset[str]) -> None:
        # A section no targeted trimmer owns (``## Critical Context``, ``## Relevant Files``, ``## Key
        # Decisions``, ``## Previous Summary Snapshot``, heading-less prose) is squeezed head+tail, largest
        # first, until the hard bound holds. Deterministic: ties go to the earlier block.
        while total() > hard:
            excess = total() - hard
            candidates = [index for index, block in enumerate(blocks) if _catchall_body(block, protected)]
            if not candidates:
                break
            index = max(candidates, key=lambda i: (len(blocks[i]), -i))
            trimmed = _trim_catchall_block(blocks[index], excess, protected)
            if trimmed == blocks[index]:
                break  # nothing left that can shrink: only protected content remains
            blocks[index] = trimmed

    catchall(history_protected | (tier3_headings if tiered else frozenset()))
    if tiered and total() > hard:
        # Last resort: the ledger is at its floor and every Tier-1 section has been squeezed, so Tier 3 now
        # gives up everything past its floor (and finally its last quote / category) rather than overrun.
        for matches, trim, _floor in trimmers:
            if trim not in tier3_trims:
                continue
            excess = total() - hard
            if excess <= 0:
                break
            for index, block in enumerate(blocks):
                if matches(heading_is(block)):
                    blocks[index] = trim(block, excess, 0, keep_at_least_one=False)
                    break
        catchall(history_protected)
    if total() > hard:
        catchall(_SUMMARY_PROTECTED_HEADINGS)
    # Final bounded fallback: no trimmer above may touch the task snapshot, yet ``_ground_historical_task_snapshot``
    # attaches a heading-less runaway reply to it, so the protected block itself can be the reason the document is
    # over the hard bound. Keep the heading and the grounded snapshot lines, elide the excess body head+tail.
    while total() > hard:
        excess = total() - hard
        task_blocks = [index for index, block in enumerate(blocks)
                       if _block_heading_body(block)[0] in _SUMMARY_PROTECTED_TASK_HEADINGS]
        if not task_blocks:
            break
        index = max(task_blocks, key=lambda i: (len(blocks[i]), -i))
        trimmed = _trim_protected_task_block(blocks[index], excess)
        if trimmed == blocks[index]:
            break
        blocks[index] = trimmed
    return "".join(block for block in blocks if block.strip())



logger = logging.getLogger(__name__)


# Summary-route pin lives in a ContextVar (not on the shared compressor) so the retry after a stalled
# summary sees it while the detached stalled worker does not. A stall raises nothing, so the aux client's
# exception-path fallback never fires; the host pins a fallback route for exactly ONE retry (the sole aux
# call per compaction). The main-model retry must NOT re-issue the pin.
# ── Pinned summary route ───────────────────────────────────────────────── The summary call normally
# resolves its provider/model from ``auxiliary.compression``. One caller needs to override that for a single
# attempt: after the host's progress-aware timeout aborts a stalled summary (#78981),
# ``agent.conversation_compression`` re-runs compression with the route pinned to a configured
# ``fallback_chain`` entry. Nothing raised out of the stalled call, so the auxiliary client's own fallback
# handling — which only runs from its exception path — never saw that failure. A ContextVar, not an
# attribute on the compressor: the aborted worker is detached and still alive on the pool, and the
# compressor object is shared with it. Context is copied per worker (``propagate_context_to_thread``), so
# the pin reaches the retry's whole synchronous call chain and cannot leak into the stalled attempt or any
# unrelated auxiliary call. Coverage is the single ``_generate_summary`` LLM call only. That is one call per
# compression run (its only non-recursive call site is the compress path; the two recursive calls are the
# deliberate main-model retry that must NOT re-issue the pin). The summary call is the ONLY auxiliary LLM
# call a lean compaction attempt makes (#96603) — there are no sibling digest calls.
_SUMMARY_ROUTE_PIN: contextvars.ContextVar[Optional[dict[str, Any]]] = (
    contextvars.ContextVar("hermes_summary_route_pin", default=None)
)

# ``timeout`` is included so a fallback entry keeps its own deadline.
_PINNED_ROUTE_FIELDS: tuple[str, ...] = ("provider", "model", "base_url", "api_key", "api_mode", "timeout")


@contextlib.contextmanager
def pin_summary_route(route: Optional[dict[str, Any]]):
    """Pin the next summary LLM call to an explicit route; ``None`` is a no-op. Re-entrant: restores the prior pin."""
    token = _SUMMARY_ROUTE_PIN.set(route if isinstance(route, dict) else None)
    try:
        yield
    finally:
        _SUMMARY_ROUTE_PIN.reset(token)


def take_pinned_summary_route() -> Optional[dict[str, Any]]:
    """Read and consume the pinned summary route (single use: the main-model retry must not re-issue it)."""
    route = _SUMMARY_ROUTE_PIN.get()
    if route is not None:
        _SUMMARY_ROUTE_PIN.set(None)
    return route


# Pinned route that names NO summary model: compress() skips the summary LLM and inserts its deterministic
# fallback summary instead (``abort_on_summary_failure`` still aborts). The host pins it when the summary
# route stalls again after a stall-class backoff already burned one idle window (#112420), so a provably
# unhealthy route degrades once instead of re-entering the same silent stream every turn.
DETERMINISTIC_SUMMARY_ROUTE: dict[str, Any] = {"label": "deterministic fallback summary", "deterministic": True}


def take_deterministic_summary_pin() -> bool:
    """Consume the pin when it is the deterministic sentinel; a real route (or no pin) is left in place."""
    route = _SUMMARY_ROUTE_PIN.get()
    if not (isinstance(route, dict) and route.get("deterministic") is True):
        return False
    _SUMMARY_ROUTE_PIN.set(None)
    return True


def _pinned_summary_call_kwargs() -> dict[str, Any]:
    """Consume the pinned route as explicit ``call_llm`` keyword arguments."""
    route = take_pinned_summary_route() or {}
    return {field: route[field] for field in _PINNED_ROUTE_FIELDS if route.get(field) not in (None, "")}


# Bounded probe: catch the restored head plus a few stacked handoff/ack turns
# without treating arbitrary summary-looking live-tail rows as proof of a resume.
_RESTART_HANDOFF_PROBE_EXTRA_MESSAGES = 4


_MIN_SUMMARY_TOKENS = 2000
_SUMMARY_RATIO = 0.20
# Summaries above ~10K tokens are themselves a context-pressure source.
_SUMMARY_TOKENS_CEILING = 10_000

# Prompt-side char cap on the serialized turn block (~40K tokens; head+tail kept,
# see _bound_summary_input). NEVER add a max_tokens wire cap on the summary call.
_SUMMARY_INPUT_MAX_CHARS = 160_000

_CHARS_PER_TOKEN = CHARS_PER_TOKEN
_SUMMARY_FAILURE_COOLDOWN_SECONDS = 600

# Fallback handoff preserves continuity anchors only, not a transcript copy.
_FALLBACK_SUMMARY_MAX_CHARS = 8_000
_FALLBACK_PREVIOUS_SUMMARY_MAX_CHARS = 3_000
_FALLBACK_TURN_MAX_CHARS = 700
_AUTO_FOCUS_MAX_TURNS = 3
_AUTO_FOCUS_TURN_MAX_CHARS = 260
_AUTO_FOCUS_MAX_CHARS = 700
_ACTIVE_TASK_MAX_CHARS = 1400
# Hard floor of verbatim recent messages when the budget is exhausted; using the
# full protect_last_n would recreate the nothing-compactable large-tool-output case.
_MAX_TAIL_MESSAGE_FLOOR = 8

# Under pressure, demote large tool outputs even inside the protected region but
# keep this many trailing messages verbatim.
_PRESSURE_KEEP_RECENT_MESSAGES = 3
# Newest image-bearing tool results kept verbatim; older image payloads retire
# even inside protect_last_n (matches the Anthropic adapter's keep-window).
# Native vision_analyze / computer_use screenshots that sit inside the protected tail cannot be demoted by
# pass 2, so they ride every later request until anti-thrash disables compression (#92699).
# Compaction window only. The send path's same-valued OUTBOUND_IMAGE_FLOOR (agent/image_eviction_policy.py)
# is a satisfiability floor with different semantics; do not merge the two.

# Below this window the threshold is floored (raise-only): at 50% the incompressible
# floor eats the reclaimed headroom and compaction re-fires every 1-2 turns.
_SMALL_CTX_WINDOW_LIMIT = 512_000
_SMALL_CTX_THRESHOLD_PERCENT = 0.75




# Per-section summarizer instructions, keyed by "the transcript has a real user turn". Wording
# is deliberately plain: Azure/OpenAI content filters have flagged stronger "injection" /
# "do not respond" framing. Prompt text is byte-pinned — restructure code around it only.


class ContextCompressor(
    SummaryGenerationMixin,
    HandoffAndInflightMixin,
    SummaryDispatchMixin, SummaryInputSamplingMixin, PreLlmSkipMixin, CompressionTelemetryMixin,
    ProactivePruneMixin, CompactionWindowMixin, DurableStateMixin, ContextEngine,
):
    """Default context engine: prune tool results, protect head/tail, summarize the middle
    with an LLM, and iteratively update the previous summary on later compactions."""

    @property
    def name(self) -> str:
        return "compressor"

    @staticmethod
    def _summary_call_llm():
        return call_llm

    @staticmethod
    def _summary_monotonic() -> float:
        return time.monotonic()

    @staticmethod
    def _take_pinned_summary_call_kwargs() -> dict[str, Any]:
        return _pinned_summary_call_kwargs()

    def on_session_reset(self) -> None:
        """Reset all per-session state for /new or /reset."""
        super().on_session_reset()
        self._forget_prepared_summary()
        self._reset_session_compaction_state()

    def _emit_init_summary_once(self) -> None:
        """Emit the init log line once, on first context-length resolution (keeps __init__ non-blocking)."""
        if not getattr(self, "_log_init_summary", False):
            return
        self._log_init_summary = False
        logger.info(
            "Context compressor initialized: model=%s context_length=%d threshold=%d (%.0f%%) "
            "target_ratio=%.0f%% tail_budget=%d provider=%s base_url=%s",
            self.model, self._resolved_context_length, self.threshold_tokens,
            self.threshold_percent * 100, self.summary_target_ratio * 100,
            self.tail_token_budget,
            self.provider or "none", self.base_url or "none",
        )

    def _resolve_context_length(self) -> int:
        """Resolve and cache the model's context length on first access."""
        if self._resolved_context_length is None:
            self._resolved_context_length = get_model_context_length(
                self.model, base_url=self.base_url, api_key=self.api_key, config_context_length=self._config_context_length,
                provider=self.provider, custom_providers=self.custom_providers)
            self._context_default = (self.model, self.base_url, last_defaulted_context_length())  # agent.compaction.anchors label
            # Raise-only small-context floor; must run after context_length resolves and before threshold_tokens derives.
            self.threshold_percent = self._effective_threshold_percent(self._resolved_context_length, self._base_threshold_percent)
            self._emit_init_summary_once()
        return self._resolved_context_length

    @property
    def context_length(self) -> int:
        return self._resolve_context_length()

    @context_length.setter
    def context_length(self, value: int) -> None:
        # Re-assigning the SAME window must not wipe runtime corrections to derived budgets.
        if value == getattr(self, "_resolved_context_length", None):
            return
        self._resolved_context_length = value
        # Re-apply the raise-only floor so percent and tokens derive from the same window.
        _base = getattr(self, "_base_threshold_percent", None)
        if _base is not None:
            self.threshold_percent = self._effective_threshold_percent(value, _base)
        self._threshold_tokens = self._tail_token_budget = self._max_summary_tokens = None
        self._emit_init_summary_once()

    @property
    def threshold_tokens(self) -> int:
        if self._threshold_tokens is None:
            # Resolve the window first: it may floor threshold_percent as a side effect.
            _ctx = self.context_length
            self._threshold_tokens = self._compute_threshold_tokens(_ctx, self.threshold_percent, self.max_tokens)
            self._apply_threshold_tokens_cap()
        return self._threshold_tokens

    @threshold_tokens.setter
    def threshold_tokens(self, value: int) -> None:
        self._threshold_tokens = value

    @property
    def tail_token_budget(self) -> int:
        if self._tail_token_budget is None:
            if getattr(self, "tail_mode", "lean") == "lean":
                # Lean mode: tail is a small clamped recency window; the summary carries continuity.
                budget = lean_tail_budget(self.context_length, self.threshold_tokens)
            else:
                budget = int(self.threshold_tokens * self.summary_target_ratio)
            if self.context_length > 0:
                budget = min(budget, int(self.context_length * TAIL_MAX_CONTEXT_FRACTION))
            self._tail_token_budget = max(1, budget)
        return self._tail_token_budget

    @tail_token_budget.setter
    def tail_token_budget(self, value: int) -> None:
        self._tail_token_budget = value

    @property
    def policy(self) -> CompactionPolicy:
        """Frozen ``CompactionPolicy`` snapshot reflecting this compressor's resolved window and budgets."""
        ctx = self.context_length
        learned = self.__dict__.get("_learned_image_tokens")
        img_cost = learned if isinstance(learned, int) and learned > 0 else _POLICY_DEFAULT_IMAGE_COST
        return CompactionPolicy(
            enabled=True,
            context_length=ctx,
            threshold=self.threshold_tokens,
            tail_budget=self.tail_token_budget,
            protect_first_n=self.protect_first_n,
            protect_last_n=self.protect_last_n,
            max_attempts=3,
            abort_on_failure=bool(self.abort_on_summary_failure),
            input_window=self._effective_input_window(ctx, self.max_tokens),
            image_cost=img_cost,
        )

    @property
    def compaction_session(self) -> CompactionSession:
        """The session every automatic admission is decided by: its window follows :attr:`policy`
        (not the base ``engine_policy``) and its latches are adopted from this compressor's durable
        fields on every read."""
        session = self._compaction_session
        if session is None:
            session = self._compaction_session = CompactionSession(self.policy)
        else:
            session.rebase(self.policy)
        session.guard_snapshot = self._guard_snapshot()
        return session

    @property
    def max_summary_tokens(self) -> int:
        if self._max_summary_tokens is None:
            self._max_summary_tokens = min(int(self.context_length * 0.05), _SUMMARY_TOKENS_CEILING)
        return self._max_summary_tokens

    @max_summary_tokens.setter
    def max_summary_tokens(self, value: int) -> None:
        self._max_summary_tokens = value

    def on_session_end(self, session_id: str, messages: list[dict[str, Any]]) -> None:
        """Clear all per-session compaction state at a real session boundary.
        Session end (CLI exit, gateway expiry, id rotation) — NOT /new or /reset. Every per-session
        flag/counter can contaminate the next live session (suppressed compression, stale cooldowns,
        misleading warnings), so the whole surface is reset here.

        Session end (CLI exit, gateway expiry, session-id rotation) goes through this method rather than
        ``on_session_reset()`` (/new, /reset). The original fix (#38788) only cleared ``_previous_summary``,
        but the same cross-session contamination risk applies to every per-session variable that
        ``on_session_reset()`` clears: stale ``_ineffective_compression_count`` can suppress compression in
        a subsequent live session; ``_summary_failure_cooldown_until`` can block summary generation;
        ``_last_compress_aborted`` can make callers think compression is still aborted;
        ``_last_aux_model_failure_*`` can surface stale error warnings; ``_last_summary_dropped_count`` /
        ``_last_summary_fallback_used`` can produce misleading user warnings.
        """
        self._save_prepared_summary()
        self._reset_session_compaction_state()

    def _reset_real_usage_pairing(self) -> None:
        """Forget the real-usage state read by real_usage_pending()."""
        self.last_real_prompt_tokens = self.last_compression_rough_tokens = 0
        self.awaiting_real_usage_after_compression = self._provider_omits_usage = False

    def _reset_session_compaction_state(self) -> None:
        """Shared per-session reset for /new, /reset and session end."""
        if self._compaction_session is not None:
            self._compaction_session.reset()
        # A handoff may carry role="user" only for alternation, so role alone can't prove a human turn existed.
        self._previous_summary = self._summary_has_user_turn = self._last_summary_error = None
        self._carried_lean_sections_state = {}
        # Monotonic per-compaction counter. A prepared pass records the value it started from, so adopting its
        # summary can tell whether a newer compaction already advanced the live carried mechanical sections.
        self._summary_success_seq = 0
        self._last_aux_model_failure_error = self._last_aux_model_failure_model = None
        # The model the aux lane actually resolved for the most recent summary call (an ``auto`` route
        # may differ from ``summary_model``/``model``). Recorded so a failed auto-resolved model is
        # named in the user-visible warning and falls back to the main model (#116472).
        self._last_aux_resolved_model = None
        self._consecutive_timeout_failures = self._consecutive_truncation_failures = 0
        # Sustained-overload escalation bookkeeping (#123167): per-session, reset by success.
        self._consecutive_overload_aborts = 0
        self._last_summary_overload_degraded = False
        # Turns unrecoverably dropped by a static fallback, so callers can warn.
        self._last_summary_dropped_count = 0
        self._last_summary_fallback_used = self._last_feasibility_skip = False
        self._last_compression_savings_pct = 100.0
        self._ineffective_compression_count = 0
        # Wall-clock probe deadline; 0.0 = unarmed (durable copy re-read via _load_anti_thrash_recovery_deadline).
        self._anti_thrash_recovery_deadline = self._structural_no_op_backoff_until = 0.0
        self._structural_no_op_len = 0
        # Observability only; never feeds the strike latch or the fallback streak.
        self._prellm_skip_count = 0
        # Only a healthy completed summary resets this; ordinary fitting responses do not.
        self._fallback_compression_streak = 0
        # Wall-clock time of the next summary-model probe while the fallback streak benches it; 0.0 = unarmed.
        self._fallback_probe_at = 0.0
        # Armed at a completed boundary; consumed by the next real prompt count in update_from_response().
        self._verify_compaction_cleared_threshold, self._refill_watch = False, RefillWatch()
        # Lets the boundary wrapper tell a completed rewrite from a no-op without inferring from length.
        self._last_compression_made_progress = False
        # Transient summary errors must not block a fresh session.
        self._summary_failure_cooldown_until = 0.0
        # True while the local cooldown failed to persist: an empty durable row then means unknown, not cleared.
        self._cooldown_persist_failed = False
        # Callers read this to know compression was attempted but aborted (freeze until manual /compress).
        self._last_compress_aborted = self._last_compress_refused_would_grow = False
        self._context_probed = self._context_probe_persistable = False
        self._reset_real_usage_pairing()
        self._last_compression_telemetry = self._active_compression_telemetry = None
        self._compression_telemetry_seed = None
        self._reset_proactive_prune_rearm()

    def bind_session_state(self, session_db: Any = None, session_id: str = "", *, persistence: Any = None) -> None:
        """Bind the current session row so durable cooldowns can round-trip. ``persistence`` is the storage
        interface handle beside ``session_db``; binding the same store again without one keeps its handle."""
        if (session_id or "") != self._session_id:
            self._save_prepared_summary()
        if persistence is None and session_db is not None and session_db is getattr(self, "_session_db", None):
            persistence = getattr(self, "_persistence", None)
        self._session_db, self._persistence = session_db, persistence
        self._session_id = session_id or ""
        self._summary_failure_cooldown_until = 0.0
        self._cooldown_persist_failed = False
        self._last_summary_error = None
        self._consecutive_truncation_failures = self._fallback_compression_streak = self._consecutive_overload_aborts = 0
        self._consecutive_timeout_failures = self._persisted_timeout_streak()
        self._ineffective_compression_count = self._prellm_skip_count = 0
        self._anti_thrash_recovery_deadline = self._structural_no_op_backoff_until = self._fallback_probe_at = 0.0
        self._reset_proactive_prune_rearm()
        self.get_active_compression_failure_cooldown()
        self._load_fallback_compression_streak()
        self._load_ineffective_compression_count()
        self._load_anti_thrash_recovery_deadline()
        self._load_fallback_probe_at()
        self._load_consecutive_overload_aborts()
        self._load_proactive_prune_rearm_tokens()

    def on_session_start(self, session_id: str, **kwargs) -> None:
        """Bind session-scoped compression state for a new or resumed session."""
        super().on_session_start(session_id, **kwargs)
        boundary_reason = kwargs.get("boundary_reason")
        old_session_id = kwargs.get("old_session_id")
        if "session_db" in kwargs:
            session_db, persistence = kwargs["session_db"], kwargs.get("persistence")
        else:
            session_db, persistence = getattr(self, "_session_db", None), getattr(self, "_persistence", None)
        previous_fallback_streak = self._fallback_compression_streak
        previous_ineffective_count = self._ineffective_compression_count
        previous_overload_aborts = self._consecutive_overload_aborts
        previous_probe_at = self._fallback_probe_at
        if boundary_reason == "compression" and old_session_id:
            # Parent row carries the streak/strike state across the rotation.
            def _parent(method: str, label: str, current: int) -> int:
                found, value = self._durable_read(method, label, int, 0, session_db=session_db, session_id=old_session_id,
                                                  persistence=persistence)
                return value if found and value is not None else current

            previous_fallback_streak = _parent(
                "get_compression_fallback_streak", "compression parent fallback streak", previous_fallback_streak,
            )
            previous_ineffective_count = _parent(
                "get_compression_ineffective_count", "compression parent ineffective count", previous_ineffective_count,
            )
            previous_overload_aborts = _parent(
                "get_compression_overload_streak", "compression parent overload streak", previous_overload_aborts,
            )
        self.bind_session_state(session_db, session_id, persistence=persistence)
        if boundary_reason == "compression":
            # Rotation creates a fresh child row first; carry the streak until boundary bookkeeping persists it.
            self._fallback_compression_streak = previous_fallback_streak
            # The bench probe deadline lives in the model-config blob, which the child row lacks.
            self._set_fallback_probe_at(previous_probe_at)
            # No later bookkeeping writes the strike counter, so persist it onto the child row now (#54923).
            if self._ineffective_compression_count != previous_ineffective_count:
                self._ineffective_compression_count = previous_ineffective_count
                self._persist_ineffective_compression_count()
            # Same for the sustained-overload budget: nothing else writes the child row at the boundary.
            if self._consecutive_overload_aborts != previous_overload_aborts:
                self._consecutive_overload_aborts = previous_overload_aborts
                self._persist_consecutive_overload_aborts()

    def _load_proactive_prune_rearm_tokens(self) -> None:
        """Restore the cache-boundary runway and the cold-prune credit for a resumed durable session."""
        for key in (PROACTIVE_PRUNE_REARM_MODEL_CONFIG_KEY, PROACTIVE_PRUNE_COLD_CREDIT_MODEL_CONFIG_KEY):  # attr == key
            self._load_durable(key, "get_session_model_config_value", "proactive prune runway", int, 0, key, 0)

    def _clear_durable_proactive_prune_rearm(self) -> None:
        """Best-effort removal of the persisted prune-runway keys; transcript untouched."""
        self._durable_write("patch_session_model_config", "proactive prune runway clear", dict(PROACTIVE_PRUNE_MODEL_CONFIG_CLEAR))

    def _persist_fallback_compression_streak(self) -> None:
        self._durable_write("set_compression_fallback_streak", "compression fallback streak", self._fallback_compression_streak)

    def _load_consecutive_overload_aborts(self) -> None:
        """Restore the sustained-overload budget so a fresh compressor bound to a resumed session
        inherits it (#123167 review P1; same contract as the fallback streak, #100185)."""
        self._load_durable("_consecutive_overload_aborts", "get_compression_overload_streak", "compression overload streak", int, 0)

    def _persist_consecutive_overload_aborts(self) -> None:
        self._durable_write("set_compression_overload_streak", "compression overload streak", self._consecutive_overload_aborts)

    def _clear_terminal_summary_failures(self) -> None:
        """Clear every terminal summary-failure flag."""
        for flag, _class, _msg in _TERMINAL_SUMMARY_FAILURES:
            setattr(self, flag, False)

    def _reset_consecutive_overload_aborts(self) -> None:
        """Zero the sustained-overload budget and ALWAYS write the row: the in-memory count is not
        authoritative when two agents share a session, so skipping the write would let another
        agent's streak survive a success or runtime switch."""
        self._consecutive_overload_aborts = 0
        self._persist_consecutive_overload_aborts()

    def _increment_consecutive_overload_aborts(self) -> None:
        """Count one overload abort. The bound row is bumped atomically and is authoritative, so two
        agents on one session cannot lose a strike; memory-only when unbound or the row is missing."""
        found, streak = self._durable_read(
            "increment_compression_overload_streak", "compression overload streak increment", int, 0,
        )
        self._consecutive_overload_aborts = streak if found and streak else self._consecutive_overload_aborts + 1

    def _load_ineffective_compression_count(self) -> None:
        """Load the durable anti-thrash strike count so a restart never disarms a guard."""
        self._load_durable("_ineffective_compression_count", "get_compression_ineffective_count", "compression ineffective count", int, 0)

    def _persist_ineffective_compression_count(self) -> None:
        self._durable_write("set_compression_ineffective_count", "compression ineffective count", self._ineffective_compression_count)

    def _load_anti_thrash_recovery_deadline(self) -> None:
        """Restore the durable recovery deadline (wall-clock epoch); missing storage leaves it disarmed.

        See #100185.
        """
        self._load_durable("_anti_thrash_recovery_deadline", "get_compression_recovery_deadline", "compression recovery deadline", float, 0.0)

    def _set_anti_thrash_recovery_deadline(self, deadline: float) -> None:
        """Set the recovery deadline, persisting on change only (0 = disarmed)."""
        if deadline == self._anti_thrash_recovery_deadline:
            return
        self._anti_thrash_recovery_deadline = deadline
        self._durable_write("set_compression_recovery_deadline", "compression recovery deadline", deadline)

    def _record_ineffective_compression_verdict(self, count: int) -> None:
        """Set the anti-thrash strike counter; persists only on change."""
        if count == self._ineffective_compression_count:
            return
        self._ineffective_compression_count = count
        self._persist_ineffective_compression_count()

    def _record_structural_no_op(self, reason: str, n_messages: int = 0) -> None:
        """Defer retries after a structural no-op WITHOUT striking the anti-thrash breaker.
        Nothing eligible existed, so nothing was "ineffective"; striking would permanently disarm
        auto-compaction on short sessions. The backoff still stops per-turn re-scans. It is a
        verdict about THIS transcript shape: a serving process that keeps the compressor across
        turns (the gateway daemon) lifts it as soon as the transcript has grown (``compress``)."""
        self._structural_no_op_backoff_until = time.monotonic() + self._STRUCTURAL_NO_OP_BACKOFF_SECONDS
        self._structural_no_op_len = int(n_messages or 0)
        if not self.quiet_mode:
            logger.warning(
                "Compression skipped (%s): retrying in %.0fs (structural no-op backoff)", reason,
                self._STRUCTURAL_NO_OP_BACKOFF_SECONDS,
            )

    def record_rejected_compaction(self) -> None:
        """One ineffective strike for a pre-commit rejection; no real-usage arming or streak change (nothing committed)."""
        self._record_ineffective_compression_verdict(self._ineffective_compression_count + 1)
        if not self.quiet_mode:
            logger.warning(
                "Compaction rejected before commit (would grow the transcript); ineffective_compression_count=%d",
                self._ineffective_compression_count,
            )

    def record_completed_compaction(self, *, used_fallback: bool = False, feasibility_skip: bool = False) -> None:
        """Record one completed boundary; ``feasibility_skip`` is streak-neutral but still arms the real-usage verdict."""
        # A completed boundary proves compressibility: lift any structural no-op backoff.
        self._structural_no_op_backoff_until = 0.0
        self._verify_compaction_cleared_threshold = True
        if feasibility_skip:
            # A deliberate pre-LLM summary skip (#60451, benched model) is not a summary-quality verdict: it must
            # neither extend a fallback streak (the streak decides whether the summary model is called)
            # nor reset one (a skip proves nothing about the summary model's health).
            if not self.quiet_mode:
                logger.info(
                    "Compaction completed via pre-LLM summary skip; fallback_compression_streak unchanged (%d)",
                    self._fallback_compression_streak,
                )
            return
        if used_fallback:
            self._fallback_compression_streak += 1
            if not self.quiet_mode:
                logger.warning(
                    "Compaction completed with a deterministic fallback summary. fallback_compression_streak=%d",
                    self._fallback_compression_streak,
                )
        elif self._fallback_compression_streak:
            self._fallback_compression_streak = 0
        self._persist_fallback_compression_streak()
        # Any completed boundary (incl. the degraded fallback) settles the overload budget (#123167).
        self._reset_consecutive_overload_aborts()

    def get_active_compression_failure_cooldown(self, *, refresh: bool = False) -> Optional[dict[str, Any]]:
        """Return the live compression-failure cooldown for the bound session."""
        if refresh:
            # Rollback must distinguish an authoritative empty row from a failed read; the return value can't.
            self._last_cooldown_refresh_was_authoritative = None
        now_mono = time.monotonic()
        local_state = None
        local_remaining = self._summary_failure_cooldown_until - now_mono
        if local_remaining > 0:
            local_state = {
                "cooldown_until": time.time() + local_remaining, "remaining_seconds": local_remaining,
                "error": self._last_summary_error,
            }
            if not refresh:
                return local_state
        session_db = getattr(self, "_session_db", None)
        store = self._store_interface()
        getter = getattr(session_db, "get_compression_failure_cooldown", None) if session_db and store is None else None
        if not getattr(self, "_session_id", "") or (getter is None and store is None):
            return local_state
        try:
            if store is not None:
                now = time.time()
                cooldown = store.messages.read_compression_cooldown(self._session_id, now)
                state = None if cooldown is None else {
                    "cooldown_until": cooldown.until, "remaining_seconds": cooldown.until - now, "error": cooldown.error}
            else:
                state = getter(self._session_id) if callable(getter) else None
        except Exception as exc:
            if refresh:
                self._last_cooldown_refresh_was_authoritative = False
            if isinstance(exc, (sqlite3.Error, PersistenceError)):
                logger.debug("compression failure cooldown lookup failed: %s", exc)
            return local_state
        if refresh:
            self._last_cooldown_refresh_was_authoritative = True
        remaining_seconds = float(state.get("remaining_seconds") or 0.0) if state else 0.0
        if remaining_seconds <= 0:
            # Local cooldown never reached the DB, so an empty row is not evidence it was cleared; keep local.
            if refresh and local_state is not None and self._cooldown_persist_failed:
                return local_state
            if refresh:
                self._summary_failure_cooldown_until, self._last_summary_error = 0.0, None
            return None
        # Hygiene-only cooldowns share the column but are not a 429/aux fault; the in-agent compressor may run.
        # A hygiene write may have overwritten an aux-model row; drop the in-memory cooldown too.
        # Hygiene watchdog timeouts and turn-hold deferrals persist the same column so the pre-agent pass
        # can skip (#74136), but they are not evidence of a 429/aux-model fault. The in-conversation
        # compressor has its own budget and must still be allowed to run (#86972).
        if _is_hygiene_preagent_only_cooldown(state.get("error")):
            self._summary_failure_cooldown_until, self._last_summary_error = 0.0, None
            return None
        self._summary_failure_cooldown_until = now_mono + remaining_seconds
        self._last_summary_error = state.get("error")
        self._cooldown_persist_failed = False
        return {
            "cooldown_until": float(state.get("cooldown_until") or 0.0), "remaining_seconds": remaining_seconds,
            "error": self._last_summary_error,
        }

    def _record_compression_failure_cooldown(self, cooldown_seconds: float, error: Optional[str]) -> None:
        # Never shorten a longer live deadline; record the latest error text only.
        self._summary_failure_cooldown_until = max(self._summary_failure_cooldown_until, time.monotonic() + float(cooldown_seconds))
        # A later stall or timeout records the latest error text but keeps the later of the two clocks. See
        # #96775.
        self._last_summary_error = error
        cooldown_until = time.time() + max(0.0, self._summary_failure_cooldown_until - time.monotonic())
        if not getattr(self, "_session_db", None) or not getattr(self, "_session_id", ""):
            return
        # A store without the recorder or a failed write both leave the durable row unauthoritative.
        self._cooldown_persist_failed = not self._durable_write(
            "record_compression_failure_cooldown", "compression failure cooldown", cooldown_until, error,
        )

    def record_timeout_failure(self, error: str, failure_kind: str = "timeout") -> None:
        """Consecutive timeout/stall via the ladder; error persisted as ``backoff:<kind>:strategy=<tail_mode>`` for restarts."""
        stamped = f"backoff:{failure_kind or 'timeout'}:strategy={getattr(self, 'tail_mode', None) or 'unknown'}: {error}"
        seconds = float(_next_timeout_cooldown(self))
        # The first rung (60s) is shorter than the default idle stall window (120s): the next oversized turn
        # re-entered the same silent route ~1 min after burning the full window (#112420). A stall cooldown
        # can never be shorter than the window that just failed to show progress.
        with contextlib.suppress(Exception):
            from agent.conversation_compression import resolve_context_compression_timeouts
            idle, _ceiling = resolve_context_compression_timeouts()
            seconds = max(seconds, float(idle))
        self._record_compression_failure_cooldown(seconds, stamped)

    def _clear_compression_failure_cooldown(self) -> None:
        # Fence check BEFORE cooldown-clear: a late cancelled worker must not undo the host's timeout cooldown.
        # Class-qualified helper calls: tests bind this single method onto a bare stub.
        if ContextCompressor._compression_cancelled(self):
            logger.info("Skipping compression cooldown clear: host already cancelled this compression attempt")
            return
        self._summary_failure_cooldown_until, self._last_summary_error = 0.0, None
        self._consecutive_timeout_failures = self._consecutive_truncation_failures = 0
        self._cooldown_persist_failed = False
        ContextCompressor._durable_write(self, "clear_compression_failure_cooldown", "compression failure cooldown clear")

    def _compression_cancelled(self) -> bool:
        """Read the host-owned cooperative cancellation signal, if installed."""
        # #76354 review F4: fence check BEFORE cooldown-clear. A late worker whose host already timed out
        # (and recorded a timeout cooldown) must not undo that cooldown when its summary eventually
        # succeeds. The hook is installed by compress_context for the duration of the fenced call; when it
        # reports cancellation, keep the host's cooldown.
        cancelled_check = getattr(self, "_compression_cancelled_check", None)
        if not callable(cancelled_check):
            return False
        try:
            return bool(cancelled_check())
        except Exception:
            logger.debug("compression cancellation check failed", exc_info=True)
            return False

    def _derive_trigger(self, model: str, context_length: int, provider: str) -> tuple[float, float, int]:
        """``(base_percent, effective_percent, threshold_tokens)`` for a model/window, from the raw config
        value so a switch away from an overridden model falls back correctly. Pure: the one place the
        trigger math lives, shared by ``update_model`` and the switch guard's preview so the number the
        guard quotes is the number the compressor installs (#83450). Excludes the auxiliary-summariser
        ceiling, which the feasibility probe re-derives per runtime."""
        base_percent = resolve_model_threshold(model, self.model_thresholds, self._config_threshold_percent, provider)
        effective_percent = self._effective_threshold_percent(context_length, base_percent)
        threshold = self._compute_threshold_tokens(context_length, effective_percent, self.max_tokens)
        cap = self._effective_threshold_cap(context_length)
        if cap is not None:
            threshold = min(threshold, cap)
        return base_percent, effective_percent, threshold

    def _effective_threshold_cap(self, context_length: int) -> int | None:
        """The configured ``threshold_tokens`` cap clamped to the window; None when no cap is configured."""
        cap = self.threshold_tokens_cap
        return min(cap, context_length) if cap is not None and cap > 0 else None

    def preview_threshold_tokens(self, model: str, context_length: int, provider: str = "") -> int:
        """The trigger ``update_model`` would install, without mutating state."""
        return self._derive_trigger(model, context_length, provider)[2]

    def update_model(
        self, model: str, context_length: int, base_url: str = "", api_key: Any = "", provider: str = "",
        api_mode: str = "", max_tokens: int | None = None,
    ) -> None:
        """Update model info after a model switch or fallback activation."""
        runtime_changed = (model, provider, base_url, api_mode) != (self.model, self.provider, self.base_url, self.api_mode)
        self.model, self.base_url, self.api_key, self.provider, self.api_mode = model, base_url, api_key, provider, api_mode
        self.context_length = context_length
        # max_tokens=None means "unspecified": keep the existing output reservation.
        # A switch that genuinely changes the output budget passes the new value explicitly. (#43547)
        if max_tokens is not None:
            self.max_tokens = self._coerce_max_tokens(max_tokens)
        if runtime_changed:
            # The aux ceiling was probed against the previous main runtime (an "auto" aux route follows the
            # main model); the caller re-runs the feasibility probe. A same-runtime recompute (overflow-reported
            # window, grown local window, tier cap) keeps it: the summariser did not change (#114707).
            self._aux_context_ceiling = None
        self._base_threshold_percent, self.threshold_percent, self.threshold_tokens = self._derive_trigger(
            model, context_length, provider)
        self._apply_threshold_tokens_cap()
        # Reset to None so the property recomputes via the mode-aware path (not the legacy formula).
        self._tail_token_budget = None
        _ = self.tail_token_budget  # eager recompute, same timing as before
        self.max_summary_tokens = min(int(context_length * 0.05), _SUMMARY_TOKENS_CEILING)
        # Old usage cannot price a new model; clear without arming the post-compaction latch.
        self.last_prompt_tokens = self.last_completion_tokens = self.last_total_tokens = 0
        self._reset_real_usage_pairing()
        # Strikes were judged against the previous threshold; void them durably too.
        self._record_ineffective_compression_verdict(0)
        self._refill_watch.reset()
        self._prellm_skip_count = 0
        if runtime_changed:
            self._fallback_compression_streak = 0
            self._persist_fallback_compression_streak()
            # Cooldowns are scoped to the failed model/provider; a switch gets an immediate attempt.
            self._clear_compression_failure_cooldown()
            # The overload budget rode those cooldowns; a new runtime restarts it too.
            self._reset_consecutive_overload_aborts()
        self._verify_compaction_cleared_threshold = self._last_compression_made_progress = False
        # Runway was computed against the previous model's trigger; clear the durable copy too.
        self._reset_proactive_prune_rearm()
        self._clear_durable_proactive_prune_rearm()

    # When the MINIMUM_CONTEXT_LENGTH floor binds on a small window, trigger near the top instead.
    _MIN_CTX_TRIGGER_RATIO = 0.85

    # Anti-thrash recovery: after this long blocked, allow ONE probe (counters drop to 1 strike).
    # Anti-thrash recovery window (#14694): once the ineffective breaker trips, automatic
    # compaction stays blocked for this long, then ONE probe attempt is allowed (the count drops to 1 strike,
    # so another ineffective pass re-trips immediately). Long enough that a genuinely incompressible session
    # isn't compacting in a loop; short enough that a session which has since grown real compressible
    # material recovers well before it rides into the provider's hard context limit.
    _ANTI_THRASH_RECOVERY_SECONDS = 300.0

    # Structural no-op (nothing eligible) is not an ineffective attempt: defer retries instead of striking.
    _STRUCTURAL_NO_OP_BACKOFF_SECONDS = 300.0

    @staticmethod
    def _coerce_max_tokens(value: Any) -> int | None:
        """Normalize max_tokens to a positive int, or None for "no reservation"."""
        try:
            ivalue = int(value) if value is not None else 0
        except (TypeError, ValueError):
            return None
        return ivalue if ivalue > 0 else None

    # Same normalization: a threshold_tokens cap is a positive int, or None for "no cap".
    _coerce_threshold_tokens_cap = _coerce_max_tokens

    def _apply_threshold_tokens_cap(self) -> None:
        """Clamp threshold_tokens to the configured cap (itself clamped to the context length) and to the
        auxiliary summariser's window when the feasibility probe installed one."""
        cap = self._effective_threshold_cap(self.context_length)
        if cap is not None and cap < self.threshold_tokens:
            self.threshold_tokens = cap
        # Durable, so every recomputation honours it rather than a one-time assignment (#114707).
        _aux_ceiling = getattr(self, "_aux_context_ceiling", None)
        if isinstance(_aux_ceiling, int) and 0 < _aux_ceiling < self.threshold_tokens:
            self.threshold_tokens = _aux_ceiling

    @staticmethod
    def _effective_threshold_percent(context_length: int, threshold_percent: float) -> float:
        """Raise-only small-context threshold floor: models under 512K trigger at >= 75%."""
        if context_length and context_length < _SMALL_CTX_WINDOW_LIMIT:
            return max(threshold_percent, _SMALL_CTX_THRESHOLD_PERCENT)
        return threshold_percent

    @staticmethod
    def _effective_input_window(context_length: int, max_tokens: int | None) -> int:
        """Usable input budget: the window minus the output reservation, or the whole window when the reservation
        is unset or leaves nothing."""
        effective_window = context_length - (max_tokens or 0)
        return effective_window if effective_window > 0 else context_length

    @staticmethod
    def _compute_threshold_tokens(
        context_length: int, threshold_percent: float, max_tokens: int | None = None,
    ) -> int:
        """Compute the compaction trigger in tokens from the effective input budget.
        Delegates to :func:`agent.compaction.policy.compute_threshold` (single decision owner)."""
        effective_window = ContextCompressor._effective_input_window(context_length, max_tokens)
        return _policy_compute_threshold(effective_window, threshold_percent)

    def __init__(
        self, model: str, threshold_percent: float = 0.50, protect_first_n: int = 3, protect_last_n: int = 20,
        summary_target_ratio: float = 0.20, quiet_mode: bool = False, summary_model_override: str | None = None,
        base_url: str = "", api_key: str = "", config_context_length: int | None = None, provider: str = "",
        api_mode: str = "", abort_on_summary_failure: bool = False, max_tokens: int | None = None,
        model_thresholds: dict[str, float] | None = None, threshold_tokens_cap: Any = None,
        proactive_prune_tokens: int = 0, proactive_prune_min_result_chars: int = 8000,
        proactive_prune_min_reclaim_tokens: int = 4096, min_tail_user_messages: int = 1, tail_mode: str = "lean",
        custom_providers: list | None = None, tiered_summary: bool = False,
    ):
        self.model, self.base_url, self.api_key, self.provider, self.api_mode = model, base_url, api_key, provider, api_mode
        # "lean" = small clamped tail + verbatim-user summary section; "legacy" = 0.20*window tail.
        self.tail_mode = tail_mode if tail_mode in ("legacy", "lean") else "lean"
        # Opt-in 3-tier summary (Working State + code-managed Milestone Ledger + retrieval map). Off keeps the
        # flat layout and every prompt byte-identical; it only applies to the lean layout, which owns the
        # cumulative sections the ledger sits beside.
        self.tiered_summary = bool(tiered_summary)
        # Per-model context_length overrides live in custom_providers; without them deferred
        # resolution falls back to the hardcoded family catalog (#83324).
        self.custom_providers = custom_providers or None
        # Per-model overrides (longest substring match wins); floor applied on top.
        self.model_thresholds = model_thresholds or {}
        # Raw config value, before override/floor; fallback when switching to a model with no override.
        self._config_threshold_percent = threshold_percent
        self._base_threshold_percent = resolve_model_threshold(model, self.model_thresholds, threshold_percent, provider)
        self.threshold_percent = self._base_threshold_percent
        # Effective trigger = min(ratio threshold, cap); re-applied in update_model().
        self.threshold_tokens_cap = self._coerce_threshold_tokens_cap(threshold_tokens_cap)
        # Aux summariser window installed by the feasibility probe; None until it runs.
        self._aux_context_ceiling: int | None = None
        self.protect_first_n, self.protect_last_n = protect_first_n, protect_last_n
        # Proactive prune runs independently of the full-compression trigger. 0 = disabled.
        self.proactive_prune_tokens = int(proactive_prune_tokens or 0)
        # Floor at 200 chars: below that a summary can exceed what it replaces and pass 2 re-summarizes
        # its own output every turn. Configured 0 keeps the 8000 default via `or`.
        self.proactive_prune_min_result_chars = max(_PRUNE_MIN_CHARS, int(proactive_prune_min_result_chars or 8000))
        # Every commit breaks the prompt-cache prefix; require a meaningful reclaim batch so fires are episodic.
        self.proactive_prune_min_reclaim_tokens = max(0, int(proactive_prune_min_reclaim_tokens or 0))
        # Rearm after a committed prune only once the prompt regrows; cold prunes credit the next warm gate.
        self._proactive_prune_rearm_tokens = self._proactive_prune_cold_credit = 0
        # Dedup key for the over-threshold "reclamation no-oped" warning
        # (#101889) so a tool loop riding above the threshold warns once per
        # distinct reason + rearm snapshot instead of every iteration.
        self._last_reclaim_block_warn: tuple[str, int] | None = None
        self.min_tail_user_messages = min_tail_user_messages
        self.summary_target_ratio = max(0.10, min(summary_target_ratio, 0.80))
        self.quiet_mode = quiet_mode
        # Usable input = context_length - max_tokens; only a positive int counts as a reservation.
        self.max_tokens = self._coerce_max_tokens(max_tokens)
        # True: summary failure aborts (messages unchanged); False: insert deterministic handoff and drop middle.
        # Output-token reservation: the provider carves max_tokens out of the context window, so the usable
        # input budget is context_length - max_tokens. None = provider default => assume no reservation.
        # (#43547) Coerce defensively: only a positive int is a real reservation; any other value (None,
        # non-numeric, <=0) means "no reservation" so the threshold arithmetic never sees a non-int (e.g. a
        # test MagicMock).
        self.abort_on_summary_failure = abort_on_summary_failure

        # Deferred: get_model_context_length() may issue a sync HTTP probe that must not block construction.
        # The small-context threshold floor and the absolute threshold cap both need the resolved window, so
        # they are applied on first resolution (see _resolve_context_length / the threshold_tokens property)
        # instead of here. update_model() re-derives the floor for a new window from
        # _config_threshold_percent (the raw config value snapshotted above), so switching small -> large
        # correctly drops back to the configured value. See #32221.
        self._config_context_length = config_context_length
        self._configured_threshold_percent = self.threshold_percent
        self._resolved_context_length: int | None = None
        self._threshold_tokens = self._tail_token_budget = self._max_summary_tokens = None
        self.compression_count = 0
        # The "initialized" log reports resolved token budgets, which would force the deferred
        # get_model_context_length() probe to run inside __init__ and re-introduce the exact synchronous
        # blocking this change removes (#32221). Emit it on first context-length resolution instead so
        # construction stays non-blocking on every path (not just quiet).
        self._log_init_summary = not quiet_mode
        self._context_probed = False  # True after a step-down from context error
        self.last_prompt_tokens = self.last_completion_tokens = 0
        self._reset_real_usage_pairing()
        self.summary_model = summary_model_override or ""
        self._session_db: Any = None
        self._persistence: Any = None
        self._session_id: str = ""
        # Per-session state (also reset by /new, /reset and session end).
        self._reset_session_compaction_state()
        # Terminal summary failures (access/quota, network, empty content, finish_reason=length): compress()
        # must ABORT and preserve the session regardless of abort_on_summary_failure (see _TERMINAL_SUMMARY_FAILURES).
        self._clear_terminal_summary_failures()

    def update_from_response(self, usage: dict[str, Any]):
        """Update tracked token usage from API response."""
        self.last_prompt_tokens = usage.get("prompt_tokens", 0)
        self.last_completion_tokens = usage.get("completion_tokens", 0)
        self.last_total_tokens = usage.get("total_tokens", self.last_prompt_tokens + self.last_completion_tokens)
        self._apply_real_prompt_verdict()
        # Consume the flag once real usage arrives even without prompt_tokens, so it can't stay armed.
        self._verify_compaction_cleared_threshold = self.awaiting_real_usage_after_compression = False

    def _apply_real_prompt_verdict(self) -> None:
        """Pair the real prompt count with its rough estimate and judge the armed compaction verdict."""
        if self.last_prompt_tokens > 0:
            self.last_real_prompt_tokens = self.last_prompt_tokens
            self._provider_omits_usage = False
            if self.last_prompt_tokens < self.threshold_tokens:
                # Any real reading below the trigger proves the prompt fits: clear the latch. The fallback streak survives.
                self._record_ineffective_compression_verdict(0)
            # Anti-thrashing verdict, judged HERE because this is the only place that sees the provider's
            # real prompt count for the just-compacted conversation. Effectiveness is "did the prompt get
            # under the threshold?", not "did the message list shrink?": compaction can only shrink
            # messages, while the system prompt and tool schemas are an incompressible floor (with 50+
            # tools, 20-30K tokens — see #14695). When that floor alone meets the threshold, every pass
            # shrinks messages by a healthy margin yet leaves the prompt over the line, so the next turn
            # compacts again, forever. It must NOT live in should_compress(): that runs twice per turn with
            # two different measures (a rough preflight estimate and the real post-response count, #36718),
            # and the rough one can dip below the threshold and reset the strike every turn, re-opening the
            # loop. Keying on real usage compares like with like and fires exactly once per compaction.
            if not self._verify_compaction_cleared_threshold:
                self._refill_watch.note_reading(self.last_prompt_tokens, self.threshold_tokens)
            elif self.last_prompt_tokens >= self.threshold_tokens:
                self._refill_watch.note_not_cleared()
                self._record_ineffective_compression_verdict(self._ineffective_compression_count + 1)
                if not self.quiet_mode:
                    logger.warning(
                        "Compaction did not clear the threshold: %d real tokens still >= %d. The "
                        "incompressible prompt (system prompt + tool schemas) may already exceed it, "
                        "in which case shrinking messages cannot help. ineffective_compression_count=%d",
                        self.last_prompt_tokens, self.threshold_tokens,
                        self._ineffective_compression_count,
                    )
            else:
                # Cleared, but barely clearing then refilling within a few calls is its own loop.
                self._refill_watch.note_cleared(self.last_prompt_tokens, self.threshold_tokens)
                self._record_ineffective_compression_verdict(0)

    def maybe_seed_preflight_display_tokens(self, preflight_tokens: int) -> None:
        """Display-only seed of ``last_prompt_tokens`` from the 0 state; the -1 sentinel and real readings are preserved."""
        if self.last_prompt_tokens == 0 and preflight_tokens > 0:
            self.last_prompt_tokens = preflight_tokens

    def snapshot_preflight_display_tokens(self) -> int:
        """Capture the display token count before a speculative preflight seed."""
        return self.last_prompt_tokens

    def rollback_interrupted_preflight_display_tokens(self, snapshot: int) -> None:
        """Restore a speculative display seed without touching compaction state."""
        if self.awaiting_real_usage_after_compression and self.last_prompt_tokens == -1:
            return
        self.last_prompt_tokens = snapshot

    def note_usage_less_response(self) -> None:
        """A completed response carried no usage: until a real reading arrives, this provider cannot
        adjudicate context pressure, so rough estimates decide instead of waiting forever (#2153)."""
        self._provider_omits_usage = True

    def note_native_compaction_checkpoint(self) -> None:
        """Wait for real usage before trusting a newly checkpointed request.

        Native Responses compaction replaces durable history with an opaque
        encrypted checkpoint. Its serialized size is unrelated to the token
        count billed by the provider, so the first rough estimate after capture
        can jump by more than the whole context window. Reuse the one-response
        compaction latch and discard any stale local-compression baseline; the
        next provider response then pairs its real usage with the rough estimate
        for the checkpointed request.
        """
        self.awaiting_real_usage_after_compression = True
        self.last_compression_rough_tokens = 0

    def should_defer_preflight_to_real_usage(self, rough_tokens: int) -> bool:
        """True when a whole-context ROUGH estimate over threshold must wait ONE request for the
        provider's real usage. Callers skip this for usage-anchored figures (real prompt count +
        delta of what was appended since), which never defer. A rough figure defers right after a
        local or native compaction (the last real reading is stale — the latch) and on any
        transcript the anchor does not cover (first request, rewind/edit-resend, reloaded history):
        the next response re-anchors it. It never defers once the provider has proven it omits
        usage, or the estimate would be the only signal and compression could never fire (#2153);
        the overflow handler compacts reactively in every case."""
        if rough_tokens < self.threshold_tokens:
            return False
        if self.awaiting_real_usage_after_compression:
            return True
        # Estimate magnitude is not evidence of overflow, even past the full window.
        # Let the provider adjudicate; its overflow error still triggers reactive recovery.
        if self.last_real_prompt_tokens >= self.threshold_tokens:
            return False
        return not self._provider_omits_usage

    def should_compress(self, prompt_tokens: int | None = None, *, ignore_cooldown: bool = False) -> bool:
        """True when compression should run now (anti-thrash included; see :meth:`should_compress_info` for the reason)."""
        return self.should_compress_info(prompt_tokens, ignore_cooldown=ignore_cooldown)[0]

    def should_compress_info(self, prompt_tokens: int | None = None, *, ignore_cooldown: bool = False) -> tuple[bool, str | None]:
        """Return ``(should_compress, reason)``.
        ``reason`` is None unless blocked: ``"cooldown:<s>"``, ``"structural_backoff:<s>"``,
        ``"ineffective"``, or ``"rapid_refill"``. Callers surface a warning when non-None."""
        tokens = prompt_tokens if prompt_tokens is not None else self.last_prompt_tokens
        if tokens < self.threshold_tokens:
            return False, None
        self._refill_watch.note_over_threshold(tokens, self.threshold_tokens)
        if self._automatic_compression_blocked(ignore_cooldown=ignore_cooldown):
            return False, self._compression_block_reason(ignore_cooldown=ignore_cooldown) or "blocked"
        return True, None

    def _guard_snapshot(self) -> GuardSnapshot:
        return GuardSnapshot(
            summary_failure_cooldown_until=self._summary_failure_cooldown_until,
            structural_no_op_backoff_until=self._structural_no_op_backoff_until,
            ineffective_count=self._ineffective_compression_count,
            anti_thrash_recovery_deadline=self._anti_thrash_recovery_deadline,
            anti_thrash_recovery_seconds=self._ANTI_THRASH_RECOVERY_SECONDS,
            refill_tripped=self._refill_watch.tripped,
        )

    def evaluate_guard(
        self,
        *,
        trigger: Trigger | str = Trigger.PRE_API,
        now_monotonic: float | None = None,
        now_wall: float | None = None,
    ) -> GuardDecision:
        """Evaluate local compaction guard state for *trigger* via :func:`agent.compaction.guard.evaluate_local`."""
        tclass = _guard_trigger_class(trigger)
        if tclass is TriggerClass.MANUAL:
            return GuardDecision(allow=True, reason=None)
        mono = time.monotonic() if now_monotonic is None else now_monotonic
        wall = time.time() if now_wall is None else now_wall
        return self._session_guard_decision(ignore_cooldown=tclass is TriggerClass.OVERFLOW, now_monotonic=mono, now_wall=wall)

    def _session_guard_decision(self, *, ignore_cooldown: bool, now_monotonic: float, now_wall: float) -> GuardDecision:
        """Ask :attr:`compaction_session` (latches adopted from this compressor) for the automatic verdict."""
        return self.compaction_session.evaluate_guard(
            Trigger.OVERFLOW if ignore_cooldown else Trigger.PRE_API, now_monotonic=now_monotonic, now_wall=now_wall,
        )

    def _compression_block_reason(self, *, ignore_cooldown: bool = False) -> str | None:
        """Block reason: ``"cooldown:<s>"``, ``"structural_backoff:<s>"``, ``"ineffective"``, or None (a cooldown the
        gate's ``ignore_cooldown`` bypassed is never the reason)."""
        return _guard_block_reason(
            self._guard_snapshot(), now_monotonic=time.monotonic(), ignore_cooldown=ignore_cooldown,
        )

    def _tripped(self) -> bool:
        """Only provider-confirmed ineffective compactions trip the breaker."""
        return _guard_is_tripped(self._ineffective_compression_count)

    def _refresh_durable_guards(self) -> None:
        """Re-read durable cooldown + breaker state; called only when a gate is about to block."""
        for label, refresh in (
            ("cooldown", lambda: self.get_active_compression_failure_cooldown(refresh=True)),
            ("ineffective-count", self._load_ineffective_compression_count),
        ):
            try:
                refresh()
            except Exception as exc:
                logger.debug("compression %s refresh failed: %s", label, exc)

    def _automatic_compression_blocked(self, *, ignore_cooldown: bool = False) -> bool:
        """Whether auto-compaction is in cooldown or tripped; ``ignore_cooldown`` skips only the summary-failure cooldown."""
        if not self._automatic_compression_blocked_locally(ignore_cooldown=ignore_cooldown):
            return False
        # Blocked locally: durable rows may have been cleared by another agent, so refresh before honouring.
        self._refresh_durable_guards()
        return self._automatic_compression_blocked_locally(ignore_cooldown=ignore_cooldown)

    def _automatic_compression_blocked_locally(self, *, ignore_cooldown: bool = False) -> bool:
        """Evaluate the automatic-compaction gate on in-memory state via ``agent.compaction.guard``."""
        decision = self._session_guard_decision(
            ignore_cooldown=ignore_cooldown, now_monotonic=time.monotonic(), now_wall=time.time(),
        )
        if decision.new_recovery_deadline is not None:
            self._set_anti_thrash_recovery_deadline(decision.new_recovery_deadline)
        if decision.new_ineffective_count is not None:
            self._record_ineffective_compression_verdict(decision.new_ineffective_count)
        if not self.quiet_mode:
            if decision.probe_released:
                logger.info(
                    "Anti-thrashing recovery: %.0fs elapsed since the guard tripped — allowing one "
                    "compaction probe (ineffective=%d fallback=%d).",
                    self._ANTI_THRASH_RECOVERY_SECONDS,
                    self._ineffective_compression_count,
                    self._fallback_compression_streak,
                )
            elif not decision.allow and decision.reason:
                if decision.reason == "ineffective":
                    logger.warning(
                        "Compression skipped — repeated compaction attempts did not restore healthy context. "
                        "ineffective=%d fallback=%d. Auto-compaction will retry once in %.0fs. Consider /new "
                        "to start fresh, or /compress <topic> for focused compression.",
                        self._ineffective_compression_count,
                        self._fallback_compression_streak,
                        decision.remaining_seconds,
                    )
                elif decision.reason.startswith("cooldown:"):
                    logger.debug("Compression deferred — summary LLM in cooldown for %.0fs more", decision.remaining_seconds)
                elif decision.reason.startswith("structural_backoff:"):
                    logger.debug("Compression deferred — structural no-op backoff for %.0fs more", decision.remaining_seconds)
        return not decision.allow

    def _walk_tail_budget(
        self, messages: list[dict[str, Any]], head_end: int, ceiling: int, min_tail: int, *, cut_at_break: bool,
        price: Optional[Callable[[int], int]] = None,
    ) -> tuple[int, int]:
        """Accumulate message tokens newest-first until ``ceiling`` (once ``min_tail`` rows are kept)."""
        return _cut_walk_tail_budget(
            messages, head_end, ceiling, min_tail,
            cut_at_break=cut_at_break, price=price or self._tail_row_pricer(messages),
        )

    def _tail_row_pricer(self, messages: list[dict[str, Any]]) -> Callable[[int], int]:
        """Per-row tail price ``index -> tokens``: the walk's accounting, shared by every gate that sizes a tail region."""
        newest_asst_idx = _last_assistant_index(messages)
        charge_all_thinking = self._stale_thinking_on_wire()
        native_budget = self._native_anthropic_budget()
        if native_budget:
            costs = native_budget(messages)
            return lambda i: costs[i]
        return lambda i: _estimate_msg_budget_tokens(messages[i], charge_all_thinking or i == newest_asst_idx)

    def _prune_boundary(
        self, result: list[dict[str, Any]], protect_tail_count: int, protect_tail_tokens: int | None,
    ) -> int:
        """First index of the protected tail; token budget (when given) beats the count floor."""
        if protect_tail_tokens is None or protect_tail_tokens <= 0:
            return len(result) - protect_tail_count
        # Token-budget walk; cap the message-count floor like tail-cut so a bulky recent run stays prunable.
        min_protect = min(protect_tail_count, len(result), _MAX_TAIL_MESSAGE_FLOOR)
        boundary, _ = self._walk_tail_budget(result, 0, protect_tail_tokens, min_protect, cut_at_break=True)
        # Apply the floor in count-space: `max` in index-space would invert (smaller index = MORE protected).
        return min(boundary, len(result) - min_protect)

    @staticmethod
    def _dedupe_tool_results(result: list[dict[str, Any]]) -> int:
        """Pass 1: keep the newest copy of identical tool results, back-reference older ones."""
        pruned = 0
        content_hashes: set = set()
        for i in range(len(result) - 1, -1, -1):
            msg = result[i]
            content = msg.get("content") or ""
            # Non-string/multimodal-envelope shapes can't be hashed by text.
            if msg.get("role") != "tool" or not isinstance(content, str) or len(content) < _PRUNE_MIN_CHARS:
                continue
            h = hashlib.md5(content.encode("utf-8", errors="replace"), usedforsecurity=False).hexdigest()[:12]
            if h in content_hashes:
                result[i] = {**msg, "content": "[Duplicate tool output — same content as a more recent call]"}
                pruned += 1
            content_hashes.add(h)
        return pruned

    @staticmethod
    def _demote_tool_result_at(
        result: list[dict[str, Any]], idx: int, call_id_to_tool: dict[str, tuple[str, str]],
        min_prune_chars: int, protected_skills: Optional[set[str]] = None,
    ) -> bool:
        """Replace the tool result at ``idx`` with a 1-line summary; True if modified.
        ``protected_skills`` (lower-cased) spares matching skill_view bodies; None (pressure pass) overrides the guard."""
        msg = result[idx]
        if msg.get("role") != "tool":
            return False
        content = msg.get("content", "")
        if isinstance(content, list) or (isinstance(content, dict) and content.get("_multimodal")):
            # Shared strip policy with pass 3.5 (also drops the stale api_content sidecar).
            new_msg = _strip_images_from_tool_msg(msg)
            if new_msg is not None:
                result[idx] = new_msg
            return new_msg is not None
        if not _is_demotable_text(content, min_prune_chars):
            return False
        tool_name, tool_args = call_id_to_tool.get(msg.get("tool_call_id", ""), ("unknown", ""))
        if _is_protected_skill_row(tool_name, tool_args, protected_skills):
            return False
        result[idx] = {**msg, "content": _summarize_tool_result(tool_name, tool_args, content, msg.get("effect_disposition"))}
        return True

    def _tail_soft_ceiling(self, token_budget: int) -> int:
        """Optional tail rows may overrun the budget by 1.5x so whole rows are kept, but never past
        ``TAIL_MAX_CONTEXT_FRACTION`` of the window — on a small window the overrun alone was a third
        of the request. Required anchors and atomic tool groups may still exceed it."""
        ceiling = int(token_budget * 1.5)
        ctx = getattr(self, "context_length", 0) or 0
        if ctx > 0:
            ceiling = min(ceiling, int(ctx * TAIL_MAX_CONTEXT_FRACTION))
        return max(ceiling, token_budget)

    def _prune_old_tool_results(
        self, messages: list[dict[str, Any]], protect_tail_count: int,
        protect_tail_tokens: int | None = None, min_prune_chars: int = _PRUNE_MIN_CHARS,
    ) -> tuple[list[dict[str, Any]], int]:
        """Project old tool-result bodies to bounded summaries without rewriting tool-call arguments.
        Returns ``(messages, count)``; token budget (when given) takes priority over the
        message-count floor."""
        if not messages:
            return messages, 0
        result = [m.copy() for m in messages]
        call_id_to_tool = _tool_calls_by_id(result)
        prune_boundary = self._prune_boundary(result, protect_tail_count, protect_tail_tokens)
        # The pending tool round is output the model asked for and has not read yet: a stub makes it re-run the
        # call (side effects included) or answer blind. Passes 2-4 spare it, call args included, unless it alone
        # exceeds the tail's hard share of the input budget the threshold is computed from (the output reservation
        # is not room the round can keep) — the #61932 single-200KB-read case, which must still give way.
        spared = self._spared_pending_tool_round(result)
        prune_boundary = min(prune_boundary, spared.start) if spared else prune_boundary
        pruned = self._dedupe_tool_results(result)
        # Just-loaded / tail-referenced skills keep full skill_view bodies through the ordinary passes.
        # Without this, a skill loaded moments before a compaction can be demoted to metadata while the
        # model still believes its instructions are in context. See #32106.
        protected_skills = _collect_protected_skill_names(result, prune_boundary)
        # Pass 2: summarize old tool results. Tool-call arguments are canonical execution
        # records and are never rewritten; summary input is bounded separately by
        # _render_tool_call_for_summary(). An unread round too big to spare can straddle the boundary: its
        # rows before it keep the same head/tail excerpt the pressure pass gives the rest (#137105).
        unread = _pending_tool_round(result)
        pruned += sum(
            (self._demote_unread_at if i in unread else self._demote_tool_result_at)(
                result, i, call_id_to_tool, min_prune_chars, protected_skills)
            for i in range(max(0, prune_boundary))
        )
        # Pass 3: retire image payloads inside the protected tail; re-sent embeds otherwise make
        # compression look ineffective and trip anti-thrash. Newest frames stay live.
        # Newest frames stay live for follow-up QA; unread spared results stay live too. See #92699.
        pruned += _retire_stale_tool_result_images(result, spared=spared)
        if protect_tail_tokens is not None and protect_tail_tokens > 0 and result:
            pruned += self._pressure_demote_tail(
                result, prune_boundary, protect_tail_tokens, call_id_to_tool, min_prune_chars, spared,
            )
        return result, pruned

    def _reset_proactive_prune_rearm(self) -> None:
        """Fully rearm the proactive prune and let a future lockout warn again.

        Every path that zeroes the rearm mark (compaction, session
        reset/end/rebind, model recalibration) is a reclamation or a fresh
        start, so the over-threshold no-op dedup key must not survive it —
        otherwise an identical lockout after a full compaction (rearm back
        at 0) would be silent (#101889).
        """
        self._proactive_prune_rearm_tokens = self._proactive_prune_cold_credit = 0
        self._last_reclaim_block_warn = None

    def _billed_basis_over_threshold(self, current_tokens: int | None) -> bool:
        """Whether a provider-billed reading says the session is over threshold.

        ``current_tokens`` is the provider's ``prompt_tokens`` (or the
        overhead-aware fallback estimate): it counts the system prompt and tool
        schemas, which the message-only estimate behind
        ``_proactive_prune_rearm_tokens`` does not. Used to stop schema
        overhead from parking the prune rearm gate above a real request that is
        already over ``threshold_tokens`` (#101889).
        """
        return (
            current_tokens is not None
            and self.threshold_tokens > 0
            and current_tokens >= self.threshold_tokens
        )

    def _warn_reclamation_no_op(
        self,
        reason: str,
        current_tokens: int | None,
        before: int | None = None,
    ) -> None:
        """Warn when an over-threshold session's reclamation path no-ops.

        A session sitting above ``threshold_tokens`` with every reclamation
        path declining is the failure mode from #101889: context keeps growing
        until the provider's hard limit rejects the request, with nothing in
        the log to explain it. Silent below the threshold (a declined prune
        there is ordinary hysteresis, not a lockout). Deduped on
        ``reason`` + the rearm snapshot so a busy tool loop logs once per
        distinct state, not once per iteration; the key is cleared whenever
        the session drops back under threshold or any reclamation resets the
        rearm mark (prune commit, compaction, session reset/rebind, model
        recalibration) so a later lockout warns again.
        """
        # The explicit None check is redundant with the predicate; it narrows
        # ``current_tokens`` for the type checker on the format below.
        if current_tokens is None or not self._billed_basis_over_threshold(
            current_tokens
        ):
            self._last_reclaim_block_warn = None
            return
        key = (reason, int(self._proactive_prune_rearm_tokens))
        if self._last_reclaim_block_warn == key:
            return
        self._last_reclaim_block_warn = key
        logger.warning(
            "Context is over the compression threshold (~%s of %s tokens) but "
            "reclamation did not run: %s (message-token estimate %s, prune "
            "rearm mark %s). The session may keep growing until the provider "
            "rejects the request — /compact to compress history now.",
            f"{int(current_tokens):,}",
            f"{int(self.threshold_tokens):,}",
            reason,
            "n/a" if before is None else f"{int(before):,}",
            f"{int(self._proactive_prune_rearm_tokens):,}",
        )

    def _compute_summary_budget(self, turns_to_summarize: list[dict[str, Any]]) -> int:
        """Scale the summary token budget with content size and context window."""
        content_tokens = estimate_messages_tokens_rough(turns_to_summarize)
        budget = int(content_tokens * _SUMMARY_RATIO)
        return max(_MIN_SUMMARY_TOKENS, min(budget, self.max_summary_tokens))

    # Summarizer-input limits: the budget is the summary model's window, not the main model's.
    _CONTENT_MAX = 6000       # total chars per message body
    _CONTENT_HEAD = 4000      # chars kept from the start
    _CONTENT_TAIL = 1500      # chars kept from the end
    _TOOL_ARGS_MAX = 1500     # tool call argument chars
    _TOOL_ARGS_HEAD = 1200    # kept from the start of tool args
    # Aggregate cap applied after per-message limits; class alias so subclasses/tests can override.
    _SUMMARY_INPUT_MAX_CHARS = _SUMMARY_INPUT_MAX_CHARS

    def _render_tool_args_for_summary(self, arguments: str) -> str:
        """Redacted, capped tool-call arguments for the summarizer."""
        # Redact the FULL args before cutting: delimited secrets (PEM BEGIN…END) only match whole, so a
        # pre-redaction cut would leave a key body straddling the cut unredacted in the persisted summary.
        args = _redact_compaction_text(arguments or "")
        return args[:self._TOOL_ARGS_HEAD] + "..." if len(args) > self._TOOL_ARGS_MAX else args

    def _render_tool_call_for_summary(self, tc: Any, index: Optional[int] = None) -> str:
        return render_tool_call_for_summary(tc, self._render_tool_args_for_summary, index)

    def _serialize_records_for_summary(self, turns: list[dict[str, Any]]) -> list[str]:
        """Serialize turns into labeled, redacted records with ``#N`` tool-call/result pairing.

        In the tiered layout each record also carries the turn's local date/time right after its label, so the
        summarizer can stamp a milestone with the day the work happened instead of the only other date in the
        prompt (today, the generation day). The flat layout emits byte-identical records as before.
        """
        # Lazy import: agent_runtime_helpers pulls heavy transitive imports.
        from agent.agent_runtime_helpers import strip_think_blocks
        date_stamps = self._tiered_active()
        parts, call_index, call_count = [], {}, 0
        for msg in turns:
            role = msg.get("role", "unknown")
            content = _voice_transcripts.user_row_content(msg)
            if isinstance(content, list):
                content = "\n".join(_summary_part_text(part) for part in content if isinstance(part, (dict, str)))
            content = _redact_compaction_text(content or "")
            content = _MEDIA_DIRECTIVE_RE.sub("[media attachment]", content)
            # Strip inline <think>-style blocks: scratch work wastes summarizer context and risks being kept as fact.
            if role == "assistant" and content:
                content = strip_think_blocks(None, content)
            if len(content) > self._CONTENT_MAX:
                content = elide_middle(content, self._CONTENT_HEAD, self._CONTENT_TAIL)
            stamp = _turn_local_stamp(msg) if date_stamps else None
            marker = f"[{stamp[1]}] " if stamp else ""
            if role == "tool":
                parts.append(format_tool_result_for_summary(msg, call_index, f"{marker}{content}"))
                continue
            if role == "assistant" and msg.get("tool_calls", []):
                block, call_count = render_tool_calls_for_summary(
                    msg["tool_calls"], self._render_tool_call_for_summary, call_index, call_count,
                )
                content += block
            parts.append(f"[{role.upper()}]: {marker}{content}")
        return label_records_before_summary(turns, parts)

    def _serialize_for_summary(self, turns: list[dict[str, Any]]) -> str:
        """Serialize turns into labeled, redacted text for the summarizer."""
        return "\n\n".join(self._serialize_records_for_summary(turns))

    def _begin_compress_attempt(self, current_tokens: Optional[int], force: bool) -> dict[str, Any]:
        """Reset per-call result state (callers read it after compress()) and open telemetry."""
        self._last_summary_dropped_count = 0
        self._last_summary_fallback_used = False
        self._last_feasibility_skip = False
        self._last_summary_error = None
        self._last_aux_model_failure_error = None
        self._last_aux_model_failure_model = None
        self._last_compress_aborted = False
        self._last_compress_refused_would_grow = False
        self._last_summary_overload_degraded = False
        self._last_compression_made_progress = False
        # Do NOT reset the *_failure flags: the cooldown early-return doesn't re-assert them, so a
        # reset would fall through to the destructive static fallback (#29559). Success clears them.
        telemetry = self._begin_compression_telemetry(current_tokens=current_tokens)
        telemetry["chunk_count"] = 0
        # Manual /compress bypasses the failure cooldown and the structural no-op backoff (#93022).
        if force:
            self._clear_compression_failure_cooldown()
            self._structural_no_op_backoff_until = 0.0
        return telemetry

    def _structural_no_op_result(self, telemetry: dict[str, Any], failure_class: str, reason: str,
                                 n_messages: int = 0) -> None:
        """Nothing eligible to compress: transient backoff (#93022), never an ineffectiveness strike."""
        telemetry["failure_class"] = failure_class
        self._last_compression_savings_pct = 0.0
        self._record_structural_no_op(reason, n_messages)

    def lift_structural_backoff_if_grown(self, n_messages: int) -> None:
        """A structural no-op said "nothing eligible among N messages"; more messages is new evidence."""
        if self._structural_no_op_backoff_until and n_messages > getattr(self, "_structural_no_op_len", 0):
            self._structural_no_op_backoff_until = 0.0

    def _drop_blank_echoes(self, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Remove blank platform echoes trailing the latest actionable user turn."""
        blank = self._blank_echo_indices_after(messages, self._find_last_user_message_idx(messages, 0))
        return [m for idx, m in enumerate(messages) if idx not in blank] if blank else messages

    def _log_compression_start(
        self, display_tokens: int, compress_start: int, compress_end: int, n_turns: int, tail_msgs: int,
    ) -> None:
        logger.info(
            "Context compression triggered (%d tokens >= %d threshold)", display_tokens, self.threshold_tokens,
        )
        logger.info(
            "Model context limit: %d tokens (%.0f%% = %d)",
            self.context_length, self.threshold_percent * 100, self.threshold_tokens,
        )
        logger.info(
            "Summarizing turns %d-%d (%d turns), protecting %d head + %d tail messages",
            compress_start + 1, compress_end, n_turns, compress_start, tail_msgs,
        )

    def _abort_on_summary_failure(
        self, telemetry: dict[str, Any], n_skipped: int, previous_summary_before_scan: Optional[str],
        carried_lean_sections_before_scan: Optional[dict[str, str]] = None,
    ) -> bool:
        """Abort (messages unchanged) on a terminal failure or when configured to; True when aborted.
        Access/quota, network, truncated and empty-content failures ALWAYS abort (#29559); an overload
        aborts only until the sustained-overload escalation (#123167); otherwise
        ``abort_on_summary_failure`` decides between abort and the static fallback."""
        terminal_failure = next(
            ((failure_class, message) for flag, failure_class, message in _TERMINAL_SUMMARY_FAILURES if getattr(self, flag)),
            None,
        )
        if terminal_failure is None and not self.abort_on_summary_failure:
            return False
        self._last_summary_dropped_count = 0  # nothing actually dropped
        self._last_summary_fallback_used = False
        self._last_compress_aborted = True
        failure_class, message = terminal_failure or (
            "summary_generation_aborted",
            "Summary generation failed — aborting compression (compression.abort_on_summary_failure=true). "
            "%d message(s) preserved unchanged. Conversation is frozen until the next /compress or /new.",
        )
        telemetry["failure_class"] = failure_class
        # Roll back the self-heal rehydration so the aborted attempt is a true no-op (#57835). Only the
        # attempt still owning summary work may roll back: a detached stale attempt (reachable here via
        # the deterministic summary pin) must not revert the fallback's _previous_summary.
        from agent.conversation_compression import _caller_attempt_is_current

        if _caller_attempt_is_current(self):
            self._previous_summary = previous_summary_before_scan
            self._carried_lean_sections_state = carried_lean_sections_before_scan or {}
        if not self.quiet_mode:
            logger.warning(message, n_skipped)
        return True

    _COMPRESSION_NOTE = "[Note: Some earlier conversation turns have been compacted into a handoff summary to preserve context space. The current session state may still reflect earlier work, so build on that summary and state rather than re-doing work. Your persistent memory (MEMORY.md, USER.md) remains fully authoritative regardless of compaction.]"

    def _assemble_head(self, messages: list[dict[str, Any]], compress_start: int) -> list[dict[str, Any]]:
        """Protected head with the compaction note on the system prompt and stale handoffs stripped."""
        compressed = []
        for i in range(compress_start):
            # Head handoff already lives in _previous_summary: strip it (standalone dropped, merged
            # keeps prior-tail text). Merged rows hold real user text — never blanket-skip.
            msg = _fresh_compaction_message_copy(messages[i])
            if i == 0 and msg.get("role") == "system":
                existing = msg.get("content")
                if self._COMPRESSION_NOTE not in _content_text_for_contains(existing):
                    sep = "\n\n" if isinstance(existing, str) and existing else ""
                    msg["content"] = _append_text_to_content(existing, sep + self._COMPRESSION_NOTE)
            stripped = self._strip_context_summary_handoff_message(msg)
            if stripped is not None:
                compressed.append(stripped)
        return compressed

    def _fallback_summary_for_window(
        self, telemetry: dict[str, Any], turns_to_summarize: list[dict[str, Any]],
        n_dropped: int, feasibility_skip: bool,
    ) -> str:
        """Deterministic fallback so the model gets recoverable continuity anchors."""
        if not self.quiet_mode and feasibility_skip:
            logger.info("Pre-LLM summary skip — inserting deterministic fallback context summary")
        elif not self.quiet_mode:
            logger.warning("Summary generation failed — inserting deterministic fallback context summary")
        self._last_summary_dropped_count = n_dropped
        self._last_summary_fallback_used = True
        telemetry["fallback_used"] = True
        # Feasibility skip is deliberate, not aux-model breakage — keep the telemetry class distinct.
        # An escalated overload outranks the aux->main retry's earlier aux_model_fallback label.
        telemetry["failure_class"] = "summary_overload_degraded" if self._last_summary_overload_degraded else (
            telemetry.get("failure_class") or ("feasibility_skip" if feasibility_skip else "summary_generation_failed")
        )
        summary = self._build_static_fallback_summary(
            turns_to_summarize,
            # A stale error from an earlier failure must not be embedded in a feasibility-skip fallback.
            reason=None if feasibility_skip else self._last_summary_error,
        )
        # The fallback row replaces the older handoff in the transcript, and the next compaction drops
        # handoff rows from its window as "already folded into _previous_summary". Publish it like a
        # real summary so its anchors reach the next summarizer instead of the stale in-memory one. The
        # fallback already built the cumulative mechanical sections (``_augment_summary_lean``), so adopt
        # them exactly like a real summary: otherwise the fallback epoch's anchors and user quotes are
        # stripped here and never handed to the next epoch. Bump the success sequence too: an in-flight
        # prepared pass compares against it and must not overwrite fallback-adopted anchors/quotes.
        self._summary_success_seq = getattr(self, "_summary_success_seq", 0) + 1
        self._previous_summary = self._adopt_lean_mechanical_sections(self._strip_summary_prefix(summary))
        return summary

    def _assemble_tail(
        self, messages: list[dict[str, Any]], compress_end: int, tail_start: int, summary_indices: set,
    ) -> list[dict[str, Any]]:
        """Protected tail with already-folded handoff rows dropped and merged handoffs unwrapped."""
        tail_messages: list[dict[str, Any]] = []
        # Start at tail_start, not compress_end: the rehydration scan may have advanced it (#57835).
        for i in range(max(compress_end, tail_start), len(messages)):
            if i in summary_indices and i >= tail_start and not messages[i].get("tool_calls"):
                continue  # already folded into _previous_summary; don't re-emit
            stripped = self._strip_context_summary_handoff_message(_fresh_compaction_message_copy(messages[i]))
            if stripped is not None:
                tail_messages.append(stripped)
        return tail_messages

    @staticmethod
    def _summary_placement(
        compressed: list[dict[str, Any]], tail_messages: list[dict[str, Any]], compress_start: int,
    ) -> tuple[str, bool, bool, Optional[int]]:
        """Pick the summary row's role so template-visible alternation holds.
        Returns ``(summary_role, merge_into_tail, force_user_leading, first_tail_visible_idx)``. Roles
        read the assembled (post-strip) head/tail and are TEMPLATE-VISIBLE: Mistral-strict templates
        skip tool rows for alternation, so alternate against what the template counts."""
        last_head_role: Optional[str] = "user"
        if compressed:
            # None = all-exempt head: the summary opens the visible sequence and must be "user".
            last_head_role = _last_template_visible_role(compressed)
        first_tail_visible_idx, first_tail_role = next(
            ((idx, role) for idx, role in enumerate(map(_template_visible_role, tail_messages)) if role is not None),
            (None, None),
        )
        # System-only head: the summary is the first visible message and Anthropic requires role=user
        # (#52160). Zero-user-turn guard (#58753): if no user row with non-empty TEXT survives, the
        # summary must be role="user" or OpenAI-compatible backends reject. Image-only rows don't count.
        force_user_leading = compress_start == 0 or last_head_role == "system" or not any(
            m.get("role") == "user" and bool(_content_text_for_contains(m.get("content")).strip())
            for m in (*compressed, *tail_messages)
        )
        # Alternate against head first, then tail; None (all-exempt head) means "user".
        summary_role = "user" if last_head_role in {None, "assistant", "tool"} or force_user_leading else "assistant"
        merge_into_tail = False
        # Flip on a tail collision only if that doesn't collide with the head. All-exempt head pins "user";
        # flipping would open the visible sequence with "assistant". Neither alternates: merge into the first tail row.
        if first_tail_role is not None and summary_role == first_tail_role:
            flipped = "assistant" if summary_role == "user" else "user"
            if flipped != last_head_role and last_head_role is not None and not force_user_leading:
                summary_role = flipped
            else:
                merge_into_tail = bool(tail_messages)
        return summary_role, merge_into_tail, force_user_leading, first_tail_visible_idx

    def _merge_summary_into_tail_row(
        self, msg: dict[str, Any], summary: str, summary_role: str, force_user_leading: bool,
    ) -> None:
        """Fold the summary into a carried tail row (in place) when no standalone role alternates."""
        old_content = msg.get("content", "")
        if force_user_leading and summary_role == "user":
            # Anthropic/Bedrock: summary must lead the first visible message; the real request
            # follows the end marker.
            prefix, suffix = summary + "\n\n" + _SUMMARY_END_MARKER + "\n\n", ""
            msg["content"] = _append_text_to_content(old_content, prefix, prepend=True)
        else:
            # Old tail content is kept as delimited reference BEFORE the summary; the end marker goes last.
            prefix = _MERGED_PRIOR_CONTEXT_HEADER + "\n"
            suffix = "\n\n" + _MERGED_SUMMARY_DELIMITER + "\n\n" + summary + "\n\n" + _SUMMARY_END_MARKER
            msg["content"] = _append_text_to_content(
                _append_text_to_content(old_content, suffix, prepend=False), prefix, prepend=True,
            )
        # Frontends use this to detect a summary-prefixed message.
        msg[COMPRESSED_SUMMARY_METADATA_KEY], msg[COMPRESSED_SUMMARY_HAS_USER_TURN_KEY] = True, bool(self._summary_has_user_turn)
        # The converters replay native sidecars instead of content: carry the added text into them.
        carry_summary_into_replay_sidecars(msg, prefix=prefix, suffix=suffix)

    def _finalize_compressed(
        self, compressed: list[dict[str, Any]], messages: list[dict[str, Any]], n_messages: int,
        spare_pending_images: bool, pruned_count: int = 0,
    ) -> list[dict[str, Any]]:
        """Post-assembly cleanup: orphan pairs, media, savings, markers, replay prune, mem trim."""
        # Sanitize before replay: a trailing user row would strip pending tool calls (#79278).
        compressed = self._sanitize_tool_pairs(compressed)
        spared = _pending_tool_round(compressed) if spare_pending_images else range(0)
        inflight_row = self._find_inflight_user_task(messages)
        inflight = self._task_for_restatement(messages, inflight_row)
        # A steer carries the turn: its ask and earlier steers need restating too (a pinned brief keeps its head row).
        turn = self._find_inflight_turn_requests(messages, inflight_row) if inflight is inflight_row else None
        if self.pin_task_turn and turn is not None and turn.ask is messages[self._protect_head_size(messages) - 1]:
            turn = None
        compressed = self._reappend_inflight_user_task(compressed, inflight)
        compressed = self._restate_inflight_turn_requests(compressed, turn)
        self.compression_count += 1
        # Replace image parts in all compressed messages before the newest image-bearing user turn with a
        # short text placeholder. Without this, tail messages keep their original multi-MB base-64 image
        # payloads forever, which can push every subsequent API request past the provider's body-size limit
        # and wedge the session. Port of Kilo-Org/kilocode#9434.
        compressed = _strip_historical_media(strip_stale_audio_and_video(compressed, spared=spared), spared=spared)

        # Like-for-like savings: current_tokens includes system prompt/tool schemas, new_estimate is
        # messages-only; comparing them fakes ~96% savings and kills the anti-thrashing guard.
        # Message-only savings are diagnostic; the verdict belongs to the next provider prompt count.
        pre_estimate = estimate_messages_tokens_rough(messages)
        saved_estimate = pre_estimate - estimate_messages_tokens_rough(compressed)
        savings_pct = (saved_estimate / pre_estimate * 100) if pre_estimate > 0 else 0
        self._last_compression_savings_pct = savings_pct
        if not self.quiet_mode:
            logger.info("Compressed: %d -> %d messages (~%d tokens saved, %.0f%%)", n_messages, len(compressed), saved_estimate, savings_pct)
            logger.info("Compression #%d complete", self.compression_count)

        # Invariant (#57491): no compacted message leaves compress() with a persistence marker.
        _strip_persistence_markers(compressed)
        _pruned_replay = _prune_stale_reasoning_replay(compressed)
        if _pruned_replay and not self.quiet_mode:
            logger.info("Pruned stale replay items from %d assistant message(s) during compaction", _pruned_replay)
        self._record_compression_effect(n_messages, compressed, pre_estimate, pruned_count, _pruned_replay)
        self._last_compression_made_progress = True

        # Compaction frees the biggest allocation: hand pages back to the OS (glibc/config-gated,
        # rate-limited, #70782). debug, not warning: compression must never fail because of a trim.
        try:
            # A successful compaction just freed the largest allocation a long session ever drops (the
            # compressed-away message dicts), which makes this the natural point to hand allocator pages
            # back to the OS. #76905's trim lifecycle covers the gateway/TUI housekeeping loops but not the
            # CLI compression path, so RSS keeps the pre-compaction high-water mark until exit. (#70782)
            from hermes_cli.mem_trim import trim_memory
            trim_memory(reason="post-compression", collect=False)  # a full GC freezes every thread (#146375)
        except Exception as exc:
            logger.debug("post-compression memory trim failed: %s: %s", type(exc).__name__, exc)

        self._reset_proactive_prune_rearm()
        return compressed

    def compress(
        self, messages: list[dict[str, Any]], current_tokens: Optional[int] = None, focus_topic: Optional[str] = None,
        force: bool = False, memory_context: str = "", bypass_cooldown: bool = False, fresh_summary: bool = False,
    ) -> list[dict[str, Any]]:
        """Summarize the middle turns: prune tool-result bodies (tool-call args untouched), protect head and a
        token-budget tail from the pruned copy, summarize, then clean orphaned tool pairs. ``force`` clears the failure cooldown and bypasses
        the feasibility skip; ``bypass_cooldown`` runs the summary LLM without clearing the cooldown.

        Args: focus_topic: Optional focus string for guided compression. When provided, the summariser will
        prioritise preserving information related to this topic and be more aggressive about compressing
        everything else. Inspired by Claude Code's ``/compact``. force: If True (manual ``/compress``), clear any
        summary-failure cooldown so it can retry right after an auto-compression abort, and bypass the pre-LLM
        feasibility skip. A ready prepared summary that fits is still spliced. memory_context: Optional
        provider-supplied context to preserve in the summary prompt. Whitespace-only values are ignored.
        bypass_cooldown: If True, run the summary LLM even while the summary-failure cooldown is armed,
        WITHOUT clearing it (#100661). Set by provider-proven overflow recovery, which is already bounded by
        the caller's attempt budget. fresh_summary: write a new summary even when a prepared one fits (``/compress
        here N`` chose its own boundary); a plain forced ``/compress`` splices a ready prepared summary.
        """
        # A detached stale attempt must not even reset per-call state the fallback owns. Staleness that
        # arises mid-compress is caught by the write-point gates below; this covers stale-at-entry.
        from agent.conversation_compression import _raise_if_stale_attempt

        _raise_if_stale_attempt(self)
        telemetry = self._begin_compress_attempt(current_tokens, force)
        telemetry["has_focus_topic"] = bool(focus_topic)
        n_messages = len(messages)
        # Only need head + 3 tail messages minimum (token budget decides the real tail size)
        _min_for_compress = self._protect_head_size(messages) + 3 + 1
        if n_messages <= _min_for_compress:
            self._structural_no_op_result(
                telemetry, "insufficient_messages", f"only {n_messages} messages (need > {_min_for_compress})",
                n_messages,
            )
            return messages
        display_tokens = current_tokens if current_tokens else self.last_prompt_tokens or estimate_messages_tokens_rough(messages)
        spare_pending_images = bool(self._spared_pending_tool_round(messages))
        # Unpruned copy for no-op/abort returns (history stays lossless) and finalize; head/tail are
        # assembled and measured from the pruned copy (#61932).
        canonical_messages = self._drop_blank_echoes(messages)
        # Phases 1-2: prune (cheap, no LLM call), drop blank echoes, determine boundaries on the pruned
        # copy so a pressure-demoted tail can compress (#61932)
        messages, pruned_count, compress_start, compress_end = self._plan_compaction_window(messages)
        if pruned_count and not self.quiet_mode:
            logger.info("Pre-compression: pruned %d old tool result(s)", pruned_count)
        n_messages = len(messages)
        if compress_start >= compress_end:
            self._record_compression_regions(
                head_messages=messages[:compress_start], middle_messages=[], tail_messages=messages[compress_end:],
            )
            self._structural_no_op_result(
                telemetry, "no_compressible_window",
                f"compress_start ({compress_start}) >= compress_end ({compress_end}) - transcript fits within tail budget",
                n_messages,
            )
            return canonical_messages
        prepared = self._take_prepared_summary(
            messages, compress_start, fresh=bool(fresh_summary or focus_topic or bypass_cooldown),
            provider_context=bool(memory_context.strip()),
        )
        compress_end = prepared.compress_end if prepared is not None else compress_end
        # Summarize first, archive after: the summarizer reads the ORIGINAL rows; _commit_window writes later.
        plan, messages = messages, summary_view(messages, canonical_messages, compress_start, compress_end)
        turns_to_summarize = messages[compress_start:compress_end]
        scan = self._scan_window_handoffs(messages, compress_start, compress_end, turns_to_summarize)
        turns_to_summarize = scan.turns_to_summarize
        self._record_compression_regions(
            head_messages=messages[:compress_start], middle_messages=turns_to_summarize, tail_messages=messages[compress_end:],
        )
        telemetry["chunk_count"] = 1 if turns_to_summarize else 0
        if not turns_to_summarize:
            # Window is only handoff rows (#59496): skip the aux call; _previous_summary is KEPT —
            # it came from this transcript.
            self._structural_no_op_result(
                telemetry, "empty_post_handoff_window",
                f"window {compress_start}-{compress_end} holds only already-summarized handoffs",
                n_messages,
            )
            return canonical_messages
        if not self.quiet_mode:
            self._log_compression_start(
                display_tokens, compress_start, compress_end, len(turns_to_summarize), n_messages - scan.tail_start,
            )

        # Phase 3: Generate structured summary (or skip the LLM when the middle is too small to matter)
        # Choke point for staleness that arose during phases 1-2: everything below writes shared state
        # (feasibility counters, fallback diagnostics, finalize's cursor/rearm resets), and the inner
        # _summarize_window/_generate_summary gates cover staleness arising during the LLM call itself.
        from agent.conversation_compression import _raise_if_stale_attempt

        _raise_if_stale_attempt(self)
        feasibility_skip = not (force or prepared) and (
            self._fallback_streak_skip(telemetry)
            or self._feasibility_skip(telemetry, turns_to_summarize, compress_start, compress_end)
        )
        summary = None  # pre-LLM summary skip (feasibility or benched model): no LLM call; Phase 4 inserts the deterministic fallback
        if prepared:
            # The pass ran this window through _generate_summary; adopt its result as an inline call would.
            summary = self._adopt_prepared_summary(prepared)
        elif not feasibility_skip:
            summary = self._summarize_window(
                messages, turns_to_summarize, scan, focus_topic, memory_context, bypass_cooldown,
            )
            if not summary and self._abort_on_summary_failure(
                telemetry, compress_end - compress_start, scan.previous_summary_before,
                scan.carried_lean_sections_before,
            ):
                return canonical_messages
        if not summary:
            summary = self._fallback_summary_for_window(
                telemetry, turns_to_summarize, compress_end - compress_start, feasibility_skip,
            )
        # Phase 4: the summary exists, so archive what the compaction drops or shortens, then assemble.
        messages, pruned_count = self._commit_window(canonical_messages, plan, pruned_count, compress_start, compress_end)
        compressed = self._assemble_with_archive_list(messages, compress_start, compress_end, scan, summary)
        return self._finalize_compressed(compressed, canonical_messages, n_messages, spare_pending_images, pruned_count)

    def _assemble_compressed(
        self, messages: list[dict[str, Any]], compress_start: int, compress_end: int, scan: _HandoffScan, summary: str,
    ) -> list[dict[str, Any]]:
        """Head + summary + tail from the pruned copy: its tool-result demotions are what let an oversized
        head/tail compress at all (#61932); tool-call arguments are never rewritten by pruning."""
        compressed = self._assemble_head(messages, compress_start)
        tail_messages = self._assemble_tail(messages, compress_end, scan.tail_start, scan.summary_indices)
        summary, compressed, tail_messages = with_skill_safety_rule(summary, compressed, tail_messages)
        summary_role, merge_into_tail, force_user_leading, first_tail_visible_idx = (
            self._summary_placement(compressed, tail_messages, compress_start)
        )
        summarized = messages[compress_start:scan.tail_start]  # what the summary replaces (a handoff can sit past the window): it keeps their data_use
        if not merge_into_tail:
            # Anchor timestamp to the summarized span so background compaction does not bump MAX(messages.timestamp) to now (#166359).
            summary_ts = max((float(ts) for m in messages[compress_start:compress_end] if isinstance(m, dict)
                              and not isinstance(ts := m.get("timestamp"), bool) and isinstance(ts, (int, float)) and ts > 0), default=None)
            compressed.append({"role": summary_role, "content": summary + "\n\n" + _SUMMARY_END_MARKER,
                               COMPRESSED_SUMMARY_METADATA_KEY: True, COMPRESSED_SUMMARY_HAS_USER_TURN_KEY: bool(self._summary_has_user_turn),
                               **({"timestamp": summary_ts} if summary_ts is not None else {})})
            stamp_data_use(compressed[-1], sorted(data_use_requirement(summarized)))
        merge_target_idx = first_tail_visible_idx if force_user_leading and first_tail_visible_idx is not None else 0
        # Never emit leading exempt tool rounds ahead of a merged user turn on a system-only head (#121880).
        tail_offset = summary_tail_offset(compressed, merge_into_tail, force_user_leading, first_tail_visible_idx)
        for tail_idx, msg in enumerate(tail_messages[tail_offset:], start=tail_offset):
            if isinstance(msg, dict):
                msg[_COMPACTION_TAIL_MARKER] = True  # archive_and_compact treats originals as superseded (#86366)
            if merge_into_tail and tail_idx == merge_target_idx:
                self._merge_summary_into_tail_row(msg, summary, summary_role, force_user_leading)
                stamp_data_use(msg, sorted(data_use_requirement([msg, *summarized, *tail_messages[:tail_offset]])))
            compressed.append(msg)
        return compressed


def is_user_originated_turn(message: Any) -> bool:
    """True for human-authored user turns (not compaction scaffolding); dispatchers must use this, not a bare role check."""
    return user_originated_turn_view(message) is not None
