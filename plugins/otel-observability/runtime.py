"""Isolated OpenTelemetry TracerProvider/MeterProvider runtime and bounded span registry."""

from __future__ import annotations

import atexit
import contextvars
import logging
import math
import threading
import time
import weakref
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from .config import OtelConfig
from .sanitize import sanitize_attributes, sanitize_metric_labels

logger = logging.getLogger(__name__)


@dataclass
class SpanEntry:
    """Tracked in-flight span paired with its monotonic creation timestamp."""

    span: Any
    created_mono: float
    meta: dict[str, Any] = field(default_factory=dict)


class _BoundedSpanMap:
    """Insertion-ordered bounded map with TTL eviction and clean span closure."""

    def __init__(self, max_active: int, ttl_s: float) -> None:
        self._max_active = max(1, max_active)
        self._ttl_s = max(1.0, ttl_s)
        self._entries: dict[str, SpanEntry] = {}

    def __len__(self) -> int:
        return len(self._entries)

    def get(self, key: str) -> SpanEntry | None:
        return self._entries.get(key)

    def pop(self, key: str) -> SpanEntry | None:
        return self._entries.pop(key, None)

    def put(self, key: str, entry: SpanEntry, now: float) -> list[SpanEntry]:
        evicted = self.sweep_expired(now)
        if key in self._entries:
            evicted.append(self._entries.pop(key))
        while len(self._entries) >= self._max_active:
            oldest_key = next(iter(self._entries))
            evicted.append(self._entries.pop(oldest_key))
        self._entries[key] = entry
        return evicted

    def sweep_expired(self, now: float) -> list[SpanEntry]:
        expired_keys = [k for k, v in self._entries.items() if now - v.created_mono >= self._ttl_s]
        return [self._entries.pop(k) for k in expired_keys]

    def drain(self) -> list[SpanEntry]:
        items = list(self._entries.values())
        self._entries.clear()
        return items


def _close_evicted(entries: list[SpanEntry], attr_key: str) -> None:
    for entry in entries:
        try:
            entry.span.set_attribute(attr_key, True)
            entry.span.end()
        except Exception as exc:  # health: allow BLE001 -- fail-open eviction cleanup must never raise
            logger.debug("otel-observability evicted span close failed: %s", type(exc).__name__)


class OtelObservabilityRuntime:
    """Owns an isolated TracerProvider, MeterProvider, bounded registries, and metrics."""

    def __init__(
        self,
        config: OtelConfig,
        *,
        span_exporter: Any = None,
        metric_reader: Any = None,
        clock: Callable[[], float] = time.monotonic,
        max_active: int = 2048,
        turn_ttl_s: float = 7200.0,
        child_ttl_s: float = 1800.0,
        shutdown_timeout_s: float = 2.0,
    ) -> None:
        self.config = config
        self._clock = clock
        self._max_active = max(1, max_active)
        self._shutdown_timeout_s = max(0.1, min(2.0, shutdown_timeout_s))
        self._lock = threading.Lock()
        self.meta_lock = threading.Lock()
        self._closed = False

        self.turns = _BoundedSpanMap(self._max_active, turn_ttl_s)
        self.api_requests = _BoundedSpanMap(self._max_active, child_ttl_s)
        self.aux_calls = _BoundedSpanMap(self._max_active, child_ttl_s)
        self.tools = _BoundedSpanMap(self._max_active, child_ttl_s)
        self.subagents = _BoundedSpanMap(self._max_active, turn_ttl_s)
        self.prompts = _BoundedSpanMap(self._max_active, child_ttl_s)
        self._session_to_turn: dict[str, str] = {}

        self._tracer_provider: Any = None
        self._meter_provider: Any = None
        self._tracer: Any = None
        self._meter: Any = None
        self._trace_mod: Any = None
        self._status_code_error: Any = None
        self._span_kind_client: Any = None
        self._span_kind_internal: Any = None
        self._instruments: dict[str, Any] = {}

        self._init_providers(span_exporter=span_exporter, metric_reader=metric_reader)
        weak_self = weakref.ref(self)
        self._atexit_cb: Callable[[], None] = lambda: _atexit_shutdown(weak_self)
        atexit.register(self._atexit_cb)

    def _init_providers(self, *, span_exporter: Any, metric_reader: Any) -> None:
        from opentelemetry import trace as otel_trace
        from opentelemetry.sdk.metrics import MeterProvider
        from opentelemetry.sdk.resources import Resource
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import BatchSpanProcessor
        from opentelemetry.trace import SpanKind, StatusCode

        self._trace_mod = otel_trace
        self._status_code_error = StatusCode.ERROR
        self._span_kind_client = SpanKind.CLIENT
        self._span_kind_internal = SpanKind.INTERNAL

        resource = Resource.create(self.config.resource_attributes)
        headers = self.config.headers or None

        if self.config.traces_enabled:
            exporter = span_exporter
            if exporter is None:
                from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

                exporter = OTLPSpanExporter(
                    endpoint=self.config.traces_endpoint,
                    headers=headers,
                    timeout=self.config.bsp_export_timeout_ms / 1000.0,
                )
            self._tracer_provider = TracerProvider(resource=resource)
            self._tracer_provider.add_span_processor(
                BatchSpanProcessor(
                    exporter,
                    max_queue_size=self.config.bsp_max_queue_size,
                    schedule_delay_millis=self.config.bsp_schedule_delay_ms,
                    max_export_batch_size=self.config.bsp_max_export_batch_size,
                    export_timeout_millis=self.config.bsp_export_timeout_ms,
                )
            )
            self._tracer = self._tracer_provider.get_tracer("hermes.otel_observability", "0.1.0")

        if self.config.metrics_enabled:
            reader = metric_reader
            if reader is None:
                from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
                from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader

                exporter = OTLPMetricExporter(
                    endpoint=self.config.metrics_endpoint,
                    headers=headers,
                    timeout=self.config.metric_export_timeout_ms / 1000.0,
                )
                reader = PeriodicExportingMetricReader(
                    exporter,
                    export_interval_millis=self.config.metric_export_interval_ms,
                    export_timeout_millis=self.config.metric_export_timeout_ms,
                )
            self._meter_provider = MeterProvider(resource=resource, metric_readers=[reader])
            self._meter = self._meter_provider.get_meter("hermes.otel_observability", "0.1.0")
            self._create_instruments()

    def _create_instruments(self) -> None:
        meter = self._meter
        counter_specs = (
            ("hermes.turns", "{turn}", "Completed, failed, or interrupted turns."),
            ("hermes.turn.stopped", "{stop}", "Stopped agent loop events."),
            ("hermes.provider.requests", "{request}", "Provider API requests."),
            ("hermes.provider.retries", "{retry}", "Provider API retries."),
            ("hermes.provider.errors", "{error}", "Provider API errors."),
            ("hermes.provider.fallbacks", "{fallback}", "Mid-turn provider/model fallbacks."),
            ("gen_ai.client.token.usage", "{token}", "Token usage across provider and auxiliary calls."),
            ("hermes.auxiliary.requests", "{request}", "Auxiliary LLM requests."),
            ("hermes.tool.calls", "{call}", "Tool executions."),
            ("hermes.subagents", "{subagent}", "Subagent executions."),
            ("hermes.compactions", "{compaction}", "Context compaction events."),
            ("hermes.prompt.waits", "{prompt}", "Human prompt/approval waits."),
        )
        histogram_specs = (
            ("hermes.turn.duration", "ms", "Turn wall-clock duration."),
            ("hermes.provider.duration", "ms", "Provider API request duration."),
            ("hermes.provider.ttfb", "ms", "Provider API time to first stream chunk."),
            ("hermes.auxiliary.duration", "ms", "Auxiliary LLM request duration."),
            ("hermes.tool.duration", "ms", "Tool execution duration."),
            ("hermes.subagent.duration", "ms", "Subagent wall-clock duration."),
            ("hermes.compaction.tokens_saved", "{token}", "Tokens saved by context compaction."),
            ("hermes.prompt.wait.duration", "ms", "Duration a human prompt remained open."),
        )
        for name, unit, desc in counter_specs:
            self._instruments[name] = meter.create_counter(name, unit=unit, description=desc)
        for name, unit, desc in histogram_specs:
            self._instruments[name] = meter.create_histogram(name, unit=unit, description=desc)

    def now(self) -> float:
        return self._clock()

    def start_span(
        self,
        name: str,
        *,
        kind: str = "internal",
        parent_span: Any = None,
        attributes: Mapping[str, Any] | None = None,
    ) -> Any:
        if self._tracer is None or self._closed:
            return None
        context = self._trace_mod.set_span_in_context(parent_span) if parent_span is not None else None
        span_kind = self._span_kind_client if kind == "client" else self._span_kind_internal
        clean_attrs = sanitize_attributes(attributes or {})
        return self._tracer.start_span(name, context=context, kind=span_kind, attributes=clean_attrs)

    def finish_span(
        self,
        span: Any,
        *,
        attributes: Mapping[str, Any] | None = None,
        is_error: bool = False,
    ) -> None:
        if span is None:
            return
        if attributes:
            for key, value in sanitize_attributes(attributes).items():
                span.set_attribute(key, value)
        if is_error and self._status_code_error is not None:
            span.set_status(self._status_code_error)
        span.end()

    def add_event(self, span: Any, name: str, attributes: Mapping[str, Any] | None = None) -> None:
        if span is None:
            return
        span.add_event(name, attributes=sanitize_attributes(attributes or {}))

    def record_counter(self, name: str, value: float, labels: Mapping[str, Any] | None = None) -> None:
        inst = self._instruments.get(name)
        if inst is None or self._closed:
            return
        inst.add(value, attributes=sanitize_metric_labels(labels or {}))

    def record_histogram(self, name: str, value: float, labels: Mapping[str, Any] | None = None) -> None:
        inst = self._instruments.get(name)
        if inst is None or self._closed:
            return
        if not math.isfinite(value) or value < 0:
            return
        inst.record(value, attributes=sanitize_metric_labels(labels or {}))

    def put_span(self, table: _BoundedSpanMap, key: str, entry: SpanEntry, *, session_id: str = "") -> None:
        with self._lock:
            if self._closed:
                closed_now = True
                evicted: list[SpanEntry] = []
            else:
                closed_now = False
                evicted = table.put(key, entry, self.now())
                if session_id and table is self.turns:
                    self._bind_session_locked(session_id, key)
        if closed_now:
            _close_evicted([entry], "hermes.span.shutdown_closed")
            return
        _close_evicted(evicted, "hermes.span.evicted")

    def rebind_session(self, old_session_id: str, new_session_id: str, turn_key: str) -> None:
        """Re-point an active turn's session lookup after rotating compaction."""
        if not new_session_id or not turn_key or old_session_id == new_session_id:
            return
        with self._lock:
            if self._closed or self.turns.get(turn_key) is None:
                return
            if old_session_id and self._session_to_turn.get(old_session_id) == turn_key:
                self._session_to_turn.pop(old_session_id, None)
            self._bind_session_locked(new_session_id, turn_key)

    def pop_span(self, table: _BoundedSpanMap, key: str, *, session_id: str = "") -> SpanEntry | None:
        with self._lock:
            entry = table.pop(key)
            if session_id and table is self.turns and self._session_to_turn.get(session_id) == key:
                self._session_to_turn.pop(session_id, None)
        return entry

    def get_turn(self, turn_id: str = "", session_id: str = "") -> SpanEntry | None:
        with self._lock:
            if turn_id:
                entry = self.turns.get(turn_id)
                if entry is not None:
                    return entry
            if session_id:
                mapped = self._session_to_turn.get(session_id)
                if mapped:
                    return self.turns.get(mapped)
        return None

    def sweep_stale(self) -> int:
        now = self.now()
        evicted: list[SpanEntry] = []
        with self._lock:
            for table in (self.turns, self.api_requests, self.aux_calls, self.tools, self.subagents, self.prompts):
                evicted.extend(table.sweep_expired(now))
            self._prune_session_index_locked()
        _close_evicted(evicted, "hermes.span.evicted")
        return len(evicted)

    def _bind_session_locked(self, session_id: str, turn_key: str) -> None:
        if session_id in self._session_to_turn:
            self._session_to_turn.pop(session_id)
        while len(self._session_to_turn) >= self._max_active:
            oldest = next(iter(self._session_to_turn))
            self._session_to_turn.pop(oldest)
        self._session_to_turn[session_id] = turn_key

    def _prune_session_index_locked(self) -> None:
        stale = [sid for sid, tkey in self._session_to_turn.items() if self.turns.get(tkey) is None]
        for sid in stale:
            self._session_to_turn.pop(sid, None)

    def shutdown(self) -> None:
        """Close active spans and flush/stop providers within ``shutdown_timeout_s``."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            orphans: list[SpanEntry] = []
            for table in (self.prompts, self.tools, self.aux_calls, self.api_requests, self.subagents, self.turns):
                orphans.extend(table.drain())
            self._session_to_turn.clear()

        _close_evicted(orphans, "hermes.span.shutdown_closed")
        atexit.unregister(self._atexit_cb)
        tp = self._tracer_provider
        mp = self._meter_provider
        if tp is None and mp is None:
            return

        timeout_ms = int(self._shutdown_timeout_s * 1000)

        def _flush_and_stop() -> None:
            if tp is not None:
                try:
                    tp.force_flush(timeout_millis=timeout_ms)
                except Exception as exc:  # health: allow BLE001 -- best-effort flush during bounded shutdown
                    logger.debug("otel-observability tracer force_flush failed: %s", type(exc).__name__)
                try:
                    tp.shutdown()
                except Exception as exc:  # health: allow BLE001 -- best-effort provider shutdown
                    logger.debug("otel-observability tracer shutdown failed: %s", type(exc).__name__)
            if mp is not None:
                try:
                    mp.shutdown(timeout_millis=timeout_ms)
                except TypeError:
                    try:
                        mp.shutdown()
                    except Exception as exc:  # health: allow BLE001 -- best-effort provider shutdown
                        logger.debug("otel-observability meter shutdown failed: %s", type(exc).__name__)
                except Exception as exc:  # health: allow BLE001 -- best-effort provider shutdown
                    logger.debug("otel-observability meter shutdown failed: %s", type(exc).__name__)

        ctx = contextvars.copy_context()
        worker = threading.Thread(  # health: allow HX012 -- stdlib-only plugin copies context explicitly without core import
            target=ctx.run,
            args=(_flush_and_stop,),
            daemon=True,
            name="otel-obs-shutdown",
        )
        worker.start()
        worker.join(timeout=self._shutdown_timeout_s)


def _atexit_shutdown(weak_runtime: weakref.ReferenceType[OtelObservabilityRuntime]) -> None:
    runtime = weak_runtime()
    if runtime is not None:
        runtime.shutdown()
