"""Stateful event projector for T3 Code OrchestrationV2 thread streams.

Translates ``OrchestrationV2ThreadStreamItem`` payloads (``kind``: ``"snapshot"``,
``"event"``, ``"synchronized"``) into Hermes streaming callbacks and OpenAI-shaped
transcript messages with:
- Idempotent ``event.sequence <= last_sequence`` deduplication.
- Incremental text and reasoning delta computation per ``itemId``.
- Deterministic ``call_id = f"t3_{item_id}"`` tool progress tracking with sanitized previews.
- Clear diagnostics on interactive ``approval_request`` / ``user_input_request`` stalls.
- Authoritative reconciliation via ``orchestration.getThreadProjection``, empty-completion
  detection with re-auth hints, and strict user/assistant alternation.
"""

from __future__ import annotations

import hashlib
import inspect
import json
import logging
import re
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

__all__ = [
    "ACTIVE_RUN_STATUSES",
    "EMPTY_COMPLETION_REAUTH_HINT",
    "INTERACTIVE_BLOCK_ITEM_TYPES",
    "TERMINAL_RUN_STATUSES",
    "TOOL_ITEM_TYPES",
    "T3EventProjector",
    "T3TurnResult",
    "deterministic_call_id",
    "sanitize_preview",
]

logger = logging.getLogger(__name__)

ACTIVE_RUN_STATUSES: frozenset[str] = frozenset({"preparing", "starting", "running", "queued"})
TERMINAL_RUN_STATUSES: frozenset[str] = frozenset({
    "completed",
    "failed",
    "interrupted",
    "cancelled",
    "aborted",
    "stopped",
})
INTERRUPTED_RUN_STATUSES: frozenset[str] = frozenset({"interrupted", "cancelled", "aborted", "stopped"})
TOOL_ITEM_TYPES: frozenset[str] = frozenset({
    "command_execution",
    "file_change",
    "file_search",
    "web_search",
    "mcp_tool_call",
    "tool_call",
    "dynamic_tool_call",
    "tool",
})
INTERACTIVE_BLOCK_ITEM_TYPES: frozenset[str] = frozenset({
    "approval_request",
    "user_input_request",
})
_COMPLETED_TOOL_STATUSES: frozenset[str] = frozenset({
    "completed",
    "failed",
    "error",
    "errored",
    "succeeded",
    "success",
    "done",
    "applied",
    "cancelled",
    "aborted",
})
_ERROR_TOOL_STATUSES: frozenset[str] = frozenset({"failed", "error", "errored"})
_RESOLVED_APPROVAL_STATUSES: frozenset[str] = frozenset({
    "approved",
    "completed",
    "resolved",
    "accepted",
    "answered",
    "succeeded",
    "success",
    "done",
})
_DENIED_APPROVAL_STATUSES: frozenset[str] = frozenset({
    "denied",
    "rejected",
    "cancelled",
    "aborted",
    "declined",
})

EMPTY_COMPLETION_REAUTH_HINT = (
    "T3 run completed with empty assistant output and no tool calls. "
    "The harness OAuth session or provider credential may have expired — "
    "check provider login on the T3 host or re-pair with `hermes t3 pair`."
)

_CAMEL_BOUNDARY_RE = re.compile(r"([a-z0-9])([A-Z])")
# Matches env-var style secrets (OPENAI_API_KEY=..., GITHUB_TOKEN=...) and key:value / Bearer forms.
_FALLBACK_SECRET_RE = re.compile(
    r"(?i)((?:^|[^A-Za-z0-9_])(?:[A-Za-z0-9_]*_)?(?:token|api[_-]?key|password|secret)\s*[:=]\s*|(?:^|[^A-Za-z0-9_])bearer\s+)([^\s,\"'&;]+)"
)
_FALLBACK_PREFIX_SECRET_RE = re.compile(r"(?<![A-Za-z0-9])(?:sk[-_]|ghp_|gho_|xoxb-|xoxp-|AIza)[A-Za-z0-9_-]{8,}(?![A-Za-z0-9])")


def _normalize_type(raw: Any) -> str:
    if not isinstance(raw, str) or not raw.strip():
        return ""
    s = raw.strip().replace("-", "_")
    s = _CAMEL_BOUNDARY_RE.sub(r"\1_\2", s)
    return s.lower()


def deterministic_call_id(item_id: str) -> str:
    """Return deterministic OpenAI ``tool_call_id`` ``t3_<item_id>``."""
    cleaned = str(item_id or "").strip()
    if cleaned:
        return f"t3_{cleaned}"
    digest = hashlib.sha256(b"anonymous-t3-tool").hexdigest()[:12]
    return f"t3_{digest}"


def _redact_text(text: str) -> str:
    """Scrub secret patterns from text without collapsing newlines or truncating."""
    if not text:
        return text
    cleaned = text
    try:
        from agent.redact import redact_sensitive_text
    except ImportError:
        logger.debug("agent.redact import failed; falling back to built-in secret redaction", exc_info=True)
    else:
        try:
            cleaned = redact_sensitive_text(cleaned, force=True)
        except Exception:
            logger.debug("agent.redact.redact_sensitive_text failed; using fallback secret redaction", exc_info=True)
    cleaned = _FALLBACK_SECRET_RE.sub(r"\1<redacted>", cleaned)
    cleaned = _FALLBACK_PREFIX_SECRET_RE.sub("<redacted>", cleaned)
    return cleaned


def _redact_value(value: Any) -> Any:
    """Recursively scrub secret patterns from tool argument structures."""
    if isinstance(value, str):
        return _redact_text(value)
    if isinstance(value, Mapping):
        return {str(k): _redact_value(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_redact_value(v) for v in value]
    if isinstance(value, tuple):
        return tuple(_redact_value(v) for v in value)
    return value


def sanitize_preview(text: str | None, *, max_len: int = 160) -> str | None:
    """Redact obvious secret patterns, normalize whitespace, and truncate a tool preview."""
    if not isinstance(text, str):
        return None
    cleaned = text.strip()
    if not cleaned:
        return None
    cleaned = _redact_text(cleaned)
    cleaned = " ".join(cleaned.split())
    if len(cleaned) > max_len:
        return cleaned[: max_len - 1] + "…"
    return cleaned


def _call_guarded(fn: Callable[..., Any] | None, label: str, *args: Any, **kwargs: Any) -> None:
    if fn is None:
        return
    try:
        sig = inspect.signature(fn)
        params = sig.parameters
        has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
        filtered_kwargs = kwargs if has_var_kw else {k: v for k, v in kwargs.items() if k in params}
        fn(*args, **filtered_kwargs)
    except Exception:
        logger.debug("T3 projector callback %s raised", label, exc_info=True)


@dataclass
class _TrackedToolItem:
    item_id: str
    call_id: str
    item_type: str
    name: str
    args: dict[str, Any]
    preview: str | None
    started_at: float
    completed: bool = False
    result_text: str = ""
    is_error: bool = False
    duration_s: float | None = None


@dataclass
class T3TurnResult:
    """Final reconciled output for a single T3 delegated turn."""

    final_response: str
    messages: list[dict[str, Any]]
    completed: bool
    interrupted: bool
    error: str | None = None
    exit_reason: str | None = None
    run_id: str | None = None
    run_status: str | None = None
    last_sequence: int = 0
    tool_call_count: int = 0
    diagnostics: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        """Return Hermes's standard delegated turn result dict."""
        return {
            "final_response": self.final_response,
            "messages": self.messages,
            "completed": self.completed,
            "interrupted": self.interrupted,
            "api_calls": 1,
            "error": self.error,
            "exit_reason": self.exit_reason,
        }


def _extract_text_field(obj: Mapping[str, Any]) -> str:
    for key in ("text", "content", "message", "summary"):
        val = obj.get(key)
        if isinstance(val, str):
            return val
        if isinstance(val, list):
            parts: list[str] = []
            for entry in val:
                if isinstance(entry, str):
                    parts.append(entry)
                elif isinstance(entry, Mapping) and isinstance(entry.get("text"), str):
                    parts.append(entry["text"])
            if parts:
                return "\n".join(parts)
    return ""


def _extract_tool_metadata(item: Mapping[str, Any], item_type: str) -> tuple[str, dict[str, Any], str | None]:
    """Extract ``(tool_name, args_dict, sanitized_preview)`` from a T3 turn item."""
    raw_args = item.get("arguments") or item.get("args") or item.get("input")
    if isinstance(raw_args, Mapping):
        args: dict[str, Any] = dict(raw_args)
    elif raw_args is not None:
        args = {"arguments": raw_args}
    else:
        args = {}

    if item_type == "command_execution":
        cmd = str(item.get("command") or args.get("command") or "")
        cwd = item.get("cwd") or args.get("cwd")
        out_args: dict[str, Any] = {"command": cmd}
        if cwd:
            out_args["cwd"] = str(cwd)
        return "command_execution", out_args, sanitize_preview(cmd or item.get("title"))

    if item_type == "file_change":
        changes = item.get("changes") or args.get("changes") or []
        paths: list[str] = []
        summary_changes: list[dict[str, str]] = []
        if isinstance(changes, list):
            for ch in changes:
                if isinstance(ch, Mapping):
                    p = str(ch.get("path") or "")
                    k = ch.get("kind")
                    k_str = str(k.get("type") if isinstance(k, Mapping) else (k or "update"))
                    if p:
                        paths.append(p)
                    summary_changes.append({"kind": k_str, "path": p})
                elif isinstance(ch, str):
                    paths.append(ch)
                    summary_changes.append({"kind": "update", "path": ch})
        elif isinstance(item.get("path"), str):
            paths.append(item["path"])
            summary_changes.append({"kind": "update", "path": item["path"]})
        preview_raw = ", ".join(paths[:3]) + (f", +{len(paths) - 3} more" if len(paths) > 3 else "")
        return "file_change", {"changes": summary_changes}, sanitize_preview(preview_raw or item.get("title"))

    if item_type == "file_search":
        query = str(item.get("query") or item.get("pattern") or args.get("query") or args.get("pattern") or "")
        return "file_search", ({**args, "query": query} if query else args), sanitize_preview(query or item.get("title"))

    if item_type == "web_search":
        query = str(item.get("query") or args.get("query") or "")
        return "web_search", ({**args, "query": query} if query else args), sanitize_preview(query or item.get("title"))

    if item_type == "mcp_tool_call":
        server = item.get("server") or item.get("serverName")
        tool = item.get("toolName") or item.get("tool") or item.get("name") or "unknown"
        name = f"mcp.{server}.{tool}" if server else str(tool)
        preview_src = item.get("title") or (json.dumps(args, ensure_ascii=False) if args else name)
        return name, args, sanitize_preview(str(preview_src))

    # Generic tool item
    name = str(item.get("toolName") or item.get("tool") or item.get("name") or item_type or "tool")
    preview_src = item.get("title") or item.get("command") or item.get("query") or (
        json.dumps(args, ensure_ascii=False) if args else name
    )
    return name, args, sanitize_preview(str(preview_src))


def _extract_tool_result(item: Mapping[str, Any], item_type: str) -> tuple[str, bool]:
    """Extract ``(result_text, is_error)`` from a completed T3 tool item."""
    status = _normalize_type(item.get("status"))
    error_obj = item.get("error")
    if error_obj:
        err_str = error_obj if isinstance(error_obj, str) else json.dumps(error_obj, ensure_ascii=False)
        return f"[error] {err_str[:2000]}", True

    if item_type == "command_execution":
        out = str(item.get("aggregatedOutput") or item.get("output") or item.get("stdout") or "")
        exit_code = item.get("exitCode") if "exitCode" in item else item.get("exit_code")
        is_err = (exit_code is not None and exit_code != 0) or status in _ERROR_TOOL_STATUSES
        if exit_code is not None:
            return json.dumps({"exit_code": exit_code, "output": out[:4000]}, ensure_ascii=False), is_err
        return out[:4000], is_err

    if item_type == "file_change":
        changes = item.get("changes") or []
        n_changes = len(changes) if isinstance(changes, list) else 0
        is_err = status in _ERROR_TOOL_STATUSES
        return f"file_change status={status or 'completed'}, {n_changes} change(s)", is_err

    for key in ("result", "output", "text", "content"):
        val = item.get(key)
        if val is not None:
            if isinstance(val, str):
                return val[:4000], status in _ERROR_TOOL_STATUSES
            return json.dumps(val, ensure_ascii=False)[:4000], status in _ERROR_TOOL_STATUSES
    return (status or "completed"), status in _ERROR_TOOL_STATUSES


def _is_tool_item_type(item_type: str, item: Mapping[str, Any]) -> bool:
    if item_type in TOOL_ITEM_TYPES:
        return True
    if item_type.endswith("_tool") or item_type.endswith("_tool_call"):
        return True
    if "toolName" in item or "tool" in item:
        return True
    return False


class T3EventProjector:
    """Stateful projector for T3 OrchestrationV2 thread stream items."""

    def __init__(
        self,
        *,
        stream_callback: Callable[[str], Any] | None = None,
        reasoning_callback: Callable[[str], Any] | None = None,
        tool_progress_callback: Callable[..., Any] | None = None,
        tool_start_callback: Callable[[str, str, dict[str, Any]], Any] | None = None,
        tool_complete_callback: Callable[[str, str, dict[str, Any], str], Any] | None = None,
        status_callback: Callable[..., Any] | None = None,
        busy_callback: Callable[..., Any] | None = None,
        warning_callback: Callable[[str], Any] | None = None,
        initial_sequence: int = 0,
        ignore_run_ids: Sequence[str] = (),
    ) -> None:
        self._stream_callback = stream_callback
        self._reasoning_callback = reasoning_callback
        self._tool_progress_callback = tool_progress_callback
        self._tool_start_callback = tool_start_callback
        self._tool_complete_callback = tool_complete_callback
        self._status_callback = status_callback
        self._busy_callback = busy_callback
        self._warning_callback = warning_callback

        self.last_sequence: int = int(initial_sequence)
        self.active_run_id: str | None = None
        self.run_status: str | None = None
        self.saw_synchronized: bool = False
        self.diagnostics: list[str] = []
        self.approval_error: str | None = None
        self.thread_tags: list[str] = []

        self._ignore_run_ids: set[str] = set(ignore_run_ids)
        self._run_error: str | None = None
        self._assistant_texts: dict[str, str] = {}
        self._reasoning_texts: dict[str, str] = {}
        self._tools: dict[str, _TrackedToolItem] = {}
        # Sequence of events preserving relative order of tools vs assistant text.
        self._timeline: list[tuple[str, str]] = []  # ("tool" | "assistant", item_id)
        self._emitted_blocks: set[str] = set()
        self._unresolved_blocks: dict[str, str] = {}

    @property
    def is_terminal(self) -> bool:
        return self.run_status in TERMINAL_RUN_STATUSES

    def feed(self, item: Mapping[str, Any]) -> None:
        """Ingest one ``OrchestrationV2ThreadStreamItem``."""
        if not isinstance(item, Mapping):
            logger.debug("Ignoring non-mapping T3 stream item: %r", type(item).__name__)
            return

        kind = item.get("kind")
        if kind == "snapshot":
            self._handle_snapshot(item)
            return
        if kind == "synchronized":
            self.saw_synchronized = True
            _call_guarded(self._status_callback, "status_callback", "synchronized", {"last_sequence": self.last_sequence})
            return
        if kind == "event":
            self._handle_event(item)
            return
        logger.debug("Ignoring unknown T3 stream item kind=%r", kind)

    process = feed

    def _handle_snapshot(self, item: Mapping[str, Any]) -> None:
        seq = item.get("sequence")
        if isinstance(seq, int) and not isinstance(seq, bool) and seq > self.last_sequence:
            self.last_sequence = seq
        proj = item.get("projection")
        if not isinstance(proj, Mapping):
            return
        proj_seq = proj.get("sequence") if isinstance(proj.get("sequence"), int) else proj.get("lastSequence")
        if isinstance(proj_seq, int) and not isinstance(proj_seq, bool) and proj_seq > self.last_sequence:
            self.last_sequence = proj_seq

        thread = proj.get("thread")
        if isinstance(thread, Mapping) and isinstance(thread.get("tags"), list):
            self.thread_tags = [str(t) for t in thread["tags"]]

        runs = proj.get("runs")
        if isinstance(runs, list) and runs:
            relevant_runs = [
                r for r in runs
                if isinstance(r, Mapping) and str(r.get("id") or "") not in self._ignore_run_ids
            ]
            if relevant_runs:
                latest = relevant_runs[-1]
                run_id = latest.get("id")
                status = _normalize_type(latest.get("status"))
                if isinstance(run_id, str) and run_id:
                    self.active_run_id = run_id
                if status:
                    self._update_run_status(status, error=latest.get("error"))

        turn_items = proj.get("turnItems") or proj.get("visibleTurnItems") or []
        if isinstance(turn_items, list):
            for ti in turn_items:
                if not isinstance(ti, Mapping):
                    continue
                ti_run_id = ti.get("runId")
                if isinstance(ti_run_id, str) and ti_run_id in self._ignore_run_ids:
                    continue
                if self.active_run_id and isinstance(ti_run_id, str) and ti_run_id != self.active_run_id:
                    continue
                self._handle_turn_item(ti, emit_callbacks=True)

    def _handle_event(self, item: Mapping[str, Any]) -> None:
        ev = item.get("event")
        seq = item.get("sequence")
        if seq is None and isinstance(ev, Mapping):
            seq = ev.get("sequence")
        if isinstance(seq, int) and not isinstance(seq, bool):
            if seq <= self.last_sequence:
                return
            self.last_sequence = seq

        if not isinstance(ev, Mapping):
            logger.debug("Ignoring malformed T3 event item without event object")
            return

        event_type = ev.get("type")
        if not isinstance(event_type, str) or not event_type:
            logger.debug("Ignoring T3 event with missing type")
            return
        payload = ev.get("payload")
        payload_map: Mapping[str, Any] = payload if isinstance(payload, Mapping) else {}

        if event_type.startswith("run."):
            self._handle_run_event(event_type, payload_map)
            return
        if event_type in {"turn-item.created", "turn-item.updated", "turn-item.completed", "turn_item.created", "turn_item.updated", "turn_item.completed"}:
            ti = payload_map.get("item") if isinstance(payload_map.get("item"), Mapping) else payload_map
            if isinstance(ti, Mapping):
                force_complete = event_type.endswith(".completed")
                self._handle_turn_item(ti, emit_callbacks=True, force_complete=force_complete)
            return
        if event_type in {"message.appended", "message.updated"}:
            self._handle_message_event(payload_map)
            return
        if event_type == "thread.updated":
            if isinstance(payload_map.get("tags"), list):
                self.thread_tags = [str(t) for t in payload_map["tags"]]
            return

        logger.debug("Ignoring unknown T3 event type=%r", event_type)

    def _handle_run_event(self, event_type: str, payload: Mapping[str, Any]) -> None:
        raw_run = payload.get("run")
        run_obj: Mapping[str, Any] = raw_run if isinstance(raw_run, Mapping) else {}
        run_id = payload.get("runId") or run_obj.get("id") or payload.get("id")
        if isinstance(run_id, str) and run_id:
            if run_id in self._ignore_run_ids:
                return
            self.active_run_id = run_id

        raw_status = payload.get("status") or run_obj.get("status")
        if not raw_status:
            suffix = event_type.split(".", 1)[1] if "." in event_type else ""
            inferred = {
                "created": "preparing",
                "started": "starting",
                "completed": "completed",
                "failed": "failed",
                "interrupted": "interrupted",
                "cancelled": "cancelled",
                "aborted": "aborted",
                "stopped": "stopped",
            }
            raw_status = inferred.get(suffix)
        status = _normalize_type(raw_status)
        error_val = payload.get("error") or run_obj.get("error")
        if status:
            self._update_run_status(status, error=error_val)

    def _update_run_status(self, status: str, *, error: Any = None) -> None:
        self.run_status = status
        if error:
            self._run_error = error if isinstance(error, str) else json.dumps(error, ensure_ascii=False)
        if status in ACTIVE_RUN_STATUSES:
            _call_guarded(
                self._busy_callback,
                "busy_callback",
                status,
                run_id=self.active_run_id,
            )
            _call_guarded(
                self._status_callback,
                "status_callback",
                status,
                {"run_id": self.active_run_id, "status": status},
            )
        elif status in TERMINAL_RUN_STATUSES:
            _call_guarded(
                self._status_callback,
                "status_callback",
                status,
                {"run_id": self.active_run_id, "status": status, "terminal": True},
            )

    def _handle_message_event(self, payload: Mapping[str, Any]) -> None:
        raw_msg = payload.get("message")
        msg: Mapping[str, Any] = raw_msg if isinstance(raw_msg, Mapping) else payload
        role = _normalize_type(msg.get("role") or "assistant")
        if role != "assistant":
            return
        raw_explicit_id = msg.get("messageId") or msg.get("id") or payload.get("messageId")
        explicit_id = str(raw_explicit_id).strip() if raw_explicit_id is not None and str(raw_explicit_id).strip() else ""
        raw_item_id = msg.get("itemId")
        item_id_str = str(raw_item_id).strip() if raw_item_id is not None and str(raw_item_id).strip() else ""
        msg_id = explicit_id or item_id_str or "assistant_msg"
        text = _extract_text_field(msg)
        if not text:
            return
        # Only deduplicate by identical text when the incoming message lacks an explicit messageId/id,
        # so two legitimately distinct identical replies in one turn are preserved.
        if (
            not explicit_id
            and msg_id not in self._assistant_texts
            and any(existing == text for existing in self._assistant_texts.values())
        ):
            return
        self._ingest_assistant_text(msg_id, text, emit_callbacks=True)

    def _ingest_assistant_text(self, item_id: str, text: str, *, emit_callbacks: bool) -> None:
        prev = self._assistant_texts.get(item_id, "")
        if item_id not in self._assistant_texts:
            self._timeline.append(("assistant", item_id))
        if text == prev:
            return
        delta = text.removeprefix(prev)
        self._assistant_texts[item_id] = text
        if emit_callbacks and delta:
            _call_guarded(self._stream_callback, "stream_callback", delta)

    def _ingest_reasoning_text(self, item_id: str, text: str, *, emit_callbacks: bool) -> None:
        prev = self._reasoning_texts.get(item_id, "")
        if text == prev:
            return
        delta = text.removeprefix(prev)
        self._reasoning_texts[item_id] = text
        if emit_callbacks and delta and self._reasoning_callback is not None:
            _call_guarded(self._reasoning_callback, "reasoning_callback", delta)

    def _handle_turn_item(
        self,
        turn_item: Mapping[str, Any],
        *,
        emit_callbacks: bool,
        force_complete: bool = False,
    ) -> None:
        item_type = _normalize_type(turn_item.get("type") or turn_item.get("kind") or "")
        item_id = str(turn_item.get("itemId") or turn_item.get("id") or "")

        if item_type == "assistant_message":
            # T3 links assistant_message turn items and message.* events via messageId.
            key = str(turn_item.get("messageId") or item_id or "assistant_default")
            text = _extract_text_field(turn_item)
            if text or key in self._assistant_texts:
                self._ingest_assistant_text(key, text, emit_callbacks=emit_callbacks)
            return

        if item_type in {"reasoning", "thinking"}:
            key = item_id or "reasoning_default"
            text = _extract_text_field(turn_item)
            if text:
                self._ingest_reasoning_text(key, text, emit_callbacks=emit_callbacks)
            return

        if item_type in INTERACTIVE_BLOCK_ITEM_TYPES:
            block_key = f"{item_type}:{item_id}"
            status = _normalize_type(turn_item.get("status"))
            detail = sanitize_preview(
                _extract_text_field(turn_item)
                or str(turn_item.get("title") or turn_item.get("prompt") or "")
            ) or "interactive response required"
            if status in _RESOLVED_APPROVAL_STATUSES or (force_complete and status not in _DENIED_APPROVAL_STATUSES):
                self._unresolved_blocks.pop(block_key, None)
                self.approval_error = next(reversed(self._unresolved_blocks.values()), None) if self._unresolved_blocks else None
                return
            if status in _DENIED_APPROVAL_STATUSES:
                self._unresolved_blocks.pop(block_key, None)
                self.approval_error = next(reversed(self._unresolved_blocks.values()), None) if self._unresolved_blocks else None
                denied_key = f"{block_key}:denied"
                if denied_key not in self._emitted_blocks:
                    self._emitted_blocks.add(denied_key)
                    denied_msg = f"T3 {item_type} was {status} ({detail})."
                    self.diagnostics.append(denied_msg)
                    logger.warning("%s", denied_msg)
                    if emit_callbacks:
                        _call_guarded(self._warning_callback, "warning_callback", denied_msg)
                return
            msg = (
                f"Unattended T3 builder blocked on {item_type} ({detail}). "
                "Configure runtime_mode='full-access' or respond in T3."
            )
            self._unresolved_blocks[block_key] = msg
            self.approval_error = msg
            if block_key not in self._emitted_blocks:
                self._emitted_blocks.add(block_key)
                self.diagnostics.append(msg)
                logger.warning("%s", msg)
                if emit_callbacks:
                    _call_guarded(self._warning_callback, "warning_callback", msg)
                    _call_guarded(
                        self._status_callback,
                        "status_callback",
                        item_type,
                        {"message": msg, "item_id": item_id},
                    )
            return

        if _is_tool_item_type(item_type, turn_item):
            self._ingest_tool_item(turn_item, item_id, item_type, emit_callbacks=emit_callbacks, force_complete=force_complete)
            return

        logger.debug("Ignoring unknown T3 turn item type=%r", item_type)

    def _ingest_tool_item(
        self,
        turn_item: Mapping[str, Any],
        item_id: str,
        item_type: str,
        *,
        emit_callbacks: bool,
        force_complete: bool,
    ) -> None:
        key = item_id or f"tool_{len(self._tools) + 1}"
        call_id = deterministic_call_id(item_id or key)
        name, raw_args, preview = _extract_tool_metadata(turn_item, item_type)
        args = _redact_value(raw_args)
        status = _normalize_type(turn_item.get("status"))
        is_done = force_complete or (status in _COMPLETED_TOOL_STATUSES)

        tracked = self._tools.get(key)
        if tracked is None:
            tracked = _TrackedToolItem(
                item_id=key,
                call_id=call_id,
                item_type=item_type,
                name=name,
                args=args,
                preview=preview,
                started_at=time.monotonic(),
            )
            self._tools[key] = tracked
            self._timeline.append(("tool", key))
            if emit_callbacks:
                _call_guarded(
                    self._tool_progress_callback,
                    "tool_progress_callback",
                    "tool.started",
                    name,
                    preview,
                    args,
                    call_id=call_id,
                )
                _call_guarded(self._tool_start_callback, "tool_start_callback", call_id, name, args)
        else:
            if args:
                tracked.args = args
            if preview and not tracked.preview:
                tracked.preview = preview
            if name and tracked.name in {"tool", "unknown"}:
                tracked.name = name

        if is_done and not tracked.completed:
            tracked.completed = True
            raw_result_text, is_error = _extract_tool_result(turn_item, item_type)
            tracked.result_text = _redact_text(raw_result_text)
            tracked.is_error = is_error
            raw_ms = turn_item.get("durationMs")
            if isinstance(raw_ms, (int, float)) and not isinstance(raw_ms, bool) and raw_ms >= 0:
                tracked.duration_s = float(raw_ms) / 1000.0
            else:
                tracked.duration_s = max(0.0, time.monotonic() - tracked.started_at)
            if emit_callbacks:
                _call_guarded(
                    self._tool_progress_callback,
                    "tool_progress_callback",
                    "tool.completed",
                    tracked.name,
                    None,
                    None,
                    call_id=tracked.call_id,
                    duration=tracked.duration_s,
                    is_error=tracked.is_error,
                    result=tracked.result_text,
                )
                _call_guarded(
                    self._tool_complete_callback,
                    "tool_complete_callback",
                    tracked.call_id,
                    tracked.name,
                    tracked.args,
                    tracked.result_text,
                )

    def _reconcile_projection(self, projection: Mapping[str, Any]) -> None:
        """Reconcile missed runs, turn items, and final assistant messages from ``getThreadProjection``."""
        runs = projection.get("runs")
        if isinstance(runs, list) and runs:
            chosen = None
            if self.active_run_id:
                for r in runs:
                    if isinstance(r, Mapping) and r.get("id") == self.active_run_id:
                        chosen = r
                        break
            if chosen is None:
                eligible = [
                    r for r in runs
                    if isinstance(r, Mapping) and str(r.get("id") or "") not in self._ignore_run_ids
                ]
                if eligible:
                    chosen = eligible[-1]
            if chosen is not None:
                if not self.active_run_id and isinstance(chosen.get("id"), str):
                    self.active_run_id = chosen["id"]
                st = _normalize_type(chosen.get("status"))
                if st:
                    self.run_status = st
                if chosen.get("error") and not self._run_error:
                    err = chosen["error"]
                    self._run_error = err if isinstance(err, str) else json.dumps(err, ensure_ascii=False)

        turn_items = projection.get("turnItems") or projection.get("visibleTurnItems") or []
        if isinstance(turn_items, list):
            for ti in turn_items:
                if not isinstance(ti, Mapping):
                    continue
                ti_run_id = ti.get("runId")
                if isinstance(ti_run_id, str) and ti_run_id in self._ignore_run_ids:
                    continue
                if self.active_run_id and isinstance(ti_run_id, str) and ti_run_id != self.active_run_id:
                    continue
                self._handle_turn_item(ti, emit_callbacks=False)

        messages = projection.get("messages")
        if isinstance(messages, list):
            assistant_msgs = [
                m for m in messages
                if isinstance(m, Mapping) and _normalize_type(m.get("role")) == "assistant"
            ]
            if self.active_run_id:
                scoped = [m for m in assistant_msgs if m.get("runId") == self.active_run_id]
                if scoped:
                    assistant_msgs = scoped
            if assistant_msgs:
                last_msg = assistant_msgs[-1]
                text = _extract_text_field(last_msg)
                if text:
                    existing_combined = "\n\n".join(t for t in self._assistant_texts.values() if t.strip())
                    key = str(last_msg.get("messageId") or last_msg.get("id") or last_msg.get("itemId") or "projection_assistant")
                    if not existing_combined:
                        self._ingest_assistant_text(key, text, emit_callbacks=False)
                    elif len(text) > len(existing_combined) and text.startswith(existing_combined):
                        if key not in self._assistant_texts:
                            self._assistant_texts.clear()
                        self._ingest_assistant_text(key, text, emit_callbacks=False)

    def _build_turn_messages(
        self,
        final_text: str,
        *,
        base_messages: Sequence[Mapping[str, Any]] | None = None,
    ) -> list[dict[str, Any]]:
        """Build OpenAI-shaped transcript messages honoring strict user/assistant alternation."""
        reasoning_combined = "\n".join(t for t in self._reasoning_texts.values() if t.strip())
        reasoning_attached = False

        turn_messages: list[dict[str, Any]] = []
        for tracked in self._tools.values():
            args_json = json.dumps(tracked.args, ensure_ascii=False, sort_keys=True)
            assistant_tool_msg: dict[str, Any] = {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": tracked.call_id,
                        "type": "function",
                        "function": {
                            "name": tracked.name,
                            "arguments": args_json,
                        },
                    }
                ],
            }
            if reasoning_combined and not reasoning_attached:
                assistant_tool_msg["reasoning"] = reasoning_combined
                reasoning_attached = True
            tool_result_msg: dict[str, Any] = {
                "role": "tool",
                "tool_call_id": tracked.call_id,
                "content": tracked.result_text,
            }
            turn_messages.append(assistant_tool_msg)
            turn_messages.append(tool_result_msg)

        if final_text:
            final_msg: dict[str, Any] = {"role": "assistant", "content": final_text}
            if reasoning_combined and not reasoning_attached:
                final_msg["reasoning"] = reasoning_combined
            turn_messages.append(final_msg)
        elif reasoning_combined and not reasoning_attached:
            turn_messages.append({"role": "assistant", "content": "", "reasoning": reasoning_combined})

        if not base_messages:
            return turn_messages

        out: list[dict[str, Any]] = [dict(m) for m in base_messages]
        # Enforce strict alternation across the boundary between base_messages and turn_messages.
        if out and out[-1].get("role") == "assistant" and turn_messages and turn_messages[0].get("role") == "assistant":
            first = turn_messages[0]
            prev = out[-1]
            if not prev.get("tool_calls") and not first.get("tool_calls"):
                prev_text = prev.get("content") or ""
                next_text = first.get("content") or ""
                prev["content"] = f"{prev_text}\n\n{next_text}".strip() if prev_text and next_text else (prev_text or next_text)
                turn_messages = turn_messages[1:]
        out.extend(turn_messages)
        return out

    def finalize_turn(
        self,
        projection: Mapping[str, Any] | None = None,
        *,
        base_messages: Sequence[Mapping[str, Any]] | None = None,
    ) -> T3TurnResult:
        """Reconcile final state against an optional projection and produce a ``T3TurnResult``."""
        if projection is not None:
            self._reconcile_projection(projection)

        assistant_parts = [t for t in self._assistant_texts.values() if isinstance(t, str) and t.strip()]
        final_text = "\n\n".join(assistant_parts).strip()
        tool_count = len(self._tools)
        status = self.run_status or "completed"

        completed = False
        interrupted = False
        error: str | None = None
        exit_reason: str | None = status

        if status in INTERRUPTED_RUN_STATUSES:
            interrupted = True
            completed = False
            error = self._run_error
        elif status == "failed":
            completed = False
            error = self._run_error or self.approval_error or "T3 run failed"
        elif status in ACTIVE_RUN_STATUSES:
            completed = False
            error = self._run_error or self.approval_error or (
                f"T3 run did not reach a terminal state (status={status})"
            )
            exit_reason = f"incomplete_{status}"
        elif self.approval_error and not final_text:
            completed = False
            error = self.approval_error
            exit_reason = "approval_blocked"
        elif not final_text and tool_count == 0:
            completed = False
            error = EMPTY_COMPLETION_REAUTH_HINT
            exit_reason = "empty_completion"
        else:
            completed = True
            exit_reason = "completed"

        messages = self._build_turn_messages(final_text, base_messages=base_messages)
        return T3TurnResult(
            final_response=final_text,
            messages=messages,
            completed=completed,
            interrupted=interrupted,
            error=error,
            exit_reason=exit_reason,
            run_id=self.active_run_id,
            run_status=status,
            last_sequence=self.last_sequence,
            tool_call_count=tool_count,
            diagnostics=list(self.diagnostics),
        )
