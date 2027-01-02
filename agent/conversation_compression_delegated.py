"""Manual compaction for plugin delegated runtimes that own their thread.

Codex keeps its own route. This module is the other delegated path: a runtime
that supplies ``compact_session`` compacts on manual ``/compress`` only.
Automatic compaction stays inside the runtime. The local transcript is never
rewritten. Do not import ``agent.conversation_compression`` at module level.
"""

from __future__ import annotations

import inspect
import logging
from typing import Any, Optional

from agent.compaction.ui.telemetry import _emit_bypassed_attempt_telemetry

logger = logging.getLogger("agent.conversation_compression")

NATIVE_COMPACTION_ONLY = (
    "This delegated runtime manages compaction natively and does not expose "
    "manual compaction."
)


def route_delegated_compaction(
    agent: Any,
    messages: list,
    system_message: str,
    delegated_spec: Any,
    *,
    commit_fence: Any,
    attempt: Any,
    approx_tokens: Optional[int],
    task_id: str,
    force: bool,
    focus_topic: Optional[str],
) -> tuple[list, str]:
    """Skip, refuse a forced request with no callback, or run a manual native compact.

    The transcript is left untouched. ``force=False`` stays a non-mutating skip.
    A forced request with no ``compact_session`` is an explicit refusal, not a skip.
    """
    if delegated_spec.compact_session is not None and force:
        return _manual_native_compact(
            agent, messages, system_message, delegated_spec, commit_fence=commit_fence,
            attempt=attempt, approx_tokens=approx_tokens, task_id=task_id,
            focus_topic=focus_topic,
        )
    if force and delegated_spec.compact_session is None:
        _refuse_forced_without_callback(
            agent, attempt, approx_tokens, delegated_spec,
        )
        from agent.compaction.conversation_compression import _existing_system_prompt

        return messages, _existing_system_prompt(agent, system_message)
    _skip_delegated_compaction(
        agent, attempt, approx_tokens, delegated_spec, len(messages),
    )
    from agent.compaction.conversation_compression import _existing_system_prompt

    return messages, _existing_system_prompt(agent, system_message)


def _refuse_forced_without_callback(agent, attempt, approx_tokens, spec) -> None:
    """A manual compact the runtime cannot perform. Not an automatic skip."""
    agent.compression_summary = {
        "headline": NATIVE_COMPACTION_ONLY,
        "token_line": "",
        "note": NATIVE_COMPACTION_ONLY,
        "aborted": True,
        "noop": False,
        "compacted": False,
        "failed": True,
        "error": "runtime_coordination_required",
    }
    _emit_bypassed_attempt_telemetry(
        agent, attempt.started_at, commit_status="aborted",
        failure_class="runtime_coordination_required", approx_tokens=approx_tokens,
        route=spec.api_mode, attempt_seed=attempt.seed,
    )
    logger.info(
        "Refusing forced compaction for delegated runtime %s: no compact_session",
        spec.api_mode,
    )


def normalize_delegated_compact_result(raw) -> dict:
    """One precedence for CLI, ``session.mutate(compress)``, and messaging ``/compress``.

    ``aborted`` always forces ``compacted=False``. A non-empty ``error`` is a
    failure even when the callback also set ``compacted``. Only ``compacted``
    with no abort and no error is success. An abort is never a silent noop.
    """
    source = raw if isinstance(raw, dict) else {}
    error = source.get("error")
    error_text = str(error).strip() if error else ""
    aborted = bool(source.get("aborted"))
    compacted = bool(source.get("compacted"))
    noop = bool(source.get("noop"))
    failed = False
    if aborted or error_text:
        compacted = False
        aborted = True
        failed = True
        noop = False
    elif not compacted:
        noop = True
    headline = str(source.get("headline") or "")
    token_line = str(source.get("token_line") or "")
    note = str(source.get("note") or "")
    if failed and not note:
        note = error_text or "Compaction was aborted."
    if failed and not headline:
        headline = note
    summary = {
        "headline": headline,
        "token_line": token_line,
        "note": note,
        "aborted": aborted,
        "noop": bool(noop) and not failed,
        "compacted": compacted and not aborted and not error_text,
    }
    if error_text:
        summary["error"] = error_text
    if failed:
        summary["failed"] = True
    return {
        "compacted": summary["compacted"],
        "aborted": aborted,
        "failed": failed,
        "noop": summary["noop"],
        "error": error_text,
        "summary": summary,
    }


def accepted_callback_kwargs(callback, candidates: dict) -> dict:
    """Kwargs ``callback`` accepts. ``**kwargs`` receives the full candidate set."""
    try:
        parameters = inspect.signature(callback).parameters
    except (TypeError, ValueError):
        return {
            key: value for key, value in candidates.items()
            if key in {"session_id", "persistence", "focus_topic", "force", "cwd",
                       "approx_tokens", "task_id"}
        }
    if any(parameter.kind is inspect.Parameter.VAR_KEYWORD for parameter in parameters.values()):
        return dict(candidates)
    return {key: value for key, value in candidates.items() if key in parameters}


def _skip_delegated_compaction(agent, attempt, approx_tokens, spec, message_count) -> None:
    logger.info(
        "Skipping Hermes context compression for delegated runtime %s "
        "(owns_authoritative_thread=%s)",
        spec.api_mode, spec.owns_authoritative_thread,
    )
    _emit_bypassed_attempt_telemetry(
        agent, attempt.started_at, commit_status="skipped",
        failure_class="delegated_runtime_unsupported", approx_tokens=approx_tokens,
        route=spec.api_mode, attempt_seed=attempt.seed,
    )
    logger.debug(
        "delegated compaction skipped: session=%s messages=%d",
        getattr(agent, "session_id", None) or "none", message_count,
    )


def _manual_native_compact(
    agent, messages, system_message, spec, *, commit_fence, attempt, approx_tokens,
    task_id, focus_topic,
) -> tuple[list, str]:
    from agent.compaction.conversation_compression import _existing_system_prompt

    if commit_fence is not None and not commit_fence.begin_commit(
        getattr(agent, "_hard_interrupt_requested", None),
    ):
        attempt.restore_compressor(agent.context_compressor)
        _emit_bypassed_attempt_telemetry(
            agent, attempt.started_at, commit_status="aborted",
            failure_class="commit_fence_cancelled", approx_tokens=approx_tokens,
            route=spec.api_mode, attempt_seed=attempt.seed,
        )
        return messages, _existing_system_prompt(agent, system_message)
    try:
        return _invoke_compact_session(
            agent, messages, system_message, spec, approx_tokens=approx_tokens,
            task_id=task_id, focus_topic=focus_topic, attempt=attempt,
            commit_fence=commit_fence,
        )
    finally:
        if commit_fence is not None:
            commit_fence.finish_commit()


def _invoke_compact_session(
    agent, messages, system_message, spec, *, approx_tokens, task_id, focus_topic,
    attempt, commit_fence,
) -> tuple[list, str]:
    from agent.compaction.conversation_compression import (
        COMPACTION_STATUS, _CompressionActivityHeartbeat, _existing_system_prompt,
    )

    _announce(agent, COMPACTION_STATUS)
    heartbeat = _CompressionActivityHeartbeat(
        agent, emit_client_status=True, commit_fence=commit_fence,
    ).start()
    count_before = _compression_count(agent)
    try:
        result = spec.compact_session(
            agent,
            session_id=getattr(agent, "session_id", None) or "",
            persistence=getattr(agent, "_session_db", None) or getattr(agent, "persistence", None),
            focus_topic=focus_topic,
            force=True,
            approx_tokens=approx_tokens,
            task_id=task_id,
            cwd=getattr(agent, "session_cwd", None),
        )
    except BaseException as exc:
        heartbeat.stop("context compression failed")
        _emit_bypassed_attempt_telemetry(
            agent, attempt.started_at, commit_status="aborted",
            failure_class=f"exception:{type(exc).__name__}", approx_tokens=approx_tokens,
            route=spec.api_mode, attempt_seed=attempt.seed,
        )
        raise
    if not isinstance(result, dict):
        result = {}
    normalized = normalize_delegated_compact_result(result)
    failed = normalized["failed"] or normalized["aborted"] or not normalized["compacted"]
    heartbeat.stop(
        "context compression failed" if failed and not normalized["noop"]
        else "context compression completed"
    )
    _attach_summary(agent, normalized)
    _finish_native_compact(
        agent, normalized, count_before=count_before, task_id=task_id,
        approx_tokens=approx_tokens, attempt=attempt, route=spec.api_mode,
    )
    return messages, _existing_system_prompt(agent, system_message)


def _announce(agent, status) -> None:
    emit = getattr(agent, "_emit_status", None)
    if callable(emit):
        try:
            emit(status)
        except Exception:
            logger.debug("delegated compaction status emit failed", exc_info=True)


def _compression_count(agent) -> Optional[int]:
    compressor = getattr(agent, "context_compressor", None)
    count = getattr(compressor, "compression_count", None)
    return count if isinstance(count, int) and not isinstance(count, bool) else None


def _attach_summary(agent, normalized: dict) -> None:
    agent.compression_summary = dict(normalized["summary"])


def _finish_native_compact(
    agent, normalized, *, count_before, task_id, approx_tokens, attempt, route,
) -> None:
    compacted = bool(normalized.get("compacted"))
    aborted = bool(normalized.get("aborted"))
    noop = bool(normalized.get("noop"))
    error = normalized.get("error")
    if error:
        _warn(agent, f"Delegated runtime compaction failed: {error}")
    if compacted and not aborted and not error:
        _advance_count(agent, count_before)
        from agent.compaction.conversation_compression import _emit_compaction_done, _reset_read_dedup_caches

        _reset_read_dedup_caches(task_id, session_id=getattr(agent, "session_id", None) or "")
        _emit_bypassed_attempt_telemetry(
            agent, attempt.started_at, commit_status="committed", failure_class=None,
            approx_tokens=approx_tokens, route=route, method="provider",
            attempt_seed=attempt.seed,
        )
        _emit_compaction_done(agent)
        return
    status = "skipped" if noop and not error and not aborted else "aborted"
    failure = "delegated_compaction_noop" if status == "skipped" else "delegated_compaction_failed"
    _emit_bypassed_attempt_telemetry(
        agent, attempt.started_at, commit_status=status, failure_class=failure,
        approx_tokens=approx_tokens, route=route, attempt_seed=attempt.seed,
    )


def _advance_count(agent, count_before: Optional[int]) -> None:
    """Bump the compressor count only when the callback left it unchanged."""
    compressor = getattr(agent, "context_compressor", None)
    if compressor is None or count_before is None:
        return
    count_after = getattr(compressor, "compression_count", None)
    if count_after == count_before:
        compressor.compression_count = count_before + 1


def _warn(agent, text: str) -> None:
    emit = getattr(agent, "_emit_warning", None)
    if not callable(emit):
        return
    try:
        emit(f"⚠ {text}")
    except Exception:
        logger.debug("delegated compaction warning emit failed", exc_info=True)
