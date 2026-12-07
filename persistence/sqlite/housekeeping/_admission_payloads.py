"""In-place elision of the oversized prompts terminal admissions still carry, run on the open connection.

The row stays: every terminal admission is the durable identity of a settled turn, and exact-retry replay, the
one-target request-key guard, provider redelivery dedupe, the webhook ingress reads and the cron run id all read it
after the turn ends. Only the prompt text of a row whose session has ENDED is elided (``session_rules.
admission_payloads.elided_payload``), and ``payload_digest`` is never rewritten, so a retry still matches its row.

A bounded batch per pass: the housekeeping tick rewrites at most ``limit`` rows and the maintenance command drains
the rest, because the pathological rows are rare and each one is a multi-megabyte rewrite.
"""

from __future__ import annotations

import json

from session_rules.admission_payloads import (
    DEFAULT_MAX_PAYLOAD_CHARS, DEFAULT_MIN_TEXT_CHARS, elided_payload,
)

__all__ = ["cap_oversized_terminal_admissions"]

# The principals whose terminal payloads are read after the turn ends and must stay whole: the API turn media and
# history, the cron execution identity, and every automation/webhook ingress dedupe hash.
_EXCLUDED_PRINCIPALS = ('api', 'cron-owner')
_AUTOMATION_PREFIX = 'automation:%'

# A settle-time predicate on the ledger row, used for both the scan and each row's re-read (so a row that changed
# between them is skipped rather than rewritten). ``sessions.ended_at`` is the ended guard: a live session can replay
# its turn at any time and its projections still read the prompt.
_PREDICATE = (
    "a.status='terminal' AND a.principal_id NOT IN ('{excluded}') AND a.principal_id NOT LIKE '{automation}' "
    "AND s.ended_at IS NOT NULL AND length(a.payload_json) > ? AND json_valid(a.payload_json) "
    "AND json_type(a.payload_json) = 'object'"
).format(excluded="','".join(_EXCLUDED_PRINCIPALS), automation=_AUTOMATION_PREFIX)

_CANDIDATES = (f"SELECT a.seq FROM session_admissions a JOIN sessions s ON s.id = a.target_session_id "
               f"WHERE {_PREDICATE} ORDER BY a.seq LIMIT ?")

_ONE = ("SELECT a.payload_json FROM session_admissions a JOIN sessions s ON s.id = a.target_session_id "
        f"WHERE a.seq = ? AND {_PREDICATE}")


def cap_oversized_terminal_admissions(holder, *, max_payload_chars=DEFAULT_MAX_PAYLOAD_CHARS, limit=100,
                                      min_text_chars=DEFAULT_MIN_TEXT_CHARS):
    """Elide the oversized stored prompt of up to *limit* terminal admissions of ended sessions; returns how many
    rows were rewritten. Idempotent: a row this pass already rewrote no longer matches the size predicate."""
    if limit <= 0:
        return 0
    # The scan runs on the read snapshot; a write transaction opens only when there is work.
    with holder._read_ctx() as conn:
        seqs = [row[0] for row in conn.execute(_CANDIDATES, (max_payload_chars, limit))]
    if not seqs:
        return 0
    from ..authority._runtime import _sqlite_payload_json

    def write(conn):
        rewritten = 0
        for seq in seqs:
            row = conn.execute(_ONE, (seq, max_payload_chars)).fetchone()
            if row is None:
                continue
            raw = row[0]
            try:
                payload = json.loads(raw)
            except ValueError:
                continue
            capped = elided_payload(payload, min_text_chars=min_text_chars)
            if capped is None:
                continue
            encoded = _sqlite_payload_json(capped)
            # Never grow a row: a payload whose elision does not shrink its encoding keeps its bytes.
            if len(encoded) >= len(raw):
                continue
            # payload_json only: the digest is the turn's retry identity and every reader above needs the row.
            conn.execute("UPDATE session_admissions SET payload_json=? WHERE seq=? AND status='terminal'",
                         (encoded, seq))
            rewritten += 1
        return rewritten

    return holder._execute_write(write)
