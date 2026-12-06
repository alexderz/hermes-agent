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
