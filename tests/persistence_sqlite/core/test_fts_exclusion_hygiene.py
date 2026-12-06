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
        assert db.get_meta("fts_storage_version") == str(FTS_STORAGE_VERSION)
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


def test_v3_open_does_not_rebuild_and_maintenance_upgrades(tmp_path):
    """A populated v3 database stays on its views at open; maintenance performs the rebuild."""
    from persistence.sqlite._schema_ddl import FTS_TOOL_CONTENT_PREFIX_CHARS, fts_trigram_session_sql
    from persistence.sqlite.conversation._store.search import rebuild_fts, search_messages

    path = tmp_path / "state.db"
    db = _open(tmp_path)
    try:
        create_session(db, "s", source="cli")
        active = append_message(db, "s", role="user", content="zzactive survives upgrade")
        original = append_message(db, "s", role="user", content="zzcompact stays searchable", )
        db._execute_write(lambda conn: conn.execute(
            "UPDATE messages SET active = 0, compacted = 1 WHERE id = ?", (original,)))
        summary = append_message(
            db, "s", role="user", content="zzsummary leaves on upgrade", _compressed_summary=True)
        dead = append_message(db, "s", role="user", content="zzdeadrow leaves on upgrade")
        db._execute_write(lambda conn: conn.execute(
            "UPDATE messages SET active = 0, compacted = 0 WHERE id = ?", (dead,)))
        base_view = (
            "CREATE VIEW messages_fts_src AS SELECT id, "
            "CASE WHEN role = 'tool' THEN substr(COALESCE(content, ''), 1, "
            f"{FTS_TOOL_CONTENT_PREFIX_CHARS}) ELSE content END AS content, "
            "tool_name, tool_calls FROM messages"
        )
        tri_view = (
            "CREATE VIEW messages_fts_trigram_src AS SELECT m.id, m.role, m.content, m.tool_name "
            "FROM messages AS m JOIN sessions AS s ON s.id = m.session_id "
            f"WHERE m.role <> 'tool' AND {fts_trigram_session_sql('s')}"
        )
        db._conn.execute("DROP VIEW IF EXISTS messages_fts_src")
        db._conn.execute(base_view)
        db._conn.execute("DROP VIEW IF EXISTS messages_fts_trigram_src")
        db._conn.execute(tri_view)
        for name in (
            "messages_fts_insert", "messages_fts_delete", "messages_fts_update",
            "messages_fts_trigram_insert", "messages_fts_trigram_delete", "messages_fts_trigram_update",
        ):
            db._conn.execute(f"DROP TRIGGER IF EXISTS {name}")
        db._conn.executescript(
            "CREATE TRIGGER messages_fts_insert AFTER INSERT ON messages BEGIN "
            "INSERT INTO messages_fts(rowid, content, tool_name, tool_calls) "
            "SELECT id, content, tool_name, tool_calls FROM messages_fts_src WHERE id = new.id; END; "
            "CREATE TRIGGER messages_fts_delete AFTER DELETE ON messages BEGIN "
            "INSERT INTO messages_fts(messages_fts, rowid, content, tool_name, tool_calls) "
            "SELECT 'delete', id, content, tool_name, tool_calls FROM messages_fts_src WHERE id = old.id; END; "
            "CREATE TRIGGER messages_fts_update AFTER UPDATE OF content, tool_name, tool_calls, role ON messages "
            "BEGIN "
            "INSERT INTO messages_fts(messages_fts, rowid, content, tool_name, tool_calls) "
            "SELECT 'delete', id, content, tool_name, tool_calls FROM messages_fts_src WHERE id = old.id; "
            "INSERT INTO messages_fts(rowid, content, tool_name, tool_calls) "
            "SELECT id, content, tool_name, tool_calls FROM messages_fts_src WHERE id = new.id; END;"
        )
        db._conn.execute("INSERT INTO messages_fts(messages_fts) VALUES('rebuild')")
        if db._trigram_available:
            db._conn.execute("INSERT INTO messages_fts_trigram(messages_fts_trigram) VALUES('rebuild')")
        db._conn.execute(
            "INSERT INTO state_meta(key, value) VALUES('fts_storage_version', '3') "
            "ON CONFLICT(key) DO UPDATE SET value = '3'"
        )
        db._conn.commit()
        _integrity(db)
        assert _hits(db, "messages_fts", "zzsummary") == [summary]
    finally:
        db.close()

    reopened = StoreHolder(db_path=path)
    try:
        assert reopened.get_meta("fts_storage_version") == "3"
        view = reopened._conn.execute(
            "SELECT sql FROM sqlite_master WHERE name = 'messages_fts_src'"
        ).fetchone()[0]
        assert "compressed_summary" not in view
        append_message(reopened, "s", role="user", content="zzfresh write stays consistent")
        _integrity(reopened)
        assert search_messages(reopened, "zzsummary") == []
        assert search_messages(reopened, "zzdeadrow") == []
        assert search_messages(reopened, "zzactive")
        assert search_messages(reopened, "zzcompact")
        assert rebuild_fts(reopened) >= 1
        assert reopened.get_meta("fts_storage_version") == str(FTS_STORAGE_VERSION)
        upgraded = reopened._conn.execute(
            "SELECT sql FROM sqlite_master WHERE name = 'messages_fts_src'"
        ).fetchone()[0]
        assert "compressed_summary" in upgraded
        _integrity(reopened)
        assert _hits(reopened, "messages_fts", "zzsummary") == []
        assert _hits(reopened, "messages_fts", "zzdeadrow") == []
        assert _hits(reopened, "messages_fts", "zzcompact") == [original]
        assert _hits(reopened, "messages_fts", "zzactive") == [active]
        if reopened._trigram_available:
            assert _hits(reopened, "messages_fts_trigram", "zzsummary") == []
            _integrity(reopened)
    finally:
        reopened.close()
