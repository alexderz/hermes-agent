"""End-to-end tests for OTel runtime, all 16 hooks, safety invariants, and discovery."""

from __future__ import annotations

import importlib
import importlib.util
import socket
import sys
import time
from pathlib import Path
from typing import Any

from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

PLUGIN_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = PLUGIN_DIR.parents[1]

if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


_PKG_NAME = "_otel_observability_pkg"


def _mods():
    if _PKG_NAME not in sys.modules:
        spec = importlib.util.spec_from_file_location(
            _PKG_NAME,
            PLUGIN_DIR / "__init__.py",
            submodule_search_locations=[str(PLUGIN_DIR)],
        )
        assert spec is not None and spec.loader is not None
        pkg = importlib.util.module_from_spec(spec)
        sys.modules[_PKG_NAME] = pkg
        spec.loader.exec_module(pkg)
    return (
        sys.modules[_PKG_NAME],
        importlib.import_module(f"{_PKG_NAME}.config"),
        importlib.import_module(f"{_PKG_NAME}.runtime"),
        importlib.import_module(f"{_PKG_NAME}.hooks"),
    )


def _make_runtime(*, clock=time.monotonic, max_active=2048, turn_ttl_s=7200.0, child_ttl_s=1800.0):
    _, config_mod, runtime_mod, hooks_mod = _mods()
    cfg = config_mod.load_otel_config(
        None,
        env={"OTEL_EXPORTER_OTLP_ENDPOINT": "http://127.0.0.1:4318", "OTEL_SERVICE_NAME": "hermes-test"},
    )
    span_exporter = InMemorySpanExporter()
    metric_reader = InMemoryMetricReader()
    rt = runtime_mod.OtelObservabilityRuntime(
        cfg,
        span_exporter=span_exporter,
        metric_reader=metric_reader,
        clock=clock,
        max_active=max_active,
        turn_ttl_s=turn_ttl_s,
        child_ttl_s=child_ttl_s,
    )
    hooks = hooks_mod.OtelHooks(rt)
    return rt, hooks.handlers(), span_exporter, metric_reader


def _metrics_by_name(reader: InMemoryMetricReader) -> dict[str, list[Any]]:
    data = reader.get_metrics_data()
    out: dict[str, list[Any]] = {}
    if data is None:
        return out
    for rm in data.resource_metrics:
        for sm in rm.scope_metrics:
            for metric in sm.metrics:
                out.setdefault(metric.name, []).extend(metric.data.data_points)
    return out


def _span_by_name(spans: list[Any], name: str) -> Any:
    matches = [s for s in spans if s.name == name]
    assert matches, f"No span named {name!r} in {[s.name for s in spans]}"
    return matches[0]


def test_full_native_turn_hierarchy_and_metrics() -> None:
    now = [100.0]
    rt, h, spans_exp, metric_reader = _make_runtime(clock=lambda: now[0])
    try:
        h["pre_llm_call"](
            session_id="sess-native-1",
            task_id="task-1",
            turn_id="turn-1",
            platform="web",
            model="model-a",
            is_first_turn=True,
            parent_session_id="",
            user_message="CANARY_PROMPT_USER",
            conversation_history=[{"role": "user", "content": "CANARY_HISTORY"}],
        )
        now[0] += 0.1
        h["pre_api_request"](
            session_id="sess-native-1",
            task_id="task-1",
            turn_id="turn-1",
            api_request_id="req-1",
            provider="prov-a",
            model="model-a",
            api_mode="chat_completions",
            api_call_count=1,
            retry_count=0,
            message_count=2,
            approx_input_tokens=42,
            streaming=True,
            started_at=100.1,
        )
        now[0] += 0.5
        h["post_api_request"](
            session_id="sess-native-1",
            turn_id="turn-1",
            api_request_id="req-1",
            provider="prov-a",
            model="model-a",
            response_model="model-a-2026",
            finish_reason="tool_calls",
            api_duration=0.5,
            started_at=100.1,
            first_chunk_at=100.25,
            usage={"prompt_tokens": 100, "completion_tokens": 25, "cache_read_tokens": 10, "cache_write_tokens": 5},
            assistant_tool_call_count=2,
        )
        h["on_tool_start"](session_id="sess-native-1", turn_id="turn-1", tool_call_id="tc-1", tool_name="terminal")
        now[0] += 0.2
        h["post_tool_call"](
            session_id="sess-native-1", turn_id="turn-1", tool_call_id="tc-1", tool_name="terminal", status="ok", duration_ms=200
        )
        h["on_tool_start"](session_id="sess-native-1", turn_id="turn-1", tool_call_id="tc-2", tool_name="mcp__notes__read")
        h["post_tool_call"](
            session_id="sess-native-1",
            turn_id="turn-1",
            tool_call_id="tc-2",
            tool_name="mcp__notes__read",
            cancellation={"issuer": "user", "phase": "running"},
        )
        h["subagent_start"](
            parent_session_id="sess-native-1",
            parent_turn_id="turn-1",
            child_session_id="child-1",
            child_subagent_id="sub-1",
            child_role="research",
            child_goal="CANARY_SUBAGENT_GOAL",
        )
        h["subagent_stop"](
            parent_session_id="sess-native-1",
            parent_turn_id="turn-1",
            child_session_id="child-1",
            child_role="research",
            child_status="completed",
            child_summary="CANARY_SUBAGENT_SUMMARY",
            duration_ms=350,
        )
        h["post_compaction"](
            session_id="sess-native-1",
            kind="summary",
            reason="threshold",
            before_tokens=5000,
            after_tokens=1500,
            messages_removed=8,
        )
        h["on_session_prompt"](session_id="sess-native-1", kind="approval", prompt_id="pr-1", params={"command": "CANARY_CMD"})
        now[0] += 0.4
        h["on_session_prompt_settled"](session_id="sess-native-1", kind="approval", prompt_id="pr-1", reason="approved")
        h["post_llm_call"](session_id="sess-native-1", turn_id="turn-1", assistant_response="CANARY_REPLY")
        h["on_session_end"](
            session_id="sess-native-1",
            turn_id="turn-1",
            platform="web",
            model="model-a",
            completed=True,
            turn_exit_reason="text_response",
        )
        rt._tracer_provider.force_flush()
        spans = list(spans_exp.get_finished_spans())
        turn_span = _span_by_name(spans, "hermes.turn")
        chat_span = _span_by_name(spans, "gen_ai.chat")
        tool_spans = [s for s in spans if s.name == "hermes.tool"]
        sub_span = _span_by_name(spans, "hermes.subagent")
        comp_span = _span_by_name(spans, "hermes.compaction")
        prompt_span = _span_by_name(spans, "hermes.prompt_wait")

        for child in [chat_span, *tool_spans, sub_span, comp_span, prompt_span]:
            assert child.context.trace_id == turn_span.context.trace_id
            assert child.parent.span_id == turn_span.context.span_id

        assert turn_span.attributes["hermes.turn.outcome"] == "completed"
        assert turn_span.attributes["hermes.turn.delegated"] is False
        assert chat_span.attributes["gen_ai.usage.input_tokens"] == 100
        assert abs(chat_span.attributes["hermes.api.ttfb_ms"] - 150.0) < 1e-6
        mcp_span = next(s for s in tool_spans if s.attributes.get("hermes.tool.is_mcp") is True)
        assert mcp_span.attributes["hermes.mcp.server"] == "notes"
        assert mcp_span.attributes["hermes.tool.cancelled"] is True
        assert mcp_span.attributes["hermes.tool.cancel_phase"] == "running"
        assert comp_span.attributes["hermes.compaction.tokens_saved"] == 3500

        metrics = _metrics_by_name(metric_reader)
        for required in (
            "hermes.turns",
            "hermes.turn.duration",
            "hermes.provider.requests",
            "hermes.provider.duration",
            "hermes.provider.ttfb",
            "gen_ai.client.token.usage",
            "hermes.tool.calls",
            "hermes.tool.duration",
            "hermes.subagents",
            "hermes.subagent.duration",
            "hermes.compactions",
            "hermes.compaction.tokens_saved",
            "hermes.prompt.waits",
            "hermes.prompt.wait.duration",
        ):
            assert required in metrics, f"Missing metric {required}"
    finally:
        rt.shutdown()


def test_provider_retry_error_and_fallback() -> None:
    rt, h, spans_exp, metric_reader = _make_runtime()
    try:
        h["pre_llm_call"](session_id="s-fb", turn_id="t-fb", platform="cli", model="model-1")
        h["pre_api_request"](
            session_id="s-fb", turn_id="t-fb", api_request_id="r-1", provider="prov-1", model="model-1", retry_count=0
        )
        h["api_request_error"](
            session_id="s-fb",
            turn_id="t-fb",
            api_request_id="r-1",
            provider="prov-1",
            model="model-1",
            status_code=429,
            reason="rate_limit",
            retryable=True,
            error={"type": "RateLimitError", "message": "CANARY_SECRET_ERR Bearer tok123"},
        )
        h["pre_api_request"](
            session_id="s-fb", turn_id="t-fb", api_request_id="r-2", provider="prov-1", model="model-1", retry_count=1
        )
        h["api_request_error"](
            session_id="s-fb",
            turn_id="t-fb",
            api_request_id="r-2",
            provider="prov-1",
            model="model-1",
            status_code=503,
            reason="overloaded",
            retryable=True,
            error={"type": "ServiceUnavailable", "message": "CANARY_SECRET_ERR_2"},
        )
        h["pre_api_request"](
            session_id="s-fb", turn_id="t-fb", api_request_id="r-3", provider="prov-2", model="model-2", retry_count=0
        )
        h["post_api_request"](
            session_id="s-fb",
            turn_id="t-fb",
            api_request_id="r-3",
            provider="prov-2",
            model="model-2",
            usage={"input_tokens": 20, "output_tokens": 10},
        )
        h["agent_loop_stopped"](session_key="s-fb", platform="cli", reason="user_stop")
        h["on_session_end"](session_id="s-fb", turn_id="t-fb", completed=True)
        rt._tracer_provider.force_flush()
        spans = list(spans_exp.get_finished_spans())
        turn_span = _span_by_name(spans, "hermes.turn")
        event_names = [e.name for e in turn_span.events]
        assert "hermes.provider.fallback" in event_names
        assert "hermes.turn.stopped" in event_names
        fb_event = next(e for e in turn_span.events if e.name == "hermes.provider.fallback")
        assert fb_event.attributes["hermes.fallback.from_provider"] == "prov-1"
        assert fb_event.attributes["hermes.fallback.to_provider"] == "prov-2"
        assert fb_event.attributes["hermes.fallback.reason"] == "overloaded"

        metrics = _metrics_by_name(metric_reader)
        assert "hermes.provider.retries" in metrics
        assert "hermes.provider.errors" in metrics
        assert "hermes.provider.fallbacks" in metrics
        assert "hermes.turn.stopped" in metrics
        err_classes = {dp.attributes.get("http.response.status_code_class") for dp in metrics["hermes.provider.errors"]}
        assert err_classes == {"4xx", "5xx"}

        serialized = repr([(s.attributes, [e.attributes for e in s.events]) for s in spans])
        assert "CANARY_SECRET_ERR" not in serialized
        assert "tok123" not in serialized
    finally:
        rt.shutdown()


def test_delegated_to_native_fallback_without_prior_error() -> None:
    rt, h, spans_exp, metric_reader = _make_runtime()
    try:
        h["pre_llm_call"](session_id="s-dfb", turn_id="t-dfb", platform="web", model="delegated-a")
        h["pre_api_request"](
            session_id="s-dfb",
            turn_id="t-dfb",
            api_request_id="r-dfb-1",
            provider="prov-fb",
            model="fallback-b",
            retry_count=0,
        )
        h["post_api_request"](
            session_id="s-dfb",
            turn_id="t-dfb",
            api_request_id="r-dfb-1",
            provider="prov-fb",
            model="fallback-b",
            usage={"input_tokens": 10, "output_tokens": 5},
        )
        h["on_session_end"](session_id="s-dfb", turn_id="t-dfb", completed=True)
        rt._tracer_provider.force_flush()
        spans = list(spans_exp.get_finished_spans())
        turn_span = _span_by_name(spans, "hermes.turn")
        fb_event = next(e for e in turn_span.events if e.name == "hermes.provider.fallback")
        assert fb_event.attributes["hermes.fallback.from_provider"] == "unknown"
        assert fb_event.attributes["hermes.fallback.from_model"] == "delegated-a"
        assert fb_event.attributes["hermes.fallback.to_provider"] == "prov-fb"
        assert fb_event.attributes["hermes.fallback.to_model"] == "fallback-b"
        assert fb_event.attributes["hermes.fallback.reason"] == "delegated_fallback"

        metrics = _metrics_by_name(metric_reader)
        assert "hermes.provider.fallbacks" in metrics
        fb_reasons = {dp.attributes.get("hermes.fallback.reason") for dp in metrics["hermes.provider.fallbacks"]}
        assert fb_reasons == {"delegated_fallback"}
    finally:
        rt.shutdown()


def test_delegated_turn_and_auxiliary_calls() -> None:
    rt, h, spans_exp, metric_reader = _make_runtime()
    try:
        h["pre_llm_call"](session_id="s-del", turn_id="t-del", platform="web", model="delegated-model")
        h["pre_auxiliary_call"](
            session_id="s-del", turn_id="t-del", aux_task="title", provider="prov-aux", model="m-aux", api_request_id="ax-1"
        )
        h["post_auxiliary_call"](
            session_id="s-del",
            turn_id="t-del",
            aux_task="title",
            provider="prov-aux",
            model="m-aux",
            api_request_id="ax-1",
            outcome="success",
            usage={"prompt_tokens": 12, "completion_tokens": 4},
        )
        h["post_llm_call"](session_id="s-del", turn_id="t-del", api_call_count=2)
        h["on_session_end"](session_id="s-del", turn_id="t-del", completed=True)

        # Turn-less auxiliary call (root span) with failure
        h["pre_auxiliary_call"](aux_task="compress", provider="prov-aux", model="m-aux", started_at=55.0)
        h["post_auxiliary_call"](
            aux_task="compress",
            provider="prov-aux",
            model="m-aux",
            started_at=55.0,
            outcome="failed",
            error_class="timeout",
            error_type="TimeoutError",
        )
        rt._tracer_provider.force_flush()
        spans = list(spans_exp.get_finished_spans())
        turn_span = _span_by_name(spans, "hermes.turn")
        assert turn_span.attributes["hermes.turn.delegated"] is True
        assert turn_span.attributes["hermes.turn.delegated_api_calls"] == 2

        aux_spans = [s for s in spans if s.name == "gen_ai.auxiliary"]
        child_aux = next(s for s in aux_spans if s.attributes["hermes.aux.task"] == "title")
        root_aux = next(s for s in aux_spans if s.attributes["hermes.aux.task"] == "compress")
        assert child_aux.parent.span_id == turn_span.context.span_id
        assert root_aux.parent is None
        assert root_aux.attributes["error.type"] == "timeout"

        metrics = _metrics_by_name(metric_reader)
        assert len(metrics["hermes.auxiliary.requests"]) == 2
        assert "hermes.auxiliary.duration" in metrics
    finally:
        rt.shutdown()


def test_zero_content_canary_and_metric_cardinality_invariant() -> None:
    rt, h, spans_exp, metric_reader = _make_runtime()
    canaries = [
        "CANARY_USER_MSG",
        "CANARY_ASSISTANT_REPLY",
        "CANARY_HISTORY_ITEM",
        "CANARY_TOOL_ARG",
        "CANARY_TOOL_RESULT",
        "CANARY_ERR_PROSE",
        "CANARY_GOAL",
        "CANARY_SUMMARY",
        "CANARY_PARAMS",
        "CANARY_CMD",
        "sk-1234567890abcdef1234567890",
        "alice@example.invalid",
        "raw-session-secret-id",
    ]
    try:
        h["pre_llm_call"](
            session_id="raw-session-secret-id",
            turn_id="t-can",
            platform="web",
            model="m-1",
            user_message="CANARY_USER_MSG",
            conversation_history=["CANARY_HISTORY_ITEM"],
        )
        h["pre_api_request"](
            session_id="raw-session-secret-id",
            turn_id="t-can",
            api_request_id="r-can",
            provider="p-1",
            model="m-1",
            system_prompt="CANARY_PARAMS",
            request={"body": "CANARY_USER_MSG"},
        )
        h["api_request_error"](
            session_id="raw-session-secret-id",
            turn_id="t-can",
            api_request_id="r-can",
            provider="p-1",
            model="m-1",
            error={"type": "RuntimeError", "message": "CANARY_ERR_PROSE sk-1234567890abcdef1234567890 alice@example.invalid"},
        )
        h["on_tool_start"](
            session_id="raw-session-secret-id", turn_id="t-can", tool_call_id="tc-can", tool_name="exec", args={"cmd": "CANARY_CMD"}
        )
        h["post_tool_call"](
            session_id="raw-session-secret-id",
            turn_id="t-can",
            tool_call_id="tc-can",
            tool_name="exec",
            args={"x": "CANARY_TOOL_ARG"},
            result="CANARY_TOOL_RESULT",
            status="error",
            error_type="RuntimeError",
            error_message="CANARY_ERR_PROSE",
        )
        h["subagent_start"](
            parent_session_id="raw-session-secret-id",
            parent_turn_id="t-can",
            child_session_id="child-raw",
            child_role="worker",
            child_goal="CANARY_GOAL",
        )
        h["subagent_stop"](
            parent_session_id="raw-session-secret-id",
            child_session_id="child-raw",
            child_role="worker",
            child_status="completed",
            child_summary="CANARY_SUMMARY",
        )
        h["on_session_prompt"](
            session_id="raw-session-secret-id", kind="sudo", prompt_id="p-can", params={"command": "CANARY_CMD"}
        )
        h["on_session_prompt_settled"](session_id="raw-session-secret-id", kind="sudo", prompt_id="p-can", reason="cancelled")
        h["post_llm_call"](
            session_id="raw-session-secret-id", turn_id="t-can", assistant_response="CANARY_ASSISTANT_REPLY"
        )
        h["on_session_end"](session_id="raw-session-secret-id", turn_id="t-can", completed=True)
        rt._tracer_provider.force_flush()
        spans = list(spans_exp.get_finished_spans())
        dump = repr([(dict(s.resource.attributes), dict(s.attributes), [dict(e.attributes) for e in s.events]) for s in spans])
        for canary in canaries:
            assert canary not in dump, f"Leaked canary {canary!r} in spans"

        forbidden = {
            "session_id",
            "hermes.session.hash",
            "hermes.turn.id",
            "task_id",
            "api_request_id",
            "tool_call_id",
            "prompt_id",
            "error.message",
        }
        metrics = _metrics_by_name(metric_reader)
        for name, points in metrics.items():
            for dp in points:
                overlap = forbidden & set(dp.attributes.keys())
                assert not overlap, f"High-cardinality labels {overlap} on metric {name}"
                for canary in canaries:
                    assert canary not in repr(dict(dp.attributes)), f"Leaked canary {canary!r} on metric {name}"
    finally:
        rt.shutdown()


def test_bounded_eviction_and_ttl_sweep() -> None:
    now = [0.0]
    rt, h, spans_exp, _ = _make_runtime(clock=lambda: now[0], max_active=2, turn_ttl_s=10.0, child_ttl_s=5.0)
    try:
        for i in range(4):
            h["pre_llm_call"](session_id=f"s-{i}", turn_id=f"t-{i}", platform="cli", model="m")
        assert len(rt.turns) == 2
        now[0] = 20.0
        evicted = rt.sweep_stale()
        assert evicted == 2
        assert len(rt.turns) == 0
        rt._tracer_provider.force_flush()
        spans = list(spans_exp.get_finished_spans())
        assert len(spans) == 4
        assert all(s.attributes.get("hermes.span.evicted") is True for s in spans)
    finally:
        rt.shutdown()


def test_unreachable_collector_fails_open_with_bounded_shutdown() -> None:
    _, config_mod, runtime_mod, hooks_mod = _mods()
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    dead_port = sock.getsockname()[1]
    sock.close()

    cfg = config_mod.load_otel_config(
        None,
        env={
            "OTEL_EXPORTER_OTLP_ENDPOINT": f"http://127.0.0.1:{dead_port}",
            "OTEL_BSP_EXPORT_TIMEOUT": "500",
            "OTEL_METRIC_EXPORT_TIMEOUT": "500",
            "OTEL_METRIC_EXPORT_INTERVAL": "5000",
        },
    )
    rt = runtime_mod.OtelObservabilityRuntime(cfg, shutdown_timeout_s=1.5)
    h = hooks_mod.OtelHooks(rt).handlers()
    h["pre_llm_call"](session_id="s-dead", turn_id="t-dead", platform="cli", model="m")
    h["on_tool_start"](session_id="s-dead", turn_id="t-dead", tool_call_id="tc-d", tool_name="terminal")
    h["post_tool_call"](session_id="s-dead", turn_id="t-dead", tool_call_id="tc-d", tool_name="terminal", status="ok")
    h["on_session_end"](session_id="s-dead", turn_id="t-dead", completed=True)
    start = time.monotonic()
    rt.shutdown()
    elapsed = time.monotonic() - start
    assert elapsed < 2.5, f"shutdown took {elapsed:.2f}s"


def test_per_profile_isolation_and_hot_reload() -> None:
    rt1, h1, exp1, _ = _make_runtime()
    rt2, h2, exp2, _ = _make_runtime()
    h1["pre_llm_call"](session_id="p1", turn_id="t1", platform="cli", model="m1")
    h2["pre_llm_call"](session_id="p2", turn_id="t2", platform="cli", model="m2")
    rt1.shutdown()
    h2["on_session_end"](session_id="p2", turn_id="t2", completed=True)
    rt2._tracer_provider.force_flush()
    assert any(s.attributes.get("hermes.span.shutdown_closed") is True for s in exp1.get_finished_spans())
    p2_spans = exp2.get_finished_spans()
    assert any(s.attributes.get("hermes.turn.outcome") == "completed" for s in p2_spans)
    rt2.shutdown()


def test_real_plugin_discovery(tmp_path: Path, monkeypatch) -> None:
    from hermes_cli.plugins import PluginManager

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", raising=False)
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_METRICS_ENDPOINT", raising=False)
    pm = PluginManager()
    pm.discover_and_load()
    assert "otel-observability" in pm._plugins
    manifest = pm._plugins["otel-observability"].manifest
    assert len(manifest.provides_hooks) == 16


def test_tool_blocked_and_timeout_statuses() -> None:
    from opentelemetry.trace import StatusCode

    rt, h, spans_exp, metric_reader = _make_runtime()
    try:
        h["pre_llm_call"](session_id="s-ts", turn_id="t-ts", platform="cli", model="m-1")
        h["on_tool_start"](session_id="s-ts", turn_id="t-ts", tool_call_id="tc-blk", tool_name="exec")
        h["post_tool_call"](
            session_id="s-ts", turn_id="t-ts", tool_call_id="tc-blk", tool_name="exec",
            status="blocked", error_type="PolicyBlocked", duration_ms=5,
        )
        h["on_tool_start"](session_id="s-ts", turn_id="t-ts", tool_call_id="tc-to1", tool_name="exec")
        h["post_tool_call"](
            session_id="s-ts", turn_id="t-ts", tool_call_id="tc-to1", tool_name="exec",
            status="timeout", error_type="TimeoutError", duration_ms=100,
        )
        h["on_tool_start"](session_id="s-ts", turn_id="t-ts", tool_call_id="tc-to2", tool_name="exec")
        h["post_tool_call"](
            session_id="s-ts", turn_id="t-ts", tool_call_id="tc-to2", tool_name="exec",
            status="timeout", cancellation={"issuer": "timeout", "phase": "running"},
            error_type="TimeoutError", duration_ms=200,
        )
        h["on_session_end"](session_id="s-ts", turn_id="t-ts", completed=True)
        rt._tracer_provider.force_flush()

        tool_spans = [s for s in spans_exp.get_finished_spans() if s.name == "hermes.tool"]
        by_dur = {s.attributes["hermes.tool.duration_ms"]: s for s in tool_spans}
        blk = by_dur[5.0]
        assert blk.attributes["hermes.tool.status"] == "blocked"
        assert blk.attributes["error.type"] == "PolicyBlocked"
        assert blk.status.status_code == StatusCode.UNSET

        to1 = by_dur[100.0]
        assert to1.attributes["hermes.tool.status"] == "timeout"
        assert to1.attributes["error.type"] == "TimeoutError"
        assert to1.status.status_code == StatusCode.ERROR

        to2 = by_dur[200.0]
        assert to2.attributes["hermes.tool.status"] == "timeout"
        assert to2.attributes["hermes.tool.cancelled"] is True
        assert to2.attributes["hermes.tool.cancel_phase"] == "running"
        assert to2.attributes["error.type"] == "TimeoutError"
        assert to2.status.status_code == StatusCode.ERROR

        metrics = _metrics_by_name(metric_reader)
        statuses = {dp.attributes.get("hermes.tool.status") for dp in metrics["hermes.tool.calls"]}
        assert statuses == {"blocked", "timeout"}
    finally:
        rt.shutdown()


def test_auxiliary_cancelled_and_streaming_attr() -> None:
    from opentelemetry.trace import StatusCode

    rt, h, spans_exp, metric_reader = _make_runtime()
    try:
        h["pre_auxiliary_call"](
            aux_task="title", provider="prov-aux", model="m-aux",
            api_request_id="ax-cancel", streaming=True,
        )
        h["post_auxiliary_call"](
            aux_task="title", provider="prov-aux", model="m-aux",
            api_request_id="ax-cancel", outcome="cancelled",
            error_class="none", error_type="CancelledError",
        )
        rt._tracer_provider.force_flush()
        aux_span = _span_by_name(list(spans_exp.get_finished_spans()), "gen_ai.auxiliary")
        assert aux_span.status.status_code == StatusCode.UNSET
        assert "error.type" not in aux_span.attributes
        assert aux_span.attributes["hermes.api.streaming"] is True

        metrics = _metrics_by_name(metric_reader)
        outcomes = {dp.attributes.get("hermes.outcome") for dp in metrics["hermes.auxiliary.requests"]}
        assert outcomes == {"cancelled"}
    finally:
        rt.shutdown()


def test_put_span_after_shutdown_closes_immediately() -> None:
    _, _, runtime_mod, _ = _mods()
    rt, _, _, _ = _make_runtime()
    span = rt.start_span("hermes.turn", kind="internal")
    assert span is not None and span.is_recording()
    rt.shutdown()
    rt.put_span(rt.turns, "t-race", runtime_mod.SpanEntry(span=span, created_mono=rt.now()), session_id="s-race")
    assert len(rt.turns) == 0
    assert not span.is_recording()
    assert "s-race" not in rt._session_to_turn


def test_rotating_compaction_rebinds_session_and_stop_reason_precedence() -> None:
    rt, h, spans_exp, metric_reader = _make_runtime()
    try:
        h["pre_llm_call"](session_id="old-s", turn_id="t-rot", platform="cli", model="m-1")
        h["post_compaction"](
            session_id="new-s", old_session_id="old-s",
            kind="summary", reason="threshold", before_tokens=2000, after_tokens=500,
        )
        h["agent_loop_stopped"](session_key="new-s", platform="cli", reason="Stop requested", invalidation_reason="stop_command")
        # End without turn_id so lookup must hit rebound new-s
        h["on_session_end"](session_id="new-s", completed=True)
        rt._tracer_provider.force_flush()

        spans = list(spans_exp.get_finished_spans())
        turn_span = _span_by_name(spans, "hermes.turn")
        comp_span = _span_by_name(spans, "hermes.compaction")
        assert comp_span.parent.span_id == turn_span.context.span_id
        stopped = next(e for e in turn_span.events if e.name == "hermes.turn.stopped")
        assert stopped.attributes["hermes.turn.stop_reason"] == "stop_command"
        assert len(rt.turns) == 0

        metrics = _metrics_by_name(metric_reader)
        stop_reasons = {dp.attributes.get("hermes.turn.stop_reason") for dp in metrics["hermes.turn.stopped"]}
        assert stop_reasons == {"stop_command"}
    finally:
        rt.shutdown()


def test_nonfinite_metrics_and_shutdown_passes_timeout_and_unregisters_atexit(monkeypatch) -> None:
    import atexit

    unregistered: list[Any] = []
    orig_unregister = atexit.unregister
    monkeypatch.setattr(atexit, "unregister", lambda fn: (unregistered.append(fn), orig_unregister(fn))[1])

    rt, _, _, metric_reader = _make_runtime()
    rt.record_histogram("hermes.tool.duration", float("nan"), {"hermes.tool.name": "exec", "hermes.tool.status": "ok"})
    rt.record_histogram("hermes.tool.duration", float("inf"), {"hermes.tool.name": "exec", "hermes.tool.status": "ok"})
    metrics = _metrics_by_name(metric_reader)
    assert "hermes.tool.duration" not in metrics

    seen_timeouts: list[Any] = []
    orig_mp_shutdown = rt._meter_provider.shutdown

    def _wrapped_mp_shutdown(*, timeout_millis=30000):
        seen_timeouts.append(timeout_millis)
        return orig_mp_shutdown(timeout_millis=timeout_millis)

    rt._meter_provider.shutdown = _wrapped_mp_shutdown
    cb = rt._atexit_cb
    rt.shutdown()
    assert seen_timeouts == [int(rt._shutdown_timeout_s * 1000)]
    assert cb in unregistered
