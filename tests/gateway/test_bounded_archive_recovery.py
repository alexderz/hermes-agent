"""Bounded local recovery keeps an archive the 20,000-row display guard would drop."""
import json

from gateway.session_local_recovery import RESUME_HISTORY_BYTES, display_rows
from persistence_assembly import open_persistence, profile_scope
from tests.fixtures.storage_holder import raw_holder
from tests.fixtures.storage_seed import seed_messages, seed_session


def test_over_resume_cap_still_recovers_archive_within_byte_budget(tmp_path, monkeypatch):
    import storage_limits

    monkeypatch.setattr(storage_limits, "resolved_max_resume_messages", lambda: 10)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    with open_persistence(profile_scope(home=tmp_path)) as store:
        seed_session(store, "s", "cli")
        archived = [
            {"role": "user", "content": f"ARCHIVED-{i:02d}-" + ("x" * 200_000)}
            for i in range(20)
        ]
        seed_messages(store, "s", *archived)
        holder = raw_holder(store)
        holder._execute_write(
            lambda conn: conn.execute(
                "UPDATE messages SET active = 0, compacted = 1 WHERE session_id = ?", ("s",)
            )
        )
        seed_messages(
            store, "s",
            {"role": "user", "content": "LIVE-0"},
            {"role": "assistant", "content": "LIVE-1"},
            {"role": "user", "content": "LIVE-2"},
        )
        live, display, truncated = display_rows(store, "s")
        contents = [row["content"] for row in display]
        assert any(text.startswith("LIVE-") for text in contents)
        recovered = [text for text in contents if text.startswith("ARCHIVED-")]
        assert recovered, "archive must not be dropped just because the display count exceeds the cap"
        assert any(text.startswith("ARCHIVED-19-") for text in recovered)
        assert not any(text.startswith("ARCHIVED-00-") for text in recovered)
        assert truncated is True
        archived_bytes = sum(len(json.dumps(row, default=str)) for row in display if row["_row_id"] not in live)
        live_bytes = sum(len(json.dumps(row, default=str)) for row in display if row["_row_id"] in live)
        assert live_bytes + archived_bytes <= RESUME_HISTORY_BYTES
        assert len(live) == 3


def _over_budget_live(tmp_path, monkeypatch, *, archived: bool):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    store = open_persistence(profile_scope(home=tmp_path))
    seed_session(store, "s", "cli")
    if archived:
        seed_messages(store, "s", {"role": "user", "content": "OLD-ARCHIVE"})
        raw_holder(store)._execute_write(lambda conn: conn.execute(
            "UPDATE messages SET active = 0, compacted = 1 WHERE session_id = ?", ("s",)))
    seed_messages(store, "s", {"role": "user", "content": "L" * (RESUME_HISTORY_BYTES + 64)})
    return store


def test_live_over_budget_with_archive_marks_truncated(tmp_path, monkeypatch):
    import gateway.session_local_recovery as recovery

    store = _over_budget_live(tmp_path, monkeypatch, archived=True)
    try:
        live, display, truncated = display_rows(store, "s")
        assert live
        assert truncated is True
        assert all("OLD-ARCHIVE" not in str(row.get("content")) for row in display)
        monkeypatch.setattr(recovery, "transcript_target", lambda authority, ref: "s")
        monkeypatch.setattr(recovery, "authority_persistence", lambda authority: store)
        rows = recovery.local_history(object(), object())
        assert rows[0].get("archived_truncated") is True
    finally:
        store.close()


def test_live_over_budget_without_archive_is_complete(tmp_path, monkeypatch):
    import gateway.session_local_recovery as recovery

    store = _over_budget_live(tmp_path, monkeypatch, archived=False)
    try:
        _live, _display, truncated = display_rows(store, "s")
        assert truncated is False
        monkeypatch.setattr(recovery, "transcript_target", lambda authority, ref: "s")
        monkeypatch.setattr(recovery, "authority_persistence", lambda authority: store)
        rows = recovery.local_history(object(), object())
        assert rows
        assert all(not row.get("archived_truncated") for row in rows)
    finally:
        store.close()
