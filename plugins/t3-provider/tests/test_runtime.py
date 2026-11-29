"""Unit tests for T3 delegated-loop turn runtime (plugins/t3-provider/runtime.py)."""

from __future__ import annotations

import asyncio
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

from config import T3ClientTokenStore, T3ProviderConfig, T3TokenRecord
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
        self.calls.append(("ensure_project", workspace_root))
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
