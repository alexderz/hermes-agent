"""Delegated-runtime compact, fork, plan, command, and progress seams."""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from agent.delegated_runtime import (
    DelegatedRuntimeSpec,
    get_delegated_runtime,
    register_delegated_runtime,
    unregister_delegated_runtime,
)


def _turn(_agent=None, **_kwargs):
    return {"ok": True}


@pytest.fixture
def runtime():
    specs = []

    def install(**overrides):
        fields = dict(api_mode="plugin_rt", run_turn=_turn, supports_hermes_compaction=False)
        fields.update(overrides)
        spec = DelegatedRuntimeSpec(**fields)
        register_delegated_runtime(spec)
        specs.append(spec)
        return spec

    yield install
    for spec in specs:
        unregister_delegated_runtime(spec.api_mode, expected=spec)


def _agent(**overrides):
    agent = SimpleNamespace(
        api_mode="plugin_rt",
        session_id="sess-1",
        session_cwd="/work",
        _session_db="db",
        _cached_system_prompt="cached",
        compression_checkpoint_required=False,
        context_compressor=SimpleNamespace(compression_count=2),
        statuses=[],
        warnings=[],
        status_events=[],
        compression_summary=None,
        _compression_activity_heartbeat_interval=60,
    )
    agent._emit_status = lambda message: agent.statuses.append(message)
    agent._emit_warning = lambda message: agent.warnings.append(message)
    agent.status_callback = lambda kind, text: agent.status_events.append((kind, text))
    agent.event_callback = None
    agent._warn_uncompressed_context_overflow = lambda *args, **kwargs: None
    agent._clear_context_overflow_warn = lambda *args, **kwargs: None
    agent._touch_activity = lambda *args, **kwargs: None
    for key, value in overrides.items():
        setattr(agent, key, value)
    return agent


def _messages():
    return [{"role": "user", "content": "keep me"}]


def test_spec_accepts_and_rejects_the_three_callbacks():
    spec = DelegatedRuntimeSpec(api_mode="cb", run_turn=_turn, compact_session=lambda *a, **k: {},
                                 fork_session=lambda **k: None, list_commands=lambda agent: [])
    assert spec.compact_session is not None
    assert spec.fork_session is not None
    assert spec.list_commands is not None
    with pytest.raises(TypeError, match="compact_session"):
        DelegatedRuntimeSpec(api_mode="bad", run_turn=_turn, compact_session="no")
    with pytest.raises(TypeError, match="fork_session"):
        DelegatedRuntimeSpec(api_mode="bad", run_turn=_turn, fork_session=1)
    with pytest.raises(TypeError, match="list_commands"):
        DelegatedRuntimeSpec(api_mode="bad", run_turn=_turn, list_commands=[])


def test_manual_compact_calls_the_runtime_and_leaves_the_transcript(runtime, monkeypatch):
    seen = {}

    def compact(agent, *, session_id, persistence=None, focus_topic=None, force=True,
                approx_tokens=None, task_id="default", cwd=None):
        seen.update(session_id=session_id, persistence=persistence, focus_topic=focus_topic,
                    force=force, approx_tokens=approx_tokens, task_id=task_id, cwd=cwd,
                    agent=agent)
        return {"compacted": True, "headline": "Compacted", "token_line": "1 -> 1", "note": "native"}

    runtime(compact_session=compact)
    reset = MagicMock()
    monkeypatch.setattr("agent.compaction.conversation_compression._reset_read_dedup_caches", reset)
    from agent.compaction.conversation_compression import compress_context

    agent = _agent()
    messages = _messages()
    returned, _prompt = compress_context(agent, messages, "system", force=True, focus_topic="plan",
                                        approx_tokens=40, task_id="task")
    assert returned is messages
    assert seen == {
        "session_id": "sess-1", "persistence": "db", "focus_topic": "plan", "force": True,
        "approx_tokens": 40, "task_id": "task", "cwd": "/work", "agent": agent,
    }
    assert agent.compression_summary["headline"] == "Compacted"
    assert agent.compression_summary["noop"] is False
    assert agent.context_compressor.compression_count == 3
    reset.assert_called_once()
    assert any(kind == "compacted" for kind, _text in agent.status_events)
    assert agent.statuses


def test_auto_compact_stays_inside_the_runtime(runtime):
    called = []
    runtime(compact_session=lambda *a, **k: called.append(1) or {"compacted": True})
    from agent.compaction.conversation_compression import compress_context

    messages = _messages()
    returned, _prompt = compress_context(_agent(), messages, "system", force=False)
    assert returned is messages
    assert called == []


def test_callback_count_is_not_double_incremented(runtime):
    def compact(agent, **_kwargs):
        agent.context_compressor.compression_count += 1
        return {"compacted": True, "headline": "done"}

    runtime(compact_session=compact)
    from agent.compaction.conversation_compression import compress_context

    agent = _agent()
    compress_context(agent, _messages(), "system", force=True)
    assert agent.context_compressor.compression_count == 3


def test_failed_aborted_and_noop_do_not_advance_the_count(runtime):
    from agent.compaction.conversation_compression import compress_context

    def run(result):
        runtime(compact_session=lambda *a, **k: result)
        agent = _agent()
        messages = _messages()
        returned, _prompt = compress_context(agent, messages, "system", force=True)
        return agent, returned, messages

    agent, returned, messages = run({"compacted": False, "aborted": True, "error": "stopped"})
    assert returned is messages
    assert agent.context_compressor.compression_count == 2
    assert agent.warnings and "stopped" in agent.warnings[-1]
    unregister_delegated_runtime("plugin_rt")

    agent, returned, messages = run({"compacted": False, "noop": True})
    assert agent.context_compressor.compression_count == 2
    assert agent.compression_summary["noop"] is True
    unregister_delegated_runtime("plugin_rt")

    agent, _returned, _messages_out = run({"compacted": False, "error": "nope"})
    assert agent.context_compressor.compression_count == 2
    unregister_delegated_runtime("plugin_rt")


def test_compact_exception_is_aborted_and_reraised(runtime):
    def boom(*_a, **_k):
        raise RuntimeError("upstream")

    runtime(compact_session=boom)
    from agent.compaction.conversation_compression import compress_context

    with pytest.raises(RuntimeError, match="upstream"):
        compress_context(_agent(), _messages(), "system", force=True)


def test_cancelled_commit_fence_does_not_call_compact(runtime):
    called = []
    runtime(compact_session=lambda *a, **k: called.append(1))
    fence = SimpleNamespace(begin_commit=lambda *_a, **_k: False, finish_commit=lambda: called.append("finish"))
    from agent.compaction.conversation_compression import compress_context

    compress_context(_agent(), _messages(), "system", force=True, commit_fence=fence)
    assert called == []


def test_codex_compaction_is_unchanged(monkeypatch):
    called = []
    monkeypatch.setattr(
        "agent.compaction.conversation_compression._route_codex_compaction",
        lambda *a, **k: called.append("codex") or (a[1], "prompt"),
    )
    from agent.compaction.conversation_compression import compress_context

    agent = _agent(api_mode="codex_app_server")
    messages = _messages()
    returned, prompt = compress_context(agent, messages, "system", force=True)
    assert (called, returned, prompt) == (["codex"], messages, "prompt")
    assert get_delegated_runtime("codex_app_server").compact_session is None


def test_standalone_cli_compress_prints_the_runtime_summary(runtime, monkeypatch):
    runtime(compact_session=lambda *a, **k: {
        "compacted": True, "headline": "Compacted native", "token_line": "9 -> 4", "note": "kept",
    })
    monkeypatch.setattr("agent.compaction.conversation_compression._reset_read_dedup_caches", lambda *a, **k: None)
    from agent.compaction.conversation_compression import compress_context
    from agent.compaction.modes.manual import CompressResult, render_compress_result

    agent = _agent()
    compress_context(agent, _messages(), "system", force=True)
    lines = render_compress_result(CompressResult(
        "compressed", [], [], 1, 1, SimpleNamespace(), summary=agent.compression_summary))
    assert lines == ["Compacted native", "9 -> 4", "kept"]


class _Policy:
    cwd = "/work"

    def config(self, _authority):
        return {}


def _snapshot():
    return {"receipt": {"policy": {}}, "target": "phys-1", "target_revision": 3}


class _MemorySessions:
    """In-memory ``sessions.get`` / ``patch_model_config`` for reservation tests."""

    def __init__(self):
        self.configs = {}

    def get(self, session_id):
        return SimpleNamespace(
            model_config=dict(self.configs.get(session_id) or {}),
            runtime_generation=1,
        )

    def patch_model_config(self, session_id, patch):
        current = dict(self.configs.get(session_id) or {})
        for key, value in patch.items():
            if value is None:
                current.pop(key, None)
            else:
                current[key] = value
        self.configs[session_id] = current


@pytest.mark.asyncio
async def test_webapp_compress_cold_and_warm(runtime, monkeypatch):
    seen = []

    def compact(agent, *, session_id, persistence=None, focus_topic=None, force=True, cwd=None, **_k):
        seen.append((agent, session_id, persistence, focus_topic, force, cwd))
        return {"compacted": True, "headline": "Warm" if agent else "Cold", "token_line": "t", "note": "n"}

    runtime(compact_session=compact)
    monkeypatch.setattr("gateway.session_policy.policy_scope", lambda *a, **k: _null())
    monkeypatch.setattr(
        "gateway.session_persistence.authority_persistence", lambda _authority: store)
    from gateway.session_mutation_compress import prepare_delegated_compress

    store = SimpleNamespace(messages=SimpleNamespace(read_conversation=lambda _sid: []))
    # authority.runner has no callable cache: cold.
    authority = SimpleNamespace(runner=SimpleNamespace())
    live = SimpleNamespace(route="route-1")
    result = await prepare_delegated_compress(
        authority, live, SimpleNamespace(preview=False, focus_topic="topic"), _snapshot(), _Policy(),
        {"api_mode": "plugin_rt"})
    assert result["status"] == "delegated" and result["compacted"] is True
    assert seen[-1][0] is None and seen[-1][1] == "phys-1"

    resident = object()
    authority.runner._cached_agent_for = lambda route: resident
    warm = await prepare_delegated_compress(
        authority, live, SimpleNamespace(preview=False, focus_topic="topic"), _snapshot(), _Policy(),
        {"api_mode": "plugin_rt"})
    assert warm["summary"]["headline"] == "Warm"
    assert seen[-1][0] is resident and seen[-1][5] == "/work"


@contextmanager
def _null():
    yield


@pytest.mark.asyncio
async def test_webapp_preview_and_missing_callback(runtime, monkeypatch):
    from gateway.session_mutation_compress import prepare_delegated_compress
    from persistence.core.errors import AuthorityRefusal

    monkeypatch.setattr(
        "gateway.session_persistence.authority_persistence",
        lambda _a: SimpleNamespace(messages=SimpleNamespace(read_conversation=lambda _sid: [
            SimpleNamespace(as_openai_message=lambda: {"role": "user", "content": "a"}),
            SimpleNamespace(as_openai_message=lambda: {"role": "system", "content": "skip"}),
        ])))
    runtime()
    with pytest.raises(AuthorityRefusal, match="runtime_coordination_required"):
        await prepare_delegated_compress(
            SimpleNamespace(), SimpleNamespace(route="r"), SimpleNamespace(preview=True, focus_topic=None),
            _snapshot(), _Policy(), {"api_mode": "plugin_rt"})
    unregister_delegated_runtime("plugin_rt")
    runtime(compact_session=lambda *a, **k: {"compacted": True})
    preview = await prepare_delegated_compress(
        SimpleNamespace(runner=SimpleNamespace()), SimpleNamespace(route="r"),
        SimpleNamespace(preview=True, focus_topic=None), _snapshot(), _Policy(), {"api_mode": "plugin_rt"})
    assert preview["status"] == "preview"
    assert preview["message_count"] == 1
    assert "plugin_rt" in preview["lines"][0]
    assert get_delegated_runtime("codex_app_server").compact_session is None


@pytest.mark.asyncio
async def test_write_mutation_delegated_commits_a_receipt_and_retries_exact(runtime, monkeypatch):
    """A successful native compact stores a receipt and does not compact twice."""
    from persistence.authority.runtime import MutationOutcome
    from gateway.session_mutations import write_mutation

    calls = []

    def compact(agent, *, session_id, persistence=None, focus_topic=None, force=True, cwd=None,
                idempotency_key=None, **_k):
        calls.append({"session_id": session_id, "key": idempotency_key, "agent": agent})
        return {"compacted": True, "headline": "Native", "token_line": "1", "note": "kept"}

    runtime(compact_session=compact)
    monkeypatch.setattr("gateway.session_policy.restore_policy", lambda _raw: _Policy())
    monkeypatch.setattr("gateway.session_policy.policy_scope", lambda *a, **k: _null())
    monkeypatch.setattr("gateway.session_mutations.owner_rule", lambda: None)
    saved = {}
    messages = [{"role": "user", "content": "stay"}]
    evicted = []
    resident = object()

    def prepare_mutation(*_a, **kwargs):
        rid = kwargs.get("request_id")
        if rid in saved:
            return MutationOutcome(result=saved[rid], replayed=True, gone=None)
        return SimpleNamespace(receipt={"policy": {}}, target="phys", target_revision=1)

    def mutate(*_a, **kwargs):
        values = kwargs["prepared"].values
        assert values.get("delegated") is True
        assert "messages" not in values
        result = {
            "session_id": "sid", "revision": 2, "execution_generation": 1, "operation": "compress",
            "status": "delegated", "summary": values["summary"], "compacted": True,
            "target_session_id": "phys", "previous_target_session_id": "phys",
        }
        saved[kwargs["request_id"]] = result
        return MutationOutcome(result=result, replayed=False, gone=None)

    store = SimpleNamespace(
        runtime=SimpleNamespace(prepare_mutation=prepare_mutation, mutate=mutate),
        sessions=_MemorySessions(),
        messages=messages,
    )
    monkeypatch.setattr("gateway.session_mutations.authority_persistence", lambda _a: store)
    monkeypatch.setattr("gateway.session_persistence.authority_persistence", lambda _a: store)
    live = SimpleNamespace(
        compression_count=1, route="route", source="local",
        event_stream=SimpleNamespace(publish=lambda *_a, **_k: None),
    )
    authority = SimpleNamespace(
        sessions={"sid": live}, epoch=1,
        runner=SimpleNamespace(
            _resolve_session_agent_runtime=lambda **_k: ("m", {"api_mode": "plugin_rt"}),
            _cached_agent_for=lambda _route: resident,
            _evict_cached_agent=lambda route: evicted.append(route),
            _evict_cached_agent_at_boundary=lambda route: evicted.append(("boundary", route)),
        ),
    )
    params = {"operation": "compress", "request_id": "compress-1", "expected_revision": 1,
              "expected_generation": 1, "payload": {}}
    first = await write_mutation(authority, SimpleNamespace(session_id="sid"), params, None, principal_id="owner")
    assert first["status"] == "delegated" and first["compacted"] is True
    assert first["summary"]["headline"] == "Native"
    assert first["target_session_id"] == "phys"
    assert first["previous_target_session_id"] == "phys"
    assert live.compression_count == 2
    assert messages == [{"role": "user", "content": "stay"}]
    assert evicted == []
    assert calls == [{"session_id": "phys", "key": "compress-1", "agent": resident}]
    assert "compress-1" in saved

    second = await write_mutation(authority, SimpleNamespace(session_id="sid"), params, None, principal_id="owner")
    assert second == saved["compress-1"]
    assert calls == [{"session_id": "phys", "key": "compress-1", "agent": resident}]
    assert live.compression_count == 2
    assert evicted == []


@pytest.mark.asyncio
async def test_messaging_compress_uses_the_cached_agent_and_does_not_evict(runtime):
    calls = []

    def compact(agent, *, session_id, persistence=None, focus_topic=None, force=True, **_k):
        calls.append((agent, session_id, persistence, focus_topic, force))
        return {"compacted": True, "headline": "H", "token_line": "T", "note": "N"}

    runtime(compact_session=compact)
    resident = object()

    class Gateway:
        persistence = "store"

        def _cached_agent_for(self, _key, lockless_fallback=False):
            return resident

        async def _run_in_executor_with_context(self, fn):
            return fn()

        _compress_delegated_runtime = None

    from gateway.slash_commands_session import GatewaySessionCommandsMixin

    gateway = Gateway()
    text = await GatewaySessionCommandsMixin._compress_delegated_runtime(
        gateway, "key", SimpleNamespace(session_id="sid"), SimpleNamespace(focus_topic="focus"),
        {"api_mode": "plugin_rt"})
    assert text == "H\nT\nN"
    assert calls == [(resident, "sid", "store", "focus", True)]


@pytest.mark.asyncio
async def test_messaging_compress_without_callback_is_not_no_provider(runtime):
    runtime()
    from agent.conversation_compression_delegated import NATIVE_COMPACTION_ONLY
    from gateway.slash_commands_session import GatewaySessionCommandsMixin

    text = await GatewaySessionCommandsMixin._compress_delegated_runtime(
        SimpleNamespace(), "key", SimpleNamespace(session_id="sid"), SimpleNamespace(focus_topic=None),
        {"api_mode": "plugin_rt"})
    assert text == NATIVE_COMPACTION_ONLY
    assert "no_provider" not in text


def test_hygiene_skips_delegated_runtimes(runtime):
    from gateway.run_turn_hygiene import _hygiene_skips_delegated

    runtime()
    assert _hygiene_skips_delegated({"api_mode": "plugin_rt"}) is True
    assert _hygiene_skips_delegated({"api_mode": "chat_completions"}) is False
    assert _hygiene_skips_delegated({"api_mode": "codex_app_server"}) is True


@pytest.mark.asyncio
async def test_fork_on_mutate_passes_through_message_id_and_survives_errors(runtime, monkeypatch):
    seen = {}

    def fork(*, parent_session_id, child_session_id, persistence=None, agent=None, cwd=None,
             through_message_id=None):
        seen.update(parent=parent_session_id, child=child_session_id, persistence=persistence,
                    agent=agent, cwd=cwd, through=through_message_id)
        return {"thread": "child-thread", "_branched_from": "should-not-win"}

    runtime(fork_session=fork)
    monkeypatch.setattr("gateway.session_policy.restore_policy", lambda _raw: _Policy())
    monkeypatch.setattr("gateway.session_policy.policy_scope", lambda *a, **k: _null())
    from gateway.session_mutation_fork import attach_delegated_fork

    resident = object()
    authority = SimpleNamespace(runner=SimpleNamespace(
        _resolve_session_agent_runtime=lambda **_k: ("m", {"api_mode": "plugin_rt"}),
        _cached_agent_for=lambda _route: resident,
    ))
    live = SimpleNamespace(source="local", route="route")
    prepared = {"snapshot": _snapshot(), "request_id": "branch:given", "child": "local-child"}
    store = SimpleNamespace()
    updated = await attach_delegated_fork(
        authority, SimpleNamespace(session_id="sid"), live, store,
        {"payload": {"through_message_id": 17}}, prepared, None)
    assert seen["through"] == 17
    assert seen["child"] == "local-child"
    assert seen["agent"] is resident
    assert updated["child_model_config"] == {"thread": "child-thread"}
    assert "_branched_from" not in updated["child_model_config"]

    def explode(**_k):
        raise RuntimeError("fork down")

    unregister_delegated_runtime("plugin_rt")
    runtime(fork_session=explode)
    updated = await attach_delegated_fork(
        authority, SimpleNamespace(session_id="sid"), live, store,
        {"payload": {}}, prepared, None)
    assert "child_model_config" not in updated
    assert updated["child"] == "local-child"


@pytest.mark.asyncio
async def test_exact_retry_does_not_fork_again(runtime):
    called = []
    runtime(fork_session=lambda **_k: called.append(1) or {"thread": "x"})
    from gateway.session_mutation_fork import attach_delegated_fork

    authority = SimpleNamespace(runner=SimpleNamespace(
        _resolve_session_agent_runtime=lambda **_k: ("m", {"api_mode": "plugin_rt"})))
    receipt = {"session_id": "already", "replayed": True}
    live = SimpleNamespace(source="local", route="route")
    assert await attach_delegated_fork(
        authority, SimpleNamespace(session_id="sid"), live, None, {}, receipt, None) is receipt
    assert called == []


def test_child_policy_ignores_fork_config_without_editor_mcp():
    from persistence.core.errors import AuthorityRefusal
    from persistence.sqlite.authority._mutation_publish import _child_policy, child_model_config

    policy = {"cwd": "/work", "edit_approval_policy": "deny"}
    prepared = {"child": "c", "child_model_config": {"thread": "t"}}
    assert _child_policy(policy, "c", prepared)["edit_approval_policy"] == "ask"
    assert "editor_mcp_json" not in _child_policy(policy, "c", prepared)
    with pytest.raises(AuthorityRefusal, match="runtime_coordination_required"):
        _child_policy({"editor_mcp_json": "{}"}, "c", prepared)
    assert child_model_config(prepared, "parent") == {"thread": "t", "_branched_from": "parent"}
    assert child_model_config(
        {"child_model_config": {"_branched_from": "nope", "thread": "t"}}, "parent",
    )["_branched_from"] == "parent"


@pytest.mark.asyncio
async def test_messaging_and_cli_and_api_fork(runtime, monkeypatch):
    seen = []

    def fork(**kwargs):
        seen.append(kwargs)
        return {"runtime_thread": kwargs["child_session_id"]}

    runtime(fork_session=fork)
    from gateway.slash_commands_session import GatewaySessionCommandsMixin

    class Gateway:
        persistence = "store"

        def _resolve_session_agent_runtime(self, **_k):
            return "m", {"api_mode": "plugin_rt"}

        def _cached_agent_for(self, _key, lockless_fallback=False):
            return "resident"

        async def _run_in_executor_with_context(self, fn):
            return fn()

    config = await GatewaySessionCommandsMixin._delegated_branch_model_config(
        Gateway(), SimpleNamespace(), "key", "parent", "child")
    assert config["_branched_from"] == "parent"
    assert config["runtime_thread"] == "child"
    assert seen[-1]["agent"] == "resident"

    from agent.delegated_runtime_fork import cli_branch_config

    cli = SimpleNamespace(max_turns=4, reasoning_config={"effort": "low"}, agent=_agent(), _session_db="db")
    cli.agent.api_mode = "plugin_rt"
    merged = cli_branch_config(cli, "parent", "child-2")
    assert merged["_branched_from"] == "parent"
    assert merged["runtime_thread"] == "child-2"
    assert merged["max_iterations"] == 4

    from agent.delegated_runtime import close_delegated_runtime_sessions

    closed = []
    # close_session is optional; register a second mode to observe teardown.
    unregister_delegated_runtime("plugin_rt")
    runtime(fork_session=fork, close_session=lambda agent: closed.append(agent))
    agent = _agent()
    close_delegated_runtime_sessions(agent)
    assert closed == [agent]

    from gateway.platforms.api_server_fork import create_forked_session

    created = {}

    class Sessions:
        async def create(self, spec):
            created["spec"] = spec

    source = {"model": "m", "system_prompt": "sp", "model_config": {"api_mode": "plugin_rt"}}
    await create_forked_session(SimpleNamespace(), Sessions(), "store", source, "parent", "fork-1")
    assert created["spec"].model_config == {"runtime_thread": "fork-1"}
    assert created["spec"].parent_session_id == "parent"


def test_todo_updated_reaches_local_viewers_and_the_tui(monkeypatch):
    from gateway.local_viewer_events import publish_progress

    published = []
    turn = SimpleNamespace(_publish_execution=lambda kind, payload: published.append((kind, payload)))
    todos = [{"id": "1", "content": "Ship", "status": "pending"}]
    publish_progress(turn, "todo.updated", None, None, {"todos": todos, "revision": 2})
    publish_progress(turn, "todo.updated", None, None, {"todos": todos, "revision": 0})
    publish_progress(turn, "todo.updated", None, None, {"todos": "nope", "revision": 1})
    assert published == [("todo.updated", {"todos": todos, "revision": 2})]

    from tui_gateway import server

    events = []
    sid = "todo-bridge"
    session = {}
    monkeypatch.setitem(server._sessions, sid, session)
    monkeypatch.setattr(server, "_emit", lambda event, event_sid, payload=None: events.append(
        (event, event_sid, payload)))
    server._on_tool_progress(sid, "todo.updated", None, None, todos=todos, revision=4)
    server._on_tool_progress(sid, "todo.updated", None, None, todos=[], revision=-1)
    assert events == [("todo.updated", sid, {"todos": todos, "revision": 4})]
    assert session["todo_state"]["revision"] == 4
    server._sessions.pop(sid, None)


def test_list_commands_discovery_filters_collisions_and_slash_exec_sends(runtime, monkeypatch):
    from tui_gateway.command_discovery import apply_runtime_commands, sanitize_runtime_commands

    runtime(list_commands=lambda agent: [
        {"name": "/my-plan", "description": "Show the plan"},
        {"name": "compress", "description": "built-in"},
        {"name": "Bad Name", "description": "invalid"},
        {"name": "skill-one", "description": "collides with a skill"},
        {"name": "../x", "description": "invalid"},
    ])
    monkeypatch.setattr(
        "agent.skill_commands.get_interactive_skill_commands",
        lambda: {"/skill-one": {"name": "skill-one"}},
    )
    kept = sanitize_runtime_commands([
        {"name": "/my-plan", "description": "Show the plan"},
        {"name": "compress", "description": "built-in"},
        {"name": "Bad Name", "description": "invalid"},
        {"name": "skill-one", "description": "collides"},
    ], taken=set())
    assert kept == [("my-plan", "Show the plan")]

    agent = _agent()
    catalog = apply_runtime_commands(
        {"pairs": [], "canon": {}, "commands": {}, "categories": [], "skills": {}}, agent, completion=False)
    assert catalog["categories"][-1]["name"] == "Runtime"
    assert catalog["canon"]["/my-plan"] == "/my-plan"
    assert catalog["commands"]["/my-plan"]["source"] == "runtime"
    completions = apply_runtime_commands(
        {"items": []}, agent, completion=True, text="/my")
    assert completions["items"][0]["text"] == "/my-plan"
    assert completions["items"][0]["source"] == "runtime"
    assert apply_runtime_commands({"items": []}, agent, completion=True, text="/zz")["items"] == []

    from gateway.session_commands import _runtime_command_send

    authority = SimpleNamespace(runner=SimpleNamespace(_cached_agent_for=lambda _route: agent))
    sent = _runtime_command_send(authority, SimpleNamespace(route="route"), "my-plan", "now")
    assert sent == {"type": "send", "message": "/my-plan now", "display": "/my-plan now"}
    assert _runtime_command_send(authority, SimpleNamespace(route="route"), "missing", "") is None


def test_tool_progress_is_relayed_on_the_api_run_stream():
    from gateway.platforms.api_server_runs import _make_run_event_callback
    from gateway.session_api_turn import wire_api_observers

    events = []

    class Loop:
        def call_soon_threadsafe(self, fn, event):
            fn(event)

    class Api:
        _run_statuses = {}
        _run_streams = {"run-1": SimpleNamespace(put_nowait=events.append)}

        def _set_run_status(self, *_a, **_k):
            return None

    callback = _make_run_event_callback(
        Api(), "run-1", Loop(), _api_server=SimpleNamespace(redact_sensitive_text=lambda text, force=False: text))
    callback("tool.progress", "read_file", "40%", None, tool_call_id="call-1", progress=4, total=10, percent=40)
    assert events[-1]["event"] == "tool.progress"
    assert events[-1]["tool"] == "read_file"
    assert events[-1]["tool_call_id"] == "call-1"
    assert events[-1]["percent"] == 40

    from contextlib import nullcontext

    observed = []
    agent = SimpleNamespace(
        tool_progress_callback=lambda *a, **k: observed.append((a, k)),
        status_callback=None, interim_assistant_callback=None)
    authority = SimpleNamespace(sessions={"sid": SimpleNamespace(
        event_stream=SimpleNamespace(lock=nullcontext(), execution={}))})
    authority.with_running_generation = lambda _sid, _gen, fn: fn()
    wire_api_observers(agent, (authority, "sid", 1), False)
    agent.tool_progress_callback("tool.progress", "read_file", "40%", None, tool_call_id="call-1")
    assert observed and observed[-1][0][0] == "tool.progress"


@pytest.mark.asyncio
async def test_gateway_chat_view_prints_delegated_summary(capsys):
    from hermes_cli.gateway_chat_view import GatewayChatView

    printed = {}

    class Mutations:
        async def apply(self, *_a, **_k):
            return {"status": "delegated", "summary": {
                "headline": "Native compact", "token_line": "8 -> 3", "note": "kept the plan"}}

        def acknowledge(self, *_a, **_k):
            printed["ack"] = True

    view = SimpleNamespace(
        session_id="sid", generation=1, prompts={}, mutations=Mutations(),
        client=SimpleNamespace(), _confirm_model_switch=None, _composer=None,
    )
    assert await GatewayChatView.command(view, "/compress focus") is True
    out = capsys.readouterr().out
    assert "Native compact" in out and "8 -> 3" in out and "kept the plan" in out
    assert printed["ack"] is True


@pytest.mark.asyncio
async def test_unprepared_branch_prepares_then_forks_once(runtime, monkeypatch):
    calls = []

    def fork(**kwargs):
        calls.append(kwargs["child_session_id"])
        return {"thread": kwargs["child_session_id"]}

    runtime(fork_session=fork)
    monkeypatch.setattr("gateway.session_policy.restore_policy", lambda _raw: _Policy())
    monkeypatch.setattr("gateway.session_policy.policy_scope", lambda *a, **k: _null())
    prepared_calls = []

    async def prepare_only():
        prepared_calls.append("ran")
        return {"snapshot": _snapshot(), "request_id": "branch:abc", "child": "local-child"}

    from gateway.session_mutation_fork import attach_delegated_fork

    authority = SimpleNamespace(runner=SimpleNamespace(
        _resolve_session_agent_runtime=lambda **_k: ("m", {"api_mode": "plugin_rt"})))
    updated = await attach_delegated_fork(
        authority, SimpleNamespace(session_id="sid"), SimpleNamespace(source="local", route="route"),
        SimpleNamespace(), {"payload": {}}, None, prepare_only)
    assert prepared_calls == ["ran"]
    assert calls == ["local-child"]
    assert updated["child"] == "local-child"
    assert updated["child_model_config"] == {"thread": "local-child"}


def test_delegated_compress_receipt_does_not_touch_messages(monkeypatch):
    from persistence.sqlite.authority._mutation_publish import compress_in_transaction

    monkeypatch.setattr(
        "persistence.sqlite.authority._mutation_publish.validate_prepared",
        lambda *_a, **_k: {"target": "phys", "receipt": {}, "target_revision": 1},
    )
    conn = MagicMock()
    affected, projection = compress_in_transaction(None, conn, "sid", {}, {
        "delegated": True,
        "snapshot": _snapshot(),
        "summary": {"headline": "Native", "note": "kept", "aborted": False},
        "compacted": True,
    })
    assert affected == {"sid"}
    assert projection["status"] == "delegated"
    assert projection["compacted"] is True
    assert projection["summary"]["headline"] == "Native"
    conn.execute.assert_not_called()
    conn.executemany.assert_not_called()


@pytest.mark.asyncio
async def test_prepare_compress_exact_retry_does_not_compact(runtime):
    calls = []
    runtime(compact_session=lambda *a, **k: calls.append(1) or {"compacted": True})
    from gateway.session_mutation_compress import prepare_compress

    receipt = {"status": "delegated", "summary": {"headline": "saved"}, "compacted": True}
    assert await prepare_compress(SimpleNamespace(), SimpleNamespace(), {}, receipt) is receipt
    assert calls == []


@pytest.mark.asyncio
async def test_aborted_delegated_compress_writes_no_receipt(runtime, monkeypatch):
    from gateway.session_mutations import write_mutation

    runtime(compact_session=lambda *a, **k: {"compacted": True, "aborted": True, "note": "stopped"})
    monkeypatch.setattr("gateway.session_policy.restore_policy", lambda _raw: _Policy())
    monkeypatch.setattr("gateway.session_policy.policy_scope", lambda *a, **k: _null())
    mutate = MagicMock()
    store = SimpleNamespace(
        runtime=SimpleNamespace(prepare_mutation=lambda *a, **k: SimpleNamespace(
            receipt={"policy": {}}, target="phys", target_revision=1), mutate=mutate),
        sessions=_MemorySessions(),
        messages=SimpleNamespace(read_conversation=lambda _sid: []),
    )
    monkeypatch.setattr("gateway.session_mutations.authority_persistence", lambda _a: store)
    monkeypatch.setattr("gateway.session_persistence.authority_persistence", lambda _a: store)
    authority = SimpleNamespace(
        sessions={"sid": SimpleNamespace(route="route", source="local")}, epoch=1,
        runner=SimpleNamespace(
            _resolve_session_agent_runtime=lambda **_k: ("m", {"api_mode": "plugin_rt"}),
            _cached_agent_for=lambda _route: None,
        ),
    )
    result = await write_mutation(
        authority, SimpleNamespace(session_id="sid"),
        {"operation": "compress", "request_id": "r", "expected_revision": 1, "payload": {}},
        None, principal_id="owner")
    mutate.assert_not_called()
    assert result["status"] == "aborted"
    assert result["status"] != "noop"
    assert result["summary"]["aborted"] is True
    assert result["compacted"] is False
    assert "stopped" in result["summary"]["note"]


def test_contradictory_compact_results_fail_on_every_surface(runtime, monkeypatch):
    from agent.compaction.conversation_compression import compress_context
    from agent.conversation_compression_delegated import normalize_delegated_compact_result

    cases = (
        {"compacted": True, "aborted": True, "note": "halted"},
        {"compacted": False, "aborted": True},
        {"compacted": True, "error": "boom"},
    )
    for raw in cases:
        normalized = normalize_delegated_compact_result(raw)
        assert normalized["compacted"] is False
        assert normalized["aborted"] is True
        assert normalized["failed"] is True
        assert normalized["noop"] is False
        assert normalized["summary"]["aborted"] is True
        assert normalized["summary"]["note"]

    def run_standalone(raw):
        runtime(compact_session=lambda *a, **k: raw)
        agent = _agent()
        messages = _messages()
        returned, _prompt = compress_context(agent, messages, "system", force=True)
        assert returned is messages
        assert agent.context_compressor.compression_count == 2
        assert agent.compression_summary["aborted"] is True
        assert agent.compression_summary["compacted"] is False
        unregister_delegated_runtime("plugin_rt")

    for raw in cases:
        run_standalone(raw)

    async def run_webapp(raw):
        runtime(compact_session=lambda *a, **k: raw)
        monkeypatch.setattr("gateway.session_policy.policy_scope", lambda *a, **k: _null())
        from gateway.session_mutation_compress import prepare_delegated_compress

        result = await prepare_delegated_compress(
            SimpleNamespace(
                runner=SimpleNamespace(_cached_agent_for=lambda _route: None),
                persistence=SimpleNamespace(),
            ),
            SimpleNamespace(route="route"), SimpleNamespace(preview=False, focus_topic=None),
            _snapshot(), _Policy(), {"api_mode": "plugin_rt"})
        assert result["status"] == "aborted"
        assert result["status"] != "noop"
        assert result["compacted"] is False
        assert result["summary"]["aborted"] is True
        unregister_delegated_runtime("plugin_rt")

    for raw in cases:
        asyncio.run(run_webapp(raw))

    async def run_messaging(raw):
        runtime(compact_session=lambda *a, **k: raw)
        from gateway.slash_commands_session import GatewaySessionCommandsMixin

        class Gateway:
            persistence = "store"

            def _cached_agent_for(self, _key, lockless_fallback=False):
                return None

            async def _run_in_executor_with_context(self, fn):
                return fn()

        text = await GatewaySessionCommandsMixin._compress_delegated_runtime(
            Gateway(), "key", SimpleNamespace(session_id="sid"), SimpleNamespace(focus_topic=None),
            {"api_mode": "plugin_rt"})
        assert "noop" not in text.lower()
        assert text
        if raw.get("error"):
            assert "boom" in text
        if raw.get("note"):
            assert "halted" in text
        unregister_delegated_runtime("plugin_rt")

    for raw in cases:
        asyncio.run(run_messaging(raw))


def test_forced_standalone_without_callback_refuses(runtime, monkeypatch):
    emitted = []
    monkeypatch.setattr(
        "agent.conversation_compression_delegated._emit_bypassed_attempt_telemetry",
        lambda *a, **k: emitted.append(k),
    )
    runtime()
    from agent.compaction.conversation_compression import compress_context
    from agent.conversation_compression_delegated import NATIVE_COMPACTION_ONLY

    agent = _agent()
    messages = _messages()
    returned, _prompt = compress_context(agent, messages, "system", force=True)
    assert returned is messages
    assert agent.context_compressor.compression_count == 2
    assert agent.compression_summary["aborted"] is True
    assert agent.compression_summary["compacted"] is False
    assert agent.compression_summary["error"] == "runtime_coordination_required"
    assert agent.compression_summary["headline"] == NATIVE_COMPACTION_ONLY
    assert emitted[-1]["commit_status"] == "aborted"
    assert emitted[-1]["failure_class"] == "runtime_coordination_required"

    emitted.clear()
    unregister_delegated_runtime("plugin_rt")
    runtime()
    agent = _agent()
    compress_context(agent, _messages(), "system", force=False)
    assert emitted[-1]["commit_status"] == "skipped"
    assert getattr(agent, "compression_summary", None) in (None, agent.compression_summary)


@pytest.mark.asyncio
async def test_messaging_hermes_compaction_skips_native_callback(runtime):
    calls = []
    runtime(supports_hermes_compaction=True, compact_session=lambda *a, **k: calls.append(1))
    from gateway.slash_commands_session import GatewaySessionCommandsMixin

    text = await GatewaySessionCommandsMixin._compress_delegated_runtime(
        SimpleNamespace(), "key", SimpleNamespace(session_id="sid"), SimpleNamespace(focus_topic=None),
        {"api_mode": "plugin_rt"})
    assert text is None
    assert calls == []


def test_cli_branch_closes_parent_before_switching_agent_session(runtime, monkeypatch):
    seen = []

    def close(agent):
        seen.append(getattr(agent, "session_id", None))

    runtime(close_session=close)
    monkeypatch.setattr("cli._sync_process_session_id", lambda _sid: None)
    from hermes_cli.cli_commands_mixin import CLICommandsMixin

    agent = _agent(session_id="parent-session")
    agent.reset_session_state = lambda: None
    agent._flush_messages_to_session_db = lambda *a, **k: None

    class DB:
        def get_next_title_in_lineage(self, _title):
            return "branch"

        def get_session_title(self, _sid):
            return "parent"

        def get_session(self, _sid):
            return {}

        def create_session(self, **_k):
            return None

        def append_messages_batch(self, *_a, **_k):
            return None

        def set_session_title(self, *_a, **_k):
            return None

        def end_session(self, *_a, **_k):
            return None

    cli = SimpleNamespace(
        _agent_running=False,
        conversation_history=[{"role": "user", "content": "hi"}],
        session_id="parent-session",
        model="m",
        max_turns=4,
        reasoning_config={},
        session_start=None,
        _pending_title=None,
        _resumed=False,
        agent=agent,
        _session_db=DB(),
        _new_session_id=lambda now, **_k: "child-session",
        _title_session_id=lambda: "parent-session",
    )
    CLICommandsMixin._handle_branch_command(cli, "/branch")
    assert seen == ["parent-session"]
    assert agent.session_id == "child-session"


def test_fork_patch_drops_non_serializable_values():
    from agent.delegated_runtime_fork import accept_fork_patch, fork_patch

    spec = SimpleNamespace(fork_session=lambda **_k: {"thread": object()})
    assert fork_patch(spec, parent_session_id="parent", child_session_id="child") is None
    assert accept_fork_patch({"ok": "yes", "bad": object()}) is None
    assert accept_fork_patch({1: "nope"}) is None
    assert accept_fork_patch({"thread": "child", "_branched_from": "nope"}) == {"thread": "child"}


def test_plan_update_uses_todo_schema():
    from tui_gateway.tool_progress import normalize_plan_update

    payload = normalize_plan_update(None, None, {"revision": 3, "todos": [
        {"id": "1", "content": "Ship", "status": "pending"},
        {"id": "2", "content": "", "status": "pending"},
        "not-a-todo",
        {"id": "3", "content": "Nest", "status": "nope", "parent": "1"},
    ]})
    assert payload["revision"] == 3
    assert payload["todos"] == [
        {"id": "1", "content": "Ship", "status": "pending"},
        {"id": "3", "content": "Nest", "status": "pending", "parent": "1"},
    ]
    assert normalize_plan_update(None, None, {"revision": 2, "todos": [{"content": ""}]}) is None


@pytest.mark.asyncio
async def test_discovery_refuses_unauthorized_actor_before_resident_lookup():
    from gateway.session_discovery import discover_commands
    from persistence.core.errors import AuthorityRefusal

    looked = []

    class Authority:
        profile_id = "/tmp/profile"
        sessions = {"other": SimpleNamespace(route="route", source=SimpleNamespace())}
        runner = SimpleNamespace(_cached_agent_for=lambda route: looked.append(route) or object())

        def authorize(self, _actor, _ref, _cap):
            raise AuthorityRefusal("permission_denied")

    actor = SimpleNamespace(capabilities={"session:read"}, profile_id="/tmp/profile")
    with pytest.raises(AuthorityRefusal, match="permission_denied"):
        await discover_commands(Authority(), actor, {"session_id": "other"})
    assert looked == []


@pytest.mark.asyncio
async def test_slash_exec_skill_beats_runtime_and_invalid_slugs_are_refused(runtime, monkeypatch, tmp_path):
    from gateway.session_commands import execute_command
    from persistence.core.errors import AuthorityRefusal

    runtime(list_commands=lambda agent: [
        {"name": "deploy", "description": "runtime deploy"},
        {"name": "../evil", "description": "bad"},
        {"name": "foo bar", "description": "bad"},
        {"name": "", "description": "bad"},
        {"name": "My-Plan", "description": "plan"},
    ])
    monkeypatch.setattr("gateway.session_local.authorize_local_source", lambda *_a, **_k: True)
    monkeypatch.setattr("gateway.session_history_mount.is_history_mount", lambda _live: False)
    monkeypatch.setattr("gateway.session_commands._resolve_alias", lambda name, arg: (name, arg))
    monkeypatch.setattr("gateway.session_commands._runner_command", lambda _name: None)
    monkeypatch.setattr("gateway.run._profile_runtime_scope", lambda *_a, **_k: _null())
    monkeypatch.setattr("gateway.session_commands._session_workspace", lambda *_a, **_k: _null())
    monkeypatch.setattr(
        "agent.skill_commands.get_interactive_skill_commands",
        lambda: {"/deploy": {"name": "deploy", "description": "Ship"}},
    )
    monkeypatch.setattr(
        "agent.skill_commands.build_skill_invocation_message",
        lambda key, arg, task_id=None, **_k: f"skill:{key}:{arg}",
    )
    monkeypatch.setattr("agent.skill_commands.split_stacked_skill_commands", lambda arg, interactive=True: ([], arg))
    monkeypatch.setattr("session_rules.turns.describe_skill_invocation", lambda message, separator=" ": message)
    agent = _agent()
    live = SimpleNamespace(route="route", source=SimpleNamespace())
    authority = SimpleNamespace(
        profile_id=str(tmp_path),
        sessions={"sid": live},
        runner=SimpleNamespace(_cached_agent_for=lambda _route: agent),
        authorize=lambda *_a, **_k: None,
        _require_admission_open=lambda: None,
        _handle=lambda _ref: SimpleNamespace(execution_state="idle"),
    )
    connection = SimpleNamespace(authority=authority, actor=None, subscriptions=set())

    skill = await execute_command(connection, SimpleNamespace(session_id="sid"), {"command": "/deploy now"})
    assert skill["type"] == "skill"
    assert skill["type"] != "send"
    assert skill["message"].startswith("skill:")

    sent = await execute_command(connection, SimpleNamespace(session_id="sid"), {"command": "/My-Plan now"})
    assert sent == {"type": "send", "message": "/my-plan now", "display": "/my-plan now"}

    for command in ("/../evil", "/foo bar"):
        with pytest.raises(AuthorityRefusal, match="unsupported_command"):
            await execute_command(connection, SimpleNamespace(session_id="sid"), {"command": command})


def _four_messages():
    return [
        {"role": "user", "content": "one"},
        {"role": "assistant", "content": "two"},
        {"role": "user", "content": "three"},
        {"role": "assistant", "content": "four"},
    ]


@pytest.mark.asyncio
async def test_messaging_compress_preview_does_not_compact(runtime):
    """Messaging /compress --preview must not call compact_session or rewrite the thread."""
    calls = []

    def compact(*_a, **_k):
        calls.append(1)
        return {"compacted": True}

    runtime(compact_session=compact)
    from gateway.slash_commands_session import GatewaySessionCommandsMixin
    from unittest.mock import MagicMock

    history = _four_messages()
    frozen = [dict(row) for row in history]

    class Store:
        async def get_or_create_session(self, _source):
            return SimpleNamespace(session_id="sid")

        async def load_transcript(self, _session_id):
            return history

    class Gateway(GatewaySessionCommandsMixin):
        persistence = "store"
        async_session_store = Store()

        def _session_key_for_source(self, _source):
            return "key"

        def _resolve_session_agent_runtime(self, source=None, session_key=None, record_notice=True):
            return "m", {"api_mode": "plugin_rt"}

        def _cached_agent_for(self, _key, lockless_fallback=False):
            raise AssertionError("preview must not touch the resident agent")

        async def _run_in_executor_with_context(self, fn):
            raise AssertionError("preview must not compact")

    event = MagicMock()
    event.get_command_args.return_value = "--preview"
    event.source = SimpleNamespace()
    text = await Gateway()._handle_compress_command(event)
    assert calls == []
    assert history == frozen
    assert text == (
        "Preview: delegated runtime (plugin_rt) owns native compaction; "
        "run /compress without --preview to compact its active thread."
    )
    assert "Would compress" not in text


@pytest.mark.asyncio
async def test_receipt_publication_failure_does_not_compact_twice(runtime, monkeypatch):
    """A successful native compact whose receipt commit fails must not run again."""
    from persistence.sqlite.authority._mutation_publish import DELEGATED_COMPACT_RESERVATIONS
    from gateway.session_mutations import write_mutation

    calls = []

    def compact(agent, *, session_id, persistence=None, focus_topic=None, force=True, cwd=None,
                idempotency_key=None, **_k):
        calls.append(session_id)
        return {"compacted": True, "headline": "Native"}

    runtime(compact_session=compact)
    monkeypatch.setattr("gateway.session_policy.restore_policy", lambda _raw: _Policy())
    monkeypatch.setattr("gateway.session_policy.policy_scope", lambda *a, **k: _null())
    monkeypatch.setattr("gateway.session_mutations.owner_rule", lambda: None)
    sessions = _MemorySessions()
    messages = [{"role": "user", "content": "stay"}]

    def prepare_mutation(*_a, **kwargs):
        return SimpleNamespace(receipt={"policy": {}}, target="phys", target_revision=1)

    def mutate(*_a, **_kwargs):
        raise RuntimeError("receipt publication failed")

    store = SimpleNamespace(
        runtime=SimpleNamespace(prepare_mutation=prepare_mutation, mutate=mutate),
        sessions=sessions,
        messages=messages,
    )
    monkeypatch.setattr("gateway.session_mutations.authority_persistence", lambda _a: store)
    monkeypatch.setattr("gateway.session_persistence.authority_persistence", lambda _a: store)
    authority = SimpleNamespace(
        sessions={"sid": SimpleNamespace(route="route", source="local")}, epoch=1,
        runner=SimpleNamespace(
            _resolve_session_agent_runtime=lambda **_k: ("m", {"api_mode": "plugin_rt"}),
            _cached_agent_for=lambda _route: None,
        ),
    )

    def params(request_id):
        return {"operation": "compress", "request_id": request_id, "expected_revision": 1,
                "expected_generation": 1, "payload": {}}

    with pytest.raises(RuntimeError, match="receipt publication failed"):
        await write_mutation(
            authority, SimpleNamespace(session_id="sid"), params("compress-1"), None, principal_id="owner")
    assert calls == ["phys"]
    assert sessions.configs["phys"][DELEGATED_COMPACT_RESERVATIONS] == {
        "compress-1": {"status": "pending"},
    }
    assert messages == [{"role": "user", "content": "stay"}]

    second = await write_mutation(
        authority, SimpleNamespace(session_id="sid"), params("compress-1"), None, principal_id="owner")
    assert calls == ["phys"]
    assert second["status"] == "aborted"
    assert second["compacted"] is False
    assert second["summary"]["error"] == "delegated_compact_ambiguous"
    assert second["summary"]["aborted"] is True
    assert "snapshot" not in second
    assert messages == [{"role": "user", "content": "stay"}]

    with pytest.raises(RuntimeError, match="receipt publication failed"):
        await write_mutation(
            authority, SimpleNamespace(session_id="sid"), params("compress-2"), None, principal_id="owner")
    assert calls == ["phys", "phys"]
    assert sessions.configs["phys"][DELEGATED_COMPACT_RESERVATIONS] == {
        "compress-1": {"status": "pending"},
        "compress-2": {"status": "pending"},
    }


def test_delegated_receipt_clears_only_the_matching_reservation(monkeypatch):
    import json

    from persistence.sqlite.authority._mutation_publish import (
        DELEGATED_COMPACT_PENDING, compress_in_transaction,
    )

    monkeypatch.setattr(
        "persistence.sqlite.authority._mutation_publish.validate_prepared",
        lambda *_a, **_k: {"target": "phys", "receipt": {}, "target_revision": 1},
    )
    stored = {DELEGATED_COMPACT_PENDING: {"request_id": "req-1"}, "keep": "yes"}
    sql = []

    class Conn:
        def execute(self, statement, params=()):
            sql.append(statement)
            if statement.startswith("SELECT"):
                return SimpleNamespace(fetchone=lambda: (json.dumps(stored),))
            if statement.startswith("UPDATE"):
                replacement = json.loads(params[0]) if params[0] else {}
                stored.clear()
                stored.update(replacement)
                return SimpleNamespace()
            raise AssertionError(statement)

    affected, projection = compress_in_transaction(None, Conn(), "sid", {}, {
        "delegated": True,
        "snapshot": _snapshot(),
        "request_id": "req-1",
        "summary": {"headline": "Native", "aborted": False},
        "compacted": True,
    })
    assert affected == {"sid"}
    assert projection["status"] == "delegated"
    assert DELEGATED_COMPACT_PENDING not in stored
    assert stored["keep"] == "yes"
    assert not any("messages" in statement.lower() for statement in sql)

    other = {DELEGATED_COMPACT_PENDING: {"request_id": "other"}, "keep": "yes"}

    class OtherConn:
        def execute(self, statement, params=()):
            if statement.startswith("SELECT"):
                return SimpleNamespace(fetchone=lambda: (json.dumps(other),))
            raise AssertionError("must not clear a different request")

    compress_in_transaction(None, OtherConn(), "sid", {}, {
        "delegated": True,
        "snapshot": _snapshot(),
        "request_id": "req-1",
        "summary": {"headline": "Native"},
        "compacted": True,
    })
    assert other[DELEGATED_COMPACT_PENDING]["request_id"] == "other"

    from persistence.sqlite.authority._mutation_publish import DELEGATED_COMPACT_RESERVATIONS

    both = {
        DELEGATED_COMPACT_RESERVATIONS: {
            "req-1": {"status": "pending"},
            "req-b": {"status": "pending"},
        },
        DELEGATED_COMPACT_PENDING: {"request_id": "legacy-a"},
        "keep": "yes",
    }

    class BothConn:
        def execute(self, statement, params=()):
            if statement.startswith("SELECT"):
                return SimpleNamespace(fetchone=lambda: (json.dumps(both),))
            if statement.startswith("UPDATE"):
                replacement = json.loads(params[0]) if params[0] else {}
                both.clear()
                both.update(replacement)
                return SimpleNamespace()
            raise AssertionError(statement)

    compress_in_transaction(None, BothConn(), "sid", {}, {
        "delegated": True,
        "snapshot": _snapshot(),
        "request_id": "req-1",
        "summary": {"headline": "Native"},
        "compacted": True,
    })
    assert set(both[DELEGATED_COMPACT_RESERVATIONS]) == {"req-b"}
    assert both[DELEGATED_COMPACT_RESERVATIONS]["req-b"] == {"status": "pending"}
    assert both[DELEGATED_COMPACT_PENDING]["request_id"] == "legacy-a"
    assert both["keep"] == "yes"


def _compress_params(request_id):
    return {"operation": "compress", "request_id": request_id, "expected_revision": 1,
            "expected_generation": 1, "payload": {}}


def _wire_compress_store(monkeypatch, sessions, mutate):
    monkeypatch.setattr("gateway.session_policy.restore_policy", lambda _raw: _Policy())
    monkeypatch.setattr("gateway.session_policy.policy_scope", lambda *a, **k: _null())
    monkeypatch.setattr("gateway.session_mutations.owner_rule", lambda: None)
    store = SimpleNamespace(
        runtime=SimpleNamespace(
            prepare_mutation=lambda *_a, **_k: SimpleNamespace(
                receipt={"policy": {}}, target="phys", target_revision=1),
            mutate=mutate,
        ),
        sessions=sessions,
        messages=[{"role": "user", "content": "stay"}],
    )
    monkeypatch.setattr("gateway.session_mutations.authority_persistence", lambda _a: store)
    monkeypatch.setattr("gateway.session_persistence.authority_persistence", lambda _a: store)
    authority = SimpleNamespace(
        sessions={"sid": SimpleNamespace(
            compression_count=1, route="route", source="local",
            event_stream=SimpleNamespace(publish=lambda *_a, **_k: None),
        )},
        epoch=1,
        runner=SimpleNamespace(
            _resolve_session_agent_runtime=lambda **_k: ("m", {"api_mode": "plugin_rt"}),
            _cached_agent_for=lambda _route: None,
        ),
    )
    return authority


class _ModelConfigConn:
    """SQL stand-in that reads and writes the in-memory reservation ledger."""

    def __init__(self, sessions, session_id="phys"):
        self.sessions = sessions
        self.session_id = session_id

    def execute(self, statement, params=()):
        import json

        if statement.startswith("SELECT"):
            config = self.sessions.configs.get(self.session_id)
            payload = json.dumps(config) if config else None
            return SimpleNamespace(fetchone=lambda: (payload,))
        if statement.startswith("UPDATE"):
            replacement = json.loads(params[0]) if params[0] else {}
            self.sessions.configs[self.session_id] = replacement
            return SimpleNamespace()
        raise AssertionError(statement)


@pytest.mark.asyncio
async def test_later_receipt_does_not_reopen_an_ambiguous_request(runtime, monkeypatch):
    """A succeeds externally, A's receipt fails, B commits, then A is retried.

    A's compact_session must still have run only once.
    """
    from persistence.authority.runtime import MutationOutcome
    from persistence.sqlite.authority._mutation_publish import (
        DELEGATED_COMPACT_RESERVATIONS, compress_in_transaction,
    )
    from gateway.session_mutations import write_mutation

    calls = []

    def compact(agent, *, session_id, persistence=None, focus_topic=None, force=True, cwd=None,
                idempotency_key=None, **_k):
        calls.append(idempotency_key)
        return {"compacted": True, "headline": "Native"}

    runtime(compact_session=compact)
    monkeypatch.setattr(
        "persistence.sqlite.authority._mutation_publish.validate_prepared",
        lambda *_a, **_k: {"target": "phys", "receipt": {}, "target_revision": 1},
    )
    sessions = _MemorySessions()

    def mutate(*_a, **kwargs):
        request_id = kwargs["request_id"]
        if request_id == "req-a":
            raise RuntimeError("receipt publication failed")
        _affected, receipt = compress_in_transaction(None, _ModelConfigConn(sessions), "sid", {}, {
            "delegated": True,
            "request_id": request_id,
            "summary": {"headline": "Native"},
            "compacted": True,
        })
        return MutationOutcome(result={
            "session_id": "sid", "revision": 2, "execution_generation": 1,
            "operation": "compress", **receipt,
        }, replayed=False, gone=None)

    authority = _wire_compress_store(monkeypatch, sessions, mutate)
    ref = SimpleNamespace(session_id="sid")

    with pytest.raises(RuntimeError, match="receipt publication failed"):
        await write_mutation(authority, ref, _compress_params("req-a"), None, principal_id="owner")
    assert calls == ["req-a"]
    assert "req-a" in sessions.configs["phys"][DELEGATED_COMPACT_RESERVATIONS]

    committed = await write_mutation(
        authority, ref, _compress_params("req-b"), None, principal_id="owner")
    assert committed["status"] == "delegated"
    assert committed["target_session_id"] == "phys"
    assert committed["previous_target_session_id"] == "phys"
    assert calls == ["req-a", "req-b"]
    assert set(sessions.configs["phys"][DELEGATED_COMPACT_RESERVATIONS]) == {"req-a"}

    retried = await write_mutation(
        authority, ref, _compress_params("req-a"), None, principal_id="owner")
    assert calls == ["req-a", "req-b"]
    assert calls.count("req-a") == 1
    assert retried["status"] == "aborted"
    assert retried["summary"]["error"] == "delegated_compact_ambiguous"
    assert retried["summary"]["aborted"] is True
    assert retried["compacted"] is False


@pytest.mark.asyncio
async def test_callback_exception_retains_reservation(runtime, monkeypatch):
    """An external effect followed by an exception must not run again on retry."""
    from persistence.sqlite.authority._mutation_publish import DELEGATED_COMPACT_RESERVATIONS
    from gateway.session_mutations import write_mutation

    effects = {"native": 0}

    def compact(*_a, **_k):
        effects["native"] += 1
        raise RuntimeError("response timeout after remote commit")

    runtime(compact_session=compact)
    sessions = _MemorySessions()

    def mutate(*_a, **_k):
        raise AssertionError("unknown outcome must not commit a receipt")

    authority = _wire_compress_store(monkeypatch, sessions, mutate)
    ref = SimpleNamespace(session_id="sid")
    first = await write_mutation(
        authority, ref, _compress_params("req-a"), None, principal_id="owner")
    assert effects["native"] == 1
    assert first["status"] == "aborted"
    assert first["error"] == "delegated_compact_ambiguous"
    assert "may have taken effect" in first["summary"]["headline"]
    assert sessions.configs["phys"][DELEGATED_COMPACT_RESERVATIONS]["req-a"]["status"] == "pending"

    retried = await write_mutation(
        authority, ref, _compress_params("req-a"), None, principal_id="owner")
    assert effects["native"] == 1
    assert retried["status"] == "aborted"
    assert retried["summary"]["error"] == "delegated_compact_ambiguous"
    assert retried["summary"]["aborted"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("raw", [
    {"compacted": True, "error": "timeout"},
    {"unexpected": True},
    "not-a-dict",
])
async def test_ambiguous_callback_result_is_not_retried(runtime, monkeypatch, raw):
    """A malformed or ambiguous callback result keeps the reservation."""
    from persistence.sqlite.authority._mutation_publish import DELEGATED_COMPACT_RESERVATIONS
    from gateway.session_mutations import write_mutation

    effects = {"native": 0}

    def compact(*_a, **_k):
        effects["native"] += 1
        return raw

    runtime(compact_session=compact)
    sessions = _MemorySessions()

    def mutate(*_a, **_k):
        raise AssertionError("ambiguous outcome must not commit a receipt")

    authority = _wire_compress_store(monkeypatch, sessions, mutate)
    ref = SimpleNamespace(session_id="sid")
    await write_mutation(authority, ref, _compress_params("req-a"), None, principal_id="owner")
    assert effects["native"] == 1
    assert "req-a" in sessions.configs["phys"][DELEGATED_COMPACT_RESERVATIONS]

    retried = await write_mutation(
        authority, ref, _compress_params("req-a"), None, principal_id="owner")
    assert effects["native"] == 1
    assert retried["status"] == "aborted"
    assert retried["summary"]["error"] == "delegated_compact_ambiguous"


@pytest.mark.asyncio
async def test_explicit_noop_clears_only_that_request(runtime, monkeypatch):
    """A positive noop releases its own id and leaves every other fence in place."""
    from persistence.sqlite.authority._mutation_publish import DELEGATED_COMPACT_RESERVATIONS
    from gateway.session_mutations import write_mutation

    effects = {"native": 0}
    sessions = _MemorySessions()
    sessions.configs["phys"] = {
        DELEGATED_COMPACT_RESERVATIONS: {"req-a": {"status": "pending"}},
        "keep": "yes",
    }

    def compact(*_a, **_k):
        effects["native"] += 1
        return {"noop": True}

    runtime(compact_session=compact)

    def mutate(*_a, **_k):
        raise AssertionError("a noop must not commit a receipt")

    authority = _wire_compress_store(monkeypatch, sessions, mutate)
    ref = SimpleNamespace(session_id="sid")
    first = await write_mutation(
        authority, ref, _compress_params("req-b"), None, principal_id="owner")
    assert effects["native"] == 1
    assert first["status"] == "noop"
    ledger = sessions.configs["phys"][DELEGATED_COMPACT_RESERVATIONS]
    assert set(ledger) == {"req-a"}
    assert sessions.configs["phys"]["keep"] == "yes"

    again = await write_mutation(
        authority, ref, _compress_params("req-b"), None, principal_id="owner")
    assert effects["native"] == 2
    assert again["status"] == "noop"
    blocked = await write_mutation(
        authority, ref, _compress_params("req-a"), None, principal_id="owner")
    assert effects["native"] == 2
    assert blocked["summary"]["error"] == "delegated_compact_ambiguous"


@pytest.mark.asyncio
async def test_legacy_pending_slot_survives_a_later_receipt(runtime, monkeypatch):
    """A leftover single-slot reservation still fences its request after B commits."""
    from persistence.authority.runtime import MutationOutcome
    from persistence.sqlite.authority._mutation_publish import (
        DELEGATED_COMPACT_PENDING, compress_in_transaction, delegated_compact_ledger,
    )
    from gateway.session_mutations import write_mutation

    calls = []

    def compact(*_a, idempotency_key=None, **_k):
        calls.append(idempotency_key)
        return {"compacted": True, "headline": "Native"}

    runtime(compact_session=compact)
    monkeypatch.setattr(
        "persistence.sqlite.authority._mutation_publish.validate_prepared",
        lambda *_a, **_k: {"target": "phys", "receipt": {}, "target_revision": 1},
    )
    sessions = _MemorySessions()
    sessions.configs["phys"] = {
        DELEGATED_COMPACT_PENDING: {"request_id": "req-a"},
        "keep": "yes",
    }

    def mutate(*_a, **kwargs):
        request_id = kwargs["request_id"]
        if request_id == "req-a":
            raise AssertionError("legacy reservation must not reach the receipt")
        _affected, receipt = compress_in_transaction(None, _ModelConfigConn(sessions), "sid", {}, {
            "delegated": True,
            "request_id": request_id,
            "summary": {"headline": "Native"},
            "compacted": True,
        })
        return MutationOutcome(result={
            "session_id": "sid", "revision": 2, "execution_generation": 1,
            "operation": "compress", **receipt,
        }, replayed=False, gone=None)

    authority = _wire_compress_store(monkeypatch, sessions, mutate)
    ref = SimpleNamespace(session_id="sid")
    blocked = await write_mutation(
        authority, ref, _compress_params("req-a"), None, principal_id="owner")
    assert calls == []
    assert blocked["summary"]["error"] == "delegated_compact_ambiguous"

    committed = await write_mutation(
        authority, ref, _compress_params("req-b"), None, principal_id="owner")
    assert committed["status"] == "delegated"
    assert committed["target_session_id"] == "phys"
    assert committed["previous_target_session_id"] == "phys"
    assert calls == ["req-b"]
    assert "req-a" in delegated_compact_ledger(sessions.configs["phys"])
    assert "req-b" not in delegated_compact_ledger(sessions.configs["phys"])
    assert sessions.configs["phys"]["keep"] == "yes"

    retried = await write_mutation(
        authority, ref, _compress_params("req-a"), None, principal_id="owner")
    assert calls == ["req-b"]
    assert retried["status"] == "aborted"
    assert retried["summary"]["error"] == "delegated_compact_ambiguous"


@pytest.mark.asyncio
async def test_messaging_minimal_success_is_not_native_only(runtime):
    runtime(compact_session=lambda *a, **k: {"compacted": True})
    from agent.conversation_compression_delegated import NATIVE_COMPACTION_ONLY
    from gateway.slash_commands_session import GatewaySessionCommandsMixin

    class Gateway:
        persistence = "store"

        def _cached_agent_for(self, _key, lockless_fallback=False):
            return None

        async def _run_in_executor_with_context(self, fn):
            return fn()

    text = await GatewaySessionCommandsMixin._compress_delegated_runtime(
        Gateway(), "key", SimpleNamespace(session_id="sid"),
        SimpleNamespace(focus_topic=None, preview=False), {"api_mode": "plugin_rt"})
    assert text == "Context compacted."
    assert text != NATIVE_COMPACTION_ONLY
    assert NATIVE_COMPACTION_ONLY not in text


def _nested(depth):
    node = {"leaf": 1}
    for _ in range(depth - 1):
        node = {"a": node}
    return node


def test_malformed_fork_patch_is_dropped_and_cli_branch_still_succeeds(runtime, monkeypatch):
    from agent.delegated_runtime import unregister_delegated_runtime
    from agent.delegated_runtime_fork import accept_fork_patch, fork_patch
    from hermes_cli.cli_commands_mixin import CLICommandsMixin

    monkeypatch.setattr("cli._sync_process_session_id", lambda _sid: None)
    cases = (
        {"a": {1: "x"}},
        {"a": float("nan")},
        {"a": float("inf")},
        _nested(500),
    )
    for patch in cases:
        assert accept_fork_patch(patch) is None
        spec = SimpleNamespace(fork_session=lambda patch=patch, **_k: patch)
        assert fork_patch(spec, parent_session_id="parent", child_session_id="child") is None

        created = {}

        def fork(patch=patch, **_k):
            return patch

        installed = runtime(fork_session=fork)
        try:
            agent = _agent(session_id="parent-session")
            agent.reset_session_state = lambda: None
            agent._flush_messages_to_session_db = lambda *a, **k: None

            class DB:
                def get_next_title_in_lineage(self, _title):
                    return "branch"

                def get_session_title(self, _sid):
                    return "parent"

                def get_session(self, _sid):
                    return {}

                def create_session(self, **kwargs):
                    created["model_config"] = kwargs.get("model_config")
                    created["session_id"] = kwargs.get("session_id")

                def append_messages_batch(self, *_a, **_k):
                    return None

                def set_session_title(self, *_a, **_k):
                    return None

                def end_session(self, *_a, **_k):
                    return None

            cli = SimpleNamespace(
                _agent_running=False,
                conversation_history=[{"role": "user", "content": "hi"}],
                session_id="parent-session",
                model="m",
                max_turns=4,
                reasoning_config={},
                session_start=None,
                _pending_title=None,
                _resumed=False,
                agent=agent,
                _session_db=DB(),
                _new_session_id=lambda now, **_k: "child-session",
                _title_session_id=lambda: "parent-session",
            )
            CLICommandsMixin._handle_branch_command(cli, "/branch")
            assert created["session_id"] == "child-session"
            assert agent.session_id == "child-session"
            config = created["model_config"]
            assert config["_branched_from"] == "parent-session"
            assert "a" not in config
            assert "leaf" not in config
        finally:
            unregister_delegated_runtime("plugin_rt", expected=installed)


def _close_holders(holders):
    for holder in holders:
        holder.close()


def _open_independent_stores(tmp_path):
    """Two SQLite stores, two writer connections, one state.db file."""
    from persistence import ProfileScope
    from persistence.conversation.sessions import NewSession
    from persistence.sqlite import SQLiteBackend
    from persistence.sqlite._holder import StoreHolder

    home = tmp_path / "profile"
    home.mkdir()
    scope = ProfileScope(profile_dir=home, name="compact-race")
    holders = [StoreHolder(home / "state.db"), StoreHolder(home / "state.db")]
    stores = [
        SQLiteBackend.lending(scope.hermes_home_key, holder).open(scope)
        for holder in holders
    ]
    # A shared holder would serialize writers in-process and hide a lost update.
    assert stores[0].holder() is not stores[1].holder()
    assert stores[0].holder()._conn is not stores[1].holder()._conn
    stores[0].sessions.create(NewSession(
        session_id="sid", source="cli", model_config={"keep": "yes"},
    ))
    return stores[0], stores[1], "sid", holders


def _stored_config(store, session_id):
    import json

    with store.holder()._read_ctx() as conn:
        row = conn.execute(
            "SELECT model_config FROM sessions WHERE id=?", (session_id,),
        ).fetchone()
    if row is None or row[0] in (None, ""):
        return {}
    return json.loads(row[0])


def test_concurrent_sqlite_reservations_preserve_every_request_id(tmp_path):
    """Distinct claims, plus a same-id race, across independent connections."""
    import threading

    from persistence.sqlite.authority._mutation_publish import (
        DELEGATED_COMPACT_RESERVATIONS, reserve_delegated_compact,
    )

    store1, store2, sid, holders = _open_independent_stores(tmp_path)
    barrier = threading.Barrier(5)
    outcomes = {}
    errors = []

    def reserve(store, request_id, label):
        try:
            barrier.wait(5)
            outcomes[label] = reserve_delegated_compact(store, sid, request_id)
        except Exception as exc:
            errors.append((label, repr(exc)))

    threads = [
        threading.Thread(target=reserve, args=(store1, "A", "a1")),
        threading.Thread(target=reserve, args=(store2, "A", "a2")),
        threading.Thread(target=reserve, args=(store1, "B", "b")),
        threading.Thread(target=reserve, args=(store2, "C", "c")),
        threading.Thread(target=reserve, args=(store1, "D", "d")),
    ]
    try:
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(20)
        assert not any(thread.is_alive() for thread in threads)
        assert not errors, errors
        assert {outcomes["a1"], outcomes["a2"]} == {True, False}
        assert outcomes["b"] is True and outcomes["c"] is True and outcomes["d"] is True
        config = _stored_config(store2, sid)
        assert set(config[DELEGATED_COMPACT_RESERVATIONS]) == {"A", "B", "C", "D"}
        assert all(
            config[DELEGATED_COMPACT_RESERVATIONS][key]["status"] == "pending"
            for key in ("A", "B", "C", "D")
        )
        assert config["keep"] == "yes"
    finally:
        _close_holders(holders)


def test_concurrent_clear_preserves_a_reservation_from_another_connection(tmp_path):
    """Confirmed-noop removal must not erase a claim written on another connection."""
    import threading

    from persistence.sqlite.authority._mutation_publish import (
        DELEGATED_COMPACT_RESERVATIONS,
        clear_delegated_compact_reservation,
        reserve_delegated_compact,
    )

    store1, store2, sid, holders = _open_independent_stores(tmp_path)
    try:
        assert reserve_delegated_compact(store1, sid, "A") is True
        assert reserve_delegated_compact(store1, sid, "C") is True
        barrier = threading.Barrier(2)
        outcomes = {}
        errors = []

        def run(label, fn):
            try:
                barrier.wait(5)
                outcomes[label] = fn()
            except Exception as exc:
                errors.append((label, repr(exc)))

        threads = [
            threading.Thread(
                target=run,
                args=("clear", lambda: clear_delegated_compact_reservation(store1, sid, "A")),
            ),
            threading.Thread(
                target=run,
                args=("reserve", lambda: reserve_delegated_compact(store2, sid, "B")),
            ),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(20)
        assert not any(thread.is_alive() for thread in threads)
        assert not errors, errors
        assert outcomes["clear"] is True and outcomes["reserve"] is True
        ledger = _stored_config(store2, sid)[DELEGATED_COMPACT_RESERVATIONS]
        assert "A" not in ledger
        assert ledger["B"]["status"] == "pending"
        assert ledger["C"]["status"] == "pending"
        assert _stored_config(store1, sid)["keep"] == "yes"
    finally:
        _close_holders(holders)


def test_reservation_claim_reads_inside_begin_immediate(tmp_path):
    """A claim waiting on another connection's write lock must see that write."""
    import json
    import threading
    import time

    from persistence.sqlite.authority._mutation_publish import (
        DELEGATED_COMPACT_RESERVATIONS, reserve_delegated_compact,
    )

    store1, store2, sid, holders = _open_independent_stores(tmp_path)
    started = threading.Event()
    release = threading.Event()
    calling = threading.Event()
    finished = threading.Event()
    result = {}
    errors = []

    def hold(conn):
        row = conn.execute(
            "SELECT model_config FROM sessions WHERE id=?", (sid,),
        ).fetchone()
        config = json.loads(row[0])
        config[DELEGATED_COMPACT_RESERVATIONS] = {"A": {"status": "pending"}}
        conn.execute(
            "UPDATE sessions SET model_config=? WHERE id=?",
            (json.dumps(config), sid),
        )
        started.set()
        assert release.wait(10)

    def claim():
        try:
            assert started.wait(10)
            calling.set()
            result["ok"] = reserve_delegated_compact(store2, sid, "B")
        except Exception as exc:
            errors.append(repr(exc))
        finally:
            finished.set()

    holder_thread = threading.Thread(target=lambda: store1.holder()._execute_write(hold))
    claim_thread = threading.Thread(target=claim)
    try:
        holder_thread.start()
        claim_thread.start()
        assert calling.wait(10)
        # The claim must still be inside BEGIN IMMEDIATE, not finished, while the other connection holds the write lock.
        time.sleep(0.3)  # health: allow HX013 -- the wait is the proof the other writer is still blocked
        assert not finished.is_set()
        release.set()
        assert finished.wait(10)
        holder_thread.join(10)
        claim_thread.join(10)
        assert not errors, errors
        assert result["ok"] is True
        config = _stored_config(store2, sid)
        assert set(config[DELEGATED_COMPACT_RESERVATIONS]) == {"A", "B"}
        assert config["keep"] == "yes"
    finally:
        release.set()
        holder_thread.join(10)
        claim_thread.join(10)
        _close_holders(holders)


def test_gateway_reservation_helpers_are_transactional(monkeypatch):
    seen = []

    def reserve(store, session_id, request_id):
        seen.append(("reserve", session_id, request_id))
        return True

    def clear(store, session_id, request_id):
        seen.append(("clear", session_id, request_id))
        return True

    monkeypatch.setattr(
        "persistence.sqlite.authority._mutation_publish.reserve_delegated_compact", reserve)
    monkeypatch.setattr(
        "persistence.sqlite.authority._mutation_publish.clear_delegated_compact_reservation",
        clear,
    )
    from gateway.session_mutation_compress import (
        _clear_delegated_compact_reservation, _reserve_delegated_compact,
    )

    assert _reserve_delegated_compact(object(), "sid", "req") is True
    _clear_delegated_compact_reservation(object(), "sid", "req")
    assert seen == [("reserve", "sid", "req"), ("clear", "sid", "req")]
