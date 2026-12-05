"""Regression tests for fork-id, command-text, progress, and reservation bounds."""

from __future__ import annotations

import json
import re
from types import SimpleNamespace

import pytest

from agent.delegated_runtime import (
    DelegatedRuntimeSpec,
    register_delegated_runtime,
    unregister_delegated_runtime,
)


_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_RAW = [{"name": "my-plan", "description": "Show the plan"}]


def _turn(*_a, **_k):
    return {}


class _Sessions:
    def __init__(self, config):
        self.configs = {"phys": json.loads(json.dumps(config))}
        self.patches = 0

    def get(self, session_id):
        current = self.configs.get(session_id)
        if current is None:
            return None
        return SimpleNamespace(model_config=dict(current))

    def patch_model_config(self, session_id, patch):
        self.patches += 1
        current = dict(self.configs.get(session_id) or {})
        for key, value in patch.items():
            if value is None:
                current.pop(key, None)
            else:
                current[key] = value
        self.configs[session_id] = current


def _pending(n):
    return {f"req-{i}": {"status": "pending"} for i in range(n)}


def test_runtime_description_strips_controls_and_caps_length():
    from tui_gateway.command_discovery import _keep_runtime_commands

    escaped = "see \x1b]0;pwn\x07 and \x9b31m"
    kept = _keep_runtime_commands(
        [{"name": "my-plan", "description": escaped},
         {"name": "long-plan", "description": "y" * 500}],
        set(),
    )
    assert kept[0][0] == "my-plan"
    assert kept[0][1] == "see ]0;pwn and 31m"
    assert _CONTROL.search(kept[0][1]) is None
    assert "\x1b]0;pwn\x07" not in kept[0][1]
    assert "\x9b31m" not in kept[0][1]
    assert kept[1] == ("long-plan", "y" * 200)
    assert len(kept[1][1]) <= 200


@pytest.mark.parametrize("target,kind", [
    ("hermes_cli.commands.COMMAND_REGISTRY", "iter"),
    ("hermes_cli.commands.retired_command_notices", "call"),
    ("hermes_cli.config.load_config_readonly", "call"),
    ("hermes_cli.plugins.get_plugin_commands", "call"),
    ("agent.skill_commands.get_interactive_skill_commands", "call"),
])
def test_raising_slug_source_yields_no_runtime_commands(monkeypatch, target, kind):
    from tui_gateway.command_discovery import resolve_runtime_commands, sanitize_runtime_commands

    if kind == "iter":
        class Boom:
            def __iter__(self):
                raise RuntimeError("slug source down")
        monkeypatch.setattr(target, Boom())
    else:
        def boom(*_a, **_k):
            raise RuntimeError("slug source down")
        monkeypatch.setattr(target, boom)

    assert sanitize_runtime_commands(_RAW, taken=set()) == []
    spec = DelegatedRuntimeSpec(
        api_mode="sec_probe", run_turn=_turn, list_commands=lambda _agent: list(_RAW))
    register_delegated_runtime(spec)
    try:
        assert resolve_runtime_commands(SimpleNamespace(api_mode="sec_probe")) == []
    finally:
        unregister_delegated_runtime("sec_probe", expected=spec)


def test_tool_progress_redacts_preview_and_message_before_the_stream():
    from agent.redact import redact_sensitive_text
    from gateway.platforms.api_server_runs import _make_run_event_callback

    events = []

    class Loop:
        def call_soon_threadsafe(self, fn, event):
            fn(event)

    class Api:
        _run_statuses = {}
        _run_streams = {"run-1": SimpleNamespace(put_nowait=events.append)}

        def _set_run_status(self, *_a, **_k):
            return None

    preview_secret = "sk-" + "p" * 24
    message_secret = "sk-" + "m" * 24
    callback = _make_run_event_callback(
        Api(), "run-1", Loop(),
        _api_server=SimpleNamespace(redact_sensitive_text=redact_sensitive_text))
    callback(
        "tool.progress", "read_file", f"preview {preview_secret}", None,
        message=f"message {message_secret}", tool_call_id="call-1",
        progress=1, total=2, percent=50)
    callback(
        "tool.progress", "read_file", None, None, message=f"only {message_secret}",
        tool_call_id="call-2")
    published = json.dumps(events)
    assert preview_secret not in published
    assert message_secret not in published
    assert events[0]["event"] == "tool.progress"
    assert events[0]["tool_call_id"] == "call-1"
    assert events[0]["percent"] == 50
    assert "preview" in events[0]["preview"]
    assert message_secret not in events[0]["message"]
    assert message_secret not in events[1]["preview"]


def test_reservation_cap_does_not_evict_and_fails_closed():
    from persistence.sqlite.authority._mutation_publish import (
        DELEGATED_COMPACT_RESERVATIONS, _MAX_DELEGATED_COMPACT_RESERVATIONS,
        reserve_delegated_compact,
    )

    cap = _MAX_DELEGATED_COMPACT_RESERVATIONS
    below = _pending(cap - 1)
    sessions = _Sessions({
        "keep": "yes",
        DELEGATED_COMPACT_RESERVATIONS: below,
    })
    store = SimpleNamespace(sessions=sessions)
    assert reserve_delegated_compact(store, "phys", "req-last") is True
    stored = dict(sessions.configs["phys"][DELEGATED_COMPACT_RESERVATIONS])
    assert set(stored) == set(below) | {"req-last"}
    assert stored["req-0"] == {"status": "pending"}
    assert reserve_delegated_compact(store, "phys", "req-overflow") is False
    assert sessions.configs["phys"][DELEGATED_COMPACT_RESERVATIONS] == stored
    assert "req-overflow" not in sessions.configs["phys"][DELEGATED_COMPACT_RESERVATIONS]
    assert sessions.configs["phys"]["keep"] == "yes"
    assert reserve_delegated_compact(store, "phys", "req-0") is False
    assert set(sessions.configs["phys"][DELEGATED_COMPACT_RESERVATIONS]) == set(stored)


def test_sqlite_reservation_cap_does_not_evict(tmp_path):
    from persistence.conversation.sessions import NewSession
    from persistence.sqlite.authority._mutation_publish import (
        DELEGATED_COMPACT_RESERVATIONS, _MAX_DELEGATED_COMPACT_RESERVATIONS,
        _sqlite_immediate, reserve_delegated_compact,
    )
    from persistence_assembly import open_persistence, profile_scope

    cap = _MAX_DELEGATED_COMPACT_RESERVATIONS
    original = _pending(cap)
    db = open_persistence(profile_scope(home=tmp_path))
    try:
        assert _sqlite_immediate(db) is not None
        db.sessions.create(NewSession(
            session_id="phys", source="cli",
            model_config={"keep": "yes", DELEGATED_COMPACT_RESERVATIONS: original}))
        assert reserve_delegated_compact(db, "phys", "req-0") is False
        assert reserve_delegated_compact(db, "phys", "req-overflow") is False
        config = db.sessions.get("phys").model_config
        assert config[DELEGATED_COMPACT_RESERVATIONS] == original
        assert config["keep"] == "yes"
        assert "req-overflow" not in config[DELEGATED_COMPACT_RESERVATIONS]
    finally:
        db.close()


@pytest.mark.asyncio
async def test_full_ledger_refuses_compact_without_evicting():
    from persistence.sqlite.authority._mutation_publish import (
        DELEGATED_COMPACT_RESERVATIONS, _MAX_DELEGATED_COMPACT_RESERVATIONS,
    )
    from gateway.session_mutation_compress import _run_delegated_compact

    original = _pending(_MAX_DELEGATED_COMPACT_RESERVATIONS)
    sessions = _Sessions({DELEGATED_COMPACT_RESERVATIONS: dict(original)})
    calls = []

    def compact(*_a, **_k):
        calls.append(1)
        return {"compacted": True}

    result = await _run_delegated_compact(
        SimpleNamespace(runner=SimpleNamespace()),
        None,
        SimpleNamespace(focus_topic=None),
        {"target": "phys"},
        SimpleNamespace(),
        SimpleNamespace(sessions=sessions),
        SimpleNamespace(compact_session=compact),
        prepared={"snapshot": {"target": "phys"}, "request_id": "req-overflow"},
    )
    assert calls == []
    assert result["error"] == "delegated_compact_ambiguous"
    assert result["summary"]["error"] == "delegated_compact_ambiguous"
    assert sessions.configs["phys"][DELEGATED_COMPACT_RESERVATIONS] == original
    assert sessions.patches == 0
