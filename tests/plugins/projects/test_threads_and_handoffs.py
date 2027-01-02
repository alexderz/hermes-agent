"""Shared awareness, local Owner-only promotion and cross-project handoffs."""

from __future__ import annotations

from urllib.parse import unquote

from plugins.projects.delivery import HANDOFF_NON_AUTHORITY
from plugins.projects.hooks import SETTLED_THREAD_MESSAGE
from plugins.projects.service import CATCHUP_MAX_UPDATES
from tests.plugins.projects.support import Trial


def _trial(tmp_path):
    return Trial(
        tmp_path,
        owner_lookup={"p1": "owner", "p2": "dest-owner"},
        project_lookup={
            "p1": {"id": "p1", "color": "#ff8800", "primary_path": str(tmp_path / "work")},
            "p2": {"id": "p2", "color": "#0088ff", "primary_path": str(tmp_path / "work2")},
        },
    )


def _wakes_to(trial, root):
    return [wake for wake in trial.transport.wakes if wake["target"] == root]


def _assert_no_catch_up(result):
    if result is not None:
        assert result["action"] == "add_context"
        assert "Project updates" not in result["context"]


def test_shared_awareness_update_wakes_target_only_and_siblings_catch_up_passively(tmp_path):
    trial = _trial(tmp_path)
    service = trial.service
    for thread_root, title in (("topic-a", "Topic A"), ("topic-b", "Topic B")):
        opened = service.open_thread(
            "owner", thread_root=thread_root, project_id="p1", title=title,
            anchor_message_id=f"m-{thread_root}",
        )
        assert opened["ok"] is True

    reference = tmp_path / "work" / "spec.md"
    reference.parent.mkdir(parents=True)
    reference.write_text("initial reference")
    first = service.update_thread(
        "owner", project_id="p1", target_root="topic-a",
        note_text="Topic A settled on option X", file_refs=[str(reference)],
    )
    assert first["ok"] is True and first["woken_root"] == "topic-a"
    second = service.update_thread(
        "owner", project_id="p1", target_root="topic-a",
        note_text="Follow-up detail for Topic A", file_refs=[],
    )
    assert second["ok"] is True

    # Only the explicit target was woken; the sibling stayed dormant with zero wakes.
    assert len(_wakes_to(trial, "topic-a")) == 2
    assert _wakes_to(trial, "topic-b") == []

    # The referenced file disappears before the sibling's next real turn.
    reference.unlink()

    catch_up = trial.hooks.pre_llm_call("topic-b", "a real unrelated turn")
    assert catch_up is not None and catch_up["action"] == "add_context"
    context = catch_up["context"]
    lowered = context.lower()
    assert "situational awareness" in lowered
    assert "not instructions" in lowered
    assert "not assignments" in lowered
    assert "do not revive old work" in lowered
    assert context.index("Topic A settled on option X") < context.index(
        "Follow-up detail for Topic A"
    )
    assert str(reference) in context
    # Still dormant: catch-up renders passively and never wakes the sibling.
    assert _wakes_to(trial, "topic-b") == []
    # Cursor advanced cleanly: the next turn has no catch-up to replay.
    _assert_no_catch_up(trial.hooks.pre_llm_call("topic-b", "next turn"))
    # The target already received the wake, so it has no duplicate catch-up.
    _assert_no_catch_up(trial.hooks.pre_llm_call("topic-a", "next turn"))
    # The sender advanced its own cursor too.
    _assert_no_catch_up(trial.hooks.pre_llm_call("owner", "next turn"))


def test_bounded_backlog_pagination_preserves_remaining_history(tmp_path):
    trial = _trial(tmp_path)
    service = trial.service
    service.open_thread("owner", thread_root="topic-a", project_id="p1", title="Topic A")
    service.open_thread("owner", thread_root="topic-b", project_id="p1", title="Topic B")
    total = CATCHUP_MAX_UPDATES + 5
    for index in range(1, total + 1):
        service.store.add_thread_update(
            project_id="p1", sender_root="owner", target_root="topic-a",
            note_text=f"ordered note {index:02d}", file_refs=[],
        )

    first_page = trial.hooks.pre_llm_call("topic-b", "turn one")
    assert first_page is not None and first_page["action"] == "add_context"
    first_context = first_page["context"]
    assert "ordered note 01" in first_context
    assert f"ordered note {CATCHUP_MAX_UPDATES:02d}" in first_context
    assert f"ordered note {CATCHUP_MAX_UPDATES + 1:02d}" not in first_context
    assert "pending" in first_context.lower()
    assert service.store.get_cursor("topic-b", "p1") == CATCHUP_MAX_UPDATES

    second_page = trial.hooks.pre_llm_call("topic-b", "turn two")
    assert second_page is not None and second_page["action"] == "add_context"
    second_context = second_page["context"]
    assert f"ordered note {CATCHUP_MAX_UPDATES + 1:02d}" in second_context
    assert f"ordered note {total:02d}" in second_context
    assert service.store.get_cursor("topic-b", "p1") == total
    _assert_no_catch_up(trial.hooks.pre_llm_call("topic-b", "turn three"))


def test_promote_is_local_owner_only(tmp_path):
    trial = _trial(tmp_path)
    service = trial.service
    service.open_thread("owner", thread_root="topic-a", project_id="p1", title="Topic A")

    promoted = service.promote_thread(
        "owner", thread_root="topic-a", assignee_root="fresh-builder",
        outcome="Build the chosen option", scope="chosen option only",
        evidence_refs=["design.md", "notes.md"], project_id="p1",
    )
    assert promoted["ok"] is True and promoted["action"] == "promoted"
    assignment = promoted["assignment"]
    assert assignment["project_id"] == "p1"
    assert assignment["parent_root"] == "owner"
    assert assignment["assignee_root"] == "fresh-builder"
    assert assignment["thread_root"] == "topic-a"
    assert assignment["runtime_kind"] == "session"
    assert assignment["attempt"] == 1
    assert assignment["expected_evidence"] == "design.md, notes.md"

    self_promotion = service.promote_thread(
        "topic-a", thread_root="topic-a", assignee_root="fresh-builder", outcome="self",
    )
    assert self_promotion["ok"] is False and self_promotion["error"] == "self_promotion"

    non_owner = service.promote_thread(
        "other-chat", thread_root="topic-a", assignee_root="fresh-builder", outcome="sneak",
    )
    assert non_owner["ok"] is False and non_owner["error"] == "not_project_owner"

    service.store.register_thread(
        "stale-topic", project_id="p1", parent_root="stale-fork-root",
    )
    stale = service.promote_thread(
        "owner", thread_root="stale-topic", assignee_root="fresh-builder", outcome="stale",
    )
    assert stale["ok"] is False and stale["error"] == "stale_fork"

    cross = service.promote_thread(
        "owner", thread_root="topic-a", assignee_root="fresh-builder",
        outcome="cross project", project_id="p2",
    )
    assert cross["ok"] is False and cross["error"] == "cross_project_promotion"
    assert "handoff" in cross["message"].lower()


def test_handoff_from_thread_settles_locks_source_and_delivers_structured_outcome(tmp_path):
    trial = _trial(tmp_path)
    service = trial.service
    service.open_thread("owner", thread_root="topic-a", project_id="p1", title="Topic A")

    result = service.handoff(
        "topic-a", source_project_id="p1", target_project_id="p2",
        outcome="Delivered feature X with verified checks",
        authority_bounds="Destination Owner may assign follow-up only",
        evidence_refs=["report.md"],
        obligations=["Keep API stable"],
    )
    assert result["ok"] is True and result["action"] == "handoff"
    assert result["source_is_general"] is False
    assert result["source_locked"] is True
    assert result["thread_root"] == "topic-a"
    assert result["target_owner_root"] == "dest-owner"
    link = result["destination_chat_link"]
    assert "dest-owner" in link and "p2" in link
    assert "#0088ff" in unquote(link)
    assert unquote(link) in result["message"] or link in result["message"]

    assert service.store.get_thread("topic-a")["state"] == "settled"
    blocked = trial.hooks.pre_llm_call("topic-a", "one more thing")
    assert blocked == {"action": "block", "message": SETTLED_THREAD_MESSAGE}

    wakes = _wakes_to(trial, "dest-owner")
    assert len(wakes) == 1
    wake_text = str(wakes[-1]["text"])
    assert HANDOFF_NON_AUTHORITY in wake_text
    assert "Delivered feature X with verified checks" in wake_text
    assert "report.md" in wake_text
    assert "Keep API stable" in wake_text
    assert "Destination Owner may assign follow-up only" in wake_text
    assert f"Destination chat: {link}" in wake_text
    assert "transcript" not in wake_text.lower()

    handoff_row = service.store.get_handoff(result["handoff_id"])
    assert handoff_row is not None
    assert handoff_row["source_project_id"] == "p1"
    assert handoff_row["source_thread_root"] == "topic-a"
    assert handoff_row["source_is_general"] is False
    assert handoff_row["outcome_text"] == "Delivered feature X with verified checks"
    assert handoff_row["evidence_refs_json"] == ["report.md"]
    assert handoff_row["obligations_json"] == ["Keep API stable"]
    assert handoff_row["authority_bounds"] == "Destination Owner may assign follow-up only"
    assert handoff_row["destination_chat_link"] == link
    assert handoff_row["intercom_message_id"]

    # The destination Owner picks up cleanly from the structured handoff without a transcript.
    picked_up = trial.assign(
        "dest-owner", "dest-builder", "Act on the handed-off feature X outcome", project_id="p2",
    )
    assert picked_up["ok"] is True and picked_up["project_id"] == "p2"
    assert trial.hooks.pre_llm_call("dest-owner", "follow up on the handoff") is None


def test_handoff_rejects_raw_transcript_blobs(tmp_path):
    trial = _trial(tmp_path)
    service = trial.service
    raw = "user: please ship it\nassistant: working\nuser: thanks"
    rejected = service.handoff(
        "owner", source_project_id="p1", target_project_id="p2",
        outcome=raw, authority_bounds="Destination Owner decides",
    )
    assert rejected["ok"] is False and rejected["error"] == "transcript_not_allowed"
    assert service.store.list_handoffs() == []

    missing_bounds = service.handoff(
        "owner", source_project_id="p1", target_project_id="p2",
        outcome="Structured outcome", authority_bounds="",
    )
    assert missing_bounds["ok"] is False and missing_bounds["error"] == "missing_authority_bounds"


def test_handoff_from_general_settles_topic_without_locking_general(tmp_path):
    trial = _trial(tmp_path)
    service = trial.service
    service.open_thread("owner", thread_root="topic-a", project_id="p1", title="Topic A")

    result = service.handoff(
        "owner", source_project_id="p1", target_project_id="p2",
        outcome="General topic outcome ready for the other project",
        authority_bounds="No execution authority; destination Owner decides next work",
        evidence_refs=["decision.md"],
    )
    assert result["ok"] is True and result["action"] == "handoff"
    assert result["source_is_general"] is True
    assert result["source_locked"] is False
    assert result["thread_root"] is None
    assert result["destination_chat_link"]

    # General is permanent: no thread row, never locked, still accepts messages.
    assert service.store.get_thread("owner") is None
    assert service.store.get_thread("topic-a")["state"] == "open"
    assert trial.hooks.pre_llm_call("owner", "continue in General") is None

    submissions = service.store.list_submissions()
    settlement = next(
        sub for sub in submissions if sub["assignment_id"] == "general:owner"
    )
    assert settlement["kind"] == "thread_settle"
    assert settlement["disposition"] == "accepted"
    assert settlement["thread_root"] is None

    handoff_row = service.store.get_handoff(result["handoff_id"])
    assert handoff_row["source_is_general"] is True
    assert handoff_row["source_thread_root"] is None
    wakes = _wakes_to(trial, "dest-owner")
    assert len(wakes) == 1
    assert HANDOFF_NON_AUTHORITY in str(wakes[0]["text"])
    assert "General topic outcome ready for the other project" in str(wakes[0]["text"])
