"""Fail-open Hermes lifecycle hook handlers for OpenTelemetry observability.

Never reads or emits prompt text, responses, tool arguments/results, commands,
raw error messages, subagent goals/summaries, or raw session identifiers.
"""

from __future__ import annotations

import logging
import math
import threading
import time
from collections.abc import Callable, Mapping
from typing import Any

from .runtime import OtelObservabilityRuntime, SpanEntry
from .sanitize import (
    API_OUTCOMES,
    TOOL_STATUSES,
    TURN_OUTCOMES,
    hash_opaque_id,
    normalize_enum,
    normalize_label,
    parse_mcp_tool,
    sanitize_error_type,
    status_code_class,
)

logger = logging.getLogger(__name__)

_LOG_INTERVAL_S = 60.0


def _to_int(raw: Any) -> int | None:
    if isinstance(raw, bool) or raw is None:
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def _to_float(raw: Any) -> float | None:
    if isinstance(raw, bool) or raw is None:
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) else None


def _extract_tokens(usage: Any) -> dict[str, int]:
    if not isinstance(usage, Mapping):
        return {}
    inp = _to_int(usage.get("prompt_tokens"))
    if inp is None:
        inp = _to_int(usage.get("input_tokens"))
    out = _to_int(usage.get("completion_tokens"))
    if out is None:
        out = _to_int(usage.get("output_tokens"))
    tokens: dict[str, int] = {}
    for token_type, raw_val in (
        ("input", inp),
        ("output", out),
        ("cache_read", _to_int(usage.get("cache_read_tokens"))),
        ("cache_write", _to_int(usage.get("cache_write_tokens"))),
    ):
        if raw_val is not None and raw_val >= 0:
            tokens[token_type] = raw_val
    return tokens


def _duration_ms(raw_api_duration: Any, started_mono: float | None, now_mono: float) -> float:
    dur_s = _to_float(raw_api_duration)
    if dur_s is not None and dur_s >= 0:
        return dur_s * 1000.0
    if started_mono is not None:
        return max(0.0, (now_mono - started_mono) * 1000.0)
    return 0.0


def _turn_key(kwargs: Mapping[str, Any]) -> str:
    turn_id = str(kwargs.get("turn_id") or "").strip()
    if turn_id:
        return turn_id
    sid = str(kwargs.get("session_id") or "").strip()
    task_id = str(kwargs.get("task_id") or "").strip()
    return f"{sid}:{task_id}" if (sid or task_id) else ""


def _subagent_key(parent_sid: str, child_sid: str, child_sub_id: str) -> str:
    if parent_sid or child_sid:
        return f"{parent_sid}:{child_sid}"
    return child_sub_id


def _aux_key(kwargs: Mapping[str, Any]) -> str:
    req_id = str(kwargs.get("api_request_id") or "").strip()
    if req_id:
        return req_id
    return "|".join((
        str(kwargs.get("session_id") or ""),
        str(kwargs.get("turn_id") or ""),
        str(kwargs.get("aux_task") or ""),
        str(kwargs.get("provider") or ""),
        str(kwargs.get("model") or ""),
        str(kwargs.get("started_at") or ""),
    ))


class OtelHooks:
    """Translates Hermes lifecycle hook payloads into spans and metrics."""

    def __init__(self, runtime: OtelObservabilityRuntime) -> None:
        self._rt = runtime
        self._err_lock = threading.Lock()
        self._last_err_log: dict[str, float] = {}

    def handlers(self) -> dict[str, Callable[..., None]]:
        return {
            "pre_llm_call": self._wrap("pre_llm_call", self.on_pre_llm_call),
            "post_llm_call": self._wrap("post_llm_call", self.on_post_llm_call),
            "on_session_end": self._wrap("on_session_end", self.on_session_end),
            "agent_loop_stopped": self._wrap("agent_loop_stopped", self.on_agent_loop_stopped),
            "pre_api_request": self._wrap("pre_api_request", self.on_pre_api_request),
            "post_api_request": self._wrap("post_api_request", self.on_post_api_request),
            "api_request_error": self._wrap("api_request_error", self.on_api_request_error),
            "pre_auxiliary_call": self._wrap("pre_auxiliary_call", self.on_pre_auxiliary_call),
            "post_auxiliary_call": self._wrap("post_auxiliary_call", self.on_post_auxiliary_call),
            "on_tool_start": self._wrap("on_tool_start", self.on_tool_start),
            "post_tool_call": self._wrap("post_tool_call", self.on_post_tool_call),
            "subagent_start": self._wrap("subagent_start", self.on_subagent_start),
            "subagent_stop": self._wrap("subagent_stop", self.on_subagent_stop),
            "post_compaction": self._wrap("post_compaction", self.on_post_compaction),
            "on_session_prompt": self._wrap("on_session_prompt", self.on_session_prompt),
            "on_session_prompt_settled": self._wrap("on_session_prompt_settled", self.on_session_prompt_settled),
        }

    def _wrap(self, name: str, fn: Callable[[Mapping[str, Any]], None]) -> Callable[..., None]:
        def _handler(**kwargs: Any) -> None:
            try:
                fn(kwargs)
            except Exception as exc:  # health: allow BLE001 -- fail-open observer hook must never disrupt Hermes execution
                now = time.monotonic()
                should_log = False
                with self._err_lock:
                    if now - self._last_err_log.get(name, -_LOG_INTERVAL_S) >= _LOG_INTERVAL_S:
                        self._last_err_log[name] = now
                        should_log = True
                if should_log:
                    logger.debug("otel-observability hook %s failed: %s", name, type(exc).__name__)

        return _handler

    def _emit_token_usage(self, tokens: Mapping[str, int], provider: str, model: str) -> None:
        for token_type, count in tokens.items():
            if count > 0:
                self._rt.record_counter(
                    "gen_ai.client.token.usage",
                    count,
                    {
                        "gen_ai.provider.name": provider,
                        "gen_ai.request.model": model,
                        "gen_ai.token.type": token_type,
                    },
                )

    def _check_provider_fallback(self, turn: SpanEntry, provider: str, model: str) -> None:
        with self._rt.meta_lock:
            meta = turn.meta
            native_calls = int(meta.get("native_api_calls", 0))
            prev_provider = str(meta.get("last_provider") or "")
            prev_model = str(meta.get("last_model") or "")
            initial_model = str(meta.get("initial_model") or "")
            err_reason = str(meta.get("last_error_reason") or "")

            changed_mid_turn = native_calls > 0 and (provider, model) != (prev_provider, prev_model)
            delegated_fallback = (
                native_calls == 0
                and bool(initial_model)
                and bool(model)
                and initial_model != "unknown"
                and model != "unknown"
                and model != initial_model
            )
            emit_fallback = changed_mid_turn or delegated_fallback
            from_provider = prev_provider or "unknown"
            from_model = prev_model or initial_model
            reason = err_reason or ("delegated_fallback" if delegated_fallback else "route_change")
            if emit_fallback:
                meta["last_error_reason"] = ""
            meta["last_provider"] = provider
            meta["last_model"] = model
            meta["native_api_calls"] = native_calls + 1

        if emit_fallback:
            self._rt.add_event(
                turn.span,
                "hermes.provider.fallback",
                {
                    "hermes.fallback.from_provider": from_provider,
                    "hermes.fallback.from_model": from_model,
                    "hermes.fallback.to_provider": provider,
                    "hermes.fallback.to_model": model,
                    "hermes.fallback.reason": reason,
                },
            )
            self._rt.record_counter(
                "hermes.provider.fallbacks",
                1,
                {
                    "hermes.fallback.from_provider": from_provider,
                    "hermes.fallback.to_provider": provider,
                    "hermes.fallback.reason": reason,
                },
            )

    def on_pre_llm_call(self, kw: Mapping[str, Any]) -> None:
        key = _turn_key(kw)
        if not key:
            return
        sid = str(kw.get("session_id") or "")
        platform = normalize_label(kw.get("platform"), default="unknown")
        model = normalize_label(kw.get("model"), default="unknown")
        attrs = {
            "hermes.session.hash": hash_opaque_id(sid),
            "hermes.turn.id": hash_opaque_id(key),
            "hermes.platform": platform,
            "gen_ai.request.model": model,
            "hermes.turn.is_first": bool(kw.get("is_first_turn")),
            "hermes.turn.has_parent": bool(kw.get("parent_session_id")),
        }
        span = self._rt.start_span("hermes.turn", kind="internal", attributes=attrs)
        entry = SpanEntry(
            span=span,
            created_mono=self._rt.now(),
            meta={
                "turn_key": key,
                "session_id": sid,
                "platform": platform,
                "initial_model": model,
                "last_provider": "",
                "last_model": "",
                "last_error_reason": "",
                "native_api_calls": 0,
                "delegated_api_calls": 0,
                "post_llm_seen": False,
            },
        )
        self._rt.put_span(self._rt.turns, key, entry, session_id=sid)

    def on_post_llm_call(self, kw: Mapping[str, Any]) -> None:
        entry = self._rt.get_turn(str(kw.get("turn_id") or ""), str(kw.get("session_id") or ""))
        if entry is None:
            return
        api_calls = _to_int(kw.get("api_call_count"))
        with self._rt.meta_lock:
            entry.meta["post_llm_seen"] = True
            if api_calls is not None and api_calls > 0:
                entry.meta["delegated_api_calls"] = api_calls

    def on_session_end(self, kw: Mapping[str, Any]) -> None:
        key = _turn_key(kw)
        sid = str(kw.get("session_id") or "")
        entry = self._rt.pop_span(self._rt.turns, key, session_id=sid) if key else None
        if entry is None and sid:
            fallback_entry = self._rt.get_turn("", sid)
            if fallback_entry is not None:
                with self._rt.meta_lock:
                    fallback_key = str(fallback_entry.meta.get("turn_key") or key)
                entry = self._rt.pop_span(self._rt.turns, fallback_key, session_id=sid)
        if kw.get("interrupted"):
            outcome = "interrupted"
        elif kw.get("failed"):
            outcome = "failed"
        else:
            outcome = normalize_enum("completed" if kw.get("completed", True) else "failed", TURN_OUTCOMES, default="completed")

        with self._rt.meta_lock:
            meta_platform = entry.meta.get("platform") if entry else None
            meta_model = entry.meta.get("initial_model") if entry else None
            delegated_calls = int(entry.meta.get("delegated_api_calls", 0)) if entry else 0
            native_calls = int(entry.meta.get("native_api_calls", 0)) if entry else 0
        platform = normalize_label(kw.get("platform") or meta_platform)
        model = normalize_label(kw.get("model") or meta_model)
        delegated = delegated_calls > 0 and native_calls == 0
        duration_ms = max(0.0, (self._rt.now() - entry.created_mono) * 1000.0) if entry else 0.0

        attrs: dict[str, Any] = {
            "hermes.turn.outcome": outcome,
            "hermes.turn.delegated": delegated,
            "hermes.turn.delegated_api_calls": delegated_calls,
            "hermes.turn.exit_reason": normalize_label(kw.get("turn_exit_reason"), default=outcome),
        }
        if kw.get("failure_retryable") is not None:
            attrs["hermes.turn.failure_retryable"] = bool(kw.get("failure_retryable"))
        attempts = _to_int(kw.get("failure_attempts"))
        if attempts is not None:
            attrs["hermes.turn.failure_attempts"] = attempts
        if outcome == "failed":
            attrs["error.type"] = sanitize_error_type(kw.get("failure_class"))

        if entry is not None:
            self._rt.finish_span(entry.span, attributes=attrs, is_error=(outcome == "failed"))

        labels = {
            "hermes.platform": platform,
            "gen_ai.request.model": model,
            "hermes.turn.outcome": outcome,
            "hermes.turn.delegated": delegated,
        }
        self._rt.record_counter("hermes.turns", 1, labels)
        if entry is not None:
            self._rt.record_histogram("hermes.turn.duration", duration_ms, labels)

    def on_agent_loop_stopped(self, kw: Mapping[str, Any]) -> None:
        sid = str(kw.get("session_key") or kw.get("session_id") or "")
        platform = normalize_label(kw.get("platform"), default="unknown")
        stop_reason = normalize_label(kw.get("invalidation_reason") or kw.get("reason"), default="stopped")
        turn = self._rt.get_turn("", sid) if sid else None
        if turn is not None:
            self._rt.add_event(turn.span, "hermes.turn.stopped", {"hermes.turn.stop_reason": stop_reason})
        self._rt.record_counter(
            "hermes.turn.stopped",
            1,
            {"hermes.platform": platform, "hermes.turn.stop_reason": stop_reason},
        )

    def on_pre_api_request(self, kw: Mapping[str, Any]) -> None:
        req_id = str(kw.get("api_request_id") or "").strip()
        turn_id = str(kw.get("turn_id") or "").strip()
        sid = str(kw.get("session_id") or "")
        provider = normalize_label(kw.get("provider"), default="unknown")
        model = normalize_label(kw.get("model"), default="unknown")
        retry_count = _to_int(kw.get("retry_count")) or 0

        turn = self._rt.get_turn(turn_id, sid)
        if turn is not None:
            self._check_provider_fallback(turn, provider, model)
        if retry_count > 0:
            self._rt.record_counter(
                "hermes.provider.retries",
                1,
                {"gen_ai.provider.name": provider, "gen_ai.request.model": model},
            )

        attrs: dict[str, Any] = {
            "gen_ai.operation.name": "chat",
            "gen_ai.provider.name": provider,
            "gen_ai.request.model": model,
            "hermes.api.mode": normalize_label(kw.get("api_mode"), default="unknown"),
            "hermes.api.retry_count": retry_count,
        }
        for src, dst in (
            ("api_call_count", "hermes.api.call_count"),
            ("message_count", "hermes.api.message_count"),
            ("approx_input_tokens", "hermes.api.approx_tokens"),
        ):
            val = _to_int(kw.get(src))
            if val is not None:
                attrs[dst] = val
        if kw.get("streaming") is not None:
            attrs["hermes.api.streaming"] = bool(kw.get("streaming"))

        if req_id:
            span = self._rt.start_span(
                "gen_ai.chat",
                kind="client",
                parent_span=(turn.span if turn is not None else None),
                attributes=attrs,
            )
            self._rt.put_span(
                self._rt.api_requests,
                req_id,
                SpanEntry(
                    span=span,
                    created_mono=self._rt.now(),
                    meta={"provider": provider, "model": model, "started_at": _to_float(kw.get("started_at"))},
                ),
            )

    def on_post_api_request(self, kw: Mapping[str, Any]) -> None:
        req_id = str(kw.get("api_request_id") or "").strip()
        entry = self._rt.pop_span(self._rt.api_requests, req_id) if req_id else None
        provider = normalize_label(kw.get("provider") or (entry.meta.get("provider") if entry else None))
        model = normalize_label(kw.get("model") or (entry.meta.get("model") if entry else None))
        tokens = _extract_tokens(kw.get("usage"))
        duration_ms = _duration_ms(kw.get("api_duration"), entry.created_mono if entry else None, self._rt.now())

        attrs: dict[str, Any] = {}
        if kw.get("response_model"):
            attrs["gen_ai.response.model"] = normalize_label(kw.get("response_model"))
        if kw.get("finish_reason"):
            attrs["gen_ai.response.finish_reasons"] = [normalize_label(kw.get("finish_reason"))]
        if "input" in tokens:
            attrs["gen_ai.usage.input_tokens"] = tokens["input"]
        if "output" in tokens:
            attrs["gen_ai.usage.output_tokens"] = tokens["output"]
        if "cache_read" in tokens:
            attrs["hermes.usage.cache_read_tokens"] = tokens["cache_read"]
        if "cache_write" in tokens:
            attrs["hermes.usage.cache_write_tokens"] = tokens["cache_write"]
        tool_call_count = _to_int(kw.get("assistant_tool_call_count"))
        if tool_call_count is not None:
            attrs["hermes.api.tool_call_count"] = tool_call_count

        started_at = _to_float(kw.get("started_at"))
        if started_at is None and entry is not None:
            started_at = _to_float(entry.meta.get("started_at"))
        first_chunk_at = _to_float(kw.get("first_chunk_at"))
        ttfb_ms: float | None = None
        if started_at is not None and first_chunk_at is not None and first_chunk_at >= started_at:
            ttfb_ms = (first_chunk_at - started_at) * 1000.0
            attrs["hermes.api.ttfb_ms"] = ttfb_ms

        if entry is not None:
            self._rt.finish_span(entry.span, attributes=attrs, is_error=False)

        labels = {
            "gen_ai.provider.name": provider,
            "gen_ai.request.model": model,
            "hermes.outcome": normalize_enum("ok", API_OUTCOMES),
        }
        self._rt.record_counter("hermes.provider.requests", 1, labels)
        self._rt.record_histogram("hermes.provider.duration", duration_ms, labels)
        if ttfb_ms is not None:
            self._rt.record_histogram(
                "hermes.provider.ttfb",
                ttfb_ms,
                {"gen_ai.provider.name": provider, "gen_ai.request.model": model},
            )
        self._emit_token_usage(tokens, provider, model)

    def on_api_request_error(self, kw: Mapping[str, Any]) -> None:
        req_id = str(kw.get("api_request_id") or "").strip()
        entry = self._rt.pop_span(self._rt.api_requests, req_id) if req_id else None
        provider = normalize_label(kw.get("provider") or (entry.meta.get("provider") if entry else None))
        model = normalize_label(kw.get("model") or (entry.meta.get("model") if entry else None))
        duration_ms = _duration_ms(kw.get("api_duration"), entry.created_mono if entry else None, self._rt.now())

        raw_error = kw.get("error")
        exc_type = raw_error.get("type") if isinstance(raw_error, Mapping) else None
        error_type = sanitize_error_type(kw.get("reason"), exc_type)
        raw_status = _to_int(kw.get("status_code"))
        sc_class = status_code_class(raw_status)

        turn = self._rt.get_turn(str(kw.get("turn_id") or ""), str(kw.get("session_id") or ""))
        if turn is not None:
            with self._rt.meta_lock:
                turn.meta["last_error_reason"] = error_type

        attrs: dict[str, Any] = {"error.type": error_type}
        if raw_status is not None:
            attrs["http.response.status_code"] = raw_status
        if kw.get("retryable") is not None:
            attrs["hermes.api.retryable"] = bool(kw.get("retryable"))
        if entry is not None:
            self._rt.finish_span(entry.span, attributes=attrs, is_error=True)

        req_labels = {
            "gen_ai.provider.name": provider,
            "gen_ai.request.model": model,
            "hermes.outcome": normalize_enum("error", API_OUTCOMES),
        }
        self._rt.record_counter("hermes.provider.requests", 1, req_labels)
        self._rt.record_histogram("hermes.provider.duration", duration_ms, req_labels)
        self._rt.record_counter(
            "hermes.provider.errors",
            1,
            {
                "gen_ai.provider.name": provider,
                "gen_ai.request.model": model,
                "error.type": error_type,
                "http.response.status_code_class": sc_class,
            },
        )

    def on_pre_auxiliary_call(self, kw: Mapping[str, Any]) -> None:
        key = _aux_key(kw)
        aux_task = normalize_label(kw.get("aux_task"), default="unknown")
        provider = normalize_label(kw.get("provider"), default="unknown")
        model = normalize_label(kw.get("model"), default="unknown")
        turn = self._rt.get_turn(str(kw.get("turn_id") or ""), str(kw.get("session_id") or ""))
        attrs: dict[str, Any] = {
            "gen_ai.operation.name": "auxiliary",
            "hermes.aux.task": aux_task,
            "gen_ai.provider.name": provider,
            "gen_ai.request.model": model,
            "hermes.api.mode": normalize_label(kw.get("api_mode"), default="unknown"),
            "hermes.api.retry_count": _to_int(kw.get("retry_count")) or 0,
        }
        if kw.get("streaming") is not None:
            attrs["hermes.api.streaming"] = bool(kw.get("streaming"))
        span = self._rt.start_span(
            "gen_ai.auxiliary",
            kind="client",
            parent_span=(turn.span if turn is not None else None),
            attributes=attrs,
        )
        self._rt.put_span(
            self._rt.aux_calls,
            key,
            SpanEntry(
                span=span,
                created_mono=self._rt.now(),
                meta={"aux_task": aux_task, "provider": provider, "model": model},
            ),
        )

    def on_post_auxiliary_call(self, kw: Mapping[str, Any]) -> None:
        key = _aux_key(kw)
        entry = self._rt.pop_span(self._rt.aux_calls, key)
        aux_task = normalize_label(kw.get("aux_task") or (entry.meta.get("aux_task") if entry else None))
        provider = normalize_label(kw.get("provider") or (entry.meta.get("provider") if entry else None))
        model = normalize_label(kw.get("model") or (entry.meta.get("model") if entry else None))
        duration_ms = _duration_ms(kw.get("api_duration"), entry.created_mono if entry else None, self._rt.now())
        raw_outcome = str(kw.get("outcome") or "").strip().lower()
        raw_err_class = str(kw.get("error_class") or "").strip().lower()
        if raw_outcome == "cancelled":
            outcome = "cancelled"
            is_error = False
        elif raw_outcome == "failed" or kw.get("error_type") is not None or raw_err_class not in {"", "none"}:
            outcome = "error"
            is_error = True
        else:
            outcome = "ok"
            is_error = False

        tokens = _extract_tokens(kw.get("usage"))
        attrs: dict[str, Any] = {}
        if "input" in tokens:
            attrs["gen_ai.usage.input_tokens"] = tokens["input"]
        if "output" in tokens:
            attrs["gen_ai.usage.output_tokens"] = tokens["output"]
        if is_error:
            attrs["error.type"] = sanitize_error_type(kw.get("error_class"), kw.get("error_type"))
        if entry is not None:
            self._rt.finish_span(entry.span, attributes=attrs, is_error=is_error)

        labels = {
            "hermes.aux.task": aux_task,
            "gen_ai.provider.name": provider,
            "hermes.outcome": outcome,
        }
        self._rt.record_counter("hermes.auxiliary.requests", 1, labels)
        self._rt.record_histogram("hermes.auxiliary.duration", duration_ms, labels)
        self._emit_token_usage(tokens, provider, model)

    def on_tool_start(self, kw: Mapping[str, Any]) -> None:
        call_id = str(kw.get("tool_call_id") or "").strip()
        tool_name = normalize_label(kw.get("tool_name"), default="unknown")
        is_mcp, mcp_server = parse_mcp_tool(kw.get("tool_name"))
        turn = self._rt.get_turn(str(kw.get("turn_id") or ""), str(kw.get("session_id") or ""))
        attrs: dict[str, Any] = {
            "hermes.tool.name": tool_name,
            "hermes.tool.is_mcp": is_mcp,
        }
        if mcp_server:
            attrs["hermes.mcp.server"] = mcp_server
        if not call_id:
            return
        span = self._rt.start_span(
            "hermes.tool",
            kind="internal",
            parent_span=(turn.span if turn is not None else None),
            attributes=attrs,
        )
        self._rt.put_span(
            self._rt.tools,
            call_id,
            SpanEntry(
                span=span,
                created_mono=self._rt.now(),
                meta={"tool_name": tool_name, "is_mcp": is_mcp},
            ),
        )

    def on_post_tool_call(self, kw: Mapping[str, Any]) -> None:
        call_id = str(kw.get("tool_call_id") or "").strip()
        entry = self._rt.pop_span(self._rt.tools, call_id) if call_id else None
        tool_name = normalize_label(kw.get("tool_name") or (entry.meta.get("tool_name") if entry else None))
        is_mcp, _ = parse_mcp_tool(kw.get("tool_name") or tool_name)
        if entry is not None and "is_mcp" in entry.meta:
            is_mcp = bool(entry.meta["is_mcp"])

        cancellation = kw.get("cancellation")
        cancelled = isinstance(cancellation, Mapping)
        raw_status = normalize_enum(kw.get("status"), TOOL_STATUSES, default="unknown")
        if raw_status == "timeout":
            status = "timeout"
        elif cancelled:
            status = "cancelled"
        elif raw_status != "unknown":
            status = raw_status
        else:
            status = "unknown"

        raw_dur = _to_float(kw.get("duration_ms"))
        if raw_dur is not None and raw_dur >= 0:
            duration_ms = raw_dur
        elif entry is not None:
            duration_ms = max(0.0, (self._rt.now() - entry.created_mono) * 1000.0)
        else:
            duration_ms = 0.0

        attrs: dict[str, Any] = {
            "hermes.tool.status": status,
            "hermes.tool.duration_ms": duration_ms,
            "hermes.tool.cancelled": cancelled,
        }
        if cancelled:
            attrs["hermes.tool.cancel_phase"] = normalize_label(cancellation.get("phase"), default="unknown")
        if status in {"error", "timeout"} or (status == "blocked" and kw.get("error_type") is not None):
            attrs["error.type"] = sanitize_error_type(None, kw.get("error_type"))

        if entry is not None:
            self._rt.finish_span(entry.span, attributes=attrs, is_error=(status in {"error", "timeout"}))

        self._rt.record_counter(
            "hermes.tool.calls",
            1,
            {"hermes.tool.name": tool_name, "hermes.tool.is_mcp": is_mcp, "hermes.tool.status": status},
        )
        self._rt.record_histogram(
            "hermes.tool.duration",
            duration_ms,
            {"hermes.tool.name": tool_name, "hermes.tool.status": status},
        )

    def on_subagent_start(self, kw: Mapping[str, Any]) -> None:
        parent_sid = str(kw.get("parent_session_id") or "")
        child_sid = str(kw.get("child_session_id") or "")
        child_sub_id = str(kw.get("child_subagent_id") or "")
        key = _subagent_key(parent_sid, child_sid, child_sub_id)
        if not key:
            return
        role = normalize_label(kw.get("child_role"), default="unknown")
        turn = self._rt.get_turn(str(kw.get("parent_turn_id") or ""), parent_sid)
        attrs = {
            "hermes.subagent.role": role,
            "hermes.subagent.child_session_hash": hash_opaque_id(child_sid or child_sub_id),
        }
        span = self._rt.start_span(
            "hermes.subagent",
            kind="internal",
            parent_span=(turn.span if turn is not None else None),
            attributes=attrs,
        )
        self._rt.put_span(
            self._rt.subagents,
            key,
            SpanEntry(span=span, created_mono=self._rt.now(), meta={"role": role}),
        )

    def on_subagent_stop(self, kw: Mapping[str, Any]) -> None:
        parent_sid = str(kw.get("parent_session_id") or "")
        child_sid = str(kw.get("child_session_id") or "")
        key = _subagent_key(parent_sid, child_sid, "")
        entry = self._rt.pop_span(self._rt.subagents, key) if key else None
        role = normalize_label(kw.get("child_role") or (entry.meta.get("role") if entry else None))
        status = normalize_label(kw.get("child_status"), default="unknown")
        raw_dur = _to_float(kw.get("duration_ms"))
        if raw_dur is not None and raw_dur >= 0:
            duration_ms = raw_dur
        elif entry is not None:
            duration_ms = max(0.0, (self._rt.now() - entry.created_mono) * 1000.0)
        else:
            duration_ms = 0.0

        attrs = {"hermes.subagent.status": status, "hermes.subagent.duration_ms": duration_ms}
        if entry is not None:
            self._rt.finish_span(entry.span, attributes=attrs, is_error=(status == "failed" or status == "error"))

        labels = {"hermes.subagent.role": role, "hermes.subagent.status": status}
        self._rt.record_counter("hermes.subagents", 1, labels)
        self._rt.record_histogram("hermes.subagent.duration", duration_ms, labels)

    def on_post_compaction(self, kw: Mapping[str, Any]) -> None:
        sid = str(kw.get("session_id") or "")
        old_sid = str(kw.get("old_session_id") or "")
        turn = self._rt.get_turn("", sid) if sid else None
        if turn is None and old_sid:
            turn = self._rt.get_turn("", old_sid)
            if turn is not None and sid and sid != old_sid:
                with self._rt.meta_lock:
                    turn_key = str(turn.meta.get("turn_key") or "")
                self._rt.rebind_session(old_sid, sid, turn_key)
        kind = normalize_label(kw.get("kind"), default="unknown")
        reason = normalize_label(kw.get("reason"), default="unknown")
        before = _to_int(kw.get("before_tokens"))
        after = _to_int(kw.get("after_tokens"))
        removed = _to_int(kw.get("messages_removed"))
        saved: int | None = max(0, before - after) if (before is not None and after is not None) else None

        attrs: dict[str, Any] = {
            "hermes.compaction.kind": kind,
            "hermes.compaction.reason": reason,
        }
        if before is not None:
            attrs["hermes.compaction.before_tokens"] = before
        if after is not None:
            attrs["hermes.compaction.after_tokens"] = after
        if removed is not None:
            attrs["hermes.compaction.messages_removed"] = removed
        if saved is not None:
            attrs["hermes.compaction.tokens_saved"] = saved

        span = self._rt.start_span(
            "hermes.compaction",
            kind="internal",
            parent_span=(turn.span if turn is not None else None),
            attributes=attrs,
        )
        self._rt.finish_span(span)
        self._rt.record_counter(
            "hermes.compactions",
            1,
            {"hermes.compaction.kind": kind, "hermes.compaction.reason": reason},
        )
        if saved is not None:
            self._rt.record_histogram("hermes.compaction.tokens_saved", saved, {"hermes.compaction.kind": kind})

    def on_session_prompt(self, kw: Mapping[str, Any]) -> None:
        prompt_id = str(kw.get("prompt_id") or "").strip()
        if not prompt_id:
            return
        sid = str(kw.get("session_id") or "")
        kind = normalize_label(kw.get("kind"), default="unknown")
        turn = self._rt.get_turn("", sid) if sid else None
        span = self._rt.start_span(
            "hermes.prompt_wait",
            kind="internal",
            parent_span=(turn.span if turn is not None else None),
            attributes={"hermes.prompt.kind": kind},
        )
        self._rt.put_span(
            self._rt.prompts,
            prompt_id,
            SpanEntry(span=span, created_mono=self._rt.now(), meta={"kind": kind}),
        )

    def on_session_prompt_settled(self, kw: Mapping[str, Any]) -> None:
        prompt_id = str(kw.get("prompt_id") or "").strip()
        entry = self._rt.pop_span(self._rt.prompts, prompt_id) if prompt_id else None
        kind = normalize_label(kw.get("kind") or (entry.meta.get("kind") if entry else None))
        settle_reason = normalize_label(kw.get("reason"), default="settled")
        duration_ms = max(0.0, (self._rt.now() - entry.created_mono) * 1000.0) if entry else 0.0

        if entry is not None:
            self._rt.finish_span(
                entry.span,
                attributes={"hermes.prompt.settle_reason": settle_reason, "hermes.prompt.duration_ms": duration_ms},
            )
        self._rt.record_counter(
            "hermes.prompt.waits",
            1,
            {"hermes.prompt.kind": kind, "hermes.prompt.settle_reason": settle_reason},
        )
        if entry is not None:
            self._rt.record_histogram("hermes.prompt.wait.duration", duration_ms, {"hermes.prompt.kind": kind})
