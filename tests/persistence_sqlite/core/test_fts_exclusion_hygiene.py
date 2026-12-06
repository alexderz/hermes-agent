"""FTS indexes keep compacted originals and drop summaries and dead rows."""
from contextlib import closing

from persistence.sqlite._holder import StoreHolder
from persistence.sqlite._schema_ddl import FTS_STORAGE_VERSION
from persistence.sqlite.conversation._store.messages import append_message
from persistence.sqlite.conversation._store.sessions import create_session


def _open(tmp_path):
    db = StoreHolder(db_path=tmp_path / "state.db")
    if not db._fts_enabled:
        db.close()
        raise RuntimeError("FTS5 unavailable")
    return db


def _hits(db, table, token):
    return [row[0] for row in db._conn.execute(
        f"SELECT rowid FROM {table} WHERE {table} MATCH ?", (token,)
    ).fetchall()]


def _integrity(db):
    db._conn.execute("INSERT INTO messages_fts(messages_fts) VALUES('integrity-check')")
    if db._trigram_available:
        db._conn.execute(
            "INSERT INTO messages_fts_trigram(messages_fts_trigram) VALUES('integrity-check')"
        )


def test_fts_indexes_originals_and_drops_summaries_and_dead_rows(tmp_path):
    with closing(_open(tmp_path)) as db:
        create_session(db, "s", source="cli")
        active = append_message(db, "s", role="user", content="zzactive token stays")
        original = append_message(db, "s", role="user", content="zzcompact token stays")
        summary = append_message(db, "s", role="user", content="zzsummary token goes", _compressed_summary=True)
        dead = append_message(db, "s", role="user", content="zzdeadrow token goes")
        db._execute_write(lambda conn: conn.execute(
            "UPDATE messages SET active = 0, compacted = 1 WHERE id = ?", (original,)
        ))
        db._execute_write(lambda conn: conn.execute(
            "UPDATE messages SET active = 0, compacted = 0 WHERE id = ?", (dead,)
        ))
        _integrity(db)
        for table in ("messages_fts", "messages_fts_trigram"):
            if table.endswith("trigram") and not db._trigram_available:
                continue
            assert _hits(db, table, "zzactive") == [active]
            assert _hits(db, table, "zzcompact") == [original]
            assert _hits(db, table, "zzsummary") == []
            assert _hits(db, table, "zzdeadrow") == []

        db._execute_write(lambda conn: conn.execute(
            "UPDATE messages SET _compressed_summary = 1 WHERE id = ?", (active,)
        ))
        _integrity(db)
        assert _hits(db, "messages_fts", "zzactive") == []
        db._execute_write(lambda conn: conn.execute(
            "UPDATE messages SET _compressed_summary = 0, active = 1, compacted = 0 WHERE id = ?", (active,)
        ))
        db._execute_write(lambda conn: conn.execute("DELETE FROM messages WHERE id = ?", (summary,)))
        db._execute_write(lambda conn: conn.execute(
            "UPDATE messages SET active = 1, compacted = 0 WHERE id = ?", (dead,)
        ))
        _integrity(db)
        assert _hits(db, "messages_fts", "zzdeadrow") == [dead]
        db._execute_write(lambda conn: conn.execute("DELETE FROM messages WHERE id = ?", (dead,)))
        _integrity(db)
        assert _hits(db, "messages_fts", "zzdeadrow") == []


def test_v3_fts_layout_upgrades_and_rebuilds(tmp_path):
    path = tmp_path / "state.db"
    db = _open(tmp_path)
    try:
        create_session(db, "s", source="cli")
        append_message(db, "s", role="user", content="zzactive survives upgrade")
        summary = append_message(db, "s", role="user", content="zzsummary leaves on upgrade", _compressed_summary=True)
        db._conn.execute("DROP VIEW IF EXISTS messages_fts_src")
        db._conn.execute(
            "CREATE VIEW messages_fts_src AS SELECT id, content, tool_name, tool_calls FROM messages"
        )
        db._conn.execute("DROP VIEW IF EXISTS messages_fts_trigram_src")
        db._conn.execute(
            "CREATE VIEW messages_fts_trigram_src AS "
            "SELECT m.id, m.role, m.content, m.tool_name FROM messages m "
            "JOIN sessions s ON s.id = m.session_id"
        )
        db._conn.execute("INSERT INTO messages_fts(messages_fts) VALUES('rebuild')")
        if db._trigram_available:
            db._conn.execute("INSERT INTO messages_fts_trigram(messages_fts_trigram) VALUES('rebuild')")
        db._conn.execute(
            "INSERT INTO state_meta(key, value) VALUES('fts_storage_version', '3') "
            "ON CONFLICT(key) DO UPDATE SET value = '3'"
        )
        db._conn.commit()
    finally:
        db.close()

    with closing(StoreHolder(db_path=path)) as upgraded:
        base = upgraded._conn.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'view' AND name = 'messages_fts_src'"
        ).fetchone()[0]
        tri = upgraded._conn.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'view' AND name = 'messages_fts_trigram_src'"
        ).fetchone()[0]
        assert "compressed_summary" in base
        assert "compressed_summary" in tri
        trigger = upgraded._conn.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'trigger' AND name = 'messages_fts_update'"
        ).fetchone()[0]
        assert "compressed_summary" in trigger or "active" in trigger
        _integrity(upgraded)
        assert _hits(upgraded, "messages_fts", "zzsummary") == []
        assert _hits(upgraded, "messages_fts", "zzactive")
        assert upgraded.get_meta("fts_storage_version") == str(FTS_STORAGE_VERSION)
        assert summary
