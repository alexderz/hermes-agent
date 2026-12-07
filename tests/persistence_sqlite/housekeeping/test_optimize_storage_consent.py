"""`hermes sessions optimize-storage` must not touch a single admission payload before the disk preflight and
the confirmation: answering ``n`` (or failing the disk check) leaves the store byte-identical."""

from __future__ import annotations

import json
import sqlite3
from argparse import Namespace

import pytest

from hermes_cli import sessions_cmd
from persistence_assembly import open_persistence, profile_scope, store_location

PROMPT = "prompt-" + "x" * 200_000


@pytest.fixture
def store(tmp_path):
    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    with open_persistence(profile_scope(home=home), eager=True) as persistence:
        yield persistence


def _db_path(store):
    path = store_location(store.scope)
    assert path is not None  # the sqlite provider always names a file
    return path


def _payload(store, admission_id="a-oversized"):
    with sqlite3.connect(_db_path(store)) as conn:
        return conn.execute("SELECT payload_json FROM session_admissions WHERE admission_id=?",
                            (admission_id,)).fetchone()[0]


def _seed_oversized(store, sid="s-ended"):
    with sqlite3.connect(_db_path(store)) as conn:
        conn.execute(
            "INSERT INTO sessions (id, source, started_at, ended_at, end_reason) VALUES (?,?,?,?,?)",
            (sid, "cli", 0.0, 1.0, "user_exit"))
        conn.execute(
            "INSERT INTO session_admissions (admission_id, request_id, principal_id, target_session_id,"
            " lineage_json, payload_json, payload_digest, intent, status) VALUES (?,?,?,?,?,?,?,?,?)",
            ("a-oversized", "req-a", "uid:960", sid, "{}", json.dumps({"text": PROMPT}),
             "digest-" + "0" * 32, "queue", "terminal"))
        conn.commit()


def test_declining_confirmation_writes_nothing(store, monkeypatch, capsys):
    _seed_oversized(store)
    before = _payload(store)
    monkeypatch.setattr(sessions_cmd, "_confirm_prompt", lambda prompt: False)

    code = sessions_cmd._cmd_optimize_storage(
        Namespace(yes=False, no_vacuum=True, force=False), persistence=store)

    assert code == 0
    assert _payload(store) == before
    assert "Cancelled." in capsys.readouterr().out


def test_a_failed_disk_preflight_writes_nothing(store, monkeypatch):
    from types import SimpleNamespace

    _seed_oversized(store)
    before = _payload(store)
    db_path = _db_path(store)

    class _IndexPendingAdmin:
        def fts_optimize_available(self) -> bool:
            return True

        def optimize_fts_storage(self, **_kwargs):  # pragma: no cover - must never be reached
            raise AssertionError("optimize must not run when the disk preflight fails")

    monkeypatch.setattr(sessions_cmd, "_store_admin", lambda persistence: (_IndexPendingAdmin(), db_path))
    monkeypatch.setattr(sessions_cmd.shutil, "disk_usage", lambda _p: SimpleNamespace(free=1))

    code = sessions_cmd._cmd_optimize_storage(
        Namespace(yes=True, no_vacuum=False, force=False), persistence=store)

    assert code == 1
    assert _payload(store) == before


def test_nothing_to_do_returns_without_writing(store, capsys):
    assert not store.maintenance.has_oversized_terminal_admissions()

    code = sessions_cmd._cmd_optimize_storage(
        Namespace(yes=True, no_vacuum=True, force=False), persistence=store)

    assert code is None
    assert "nothing to do" in capsys.readouterr().out
