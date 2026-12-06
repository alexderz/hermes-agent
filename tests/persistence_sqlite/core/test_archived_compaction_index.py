"""Partial index for the archived-compaction count, without touching the active index."""
from contextlib import closing

from persistence.sqlite._holder import StoreHolder
from persistence.sqlite.conversation._store.sessions import create_session
from persistence.sqlite.conversation._store.usage import _ARCHIVED_ROWS_SQL


def test_archived_count_uses_covering_partial_index_and_active_index_stays(tmp_path):
    path = tmp_path / "state.db"
    with closing(StoreHolder(path)) as holder:
        create_session(holder, "s", "cli")
        with holder._read_ctx() as conn:
            plan = " ".join(
                str(row[-1]) for row in conn.execute("EXPLAIN QUERY PLAN " + _ARCHIVED_ROWS_SQL, ("s",))
            )
            assert "idx_messages_session_archived" in plan, plan
            assert "COVERING" in plan.upper(), plan
            assert "SCAN messages" not in plan.upper() or "COVERING INDEX" in plan.upper(), plan
            # stored_reads forces this index; it must remain usable and unchanged.
            active = conn.execute(
                "SELECT sql FROM sqlite_master WHERE type = 'index' AND name = 'idx_messages_session_active'"
            ).fetchone()
            assert active is not None
            assert "session_id" in active[0] and "active" in active[0] and "timestamp" in active[0]
            conn.execute(
                "SELECT display_identity, MIN(id) FROM messages INDEXED BY idx_messages_session_active "
                "WHERE session_id = ? AND active = 0 AND timestamp IN (?) AND compacted = 0 "
                "AND display_identity IN (?) GROUP BY display_identity",
                ("s", 0.0, b"x"),
            ).fetchall()
            conn.execute(
                "SELECT message_uid, MIN(id) FROM messages INDEXED BY idx_messages_session_active "
                "WHERE session_id = ? AND active = 0 AND timestamp IN (?) AND message_uid IN (?) "
                "GROUP BY message_uid",
                ("s", 0.0, "uid"),
            ).fetchall()
