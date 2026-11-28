"""SRL-04: role writes refresh each holder's compression tip and leave prompts frozen."""

from __future__ import annotations

from hermes_plugins.session_roles.service import (
    assign_role,
    format_write_message,
    write_role_and_refresh,
)
from hermes_plugins.session_roles.store import read_role

from helpers import compression_pair, create_session


def test_write_refreshes_holder_tips_only(db):
    root, tip = compression_pair(db)
    assert db.lineage.lineage(tip)[0] == root
    assert db.lineage.tip(root) == tip
    other = create_session(db, "other", system_prompt="FROZEN")
    third = create_session(db, "third", system_prompt="FROZEN")
    idle = create_session(db, "idle", system_prompt="FROZEN")
    write_role_and_refresh("orchestrator", "seed")
    assign_role(root, "orchestrator")
    assign_role(other, "orchestrator")
    assign_role(third, "orchestrator")
    before = {
        "root": db.sessions.prompt_refresh_epoch(root),
        "tip": db.sessions.prompt_refresh_epoch(tip),
        "idle": db.sessions.prompt_refresh_epoch(idle),
    }
    info = write_role_and_refresh("orchestrator", "x" * 100)
    assert info["refreshed_sessions"] == 3
    assert info["message"] == (
        "Updated orchestrator (100 / 3,970 body chars; 130 / 4,000 rendered chars including "
        "30-char header). Queued next-turn prompt refresh for 3 active sessions holding this "
        "role; in-flight turns are untouched."
    )
    assert info["message"] == format_write_message(info)
    assert db.sessions.get(root).system_prompt == "FROZEN"
    assert db.sessions.get(tip).system_prompt == "FROZEN"
    assert db.sessions.get(other).system_prompt == "FROZEN"
    assert db.sessions.prompt_refresh_epoch(tip) > before["tip"]
    assert db.sessions.prompt_refresh_epoch(root) == before["root"] == 0
    assert db.sessions.prompt_refresh_epoch(idle) == before["idle"] == 0
    assert read_role("orchestrator").body == "x" * 100
    assert "orchestrator" in info["message"]
