"""Projects store invariants: private storage, Stage 1 schema, single parent,
monotonic attempts, idempotent submissions, no self-approval and thread settlement."""

from __future__ import annotations

import sqlite3
import stat

import pytest

from plugins.projects.service import ProjectService
from plugins.projects.store import (
    ROLE_TABLES,
    SCHEMA_VERSION,
    STAGE1_TABLES,
    ProjectError,
    ProjectStore,
)


def _store(tmp_path):
    return ProjectStore(tmp_path / "plugin-data" / "projects" / "projects.db")


def test_store_has_private_modes_and_expected_tables(tmp_path):
    store = _store(tmp_path)
    assert stat.S_IMODE(store.dir.stat().st_mode) == 0o700
    assert stat.S_IMODE(store.path.stat().st_mode) == 0o600
    assert store.schema_version == SCHEMA_VERSION == 2
    with sqlite3.connect(store.path) as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() in ("wal", "delete")
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 2
        tables = {
            row[0] for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            )
        }
    expected = set(STAGE1_TABLES) | set(ROLE_TABLES)
    assert tables == expected
    assert {"roles", "meta"} <= tables
    assert "questions" not in tables
    assert not any(name.startswith("recovery_") for name in tables)
    assert store.table_names() == expected


def test_roles_and_meta_store_round_trip(tmp_path):
    store = _store(tmp_path)
    assert store.get_meta("session_roles_migrated_v1") is None
    store.set_meta("session_roles_migrated_v1", "123")
    assert store.get_meta("session_roles_migrated_v1") == "123"

    stored = store.put_role("chat", role="owner", source="explicit", updated_at=10)
    assert stored["role"] == "owner"
    assert store.get_role("chat")["source"] == "explicit"
    existing, written = store.put_role_if_absent(
        "chat", role="worker", source="explicit", updated_at=20
    )
    assert written is False and existing["role"] == "owner"
    fresh, written = store.put_role_if_absent(
        "child", role=None, source="cleared", updated_at=21
    )
    assert written is True and fresh["role"] is None
    assert store.prune_roles(["chat", "missing"]) == ["chat"]
    assert store.get_role("chat") is None
    assert store.get_role("child")["role"] is None


def test_single_owning_parent_and_monotonic_attempts(tmp_path):
    store = _store(tmp_path)
    first = store.assign(
        parent_root="owner", assignee_root="builder", outcome="build",
        assignment_id="a1", project_id="p1",
    )
    assert first["attempt"] == 1
    assert first["status"] == "open"
    with pytest.raises(ProjectError) as conflict:
        store.assign(
            parent_root="other", assignee_root="builder", outcome="steal",
            assignment_id="a1", project_id="p1",
        )
    assert conflict.value.code == "parent_conflict"

    submission, duplicate = store.create_submission(
        assignment_id="a1", attempt=1, idempotency_key="k1", sender_root="builder",
        recipient_root="owner", kind="deliverable", outcome_text="attempt one result",
    )
    assert duplicate is False
    revised = store.assign(
        parent_root="owner", assignee_root="builder", outcome="build v2",
        assignment_id="a1", project_id="p1",
    )
    assert revised["attempt"] == 2
    # A stale attempt cannot close, accept, supersede or update the newer attempt.
    with pytest.raises(ProjectError) as stale:
        store.dispose_submission(
            submission["submission_id"], parent_root="owner", disposition="accept_close",
        )
    assert stale.value.code == "stale_attempt"
    with pytest.raises(ProjectError) as stale_submit:
        store.create_submission(
            assignment_id="a1", attempt=1, idempotency_key="k2", sender_root="builder",
            recipient_root="owner", kind="deliverable", outcome_text="another stale",
        )
    assert stale_submit.value.code == "stale_attempt"
    with pytest.raises(ProjectError) as stale_mark:
        store.mark_assignment("a1", attempt=1, status="closed")
    assert stale_mark.value.code == "stale_attempt"


def test_idempotent_submission_returns_existing_row(tmp_path):
    store = _store(tmp_path)
    store.assign(parent_root="owner", assignee_root="builder", outcome="x", assignment_id="a1")
    first, duplicate = store.create_submission(
        assignment_id="a1", attempt=1, idempotency_key="same", sender_root="builder",
        recipient_root="owner", kind="deliverable", outcome_text="done",
    )
    second, duplicate = store.create_submission(
        assignment_id="a1", attempt=1, idempotency_key="same", sender_root="builder",
        recipient_root="owner", kind="deliverable", outcome_text="done again",
    )
    assert duplicate is True
    assert second["submission_id"] == first["submission_id"]
    assert len(store.list_submissions()) == 1


def test_no_self_approval_and_thread_settlement(tmp_path):
    store = _store(tmp_path)
    store.assign(parent_root="owner", assignee_root="builder", outcome="x", assignment_id="a1")
    submission, _ = store.create_submission(
        assignment_id="a1", attempt=1, idempotency_key="k", sender_root="builder",
        recipient_root="owner", kind="deliverable", outcome_text="done",
    )
    with pytest.raises(ProjectError) as exc:
        store.dispose_submission(
            submission["submission_id"], parent_root="builder", disposition="accept_close",
        )
    assert exc.value.code == "not_owning_parent"

    store.register_thread(
        "thread-1", project_id="p1", parent_root="owner", anchor_message_id="m1",
    )
    # An ordinary deliverable never settles or locks a thread.
    ordinary = store.create_submission(
        assignment_id="thread:thread-1", attempt=1, idempotency_key="ordinary",
        sender_root="builder", recipient_root="owner", kind="deliverable",
        outcome_text="just a deliverable", thread_root="thread-1",
    )[0]
    with pytest.raises(ProjectError) as ordinary_lock:
        store.settle_thread(
            "thread-1", submission_id=ordinary["submission_id"], sender_root="owner",
        )
    assert ordinary_lock.value.code == "ordinary_submission"
    assert store.get_thread("thread-1")["state"] == "open"

    settle_sub = store.create_submission(
        assignment_id="thread:thread-1", attempt=1, idempotency_key="s1", sender_root="builder",
        recipient_root="owner", kind="thread_settle", outcome_text="settle myself",
    )[0]
    with pytest.raises(ProjectError) as self_approval:
        store.settle_thread(
            "thread-1", submission_id=settle_sub["submission_id"], sender_root="builder",
        )
    assert self_approval.value.code in ("not_owning_parent", "self_approval")

    owner_sub = store.create_submission(
        assignment_id="thread:thread-1", attempt=1, idempotency_key="s2", sender_root="owner",
        recipient_root="owner", kind="thread_settle", outcome_text="outcome",
    )[0]
    settled = store.settle_thread(
        "thread-1", submission_id=owner_sub["submission_id"], sender_root="owner",
    )
    assert settled["state"] == "settled"
    assert store.is_thread_settled("thread-1")
    with pytest.raises(ProjectError) as closed:
        store.settle_thread(
            "thread-1", submission_id=owner_sub["submission_id"], sender_root="owner",
        )
    assert closed.value.code == "thread_already_settled"
    with pytest.raises(ProjectError) as unregistered:
        store.settle_thread("missing", submission_id=owner_sub["submission_id"], sender_root="owner")
    assert unregistered.value.code in ("unregistered_thread", "thread_already_settled")


def test_general_owner_chat_can_never_be_registered_or_locked(tmp_path):
    store = _store(tmp_path)
    with pytest.raises(ProjectError) as register:
        store.register_thread("owner", project_id="p1", parent_root="owner")
    assert register.value.code == "cannot_register_owner"
    assert store.get_thread("owner") is None


def test_lazy_suggested_folder_is_a_string_and_not_created_on_open(tmp_path):
    work = tmp_path / "work"
    service = ProjectService(
        tmp_path / "profile" / "plugin-data" / "projects",
        project_lookup=lambda pid: {"id": pid, "primary_path": str(work)},
        profile_home=tmp_path / "profile",
    )
    opened = service.open_thread(
        "owner", thread_root="topic-a", project_id="p1", title="Topic A",
    )
    assert opened["ok"] is True
    assert opened["suggested_folder"] == str(work / "topic-a")
    assert not work.exists()
    assert not (work / "topic-a").exists()

    explicit = "planned/folder"
    second = service.open_thread(
        "owner", thread_root="topic-b", project_id="p1", suggested_folder=explicit,
    )
    assert second["ok"] is True
    assert second["thread"]["suggested_folder"] == explicit
    assert not (tmp_path / "planned").exists()
