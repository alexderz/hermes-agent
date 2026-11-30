"""The plugin-owned durable question store (LLD § Store).

These are store checks: no gateway, no plugin manager, one temporary profile home.
"""

from __future__ import annotations

import json
import os
import sqlite3
import stat
from pathlib import Path

import pytest
from sqlite_support import is_sqlite_wal_reset_vulnerable

SENTINEL = "sentinel-secret-999"


def _item(**overrides):
    item = {
        "question": "Which path should the next step take?",
        "choices": ["the short path", "the thorough path"],
        "multi_select": False,
        "explanation": "Both are valid; the short path costs less.",
        "recommendation": "Prefer the thorough path when correctness matters.",
        "choice_explanations": ["Fast, but leaves edges open.", "Slower, but covers the edges."],
        "secret_kind": "",
        "secret_facts": None,
        "idempotency_key": None,
    }
    item.update(overrides)
    return item


def _secret_item(**overrides):
    item = {
        "question": "Which key should be used for the deploy?",
        "choices": None,
        "multi_select": False,
        "choice_explanations": None,
        "secret_kind": "secret_env",
        "secret_facts": {"name": "DEPLOY_KEY"},
    }
    item.update(overrides)
    return item


def test_store_lives_in_the_profile_plugin_data_dir_with_private_modes(store, hermes_home):
    expected = hermes_home.resolve() / "plugin-data" / "session-questions" / "session-questions.sqlite3"
    assert store.path == expected
    assert stat.S_IMODE(store.path.parent.stat().st_mode) == 0o700
    assert stat.S_IMODE(store.path.stat().st_mode) == 0o600
    assert stat.S_IMODE(store.lock_path.stat().st_mode) == 0o600

    with sqlite3.connect(store.path) as db:
        expected_mode = "delete" if is_sqlite_wal_reset_vulnerable() else "wal"
        assert db.execute("PRAGMA journal_mode").fetchone()[0].lower() == expected_mode
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"questions", "batches", "tombstones"} <= tables


def test_private_modes_hold_under_a_loose_umask(store_module, hermes_home):
    old_umask = os.umask(0)
    try:
        store = store_module.SessionQuestionStore()
        question_id = store.register("s1", _item())["id"]
        store.save_draft(question_id, "a real answer")
        store.resolve(question_id, "chat")
    finally:
        os.umask(old_umask)

    assert stat.S_IMODE(os.lstat(store.dir).st_mode) == 0o700
    for entry in store.dir.iterdir():
        info = os.lstat(entry)
        if stat.S_ISREG(info.st_mode):
            assert stat.S_IMODE(info.st_mode) == 0o600, entry.name


@pytest.mark.parametrize("name", ["session-questions.sqlite3", "session-questions.lock"])
def test_a_symlink_at_a_store_file_is_refused(store_module, hermes_home, tmp_path, name):
    folder = hermes_home / "plugin-data" / "session-questions"
    folder.mkdir(parents=True)
    target = tmp_path / "outside-target"
    target.write_bytes(b"")
    (folder / name).symlink_to(target)

    with pytest.raises((ValueError, OSError)):
        store_module.SessionQuestionStore()

    assert target.read_bytes() == b""


def test_create_is_idempotent_and_schema_migration_is_additive(store_module, hermes_home):
    folder = hermes_home / "plugin-data" / "session-questions"
    folder.mkdir(parents=True)
    path = folder / "session-questions.sqlite3"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE questions (id TEXT PRIMARY KEY, session_id TEXT NOT NULL, state TEXT NOT NULL)")
        db.execute("INSERT INTO questions VALUES ('old', 's1', 'open')")

    store_module.SessionQuestionStore()
    store_module.SessionQuestionStore()

    with sqlite3.connect(path) as db:
        columns = {row[1] for row in db.execute("PRAGMA table_info(questions)")}
        old = db.execute("SELECT id, session_id, state FROM questions WHERE id='old'").fetchone()
    assert {"question", "choices", "multi_select", "idempotency_key", "draft", "safe_receipt"} <= columns
    assert old == ("old", "s1", "open")


def test_register_writes_one_open_row_per_question_and_returns_ids(store):
    results = store.register_many("s1", [_item(), _item(question="Second question?")])

    assert len(results) == 2
    assert len({result["id"] for result in results}) == 2
    rows = store.list_open("s1")
    assert [row["question"] for row in rows] == ["Which path should the next step take?", "Second question?"]
    assert all(row["state"] == "open" for row in rows)


def test_missing_idempotency_key_creates_a_new_question_each_time(store):
    first = store.register("s1", _item())
    second = store.register("s1", _item())
    assert first["id"] != second["id"]


def test_same_key_on_an_open_row_replaces_base_and_extensions_in_one_write(store, extension):
    first = store.register("s1", _item(idempotency_key="k1"))
    question_id = first["id"]
    store.save_draft(question_id, "staged answer")

    replaced = store.register("s1", _item(
        idempotency_key="k1",
        question="The rewritten question?",
        choices=["a", "b", "c"],
        explanation="Rewritten explanation.",
        recommendation="",
        choice_explanations=["one", "two", "three"],
    ))

    assert replaced["id"] == question_id
    assert replaced["created"] is False
    assert replaced["replaced"] is True
    row = store.get(question_id)
    assert row["question"] == "The rewritten question?"
    assert row["choices"] == ["a", "b", "c"]
    assert row["explanation"] == "Rewritten explanation."
    assert row["recommendation"] == ""
    assert row["choice_explanations"] == ["one", "two", "three"]
    assert row["draft"] == "staged answer"
    assert row["state"] == "open"

    v1, v2 = extension.extension_objects(row)
    assert v1 == {"schema": "session_question_ext_v1", "explanation": "Rewritten explanation.",
                  "recommendation": ""}
    assert v2["schema"] == "session_question_ext_v2"
    assert v2["choice_explanations"] == ["one", "two", "three"]


def test_a_settled_row_does_not_take_a_later_payload(store):
    for settle in ("resolve", "withdraw"):
        question_id = store.register("s1", _item(idempotency_key=settle))["id"]
        getattr(store, settle)(question_id, "chat")
        again = store.register("s1", _item(idempotency_key=settle, question="Late payload?"))
        row = store.get(question_id)
        assert again["id"] == question_id
        assert again["replaced"] is False
        assert row["question"] == "Which path should the next step take?"
        assert row["state"] == ("resolved" if settle == "resolve" else "withdrawn")

    submitted_id = store.register("s1", _item(idempotency_key="submitted"))["id"]
    store.commit_batch("press-1", "s1", [submitted_id], "frozen", "digest-1")
    store.register("s1", _item(idempotency_key="submitted", question="Late payload?"))
    row = store.get(submitted_id)
    assert row["state"] == "submitted"
    assert row["question"] == "Which path should the next step take?"


def _stored_bytes(store) -> bytes:
    chunks = []
    for path in (store.path, Path(str(store.path) + "-wal"), Path(str(store.path) + "-shm")):
        if path.exists():
            chunks.append(path.read_bytes())
    return b"".join(chunks)


def test_a_secret_question_has_secret_kind_facts_and_no_draft(store):
    question_id = store.register("s1", _secret_item(idempotency_key="secret"))["id"]
    row = store.get(question_id)
    assert row["secret_kind"] == "secret_env"
    assert row["secret_facts"] == {"name": "DEPLOY_KEY"}
    assert row["draft"] is None
    assert store.save_draft(question_id, "a value") is None
    assert store.get(question_id)["draft"] is None


@pytest.mark.parametrize("facts", [
    {"name": "DEPLOY_KEY", "answer": SENTINEL},
    {"name": "DEPLOY_KEY", "meta": {"token": SENTINEL}},
])
def test_secret_env_facts_refuse_extra_or_nested_value_keys(store, facts):
    with pytest.raises(ValueError) as raised:
        store.register("s1", _secret_item(secret_facts=facts))
    assert SENTINEL not in str(raised.value)
    assert SENTINEL.encode() not in _stored_bytes(store)


@pytest.mark.parametrize("facts", [
    {"name": "not a valid name"},
    {"name": ""},
    {},
    {"path": "secrets/key.pem"},
])
def test_secret_env_facts_require_exactly_one_valid_name(store, facts):
    with pytest.raises(ValueError):
        store.register("s1", _secret_item(secret_kind="secret_env", secret_facts=facts))


@pytest.mark.parametrize("facts", [
    {"path": "secrets/key.pem", "extra": "x"},
    {"path": "secrets/key.pem", "mode": 0o600},
    {"path": "secrets/key.pem", "meta": {"token": SENTINEL}},
    {"mode": "0600"},
])
def test_secret_file_facts_are_a_strict_string_mapping(store, facts):
    with pytest.raises(ValueError) as raised:
        store.register("s1", _secret_item(secret_kind="secret_file", secret_facts=facts))
    assert SENTINEL not in str(raised.value)
    assert SENTINEL.encode() not in _stored_bytes(store)


def test_ordinary_questions_must_not_carry_secret_facts(store):
    with pytest.raises(ValueError):
        store.register("s1", _item(secret_facts={"name": "DEPLOY_KEY"}))
    with pytest.raises(ValueError):
        store.register("s1", _item(secret_facts={}))


def test_a_secret_question_cannot_offer_choices(store):
    with pytest.raises(ValueError):
        store.register("s1", _secret_item(choices=["a", "b"], choice_explanations=None))


@pytest.mark.parametrize("receipt", [
    {"value": SENTINEL},
    {"name": "DEPLOY_KEY", "meta": {"token": SENTINEL}},
    {"name": "DEPLOY_KEY", "extra": [SENTINEL]},
    {"name": "DEPLOY_KEY", "bytes": True},
    {"name": "DEPLOY_KEY", "bytes": -1},
    {"name": "DEPLOY_KEY", "bytes": "12"},
    {"name": "DEPLOY_KEY", "mode": {"value": SENTINEL}},
])
def test_stage_receipt_refuses_unknown_keys_and_non_string_values(store, receipt):
    question_id = store.register("s1", _secret_item())["id"]
    with pytest.raises(ValueError) as raised:
        store.stage_receipt(question_id, receipt)
    assert SENTINEL not in str(raised.value)
    assert SENTINEL.encode() not in _stored_bytes(store)
    assert store.get(question_id)["safe_receipt"] is None


def test_stage_receipt_accepts_only_public_facts(store):
    question_id = store.register("s1", _secret_item())["id"]
    receipt = {"kind": "secret_env", "name": "DEPLOY_KEY", "bytes": 0}
    assert store.stage_receipt(question_id, receipt)["safe_receipt"] == receipt


def test_a_draft_of_only_whitespace_is_not_an_answer(store):
    question_id = store.register("s1", _item())["id"]
    assert store.save_draft(question_id, "   \n\t ")["draft"] is None
    assert store.save_draft(question_id, "a real answer")["draft"] == "a real answer"
    assert store.save_draft(question_id, "")["draft"] is None


def test_long_payloads_are_stored_whole(store):
    long_question = "Q" * 120_000
    question_id = store.register("s1", _item(question=long_question))["id"]
    assert store.get(question_id)["question"] == long_question


def test_resolve_and_withdraw_stamp_the_source_on_the_same_row(store):
    resolved_id = store.register("s1", _item())["id"]
    resolved = store.resolve(resolved_id, "chat")
    assert resolved["id"] == resolved_id
    assert resolved["state"] == "resolved"
    assert resolved["settlement_source"] == "chat"

    withdrawn_id = store.register("s1", _item())["id"]
    withdrawn = store.withdraw(withdrawn_id, "pane")
    assert withdrawn["state"] == "withdrawn"
    assert withdrawn["settlement_source"] == "pane"
    assert store.list_batches("s1") == []


def test_settle_open_reports_changed_atomically(store, store_module):
    question_id = store.register("s1", _item())["id"]

    row, changed = store.settle_open("s1", question_id, "resolved", "chat")
    assert changed is True and row["state"] == "resolved"
    again, changed_again = store.settle_open("s1", question_id, "resolved", "chat")
    assert changed_again is False and again["state"] == "resolved"

    other_id = store.register("s1", _item())["id"]
    wrong_session, changed_session = store.settle_open("s2", other_id, "withdrawn", "pane")
    assert wrong_session is None and changed_session is False
    assert store.get(other_id)["state"] == "open"


@pytest.mark.parametrize("source", ["sentinel secret 999", "a whole sentence in chat", "", "chat\nsecret"])
def test_settle_refuses_an_unsafe_source_without_echoing_it(store, source):
    question_id = store.register("s1", _item())["id"]
    with pytest.raises(ValueError) as raised:
        store.resolve(question_id, source)
    if source:
        assert source not in str(raised.value)
    assert store.get(question_id)["state"] == "open"
    assert b"sentinel secret 999" not in _stored_bytes(store)


def test_a_second_lock_holder_makes_the_store_report_busy(store, store_module):
    fcntl = pytest.importorskip("fcntl")
    with store.lock_path.open("a+b") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(store_module.StoreBusy):
            store.register("s1", _item())


def test_commit_batch_is_idempotent_on_the_press_id_and_refuses_a_different_payload(store, store_module):
    question_id = store.register("s1", _item())["id"]
    batch, created = store.commit_batch("press-1", "s1", [question_id], "frozen text", "digest-1")
    assert created is True
    assert batch["id"] == "press-1" and batch["state"] == "committed"
    assert store.get(question_id)["state"] == "submitted"

    replay, created_again = store.commit_batch("press-1", "s1", [question_id], "frozen text", "digest-1")
    assert created_again is False and replay["id"] == "press-1"
    with pytest.raises(store_module.StoreConflict):
        store.commit_batch("press-1", "s1", [question_id], "other text", "digest-2")


def test_an_overlapping_subset_is_refused_whole(store, store_module):
    ids = [store.register("s1", _item(question=f"Q{index}"))["id"] for index in range(3)]
    store.commit_batch("press-1", "s1", ids[:2], "frozen text", "digest-1")

    with pytest.raises(store_module.StoreRefused):
        store.commit_batch("press-2", "s1", ids[1:], "frozen text", "digest-2")

    assert store.get(ids[2])["state"] == "open"
    assert store.get_batch("press-2") is None


def test_a_batch_cannot_commit_another_sessions_question(store, store_module):
    question_id = store.register("s1", _item())["id"]
    with pytest.raises(store_module.StoreRefused):
        store.commit_batch("press-1", "s2", [question_id], "frozen text", "digest-1")
    assert store.get(question_id)["state"] == "open"
    assert store.get_batch("press-1") is None


def test_cancel_reopens_only_the_questions_no_newer_live_batch_holds(store):
    question_id = store.register("s1", _item())["id"]
    store.commit_batch("press-old", "s1", [question_id], "old text", "digest-old")
    store.update_batch("press-old", state="accepted")
    # A newer press takes the question while press-old is still in flight.
    store.reopen_questions("s1", [question_id])
    store.commit_batch("press-new", "s1", [question_id], "new text", "digest-new")

    cancelled = store.cancel_batch_and_reopen("press-old", admission_id="admission-old")

    assert cancelled["state"] == "cancelled"
    assert cancelled["admission_id"] == "admission-old"
    assert store.get(question_id)["state"] == "submitted"
    assert store.get_batch("press-new")["state"] == "committed"
    assert store.get_tombstone("batch", "press-old")["state"] == "cancelled"


def test_commit_batch_refuses_a_secret_question_without_a_receipt(store, store_module):
    ordinary_id = store.register("s1", _item())["id"]
    secret_id = store.register("s1", _secret_item(question="Which key?"))["id"]

    with pytest.raises(store_module.StoreRefused) as raised:
        store.commit_batch("press-1", "s1", [ordinary_id, secret_id], "frozen text", "digest-1")

    assert raised.value.question_ids == (secret_id,)
    assert store.get(ordinary_id)["state"] == "open"
    assert store.get(secret_id)["state"] == "open"
    assert store.get_batch("press-1") is None


def test_commit_batch_accepts_a_secret_question_with_a_receipt(store):
    ordinary_id = store.register("s1", _item())["id"]
    secret_id = store.register("s1", _secret_item(question="Which key?"))["id"]
    store.stage_receipt(secret_id, {"kind": "secret_env", "name": "DEPLOY_KEY"})

    batch, created = store.commit_batch("press-1", "s1", [ordinary_id, secret_id], "frozen text", "digest-1")

    assert created is True and batch["state"] == "committed"
    assert store.get(ordinary_id)["state"] == "submitted"
    assert store.get(secret_id)["state"] == "submitted"


def test_record_refusal_keeps_questions_open_under_its_own_state(store, store_module):
    question_id = store.register("s1", _item())["id"]
    batch = store.record_refusal("press-1", "s1", [question_id], "digest-1", "conflict")

    assert "refused" in store_module.BATCH_STATES
    assert batch["state"] == "refused"
    assert batch["refusal"] == "conflict"
    assert store.get(question_id)["state"] == "open"


def test_a_retired_press_id_cannot_be_written_again(store, store_module):
    question_id = store.register("s1", _item())["id"]
    store.commit_batch("press-1", "s1", [question_id], "frozen text", "digest-1")
    store.retire_batch("press-1")

    assert store.get_tombstone("batch", "press-1")["state"] == "cancelled"
    with pytest.raises(store_module.StoreConflict):
        store.commit_batch("press-1", "s1", [question_id], "frozen text", "digest-1")


def test_extension_objects_keep_v2_fields_and_empty_choice_explanations_for_free_text(extension):
    v1 = extension.ext_v1("why", "choose a")
    v2 = extension.ext_v2("why", "choose a", ["para a", "para b"], choices=["a", "b"])
    free = extension.ext_v2("why", "", None, choices=[])

    assert set(v1) == {"schema", "explanation", "recommendation"}
    assert set(v2) == {"schema", "explanation", "recommendation", "choice_explanations"}
    assert v2["choice_explanations"] == ["para a", "para b"]
    assert free["choice_explanations"] == []
    with pytest.raises(ValueError):
        extension.ext_v2("why", "", ["a", "b", "c"], choices=["a", "b"])
    with pytest.raises(ValueError):
        extension.ext_v2("why", "", "not-a-list", choices=["a"])


def test_staged_receipts_survive_an_idempotent_replace_and_hold_no_value(store):
    question_id = store.register("s1", _secret_item(idempotency_key="secret"))["id"]
    receipt = {"kind": "secret_env", "name": "DEPLOY_KEY"}
    store.stage_receipt(question_id, receipt)
    store.register("s1", _secret_item(idempotency_key="secret", explanation="Rewritten."))

    row = store.get(question_id)
    assert row["safe_receipt"] == receipt
    assert row["explanation"] == "Rewritten."
    dumped = json.dumps(row)
    assert "super-secret-value" not in dumped


def test_open_counts_aggregates_open_rows_only(store):
    assert store.open_counts() == {}
    q1 = store.register("s1", _item(question="First?"))["id"]
    store.register("s1", _item(question="Second?"))
    q3 = store.register("s2", _item(question="Third?"))["id"]
    store.register("s3", _item(question="Fourth?"))
    store.resolve(q1, "chat", session_id="s1")
    store.commit_batch("press-s2", "s2", [q3], "frozen", "digest-s2")

    assert store.open_counts() == {"s1": 1, "s3": 1}


def test_list_all_open_returns_all_sessions_in_registration_order(store):
    assert store.list_all_open() == []
    q1 = store.register("s-b", _item(question="First?"))["id"]
    q2 = store.register("s-a", _item(question="Second?"))["id"]
    q3 = store.register("s-b", _item(question="Third?"))["id"]
    store.resolve(q1, "chat", session_id="s-b")
    rows = store.list_all_open()
    assert [row["id"] for row in rows] == [q2, q3]
    assert [row["session_id"] for row in rows] == ["s-a", "s-b"]
