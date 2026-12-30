"""Delegated runtimes deliver opted-in one-shot intercom context and confirm it once.

Delegated threads (hermes-agy / codex_app_server) bypass the generic API request loop. They must
still carry a pre_llm_call hook's one-shot handover when it sets ``deliver_to_delegated`` (intercom
held notes and keyed-queue bodies), keep generic per-turn plugin context off the thread, and confirm
offered notes via ``post_llm_call`` (carrying ``api_call_count`` > 0 without an unpaired post-turn
``pre_api_request``). Failed-before-model turns, fallback activations and detached forks must not confirm.
"""

from __future__ import annotations

import os
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from agent.conversation_loop import _delegated_runtime_turn
from agent.delegated_runtime import (
    DelegatedRuntimeSpec,
    get_delegated_runtime,
    register_delegated_runtime,
    unregister_delegated_runtime,
)
from agent.turn_context import _collect_pre_llm_call_context, _stamp_turn_user_row
from plugins.intercom import passive as intercom_passive
from plugins.intercom import record as intercom_record


MODE = "test_delegated_intercom"
TARGET = "delegated-target"
SENDER = "delegated-sender"
GENERIC_CONTEXT = "[Recalled memory] something generic"


class _Ctx:
    """Minimal plugin context for the passive handover's frame/user-name reads."""

    def get_config(self, key: str, default: Any = None) -> Any:
        return {"user_name": "Sam"}.get(key, default)


class _Agent(SimpleNamespace):
    """Weak-referenceable agent stand-in (delegated leases need a weakref)."""


class _Hooks:
    """In-process lifecycle hook registry patched over ``hermes_cli.lifecycle``."""

    def __init__(self) -> None:
        self.registered: dict[str, list[Any]] = {}
        self.events: list[str] = []
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def add(self, name: str, fn: Any) -> None:
        self.registered.setdefault(name, []).append(fn)

    def has_hook(self, name: str) -> bool:
        return bool(self.registered.get(name))

    def invoke_hook(self, name: str, **kwargs: Any) -> list[Any]:
        self.events.append(name)
        self.calls.append((name, dict(kwargs)))
        results: list[Any] = []
        for fn in self.registered.get(name, []):
            value = fn(**kwargs)
            if value is not None:
                results.append(value)
        return results


def _write_config(home: Path) -> None:
    (home / "config.yaml").write_text(
        "plugins:\n  enabled: [intercom]\n  entries:\n    intercom:\n"
        "      allow_gateway_injection: true\n      settings: {}\n",
        encoding="utf-8",
    )


@pytest.fixture()
def intercom_env(monkeypatch: pytest.MonkeyPatch):
    """Real intercom passive hooks wired into a fake lifecycle registry and temp state DB."""
    home = Path(os.environ["HERMES_HOME"])
    _write_config(home)

    from hermes_state import SessionDB

    db = SessionDB()
    try:
        db.create_session(TARGET, source="tui")
        db.set_session_title(TARGET, "Reviewer")
        db.create_session(SENDER, source="cli")
    finally:
        db.close()

    hooks = _Hooks()
    hooks.add("pre_llm_call", intercom_passive.on_pre_llm_call)
    hooks.add("pre_api_request", intercom_passive.on_pre_api_request)
    hooks.add("post_llm_call", intercom_passive.on_post_llm_call)

    from hermes_cli import lifecycle

    monkeypatch.setattr(lifecycle, "invoke_hook", hooks.invoke_hook)
    monkeypatch.setattr(lifecycle, "has_hook", hooks.has_hook)
    monkeypatch.setattr(intercom_passive, "_ctx", {"ctx": _Ctx()})
    monkeypatch.setattr(intercom_passive, "_offered", {})
    monkeypatch.setattr(intercom_passive, "_owner_instance", lambda: "inst-test")
    return SimpleNamespace(hooks=hooks, home=home)


@pytest.fixture()
def install_spec():
    """Register a test delegated runtime spec and always unregister it afterwards."""
    specs: list[DelegatedRuntimeSpec] = []

    def _install(run_turn, activate_fallback=None) -> DelegatedRuntimeSpec:
        unregister_delegated_runtime(MODE)
        spec = DelegatedRuntimeSpec(
            api_mode=MODE, run_turn=run_turn, activate_fallback=activate_fallback
        )
        register_delegated_runtime(spec)
        specs.append(spec)
        return spec

    yield _install
    for spec in specs:
        unregister_delegated_runtime(spec.api_mode, expected=spec)


def _agent(api_mode: str = MODE, **overrides: Any) -> _Agent:
    base: dict[str, Any] = dict(
        session_id=TARGET,
        model="test/model",
        provider="test-provider",
        base_url="https://example.invalid/v1",
        platform="cli",
        api_mode=api_mode,
        _persist_disabled=False,
        session_cwd=None,
        _session_db=None,
        _current_turn_message_uid=None,
        _persist_user_message_override=None,
        _last_compaction_in_place=False,
    )
    base.update(overrides)
    return _Agent(**base)


def _state(**overrides: Any) -> SimpleNamespace:
    base = dict(
        user_message="hi",
        original_user_message="hi",
        messages=[{"role": "user", "content": "hi"}],
        effective_task_id="task-1",
        _should_review_memory=False,
        turn_id="turn-1",
        api_call_count=0,
        active_system_prompt="sys",
    )
    base.update(overrides)
    return SimpleNamespace(**base)


def _insert_note(
    body: str,
    *,
    target: str = TARGET,
    requested: str = intercom_record.PASSIVE,
    key: str | None = None,
    wake_admission: str | None = None,
    wake_instance: str | None = None,
) -> str:
    message_id = f"msg-{uuid.uuid4().hex[:10]}"
    intercom_record.insert_note(
        message_id,
        lineage=[target],
        kind="message",
        sender_label="Sender Chat",
        sender_source="cli",
        sender_session_id=SENDER,
        address=target,
        body=body,
        reply_mode="none",
        requested=requested,
        target_session_id=target,
        target_title="Reviewer",
        sender_chat_scope="local",
        target_chat_scope="local",
        note_key=key,
        wake_admission=wake_admission,
        wake_instance=wake_instance,
    )
    return message_id


def _collect(agent: Any, hooks: _Hooks, *, turn_id: str = "turn-1") -> tuple[str, str]:
    """Run the real pre_llm_call collection (with a generic hook also registered) like the prologue."""
    had_generic = hooks.registered.get("pre_llm_call")
    hooks.add("pre_llm_call", lambda **_kw: {"context": GENERIC_CONTEXT})
    try:
        delegated_parts: list[str] = []
        plugin_context = _collect_pre_llm_call_context(
            agent,
            effective_task_id="task-1",
            turn_id=turn_id,
            original_user_message="hi",
            messages=[{"role": "user", "content": "hi"}],
            conversation_history=None,
            delegated_parts=delegated_parts,
        )
    finally:
        if had_generic is None:
            hooks.registered.pop("pre_llm_call", None)
        else:
            hooks.registered["pre_llm_call"] = had_generic
    return plugin_context, "\n\n".join(delegated_parts)


def test_delegated_text_turn_receives_held_notes_and_keyed_queue_then_confirms(
    intercom_env, install_spec
) -> None:
    hooks = intercom_env.hooks
    held_id = _insert_note("build state: verifying G3")
    queue_id = _insert_note(
        "queued status body",
        requested=intercom_record.QUEUE,
        key="build-state",
        wake_admission="adm-1",
        wake_instance="dead-instance",
    )
    agent = _agent()
    plugin_context, delegated_context = _collect(agent, hooks)
    assert "build state: verifying G3" in delegated_context
    assert "queued status body" in delegated_context
    assert GENERIC_CONTEXT in plugin_context
    assert GENERIC_CONTEXT not in delegated_context

    sent: dict[str, Any] = {}

    def run_turn(_agent_arg: Any, **kwargs: Any) -> dict[str, Any]:
        sent.update(kwargs)
        return {
            "final_response": "ok",
            "messages": list(kwargs["messages"]) + [{"role": "assistant", "content": "ok"}],
            "api_calls": 1,
            "completed": True,
        }

    spec = install_spec(run_turn)
    state = _state(
        _plugin_user_context=plugin_context,
        _delegated_user_context=delegated_context,
        _spoken_reply_note="",
    )
    result = _delegated_runtime_turn(agent, state, spec)
    assert result is not None and result["completed"] is True
    assert "build state: verifying G3" in sent["user_message"]
    assert "queued status body" in sent["user_message"]
    assert GENERIC_CONTEXT not in sent["user_message"]
    assert sent["original_user_message"] == "hi"
    assert hooks.events == ["pre_llm_call", "post_llm_call"]
    assert hooks.calls[-1][1]["api_call_count"] == 1
    assert intercom_record.get(held_id)["result"] == "delivered"
    assert intercom_record.get(queue_id)["result"] == "delivered"

    # The next turn gets no re-offer of the confirmed notes.
    _plugin_next, delegated_next = _collect(agent, hooks, turn_id="turn-2")
    assert delegated_next == ""
    assert "build state: verifying G3" not in _plugin_next
    assert "queued status body" not in _plugin_next


def test_generic_hook_context_without_opt_in_stays_off_delegated_text_and_multimodal_turns(
    intercom_env, install_spec
) -> None:
    hooks = intercom_env.hooks
    text_note_id = _insert_note("held text note")
    agent = _agent()
    plugin_context, delegated_context = _collect(agent, hooks)

    sent: dict[str, Any] = {}

    def run_turn(_agent_arg: Any, **kwargs: Any) -> dict[str, Any]:
        sent.update(kwargs)
        return {
            "final_response": "ok",
            "messages": list(kwargs["messages"]) + [{"role": "assistant", "content": "ok"}],
            "api_calls": 1,
            "completed": True,
        }

    spec = install_spec(run_turn)

    # Text turn: only the opted-in context (not the generic hook text) rides the input.
    state = _state(
        _plugin_user_context=plugin_context,
        _delegated_user_context=delegated_context,
    )
    _delegated_runtime_turn(agent, state, spec)
    assert "held text note" in sent["user_message"]
    assert GENERIC_CONTEXT not in sent["user_message"]
    assert intercom_record.get(text_note_id)["result"] == "delivered"

    # Multimodal turn: list content takes the opted-in context as a part, never generic
    # pre_llm_call context or memory prefetch.
    mm_note_id = _insert_note("held multimodal note")
    plugin_context, delegated_context = _collect(agent, hooks, turn_id="turn-mm")
    image = {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}
    row = {"role": "user", "content": [{"type": "text", "text": "look"}, image]}
    _stamp_turn_user_row(
        agent,
        [row],
        0,
        "MEMORY PREFETCH SHOULD STAY OFF",
        plugin_context,
        None,
        "look",
        preflight_compressed=False,
        delegated_user_context=delegated_context,
    )
    texts = [part.get("text", "") for part in row["content"] if part.get("type") == "text"]
    joined = "\n".join(texts)
    assert "held multimodal note" in joined
    assert GENERIC_CONTEXT not in joined
    assert "MEMORY PREFETCH SHOULD STAY OFF" not in joined

    mm_state = _state(
        user_message=row["content"],
        original_user_message="look",
        messages=[row],
        turn_id="turn-mm",
        _plugin_user_context=plugin_context,
        _delegated_user_context=delegated_context,
    )
    _delegated_runtime_turn(agent, mm_state, spec)
    assert "pre_api_request" not in hooks.events
    assert "post_llm_call" in hooks.events
    assert intercom_record.get(mm_note_id)["result"] == "delivered"
    # Next turn finds no held notes.
    _, delegated_next = _collect(agent, hooks, turn_id="turn-mm-2")
    assert delegated_next == ""


def test_fallback_activation_does_not_confirm_in_delegated_epilogue(
    intercom_env, install_spec, monkeypatch: pytest.MonkeyPatch
) -> None:
    hooks = intercom_env.hooks
    note_id = _insert_note("held during fallback")
    agent = _agent()
    plugin_context, delegated_context = _collect(agent, hooks)
    import agent.conversation_loop as cl

    monkeypatch.setattr(cl, "_sync_failover_system_message", lambda _a, _m, active: active)

    def run_turn(_agent_arg: Any, **_kwargs: Any) -> dict[str, Any]:
        return {"final_response": "x", "messages": [], "api_calls": 1, "completed": True}

    spec = install_spec(run_turn, activate_fallback=lambda _a, _r: True)
    state = _state(
        _plugin_user_context=plugin_context,
        _delegated_user_context=delegated_context,
    )
    assert _delegated_runtime_turn(agent, state, spec) is None
    assert hooks.events == ["pre_llm_call"]
    assert intercom_record.get(note_id)["result"] == "pending"


@pytest.mark.parametrize(
    "result",
    [
        pytest.param(None, id="run_turn-raises"),
        pytest.param(
            {
                "final_response": "Codex app-server turn failed: startup",
                "messages": [],
                "api_calls": 0,
                "completed": False,
                "error": "startup",
            },
            id="failed-before-model",
        ),
        pytest.param(
            {
                "final_response": "agy refused this turn",
                "messages": [],
                "api_calls": 0,
                "completed": False,
                "error": "caller_kind_refused:oneshot",
            },
            id="refused-before-model",
        ),
    ],
)
def test_turn_that_never_reached_model_keeps_notes_held(
    intercom_env, install_spec, result: Any
) -> None:
    hooks = intercom_env.hooks
    note_id = _insert_note("held for retry")
    agent = _agent()
    plugin_context, delegated_context = _collect(agent, hooks)

    def run_turn(_agent_arg: Any, **_kwargs: Any) -> dict[str, Any]:
        if result is None:
            raise RuntimeError("turn failed")
        return result

    spec = install_spec(run_turn)
    state = _state(
        _plugin_user_context=plugin_context,
        _delegated_user_context=delegated_context,
    )
    if result is None:
        with pytest.raises(RuntimeError, match="turn failed"):
            _delegated_runtime_turn(agent, state, spec)
        assert hooks.events == ["pre_llm_call"]
    else:
        _delegated_runtime_turn(agent, state, spec)
        # The epilogue passes api_call_count=0 so post_llm_call must not confirm undelivered notes.
        assert "pre_api_request" not in hooks.events
        assert "post_llm_call" in hooks.events
        assert hooks.calls[-1][1]["api_call_count"] == 0
    assert intercom_record.get(note_id)["result"] == "pending"
    assert intercom_record.get(note_id)["delivered_at"] is None


def test_detached_fork_skips_pre_api_request_and_post_llm_call(
    intercom_env, install_spec
) -> None:
    hooks = intercom_env.hooks
    _insert_note("fork note")
    agent = _agent(_persist_disabled=True)
    delegated_parts: list[str] = []
    plugin_context = _collect_pre_llm_call_context(
        agent,
        effective_task_id="task-1",
        turn_id="turn-1",
        original_user_message="hi",
        messages=[{"role": "user", "content": "hi"}],
        conversation_history=None,
        delegated_parts=delegated_parts,
    )
    assert plugin_context == ""
    assert delegated_parts == []

    def run_turn(_agent_arg: Any, **kwargs: Any) -> dict[str, Any]:
        return {
            "final_response": "ok",
            "messages": list(kwargs["messages"]),
            "api_calls": 1,
            "completed": True,
        }

    spec = install_spec(run_turn)
    state = _state(
        _plugin_user_context=plugin_context,
        _delegated_user_context="",
    )
    _delegated_runtime_turn(agent, state, spec)
    assert hooks.events == []


def test_spoken_reply_note_is_not_duplicated_when_already_in_delegated_context(
    intercom_env, install_spec
) -> None:
    hooks = intercom_env.hooks
    _insert_note("held note")
    agent = _agent()
    plugin_context, delegated_context = _collect(agent, hooks)
    spoken = "[Voice: reply briefly]"
    delegated_context = f"{delegated_context}\n\n{spoken}"
    sent: dict[str, Any] = {}

    def run_turn(_agent_arg: Any, **kwargs: Any) -> dict[str, Any]:
        sent.update(kwargs)
        return {
            "final_response": "ok",
            "messages": list(kwargs["messages"]),
            "api_calls": 1,
            "completed": True,
        }

    spec = install_spec(run_turn)
    state = _state(
        _plugin_user_context=plugin_context,
        _delegated_user_context=delegated_context,
        _spoken_reply_note=spoken,
    )
    _delegated_runtime_turn(agent, state, spec)
    assert sent["user_message"].count(spoken) == 1


def test_post_llm_call_hook_failure_is_logged_and_swallowed(
    intercom_env, install_spec, caplog: pytest.LogCaptureFixture
) -> None:
    hooks = intercom_env.hooks
    hooks.add("post_llm_call", lambda **_kw: (_ for _ in ()).throw(RuntimeError("hook broke")))
    agent = _agent()
    plugin_context, delegated_context = _collect(agent, hooks)

    def run_turn(_agent_arg: Any, **kwargs: Any) -> dict[str, Any]:
        return {
            "final_response": "ok",
            "messages": list(kwargs["messages"]),
            "api_calls": 1,
            "completed": True,
        }

    spec = install_spec(run_turn)
    state = _state(
        _plugin_user_context=plugin_context,
        _delegated_user_context=delegated_context,
    )
    import logging

    with caplog.at_level(logging.WARNING, logger="agent.conversation_loop"):
        result = _delegated_runtime_turn(agent, state, spec)
    assert result is not None and result["final_response"] == "ok"
    assert "post_llm_call hook failed: hook broke" in caplog.text
    assert "pre_api_request" not in hooks.events


def test_collect_pre_llm_call_context_opt_in_only_populates_delegated_parts(
    intercom_env,
) -> None:
    hooks = intercom_env.hooks
    hooks.add("pre_llm_call", lambda **_kw: {"context": "opted in", "deliver_to_delegated": True})
    hooks.add("pre_llm_call", lambda **_kw: {"context": "not opted in"})
    hooks.add("pre_llm_call", lambda **_kw: {"context": "explicit false", "deliver_to_delegated": False})
    agent = _agent()
    delegated_parts: list[str] = []
    context = _collect_pre_llm_call_context(
        agent,
        effective_task_id="task-1",
        turn_id="turn-1",
        original_user_message="hi",
        messages=[{"role": "user", "content": "hi"}],
        conversation_history=None,
        delegated_parts=delegated_parts,
    )
    assert context.split("\n\n") == ["opted in", "not opted in", "explicit false"]
    assert delegated_parts == ["opted in"]
    # The default optional parameter keeps existing callers byte-identical.
    assert _collect_pre_llm_call_context(
        agent,
        effective_task_id="task-1",
        turn_id="turn-2",
        original_user_message="hi",
        messages=[],
        conversation_history=None,
    ) == context
    assert "pre_api_request" not in hooks.events


def test_delegated_turn_confirmation_marks_notes_delivered_once(
    intercom_env, install_spec
) -> None:
    hooks = intercom_env.hooks
    note_id = _insert_note("once only")
    agent = _agent()
    plugin_context, delegated_context = _collect(agent, hooks)

    def run_turn(_agent_arg: Any, **kwargs: Any) -> dict[str, Any]:
        return {
            "final_response": "ok",
            "messages": list(kwargs["messages"]),
            "api_calls": 2,
            "completed": True,
        }

    spec = install_spec(run_turn)
    state = _state(
        _plugin_user_context=plugin_context,
        _delegated_user_context=delegated_context,
    )
    assert get_delegated_runtime(MODE) is spec
    _delegated_runtime_turn(agent, state, spec)
    assert "pre_api_request" not in hooks.events
    assert hooks.events.count("post_llm_call") == 1
    assert hooks.calls[-1][1]["api_call_count"] == 2
    row = intercom_record.get(note_id)
    assert row["result"] == "delivered"
    assert row["delivered_at"] is not None


def test_delegated_turn_reached_model_rejects_bool_and_failed_omitted_api_calls() -> None:
    from agent.conversation_loop import _delegated_turn_reached_model

    assert _delegated_turn_reached_model({"api_calls": True}) is False
    assert _delegated_turn_reached_model({"api_calls": False}) is False
    assert _delegated_turn_reached_model({"api_calls": 0, "completed": True}) is False
    assert _delegated_turn_reached_model({"completed": False, "final_response": "Startup failed", "error": "startup"}) is False
    assert _delegated_turn_reached_model({"completed": False, "final_response": ""}) is False
    assert _delegated_turn_reached_model({"api_calls": 1, "completed": True}) is True
    assert _delegated_turn_reached_model({"completed": True, "final_response": "ok"}) is True


def test_codex_startup_failure_reports_zero_api_calls_and_leaves_notes_pending(
    intercom_env, install_spec, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent import codex_runtime
    from agent.transports.codex_app_server_session import TurnResult

    hooks = intercom_env.hooks
    note_id = _insert_note("must survive codex startup failure")

    class _FailingCodexSession:
        def run_turn(self, *_args: Any, **_kwargs: Any) -> TurnResult:
            return TurnResult(
                final_text="",
                error="codex app-server startup failed: boom",
                turn_id=None,
                should_retire=True,
            )

    monkeypatch.setattr(codex_runtime, "_ensure_codex_session", lambda a, _m: setattr(a, "_codex_session", _FailingCodexSession()))
    monkeypatch.setattr(codex_runtime, "_start_codex_thread", lambda _a: None)
    monkeypatch.setattr(codex_runtime, "_codex_wire_model", lambda _a, _p=None: "gpt-test")
    monkeypatch.setattr(codex_runtime, "_codex_turn_effort", lambda _a, _m: None)
    monkeypatch.setattr(codex_runtime, "_codex_turn_service_tier", lambda _a: None)
    monkeypatch.setattr(codex_runtime, "_close_codex_session", lambda _a: None)
    monkeypatch.setattr(codex_runtime, "_consume_user_interrupt", lambda _a, _i=False: (False, None))
    monkeypatch.setattr(codex_runtime, "_transform_codex_reply", lambda _a, _t, _tid: {"final_response": ""})
    monkeypatch.setattr(codex_runtime, "_persist_projected_messages", lambda _a, _t, _m: False)
    monkeypatch.setattr(codex_runtime, "_finish_codex_turn", lambda _a, _t, _m, **_kw: {})

    agent = _agent(api_mode="codex_app_server", _codex_session=None)
    plugin_context, delegated_context = _collect(agent, hooks)
    spec = install_spec(
        lambda a, **kw: codex_runtime.run_codex_app_server_turn(
            a,
            user_message=kw["user_message"],
            original_user_message=kw["original_user_message"],
            messages=kw["messages"],
            effective_task_id=kw["effective_task_id"],
            should_review_memory=kw["should_review_memory"],
            turn_id=kw["turn_id"],
        )
    )
    state = _state(
        _plugin_user_context=plugin_context,
        _delegated_user_context=delegated_context,
    )
    result = _delegated_runtime_turn(agent, state, spec)
    assert result is not None
    assert result["api_calls"] == 0
    assert result["completed"] is False
    assert hooks.calls[-1][1]["api_call_count"] == 0
    assert intercom_record.get(note_id)["result"] == "pending"


def test_delegated_turn_leaves_relay_shared_metrics_with_zero_failed_model_calls(
    intercom_env, install_spec, monkeypatch: pytest.MonkeyPatch
) -> None:
    from hermes_cli.observability import relay_shared_metrics as rsm

    runtime = rsm._Runtime()
    finished_calls: list[tuple[Any, str, str]] = []
    orig_finish = runtime._finish_model_call

    def _spy_finish(key: Any, outcome: str, error_class: str = "none", **kwargs: Any) -> Any:
        finished_calls.append((key, outcome, error_class))
        return orig_finish(key, outcome, error_class, **kwargs)

    monkeypatch.setattr(runtime, "_finish_model_call", _spy_finish)
    hooks = intercom_env.hooks

    def _observe(hook_name: str, **kw: Any) -> None:
        handler = rsm._HOOK_HANDLERS.get(hook_name)
        if handler is not None:
            handler(runtime, kw)

    for hook_name in ("pre_llm_call", "pre_api_request", "post_llm_call"):
        hooks.add(hook_name, lambda _hn=hook_name, **kw: _observe(_hn, **kw))

    note_id = _insert_note("relay clean")
    agent = _agent()
    plugin_context, delegated_context = _collect(agent, hooks)
    spec = install_spec(
        lambda _a, **kw: {
            "final_response": "done",
            "messages": list(kw["messages"]),
            "api_calls": 1,
            "completed": True,
        }
    )
    state = _state(
        _plugin_user_context=plugin_context,
        _delegated_user_context=delegated_context,
    )
    _delegated_runtime_turn(agent, state, spec)
    _observe(
        "on_session_end",
        task_id=state.effective_task_id,
        session_id=agent.session_id,
        completed=True,
        failed=False,
        interrupted=False,
    )
    assert intercom_record.get(note_id)["result"] == "delivered"
    assert finished_calls == []


def test_intercom_register_orders_passive_before_replies(
    intercom_env, monkeypatch: pytest.MonkeyPatch
) -> None:
    import plugins.intercom as intercom_pkg
    from plugins.intercom import passive as pkg_passive
    from plugins.intercom import replies as pkg_replies

    registered_hooks: list[tuple[str, Any]] = []

    class _RegCtx:
        def register_hook(self, name: str, fn: Any) -> None:
            registered_hooks.append((name, fn))

        def register_tool(self, **_kw: Any) -> None:
            pass

        def register_cli_command(self, *_a: Any, **_kw: Any) -> None:
            pass

        def get_config(self, key: str, default: Any = None) -> Any:
            return {"user_name": "Sam"}.get(key, default)

    intercom_pkg.register(_RegCtx())
    post_hooks = [fn for name, fn in registered_hooks if name == "post_llm_call"]
    assert post_hooks.index(pkg_passive.on_post_llm_call) < post_hooks.index(pkg_replies.on_post_llm_call)
