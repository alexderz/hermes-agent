"""Durable, plugin-owned question and batch store.

The store lives at ``<profile home>/plugin-data/session-questions/session-questions.sqlite3`` and is
deliberately not ``plugin_db()``: the durability discipline is this module's own. Directory ``0700``,
database and lock ``0600``, WAL, one ``flock`` per operation (nonblocking, so a busy store refuses
instead of waiting), ``BEGIN IMMEDIATE`` for every write, idempotent creation, additive migration
and tombstones for retired batch ids.

A question row keeps every state (``open``, ``submitted``, ``resolved``, ``withdrawn``) so one id and
one idempotency key keep one meaning. A batch row is one owner-input press: its id is the screen's
press id and the native ``request_id``. This module stores what the later seams commit; it never
talks to the gateway, admits an owner input, or holds a secret value.

The store discipline (directory/file modes, lock, WAL, ``BEGIN IMMEDIATE``, idempotent create,
additive migration, tombstones) is adapted from ``hermes-deferred-questions`` 0.3.0 by Denis
Skripnik (web3blind), MIT licensed; see the bundled ``NOTICE``.
"""

from __future__ import annotations

import errno
import json
import os
import re
import sqlite3
import stat
import threading
import time
import uuid
from contextlib import contextmanager
from collections.abc import Iterable, Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any

from hermes_constants import get_hermes_home, mkdir_under_hermes_home
from sqlite_support import apply_wal_with_fallback

from . import extension

DB_FILENAME = "session-questions.sqlite3"
LOCK_FILENAME = "session-questions.lock"
DB_LABEL = "plugin-data/session-questions/session-questions.sqlite3"
SCHEMA_VERSION = 1

QUESTION_STATES = frozenset({"open", "submitted", "resolved", "withdrawn"})
BATCH_STATES = frozenset({"committed", "accepted", "delivered", "unknown", "cancelled", "stopped", "refused"})
IN_FLIGHT_BATCH_STATES = frozenset({"committed", "accepted", "unknown"})
SECRET_KINDS = frozenset({"", "secret_env", "secret_file"})

_SECRET_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_SOURCE_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_.:/-]{0,63}$")
_SECRET_FILE_FACT_KEYS = frozenset({"path", "mode", "owner", "group", "kind", "name"})
_SAFE_RECEIPT_KEYS = frozenset({
    "kind", "name", "path", "mode", "owner", "group", "status", "warning",
    "stored_as", "saved_to", "bytes", "byte_count",
})
# The umask is process-wide; every connection that can create the database or its sidecars
# serializes a 0077 window (plugins/intercom/record.py's discipline).
_UMASK_LOCK = threading.Lock()

_TABLE_COLUMNS: dict[str, dict[str, str]] = {
    "questions": {
        "id": "TEXT PRIMARY KEY",
        "session_id": "TEXT NOT NULL",
        "idempotency_key": "TEXT",
        "state": "TEXT NOT NULL DEFAULT 'open'",
        "question": "TEXT NOT NULL DEFAULT ''",
        "choices": "TEXT NOT NULL DEFAULT '[]'",
        "multi_select": "INTEGER NOT NULL DEFAULT 0",
        "secret_kind": "TEXT NOT NULL DEFAULT ''",
        "secret_facts": "TEXT",
        "explanation": "TEXT NOT NULL DEFAULT ''",
        "recommendation": "TEXT NOT NULL DEFAULT ''",
        "choice_explanations": "TEXT NOT NULL DEFAULT '[]'",
        "draft": "TEXT",
        "safe_receipt": "TEXT",
        "settlement_source": "TEXT",
        "created": "REAL NOT NULL DEFAULT 0",
        "updated": "REAL NOT NULL DEFAULT 0",
    },
    "batches": {
        "id": "TEXT PRIMARY KEY",
        "session_id": "TEXT NOT NULL",
        "state": "TEXT NOT NULL",
        "frozen_text": "TEXT NOT NULL DEFAULT ''",
        "question_ids": "TEXT NOT NULL DEFAULT '[]'",
        "payload_digest": "TEXT NOT NULL DEFAULT ''",
        "native_status": "TEXT NOT NULL DEFAULT ''",
        "native_outcome": "TEXT NOT NULL DEFAULT ''",
        "admission_id": "TEXT",
        "refusal": "TEXT",
        "created": "REAL NOT NULL DEFAULT 0",
        "updated": "REAL NOT NULL DEFAULT 0",
    },
    "tombstones": {
        "kind": "TEXT NOT NULL",
        "id": "TEXT NOT NULL",
        "session_id": "TEXT",
        "state": "TEXT NOT NULL",
        "completed": "REAL NOT NULL DEFAULT 0",
    },
}

_INDEXES = (
    "CREATE UNIQUE INDEX IF NOT EXISTS questions_session_idempotency "
    "ON questions(session_id, idempotency_key) WHERE idempotency_key IS NOT NULL",
    "CREATE INDEX IF NOT EXISTS questions_session_state ON questions(session_id, state)",
    "CREATE INDEX IF NOT EXISTS batches_session_created ON batches(session_id, created)",
    "CREATE UNIQUE INDEX IF NOT EXISTS tombstones_kind_id ON tombstones(kind, id)",
)


class StoreBusy(RuntimeError):
    """Another writer holds the store lease; the caller refuses instead of waiting."""


class StoreConflict(RuntimeError):
    """The same press id or idempotency key belongs to a different payload."""


class StoreRefused(RuntimeError):
    """The whole write is refused because a question in the subset is not open."""

    def __init__(self, question_ids: Sequence[str], message: str = "question subset is not open"):
        self.question_ids = tuple(question_ids)
        super().__init__(message)


def _session_id(session_id: Any) -> str:
    if not isinstance(session_id, str) or not session_id.strip():
        raise ValueError("session_id must be a non-empty string")
    return session_id


def _json_list(raw: Any) -> list:
    if not raw:
        return []
    value = json.loads(raw)
    return list(value) if isinstance(value, list) else []


def _json_object(raw: Any) -> dict | None:
    if not raw:
        return None
    value = json.loads(raw)
    return dict(value) if isinstance(value, dict) else None


def _refuse_symlink(path: Path, label: str) -> None:
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return
    if stat.S_ISLNK(info.st_mode):
        raise ValueError(f"{label} must not be a symlink")


@contextmanager
def _private_umask() -> Iterator[None]:
    """Serialize a 0077 umask window around every create/connect (process-wide state)."""
    with _UMASK_LOCK:
        previous = os.umask(0o077)
        try:
            yield
        finally:
            os.umask(previous)


def validate_secret_facts(secret_kind: str, facts: Any,
                          choices: Sequence[str] = ()) -> dict[str, str] | None:
    """Public facts only, validated by kind; messages never repeat a submitted value."""
    if not secret_kind:
        if facts is not None:
            raise ValueError("secret_facts belong only to a secret question")
        return None
    if choices:
        raise ValueError("a secret question cannot offer choices")
    if not isinstance(facts, Mapping):
        raise ValueError("secret_facts must be an object")
    if secret_kind == "secret_env":
        if set(facts) != {"name"}:
            raise ValueError("secret_env facts are exactly a name")
        name = facts["name"]
        if not isinstance(name, str) or not _SECRET_ENV_NAME_RE.fullmatch(name):
            raise ValueError("secret_env facts need a valid environment variable name")
        return {"name": name}
    if secret_kind == "secret_file":
        if set(facts) - _SECRET_FILE_FACT_KEYS or "path" not in facts:
            raise ValueError("secret_file facts are path plus optional public metadata")
        for value in facts.values():
            if not isinstance(value, str) or not value:
                raise ValueError("secret_file facts must be non-empty strings")
        return {key: value for key, value in facts.items()}
    raise ValueError("secret_kind must be empty, secret_env or secret_file")


def validate_safe_receipt(receipt: Any) -> dict[str, Any]:
    """A native receipt with no value: a strict key set and scalar types only."""
    if not isinstance(receipt, Mapping):
        raise ValueError("safe receipt must be an object")
    if set(receipt) - _SAFE_RECEIPT_KEYS:
        raise ValueError("safe receipt has an unsupported field")
    clean: dict[str, Any] = {}
    for key, value in receipt.items():
        if key in ("bytes", "byte_count"):
            if not isinstance(value, int) or isinstance(value, bool) or value < 0:
                raise ValueError("safe receipt byte counts must be non-negative integers")
        elif not isinstance(value, str):
            raise ValueError("safe receipt fields must be strings")
        clean[key] = value
    return clean


def _source_label(source: Any) -> str:
    if not isinstance(source, str) or not _SOURCE_RE.fullmatch(source.strip()):
        raise ValueError("settlement source must be a short label")
    return source.strip()


class SessionQuestionStore:
    """One profile's session-question store. Resolves the profile home on every construction."""

    def __init__(self, home: str | Path | None = None):
        self.home = Path(home) if home is not None else get_hermes_home()
        root = self.home
        self.dir = mkdir_under_hermes_home(root / "plugin-data" / "session-questions")
        self.path = self.dir / DB_FILENAME
        self.lock_path = self.dir / LOCK_FILENAME
        for path, label in ((self.dir, "store directory"), (self.path, "store database"),
                            (self.lock_path, "store lock")):
            _refuse_symlink(path, label)
        os.chmod(self.dir, 0o700)
        self._initialize()

    # ── durable plumbing ────────────────────────────────────────────────────

    def _open_lock_file(self) -> int:
        flags = os.O_CREAT | os.O_RDWR
        flags |= getattr(os, "O_CLOEXEC", 0)
        flags |= getattr(os, "O_NOFOLLOW", 0)
        with _private_umask():
            try:
                fd = os.open(self.lock_path, flags, 0o600)
            except OSError as exc:
                if exc.errno == errno.ELOOP:
                    raise ValueError("store lock must not be a symlink") from None
                raise
            os.fchmod(fd, 0o600)
        return fd

    @contextmanager
    def _lock(self) -> Iterator[None]:
        import fcntl

        fd = self._open_lock_file()
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise StoreBusy("session-questions store is busy") from None
            yield
        finally:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
            os.close(fd)

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        with _private_umask():
            _refuse_symlink(self.dir, "store directory")
            _refuse_symlink(self.path, "store database")
            db = sqlite3.connect(self.path, timeout=0)
            db.row_factory = sqlite3.Row
            try:
                db.execute("PRAGMA secure_delete=ON")
                yield db
                db.commit()
            except BaseException:
                db.rollback()
                raise
            finally:
                try:
                    self._tighten()
                finally:
                    db.close()

    @contextmanager
    def _read(self) -> Iterator[sqlite3.Connection]:
        with self._lock():
            with self._connection() as db:
                yield db

    @contextmanager
    def _write(self) -> Iterator[sqlite3.Connection]:
        with self._lock():
            try:
                with self._connection() as db:
                    db.execute("BEGIN IMMEDIATE")
                    yield db
            except sqlite3.OperationalError as exc:
                if "locked" in str(exc).lower() or "busy" in str(exc).lower():
                    raise StoreBusy("session-questions store is busy") from None
                raise

    def _tighten(self) -> None:
        """Mode 0700 on the directory, 0600 on regular database/lock files; never follow a link."""
        try:
            info = os.lstat(self.dir)
        except FileNotFoundError:
            pass
        else:
            if stat.S_ISDIR(info.st_mode):
                os.chmod(self.dir, 0o700)
        for path in (self.path, Path(str(self.path) + "-wal"),
                     Path(str(self.path) + "-shm"), self.lock_path):
            try:
                info = os.lstat(path)
            except FileNotFoundError:
                continue
            if stat.S_ISREG(info.st_mode):
                os.chmod(path, 0o600)

    def _initialize(self) -> None:
        with self._lock():
            with self._connection() as db:
                apply_wal_with_fallback(db, db_label=DB_LABEL)
                self._create_tables(db)
                self._migrate(db)

    @staticmethod
    def _create_tables(db: sqlite3.Connection) -> None:
        for table, columns in _TABLE_COLUMNS.items():
            body = ", ".join(f"{name} {spec}" for name, spec in columns.items())
            db.execute(f"CREATE TABLE IF NOT EXISTS {table} ({body})")
        db.execute("CREATE TABLE IF NOT EXISTS schema_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")

    @staticmethod
    def _migrate(db: sqlite3.Connection) -> None:
        for table, columns in _TABLE_COLUMNS.items():
            present = {row[1] for row in db.execute(f"PRAGMA table_info({table})")}
            for name, spec in columns.items():
                if name not in present:
                    db.execute(f"ALTER TABLE {table} ADD COLUMN {name} {spec}")
        for statement in _INDEXES:
            db.execute(statement)
        db.execute("INSERT INTO schema_meta(key, value) VALUES('schema_version', ?) "
                   "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (str(SCHEMA_VERSION),))

    @staticmethod
    def _decode_question(row: Mapping[str, Any] | None) -> dict[str, Any] | None:
        if row is None:
            return None
        data = dict(row)
        data["choices"] = _json_list(data.get("choices"))
        data["choice_explanations"] = _json_list(data.get("choice_explanations"))
        data["multi_select"] = bool(data.get("multi_select"))
        data["secret_facts"] = _json_object(data.get("secret_facts"))
        data["safe_receipt"] = _json_object(data.get("safe_receipt"))
        return data

    @staticmethod
    def _decode_batch(row: Mapping[str, Any] | None) -> dict[str, Any] | None:
        if row is None:
            return None
        data = dict(row)
        data["question_ids"] = _json_list(data.get("question_ids"))
        return data

    # ── questions ───────────────────────────────────────────────────────────

    def register(self, session_id: str, item: Mapping[str, Any]) -> dict[str, Any]:
        return self.register_many(session_id, [item])[0]

    def register_many(self, session_id: str, items: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
        """Write one open row per item and return ``{id, created, replaced, state}`` for each.

        A key that already names an open row replaces the base fields and both extension objects in
        this one transaction and keeps the id, the draft and any safe receipt. A key that names a
        settled row returns that row untouched. A missing key always mints a new question.
        """
        session = _session_id(session_id)
        prepared = [self._prepare(item) for item in items]
        results: list[dict[str, Any]] = []
        with self._write() as db:
            for entry in prepared:
                key = entry["idempotency_key"]
                existing = None
                if key is not None:
                    existing = db.execute(
                        "SELECT * FROM questions WHERE session_id=? AND idempotency_key=?",
                        (session, key)).fetchone()
                if existing is not None:
                    if existing["state"] == "open":
                        db.execute(
                            "UPDATE questions SET question=?, choices=?, multi_select=?, secret_kind=?, "
                            "secret_facts=?, explanation=?, recommendation=?, choice_explanations=?, "
                            "updated=? WHERE id=?",
                            (entry["question"], _dump(entry["choices"]), int(entry["multi_select"]),
                             entry["secret_kind"], _dump(entry["secret_facts"]), entry["explanation"],
                             entry["recommendation"], _dump(entry["choice_explanations"]),
                             time.time(), existing["id"]))
                        results.append({"id": existing["id"], "created": False, "replaced": True,
                                        "state": "open"})
                    else:
                        results.append({"id": existing["id"], "created": False, "replaced": False,
                                        "state": existing["state"]})
                    continue
                question_id = uuid.uuid4().hex
                now = time.time()
                db.execute(
                    "INSERT INTO questions(id, session_id, idempotency_key, state, question, choices, "
                    "multi_select, secret_kind, secret_facts, explanation, recommendation, "
                    "choice_explanations, created, updated) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (question_id, session, key, "open", entry["question"], _dump(entry["choices"]),
                     int(entry["multi_select"]), entry["secret_kind"], _dump(entry["secret_facts"]),
                     entry["explanation"], entry["recommendation"],
                     _dump(entry["choice_explanations"]), now, now))
                results.append({"id": question_id, "created": True, "replaced": False, "state": "open"})
        return results

    @staticmethod
    def _prepare(item: Mapping[str, Any]) -> dict[str, Any]:
        if not isinstance(item, Mapping):
            raise ValueError("a question must be an object")
        question = item.get("question")
        if not isinstance(question, str) or not question.strip():
            raise ValueError("question must be non-empty text")
        choices_raw = item.get("choices")
        if choices_raw is None:
            choices: list[str] = []
        elif isinstance(choices_raw, (list, tuple)) and all(isinstance(choice, str) for choice in choices_raw):
            choices = [choice.strip() for choice in choices_raw if choice.strip()]
        else:
            raise ValueError("choices must be a list of strings")
        secret_kind = item.get("secret_kind") or ""
        if secret_kind not in SECRET_KINDS:
            raise ValueError("secret_kind must be empty, secret_env or secret_file")
        secret_facts = validate_secret_facts(secret_kind, item.get("secret_facts"), choices)
        key = item.get("idempotency_key")
        if key is not None:
            if not isinstance(key, str) or not key.strip():
                raise ValueError("idempotency_key must be a non-empty string")
            key = key.strip()
        ext_v2 = extension.ext_v2(item.get("explanation"), item.get("recommendation"),
                                  item.get("choice_explanations"), choices)
        return {
            "question": question.strip(),
            "choices": choices,
            "multi_select": bool(item.get("multi_select")) and bool(choices),
            "secret_kind": secret_kind,
            "secret_facts": dict(secret_facts) if secret_facts is not None else None,
            "explanation": ext_v2["explanation"],
            "recommendation": ext_v2["recommendation"],
            "choice_explanations": ext_v2["choice_explanations"],
            "idempotency_key": key,
        }

    def get(self, question_id: str) -> dict[str, Any] | None:
        with self._read() as db:
            return self._decode_question(
                db.execute("SELECT * FROM questions WHERE id=?", (question_id,)).fetchone())

    def list_open(self, session_id: str) -> list[dict[str, Any]]:
        session = _session_id(session_id)
        with self._read() as db:
            rows = db.execute(
                "SELECT * FROM questions WHERE session_id=? AND state='open' ORDER BY created, id",
                (session,)).fetchall()
        return [self._decode_question(row) for row in rows]

    def list_all_open(self) -> list[dict[str, Any]]:
        """Return every open question across all sessions in registration order."""
        with self._read() as db:
            rows = db.execute(
                "SELECT * FROM questions WHERE state='open' ORDER BY created, id"
            ).fetchall()
        return [decoded for row in rows if (decoded := self._decode_question(row)) is not None]

    def open_counts(self) -> dict[str, int]:
        """Count open questions per stored session id, omitting sessions with zero open."""
        with self._read() as db:
            rows = db.execute(
                "SELECT session_id, COUNT(*) AS cnt FROM questions WHERE state='open' GROUP BY session_id"
            ).fetchall()
        return {str(row["session_id"]): int(row["cnt"]) for row in rows if int(row["cnt"]) > 0}

    def save_draft(self, question_id: str, draft: Any) -> dict[str, Any] | None:
        """Last writer wins. Whitespace-only text is not an answer: it clears the draft."""
        text = draft if isinstance(draft, str) and draft.strip() else None
        with self._write() as db:
            row = db.execute("SELECT * FROM questions WHERE id=?", (question_id,)).fetchone()
            if row is None or row["state"] != "open" or row["secret_kind"]:
                return None
            db.execute("UPDATE questions SET draft=?, updated=? WHERE id=?", (text, time.time(), question_id))
        return self.get(question_id)

    def stage_receipt(self, question_id: str, receipt: Mapping[str, Any]) -> dict[str, Any] | None:
        """Replace the one safe receipt on an open secret question. Facts only; never a value."""
        clean = validate_safe_receipt(receipt)
        with self._write() as db:
            row = db.execute("SELECT * FROM questions WHERE id=?", (question_id,)).fetchone()
            if row is None or row["state"] != "open" or not row["secret_kind"]:
                return None
            db.execute("UPDATE questions SET safe_receipt=?, updated=? WHERE id=?",
                       (_dump(clean), time.time(), question_id))
        return self.get(question_id)

    def resolve(self, question_id: str, source: str, *,
                session_id: str | None = None) -> dict[str, Any] | None:
        if session_id is not None:
            return self.settle_open(session_id, question_id, "resolved", source)[0]
        return self._settle(question_id, "resolved", source)

    def withdraw(self, question_id: str, source: str, *,
                 session_id: str | None = None) -> dict[str, Any] | None:
        if session_id is not None:
            return self.settle_open(session_id, question_id, "withdrawn", source)[0]
        return self._settle(question_id, "withdrawn", source)

    def settle_open(self, session_id: str, question_id: str, state: str,
                    source: str) -> tuple[dict[str, Any] | None, bool]:
        """Settle one open row for this session and report ``changed`` from the same write."""
        session = _session_id(session_id)
        if state not in ("resolved", "withdrawn"):
            raise ValueError("settle state must be resolved or withdrawn")
        clean_source = _source_label(source)
        with self._write() as db:
            cursor = db.execute(
                "UPDATE questions SET state=?, settlement_source=?, updated=? "
                "WHERE id=? AND session_id=? AND state='open'",
                (state, clean_source, time.time(), question_id, session))
            changed = cursor.rowcount > 0
            row = db.execute("SELECT * FROM questions WHERE id=? AND session_id=?",
                             (question_id, session)).fetchone()
        return self._decode_question(row), changed

    def _settle(self, question_id: str, state: str, source: str) -> dict[str, Any] | None:
        clean_source = _source_label(source)
        with self._write() as db:
            db.execute("UPDATE questions SET state=?, settlement_source=?, updated=? "
                       "WHERE id=? AND state='open'", (state, clean_source, time.time(), question_id))
        return self.get(question_id)

    # ── batches ─────────────────────────────────────────────────────────────

    def commit_batch(self, batch_id: str, session_id: str, question_ids: Sequence[str],
                     frozen_text: str, payload_digest: str) -> tuple[dict[str, Any], bool]:
        """Mark the whole open subset ``submitted`` and write the batch in one transaction."""
        session = _session_id(session_id)
        batch = _batch_id(batch_id)
        ids = _unique_ids(question_ids)
        with self._write() as db:
            if db.execute("SELECT 1 FROM tombstones WHERE kind='batch' AND id=?", (batch,)).fetchone():
                raise StoreConflict(f"press id {batch!r} is retired")
            existing = db.execute("SELECT * FROM batches WHERE id=?", (batch,)).fetchone()
            if existing is not None:
                if (existing["session_id"], existing["payload_digest"],
                        _json_list(existing["question_ids"])) != (session, payload_digest, ids):
                    raise StoreConflict(f"press id {batch!r} already belongs to a different payload")
                return self._decode_batch(existing), False
            rows = db.execute(
                f"SELECT id, session_id, state, secret_kind, safe_receipt FROM questions "
                f"WHERE id IN ({','.join('?' * len(ids))})", ids).fetchall()
            states = {row["id"]: (row["session_id"], row["state"], row["secret_kind"], row["safe_receipt"])
                      for row in rows}
            unready = []
            for qid in ids:
                entry = states.get(qid)
                if (entry is None or entry[0] != session or entry[1] != "open"
                        or (entry[2] and not entry[3])):
                    unready.append(qid)
            if unready:
                raise StoreRefused(unready, "question subset is not open")
            now = time.time()
            db.execute(f"UPDATE questions SET state='submitted', updated=? "
                       f"WHERE id IN ({','.join('?' * len(ids))})", (now, *ids))
            db.execute("INSERT INTO batches(id, session_id, state, frozen_text, question_ids, "
                       "payload_digest, created, updated) VALUES(?,?,?,?,?,?,?,?)",
                       (batch, session, "committed", frozen_text, _dump(ids), payload_digest, now, now))
            inserted = db.execute("SELECT * FROM batches WHERE id=?", (batch,)).fetchone()
            return self._decode_batch(inserted), True

    def record_refusal(self, batch_id: str, session_id: str, question_ids: Sequence[str],
                       payload_digest: str, refusal: str, frozen_text: str = "") -> dict[str, Any]:
        """Remember a known noncommit on this press id; the questions stay exactly as they are."""
        session = _session_id(session_id)
        batch = _batch_id(batch_id)
        ids = _unique_ids(question_ids)
        with self._write() as db:
            existing = db.execute("SELECT * FROM batches WHERE id=?", (batch,)).fetchone()
            if existing is not None:
                if (existing["session_id"], existing["payload_digest"],
                        _json_list(existing["question_ids"])) != (session, payload_digest, ids):
                    raise StoreConflict(f"press id {batch!r} already belongs to a different payload")
                return self._decode_batch(existing)
            now = time.time()
            db.execute("INSERT INTO batches(id, session_id, state, frozen_text, question_ids, "
                       "payload_digest, refusal, created, updated) VALUES(?,?,?,?,?,?,?,?,?)",
                       (batch, session, "refused", frozen_text, _dump(ids), payload_digest, refusal,
                        now, now))
            return self._decode_batch(db.execute("SELECT * FROM batches WHERE id=?", (batch,)).fetchone())

    def get_batch(self, batch_id: str) -> dict[str, Any] | None:
        with self._read() as db:
            return self._decode_batch(db.execute("SELECT * FROM batches WHERE id=?", (batch_id,)).fetchone())

    def list_batches(self, session_id: str, states: Iterable[str] | None = None) -> list[dict[str, Any]]:
        session = _session_id(session_id)
        selected = tuple(states) if states is not None else None
        query = "SELECT * FROM batches WHERE session_id=?"
        params: list[Any] = [session]
        if selected is not None:
            query += f" AND state IN ({','.join('?' * len(selected))})"
            params.extend(selected)
        query += " ORDER BY created, id"
        with self._read() as db:
            rows = db.execute(query, params).fetchall()
        return [self._decode_batch(row) for row in rows]

    def update_batch(self, batch_id: str, **fields: Any) -> dict[str, Any] | None:
        allowed = {"state", "native_status", "native_outcome", "admission_id", "refusal"}
        unknown = set(fields) - allowed
        if unknown:
            raise ValueError(f"unsupported batch field(s): {', '.join(sorted(unknown))}")
        if "state" in fields and fields["state"] not in BATCH_STATES:
            raise ValueError(f"unknown batch state {fields['state']!r}")
        if not fields:
            return self.get_batch(batch_id)
        assignments = ", ".join(f"{name}=?" for name in fields)
        with self._write() as db:
            db.execute(f"UPDATE batches SET {assignments}, updated=? WHERE id=?",
                       (*fields.values(), time.time(), batch_id))
        return self.get_batch(batch_id)

    def reopen_questions(self, session_id: str, question_ids: Sequence[str]) -> list[dict[str, Any]]:
        session = _session_id(session_id)
        ids = _unique_ids(question_ids)
        with self._write() as db:
            db.execute(f"UPDATE questions SET state='open', settlement_source=NULL, updated=? "
                       f"WHERE session_id=? AND state='submitted' AND id IN ({','.join('?' * len(ids))})",
                       (time.time(), session, *ids))
        return [row for row in (self.get(qid) for qid in ids) if row is not None]

    def retire_batch(self, batch_id: str) -> dict[str, Any] | None:
        """Retire the press id so a later submit is a new press, never a replay of this one."""
        batch = _batch_id(batch_id)
        with self._write() as db:
            row = db.execute("SELECT * FROM batches WHERE id=?", (batch,)).fetchone()
            if row is None:
                return None
            now = time.time()
            db.execute("UPDATE batches SET state='cancelled', updated=? WHERE id=?", (now, batch))
            db.execute("INSERT INTO tombstones(kind, id, session_id, state, completed) "
                       "VALUES('batch', ?, ?, 'cancelled', ?) "
                       "ON CONFLICT(kind, id) DO UPDATE SET state=excluded.state, "
                       "completed=excluded.completed", (batch, row["session_id"], now))
        return self.get_batch(batch_id)

    def cancel_batch_and_reopen(self, batch_id: str, *,
                                admission_id: str | None = None) -> dict[str, Any] | None:
        """One transaction: retire a cancelled batch and reopen only the questions it still owns.

        A question another live batch of the same session holds (a subset recommitted after this
        batch's snapshot was taken) stays ``submitted``; a batch that is no longer in flight is
        returned unchanged, so a stale walk never reopens or retires twice."""
        batch = _batch_id(batch_id)
        with self._write() as db:
            row = db.execute("SELECT * FROM batches WHERE id=?", (batch,)).fetchone()
            if row is None:
                return None
            if row["state"] not in IN_FLIGHT_BATCH_STATES:
                return self._decode_batch(row)
            now = time.time()
            held = set()
            for other in db.execute(
                    "SELECT question_ids FROM batches WHERE session_id=? AND id<>? "
                    "AND state NOT IN ('cancelled', 'refused')", (row["session_id"], batch)):
                held.update(_json_list(other["question_ids"]))
            owned = [question_id for question_id in _json_list(row["question_ids"])
                     if question_id not in held]
            if owned:
                db.execute(f"UPDATE questions SET state='open', settlement_source=NULL, updated=? "
                           f"WHERE session_id=? AND state='submitted' "
                           f"AND id IN ({','.join('?' * len(owned))})",
                           (now, row["session_id"], *owned))
            db.execute("UPDATE batches SET state='cancelled', native_status='terminal', "
                       "native_outcome='cancelled', admission_id=COALESCE(?, admission_id), "
                       "updated=? WHERE id=?", (admission_id or None, now, batch))
            db.execute("INSERT INTO tombstones(kind, id, session_id, state, completed) "
                       "VALUES('batch', ?, ?, 'cancelled', ?) "
                       "ON CONFLICT(kind, id) DO UPDATE SET state=excluded.state, "
                       "completed=excluded.completed", (batch, row["session_id"], now))
            return self._decode_batch(db.execute("SELECT * FROM batches WHERE id=?", (batch,)).fetchone())

    def get_tombstone(self, kind: str, tombstone_id: str) -> dict[str, Any] | None:
        with self._read() as db:
            row = db.execute("SELECT * FROM tombstones WHERE kind=? AND id=?",
                             (kind, tombstone_id)).fetchone()
        return dict(row) if row is not None else None


def _dump(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _batch_id(batch_id: Any) -> str:
    if not isinstance(batch_id, str) or not batch_id.strip():
        raise ValueError("batch id must be a non-empty string")
    return batch_id


def _unique_ids(question_ids: Sequence[str]) -> list[str]:
    ids: list[str] = []
    for question_id in question_ids:
        if not isinstance(question_id, str) or not question_id:
            raise ValueError("question ids must be non-empty strings")
        if question_id not in ids:
            ids.append(question_id)
    if not ids:
        raise ValueError("a batch needs at least one question id")
    return ids


__all__ = [
    "BATCH_STATES", "DB_FILENAME", "IN_FLIGHT_BATCH_STATES", "LOCK_FILENAME", "QUESTION_STATES",
    "SCHEMA_VERSION", "SECRET_KINDS", "SessionQuestionStore", "StoreBusy", "StoreConflict",
    "StoreRefused",
]
