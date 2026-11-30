"""Unit tests for T3 delegated-loop turn runtime (plugins/t3-provider/runtime.py)."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import socket
import sqlite3
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

_PLUGIN_DIR = str(Path(__file__).resolve().parents[1])
if _PLUGIN_DIR not in sys.path:
    sys.path.insert(0, _PLUGIN_DIR)

import runtime

from config import T3ClientTokenStore, T3HostConfig, T3ProviderConfig, T3TokenRecord
from projector import EMPTY_COMPLETION_REAUTH_HINT
from rpc_client import T3AuthError, T3RpcCallError
from runtime import T3_BINDING_KEY, close_t3_session, run_t3_delegated_turn

from agent.interrupt_control import InterruptControlMixin
from agent.turn_recovery import activate_delegated_runtime_fallback


class FakeSessionStore:
    """In-memory stand-in for Hermes ``store.sessions`` model_config persistence."""

    def __init__(self) -> None:
        self.model_config: dict[str, dict[str, Any]] = {}

    def get_model_config_value(self, session_id: str, key: str) -> Any:
        return self.model_config.get(session_id, {}).get(key)

    def patch_model_config(self, session_id: str, patch: dict[str, Any]) -> None:
        row = self.model_config.setdefault(session_id, {})
        for k, v in patch.items():
            if v is None:
                row.pop(k, None)
            else:
                row[k] = v


class FakeAgent(InterruptControlMixin):
    """Minimal AIAgent stand-in supporting interrupt/steer hooks, callbacks, and model_config."""

    def __init__(
        self,
        *,
        model: str,
        cwd: Path,
        config: T3ProviderConfig,
        token_store: T3ClientTokenStore,
        client_factory: Any,
        session_id: str = "sess-1",
    ) -> None:
        self.model = model
        self.provider = "t3"
        self.api_mode = "t3_delegated"
        self.session_cwd = str(cwd)
        self.session_id = session_id
        self._t3_config = config
        self._t3_token_store = token_store
        self._t3_client_factory = client_factory
        self._sessions = FakeSessionStore()
        self._persistence = SimpleNamespace(sessions=self._sessions)
        self._session_db = None
        self.compression_checkpoint_required = False

        self.stream_deltas: list[str] = []
        self.tool_events: list[tuple[Any, ...]] = []
        self.notices: list[str] = []
        self.stream_delta_callback = self.stream_deltas.append
        self.tool_progress_callback = lambda *a, **kw: self.tool_events.append((a, kw))
        self._emit_diagnostic_status = self.notices.append

        # InterruptControlMixin attributes
        self._interrupt_requested = False
        self._interrupt_message = None
        self._tool_interrupt_reason = None
        self._hard_interrupt_requested = threading.Event()
        self._pending_redirect = None
        self._pending_redirect_lock = threading.Lock()
        self._pending_steer = None
        self._pending_steer_lock = threading.Lock()
        self._execution_thread_id = None
        self._interrupt_thread_signal_pending = False
        self._active_children_lock = threading.Lock()
        self._active_children = set()
        self._turn_user_intervened = False
        self._executing_tools = False
        self._model_request_active = threading.Event()
        self.quiet_mode = True
        self.log_prefix = ""


class ScriptedT3Client:
    """Controllable async fake for T3RpcClient recording exact call order."""

    def __init__(
        self,
        base_url: str,
        *,
        access_token: str,
        calls: list[tuple[str, Any]],
        stream_items: list[dict[str, Any]] | None = None,
        stream_fn: Any = None,
        projection_by_thread: dict[str, dict[str, Any]] | None = None,
        missing_threads: set[str] | None = None,
        peer_links: list[dict[str, Any]] | None = None,
        peer_token_record: T3TokenRecord | None = None,
        on_launch: Any = None,
        on_dispatch: Any = None,
        on_stop: Any = None,
        project_id: str = "proj-1",
        launched_thread_id: str = "thr-fresh-1",
    ) -> None:
        self.base_url = base_url
        self.access_token = access_token
        self.calls = calls
        self._stream_items = list(stream_items or [])
        self._stream_fn = stream_fn
        self._projection_by_thread = dict(projection_by_thread or {})
        self._missing_threads = set(missing_threads or set())
        self._peer_links = list(peer_links or [])
        self._peer_token_record = peer_token_record
        self._on_launch = on_launch
        self._on_dispatch = on_dispatch
        self._on_stop = on_stop
        self._project_id = project_id
        self._launched_thread_id = launched_thread_id
        self.closed = False

    async def connect(self) -> None:
        self.calls.append(("connect", self.base_url))

    async def close(self) -> None:
        self.closed = True
        self.calls.append(("close", self.base_url))

    async def ensure_project(self, workspace_root: str, **kwargs: Any) -> str:
        self.calls.append(("ensure_project", {"workspace_root": workspace_root, **kwargs}))
        return self._project_id

    async def launch_thread(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(("launch_thread", kwargs))
        if callable(self._on_launch):
            res = self._on_launch(kwargs)
            if asyncio.iscoroutine(res):
                await res
        return {"threadId": self._launched_thread_id}

    async def tag_thread(self, thread_id: str, tag: str = "hermes-managed", **kwargs: Any) -> dict[str, Any]:
        self.calls.append(("tag_thread", {"thread_id": thread_id, "tag": tag}))
        return {"ok": True}

    async def stop_thread(self, thread_id: str, *, reason: str = "hermes_interrupt", **kwargs: Any) -> dict[str, Any]:
        self.calls.append(("stop_thread", {"thread_id": thread_id, "reason": reason}))
        if callable(self._on_stop):
            res = self._on_stop(thread_id, reason)
            if asyncio.iscoroutine(res):
                await res
        return {"ok": True}

    async def dispatch_message(
        self,
        thread_id: str,
        text: str,
        *,
        target_run_id: str | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        payload = {"thread_id": thread_id, "text": text, "target_run_id": target_run_id}
        self.calls.append(("dispatch_message", payload))
        if thread_id in self._missing_threads:
            raise T3RpcCallError("orchestration.dispatchCommand", "Thread not found", error_tag="NotFound")
        if callable(self._on_dispatch):
            res: Any = self._on_dispatch(payload)
            if asyncio.iscoroutine(res):
                return dict(await res)
            return dict(res)
        return {"ok": True}

    async def get_thread_projection(self, thread_id: str, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(("get_thread_projection", thread_id))
        if thread_id in self._missing_threads:
            raise T3RpcCallError("orchestration.getThreadProjection", "Thread not found", error_tag="NotFound")
        return dict(self._projection_by_thread.get(thread_id, {}))

    async def subscribe_thread(self, thread_id: str):
        self.calls.append(("subscribe_thread", thread_id))
        if callable(self._stream_fn):
            gen: Any = self._stream_fn(thread_id)
            async for item in gen:
                yield item
            return
        for item in self._stream_items:
            await asyncio.sleep(0)
            yield item

    async def peer_links_list(self, **kwargs: Any) -> list[dict[str, Any]]:
        self.calls.append(("peer_links_list", self.base_url))
        return list(self._peer_links)

    async def peer_links_pair_client(self, environment_id: str, **kwargs: Any) -> T3TokenRecord:
        self.calls.append(("peer_links_pair_client", {"environment_id": environment_id, **kwargs}))
        assert self._peer_token_record is not None
        return self._peer_token_record


def _seed_primary_token(tmp_path: Path, host: str = "primary", url: str = "http://127.0.0.1:3773") -> T3ClientTokenStore:
    store = T3ClientTokenStore(hermes_home=tmp_path / "hermes_home")
    store.save(
        host,
        T3TokenRecord(
            access_token="tok-primary-valid",
            expires_at=time.time() + 3600,
            environment_id="env-primary",
            base_url=url,
        ),
    )
    return store


def test_fresh_thread_ordered_launch_subscribe_tag_and_binding_persistence(tmp_path: Path) -> None:
    calls: list[tuple[str, Any]] = []
    store = _seed_primary_token(tmp_path)
    cfg = T3ProviderConfig(primary_url="http://127.0.0.1:3773", local_host_alias="primary")

    items = [
        {"kind": "snapshot", "sequence": 1, "projection": {"runs": [{"id": "run-1", "status": "running"}], "turnItems": []}},
        {"kind": "synchronized"},
        {
            "kind": "event",
            "sequence": 2,
            "event": {
                "type": "turn-item.updated",
                "payload": {"type": "command_execution", "itemId": "cmd-1", "command": "pytest -q", "status": "running"},
            },
        },
        {
            "kind": "event",
            "sequence": 3,
            "event": {
                "type": "turn-item.completed",
                "payload": {"type": "command_execution", "itemId": "cmd-1", "command": "pytest -q", "exitCode": 0, "output": "ok", "status": "completed"},
            },
        },
        {
            "kind": "event",
            "sequence": 4,
            "event": {"type": "turn-item.updated", "payload": {"type": "assistant_message", "itemId": "msg-1", "text": "All "}},
        },
        {
            "kind": "event",
            "sequence": 5,
            "event": {"type": "turn-item.updated", "payload": {"type": "assistant_message", "itemId": "msg-1", "text": "All tests pass."}},
        },
        {"kind": "event", "sequence": 6, "event": {"type": "run.updated", "payload": {"runId": "run-1", "status": "completed"}}},
    ]

    def factory(base_url: str, *, access_token: str, **kw: Any) -> ScriptedT3Client:
        return ScriptedT3Client(
            base_url,
            access_token=access_token,
            calls=calls,
            stream_items=items,
            projection_by_thread={
                "thr-fresh-1": {
                    "runs": [{"id": "run-1", "status": "completed"}],
                    "messages": [{"role": "assistant", "itemId": "msg-1", "runId": "run-1", "text": "All tests pass."}],
                }
            },
        )

    agent = FakeAgent(model="t3/omp/gpt-5.4", cwd=tmp_path, config=cfg, token_store=store, client_factory=factory)
    messages = [{"role": "user", "content": "Run tests"}]

    res = run_t3_delegated_turn(
        agent,
        user_message="Run tests",
        original_user_message="Run tests",
        messages=messages,
        effective_task_id="task-1",
    )

    assert res["completed"] is True
    assert res["interrupted"] is False
    assert res["error"] is None
    assert res["exit_reason"] == "completed"
    assert res["final_response"] == "All tests pass."
    assert res["api_calls"] == 1
    assert agent.stream_deltas == ["All ", "tests pass."]
    assert len(agent.tool_events) == 2
    assert messages[-1] == {"role": "assistant", "content": "All tests pass."}

    # Strict wire order: launch_thread -> subscribe_thread -> tag_thread.
    method_names = [name for name, _ in calls]
    idx_launch = method_names.index("launch_thread")
    idx_sub = method_names.index("subscribe_thread")
    idx_tag = method_names.index("tag_thread")
    assert idx_launch < idx_sub < idx_tag

    launch_payload = calls[idx_launch][1]
    assert launch_payload["text"] == "Run tests"
    assert "prior_hermes_session_history" not in launch_payload["text"]
    assert launch_payload["runtime_mode"] == "full-access"
    assert launch_payload["interaction_mode"] == "default"
    assert launch_payload["workspace_strategy"] == {"type": "root"}
    assert launch_payload["instance_id"] == "omp-hermes"
    assert launch_payload["model"] == "gpt-5.4"
    assert calls[idx_tag][1] == {"thread_id": "thr-fresh-1", "tag": "hermes-managed"}

    binding = agent._sessions.get_model_config_value("sess-1", T3_BINDING_KEY)
    assert binding["thread_id"] == "thr-fresh-1"
    assert binding["host"] == "primary"
    assert binding["environment_id"] == "env-primary"
    assert binding["project_id"] == "proj-1"
    assert binding["instance_id"] == "omp-hermes"
    assert binding["model"] == "gpt-5.4"
    assert binding["last_sequence"] == 6


def test_resume_existing_binding_dedupes_sequence_and_ignores_prior_runs(tmp_path: Path) -> None:
    calls: list[tuple[str, Any]] = []
    store = _seed_primary_token(tmp_path)
    cfg = T3ProviderConfig(primary_url="http://127.0.0.1:3773", local_host_alias="primary")

    items = [
        # Snapshot still contains completed run-1 from turn 1 — must be ignored.
        {"kind": "snapshot", "sequence": 6, "projection": {"runs": [{"id": "run-1", "status": "completed"}], "turnItems": []}},
        # Duplicate sequence <= 6 must be dropped.
        {"kind": "event", "sequence": 6, "event": {"type": "turn-item.updated", "payload": {"type": "assistant_message", "itemId": "old", "text": "STALE"}}},
        {"kind": "event", "sequence": 7, "event": {"type": "run.updated", "payload": {"runId": "run-2", "status": "running"}}},
        {"kind": "event", "sequence": 8, "event": {"type": "turn-item.updated", "payload": {"type": "assistant_message", "itemId": "msg-2", "text": "Continued!"}}},
        {"kind": "event", "sequence": 9, "event": {"type": "run.updated", "payload": {"runId": "run-2", "status": "completed"}}},
    ]

    def factory(base_url: str, *, access_token: str, **kw: Any) -> ScriptedT3Client:
        return ScriptedT3Client(
            base_url,
            access_token=access_token,
            calls=calls,
            stream_items=items,
            projection_by_thread={
                "thr-existing": {
                    "runs": [{"id": "run-1", "status": "completed"}, {"id": "run-2", "status": "completed"}],
                    "messages": [{"role": "assistant", "itemId": "msg-2", "runId": "run-2", "text": "Continued!"}],
                }
            },
        )

    agent = FakeAgent(model="t3/omp/gpt-5.4", cwd=tmp_path, config=cfg, token_store=store, client_factory=factory)
    agent._sessions.patch_model_config(
        "sess-1",
        {
            T3_BINDING_KEY: {
                "host": "primary",
                "environment_id": "env-primary",
                "project_id": "proj-1",
                "thread_id": "thr-existing",
                "instance_id": "omp-hermes",
                "model": "gpt-5.4",
                "cwd": str(tmp_path.resolve()),
                "last_sequence": 6,
            }
        },
    )
    messages = [{"role": "user", "content": "Next step"}]

    res = run_t3_delegated_turn(
        agent,
        user_message="Next step",
        original_user_message="Next step",
        messages=messages,
        effective_task_id="task-2",
    )

    assert res["completed"] is True
    assert res["final_response"] == "Continued!"
    assert agent.stream_deltas == ["Continued!"]
    method_names = [name for name, _ in calls]
    assert "launch_thread" not in method_names
    assert method_names.index("subscribe_thread") < method_names.index("dispatch_message")
    dispatch_call = next(payload for name, payload in calls if name == "dispatch_message")
    assert dispatch_call == {"thread_id": "thr-existing", "text": "Next step", "target_run_id": None}

    updated = agent._sessions.get_model_config_value("sess-1", T3_BINDING_KEY)
    assert updated["thread_id"] == "thr-existing"
    assert updated["last_sequence"] == 9


def test_fail_closed_resume_when_bound_thread_missing_or_cwd_changed(tmp_path: Path) -> None:
    for reason in ("missing_thread", "cwd_changed", "host_changed"):
        calls: list[tuple[str, Any]] = []
        store = _seed_primary_token(tmp_path / reason)
        cfg = T3ProviderConfig(primary_url="http://127.0.0.1:3773", local_host_alias="primary")
        items = [
            {"kind": "event", "sequence": 1, "event": {"type": "run.updated", "payload": {"runId": "run-new", "status": "running"}}},
            {"kind": "event", "sequence": 2, "event": {"type": "turn-item.updated", "payload": {"type": "assistant_message", "itemId": "m1", "text": "Fresh reply"}}},
            {"kind": "event", "sequence": 3, "event": {"type": "run.updated", "payload": {"runId": "run-new", "status": "completed"}}},
        ]

        def factory(base_url: str, *, access_token: str, _calls=calls, _items=items, _reason=reason, **kw: Any) -> ScriptedT3Client:
            return ScriptedT3Client(
                base_url,
                access_token=access_token,
                calls=_calls,
                stream_items=_items,
                missing_threads={"thr-gone"} if _reason == "missing_thread" else set(),
                launched_thread_id=f"thr-new-{_reason}",
            )

        work_dir = tmp_path / reason / "work"
        work_dir.mkdir(parents=True)
        agent = FakeAgent(
            model="t3/omp/gpt-5.4",
            cwd=work_dir,
            config=cfg,
            token_store=store,
            client_factory=factory,
            session_id=f"sess-{reason}",
        )
        agent._sessions.patch_model_config(
            f"sess-{reason}",
            {
                T3_BINDING_KEY: {
                    "host": "peer-old" if reason == "host_changed" else "primary",
                    "environment_id": "env-primary",
                    "project_id": "proj-1",
                    "thread_id": "thr-gone",
                    "instance_id": "omp-hermes",
                    "model": "gpt-5.4",
                    "cwd": str((tmp_path / "other-dir").resolve()) if reason == "cwd_changed" else str(work_dir.resolve()),
                    "last_sequence": 10,
                }
            },
        )

        res = run_t3_delegated_turn(
            agent,
            user_message="Hello",
            original_user_message="Hello",
            messages=[{"role": "user", "content": "Hello"}],
            effective_task_id=f"task-{reason}",
        )
        assert res["completed"] is True, reason
        assert res["final_response"] == "Fresh reply", reason
        assert len(agent.notices) == 1, reason
        assert any(name == "launch_thread" for name, _ in calls), reason
        new_binding = agent._sessions.get_model_config_value(f"sess-{reason}", T3_BINDING_KEY)
        assert new_binding["thread_id"] == f"thr-new-{reason}"


def test_pre_run_interrupt_buffering_dispatches_thread_stop(tmp_path: Path) -> None:
    calls: list[tuple[str, Any]] = []
    store = _seed_primary_token(tmp_path)
    cfg = T3ProviderConfig(primary_url="http://127.0.0.1:3773", local_host_alias="primary")
    stop_seen = threading.Event()

    async def _stream_until_stopped(thread_id: str):
        yield {"kind": "snapshot", "sequence": 1, "projection": {"runs": [], "turnItems": []}}
        for _ in range(50):
            if stop_seen.is_set():
                yield {"kind": "event", "sequence": 2, "event": {"type": "run.updated", "payload": {"runId": "run-1", "status": "interrupted"}}}
                return
            await asyncio.sleep(0.01)

    agent_holder: list[FakeAgent] = []

    async def _on_launch(_kwargs: dict[str, Any]) -> None:
        # Interrupt arrives BEFORE launchThread finishes (pre-thread_id / pre-active_run_id)!
        agent_holder[0].interrupt()

    def factory(base_url: str, *, access_token: str, **kw: Any) -> ScriptedT3Client:
        return ScriptedT3Client(
            base_url,
            access_token=access_token,
            calls=calls,
            stream_fn=_stream_until_stopped,
            on_launch=_on_launch,
            on_stop=lambda _tid, _r: stop_seen.set(),
        )

    agent = FakeAgent(model="t3/omp/gpt-5.4", cwd=tmp_path, config=cfg, token_store=store, client_factory=factory)
    agent_holder.append(agent)

    res = run_t3_delegated_turn(
        agent,
        user_message="Long build",
        original_user_message="Long build",
        messages=[{"role": "user", "content": "Long build"}],
        effective_task_id="task-int",
    )

    assert res["interrupted"] is True
    assert res["completed"] is False
    assert res["exit_reason"] == "interrupted"
    assert stop_seen.is_set()
    assert any(name == "stop_thread" and payload["thread_id"] == "thr-fresh-1" for name, payload in calls)
    # Interrupt hooks must be disposed in finally.
    assert getattr(agent, "_delegated_interrupt_hooks", None) is None
    assert agent._interrupt_requested is False


def test_mid_turn_steer_active_fallback_to_start_immediately_and_drop_on_interrupt(tmp_path: Path) -> None:
    calls: list[tuple[str, Any]] = []
    store = _seed_primary_token(tmp_path)
    cfg = T3ProviderConfig(primary_url="http://127.0.0.1:3773", local_host_alias="primary")
    steer_fallback_done = threading.Event()

    def _on_dispatch(payload: dict[str, Any]) -> dict[str, Any]:
        if payload["target_run_id"] == "run-1":
            raise T3RpcCallError("orchestration.dispatchCommand", "targetRunId already settled", error_tag="Conflict")
        steer_fallback_done.set()
        return {"ok": True}

    agent_holder: list[FakeAgent] = []

    async def _stream_with_steer(thread_id: str):
        yield {"kind": "event", "sequence": 1, "event": {"type": "run.updated", "payload": {"runId": "run-1", "status": "running"}}}
        # Allow consumer loop to process run-1 before firing mid-turn steer.
        await asyncio.sleep(0.02)
        # Trigger mid-turn steer while run-1 is active (server rejects as settled -> fallback start_immediately).
        assert agent_holder[0].redirect("Switch to pytest -k smoke") is True
        for _ in range(50):
            if steer_fallback_done.is_set():
                break
            await asyncio.sleep(0.01)
        yield {"kind": "event", "sequence": 2, "event": {"type": "turn-item.updated", "payload": {"type": "assistant_message", "itemId": "m1", "text": "Steered ok"}}}
        yield {"kind": "event", "sequence": 3, "event": {"type": "run.updated", "payload": {"runId": "run-1", "status": "completed"}}}

    def factory(base_url: str, *, access_token: str, **kw: Any) -> ScriptedT3Client:
        return ScriptedT3Client(
            base_url,
            access_token=access_token,
            calls=calls,
            stream_fn=_stream_with_steer,
            on_dispatch=_on_dispatch,
        )

    agent = FakeAgent(model="t3/omp/gpt-5.4", cwd=tmp_path, config=cfg, token_store=store, client_factory=factory)
    agent_holder.append(agent)

    res = run_t3_delegated_turn(
        agent,
        user_message="Start work",
        original_user_message="Start work",
        messages=[{"role": "user", "content": "Start work"}],
        effective_task_id="task-steer",
    )

    assert res["completed"] is True
    assert res["final_response"] == "Steered ok"
    dispatches = [payload for name, payload in calls if name == "dispatch_message"]
    assert dispatches == [
        {"thread_id": "thr-fresh-1", "text": "Switch to pytest -k smoke", "target_run_id": "run-1"},
        {"thread_id": "thr-fresh-1", "text": "Switch to pytest -k smoke", "target_run_id": None},
    ]

    # Second check: steer MUST be dropped once an interrupt is requested.
    calls2: list[tuple[str, Any]] = []
    stop_ev = threading.Event()

    async def _stream_drop_steer(thread_id: str):
        yield {"kind": "event", "sequence": 1, "event": {"type": "run.updated", "payload": {"runId": "run-2", "status": "running"}}}
        agent2.interrupt()
        assert agent2.redirect("Should be dropped") is False
        for _ in range(50):
            if stop_ev.is_set():
                yield {"kind": "event", "sequence": 2, "event": {"type": "run.updated", "payload": {"runId": "run-2", "status": "interrupted"}}}
                return
            await asyncio.sleep(0.01)

    agent2 = FakeAgent(
        model="t3/omp/gpt-5.4",
        cwd=tmp_path,
        config=cfg,
        token_store=store,
        client_factory=lambda u, *, access_token, **kw: ScriptedT3Client(
            u, access_token=access_token, calls=calls2, stream_fn=_stream_drop_steer, on_stop=lambda *_: stop_ev.set()
        ),
        session_id="sess-drop-steer",
    )
    res2 = run_t3_delegated_turn(
        agent2,
        user_message="Start work",
        original_user_message="Start work",
        messages=[{"role": "user", "content": "Start work"}],
        effective_task_id="task-drop",
    )
    assert res2["interrupted"] is True
    assert [p for n, p in calls2 if n == "dispatch_message"] == []


def test_silent_empty_completion_surfaces_reauth_hint(tmp_path: Path) -> None:
    calls: list[tuple[str, Any]] = []
    store = _seed_primary_token(tmp_path)
    cfg = T3ProviderConfig(primary_url="http://127.0.0.1:3773", local_host_alias="primary")
    items = [
        {"kind": "event", "sequence": 1, "event": {"type": "run.updated", "payload": {"runId": "run-1", "status": "completed"}}},
    ]
    agent = FakeAgent(
        model="t3/antigravity/gemini-4-neon",
        cwd=tmp_path,
        config=cfg,
        token_store=store,
        client_factory=lambda u, *, access_token, **kw: ScriptedT3Client(u, access_token=access_token, calls=calls, stream_items=items),
    )
    res = run_t3_delegated_turn(
        agent,
        user_message="Hello",
        original_user_message="Hello",
        messages=[{"role": "user", "content": "Hello"}],
        effective_task_id="task-empty",
    )
    assert res["completed"] is False
    assert res["exit_reason"] == "empty_completion"
    assert res["error"] == EMPTY_COMPLETION_REAUTH_HINT


def test_auth_error_actionable_message_and_fallback_integration(tmp_path: Path) -> None:
    store = T3ClientTokenStore(hermes_home=tmp_path / "empty_home")
    cfg = T3ProviderConfig(primary_url="http://127.0.0.1:3773", local_host_alias="primary")
    agent = FakeAgent(
        model="t3/omp/gpt-5.4",
        cwd=tmp_path,
        config=cfg,
        token_store=store,
        client_factory=lambda *a, **kw: None,
    )
    res = run_t3_delegated_turn(
        agent,
        user_message="Hello",
        original_user_message="Hello",
        messages=[{"role": "user", "content": "Hello"}],
        effective_task_id="task-auth",
    )
    assert res["completed"] is False
    assert res["exit_reason"] == "auth_error"
    assert "hermes t3 pair" in (res["error"] or "")
    assert "hermes t3 pair" in res["final_response"]

    # Verify activate_delegated_runtime_fallback triggers cleanly on rate-limit error result.
    fallback_called: list[Any] = []
    fb_agent = SimpleNamespace(
        provider="t3",
        model="t3/omp/gpt-5.4",
        api_mode="t3_delegated",
        log_prefix="",
        _has_pending_fallback=lambda: True,
        _buffer_diagnostic_status=lambda _m: None,
        _try_activate_fallback=lambda *, reason=None: (fallback_called.append(reason) or True),
    )
    rate_limited_result = {
        "completed": False,
        "interrupted": False,
        "error": "HTTP 429 rate limit exceeded on upstream provider",
    }
    assert activate_delegated_runtime_fallback(fb_agent, rate_limited_result) is True
    assert len(fallback_called) == 1


def test_remote_peer_route_uses_peer_links_and_direct_peer_client(tmp_path: Path) -> None:
    calls: list[tuple[str, Any]] = []
    store = _seed_primary_token(tmp_path)
    cfg = T3ProviderConfig(primary_url="http://127.0.0.1:3773", local_host_alias="primary")
    peer_record = T3TokenRecord(
        access_token="tok-peer-a",
        expires_at=time.time() + 3600,
        environment_id="env-peer-a",
        base_url="https://t3-peer.example.internal",
    )
    peer_items = [
        {"kind": "event", "sequence": 1, "event": {"type": "run.updated", "payload": {"runId": "pr-1", "status": "running"}}},
        {"kind": "event", "sequence": 2, "event": {"type": "turn-item.updated", "payload": {"type": "assistant_message", "itemId": "pm-1", "text": "Remote done"}}},
        {"kind": "event", "sequence": 3, "event": {"type": "run.updated", "payload": {"runId": "pr-1", "status": "completed"}}},
    ]

    def factory(base_url: str, *, access_token: str, **kw: Any) -> ScriptedT3Client:
        if base_url == "http://127.0.0.1:3773":
            return ScriptedT3Client(
                base_url,
                access_token=access_token,
                calls=calls,
                peer_links=[
                    {
                        "environmentId": "env-peer-a",
                        "label": "peer-a",
                        "status": "connected",
                        "urls": ["https://t3-peer.example.internal"],
                    }
                ],
                peer_token_record=peer_record,
            )
        return ScriptedT3Client(
            base_url,
            access_token=access_token,
            calls=calls,
            stream_items=peer_items,
            launched_thread_id="thr-peer-1",
            project_id="proj-peer-1",
        )

    agent = FakeAgent(
        model="t3/peer-a/codex/gpt-5.4",
        cwd=tmp_path,
        config=cfg,
        token_store=store,
        client_factory=factory,
    )
    res = run_t3_delegated_turn(
        agent,
        user_message="Run remotely",
        original_user_message="Run remotely",
        messages=[{"role": "user", "content": "Run remotely"}],
        effective_task_id="task-peer",
    )
    assert res["completed"] is True
    assert res["final_response"] == "Remote done"
    assert ("connect", "https://t3-peer.example.internal") in calls
    binding = agent._sessions.get_model_config_value("sess-1", T3_BINDING_KEY)
    assert binding["host"] == "peer-a"
    assert binding["environment_id"] == "env-peer-a"
    assert binding["thread_id"] == "thr-peer-1"
    assert binding["instance_id"] == "codex-hermes"


@pytest.mark.asyncio
async def test_sync_to_async_bridge_works_inside_running_event_loop(tmp_path: Path) -> None:
    calls: list[tuple[str, Any]] = []
    store = _seed_primary_token(tmp_path)
    cfg = T3ProviderConfig(primary_url="http://127.0.0.1:3773", local_host_alias="primary")
    items = [
        {"kind": "event", "sequence": 1, "event": {"type": "turn-item.updated", "payload": {"type": "assistant_message", "itemId": "m1", "text": "Loop ok"}}},
        {"kind": "event", "sequence": 2, "event": {"type": "run.updated", "payload": {"runId": "r1", "status": "completed"}}},
    ]
    agent = FakeAgent(
        model="t3/omp/gpt-5.4",
        cwd=tmp_path,
        config=cfg,
        token_store=store,
        client_factory=lambda u, *, access_token, **kw: ScriptedT3Client(u, access_token=access_token, calls=calls, stream_items=items),
    )
    # Calling synchronous run_t3_delegated_turn while an event loop is already running.
    res = run_t3_delegated_turn(
        agent,
        user_message="Ping",
        original_user_message="Ping",
        messages=[{"role": "user", "content": "Ping"}],
        effective_task_id="task-loop",
    )
    assert res["completed"] is True
    assert res["final_response"] == "Loop ok"


def test_close_t3_session_is_fast_idempotent_noop_and_closes_active_client() -> None:
    bare = SimpleNamespace()
    close_t3_session(bare)
    close_t3_session(bare)

    closed_flag: list[bool] = []

    class _DummyClient:
        async def close(self) -> None:
            closed_flag.append(True)

    active = SimpleNamespace(_t3_client=_DummyClient(), _t3_active_control=None)
    close_t3_session(active)
    assert closed_flag == [True]
    assert active._t3_client is None
    # Second call is an idempotent no-op.
    close_t3_session(active)
    assert closed_flag == [True]


def test_turn_timeout_stops_thread_persists_binding_and_propagates_timeout(tmp_path: Path) -> None:
    calls: list[tuple[str, Any]] = []
    store = _seed_primary_token(tmp_path)
    cfg = T3ProviderConfig(
        primary_url="http://127.0.0.1:3773",
        local_host_alias="primary",
        turn_timeout_s=0.05,
    )

    async def _hanging_stream(_thread_id: str):
        yield {"kind": "event", "sequence": 4, "event": {"type": "run.updated", "payload": {"runId": "run-hang", "status": "running"}}}
        await asyncio.sleep(5.0)

    async def _failing_stop(_thread_id: str, _reason: str) -> None:
        raise RuntimeError("stop RPC failed")

    agent = FakeAgent(
        model="t3/omp/gpt-5.4",
        cwd=tmp_path,
        config=cfg,
        token_store=store,
        client_factory=lambda u, *, access_token, **kw: ScriptedT3Client(
            u,
            access_token=access_token,
            calls=calls,
            stream_fn=_hanging_stream,
            on_stop=_failing_stop,
            launched_thread_id="thr-timeout-1",
        ),
        session_id="sess-timeout",
    )
    res = run_t3_delegated_turn(
        agent,
        user_message="Hang forever",
        original_user_message="Hang forever",
        messages=[{"role": "user", "content": "Hang forever"}],
        effective_task_id="task-timeout",
    )
    assert res["completed"] is False
    assert res["exit_reason"] == "rpc_error"
    assert "timed out" in (res["error"] or "").lower()
    # Best-effort stop_thread was invoked even though it raised; original timeout still propagated.
    stop_calls = [payload for name, payload in calls if name == "stop_thread"]
    assert stop_calls == [{"thread_id": "thr-timeout-1", "reason": "hermes_turn_timeout"}]
    # Binding was persisted so a follow-up turn can resume or ignore the unfinished run.
    binding = agent._sessions.get_model_config_value("sess-timeout", T3_BINDING_KEY)
    assert binding is not None
    assert binding["thread_id"] == "thr-timeout-1"
    assert binding["last_sequence"] == 4


def test_turn_without_a_wall_clock_timeout_completes_a_stalled_stream(tmp_path: Path) -> None:
    """No default deadline: a stream that stays quiet for as long as the work takes still finishes."""
    calls: list[tuple[str, Any]] = []
    store = _seed_primary_token(tmp_path)
    cfg = T3ProviderConfig(primary_url="http://127.0.0.1:3773", local_host_alias="primary")
    assert cfg.turn_timeout_s is None
    started = threading.Event()
    release = threading.Event()

    async def _stalled_stream(_thread_id: str):
        yield {"kind": "event", "sequence": 1, "event": {"type": "run.updated", "payload": {"runId": "run-slow", "status": "running"}}}
        started.set()
        # Hold the turn open until the test releases it: no deadline may fire in the meantime.
        await asyncio.get_running_loop().run_in_executor(None, release.wait)
        yield {"kind": "event", "sequence": 2, "event": {"type": "turn-item.updated", "payload": {"type": "assistant_message", "itemId": "m1", "text": "Built it"}}}
        yield {"kind": "event", "sequence": 3, "event": {"type": "run.updated", "payload": {"runId": "run-slow", "status": "completed"}}}

    agent = FakeAgent(
        model="t3/omp/gpt-5.4",
        cwd=tmp_path,
        config=cfg,
        token_store=store,
        client_factory=lambda u, *, access_token, **kw: ScriptedT3Client(
            u,
            access_token=access_token,
            calls=calls,
            stream_fn=_stalled_stream,
            launched_thread_id="thr-slow-1",
        ),
        session_id="sess-slow",
    )
    timer = threading.Timer(0.2, release.set)
    timer.start()
    try:
        res = run_t3_delegated_turn(
            agent,
            user_message="Long build",
            original_user_message="Long build",
            messages=[{"role": "user", "content": "Long build"}],
            effective_task_id="task-slow",
        )
    finally:
        release.set()
        timer.cancel()
    assert started.is_set()
    assert res["completed"] is True
    assert res["final_response"] == "Built it"
    # Nothing bounded the turn: no timeout stop was sent and no timeout error surfaced.
    assert [payload for name, payload in calls if name == "stop_thread"] == []
    assert res["error"] is None
    binding = agent._sessions.get_model_config_value("sess-slow", T3_BINDING_KEY)
    assert binding["thread_id"] == "thr-slow-1"


def test_explicit_turn_timeout_from_config_still_stops_a_stalled_turn(tmp_path: Path) -> None:
    """A configured positive bound keeps the old hard deadline, stop call and timeout error."""
    calls: list[tuple[str, Any]] = []
    store = _seed_primary_token(tmp_path)
    cfg = T3ProviderConfig.from_dict({"primary_url": "http://127.0.0.1:3773", "local_host_alias": "primary", "turn_timeout_s": 0.05})
    assert cfg.turn_timeout_s == 0.05

    async def _hanging_stream(_thread_id: str):
        yield {"kind": "event", "sequence": 1, "event": {"type": "run.updated", "payload": {"runId": "run-bound", "status": "running"}}}
        await asyncio.Event().wait()

    agent = FakeAgent(
        model="t3/omp/gpt-5.4",
        cwd=tmp_path,
        config=cfg,
        token_store=store,
        client_factory=lambda u, *, access_token, **kw: ScriptedT3Client(
            u,
            access_token=access_token,
            calls=calls,
            stream_fn=_hanging_stream,
            launched_thread_id="thr-bound-1",
        ),
        session_id="sess-bound",
    )
    res = run_t3_delegated_turn(
        agent,
        user_message="Hang",
        original_user_message="Hang",
        messages=[{"role": "user", "content": "Hang"}],
        effective_task_id="task-bound",
    )
    assert res["completed"] is False
    assert "timed out" in (res["error"] or "").lower()
    assert [payload for name, payload in calls if name == "stop_thread"] == [
        {"thread_id": "thr-bound-1", "reason": "hermes_turn_timeout"}
    ]


def test_interrupt_grace_still_bounds_a_turn_without_a_turn_timeout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """With no wall-clock bound, an interrupt still ends the turn once the grace window closes."""
    import runtime as t3_runtime

    monkeypatch.setattr(t3_runtime, "_INTERRUPT_GRACE_TIMEOUT_S", 0.05)
    calls: list[tuple[str, Any]] = []
    store = _seed_primary_token(tmp_path)
    cfg = T3ProviderConfig(primary_url="http://127.0.0.1:3773", local_host_alias="primary")
    agent_holder: list[FakeAgent] = []

    async def _stream_ignoring_interrupt(_thread_id: str):
        yield {"kind": "event", "sequence": 1, "event": {"type": "run.updated", "payload": {"runId": "run-grace", "status": "running"}}}
        agent_holder[0].interrupt()
        await asyncio.Event().wait()

    agent = FakeAgent(
        model="t3/omp/gpt-5.4",
        cwd=tmp_path,
        config=cfg,
        token_store=store,
        client_factory=lambda u, *, access_token, **kw: ScriptedT3Client(
            u,
            access_token=access_token,
            calls=calls,
            stream_fn=_stream_ignoring_interrupt,
            launched_thread_id="thr-grace-1",
        ),
        session_id="sess-grace",
    )
    agent_holder.append(agent)
    res = run_t3_delegated_turn(
        agent,
        user_message="Interrupt me",
        original_user_message="Interrupt me",
        messages=[{"role": "user", "content": "Interrupt me"}],
        effective_task_id="task-grace",
    )
    assert res["interrupted"] is True
    assert res["completed"] is False
    assert res["exit_reason"] == "interrupted"
    # The grace window ended the turn; the wall-clock timeout path never ran.
    assert [payload for name, payload in calls if name == "stop_thread"] == [
        {"thread_id": "thr-grace-1", "reason": "hermes_interrupt"}
    ]


def test_stream_error_stops_thread_persists_binding_and_propagates_error(tmp_path: Path) -> None:
    from rpc_client import T3ConnectionError

    calls: list[tuple[str, Any]] = []
    store = _seed_primary_token(tmp_path)
    cfg = T3ProviderConfig(primary_url="http://127.0.0.1:3773", local_host_alias="primary")

    async def _broken_stream(_thread_id: str):
        yield {"kind": "event", "sequence": 3, "event": {"type": "run.updated", "payload": {"runId": "run-err", "status": "running"}}}
        raise T3ConnectionError("WebSocket dropped unexpectedly")

    async def _failing_stop(_thread_id: str, _reason: str) -> None:
        raise T3ConnectionError("cannot reach peer to stop")

    agent = FakeAgent(
        model="t3/omp/gpt-5.4",
        cwd=tmp_path,
        config=cfg,
        token_store=store,
        client_factory=lambda u, *, access_token, **kw: ScriptedT3Client(
            u,
            access_token=access_token,
            calls=calls,
            stream_fn=_broken_stream,
            on_stop=_failing_stop,
            launched_thread_id="thr-stream-err-1",
        ),
        session_id="sess-stream-err",
    )
    res = run_t3_delegated_turn(
        agent,
        user_message="Break stream",
        original_user_message="Break stream",
        messages=[{"role": "user", "content": "Break stream"}],
        effective_task_id="task-stream-err",
    )
    assert res["completed"] is False
    assert res["exit_reason"] == "rpc_error"
    assert "WebSocket dropped unexpectedly" in (res["error"] or "")
    stop_calls = [payload for name, payload in calls if name == "stop_thread"]
    assert stop_calls == [{"thread_id": "thr-stream-err-1", "reason": "hermes_stream_error"}]
    binding = agent._sessions.get_model_config_value("sess-stream-err", T3_BINDING_KEY)
    assert binding is not None
    assert binding["thread_id"] == "thr-stream-err-1"
    assert binding["last_sequence"] == 3


def test_close_t3_session_while_active_on_background_loop_avoids_cross_loop_close(tmp_path: Path) -> None:
    calls: list[tuple[str, Any]] = []
    store = _seed_primary_token(tmp_path)
    cfg = T3ProviderConfig(primary_url="http://127.0.0.1:3773", local_host_alias="primary")

    stream_started = threading.Event()
    stop_received = threading.Event()
    loop_observations: dict[str, Any] = {"close_count": 0, "cross_loop_errors": []}

    class _LoopCheckingClient(ScriptedT3Client):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            self.owner_loop: asyncio.AbstractEventLoop | None = None

        async def connect(self) -> None:
            self.owner_loop = asyncio.get_running_loop()
            loop_observations["connect_loop"] = self.owner_loop
            await super().connect()

        async def stop_thread(self, thread_id: str, *, reason: str = "hermes_interrupt", **kwargs: Any) -> dict[str, Any]:
            cur = asyncio.get_running_loop()
            loop_observations["stop_loop"] = cur
            if cur is not self.owner_loop:
                loop_observations["cross_loop_errors"].append("stop_thread on wrong loop")
            stop_received.set()
            return await super().stop_thread(thread_id, reason=reason, **kwargs)

        async def close(self) -> None:
            cur = asyncio.get_running_loop()
            loop_observations["close_count"] += 1
            loop_observations["close_loop"] = cur
            if cur is not self.owner_loop:
                loop_observations["cross_loop_errors"].append("close on wrong loop")
                raise RuntimeError("cross-loop close")
            await super().close()

    async def _wait_for_close_stop(_thread_id: str):
        yield {"kind": "event", "sequence": 1, "event": {"type": "run.updated", "payload": {"runId": "r-bg", "status": "running"}}}
        stream_started.set()
        for _ in range(200):
            if stop_received.is_set():
                yield {"kind": "event", "sequence": 2, "event": {"type": "run.updated", "payload": {"runId": "r-bg", "status": "interrupted"}}}
                return
            await asyncio.sleep(0.01)

    agent = FakeAgent(
        model="t3/omp/gpt-5.4",
        cwd=tmp_path,
        config=cfg,
        token_store=store,
        client_factory=lambda u, *, access_token, **kw: _LoopCheckingClient(
            u,
            access_token=access_token,
            calls=calls,
            stream_fn=_wait_for_close_stop,
            launched_thread_id="thr-bg-close",
        ),
        session_id="sess-bg-close",
    )

    result_holder: dict[str, Any] = {}

    def _worker() -> None:
        result_holder["res"] = run_t3_delegated_turn(
            agent,
            user_message="Background turn",
            original_user_message="Background turn",
            messages=[{"role": "user", "content": "Background turn"}],
            effective_task_id="task-bg-close",
        )

    t = threading.Thread(target=_worker, daemon=True)
    t.start()
    assert stream_started.wait(timeout=5.0), "turn did not start streaming"

    # Invoke close_t3_session from a different thread while the background loop is live.
    close_t3_session(agent)
    t.join(timeout=5.0)
    assert not t.is_alive()

    assert loop_observations["cross_loop_errors"] == []
    assert loop_observations["stop_loop"] is loop_observations["connect_loop"]
    assert loop_observations["close_loop"] is loop_observations["connect_loop"]
    assert loop_observations["close_count"] == 1
    assert result_holder["res"]["interrupted"] is True
    assert getattr(agent, "_t3_active_control", None) is None
    assert getattr(agent, "_t3_client", None) is None


@pytest.mark.parametrize(
    ("err_msg", "err_tag"),
    [
        ("steer_active not supported", "BadRequest"),
        ("Conflict", "Conflict"),
        ("Invalid state for thread", "InvalidState"),
        ("stale revision", "Stale"),
    ],
)
def test_non_settled_steer_rejection_does_not_dispatch_fallback_start_immediately(
    tmp_path: Path,
    err_msg: str,
    err_tag: str,
) -> None:
    calls: list[tuple[str, Any]] = []
    store = _seed_primary_token(tmp_path)
    cfg = T3ProviderConfig(primary_url="http://127.0.0.1:3773", local_host_alias="primary")
    steer_attempted = threading.Event()

    def _on_dispatch(payload: dict[str, Any]) -> dict[str, Any]:
        if payload["target_run_id"] == "run-1":
            steer_attempted.set()
            raise T3RpcCallError("orchestration.dispatchCommand", err_msg, error_tag=err_tag)
        return {"ok": True}

    agent_holder: list[FakeAgent] = []

    async def _stream(_thread_id: str):
        yield {"kind": "event", "sequence": 1, "event": {"type": "run.updated", "payload": {"runId": "run-1", "status": "running"}}}
        await asyncio.sleep(0.02)
        assert agent_holder[0].redirect("Adjust approach") is True
        for _ in range(50):
            if steer_attempted.is_set():
                break
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.02)
        yield {"kind": "event", "sequence": 2, "event": {"type": "turn-item.updated", "payload": {"type": "assistant_message", "itemId": "m1", "text": "Kept going"}}}
        yield {"kind": "event", "sequence": 3, "event": {"type": "run.updated", "payload": {"runId": "run-1", "status": "completed"}}}

    agent = FakeAgent(
        model="t3/omp/gpt-5.4",
        cwd=tmp_path,
        config=cfg,
        token_store=store,
        client_factory=lambda u, *, access_token, **kw: ScriptedT3Client(
            u,
            access_token=access_token,
            calls=calls,
            stream_fn=_stream,
            on_dispatch=_on_dispatch,
        ),
        session_id=f"sess-non-settled-{err_tag}",
    )
    agent_holder.append(agent)

    res = run_t3_delegated_turn(
        agent,
        user_message="Run task",
        original_user_message="Run task",
        messages=[{"role": "user", "content": "Run task"}],
        effective_task_id="task-non-settled",
    )
    assert res["completed"] is True
    assert res["final_response"] == "Kept going"
    dispatches = [payload for name, payload in calls if name == "dispatch_message"]
    assert dispatches == [
        {"thread_id": "thr-fresh-1", "text": "Adjust approach", "target_run_id": "run-1"},
    ]


def test_runtime_logs_never_expose_bearer_or_access_tokens(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    import logging

    primary_secret = "canary-t3-primary-access-token-secret-9991"
    peer_secret = "canary-t3-peer-access-token-secret-8882"

    store = T3ClientTokenStore(hermes_home=tmp_path / "hermes_home")
    store.save(
        "primary",
        T3TokenRecord(
            access_token=primary_secret,
            expires_at=time.time() + 3600,
            environment_id="env-primary",
            base_url="http://127.0.0.1:3773",
        ),
    )
    cfg = T3ProviderConfig(
        primary_url="http://127.0.0.1:3773",
        local_host_alias="primary",
        turn_timeout_s=0.05,
    )
    peer_record = T3TokenRecord(
        access_token=peer_secret,
        expires_at=time.time() + 3600,
        environment_id="env-peer-a",
        base_url="https://t3-peer.example.internal",
    )
    calls: list[tuple[str, Any]] = []

    async def _timeout_stream(_thread_id: str):
        yield {"kind": "event", "sequence": 1, "event": {"type": "run.updated", "payload": {"runId": "pr-1", "status": "running"}}}
        await asyncio.sleep(5.0)

    def factory(base_url: str, *, access_token: str, **kw: Any) -> ScriptedT3Client:
        if base_url == "http://127.0.0.1:3773":
            return ScriptedT3Client(
                base_url,
                access_token=access_token,
                calls=calls,
                peer_links=[
                    {
                        "environmentId": "env-peer-a",
                        "label": "peer-a",
                        "status": "connected",
                        "urls": ["https://t3-peer.example.internal"],
                    }
                ],
                peer_token_record=peer_record,
            )
        return ScriptedT3Client(
            base_url,
            access_token=access_token,
            calls=calls,
            stream_fn=_timeout_stream,
            on_stop=lambda _t, _r: (_ for _ in ()).throw(RuntimeError("stop error")),
            launched_thread_id="thr-log-check",
        )

    agent = FakeAgent(
        model="t3/peer-a/codex/gpt-5.4",
        cwd=tmp_path,
        config=cfg,
        token_store=store,
        client_factory=factory,
        session_id="sess-log-secret",
    )
    with caplog.at_level(logging.DEBUG):
        res = run_t3_delegated_turn(
            agent,
            user_message="Check log hygiene",
            original_user_message="Check log hygiene",
            messages=[{"role": "user", "content": "Check log hygiene"}],
            effective_task_id="task-log-secret",
        )

    assert res["completed"] is False
    all_logged = caplog.text + "\n" + "\n".join(rec.getMessage() for rec in caplog.records)
    assert primary_secret not in all_logged
    assert peer_secret not in all_logged
    assert primary_secret not in (res.get("error") or "")
    assert peer_secret not in (res.get("error") or "")


@pytest.mark.asyncio
async def test_background_steer_does_not_overwrite_terminal_run_status_after_receive_loop_exit() -> None:
    from projector import T3EventProjector
    from runtime import _TurnControl

    calls: list[tuple[str, Any]] = []
    client = ScriptedT3Client("http://127.0.0.1:3773", access_token="tok", calls=calls)
    proj = T3EventProjector()
    proj.feed({"kind": "event", "sequence": 1, "event": {"type": "run.updated", "payload": {"runId": "r-1", "status": "completed"}}})
    assert proj.is_terminal is True
    assert proj.run_status == "completed"

    ctrl = _TurnControl(loop=asyncio.get_running_loop(), client=client)
    ctrl.projector_ref[0] = proj
    ctrl.set_thread_id("thr-1")
    ctrl.mark_receive_loop_exited()

    assert ctrl.request_steer("Late steer") is False
    await ctrl._send_steer("thr-1", "In-flight late steer")
    assert proj.run_status == "completed"
    assert [p for n, p in calls if n == "dispatch_message"] == []


def _completed_reply(text: str) -> list[dict[str, Any]]:
    return [
        {
            "kind": "event",
            "sequence": 1,
            "event": {
                "type": "turn-item.updated",
                "payload": {"type": "assistant_message", "itemId": "m1", "text": text},
            },
        },
        {
            "kind": "event",
            "sequence": 2,
            "event": {"type": "run.updated", "payload": {"runId": "r1", "status": "completed"}},
        },
    ]


def _write_project_db(home: Path, primary: Path, folders: list[tuple[Path, str, bool]]) -> None:
    home.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(home / "projects.db")
    conn.executescript(
        """
        CREATE TABLE projects (
            id TEXT PRIMARY KEY,
            slug TEXT NOT NULL,
            name TEXT NOT NULL,
            primary_path TEXT,
            archived INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE project_folders (
            project_id TEXT NOT NULL,
            path TEXT NOT NULL,
            label TEXT,
            is_primary INTEGER NOT NULL DEFAULT 0
        );
        """
    )
    conn.execute(
        "INSERT INTO projects (id, slug, name, primary_path, archived) VALUES (?, ?, ?, ?, 0)",
        ("proj-hermes-1", "alpha", "Alpha", str(primary)),
    )
    for path, label, is_primary in folders:
        conn.execute(
            "INSERT INTO project_folders (project_id, path, label, is_primary) VALUES (?, ?, ?, ?)",
            ("proj-hermes-1", str(path), label, 1 if is_primary else 0),
        )
    conn.commit()
    conn.close()


def _ensure_payload(calls: list[tuple[str, Any]]) -> dict[str, Any]:
    payloads = [payload for name, payload in calls if name == "ensure_project"]
    assert len(payloads) == 1
    assert isinstance(payloads[0], dict)
    return payloads[0]


def _launch_text(calls: list[tuple[str, Any]]) -> str:
    payloads = [payload for name, payload in calls if name == "launch_thread"]
    assert len(payloads) == 1
    return str(payloads[0]["text"])


def test_local_multi_dir_project_sync_and_history_seed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    primary = tmp_path / "primary"
    sibling = tmp_path / "sibling"
    package = primary / "pkg"
    primary.mkdir()
    sibling.mkdir()
    package.mkdir()
    home = tmp_path / "hermes-home"
    _write_project_db(
        home,
        primary,
        [
            (primary, "Primary", True),
            (sibling, "Sibling", False),
            (package, "Pkg", False),
        ],
    )
    monkeypatch.setattr(runtime, "get_hermes_home", lambda: home)

    calls: list[tuple[str, Any]] = []
    store = _seed_primary_token(tmp_path)
    cfg = T3ProviderConfig(primary_url="http://127.0.0.1:3773", local_host_alias="primary")
    messages = [
        {"role": "user", "content": "earlier question"},
        {"role": "assistant", "content": "remember the build"},
        {"role": "user", "content": "continue the build"},
    ]
    agent = FakeAgent(
        model="t3/omp/gpt-5.4",
        cwd=package,
        config=cfg,
        token_store=store,
        client_factory=lambda base_url, *, access_token, **kw: ScriptedT3Client(
            base_url,
            access_token=access_token,
            calls=calls,
            stream_items=_completed_reply("Synced"),
        ),
        session_id="sess-local",
    )
    res = run_t3_delegated_turn(
        agent,
        user_message="continue the build",
        original_user_message="continue the build",
        messages=messages,
        effective_task_id="task-local",
    )
    assert res["completed"] is True

    payload = _ensure_payload(calls)
    primary_norm = os.path.normpath(str(primary))
    package_norm = os.path.normpath(str(package))
    sibling_norm = os.path.normpath(str(sibling))
    assert payload["workspace_root"] == primary_norm
    assert payload["title"] == "Alpha"
    tracked = {entry["path"]: entry["name"] for entry in payload["tracked_folders"]}
    assert primary_norm not in tracked
    assert tracked[package_norm] == "Pkg"
    assert tracked[sibling_norm] == "Sibling"
    assert list(payload["match_paths"])[:3] == [primary_norm, package_norm, sibling_norm]

    text = _launch_text(calls)
    assert "prior_hermes_session_history" in text
    assert "remember the build" in text
    assert "Project: Alpha" in text
    assert f"Project folders: {primary_norm}, {package_norm}, {sibling_norm}" in text
    assert text.endswith("[CURRENT USER MESSAGE]\ncontinue the build")
    assert all("prior_hermes_session_history" not in str(row.get("content")) for row in messages)
    assert messages[0]["content"] == "earlier question"
    assert messages[1]["content"] == "remember the build"

    binding = agent._sessions.get_model_config_value("sess-local", T3_BINDING_KEY)
    assert binding["cwd"] == os.path.realpath(str(package))
    assert binding["project_id"] == "proj-1"
    assert binding["host"] == "primary"
    assert binding["model"] == "gpt-5.4"
    assert set(binding) == {
        "host",
        "environment_id",
        "project_id",
        "thread_id",
        "instance_id",
        "model",
        "cwd",
        "last_sequence",
    }


def test_remote_peer_does_not_read_local_projects_or_send_folders(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _forbid_local_lookup(*args: Any, **kwargs: Any) -> Any:
        del args, kwargs
        raise AssertionError("remote turn read local projects")

    monkeypatch.setattr(runtime, "resolve_hermes_project_context", _forbid_local_lookup)
    calls: list[tuple[str, Any]] = []
    store = _seed_primary_token(tmp_path)
    cfg = T3ProviderConfig(primary_url="http://127.0.0.1:3773", local_host_alias="primary")
    peer_record = T3TokenRecord(
        access_token="tok-peer-a",
        expires_at=time.time() + 3600,
        environment_id="env-peer-a",
        base_url="https://peer.example.test",
    )

    def factory(base_url: str, *, access_token: str, **kw: Any) -> ScriptedT3Client:
        if base_url == "http://127.0.0.1:3773":
            return ScriptedT3Client(
                base_url,
                access_token=access_token,
                calls=calls,
                peer_links=[
                    {
                        "environmentId": "env-peer-a",
                        "label": "peer-a",
                        "status": "connected",
                        "urls": ["https://peer.example.test"],
                    }
                ],
                peer_token_record=peer_record,
            )
        return ScriptedT3Client(
            base_url,
            access_token=access_token,
            calls=calls,
            stream_items=_completed_reply("Remote done"),
            launched_thread_id="thr-peer-1",
            project_id="proj-peer-1",
        )

    agent = FakeAgent(
        model="t3/peer-a/codex/gpt-5.4",
        cwd=tmp_path,
        config=cfg,
        token_store=store,
        client_factory=factory,
    )
    messages = [
        {"role": "user", "content": "earlier"},
        {"role": "assistant", "content": "local secret context"},
        {"role": "user", "content": "Run remotely"},
    ]
    res = run_t3_delegated_turn(
        agent,
        user_message="Run remotely",
        original_user_message="Run remotely",
        messages=messages,
        effective_task_id="task-remote-sync",
    )
    assert res["completed"] is True
    payload = _ensure_payload(calls)
    assert payload == {"workspace_root": os.path.realpath(str(tmp_path))}
    text = _launch_text(calls)
    assert "local secret context" in text
    assert "tracked_folders" not in payload
    assert "match_paths" not in payload
    assert all("prior_hermes_session_history" not in str(row.get("content")) for row in messages)


def test_existing_session_seeds_history_on_fresh_thread_without_mutating_messages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(runtime, "get_hermes_home", lambda: tmp_path / "empty-home")
    calls: list[tuple[str, Any]] = []
    store = _seed_primary_token(tmp_path)
    cfg = T3ProviderConfig(primary_url="http://127.0.0.1:3773", local_host_alias="primary")
    messages = [
        {"role": "system", "content": "hidden system prompt"},
        {"role": "user", "content": "earlier question"},
        {"role": "assistant", "content": "earlier answer"},
        {"role": "tool", "content": "tool output from the hermes session"},
        {"role": "user", "content": "continue please"},
    ]
    agent = FakeAgent(
        model="t3/omp/gpt-5.4",
        cwd=tmp_path,
        config=cfg,
        token_store=store,
        client_factory=lambda base_url, *, access_token, **kw: ScriptedT3Client(
            base_url,
            access_token=access_token,
            calls=calls,
            stream_items=_completed_reply("Seeded"),
        ),
        session_id="sess-seed",
    )
    res = run_t3_delegated_turn(
        agent,
        user_message="continue please",
        original_user_message="continue please",
        messages=messages,
        effective_task_id="task-seed",
    )
    assert res["completed"] is True
    text = _launch_text(calls)
    assert text.startswith("Prior conversation from this Hermes session")
    assert "Hermes session: sess-seed" in text
    assert "[USER]\nearlier question" in text
    assert "[ASSISTANT]\nearlier answer" in text
    assert "[TOOL RESULT]\ntool output from the hermes session" in text
    assert "hidden system prompt" not in text
    assert text.endswith("[CURRENT USER MESSAGE]\ncontinue please")
    assert messages[1]["content"] == "earlier question"
    assert messages[2]["content"] == "earlier answer"
    assert all("prior_hermes_session_history" not in str(row.get("content")) for row in messages)
    binding = agent._sessions.get_model_config_value("sess-seed", T3_BINDING_KEY)
    assert binding["cwd"] == os.path.realpath(str(tmp_path))
    assert binding["thread_id"] == "thr-fresh-1"


def test_follow_up_turn_sends_raw_user_message_without_reseeding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(runtime, "get_hermes_home", lambda: tmp_path / "empty-home")
    calls: list[tuple[str, Any]] = []
    store = _seed_primary_token(tmp_path)
    cfg = T3ProviderConfig(primary_url="http://127.0.0.1:3773", local_host_alias="primary")
    agent = FakeAgent(
        model="t3/omp/gpt-5.4",
        cwd=tmp_path,
        config=cfg,
        token_store=store,
        client_factory=lambda base_url, *, access_token, **kw: ScriptedT3Client(
            base_url,
            access_token=access_token,
            calls=calls,
            stream_items=_completed_reply("Continued"),
            projection_by_thread={"thr-existing": {"runs": [], "messages": []}},
        ),
    )
    agent._sessions.patch_model_config(
        "sess-1",
        {
            T3_BINDING_KEY: {
                "host": "primary",
                "environment_id": "env-primary",
                "project_id": "proj-1",
                "thread_id": "thr-existing",
                "instance_id": "omp-hermes",
                "model": "gpt-5.4",
                "cwd": os.path.realpath(str(tmp_path)),
                "last_sequence": 0,
            }
        },
    )
    messages = [
        {"role": "user", "content": "earlier question"},
        {"role": "assistant", "content": "earlier answer"},
        {"role": "user", "content": "Next step"},
    ]
    res = run_t3_delegated_turn(
        agent,
        user_message="Next step",
        original_user_message="Next step",
        messages=messages,
        effective_task_id="task-follow",
    )
    assert res["completed"] is True
    names = [name for name, _ in calls]
    assert "launch_thread" not in names
    dispatch = next(payload for name, payload in calls if name == "dispatch_message")
    assert dispatch["text"] == "Next step"
    assert "prior_hermes_session_history" not in dispatch["text"]
    assert "earlier answer" not in dispatch["text"]
    assert all("prior_hermes_session_history" not in str(row.get("content")) for row in messages)


def test_rebind_and_missing_thread_launch_fresh_seed_with_previous_turns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(runtime, "get_hermes_home", lambda: tmp_path / "empty-home")

    def _run(reason: str) -> tuple[str, list[dict[str, Any]]]:
        calls: list[tuple[str, Any]] = []
        work = tmp_path / reason
        work.mkdir()
        store = _seed_primary_token(work)
        cfg = T3ProviderConfig(primary_url="http://127.0.0.1:3773", local_host_alias="primary")
        messages = [
            {"role": "user", "content": "first turn"},
            {"role": "assistant", "content": "previous T3 reply"},
            {"role": "user", "content": "after the switch"},
        ]
        agent = FakeAgent(
            model="t3/omp/gpt-5.4",
            cwd=work,
            config=cfg,
            token_store=store,
            client_factory=lambda base_url, *, access_token, _calls=calls, _reason=reason, **kw: ScriptedT3Client(
                base_url,
                access_token=access_token,
                calls=_calls,
                stream_items=_completed_reply("Rebound"),
                missing_threads={"thr-old"} if _reason == "missing" else set(),
                launched_thread_id=f"thr-{_reason}",
            ),
            session_id=f"sess-{reason}",
        )
        agent._sessions.patch_model_config(
            f"sess-{reason}",
            {
                T3_BINDING_KEY: {
                    "host": "primary",
                    "environment_id": "env-primary",
                    "project_id": "proj-1",
                    "thread_id": "thr-old",
                    "instance_id": "omp-hermes",
                    "model": "old-model" if reason == "rebind" else "gpt-5.4",
                    "cwd": os.path.realpath(str(work)),
                    "last_sequence": 4,
                }
            },
        )
        res = run_t3_delegated_turn(
            agent,
            user_message="after the switch",
            original_user_message="after the switch",
            messages=messages,
            effective_task_id=f"task-{reason}",
        )
        assert res["completed"] is True, reason
        text = _launch_text(calls)
        assert "launch_thread" in [name for name, _ in calls]
        binding = agent._sessions.get_model_config_value(f"sess-{reason}", T3_BINDING_KEY)
        assert binding["thread_id"] == f"thr-{reason}"
        assert binding["model"] == "gpt-5.4"
        assert binding["cwd"] == os.path.realpath(str(work))
        assert all("prior_hermes_session_history" not in str(row.get("content")) for row in messages)
        return text, messages

    for reason in ("rebind", "missing"):
        text, messages = _run(reason)
        assert "previous T3 reply" in text
        assert "prior_hermes_session_history" in text
        assert text.endswith("[CURRENT USER MESSAGE]\nafter the switch")
        assert messages[1]["content"] == "previous T3 reply"


def test_remote_peer_via_loopback_forward_does_not_sync_local_project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _forbid_local_lookup(*args: Any, **kwargs: Any) -> Any:
        del args, kwargs
        raise AssertionError("remote peer over loopback tunnel must not read local projects.db")

    monkeypatch.setattr(runtime, "resolve_hermes_project_context", _forbid_local_lookup)
    alpha = tmp_path / "alpha"
    alpha.mkdir()
    calls: list[tuple[str, Any]] = []
    store = _seed_primary_token(tmp_path)
    peer_record = T3TokenRecord(
        access_token="tok-peer-tunnel",
        expires_at=time.time() + 3600,
        environment_id="env-remote-tunnel",
        base_url="http://127.0.0.1:4773",
    )
    store.save("peer-tunnel", peer_record)
    cfg = T3ProviderConfig(primary_url="http://127.0.0.1:3773", local_host_alias="primary")

    def factory(base_url: str, *, access_token: str, **kw: Any) -> ScriptedT3Client:
        if base_url == "http://127.0.0.1:3773":
            return ScriptedT3Client(
                base_url,
                access_token=access_token,
                calls=calls,
                peer_links=[
                    {
                        "environmentId": "env-remote-tunnel",
                        "label": "peer-tunnel",
                        "status": "connected",
                        "urls": ["http://127.0.0.1:4773"],
                    }
                ],
                peer_token_record=peer_record,
            )
        return ScriptedT3Client(
            base_url,
            access_token=access_token,
            calls=calls,
            stream_items=_completed_reply("Remote reply"),
        )

    agent = FakeAgent(
        model="t3/peer-tunnel/omp/gpt-5.4",
        cwd=alpha,
        config=cfg,
        token_store=store,
        client_factory=factory,
    )
    res = run_t3_delegated_turn(
        agent,
        user_message="hello tunnel",
        original_user_message="hello tunnel",
        messages=[{"role": "user", "content": "hello tunnel"}],
        effective_task_id="task-tunnel",
    )
    assert res["completed"] is True
    payload = _ensure_payload(calls)
    assert payload["workspace_root"] == os.path.realpath(str(alpha))
    assert "tracked_folders" not in payload
    assert "match_paths" not in payload
    assert "title" not in payload


def test_multi_directory_sibling_folder_switch_continues_same_t3_thread(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    alpha = tmp_path / "alpha"
    beta = tmp_path / "beta"
    unrelated = tmp_path / "unrelated"
    alpha.mkdir()
    beta.mkdir()
    unrelated.mkdir()
    home = tmp_path / "hermes-home"
    _write_project_db(home, alpha, [(alpha, "Alpha", True), (beta, "Beta", False)])
    monkeypatch.setattr(runtime, "get_hermes_home", lambda: home)

    calls: list[tuple[str, Any]] = []
    store = _seed_primary_token(tmp_path)
    cfg = T3ProviderConfig(primary_url="http://127.0.0.1:3773", local_host_alias="primary")
    turn_index = {"n": 0}

    def make_client(base_url: str, *, access_token: str, **kw: Any) -> ScriptedT3Client:
        turn_index["n"] += 1
        n = turn_index["n"]
        base_seq = (n - 1) * 10
        stream_items = [
            {
                "kind": "event",
                "sequence": base_seq + 1,
                "event": {
                    "type": "turn-item.updated",
                    "payload": {"type": "assistant_message", "itemId": f"m{n}", "text": f"reply-{n}"},
                },
            },
            {
                "kind": "event",
                "sequence": base_seq + 2,
                "event": {"type": "run.updated", "payload": {"runId": f"r{n}", "status": "completed"}},
            },
        ]
        launch_count = sum(1 for name, _ in calls if name == "launch_thread")
        return ScriptedT3Client(
            base_url,
            access_token=access_token,
            calls=calls,
            project_id="proj-multi" if agent.session_cwd != str(unrelated) else "proj-other",
            stream_items=stream_items,
            launched_thread_id=f"thr-{launch_count + 1}",
            projection_by_thread={"thr-1": {"runs": [{"id": "r1"}], "messages": []}},
        )

    agent = FakeAgent(
        model="t3/omp/gpt-5.4",
        cwd=alpha,
        config=cfg,
        token_store=store,
        client_factory=make_client,
    )
    messages: list[dict[str, Any]] = [{"role": "user", "content": "first in alpha"}]
    res1 = run_t3_delegated_turn(
        agent,
        user_message="first in alpha",
        original_user_message="first in alpha",
        messages=messages,
        effective_task_id="task-1",
    )
    assert res1["completed"] is True

    # Move into sibling folder beta of the SAME Hermes project -> continue thr-1.
    agent.session_cwd = str(beta)
    messages.append({"role": "user", "content": "second in beta"})
    res2 = run_t3_delegated_turn(
        agent,
        user_message="second in beta",
        original_user_message="second in beta",
        messages=messages,
        effective_task_id="task-2",
    )
    assert res2["completed"] is True
    launches_after_2 = [payload for name, payload in calls if name == "launch_thread"]
    dispatches_after_2 = [payload for name, payload in calls if name == "dispatch_message"]
    assert len(launches_after_2) == 1
    assert len(dispatches_after_2) == 1
    assert dispatches_after_2[0]["thread_id"] == "thr-1"
    assert dispatches_after_2[0]["text"] == "second in beta"

    # Move into an unrelated directory outside the project -> launch fresh thread with history.
    agent.session_cwd = str(unrelated)
    messages.append({"role": "user", "content": "third outside"})
    res3 = run_t3_delegated_turn(
        agent,
        user_message="third outside",
        original_user_message="third outside",
        messages=messages,
        effective_task_id="task-3",
    )
    assert res3["completed"] is True
    launches_after_3 = [payload for name, payload in calls if name == "launch_thread"]
    assert len(launches_after_3) == 2
    assert "prior_hermes_session_history" in launches_after_3[1]["text"]
    assert "second in beta" in launches_after_3[1]["text"]


def test_configured_local_sibling_host_syncs_multidir_and_continues_thread(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    alpha = tmp_path / "alpha"
    beta = tmp_path / "beta"
    alpha.mkdir()
    beta.mkdir()
    home = tmp_path / "hermes-home"
    _write_project_db(home, alpha, [(alpha, "Alpha", True), (beta, "Beta", False)])
    monkeypatch.setattr(runtime, "get_hermes_home", lambda: home)

    calls: list[tuple[str, Any]] = []
    store = _seed_primary_token(tmp_path)
    sibling_record = T3TokenRecord(
        access_token="tok-local-sibling",
        expires_at=time.time() + 3600,
        environment_id="env-local-sibling",
        base_url="http://127.0.0.1:3775",
    )
    store.save("local-sibling", sibling_record)
    cfg = T3ProviderConfig(
        primary_url="http://127.0.0.1:3773",
        local_host_alias="primary",
        hosts={
            "local-sibling": T3HostConfig(
                alias="local-sibling",
                url="http://127.0.0.1:3775",
                local=True,
            )
        },
    )
    turn_index = {"n": 0}

    class _SiblingClient(ScriptedT3Client):
        async def ensure_project(
            self,
            workspace_root: str,
            *,
            title: str | None = None,
            tracked_folders: Any = None,
            match_paths: Any = None,
            resolve_symlinks: bool | None = None,
            **kwargs: Any,
        ) -> str:
            self.calls.append(
                (
                    "ensure_project",
                    {
                        "workspace_root": workspace_root,
                        "title": title,
                        "tracked_folders": tracked_folders,
                        "match_paths": match_paths,
                        "resolve_symlinks": resolve_symlinks,
                    },
                )
            )
            return self._project_id

    def factory(base_url: str, *, access_token: str, **kw: Any) -> ScriptedT3Client:
        if base_url == "http://127.0.0.1:3773":
            return ScriptedT3Client(
                base_url,
                access_token=access_token,
                calls=calls,
                peer_links=[
                    {
                        "environmentId": "env-local-sibling",
                        "label": "local-sibling",
                        "status": "connected",
                        "urls": ["http://127.0.0.1:3775"],
                    }
                ],
                peer_token_record=sibling_record,
            )
        turn_index["n"] += 1
        n = turn_index["n"]
        base_seq = (n - 1) * 10
        return _SiblingClient(
            base_url,
            access_token=access_token,
            calls=calls,
            project_id="proj-sibling",
            stream_items=[
                {
                    "kind": "event",
                    "sequence": base_seq + 1,
                    "event": {
                        "type": "turn-item.updated",
                        "payload": {"type": "assistant_message", "itemId": f"m{n}", "text": f"reply-{n}"},
                    },
                },
                {
                    "kind": "event",
                    "sequence": base_seq + 2,
                    "event": {"type": "run.updated", "payload": {"runId": f"r{n}", "status": "completed"}},
                },
            ],
            launched_thread_id="thr-sibling-1",
            projection_by_thread={"thr-sibling-1": {"runs": [{"id": "r1"}], "messages": []}},
        )

    agent = FakeAgent(
        model="t3/local-sibling/omp/gpt-5.4",
        cwd=alpha,
        config=cfg,
        token_store=store,
        client_factory=factory,
    )
    messages: list[dict[str, Any]] = [
        {"role": "user", "content": "prior turn"},
        {"role": "assistant", "content": "prior reply"},
        {"role": "user", "content": "first on sibling"},
    ]
    res1 = run_t3_delegated_turn(
        agent,
        user_message="first on sibling",
        original_user_message="first on sibling",
        messages=messages,
        effective_task_id="task-sib-1",
    )
    assert res1["completed"] is True
    payload = _ensure_payload(calls)
    assert payload["workspace_root"] == os.path.normpath(str(alpha))
    assert payload["title"] == "Alpha"
    assert payload["resolve_symlinks"] is True
    assert [entry["path"] for entry in payload["tracked_folders"]] == [os.path.normpath(str(beta))]
    assert os.path.normpath(str(beta)) in payload["match_paths"]
    assert "prior reply" in _launch_text(calls)

    # Moving to sibling directory beta continues thr-sibling-1 via dispatch_message.
    agent.session_cwd = str(beta)
    messages.append({"role": "user", "content": "second in beta"})
    res2 = run_t3_delegated_turn(
        agent,
        user_message="second in beta",
        original_user_message="second in beta",
        messages=messages,
        effective_task_id="task-sib-2",
    )
    assert res2["completed"] is True
    launches = [p for name, p in calls if name == "launch_thread"]
    dispatches = [p for name, p in calls if name == "dispatch_message"]
    assert len(launches) == 1
    assert len(dispatches) == 1
    assert dispatches[0]["thread_id"] == "thr-sibling-1"
    assert dispatches[0]["text"] == "second in beta"


# ---------------------------------------------------------------------------
# Turn-lease carriage (one leading marker line, strip-before-prepend)
# ---------------------------------------------------------------------------

_LEASE = "L" + ("a" * 42)
_PASTED = "P" + ("b" * 42)
_INLINE = "I" + ("c" * 42)
_TURN_ID = "turn-loop-1"
_SESSION_ELEVEN = (
    "intercom",
    "memory",
    "session_context",
    "session_question_register",
    "session_question_resolve",
    "session_question_withdraw",
    "session_search",
    "delegate_task",
    "session_role",
    "cronjob_manage",
    "todo_list",
)


def _marker(token: str) -> str:
    return f"<!-- hermes-turn-lease:v1:{token} -->"


def _dirty_user(body: str = "hello from the user") -> str:
    return f"{_marker(_PASTED)}\n{body}\nnote {_marker(_INLINE)} end"


def _clean_user(body: str = "hello from the user") -> str:
    return f"{body}\nnote  end"


def _opted_row(*, local: object = True, allow: object = True, revoked: bool = False) -> dict[str, Any]:
    return {
        "sha256": "ab" * 32,
        "allowed_tools": ["skills_list"],
        "created_at": "2026-01-01T00:00:00.000000Z",
        "revoked": revoked,
        "local": local,
        "allow_session_leases": allow,
        "session_allowed_tools": list(_SESSION_ELEVEN),
    }


def _install_token_rows(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, rows: dict[str, Any]) -> None:
    home = tmp_path / "lease-home"
    monkeypatch.setattr(runtime, "get_hermes_home", lambda: home)
    path = home / "plugin-data" / "t3-provider" / "hermes-tools-tokens.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(rows), encoding="utf-8")


def _live_config(monkeypatch: pytest.MonkeyPatch, raw: dict[str, Any]) -> None:
    monkeypatch.setattr(runtime, "load_config", lambda: raw)


def _primary_live(**section: Any) -> dict[str, Any]:
    body = {"primary_url": "http://127.0.0.1:3773", "local_host_alias": "primary"}
    body.update(section)
    return {"t3_provider": body}


def _run_scripted_turn(
    tmp_path: Path,
    *,
    model: str,
    user_message: str,
    messages: list[dict[str, Any]] | None = None,
    cfg: T3ProviderConfig | None = None,
    turn_id: Any = _TURN_ID,
    lease: Any = "present",
    binding: dict[str, Any] | None = None,
    session_id: str = "sess-lease",
    stream_fn: Any = None,
    on_dispatch: Any = None,
    peer_links: list[dict[str, Any]] | None = None,
    peer_record: T3TokenRecord | None = None,
    calls: list[tuple[str, Any]] | None = None,
) -> tuple[dict[str, Any], list[tuple[str, Any]], FakeAgent]:
    call_log: list[tuple[str, Any]] = calls if calls is not None else []
    store = _seed_primary_token(tmp_path)
    if peer_record is not None:
        store.save(peer_record.environment_id if False else "peer-tunnel", peer_record)
    config = cfg or T3ProviderConfig(primary_url="http://127.0.0.1:3773", local_host_alias="primary")

    def factory(base_url: str, *, access_token: str, **kw: Any) -> ScriptedT3Client:
        if peer_links is not None and base_url == config.primary_url.rstrip("/"):
            return ScriptedT3Client(
                base_url,
                access_token=access_token,
                calls=call_log,
                peer_links=peer_links,
                peer_token_record=peer_record,
            )
        return ScriptedT3Client(
            base_url,
            access_token=access_token,
            calls=call_log,
            stream_items=None if stream_fn else _completed_reply("Done"),
            stream_fn=stream_fn,
            on_dispatch=on_dispatch,
            projection_by_thread={"thr-existing": {"runs": [], "messages": []}},
        )

    agent = FakeAgent(
        model=model,
        cwd=tmp_path,
        config=config,
        token_store=store,
        client_factory=factory,
        session_id=session_id,
    )
    if lease == "present":
        agent._delegated_mcp_lease = SimpleNamespace(token=_LEASE, turn_id=_TURN_ID)
    elif lease is not None:
        agent._delegated_mcp_lease = lease
    if binding is not None:
        agent._sessions.patch_model_config(session_id, {T3_BINDING_KEY: binding})
    transcript = messages if messages is not None else [{"role": "user", "content": user_message}]
    result = run_t3_delegated_turn(
        agent,
        user_message=user_message,
        original_user_message=user_message,
        messages=transcript,
        effective_task_id="task-lease",
        turn_id=turn_id,
    )
    return result, call_log, agent


def test_strip_lease_marker_grammar_stores_only_exact_leading_line() -> None:
    stored, cleaned = runtime.strip_lease_marker(_dirty_user("body"))
    assert stored == _PASTED
    assert cleaned == _clean_user("body")
    assert _INLINE not in (stored or "")

    short = "<!-- hermes-turn-lease:v1:short -->\nkeep " + _marker(_INLINE)
    stored_short, cleaned_short = runtime.strip_lease_marker(short)
    assert stored_short is None
    assert cleaned_short == "keep "
    assert _INLINE not in cleaned_short

    stored_mid, cleaned_mid = runtime.strip_lease_marker("plain\n" + _marker(_INLINE))
    assert stored_mid is None
    assert _INLINE not in cleaned_mid
    assert cleaned_mid.startswith("plain")


def test_lease_aware_instance_ids_are_a_code_constant() -> None:
    from config import LEASE_AWARE_INSTANCE_IDS

    expected = frozenset({"antigravity-hermes", "grok-hermes", "omp-hermes"})
    assert LEASE_AWARE_INSTANCE_IDS == expected
    assert runtime.LEASE_AWARE_INSTANCE_IDS is LEASE_AWARE_INSTANCE_IDS or runtime.LEASE_AWARE_INSTANCE_IDS == expected


@pytest.mark.parametrize(
    "model",
    ["t3/omp/gpt-5.4", "t3/grok/grok-2", "t3/antigravity/gemini-4"],
)
def test_opted_in_local_launch_prepends_one_leading_lease_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, model: str
) -> None:
    _install_token_rows(monkeypatch, tmp_path, {"primary": _opted_row()})
    _live_config(monkeypatch, _primary_live())
    dirty = _dirty_user()
    messages = [{"role": "user", "content": dirty}]
    res, calls, _agent = _run_scripted_turn(tmp_path, model=model, user_message=dirty, messages=messages)
    assert res["completed"] is True
    text = _launch_text(calls)
    assert text == f"{_marker(_LEASE)}\n{_clean_user()}"
    assert text.splitlines()[0] == _marker(_LEASE)
    assert len(_LEASE) == 43
    assert _PASTED not in text and _INLINE not in text
    assert "tok-primary-valid" not in text
    assert "Bearer" not in text
    assert messages[0] == {"role": "user", "content": dirty}
    assert _LEASE not in json.dumps(messages)


def test_launch_strips_history_markers_then_prepends_above_the_seed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_token_rows(monkeypatch, tmp_path, {"primary": _opted_row()})
    _live_config(monkeypatch, _primary_live())
    dirty = _dirty_user("continue please")
    messages = [
        {"role": "user", "content": f"earlier {_marker(_INLINE)}"},
        {"role": "assistant", "content": "earlier answer"},
        {"role": "user", "content": dirty},
    ]
    _res, calls, _agent = _run_scripted_turn(
        tmp_path,
        model="t3/omp/gpt-5.4",
        user_message=dirty,
        messages=messages,
        session_id="sess-seed",
    )
    text = _launch_text(calls)
    assert text.startswith(_marker(_LEASE) + "\nPrior conversation from this Hermes session")
    assert _PASTED not in text and _INLINE not in text
    assert "[CURRENT USER MESSAGE]\n" + _clean_user("continue please") in text
    assert messages[0]["content"] == f"earlier {_marker(_INLINE)}"


def test_turn_id_mismatch_or_missing_lease_strips_without_prepend(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_token_rows(monkeypatch, tmp_path, {"primary": _opted_row()})
    _live_config(monkeypatch, _primary_live())
    dirty = _dirty_user()
    for kwargs in (
        {"turn_id": "other-turn"},
        {"lease": None},
    ):
        messages = [{"role": "user", "content": dirty}]
        _res, calls, _agent = _run_scripted_turn(
            tmp_path,
            model="t3/omp/gpt-5.4",
            user_message=dirty,
            messages=messages,
            **kwargs,
        )
        text = _launch_text(calls)
        assert text == _clean_user()
        assert "hermes-turn-lease" not in text
        assert messages[0]["content"] == dirty


@pytest.mark.parametrize(
    "model",
    ["t3/codex/gpt-5.4", "t3/claude/claude-sonnet", "t3/opencode/gpt-5.4"],
)
def test_strip_free_harnesses_never_gain_a_marker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, model: str
) -> None:
    _install_token_rows(monkeypatch, tmp_path, {"primary": _opted_row()})
    _live_config(monkeypatch, _primary_live())
    dirty = _dirty_user()
    _res, calls, _agent = _run_scripted_turn(tmp_path, model=model, user_message=dirty)
    text = _launch_text(calls)
    assert text == _clean_user()
    assert "hermes-turn-lease" not in text


def test_instance_map_does_not_inherit_awareness_but_resolved_id_can(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_token_rows(monkeypatch, tmp_path, {"primary": _opted_row()})
    mapped_away = T3ProviderConfig(
        primary_url="http://127.0.0.1:3773",
        local_host_alias="primary",
        instance_map={"antigravity": "some-other-id"},
    )
    _live_config(monkeypatch, _primary_live(instance_map={"antigravity": "some-other-id"}))
    dirty = _dirty_user()
    _res, calls, _agent = _run_scripted_turn(
        tmp_path, model="t3/antigravity/gemini-4", user_message=dirty, cfg=mapped_away
    )
    assert _launch_text(calls) == _clean_user()

    mapped_in = T3ProviderConfig(
        primary_url="http://127.0.0.1:3773",
        local_host_alias="primary",
        instance_map={"codex": "omp-hermes"},
    )
    _live_config(monkeypatch, _primary_live(instance_map={"codex": "omp-hermes"}))
    _res, calls, _agent = _run_scripted_turn(
        tmp_path, model="t3/codex/gpt-5.4", user_message=dirty, cfg=mapped_in
    )
    assert _launch_text(calls) == f"{_marker(_LEASE)}\n{_clean_user()}"


def test_remote_loopback_and_non_opted_in_rows_strip_without_prepend(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dirty = _dirty_user("hello tunnel")
    peer_record = T3TokenRecord(
        access_token="tok-peer-tunnel",
        expires_at=time.time() + 3600,
        environment_id="env-remote-tunnel",
        base_url="http://127.0.0.1:4773",
    )
    _install_token_rows(
        monkeypatch,
        tmp_path,
        {"peer-tunnel": _opted_row(), "primary": _opted_row()},
    )
    _live_config(monkeypatch, _primary_live())
    _res, calls, _agent = _run_scripted_turn(
        tmp_path,
        model="t3/peer-tunnel/omp/gpt-5.4",
        user_message=dirty,
        peer_links=[
            {
                "environmentId": "env-remote-tunnel",
                "label": "peer-tunnel",
                "status": "connected",
                "urls": ["http://127.0.0.1:4773"],
            }
        ],
        peer_record=peer_record,
    )
    assert _launch_text(calls) == _clean_user("hello tunnel")
    assert "hermes-turn-lease" not in _launch_text(calls)

    cases: list[dict[str, Any]] = [
        {"primary": _opted_row(allow=False)},
        {"primary": _opted_row(local=False)},
        {"primary": _opted_row(allow="true", local="true")},
        {"primary": {"sha256": "ab" * 32, "allowed_tools": ["skills_list"], "created_at": "t", "revoked": False}},
        {"primary": _opted_row(revoked=True)},
    ]
    for rows in cases:
        home = tmp_path / "lease-home"
        path = home / "plugin-data" / "t3-provider" / "hermes-tools-tokens.json"
        path.write_text(json.dumps(rows), encoding="utf-8")
        _res, calls, _agent = _run_scripted_turn(tmp_path, model="t3/omp/gpt-5.4", user_message=dirty)
        assert _launch_text(calls) == _clean_user("hello tunnel")

    empty = tmp_path / "no-tokens"
    monkeypatch.setattr(runtime, "get_hermes_home", lambda: empty)
    _res, calls, _agent = _run_scripted_turn(tmp_path, model="t3/omp/gpt-5.4", user_message=dirty)
    assert "hermes-turn-lease" not in _launch_text(calls)

    _install_token_rows(monkeypatch, tmp_path, {"primary": _opted_row()})
    _live_config(monkeypatch, _primary_live(local_host_alias="elsewhere"))
    _res, calls, _agent = _run_scripted_turn(tmp_path, model="t3/omp/gpt-5.4", user_message=dirty)
    assert _launch_text(calls) == _clean_user("hello tunnel")


def test_resume_dispatch_uses_the_same_prepend_rule(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_token_rows(monkeypatch, tmp_path, {"primary": _opted_row()})
    _live_config(monkeypatch, _primary_live())
    dirty = _dirty_user("Next step")
    messages = [
        {"role": "user", "content": "earlier question"},
        {"role": "assistant", "content": "earlier answer"},
        {"role": "user", "content": dirty},
    ]
    binding = {
        "host": "primary",
        "environment_id": "env-primary",
        "project_id": "proj-1",
        "thread_id": "thr-existing",
        "instance_id": "omp-hermes",
        "model": "gpt-5.4",
        "cwd": os.path.realpath(str(tmp_path)),
        "last_sequence": 0,
    }
    res, calls, _agent = _run_scripted_turn(
        tmp_path,
        model="t3/omp/gpt-5.4",
        user_message=dirty,
        messages=messages,
        binding=binding,
        session_id="sess-1",
    )
    assert res["completed"] is True
    assert "launch_thread" not in [name for name, _ in calls]
    dispatch = next(payload for name, payload in calls if name == "dispatch_message")
    assert dispatch["text"] == f"{_marker(_LEASE)}\n{_clean_user('Next step')}"
    assert "prior_hermes_session_history" not in dispatch["text"]
    assert messages[2]["content"] == dirty


def test_steer_strips_pasted_markers_and_is_not_prefixed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_token_rows(monkeypatch, tmp_path, {"primary": _opted_row()})
    _live_config(monkeypatch, _primary_live())
    calls: list[tuple[str, Any]] = []
    steer_fallback_done = threading.Event()
    pasted = f"Switch {_marker(_PASTED)} now"

    def _on_dispatch(payload: dict[str, Any]) -> dict[str, Any]:
        if payload["target_run_id"] == "run-1":
            raise T3RpcCallError(
                "orchestration.dispatchCommand", "targetRunId already settled", error_tag="Conflict"
            )
        steer_fallback_done.set()
        return {"ok": True}

    agent_holder: list[FakeAgent] = []

    async def _stream_with_steer(thread_id: str):
        del thread_id
        yield {
            "kind": "event",
            "sequence": 1,
            "event": {"type": "run.updated", "payload": {"runId": "run-1", "status": "running"}},
        }
        await asyncio.sleep(0.02)
        assert agent_holder[0].redirect(pasted) is True
        for _ in range(50):
            if steer_fallback_done.is_set():
                break
            await asyncio.sleep(0.01)
        yield {
            "kind": "event",
            "sequence": 2,
            "event": {
                "type": "turn-item.updated",
                "payload": {"type": "assistant_message", "itemId": "m1", "text": "Steered ok"},
            },
        }
        yield {
            "kind": "event",
            "sequence": 3,
            "event": {"type": "run.updated", "payload": {"runId": "run-1", "status": "completed"}},
        }

    store = _seed_primary_token(tmp_path)
    cfg = T3ProviderConfig(primary_url="http://127.0.0.1:3773", local_host_alias="primary")
    agent = FakeAgent(
        model="t3/omp/gpt-5.4",
        cwd=tmp_path,
        config=cfg,
        token_store=store,
        client_factory=lambda base_url, *, access_token, **kw: ScriptedT3Client(
            base_url,
            access_token=access_token,
            calls=calls,
            stream_fn=_stream_with_steer,
            on_dispatch=_on_dispatch,
        ),
    )
    agent._delegated_mcp_lease = SimpleNamespace(token=_LEASE, turn_id=_TURN_ID)
    agent_holder.append(agent)
    res = run_t3_delegated_turn(
        agent,
        user_message="Start work",
        original_user_message="Start work",
        messages=[{"role": "user", "content": "Start work"}],
        effective_task_id="task-steer",
        turn_id=_TURN_ID,
    )
    assert res["completed"] is True
    assert _launch_text(calls).startswith(_marker(_LEASE) + "\n")
    assert "tok-primary-valid" not in _launch_text(calls)
    dispatches = [payload for name, payload in calls if name == "dispatch_message"]
    assert dispatches == [
        {"thread_id": "thr-fresh-1", "text": "Switch  now", "target_run_id": "run-1"},
        {"thread_id": "thr-fresh-1", "text": "Switch  now", "target_run_id": None},
    ]
    for payload in dispatches:
        assert "hermes-turn-lease" not in payload["text"]
        assert _LEASE not in payload["text"]


def test_short_leading_line_is_dropped_and_inline_token_is_not_stored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_token_rows(monkeypatch, tmp_path, {"primary": _opted_row()})
    _live_config(monkeypatch, _primary_live())
    dirty = "<!-- hermes-turn-lease:v1:short -->\n" + _marker(_INLINE) + "body"
    _res, calls, _agent = _run_scripted_turn(tmp_path, model="t3/grok/grok-2", user_message=dirty)
    text = _launch_text(calls)
    assert text == f"{_marker(_LEASE)}\nbody"
    assert "short" not in text
    assert _INLINE not in text


def test_plugin_spec_lease_host_id_returns_route_host_without_socket(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent.delegated_runtime import unregister_delegated_runtime
    from providers import get_provider_profile, unregister_provider

    plugin_dir = Path(__file__).resolve().parents[1]
    module_name = "t3_lease_host_probe"
    spec_loader = importlib.util.spec_from_file_location(
        module_name,
        plugin_dir / "__init__.py",
        submodule_search_locations=[str(plugin_dir)],
    )
    assert spec_loader is not None and spec_loader.loader is not None
    module = importlib.util.module_from_spec(spec_loader)
    module.__path__ = [str(plugin_dir)]  # type: ignore[attr-defined]
    sys.modules[module_name] = module
    captured: list[Any] = []

    class _Ctx:
        def on_unload(self, fn: Any) -> None:
            del fn

        def register_delegated_runtime(self, spec: Any) -> None:
            captured.append(spec)

        def register_cli_command(self, *args: Any, **kwargs: Any) -> None:
            del args, kwargs

    try:
        spec_loader.loader.exec_module(module)
        module.register(_Ctx())
        assert captured and callable(captured[0].lease_host_id)

        def _refuse(*args: Any, **kwargs: Any) -> Any:
            del args, kwargs
            raise AssertionError("socket opened")

        monkeypatch.setattr(socket, "socket", _refuse)
        monkeypatch.setattr(socket, "create_connection", _refuse)
        agent = SimpleNamespace(
            model="t3/primary/omp/demo",
            _t3_config=T3ProviderConfig(local_host_alias="primary"),
        )
        assert captured[0].lease_host_id(agent) == "primary"
    finally:
        unregister_delegated_runtime("t3_delegated")
        if get_provider_profile("t3") is not None:
            unregister_provider("t3")
        for key in list(sys.modules):
            if key == module_name or key.startswith(module_name + "."):
                sys.modules.pop(key, None)
