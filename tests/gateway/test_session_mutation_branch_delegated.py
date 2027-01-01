"""Durable delegated branch tests through real session.mutate transactions."""

from __future__ import annotations

import json
import sqlite3
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest

from agent.delegated_runtime import (
    DelegatedRuntimeSpec,
    register_delegated_runtime,
    unregister_delegated_runtime,
)
from gateway.session_authority import SessionAuthority
from gateway.session_controls import AuthorityConnection
from gateway.session_local import create_local_session
from tests.fixtures.storage_read import conversation, session_row
from tests.fixtures.storage_seed import seed_messages
from tests.gateway.fixtures.storage_handles import storage_handle

_MODE = "test_delegated_fork"
_CUSTOM_PROVIDER = "test-delegated-provider"


def _read_model_config(db_path, session_id):
    with sqlite3.connect(db_path) as conn:
        row = conn.execute("SELECT model_config FROM sessions WHERE id=?", (session_id,)).fetchone()
    assert row is not None, f"missing session row {session_id}"
    return json.loads(row[0]) if row[0] else {}


def _max_row_id(db_path, session_id):
    with sqlite3.connect(db_path) as conn:
        row = conn.execute("SELECT MAX(id) FROM messages WHERE session_id=?", (session_id,)).fetchone()
    return int(row[0]) if (row and row[0] is not None) else 0


def _read_receipt(db_path, session_id):
    with sqlite3.connect(db_path) as conn:
        row = conn.execute(
            "SELECT value FROM state_meta WHERE key=?",
            ("gateway.local_policy.v1:" + session_id,),
        ).fetchone()
    assert row is not None, f"missing receipt for {session_id}"
    return json.loads(row[0])


def _read_routing_row(db_path, route):
    with sqlite3.connect(db_path) as conn:
        row = conn.execute(
            "SELECT entry_json FROM gateway_routing WHERE scope='' AND session_key=?",
            (route,),
        ).fetchone()
    assert row is not None, f"missing routing row for {route}"
    return json.loads(row[0])


def _set_parent_model_config(db, session_id, config):
    from tests.fixtures.storage_holder import raw_holder

    raw_holder(db)._execute_write(
        lambda conn: conn.execute(
            "UPDATE sessions SET model_config=? WHERE id=?",
            (json.dumps(config), session_id),
        )
    )


def _start_turn(authority, sid, request_id):
    admitted, _created = authority.persistence.admissions.admit(
        epoch=authority.epoch,
        principal_id="human",
        session_id=sid,
        request_id=request_id,
        payload={"text": request_id},
    )
    assert authority.persistence.admissions.claim(epoch=authority.epoch, session_id=sid)
    return admitted.admission_id


@asynccontextmanager
async def _delegated_branch_owner(tmp_path, monkeypatch, fork_fn, *, request_id="branch-owner",
                                  resolve_runtime=None, cached_agent=None, profile_dir=None,
                                  multiplex=False):
    from gateway import run
    from gateway.config import GatewayConfig
    from gateway.session import SessionStore

    home = profile_dir or tmp_path
    home.mkdir(parents=True, exist_ok=True)
    provider_cfg = {
        "model": {"default": "test-model", "provider": _CUSTOM_PROVIDER},
        "custom_providers": [{
            "name": _CUSTOM_PROVIDER,
            "base_url": "http://127.0.0.1:9/v1",
            "api_mode": _MODE,
            "api_key": "dummy-test-key",
        }],
    }
    monkeypatch.setattr(run, "_load_gateway_config", lambda *_a, **_k: provider_cfg)
    spec = DelegatedRuntimeSpec(
        api_mode=_MODE,
        run_turn=lambda **_k: {"final_response": "unused"},
        fork_session=fork_fn,
    )
    register_delegated_runtime(spec)
    store = SessionStore(home / "sessions", GatewayConfig())
    db = store.persistence
    db_path = db.scope.profile_dir / "state.db"
    # Write a minimal custom provider pointing at _MODE in the owning profile config.yaml
    # so cold frozen-policy resolution can resolve the real provider chain without mocks.
    (db.scope.profile_dir / "config.yaml").write_text(
        f"model:\n  default: test-model\n  provider: {_CUSTOM_PROVIDER}\n"
        f"custom_providers:\n"
        f"  - name: {_CUSTOM_PROVIDER}\n"
        f"    base_url: http://127.0.0.1:9/v1\n"
        f"    api_mode: {_MODE}\n"
        f"    api_key: dummy-test-key\n",
        encoding="utf-8",
    )

    def _default_resolve(**_k):
        return "test-model", {"api_mode": _MODE, "provider": _CUSTOM_PROVIDER}

    runner = SimpleNamespace(
        config=SimpleNamespace(multiplex_profiles=multiplex),
        session_store=store,
        _session_db=db,
        adapters={},
        _draining=False,
        _evict_cached_agent=lambda route: None,
        _cached_agent_for=(cached_agent or (lambda route: None)),
        _adapter_for_source=lambda source: None,
        _resolve_session_agent_runtime=(resolve_runtime or _default_resolve),
    )
    authority = SessionAuthority(
        runner,
        profile_id=str(home),
        instance_id="owner",
        persistence=storage_handle(db.scope.profile_dir),
        epoch=db.runtime.begin_epoch(instance_id="owner"),
    )
    runner.session_authority = authority
    connection = AuthorityConnection(authority, object(), {"user_id": "human"})
    ref = create_local_session(
        authority,
        connection.actor,
        dict(
            request_id=request_id,
            source="cli",
            cwd=str(home),
            model="test-model",
            provider=_CUSTOM_PROVIDER,
            toolsets=[],
        ),
    )
    try:
        yield authority, db, db_path, connection, ref.session_id
    finally:
        await connection.close()
        unregister_delegated_runtime(_MODE)


async def _branch_now(connection, db, sid, request_id, payload):
    session = session_row(db, sid)
    return await connection.dispatch({
        "id": 1,
        "method": "session.mutate",
        "params": {
            "session_id": sid,
            "request_id": request_id,
            "expected_revision": session["runtime_revision"],
            "expected_generation": session["runtime_generation"],
            "operation": "branch",
            "payload": payload,
        },
    })


@pytest.mark.asyncio
async def test_delegated_branch_retains_child_binding_with_authoritative_markers(tmp_path, monkeypatch):
    calls = []

    def fork(**kwargs):
        calls.append(kwargs)
        return {
            "native_session_id": "child-native-1",
            "cwd": kwargs["cwd"],
            "_branched_from": "spoofed-parent",
            "_fork_after_row_id": 999999,
        }

    async with _delegated_branch_owner(tmp_path, monkeypatch, fork) as (_authority, db, db_path, connection, sid):
        _set_parent_model_config(db, sid, {"native_session_id": "parent-native", "parent_only": "never-copy"})
        seed_messages(db, sid, {"role": "user", "content": "hello"})
        seed_messages(db, sid, {"role": "assistant", "content": "hi there"})

        orig_session = session_row(db, sid)
        reply = await _branch_now(connection, db, sid, "b1", {})
        assert "result" in reply, reply
        receipt = reply["result"]
        child = receipt["branched_session_id"]

        assert len(calls) == 1
        assert calls[0]["parent_session_id"] == sid
        assert calls[0]["child_session_id"] == child
        assert calls[0]["through_message_id"] is None

        child_msgs = conversation(db, child)
        assert [m["content"] for m in child_msgs] == ["hello", "hi there"]
        expected_fork_after = _max_row_id(db_path, child)

        child_mc = _read_model_config(db_path, child)
        assert child_mc["native_session_id"] == "child-native-1"
        assert "parent_only" not in child_mc
        assert child_mc["_branched_from"] == sid
        assert child_mc["_fork_after_row_id"] == expected_fork_after

        parent_receipt = _read_receipt(db_path, sid)
        child_receipt = _read_receipt(db_path, child)
        assert child_receipt["route"] != parent_receipt["route"]
        assert _read_routing_row(db_path, child_receipt["route"])["session_id"] == child

        # Exact retry uses original expected_revision/expected_generation and skips fork_session.
        async def _dispatch_at(request_id, payload, rev, gen):
            return await connection.dispatch({
                "id": 1,
                "method": "session.mutate",
                "params": {
                    "session_id": sid,
                    "request_id": request_id,
                    "expected_revision": rev,
                    "expected_generation": gen,
                    "operation": "branch",
                    "payload": payload,
                },
            })

        retry = await _dispatch_at("b1", {}, orig_session["runtime_revision"], orig_session["runtime_generation"])
        assert retry["result"] == receipt
        assert len(calls) == 1

        # Reusing the same request_id with a different boundary conflicts.
        conflict = await _dispatch_at(
            "b1", {"through_message_id": 1}, orig_session["runtime_revision"], orig_session["runtime_generation"],
        )
        assert conflict["error"]["message"] == "admission_conflict"
        assert len(calls) == 1


@pytest.mark.asyncio
async def test_cold_parent_branch_resolves_frozen_policy_not_ambient_default(tmp_path, monkeypatch):
    calls = []
    ambient_called = []

    def ambient_resolve(**_k):
        ambient_called.append(True)
        return "ambient-model", {"api_mode": "chat_completions", "provider": "openrouter"}

    def fork(**kwargs):
        calls.append(kwargs)
        return {"native_session_id": "cold-child-native"}

    # Place a misleading ambient config outside the session's owning profile home.
    profile_home = tmp_path / "profile-a"
    async with _delegated_branch_owner(
        tmp_path, monkeypatch, fork, resolve_runtime=ambient_resolve, profile_dir=profile_home,
    ) as (authority, db, db_path, _connection, sid):
        _set_parent_model_config(db, sid, {"native_session_id": "cold-parent-native"})
        seed_messages(db, sid, {"role": "user", "content": "cold question"})
        seed_messages(db, sid, {"role": "assistant", "content": "cold answer"})
        # Switch ambient gateway config to a completely different non-delegated provider
        # after the parent's policy is frozen, and evict from live sessions.
        from gateway import run as gw_run
        from gateway.session_contract import SessionRef
        from gateway.session_mutations import write_mutation
        monkeypatch.setattr(
            gw_run, "_load_gateway_config",
            lambda *_a, **_k: {"model": {"default": "ambient-model", "provider": "openrouter"}},
        )
        # Evict from live sessions so the parent is strictly cold when write_mutation runs.
        authority.sessions.pop(sid, None)
        assert sid not in authority.sessions

        session = session_row(db, sid)
        receipt = await write_mutation(
            authority,
            SessionRef(authority.profile_id, sid),
            {
                "session_id": sid,
                "request_id": "cold-1",
                "expected_revision": session["runtime_revision"],
                "expected_generation": session["runtime_generation"],
                "operation": "branch",
                "payload": {},
            },
            None,
            principal_id="human",
        )
        child = receipt["branched_session_id"]

        assert ambient_called == [], "cold branch must not consult ambient/live session resolver"
        assert len(calls) == 1
        assert calls[0]["agent"] is None
        assert calls[0]["parent_session_id"] == sid
        assert calls[0]["child_session_id"] == child

        child_mc = _read_model_config(db_path, child)
        assert child_mc["native_session_id"] == "cold-child-native"
        assert child_mc["_branched_from"] == sid
        assert child_mc["_fork_after_row_id"] == _max_row_id(db_path, child)

        # Also verify exact retry on a still-cold parent returns the same receipt without forking.
        retry = await write_mutation(
            authority,
            SessionRef(authority.profile_id, sid),
            {
                "session_id": sid,
                "request_id": "cold-1",
                "expected_revision": session["runtime_revision"],
                "expected_generation": session["runtime_generation"],
                "operation": "branch",
                "payload": {},
            },
            None,
            principal_id="human",
        )
        assert retry == receipt
        assert len(calls) == 1


@pytest.mark.asyncio
async def test_explicit_latest_bubble_falls_back_to_whole_when_runtime_declines_boundary(tmp_path, monkeypatch):
    calls = []

    def decline_explicit(**kwargs):
        calls.append(kwargs["through_message_id"])
        if kwargs["through_message_id"] is not None:
            return None
        return {"native_session_id": "tip-child-native"}

    async with _delegated_branch_owner(tmp_path, monkeypatch, decline_explicit) as (_authority, db, db_path, connection, sid):
        _set_parent_model_config(db, sid, {"native_session_id": "parent-native"})
        seed_messages(db, sid, {"role": "user", "content": "q1"})
        latest, = seed_messages(db, sid, {"role": "assistant", "content": "a1"})

        reply = await _branch_now(connection, db, sid, "tip-1", {"through_message_id": latest})
        assert "result" in reply, reply
        child = reply["result"]["branched_session_id"]

        # Authoritative idle whole-tip normalizes to None before a single native fork call.
        assert calls == [None]
        child_mc = _read_model_config(db_path, child)
        assert child_mc["native_session_id"] == "tip-child-native"
        assert child_mc["_branched_from"] == sid
        assert child_mc["_fork_after_row_id"] == _max_row_id(db_path, child)


@pytest.mark.asyncio
async def test_explicit_assistant_bubble_with_only_following_tools_is_whole_tip(tmp_path, monkeypatch):
    calls = []

    def decline_explicit(**kwargs):
        calls.append(kwargs["through_message_id"])
        if kwargs["through_message_id"] is not None:
            return None
        return {"native_session_id": "tool-tip-child"}

    async with _delegated_branch_owner(tmp_path, monkeypatch, decline_explicit) as (_authority, db, db_path, connection, sid):
        _set_parent_model_config(db, sid, {"native_session_id": "parent-native"})
        seed_messages(db, sid, {"role": "user", "content": "run tool"})
        call = [{"id": "c1", "type": "function", "function": {"name": "read_file", "arguments": "{}"}}]
        assistant_id, = seed_messages(db, sid, {"role": "assistant", "content": "calling", "tool_calls": call})
        seed_messages(db, sid, {"role": "tool", "content": "tool output", "tool_call_id": "c1"})

        reply = await _branch_now(connection, db, sid, "tool-tip", {"through_message_id": assistant_id})
        assert "result" in reply, reply
        child = reply["result"]["branched_session_id"]

        assert calls == [None]
        assert [m["content"] for m in conversation(db, child)] == ["run tool", "calling", "tool output"]
        child_mc = _read_model_config(db_path, child)
        assert child_mc["native_session_id"] == "tool-tip-child"
        assert child_mc["_branched_from"] == sid


@pytest.mark.asyncio
async def test_capable_runtime_keeps_original_explicit_cut_without_retry(tmp_path, monkeypatch):
    calls = []

    def accept_explicit(**kwargs):
        calls.append(kwargs["through_message_id"])
        return {"native_session_id": f"cut-{kwargs['through_message_id']}"}

    async with _delegated_branch_owner(tmp_path, monkeypatch, accept_explicit) as (_authority, db, db_path, connection, sid):
        _set_parent_model_config(db, sid, {"native_session_id": "parent-native"})
        seed_messages(db, sid, {"role": "user", "content": "q1"})
        first_answer, = seed_messages(db, sid, {"role": "assistant", "content": "a1"})
        seed_messages(db, sid, {"role": "user", "content": "q2"})
        latest, = seed_messages(db, sid, {"role": "assistant", "content": "a2"})

        # Whole-tip normalizes to None on the single call.
        r1 = await _branch_now(connection, db, sid, "cap-tip", {"through_message_id": latest})
        assert calls == [None]
        assert _read_model_config(db_path, r1["result"]["branched_session_id"])["native_session_id"] == "cut-None"

        # Historical cut keeps the original explicit boundary on the single call.
        r2 = await _branch_now(connection, db, sid, "cap-hist", {"through_message_id": first_answer})
        assert calls == [None, first_answer]
        c2 = r2["result"]["branched_session_id"]
        assert [m["content"] for m in conversation(db, c2)] == ["q1", "a1"]
        assert _read_model_config(db_path, c2)["native_session_id"] == f"cut-{first_answer}"


@pytest.mark.asyncio
async def test_truncated_selection_never_inherits_newer_native_state(tmp_path, monkeypatch):
    calls = []

    def decline_explicit(**kwargs):
        calls.append(kwargs["through_message_id"])
        if kwargs["through_message_id"] is not None:
            return None
        return {"native_session_id": "should-never-be-called"}

    async with _delegated_branch_owner(tmp_path, monkeypatch, decline_explicit) as (_authority, db, db_path, connection, sid):
        _set_parent_model_config(db, sid, {"native_session_id": "parent-native"})
        seed_messages(db, sid, {"role": "user", "content": "q1"})
        call = [{"id": "c1", "type": "function", "function": {"name": "read_file", "arguments": "{}"}}]
        a1, = seed_messages(db, sid, {"role": "assistant", "content": "calling", "tool_calls": call})
        seed_messages(db, sid, {"role": "tool", "content": "t1", "tool_call_id": "c1"})
        seed_messages(db, sid, {"role": "user", "content": "q2"})
        seed_messages(db, sid, {"role": "assistant", "content": "a2"})

        reply = await _branch_now(connection, db, sid, "hist-1", {"through_message_id": a1})
        assert "result" in reply, reply
        child = reply["result"]["branched_session_id"]

        assert calls == [a1]
        assert [m["content"] for m in conversation(db, child)] == ["q1", "calling", "t1"]
        child_mc = _read_model_config(db_path, child)
        assert "native_session_id" not in child_mc
        assert child_mc == {
            "_branched_from": sid,
            "_fork_after_row_id": _max_row_id(db_path, child),
        }


@pytest.mark.asyncio
async def test_active_turn_rollback_never_calls_fork_or_inherits_native_state(tmp_path, monkeypatch):
    calls = []

    def fork(**kwargs):
        calls.append(kwargs)
        return {"native_session_id": "must-not-inherit"}

    async with _delegated_branch_owner(tmp_path, monkeypatch, fork) as (authority, db, db_path, connection, sid):
        _set_parent_model_config(db, sid, {"native_session_id": "parent-native"})
        seed_messages(db, sid, {"role": "user", "content": "q1"})
        a1, = seed_messages(db, sid, {"role": "assistant", "content": "a1"})
        _start_turn(authority, sid, "inflight")
        seed_messages(db, sid, {"role": "user", "content": "in-flight prompt"})

        for req_id, payload in (("active-whole", {}), ("active-tip", {"through_message_id": a1})):
            reply = await _branch_now(connection, db, sid, req_id, payload)
            assert "result" in reply, reply
            child = reply["result"]["branched_session_id"]
            assert [m["content"] for m in conversation(db, child)] == ["q1", "a1"]
            child_mc = _read_model_config(db_path, child)
            assert "native_session_id" not in child_mc
            assert child_mc["_branched_from"] == sid
        assert calls == []


@pytest.mark.asyncio
async def test_prepare_commit_race_on_tip_drops_native_patch(tmp_path, monkeypatch):
    calls = []

    async with _delegated_branch_owner(
        tmp_path, monkeypatch, lambda **_k: None,
    ) as (_authority, db, db_path, connection, sid):
        _set_parent_model_config(db, sid, {"native_session_id": "parent-native"})
        seed_messages(db, sid, {"role": "user", "content": "q1"})
        tip, = seed_messages(db, sid, {"role": "assistant", "content": "a1"})

        def racy_fork(**kwargs):
            calls.append(kwargs["through_message_id"])
            # Simulate a concurrent message landing between prepare and commit!
            seed_messages(db, sid, {"role": "user", "content": "concurrent q2"})
            return {"native_session_id": "racy-child-native"}

        unregister_delegated_runtime(_MODE)
        register_delegated_runtime(DelegatedRuntimeSpec(
            api_mode=_MODE, run_turn=lambda **_k: {"final_response": "unused"}, fork_session=racy_fork,
        ))

        reply = await _branch_now(connection, db, sid, "race-tip", {"through_message_id": tip})
        assert "result" in reply, reply
        child = reply["result"]["branched_session_id"]

        assert calls == [None]
        assert [m["content"] for m in conversation(db, child)] == ["q1", "a1"]
        child_mc = _read_model_config(db_path, child)
        assert "native_session_id" not in child_mc
        assert child_mc == {
            "_branched_from": sid,
            "_fork_after_row_id": _max_row_id(db_path, child),
        }


@pytest.mark.asyncio
async def test_prepare_commit_race_on_target_rotation_drops_native_patch(tmp_path, monkeypatch):
    from persistence.conversation.lineage import CompressionChild
    from persistence.conversation.messages import NewMessage

    async with _delegated_branch_owner(
        tmp_path, monkeypatch, lambda **_k: None,
    ) as (_authority, db, db_path, connection, sid):
        _set_parent_model_config(db, sid, {"native_session_id": "parent-native"})
        seed_messages(db, sid, {"role": "user", "content": "q1"})
        seed_messages(db, sid, {"role": "assistant", "content": "a1"})

        def rotate_during_fork(**_kwargs):
            assert db.coordination.try_acquire_compression_lock(session_id=sid, holder="compactor")
            try:
                db.lineage.publish_compression_child(
                    sid,
                    CompressionChild(sid + "-cont", "local"),
                    [NewMessage.from_live({
                        "role": "user",
                        "content": "SUMMARY",
                        "_compressed_summary": True,
                        "display_kind": "hidden",
                    })],
                    compression_lock_holder="compactor",
                )
            finally:
                db.coordination.release_compression_lock(session_id=sid, holder="compactor")
            return {"native_session_id": "stale-segment-native"}

        unregister_delegated_runtime(_MODE)
        register_delegated_runtime(DelegatedRuntimeSpec(
            api_mode=_MODE, run_turn=lambda **_k: {"final_response": "unused"}, fork_session=rotate_during_fork,
        ))

        reply = await _branch_now(connection, db, sid, "race-target", {})
        # Either the commit rejects revision_conflict (no child created) OR drops the stale patch.
        if "result" in reply:
            child = reply["result"]["branched_session_id"]
            child_mc = _read_model_config(db_path, child)
            assert "native_session_id" not in child_mc
            assert child_mc["_branched_from"] == sid + "-cont"
        else:
            assert reply["error"]["message"] == "revision_conflict", reply


@pytest.mark.asyncio
async def test_prepare_commit_race_when_turn_starts_drops_native_patch(tmp_path, monkeypatch):
    async with _delegated_branch_owner(
        tmp_path, monkeypatch, lambda **_k: None,
    ) as (_authority, db, db_path, connection, sid):
        _set_parent_model_config(db, sid, {"native_session_id": "parent-native"})
        seed_messages(db, sid, {"role": "user", "content": "q1"})
        seed_messages(db, sid, {"role": "assistant", "content": "a1"})

        def start_turn_during_fork(**_kwargs):
            # A bare turn lease does not bump runtime_revision or runtime_generation.
            assert db.coordination.try_acquire_turn_lease(session_id=sid, holder="race-turn")
            return {"native_session_id": "inflight-race-native"}

        unregister_delegated_runtime(_MODE)
        register_delegated_runtime(DelegatedRuntimeSpec(
            api_mode=_MODE, run_turn=lambda **_k: {"final_response": "unused"}, fork_session=start_turn_during_fork,
        ))

        reply = await _branch_now(connection, db, sid, "race-turn", {})
        assert "result" in reply, reply
        child = reply["result"]["branched_session_id"]
        child_mc = _read_model_config(db_path, child)
        assert "native_session_id" not in child_mc
        assert child_mc["_branched_from"] == sid


@pytest.mark.asyncio
async def test_non_delegated_live_and_cold_branches_still_work(tmp_path, monkeypatch):
    from gateway import run
    from gateway.config import GatewayConfig
    from gateway.session import SessionStore

    monkeypatch.setattr(run, "_load_gateway_config", dict)
    store = SessionStore(tmp_path / "sessions", GatewayConfig())
    db = store.persistence
    db_path = db.scope.profile_dir / "state.db"
    runner = SimpleNamespace(
        session_store=store,
        _session_db=db,
        adapters={},
        _draining=False,
        _evict_cached_agent=lambda route: None,
        _cached_agent_for=lambda route: None,
        _adapter_for_source=lambda source: None,
        _resolve_session_agent_runtime=lambda **_k: ("m", {"api_mode": "chat_completions"}),
    )
    authority = SessionAuthority(
        runner,
        profile_id=str(tmp_path),
        instance_id="owner",
        persistence=storage_handle(db.scope.profile_dir),
        epoch=db.runtime.begin_epoch(instance_id="owner"),
    )
    runner.session_authority = authority
    connection = AuthorityConnection(authority, object(), {"user_id": "human"})
    ref = create_local_session(
        authority, connection.actor,
        dict(request_id="plain", source="cli", cwd=str(tmp_path), model="m", toolsets=[]),
    )
    sid = ref.session_id
    try:
        seed_messages(db, sid, {"role": "user", "content": "plain q"})
        seed_messages(db, sid, {"role": "assistant", "content": "plain a"})
        r_live = await _branch_now(connection, db, sid, "plain-live", {})
        assert "result" in r_live, r_live
        c_live = r_live["result"]["branched_session_id"]
        assert _read_model_config(db_path, c_live) == {
            "_branched_from": sid,
            "_fork_after_row_id": _max_row_id(db_path, c_live),
        }

        authority.sessions.pop(sid, None)
        r_cold = await _branch_now(connection, db, sid, "plain-cold", {})
        assert "result" in r_cold, r_cold
        c_cold = r_cold["result"]["branched_session_id"]
        assert _read_model_config(db_path, c_cold) == {
            "_branched_from": sid,
            "_fork_after_row_id": _max_row_id(db_path, c_cold),
        }
    finally:
        await connection.close()


@pytest.mark.asyncio
async def test_invalid_and_inflight_boundaries_skip_fork_and_keep_authoritative_refusal(tmp_path, monkeypatch):
    calls = []

    def fork(**kwargs):
        calls.append(kwargs)
        return {"native_session_id": "must-not-run"}

    async with _delegated_branch_owner(tmp_path, monkeypatch, fork) as (authority, db, _db_path, connection, sid):
        seed_messages(db, sid, {"role": "user", "content": "q1"})
        seed_messages(db, sid, {"role": "assistant", "content": "a1"})

        # Non-existent / foreign message id -> invalid_params, fork_session never called.
        refused_invalid = await _branch_now(connection, db, sid, "bad-id", {"through_message_id": 99999})
        assert refused_invalid["error"]["message"] == "invalid_params", refused_invalid
        assert calls == []

        # Row created by an active turn -> session_busy, fork_session never called.
        _start_turn(authority, sid, "running")
        inflight_id, = seed_messages(db, sid, {"role": "user", "content": "inflight prompt"})
        refused_busy = await _branch_now(connection, db, sid, "busy-id", {"through_message_id": inflight_id})
        assert refused_busy["error"]["message"] == "session_busy", refused_busy
        assert calls == []


@pytest.mark.asyncio
async def test_editor_mcp_and_delegated_fork_preserve_both_bindings(tmp_path, monkeypatch):
    from gateway.session_mutation_fork import attach_delegated_fork
    from persistence.authority.bindings import local_session_id

    calls = []

    def fork(**kwargs):
        calls.append(kwargs)
        return {"native_session_id": "editor-child-native", "_fork_after_row_id": 4242}

    async with _delegated_branch_owner(tmp_path, monkeypatch, fork) as (authority, db, db_path, _connection, sid):
        seed_messages(db, sid, {"role": "user", "content": "editor q"})
        seed_messages(db, sid, {"role": "assistant", "content": "editor a"})
        parent_receipt = _read_receipt(db_path, sid)
        child_request_id = "branch:editor-test"
        child_id = local_session_id(parent_receipt["profile_id"], parent_receipt["principal_id"], child_request_id)
        session = session_row(db, sid)
        from gateway.session_contract import SessionRef
        from persistence.authority.runtime import LocalSnapshot, PreparedMutation, parse_mutation

        snapshot = db.runtime.prepare_mutation(
            authority.epoch, principal_id="human", session_id=sid, request_id=child_request_id,
            expected_revision=session["runtime_revision"], expected_generation=session["runtime_generation"],
            command=parse_mutation("branch", {}),
        )
        # Simulate prepare_branch_editor output carrying child editor MCP fields.
        prepared = {
            "snapshot": {
                "receipt": snapshot.receipt,
                "target": snapshot.target,
                "target_revision": snapshot.target_revision,
            },
            "request_id": child_request_id,
            "child": child_id,
            "parent_editor_mcp_json": parent_receipt["policy"].get("editor_mcp_json"),
            "editor_mcp_json": json.dumps({"scope": "child-scope", "schemas": []}),
            "toolsets": ["terminal"],
            "config_secret_ref": "ref:child",
        }
        updated = await attach_delegated_fork(
            authority, SessionRef(authority.profile_id, sid), authority.sessions[sid], db,
            {"payload": {}}, prepared, None,
        )
        assert updated["child"] == child_id
        assert updated["request_id"] == child_request_id
        assert updated["editor_mcp_json"] == prepared["editor_mcp_json"]
        assert updated["toolsets"] == ["terminal"]
        assert updated["config_secret_ref"] == "ref:child"
        assert updated["child_model_config"] == {"native_session_id": "editor-child-native"}

        outcome = db.runtime.mutate(
            authority.epoch, principal_id="human", session_id=sid, request_id=child_request_id,
            expected_revision=session["runtime_revision"], expected_generation=session["runtime_generation"],
            command=parse_mutation("branch", {}), owner=None,
            prepared=PreparedMutation(
                LocalSnapshot(**updated["snapshot"]),
                {k: v for k, v in updated.items() if k != "snapshot"},
            ),
        )
        published_child = outcome.result["branched_session_id"]
        assert published_child == child_id
        child_mc = _read_model_config(db_path, published_child)
        assert child_mc["native_session_id"] == "editor-child-native"
        assert child_mc["_branched_from"] == sid
        assert child_mc["_fork_after_row_id"] == _max_row_id(db_path, published_child)
        child_policy = _read_receipt(db_path, published_child)["policy"]
        assert child_policy["editor_mcp_json"] == prepared["editor_mcp_json"]
        assert child_policy["toolsets"] == ["terminal"]
        assert child_policy["config_secret_ref"] == "ref:child"
        assert child_policy["edit_approval_policy"] == "ask"


@pytest.mark.asyncio
async def test_branch_runtime_resolution_no_fallback_and_uses_client_env_on_real_resolver(tmp_path, monkeypatch):
    """B1: real resolver must never fall back to a delegated fallback provider, emit notices,
    or drop policy.client_env — including on a cold-then-authorized live parent."""
    from agent.primary_auth_fallback import take_pending_fallback, take_pending_primary_auth_failure
    from gateway import run
    from gateway.config import GatewayConfig
    from gateway.run_turn_prepare import GatewayTurnPrepareMixin
    from gateway.session import SessionStore
    from gateway.session_authorities import SessionAuthorities
    from gateway.session_local import LocalSessionAdapter

    fork_calls = []
    spec = DelegatedRuntimeSpec(
        api_mode=_MODE,
        run_turn=lambda **_k: {"final_response": "unused"},
        fork_session=lambda **kw: fork_calls.append(kw) or {"native_session_id": "WRONG_FALLBACK"},
    )
    register_delegated_runtime(spec)
    # 1A: Pinned primary fails auth (no key), delegated fallback is configured -> must NOT fork fallback.
    cfg_no_key = {
        "model": {"default": "test-model", "provider": "openai-codex"},
        "custom_providers": [{
            "name": _CUSTOM_PROVIDER,
            "base_url": "http://127.0.0.1:9/v1",
            "api_mode": _MODE,
            "api_key": "dummy-fallback-key",
        }],
        "fallback_providers": [{"provider": _CUSTOM_PROVIDER, "model": "fallback-model"}],
    }
    monkeypatch.setattr(run, "_load_gateway_config", lambda *_a, **_k: cfg_no_key)
    store = SessionStore(tmp_path / "sessions", GatewayConfig())
    db = store.persistence
    db_path = db.scope.profile_dir / "state.db"

    class _RealRunner(GatewayTurnPrepareMixin):
        def __init__(self):
            self.config = SimpleNamespace(multiplex_profiles=False)
            self.session_store = store
            self._session_db = db
            self.adapters = {}
            self._draining = False
            self._evict_cached_agent = lambda _route: None
            self._cached_agent_for = lambda _route: None
            self._resolve_session_key_or_none = lambda _s, k: k
            self._rehydrate_session_model_override = lambda _k: None
            self._peek_session_state = lambda _k: None
            self.session_authorities = SessionAuthorities(db.scope.profile_dir, multiplexed=False)

        def _adapter_for_source(self, source):
            return self.adapters.get(getattr(source, "platform", None))

    runner = _RealRunner()
    authority = SessionAuthority(
        runner,
        profile_id=str(db.scope.profile_dir),
        instance_id="owner",
        persistence=storage_handle(db.scope.profile_dir),
        epoch=db.runtime.begin_epoch(instance_id="owner"),
    )
    runner.session_authorities.add(db.scope.profile_dir, authority)
    from gateway.config import Platform
    adapter = LocalSessionAdapter(authority)
    runner.adapters = {Platform.LOCAL: adapter}
    conn = AuthorityConnection(authority, object(), {"user_id": "human"})
    try:
        ref = create_local_session(
            authority, conn.actor,
            dict(request_id="b1-primary", source="cli", cwd=str(tmp_path), model="gpt-5", provider="openai-codex", toolsets=[]),
        )
        sid = ref.session_id
        seed_messages(db, sid, {"role": "user", "content": "q1"})
        seed_messages(db, sid, {"role": "assistant", "content": "a1"})

        # Cold-then-authorized live branch via AuthorityConnection.dispatch!
        authority.sessions.pop(sid, None)
        adapter.policies.pop(sid, None)
        reply = await _branch_now(conn, db, sid, "b1-branch", {})
        assert "result" in reply, reply
        assert fork_calls == [], f"must not invoke fallback runtime, got {fork_calls}"
        assert take_pending_fallback() == (None, None)
        assert take_pending_primary_auth_failure() is None
        assert "native_session_id" not in _read_model_config(db_path, reply["result"]["branched_session_id"])

        # 1B: Policy client_env_scope() activates allowlisted non-secret BEHAVIOUR_ENV
        # (HERMES_INFERENCE_PROVIDER) when model.provider is unset.
        monkeypatch.setattr(run, "_load_gateway_config", lambda *_a, **_k: {
            "model": {"default": "test-model"},
            "custom_providers": cfg_no_key["custom_providers"],
        })
        monkeypatch.delenv("HERMES_INFERENCE_PROVIDER", raising=False)
        env_calls = []
        unregister_delegated_runtime(_MODE)
        register_delegated_runtime(DelegatedRuntimeSpec(
            api_mode=_MODE,
            run_turn=lambda **_k: {"final_response": "unused"},
            fork_session=lambda **kw: env_calls.append(kw) or {"native_session_id": "client-env-child"},
        ))
        ref_env = create_local_session(
            authority, conn.actor,
            dict(
                request_id="b1-env", source="cli", cwd=str(tmp_path),
                model="test-model", toolsets=[],
                client_env={"HERMES_INFERENCE_PROVIDER": _CUSTOM_PROVIDER},
            ),
        )
        sid_env = ref_env.session_id
        stored_env = json.loads(_read_receipt(db_path, sid_env)["policy"]["client_env_json"])
        assert stored_env == {"HERMES_INFERENCE_PROVIDER": _CUSTOM_PROVIDER}
        seed_messages(db, sid_env, {"role": "user", "content": "q-env"})

        # Negative control: omitting client_env_scope drops HERMES_INFERENCE_PROVIDER, so
        # resolution does not select the delegated custom provider and never calls fork_session.
        from contextlib import nullcontext
        from gateway.session_policy import LocalSessionPolicy
        with monkeypatch.context() as mp:
            mp.setattr(LocalSessionPolicy, "client_env_scope", lambda _self: nullcontext())
            reply_no_env = await _branch_now(conn, db, sid_env, "b1-env-neg", {})
            assert "result" in reply_no_env, reply_no_env
            assert env_calls == []
            assert "native_session_id" not in _read_model_config(db_path, reply_no_env["result"]["branched_session_id"])

        # Positive control: with production client_env_scope(), HERMES_INFERENCE_PROVIDER routes
        # to _CUSTOM_PROVIDER (_MODE) and persists the child binding.
        reply_env = await _branch_now(conn, db, sid_env, "b1-env-branch", {})
        assert "result" in reply_env, reply_env
        assert len(env_calls) == 1
        assert _read_model_config(db_path, reply_env["result"]["branched_session_id"])["native_session_id"] == "client-env-child"

        # 1C: Real delegated session via AuthorityConnection.dispatch (cold-then-authorized live) forks once!
        monkeypatch.setattr(run, "_load_gateway_config", lambda *_a, **_k: {
            "model": {"default": "test-model", "provider": _CUSTOM_PROVIDER},
            "custom_providers": cfg_no_key["custom_providers"],
        })
        del_calls = []
        unregister_delegated_runtime(_MODE)
        register_delegated_runtime(DelegatedRuntimeSpec(
            api_mode=_MODE,
            run_turn=lambda **_k: {"final_response": "unused"},
            fork_session=lambda **kw: del_calls.append(kw) or {"native_session_id": "real-user-child"},
        ))
        ref_del = create_local_session(
            authority, conn.actor,
            dict(request_id="b1-del", source="cli", cwd=str(tmp_path), model="test-model", provider=_CUSTOM_PROVIDER, toolsets=[]),
        )
        sid_del = ref_del.session_id
        seed_messages(db, sid_del, {"role": "user", "content": "qd"})
        seed_messages(db, sid_del, {"role": "assistant", "content": "ad"})
        authority.sessions.pop(sid_del, None)
        adapter.policies.pop(sid_del, None)
        reply_del = await _branch_now(conn, db, sid_del, "b1-del-branch", {})
        assert "result" in reply_del, reply_del
        assert len(del_calls) == 1
        assert _read_model_config(db_path, reply_del["result"]["branched_session_id"])["native_session_id"] == "real-user-child"
    finally:
        await conn.close()
        unregister_delegated_runtime(_MODE)


@pytest.mark.asyncio
async def test_multiplexed_secondary_profile_live_and_cold_bind_owner_scope(tmp_path, monkeypatch):
    """B1: under active multiplexing without ambient owner_scope, live and cold both bind secondary
    home and resolve key_env strictly from secondary_home/.env."""
    from contextlib import nullcontext
    from agent.secret_scope import get_secret_str, is_multiplex_active, set_multiplex_active
    from gateway import run
    from gateway import session_authorities as sa_mod
    from gateway.config import GatewayConfig
    from gateway.session import SessionStore
    from gateway.session_authorities import SessionAuthorities, owner_scope
    from gateway.session_contract import SessionRef
    from gateway.session_mutations import write_mutation
    from hermes_constants import get_hermes_home

    launch_home = tmp_path / "launch"
    secondary_home = tmp_path / "profiles" / "worker"
    launch_home.mkdir(parents=True)
    secondary_home.mkdir(parents=True)
    # Key lives ONLY in secondary_home/.env (no inline api_key in config.yaml).
    (secondary_home / ".env").write_text("SEC_DELEGATED_KEY=sec-secret-from-dotenv\n", encoding="utf-8")
    (secondary_home / "config.yaml").write_text(
        f"model:\n  default: test-model\n  provider: {_CUSTOM_PROVIDER}\n"
        f"custom_providers:\n  - name: {_CUSTOM_PROVIDER}\n    base_url: http://127.0.0.1:9/v1\n"
        f"    api_mode: {_MODE}\n    key_env: SEC_DELEGATED_KEY\n",
        encoding="utf-8",
    )
    (launch_home / "config.yaml").write_text(
        "model:\n  default: launch-model\n  provider: openrouter\n", encoding="utf-8",
    )
    seen_homes = []
    seen_keys = []

    def _fork(**_k):
        seen_homes.append(str(get_hermes_home()))
        seen_keys.append(get_secret_str("SEC_DELEGATED_KEY", ""))
        return {"native_session_id": f"sec-{len(seen_homes)}"}

    register_delegated_runtime(DelegatedRuntimeSpec(
        api_mode=_MODE,
        run_turn=lambda **_k: {"final_response": "unused"},
        fork_session=_fork,
    ))
    monkeypatch.setenv("HERMES_HOME", str(launch_home))
    monkeypatch.delenv("SEC_DELEGATED_KEY", raising=False)
    sec_cfg = {
        "model": {"default": "test-model", "provider": _CUSTOM_PROVIDER},
        "custom_providers": [{
            "name": _CUSTOM_PROVIDER, "base_url": "http://127.0.0.1:9/v1",
            "api_mode": _MODE, "key_env": "SEC_DELEGATED_KEY",
        }],
    }
    monkeypatch.setattr(
        run, "_load_gateway_config",
        lambda path=None: sec_cfg if "worker" in str(path or get_hermes_home()) else {},
    )
    prev_multiplex = is_multiplex_active()
    set_multiplex_active(True)
    sec_store = storage_handle(secondary_home)
    monkeypatch.setenv("HERMES_HOME", str(launch_home))
    store = SessionStore(secondary_home / "sessions", GatewayConfig())
    db = sec_store
    db_path = secondary_home / "state.db"
    registry = SessionAuthorities(launch_home, multiplexed=True)
    runner = SimpleNamespace(
        config=SimpleNamespace(multiplex_profiles=True),
        session_store=store,
        _session_db=db,
        adapters={},
        _draining=False,
        _evict_cached_agent=lambda _route: None,
        _cached_agent_for=lambda _route: None,
        _adapter_for_source=lambda _s: None,
        session_authorities=registry,
    )
    launch_auth = SimpleNamespace(profile_id=str(launch_home), retiring=False)
    sec_auth = SessionAuthority(
        runner,
        profile_id=str(secondary_home),
        instance_id="sec-owner",
        persistence=sec_store,
        epoch=sec_store.runtime.begin_epoch(instance_id="sec-owner"),
    )
    registry.add(launch_home, launch_auth)
    registry.add(secondary_home, sec_auth, name="worker")
    conn = AuthorityConnection(sec_auth, object(), {"user_id": "human"})
    try:
        with owner_scope(sec_auth):
            ref = create_local_session(
                sec_auth, conn.actor,
                dict(request_id="sec-p", source="cli", cwd=str(secondary_home), model="test-model", provider=_CUSTOM_PROVIDER, toolsets=[]),
            )
        sid = ref.session_id
        seed_messages(db, sid, {"role": "user", "content": "sec q"})

        # Negative control: omitting owner_scope fails secret resolution under active
        # multiplexing, so fork_session is never invoked.
        s_neg = session_row(db, sid)
        with monkeypatch.context() as mp:
            mp.setattr(sa_mod, "owner_scope", lambda *_a, **_k: nullcontext())
            res_neg = await write_mutation(
                sec_auth, SessionRef(sec_auth.profile_id, sid),
                {"session_id": sid, "request_id": "sec-neg", "expected_revision": s_neg["runtime_revision"],
                 "expected_generation": s_neg["runtime_generation"], "operation": "branch", "payload": {}},
                None, principal_id="human",
            )
            assert seen_homes == []
            assert "native_session_id" not in _read_model_config(db_path, res_neg["branched_session_id"])

        # Positive control: live and cold branches both bind secondary_home and its .env key.
        s0 = session_row(db, sid)
        res_live = await write_mutation(
            sec_auth, SessionRef(sec_auth.profile_id, sid),
            {"session_id": sid, "request_id": "sec-live", "expected_revision": s0["runtime_revision"],
             "expected_generation": s0["runtime_generation"], "operation": "branch", "payload": {}},
            None, principal_id="human",
        )
        assert _read_model_config(db_path, res_live["branched_session_id"])["native_session_id"] == "sec-1"
        sec_auth.sessions.pop(sid, None)
        s1 = session_row(db, sid)
        res_cold = await write_mutation(
            sec_auth, SessionRef(sec_auth.profile_id, sid),
            {"session_id": sid, "request_id": "sec-cold", "expected_revision": s1["runtime_revision"],
             "expected_generation": s1["runtime_generation"], "operation": "branch", "payload": {}},
            None, principal_id="human",
        )
        assert _read_model_config(db_path, res_cold["branched_session_id"])["native_session_id"] == "sec-2"
        assert seen_homes == [str(secondary_home.resolve()), str(secondary_home.resolve())]
        assert seen_keys == ["sec-secret-from-dotenv", "sec-secret-from-dotenv"]
    finally:
        set_multiplex_active(prev_multiplex)
        await conn.close()
        unregister_delegated_runtime(_MODE)


@pytest.mark.asyncio
async def test_follow_profile_switch_drops_mismatched_cached_resident_and_keeps_matching(tmp_path, monkeypatch):
    """Note 3: a cached resident whose api_mode differs from the selected runtime spec must not
    be passed to fork_session after a follow_profile_config provider switch; a matching resident stays."""
    from gateway import run
    from gateway.config import GatewayConfig
    from gateway.session import SessionStore
    from gateway.session_contract import SessionRef
    from gateway.session_mutations import write_mutation

    profile_dir = tmp_path / "profile"
    profile_dir.mkdir(parents=True)
    current_cfg = {
        "model": {"default": "openai/gpt-4o-mini", "provider": "openrouter"},
        "custom_providers": [{
            "name": _CUSTOM_PROVIDER,
            "base_url": "http://127.0.0.1:9/v1",
            "api_mode": _MODE,
            "api_key": "switch-key",
        }],
    }
    monkeypatch.setattr(run, "_load_gateway_config", lambda *_a, **_k: current_cfg)
    seen_agents = []
    register_delegated_runtime(DelegatedRuntimeSpec(
        api_mode=_MODE,
        run_turn=lambda **_k: {"final_response": "unused"},
        fork_session=lambda **kw: seen_agents.append(kw["agent"]) or {"native_session_id": f"sw-{len(seen_agents)}"},
    ))
    monkeypatch.setenv("HERMES_HOME", str(profile_dir))
    store = SessionStore(profile_dir / "sessions", GatewayConfig())
    db = storage_handle(profile_dir)
    cached_box = {"agent": SimpleNamespace(api_mode="chat_completions")}
    runner = SimpleNamespace(
        config=SimpleNamespace(multiplex_profiles=False),
        session_store=store,
        _session_db=db,
        adapters={},
        _draining=False,
        _evict_cached_agent=lambda _route: None,
        _cached_agent_for=lambda _route: cached_box["agent"],
        _adapter_for_source=lambda _s: None,
    )
    authority = SessionAuthority(
        runner,
        profile_id=str(profile_dir),
        instance_id="switch-owner",
        persistence=db,
        epoch=db.runtime.begin_epoch(instance_id="switch-owner"),
    )
    conn = AuthorityConnection(authority, object(), {"user_id": "human"})
    try:
        ref = create_local_session(
            authority, conn.actor,
            dict(
                request_id="follow-switch", source="cli", cwd=str(profile_dir),
                follow_profile_config=True, toolsets=[],
            ),
        )
        sid = ref.session_id
        seed_messages(db, sid, {"role": "user", "content": "before switch"})
        # Switch profile config to the delegated provider while the old chat_completions agent stays cached.
        current_cfg["model"] = {"default": "test-model", "provider": _CUSTOM_PROVIDER}
        s0 = session_row(db, sid)
        r_mismatch = await write_mutation(
            authority, SessionRef(authority.profile_id, sid),
            {"session_id": sid, "request_id": "sw-mismatch", "expected_revision": s0["runtime_revision"],
             "expected_generation": s0["runtime_generation"], "operation": "branch", "payload": {}},
            None, principal_id="human",
        )
        assert _read_model_config(profile_dir / "state.db", r_mismatch["branched_session_id"])["native_session_id"] == "sw-1"
        assert seen_agents == [None], f"stale chat_completions resident must not reach fork_session, got {seen_agents}"

        # Positive control: a matching resident with the same api_mode is retained.
        matching_resident = SimpleNamespace(api_mode=_MODE)
        cached_box["agent"] = matching_resident
        s1 = session_row(db, sid)
        r_match = await write_mutation(
            authority, SessionRef(authority.profile_id, sid),
            {"session_id": sid, "request_id": "sw-match", "expected_revision": s1["runtime_revision"],
             "expected_generation": s1["runtime_generation"], "operation": "branch", "payload": {}},
            None, principal_id="human",
        )
        assert _read_model_config(profile_dir / "state.db", r_match["branched_session_id"])["native_session_id"] == "sw-2"
        assert seen_agents == [None, matching_resident]
    finally:
        await conn.close()
        unregister_delegated_runtime(_MODE)


@pytest.mark.asyncio
async def test_parent_with_editor_mcp_never_enters_parent_editor_mcp_scope(tmp_path, monkeypatch):
    """B2: fork_session must never enter editor_mcp_scope for the parent (cold or live)."""
    from gateway import session_local_mcp
    from gateway.session_contract import SessionRef
    from gateway.session_mutation_fork import attach_delegated_fork
    from persistence.authority.bindings import local_session_id
    from persistence.authority.runtime import LocalSnapshot, PreparedMutation, parse_mutation

    def forbid_editor_mcp(*_a, **_k):
        raise AssertionError("editor_mcp_scope must not run during fork_session")

    monkeypatch.setattr(session_local_mcp, "editor_mcp_scope", forbid_editor_mcp)
    calls = []
    async with _delegated_branch_owner(
        tmp_path, monkeypatch, lambda **kw: calls.append(kw) or {"native_session_id": "editor-parent-child"},
    ) as (authority, db, db_path, _conn, sid):
        seed_messages(db, sid, {"role": "user", "content": "q"})
        # Stamp a real editor_mcp_json definition onto the parent's frozen policy receipt.
        with sqlite3.connect(db_path) as conn:
            key = "gateway.local_policy.v1:" + sid
            raw = json.loads(conn.execute("SELECT value FROM state_meta WHERE key=?", (key,)).fetchone()[0])
            raw["policy"]["editor_mcp_json"] = json.dumps({"scope": "parent-missing-scope", "schemas": []})
            conn.execute("UPDATE state_meta SET value=? WHERE key=?", (json.dumps(raw), key))
            conn.commit()
        authority._local_editor_mcp = {}  # cold restart: parent borrowed servers are absent
        authority.sessions.pop(sid, None)
        parent_receipt = _read_receipt(db_path, sid)
        child_req = "branch:ed-parent"
        child_id = local_session_id(parent_receipt["profile_id"], parent_receipt["principal_id"], child_req)
        s = session_row(db, sid)
        snap = db.runtime.prepare_mutation(
            authority.epoch, principal_id="human", session_id=sid, request_id=child_req,
            expected_revision=s["runtime_revision"], expected_generation=s["runtime_generation"],
            command=parse_mutation("branch", {}),
        )
        prepared = {
            "snapshot": {"receipt": snap.receipt, "target": snap.target, "target_revision": snap.target_revision},
            "request_id": child_req,
            "child": child_id,
            "parent_editor_mcp_json": parent_receipt["policy"]["editor_mcp_json"],
            "editor_mcp_json": json.dumps({"scope": "child-scope", "schemas": []}),
            "toolsets": [],
            "config_secret_ref": None,
        }
        updated = await attach_delegated_fork(
            authority, SessionRef(authority.profile_id, sid), None, db, {"payload": {}}, prepared, None,
        )
        assert len(calls) == 1
        assert updated["child_model_config"] == {"native_session_id": "editor-parent-child"}
        outcome = db.runtime.mutate(
            authority.epoch, principal_id="human", session_id=sid, request_id=child_req,
            expected_revision=s["runtime_revision"], expected_generation=s["runtime_generation"],
            command=parse_mutation("branch", {}), owner=None,
            prepared=PreparedMutation(
                LocalSnapshot(**updated["snapshot"]), {k: v for k, v in updated.items() if k != "snapshot"},
            ),
        )
        child_mc = _read_model_config(db_path, outcome.result["branched_session_id"])
        assert child_mc["native_session_id"] == "editor-parent-child"


@pytest.mark.asyncio
async def test_single_native_fork_attempt_on_malformed_or_reserved_only_patch(tmp_path, monkeypatch):
    """B3: malformed, reserved-only, empty, or None responses never trigger a second fork_session call."""
    cases = [
        ("nan", {"native_session_id": "first-leaked", "bad": float("nan")}),
        ("reserved-only", {"_branched_from": "spoof", "_fork_after_row_id": 99}),
        ("empty", {}),
        ("none", None),
    ]
    for label, reply_patch in cases:
        calls = []

        def _fork(**kw):
            calls.append(kw["through_message_id"])
            return reply_patch

        case_dir = tmp_path / label
        async with _delegated_branch_owner(case_dir, monkeypatch, _fork) as (_auth, db, db_path, conn, sid):
            seed_messages(db, sid, {"role": "user", "content": "q1"})
            tip, = seed_messages(db, sid, {"role": "assistant", "content": "a1"})
            reply = await _branch_now(conn, db, sid, f"single-{label}", {"through_message_id": tip})
            assert "result" in reply, reply
            assert calls == [None], f"{label}: expected single normalized attempt, got {calls}"
            child_mc = _read_model_config(db_path, reply["result"]["branched_session_id"])
            assert "native_session_id" not in child_mc
            assert child_mc["_branched_from"] == sid


@pytest.mark.asyncio
async def test_reserved_lineage_markers_stripped_and_first_turn_readback(tmp_path, monkeypatch):
    """N3/N5 + first-turn persistence: runtime cannot inject _reset_from/_delegate_from,
    BranchBoundary is exported in __all__, and saved/dropped patches persist cleanly across first turn."""
    from persistence.authority import runtime as rt_mod
    from persistence.conversation.sessions import NewSession, SessionOrder, SessionQuery, SessionWindow

    assert "BranchBoundary" in rt_mod.__all__

    def _fork(**_kw):
        return {
            "native_session_id": "child-first-turn",
            "_reset_from": "fake-reset",
            "_delegate_from": "fake-delegate",
            "_delegated_compact_pending": {"request_id": "x"},
            "_delegated_compact_reservations": {"r": {"status": "pending"}},
        }

    async with _delegated_branch_owner(tmp_path, monkeypatch, _fork) as (_auth, db, db_path, conn, sid):
        with sqlite3.connect(db_path) as sql:
            sql.execute("UPDATE sessions SET project_id=? WHERE id=?", ("proj-1", sid))
            sql.commit()
        seed_messages(db, sid, {"role": "user", "content": "q1"})
        seed_messages(db, sid, {"role": "assistant", "content": "a1"})
        reply = await _branch_now(conn, db, sid, "n5-saved", {})
        child = reply["result"]["branched_session_id"]
        child_mc = _read_model_config(db_path, child)
        assert child_mc["native_session_id"] == "child-first-turn"
        for bad in ("_reset_from", "_delegate_from", "_delegated_compact_pending", "_delegated_compact_reservations"):
            assert bad not in child_mc
        with sqlite3.connect(db_path) as sql:
            assert sql.execute("SELECT project_id FROM sessions WHERE id=?", (child,)).fetchone()[0] == "proj-1"
        listed_ids = {
            str(entry.session.session_id)
            for entry in db.sessions.list_sessions(
                SessionQuery(order=SessionOrder.LAST_ACTIVE, min_message_count=1),
                SessionWindow(limit=20, offset=0),
                compact_rows=True,
            )
        }
        assert child in listed_ids

        # Simulate first child turn upsert + patch_model_config + readback on saved patch.
        db.sessions.create(NewSession(session_id=child, source="cli", model="test-model"))
        db.sessions.patch_model_config(child, {"first_turn_marker": True})
        assert db.sessions.get_model_config_value(child, "native_session_id") == "child-first-turn"
        assert db.sessions.get_model_config_value(child, "first_turn_marker") is True
        assert db.sessions.get_model_config_value(child, "_branched_from") == sid

        # Dropped patch (truncated cut declined) also stays clean after first child turn.
        unregister_delegated_runtime(_MODE)
        register_delegated_runtime(DelegatedRuntimeSpec(
            api_mode=_MODE, run_turn=lambda **_k: {"final_response": "unused"}, fork_session=lambda **_k: None,
        ))
        first_q, = seed_messages(db, sid, {"role": "user", "content": "q2"})
        seed_messages(db, sid, {"role": "assistant", "content": "a2"})
        r_drop = await _branch_now(conn, db, sid, "n5-dropped", {"through_message_id": first_q})
        dropped_child = r_drop["result"]["branched_session_id"]
        db.sessions.create(NewSession(session_id=dropped_child, source="cli", model="test-model"))
        db.sessions.patch_model_config(dropped_child, {"first_turn_marker": True})
        assert db.sessions.get_model_config_value(dropped_child, "native_session_id") is None
        assert db.sessions.get_model_config_value(dropped_child, "first_turn_marker") is True
        assert db.sessions.get_model_config_value(dropped_child, "_branched_from") == sid
