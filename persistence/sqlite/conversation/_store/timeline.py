"""The session timeline and prompt pages, read in one snapshot."""


from __future__ import annotations
import re
from contextlib import contextmanager
from session_rules.turns import project_compaction_message_for_display, user_originated_turn_view
from persistence.sqlite.conversation._store.compaction_display import not_a_later_tool_copy_sql
from persistence.sqlite.conversation._store.messages import (
    _decode_content, _decode_display_metadata, _encode_content, _row_to_message_dict,
)
from persistence.sqlite.conversation._store.messages_sql import DISPLAY_VISIBLE_SQL


_SYNTHETIC_PROMPT = re.compile(
    r"^\s*(?:\[IMPORTANT: Background process |\[ASYNC (?:DELEGATION )?(?:BATCH )?COMPLETE\b|"
    r"A background fan-out of \d+ subagent\(s\) you dispatched earlier has finished\.|"
    r"A background subagent you dispatched earlier has finished\.)",
    re.IGNORECASE,
)


def _prompt_preview(db, content, display_kind, summary, display_metadata):
    message = project_compaction_message_for_display({
        "role": "user", "content": _decode_content(content),
        "display_kind": display_kind, "_compressed_summary": bool(summary),
        "display_metadata": _decode_display_metadata(display_metadata),  # names a re-stated request (#131104)
    })
    if message is None or user_originated_turn_view(message) is None:
        return ""
    content = message.get("content")
    if isinstance(content, list):
        content = " ".join(
            part if isinstance(part, str) else part.get("text", "")
            for part in content if isinstance(part, (str, dict)))
    if not isinstance(content, str):
        return ""
    text = " ".join(content.split())
    if not text or _SYNTHETIC_PROMPT.match(text):
        return ""
    return text if len(text) <= 120 else text[:119].rstrip() + "…"


@contextmanager
def _snapshot(db):
    # The count and page must see the same compaction/rewind generation.
    with db._read_ctx() as conn:
        conn.execute("BEGIN")
        try:
            yield conn
        finally:
            if conn.in_transaction:
                conn.execute("ROLLBACK")


def _display_rows_sql(conn, session_id, *, users_only=False):
    """Return only representative ids and their stable first-row order, never bodies.

    Legacy stores cannot backfill on a GET. SQL groups their payload identities in
    SQLite; only user content crosses the Python boundary for carrier normalization.
    Current stores use the durable display index, including protected-tail copies.
    """
    filters = (" AND role = 'user'" if users_only else "") + DISPLAY_VISIBLE_SQL
    indexed = conn.execute(
        "SELECT 1 FROM messages WHERE session_id = ? AND (active = 1 OR compacted = 1) "
        f"{filters} AND (display_order IS NULL OR display_identity IS NULL) LIMIT 1",
        (session_id,),
    ).fetchone() is None
    if indexed:
        return f"""WITH display_rows AS (
            SELECT (SELECT candidate.id FROM messages candidate
                    WHERE candidate.session_id = :sid
                      AND candidate.display_order = m.display_order
                      AND (candidate.active = 1 OR candidate.compacted = 1){DISPLAY_VISIBLE_SQL}{not_a_later_tool_copy_sql('candidate')}
                    ORDER BY candidate.active DESC, candidate.id DESC LIMIT 1) AS row_id,
                   m.display_order AS sort_id
            FROM messages m WHERE session_id = :sid AND (active = 1 OR compacted = 1){filters}{not_a_later_tool_copy_sql('m')}
            GROUP BY m.display_order
        )"""
    return f"""WITH ranked AS (
        SELECT id, MIN(id) OVER identity AS sort_id,
               ROW_NUMBER() OVER (identity ORDER BY active DESC, id DESC) AS preference
        FROM messages WHERE session_id = :sid AND (active = 1 OR compacted = 1){filters}
        WINDOW identity AS (PARTITION BY role,
            CASE WHEN role = 'user' THEN timeline_identity_content(content, display_kind) ELSE content END,
            timestamp, tool_call_id, tool_calls, tool_name)
    ), display_rows AS (SELECT id AS row_id, sort_id FROM ranked WHERE preference = 1)"""


def _register_functions(db, conn):
    from session_rules.turns import split_user_originated_turn

    def identity_content(content, display_kind):
        handoff, live = split_user_originated_turn({
            "role": "user", "content": _decode_content(content), "display_kind": display_kind})
        return _encode_content(live.get("content")) if handoff is not None and live is not None else content

    conn.create_function("timeline_identity_content", 2, identity_content, deterministic=True)
    conn.create_function("timeline_preview", 4,
                         lambda content, kind, summary, metadata: _prompt_preview(db, content, kind, summary, metadata),
                         deterministic=True)


def _is_compaction_anchor(content, display_kind, summary, display_metadata) -> bool:
    from session_rules.turns import is_compaction_summary_message

    return is_compaction_summary_message({
        "role": "user",
        "content": _decode_content(content),
        "display_kind": display_kind,
        "_compressed_summary": bool(summary),
        "display_metadata": _decode_display_metadata(display_metadata),
    })


def get_session_messages_around(db, session_id, row_id, *, limit=120, include_compaction_markers=False):
    """Read at most *limit* display rows starting at an exact human prompt.

    Existence probes/counts contain ids only. Full payloads are fetched only for
    the selected bounded page, even when the anchor is deep in a transcript.
    """
    with _snapshot(db) as conn:
        _register_functions(db, conn)
        anchor = conn.execute(
            "SELECT content, display_kind, _compressed_summary, display_metadata FROM messages "
            "WHERE session_id = ? AND id = ? AND role = 'user' AND (active = 1 OR compacted = 1)",
            (session_id, row_id),
        ).fetchone()
        if anchor is None or not (
            _prompt_preview(db, *anchor)
            or (include_compaction_markers and _is_compaction_anchor(*anchor))
        ):
            return None
        sql = _display_rows_sql(conn, session_id)
        params = {"sid": session_id, "row_id": row_id, "limit": limit}
        selected = conn.execute(sql + """
            SELECT sort_id FROM display_rows WHERE row_id = :row_id
        """, params).fetchone()
        if selected is None:
            return None
        params["start"] = selected["sort_id"]
        counts = conn.execute(sql + """
            SELECT COUNT(*) AS total, COALESCE(SUM(sort_id < :start), 0) AS offset FROM display_rows
        """, params).fetchone()
        rows = conn.execute(sql + """
            SELECT m.* FROM (SELECT row_id, sort_id FROM display_rows
                            WHERE sort_id >= :start ORDER BY sort_id LIMIT :limit) AS page
            JOIN messages m ON m.id = page.row_id ORDER BY page.sort_id
        """, params).fetchall()
    messages = [_row_to_message_dict(db, row, warn_context="timeline jump", summary_flag=True) for row in rows]
    return {"messages": messages, "pagination": {
        "row_id": row_id, "limit": limit, "returned": len(messages), "order": "oldest",
        "offset": counts["offset"], "total": counts["total"],
        "has_older": counts["offset"] > 0,
        "has_newer": counts["offset"] + len(messages) < counts["total"],
    }}


def get_session_timeline(db, session_id, *, limit=500, after_row_id=0, order="oldest",
                         before_row_id=None, include_compactions=False):
    """Prompt pages. ``oldest`` (default) walks forward from ``after_row_id``.

    ``latest`` returns the newest ``limit`` prompts (``sort_id < before_row_id``
    when that cursor is set), newest-first. ``next_cursor`` is the oldest
    returned ``sort_id`` so the next page is strictly older. Compaction
    boundaries are included only when requested, and only inside this page's
    id window.
    """
    latest = order == "latest"
    with _snapshot(db) as conn:
        _register_functions(db, conn)
        sql = _display_rows_sql(conn, session_id, users_only=True) + """,
            prompts AS MATERIALIZED (
                SELECT row_id, sort_id, m.timestamp,
                       timeline_preview(m.content, m.display_kind, m._compressed_summary, m.display_metadata) AS preview
                FROM display_rows JOIN messages m ON m.id = row_id
            ), eligible AS MATERIALIZED (SELECT * FROM prompts WHERE preview <> '')
        """
        params = {"sid": session_id, "after": after_row_id, "before": before_row_id, "limit": limit + 1}
        if latest:
            rows = conn.execute(sql + """
                SELECT row_id, sort_id, timestamp, preview, (SELECT COUNT(*) FROM eligible) AS total
                FROM eligible WHERE (:before IS NULL OR sort_id < :before)
                ORDER BY sort_id DESC LIMIT :limit
            """, params).fetchall()
        else:
            rows = conn.execute(sql + """
                SELECT row_id, sort_id, timestamp, preview, (SELECT COUNT(*) FROM eligible) AS total
                FROM eligible WHERE sort_id > :after ORDER BY sort_id LIMIT :limit
            """, params).fetchall()
        total = rows[0]["total"] if rows else conn.execute(
            sql + "SELECT COUNT(*) FROM eligible", params).fetchone()[0]
        compactions = _compaction_marks(db, conn, session_id, rows, limit, latest, before_row_id) if include_compactions else None
    has_more = len(rows) > limit
    page = rows[:limit]
    payload = {
        "entries": [{"row_id": row["row_id"], "preview": row["preview"], "timestamp": row["timestamp"]}
                    for row in page],
        "pagination": {"limit": limit, "after_row_id": after_row_id, "returned": len(page),
                       "total": total, "has_more": has_more,
                       "next_cursor": (page[-1]["sort_id"] if has_more else None),
                       "order": "latest" if latest else "oldest"},
    }
    if include_compactions:
        payload["compactions"] = compactions or []
    return payload


def _compaction_marks(db, conn, session_id, rows, limit, latest, before_row_id):
    """Compaction boundaries whose ids sit in this prompt page's window."""
    page = rows[:limit]
    if not page and before_row_id:
        return []
    lower = page[-1]["sort_id"] if page and len(rows) > limit else 0
    upper = before_row_id if latest else (page[-1]["sort_id"] + 1 if page else None)
    if not latest and page:
        lower = page[0]["sort_id"]
    bounds = "AND id >= ?" if lower else ""
    params = [session_id]
    if lower:
        params.append(lower)
    if upper is not None:
        bounds += " AND id < ?"
        params.append(upper)
    found = conn.execute(
        "SELECT id, timestamp, content, display_kind, display_metadata, _compressed_summary "
        "FROM messages WHERE session_id = ? AND (active = 1 OR compacted = 1) "
        "AND COALESCE(_compressed_summary, 0) = 1 "
        f"{bounds} ORDER BY id DESC",
        params,
    ).fetchall()
    marks = []
    for row in found:
        preview, count = _compaction_preview(db, row)
        marks.append({
            "row_id": row["id"], "timestamp": row["timestamp"],
            "compacted_messages": count, "preview": preview,
        })
    return marks


def _compaction_preview(db, row):
    from agent.compaction_display import compaction_summary

    message = {
        "role": "user", "content": _decode_content(row["content"]),
        "display_kind": row["display_kind"], "_compressed_summary": bool(row["_compressed_summary"]),
        "display_metadata": _decode_display_metadata(row["display_metadata"]),
    }
    reader = compaction_summary(message) or {}
    text = reader.get("summary") or ""
    if not text:
        text = _prompt_preview(db, row["content"], row["display_kind"], row["_compressed_summary"], row["display_metadata"])
    text = " ".join(str(text).split())
    if len(text) > 120:
        text = text[:119].rstrip() + "…"
    count = reader.get("compacted_messages")
    return text, count if isinstance(count, int) else None
