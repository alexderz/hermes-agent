"""Lightweight read-only SQLite session reader for low-memory CLI paths.

Owned by ``persistence.sqlite`` so session/lineage SQL stays in one place and
reuses canonical fragments from ``_schema_ddl`` and ``conversation._store.sql_common``
without importing ``SQLiteBackend``, ``hermes_cli.config``, or opening a writer.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any, Optional

from persistence.conversation.sessions import CANONICAL_BOT_CHAT_TITLE
from persistence.sqlite._schema_ddl import _RESET_CHILD_SQL, _sql_json_extract
from persistence.sqlite.conversation._store.sql_common import (
    _RECOVERABLE_END_REASONS,
    _SUBAGENT_CHILD_CLAUSE,
    _sql_session_last_active,
    escape_like,
)

_CHAIN_CAP = 1000
_REQUIRED_SESSION_COLUMNS = frozenset({
    "id",
    "source",
    "user_id",
    "session_key",
    "chat_id",
    "chat_type",
    "thread_id",
    "display_name",
    "origin_json",
    "model",
    "model_config",
    "parent_session_id",
    "started_at",
    "ended_at",
    "end_reason",
    "cwd",
    "git_branch",
    "git_repo_root",
    "title",
    "title_source",
    "last_activity_at",
    "archived",
    "auto_archived",
    "hidden",
    "profile_name",
})
_SESSION_COLUMNS = ", ".join(sorted(_REQUIRED_SESSION_COLUMNS))

_CHAIN_STEP_SQL = f"""
SELECT child.id
FROM sessions parent
JOIN sessions child ON child.parent_session_id = parent.id
WHERE parent.id = ?
  AND parent.end_reason = 'compression'
  AND {_sql_json_extract('child.model_config', '$._branched_from')} IS NULL
  AND {_sql_json_extract('child.model_config', '$._delegate_from')} IS NULL
  AND NOT ({_RESET_CHILD_SQL.format(a='child')})
  AND COALESCE(child.source, '') != 'tool'
  {_SUBAGENT_CHILD_CLAUSE}
ORDER BY
  CASE
    WHEN child.end_reason = 'compression' THEN 0
    WHEN child.ended_at IS NULL THEN 1
    ELSE 2
  END,
  {_sql_session_last_active("child")} DESC,
  child.started_at DESC,
  child.id DESC
LIMIT 1
"""
_CHAIN_STEP_SQL_WITHOUT_CREATED = _CHAIN_STEP_SQL.replace(_SUBAGENT_CHILD_CLAUSE, "")


def _continuation_child_sql(alias: str) -> str:
    return (
        f"COALESCE({alias}.source, '') != 'tool'"
        f" AND COALESCE({_sql_json_extract(alias + '.model_config', '$._branched_from')}, '') != {alias}.parent_session_id"
        f" AND COALESCE({_sql_json_extract(alias + '.model_config', '$._delegate_from')}, '') != {alias}.parent_session_id"
        f" AND COALESCE({_sql_json_extract(alias + '.model_config', '$._reset_from')}, '') != {alias}.parent_session_id"
        f" AND EXISTS (SELECT 1 FROM sessions parent_ended WHERE parent_ended.id = {alias}.parent_session_id"
        f" AND parent_ended.end_reason = 'compression')"
    )


_LINEAGE_SQL = f"""
WITH RECURSIVE
up(id, n, path) AS (
    SELECT id, 0, '/' || id || '/' FROM sessions WHERE id = ?
    UNION ALL
    SELECT parent.id, up.n + 1, up.path || parent.id || '/'
    FROM up
    JOIN sessions child ON child.id = up.id
    JOIN sessions parent ON parent.id = child.parent_session_id
    WHERE up.n + 1 < ?
      AND instr(up.path, '/' || parent.id || '/') = 0
      AND {_continuation_child_sql('child')}
),
reached AS (
    SELECT id FROM up ORDER BY n DESC LIMIT 1
),
down(id, n, path) AS (
    SELECT id, 0, '/' || id || '/' FROM reached
    UNION ALL
    SELECT child.id, down.n + 1, down.path || child.id || '/'
    FROM down
    JOIN sessions parent ON parent.id = down.id AND parent.end_reason = 'compression'
    JOIN sessions child ON child.id = (
        SELECT c.id FROM sessions c
        WHERE c.parent_session_id = parent.id
          AND {_continuation_child_sql('c')}
        ORDER BY c.started_at ASC, c.id ASC
        LIMIT 1
    )
    WHERE down.n + 1 < ?
      AND instr(down.path, '/' || child.id || '/') = 0
)
SELECT id FROM down ORDER BY n
"""


def _is_explicit_fork_row(row: dict[str, Any], *, include_reset: bool = False) -> bool:
    """Mirror ``_is_explicit_fork_child_row``: ``include_reset=False`` keeps compressed /new lineages intact."""
    if row.get("source") == "tool":
        return True
    cfg = row.get("model_config")
    if isinstance(cfg, str):
        try:
            cfg = json.loads(cfg)
        except json.JSONDecodeError:
            return False
    if not isinstance(cfg, dict):
        return False
    markers = (cfg.get("_branched_from"), cfg.get("_delegate_from"))
    if include_reset:
        markers += (cfg.get("_reset_from"),)
    parent_id = row.get("parent_session_id")
    return bool(parent_id) and any(marker == parent_id for marker in markers)


def _schema_compatible(conn: sqlite3.Connection) -> tuple[bool, bool]:
    """Return ``(compatible, has_created_source)`` for an existing ``state.db``."""
    session_cols = {row[1] for row in conn.execute("PRAGMA table_info(sessions)").fetchall()}
    if not _REQUIRED_SESSION_COLUMNS.issubset(session_cols):
        return False, False
    # _sql_session_last_active uses INDEXED BY idx_messages_session on messages.timestamp.
    has_idx = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'index' AND name = 'idx_messages_session' LIMIT 1"
    ).fetchone()
    if has_idx is None:
        return False, False
    msg_cols = {row[1] for row in conn.execute("PRAGMA table_info(messages)").fetchall()}
    if not {"session_id", "timestamp"}.issubset(msg_cols):
        return False, False
    return True, ("created_source" in session_cols)


class FastSqliteSessionReader:
    """Read-only, stdlib-``sqlite3`` session & lineage reader for CLI fast paths."""

    CANONICAL_BOT_CHAT_TITLE = CANONICAL_BOT_CHAT_TITLE

    def __init__(
        self,
        conn: Optional[sqlite3.Connection],
        *,
        has_created_source: bool = True,
        empty: bool = False,
    ) -> None:
        self._conn = conn
        self._empty = empty
        self._chain_sql = _CHAIN_STEP_SQL if has_created_source else _CHAIN_STEP_SQL_WITHOUT_CREATED

    @classmethod
    def empty(cls) -> FastSqliteSessionReader:
        return cls(None, empty=True)

    @classmethod
    def open(cls, db_path: Path) -> Optional[FastSqliteSessionReader]:
        """Open ``db_path`` strictly read-only, or return ``None`` to fall back to the full reader."""
        conn: Optional[sqlite3.Connection] = None
        try:
            uri = db_path.resolve().as_uri() + "?mode=ro"
            conn = sqlite3.connect(uri, uri=True)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA query_only = ON")
            conn.execute("PRAGMA busy_timeout = 5000")
            compatible, has_created_source = _schema_compatible(conn)
            if not compatible:
                conn.close()
                return None
            return cls(conn, has_created_source=has_created_source)
        except (OSError, sqlite3.Error, ValueError):
            if conn is not None:
                try:
                    conn.close()
                except sqlite3.Error:
                    pass
            return None

    def close(self) -> None:
        if self._conn is not None:
            try:
                self._conn.close()
            except sqlite3.Error:
                pass
            self._conn = None

    def get_session(self, session_id: str) -> Optional[dict[str, Any]]:
        if self._empty or self._conn is None:
            return None
        row = self._conn.execute(
            f"SELECT {_SESSION_COLUMNS} FROM sessions WHERE id = ?",
            (session_id,),
        ).fetchone()
        return dict(row) if row is not None else None

    def get_session_by_title(self, title: str) -> Optional[dict[str, Any]]:
        if self._empty or self._conn is None:
            return None
        row = self._conn.execute(
            f"SELECT {_SESSION_COLUMNS} FROM sessions WHERE title = ?",
            (title,),
        ).fetchone()
        if row is None:
            return None
        session = dict(row)
        if title != CANONICAL_BOT_CHAT_TITLE or not session.get("archived"):
            return session
        tip_id = self.get_compression_tip(session["id"]) or session["id"]
        tip = (self.get_session(tip_id) or session) if tip_id != session["id"] else session
        released = (
            bool(session.get("archived"))
            and not session.get("auto_archived")
            and (tip.get("end_reason") or "") not in _RECOVERABLE_END_REASONS
        )
        return None if released else session

    def get_session_title(self, session_id: str) -> Optional[str]:
        if self._empty or self._conn is None:
            return None
        row = self._conn.execute("SELECT title FROM sessions WHERE id = ?", (session_id,)).fetchone()
        return row["title"] if row is not None else None

    def resolve_session_id(self, session_id: str) -> Optional[str]:
        if self._empty or self._conn is None:
            return None
        exact = self._conn.execute("SELECT id FROM sessions WHERE id = ?", (session_id,)).fetchone()
        if exact is not None:
            return exact["id"]
        matches = self._conn.execute(
            "SELECT id FROM sessions WHERE id LIKE ? ESCAPE '\\' ORDER BY started_at DESC LIMIT 2",
            (f"{escape_like(session_id)}%",),
        ).fetchall()
        return matches[0]["id"] if len(matches) == 1 else None

    def get_compression_tip(self, session_id: str) -> str:
        if self._empty or self._conn is None:
            return session_id
        chain = [session_id]
        seen = {session_id}
        current = session_id
        for _ in range(_CHAIN_CAP):
            try:
                row = self._conn.execute(self._chain_sql, (current,)).fetchone()
            except sqlite3.OperationalError as exc:
                if "created_source" not in str(exc) or self._chain_sql == _CHAIN_STEP_SQL_WITHOUT_CREATED:
                    raise
                self._chain_sql = _CHAIN_STEP_SQL_WITHOUT_CREATED
                row = self._conn.execute(self._chain_sql, (current,)).fetchone()
            if row is None:
                break
            nxt = row["id"]
            if not nxt or nxt in seen:
                break
            seen.add(nxt)
            chain.append(nxt)
            current = nxt
        return chain[-1]

    def get_compression_lineage(self, session_id: str) -> tuple[str, ...]:
        if self._empty or self._conn is None:
            return ()
        session = self.get_session(session_id)
        if not session or _is_explicit_fork_row(session, include_reset=False):
            return (session_id,) if session else ()
        rows = self._conn.execute(_LINEAGE_SQL, (session_id, _CHAIN_CAP, _CHAIN_CAP)).fetchall()
        lineage = tuple(row["id"] for row in rows)
        return lineage if session_id in lineage else (session_id,)

    def titled_rows(self) -> list[dict[str, Any]]:
        if self._empty or self._conn is None:
            return []
        rows = self._conn.execute(
            "SELECT id, title, started_at FROM sessions WHERE title IS NOT NULL AND title != ''"
        ).fetchall()
        return [{"id": row["id"], "title": row["title"], "started_at": row["started_at"]} for row in rows]

    def prefix_rows(self, text: str) -> list[dict[str, Any]]:
        if self._empty or self._conn is None:
            return []
        rows = self._conn.execute(
            "SELECT id, title, started_at FROM sessions "
            "WHERE id LIKE ? ESCAPE '\\' ORDER BY started_at DESC",
            (f"{escape_like(text)}%",),
        ).fetchall()
        return [{"id": row["id"], "title": row["title"], "started_at": row["started_at"]} for row in rows]
