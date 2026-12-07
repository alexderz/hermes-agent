"""The settled-admission payload cap: an oversized prompt on an ENDED session is elided in place, the ledger row and
its digest stay, and every row another post-turn reader depends on is left alone."""

from __future__ import annotations

import json
import time

import pytest

from persistence.sqlite.conversation._store.sessions import create_session
from session_rules.admission_payloads import DEFAULT_MIN_TEXT_CHARS, elided_payload

NOW = time.time()
DAY = 86400.0
OLD = NOW - 200 * DAY
PROMPT = "prompt-" + "x" * 200_000


def _holder(store):
    return store.holder()


def _sql(store, sql, params=()):
    _holder(store)._execute_write(lambda conn: conn.execute(sql, params))


def _session(store, sid, *, ended: float | None = OLD + DAY, source="cli"):
    """A session row; ``ended=None`` leaves it live."""
    create_session(_holder(store), sid, source)
    _sql(store, "UPDATE sessions SET started_at=?, ended_at=?, end_reason=? WHERE id=?",
         (OLD, ended, "user_exit" if ended else None, sid))


def _admission(store, sid, admission_id, payload, *, principal="uid:960", status="terminal",
               digest="digest-" + "0" * 32):
    _sql(store, "INSERT INTO session_admissions (admission_id, request_id, principal_id, target_session_id,"
                " lineage_json, payload_json, payload_digest, intent, status)"
                " VALUES (?,?,?,?,?,?,?,?,?)",
         (admission_id, "req-" + admission_id, principal, sid, "{}", json.dumps(payload), digest,
          "queue", status))


def _row(store, admission_id):
    with _holder(store)._read_ctx() as conn:
        return conn.execute("SELECT seq, admission_id, principal_id, target_session_id, lineage_json,"
                            " payload_json, payload_digest, intent, status, outcome"
                            " FROM session_admissions WHERE admission_id=?", (admission_id,)).fetchone()


@pytest.fixture
def store(backend, scope_a):
    return backend.open(scope_a)


def test_caps_an_oversized_prompt_on_an_ended_session(store):
    _session(store, "s-ended")
    payload = {"text": PROMPT, "finite": False, "cli_turn_v1": {"surface": "cli"}}
    _admission(store, "s-ended", "a-capped", payload)
    before = _row(store, "a-capped")

    assert store.maintenance.cap_oversized_terminal_admissions(limit=100) == 1

    after = _row(store, "a-capped")
    stored = json.loads(after[5])
    dropped = len(PROMPT) - 8192 - 2048
    assert stored["_elided"] == {"v": 1, "chars": dropped}
    assert stored["text"].startswith(PROMPT[:8192])
    assert stored["text"].endswith(PROMPT[-2048:])
    assert str(dropped) in stored["text"]
    # Every other key survives, the digest is untouched, and the row is still the terminal identity of its turn.
    assert stored["finite"] is False and stored["cli_turn_v1"] == {"surface": "cli"}
    assert (after[0], after[1], after[2], after[3], after[4], after[6], after[7], after[8], after[9]) == \
        (before[0], before[1], before[2], before[3], before[4], before[6], before[7], before[8], before[9])
    assert len(after[5]) < len(before[5])


def test_a_second_pass_is_a_noop(store):
    _session(store, "s-ended")
    _admission(store, "s-ended", "a-capped", {"text": PROMPT})

    assert store.maintenance.cap_oversized_terminal_admissions(limit=100) == 1
    capped = _row(store, "a-capped")[5]
    assert store.maintenance.cap_oversized_terminal_admissions(limit=100) == 0
    assert _row(store, "a-capped")[5] == capped


def test_a_live_session_prompt_is_kept(store):
    _session(store, "s-live", ended=None)
    _admission(store, "s-live", "a-live", {"text": PROMPT})
    before = _row(store, "a-live")[5]

    assert store.maintenance.cap_oversized_terminal_admissions(limit=100) == 0
    assert _row(store, "a-live")[5] == before


@pytest.mark.parametrize("principal", ["api", "cron-owner", "automation:webhook", "automation:imap"])
def test_principal_payloads_read_after_the_turn_are_kept(store, principal):
    _session(store, "s-ended")
    _admission(store, "s-ended", "a-" + principal.replace(":", "-"), {"text": PROMPT}, principal=principal)
    before = _row(store, "a-" + principal.replace(":", "-"))[5]

    assert store.maintenance.cap_oversized_terminal_admissions(limit=100) == 0
    assert _row(store, "a-" + principal.replace(":", "-"))[5] == before


@pytest.mark.parametrize("payload", [
    {"text": PROMPT, "attachments": [{"path": "/tmp/one.png"}]},
    {"text": PROMPT, "native_text_v1": {"source": {"platform": "webhook"}, "ingress_sha256": "0" * 64}},
    {"text": PROMPT, "api_turn_v1": {"media": []}},
    {"text": PROMPT, "hosted_turn_v1": {"room": "r"}},
    {"text": PROMPT, "_elided": {"v": 1, "chars": 1}},
])
def test_payload_shapes_with_post_turn_readers_are_kept(store, payload):
    _session(store, "s-ended")
    _admission(store, "s-ended", "a-shape", payload)
    before = _row(store, "a-shape")[5]

    assert store.maintenance.cap_oversized_terminal_admissions(limit=100) == 0
    assert _row(store, "a-shape")[5] == before


def test_payloads_under_the_size_floor_are_kept(store):
    _session(store, "s-ended")
    # Over the payload floor but with a prompt short enough that eliding it would carry no information.
    short_prompt = {"text": "y" * 5_000, "cli_turn_v1": {"blob": "z" * 70_000}}
    _admission(store, "s-ended", "a-small-text", short_prompt)
    _admission(store, "s-ended", "a-small-json", {"text": "y" * 60_000})
    before = (_row(store, "a-small-text")[5], _row(store, "a-small-json")[5])

    assert store.maintenance.cap_oversized_terminal_admissions(limit=100) == 0
    assert (_row(store, "a-small-text")[5], _row(store, "a-small-json")[5]) == before


def test_a_queued_or_started_payload_is_never_rewritten(store):
    for sid in ("s-ended", "s-live"):
        _session(store, sid, ended=OLD + DAY if sid == "s-ended" else None)
    _admission(store, "s-ended", "a-queued", {"text": PROMPT}, status="queued")
    before = _row(store, "a-queued")[5]

    assert store.maintenance.cap_oversized_terminal_admissions(limit=100) == 0
    assert _row(store, "a-queued")[5] == before


def test_a_capped_row_still_matches_its_exact_retry(store):
    _session(store, "s-ended")
    digest = "d" * 64
    _admission(store, "s-ended", "a-retry", {"text": PROMPT}, digest=digest)
    assert store.admissions.lookup_admission_by_request(
        principal_id="uid:960", request_id="req-a-retry", target_ids=["s-ended"], payload_digest=digest
    ).outcome == "found"

    assert store.maintenance.cap_oversized_terminal_admissions(limit=100) == 1

    # The same request id and the same incoming digest still resolve to the settled row: no re-execution.
    lookup = store.admissions.lookup_admission_by_request(
        principal_id="uid:960", request_id="req-a-retry", target_ids=["s-ended"], payload_digest=digest)
    assert lookup.outcome == "found" and lookup.admission_id == "a-retry"
    assert store.admissions.lookup_admission_by_request(
        principal_id="uid:960", request_id="req-a-retry", target_ids=["s-ended"], payload_digest="other"
    ).outcome != "found"
    assert store.admissions.find(principal_id="uid:960", session_id="s-ended", request_id="req-a-retry") is not None


def test_ineligible_rows_do_not_starve_an_eligible_row_behind_them(store):
    """A bounded batch of oversized rows that can never be elided must not hide the eligible rows behind them."""
    _session(store, "s-ended")
    for n in range(120):
        _admission(store, "s-ended", f"a-busy-{n}", {"text": PROMPT, "surface_v1": {"ui": "cli"}})
    _admission(store, "s-ended", "a-eligible", {"text": PROMPT})
    eligible_before = _row(store, "a-eligible")[5]
    busy_before = _row(store, "a-busy-0")[5]

    assert store.maintenance.cap_oversized_terminal_admissions(limit=100) == 1

    assert _row(store, "a-eligible")[5] != eligible_before
    assert _row(store, "a-busy-0")[5] == busy_before


def test_the_batch_is_bounded_and_drains(store):
    _session(store, "s-ended")
    for n in range(3):
        _admission(store, "s-ended", f"a-{n}", {"text": PROMPT})

    assert store.maintenance.cap_oversized_terminal_admissions(limit=2) == 2
    assert store.maintenance.cap_oversized_terminal_admissions(limit=2) == 1
    assert store.maintenance.cap_oversized_terminal_admissions(limit=2) == 0


def test_no_candidate_is_not_a_write(store):
    _session(store, "s-empty")
    assert store.maintenance.cap_oversized_terminal_admissions(limit=100) == 0
    assert store.maintenance.cap_oversized_terminal_admissions(limit=0) == 0


# ── the pure rule ────────────────────────────────────────────────────────────

def test_elided_payload_keeps_head_marker_and_tail():
    text = "a" * 20_000 + "b" * DEFAULT_MIN_TEXT_CHARS
    capped = elided_payload({"text": text, "finite": True})
    assert capped is not None
    assert capped["text"].startswith("a" * 8192)
    assert capped["text"].endswith("b" * 2048)
    assert capped["_elided"]["chars"] == len(text) - 8192 - 2048
    assert capped["finite"] is True


@pytest.mark.parametrize("payload", [
    None, [], {"text": 5}, {"text": "short"}, {"text": "x" * 20_000, "extra": 1},
    {"text": "x" * 20_000, "_elided": {"v": 1, "chars": 3}},
    {"text": "x" * DEFAULT_MIN_TEXT_CHARS},
])
def test_elided_payload_declines_everything_else(payload):
    assert elided_payload(payload) is None
