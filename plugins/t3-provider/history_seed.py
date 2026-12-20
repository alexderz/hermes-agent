"""Render prior Hermes turns as the initial message of a fresh T3 thread.

A resumed T3 thread already holds the conversation, so this seed is only for
the launch that starts a new thread: the first turn after a provider switch,
a missing thread, or a route/workspace rebind. The Hermes transcript itself
is never rewritten.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

try:
    from .projector import _redact_text
except ImportError:  # pragma: no cover - direct / standalone import
    from projector import _redact_text  # type: ignore[no-redef]

__all__ = [
    "DEFAULT_HISTORY_SEED_MAX_CHARS",
    "build_t3_handoff_context",
    "build_t3_initial_message",
]

DEFAULT_HISTORY_SEED_MAX_CHARS = 32_000
_TOOL_RESULT_PREVIEW_CHARS = 400

_HEADER = (
    "Prior conversation from this Hermes session "
    "(a fresh T3 thread was started for this turn; "
    "treat these turns as already having happened and continue from them):"
)
HANDOFF_CAVEAT = "Hermes-specific tools, memory, intercom, and session state do not carry over to T3."
_HANDOFF_HEADER = (
    "Prior conversation from this Hermes session "
    "(this T3 thread was opened with the Hermes history below; "
    "treat these turns as already having happened and continue from them)."
)
_TEXT_BLOCK_TYPES = frozenset({"text", "input_text", "output_text"})


def _text_of(content: Any) -> str:
    """Extract text from a string or a list of content blocks."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for part in content:
            if isinstance(part, str):
                if part:
                    parts.append(part)
                continue
            if not isinstance(part, Mapping):
                continue
            block_type = part.get("type")
            if block_type is not None and block_type not in _TEXT_BLOCK_TYPES:
                continue
            text = part.get("text")
            if isinstance(text, str) and text:
                parts.append(text)
        return "\n".join(parts)
    return ""


def _tool_names(msg: Mapping[str, Any]) -> list[str]:
    calls = msg.get("tool_calls")
    if not isinstance(calls, list):
        return []
    names: list[str] = []
    for call in calls:
        if not isinstance(call, Mapping):
            continue
        name: Any = None
        function = call.get("function")
        if isinstance(function, Mapping):
            name = function.get("name")
        if not isinstance(name, str) or not name.strip():
            name = call.get("name")
        if isinstance(name, str) and name.strip():
            names.append(name.strip())
    return names


def _render_row(msg: Mapping[str, Any]) -> str:
    role = msg.get("role")
    if role == "system":
        return ""
    text = _redact_text(_text_of(msg.get("content"))).strip()
    if role == "user":
        return f"[USER]\n{text}" if text else ""
    if role == "assistant":
        lines: list[str] = []
        if text:
            lines.append(f"[ASSISTANT]\n{text}")
        names = _tool_names(msg)
        if names:
            lines.append("[ASSISTANT called tools: " + ", ".join(names) + "]")
        return "\n".join(lines)
    if role == "tool":
        if not text:
            return ""
        if len(text) > _TOOL_RESULT_PREVIEW_CHARS:
            text = text[:_TOOL_RESULT_PREVIEW_CHARS] + " …"
        return f"[TOOL RESULT]\n{text}"
    return ""


def _nonempty(value: str | None) -> str | None:
    if not isinstance(value, str):
        return None
    stripped = value.strip()
    return stripped or None


def _metadata_lines(
    *,
    session_id: str | None,
    cwd: str | None,
    project_name: str | None,
    project_folders: Sequence[str],
    title: str | None = None,
) -> list[str]:
    lines: list[str] = []
    session_title = _nonempty(title)
    if session_title:
        lines.append(f"Session title: {_redact_text(session_title)}")
    session = _nonempty(session_id)
    if session:
        lines.append(f"Hermes session: {session}")
    project = _nonempty(project_name)
    if project:
        lines.append(f"Project: {project}")
    directory = _nonempty(cwd)
    if directory:
        lines.append(f"Working directory: {directory}")
    folders = [item.strip() for item in project_folders if isinstance(item, str) and item.strip()]
    if folders:
        lines.append("Project folders: " + ", ".join(folders))
    return lines


def build_t3_initial_message(
    user_message: str,
    messages: Sequence[Mapping[str, Any]] | None,
    *,
    session_id: str | None = None,
    cwd: str | None = None,
    project_name: str | None = None,
    project_folders: Sequence[str] = (),
    max_seed_chars: int = DEFAULT_HISTORY_SEED_MAX_CHARS,
) -> str:
    """Initial T3 thread text: raw ``user_message``, or prior turns plus that message.

    A fresh session (no renderable prior rows) returns ``user_message`` unchanged.
    When prior turns exist they are redacted, bounded to the newest tail, and
    wrapped so the new T3 thread can continue them. The caller's ``messages``
    sequence is not modified.
    """
    if not isinstance(user_message, str):
        user_message = "" if user_message is None else str(user_message)

    rows: list[Any] = list(messages) if messages else []
    if rows and isinstance(rows[-1], Mapping) and rows[-1].get("role") == "user":
        trailing = _text_of(rows[-1].get("content")).strip()
        if trailing == user_message.strip():
            rows = rows[:-1]

    rendered = [_render_row(row) for row in rows if isinstance(row, Mapping)]
    rendered = [row for row in rendered if row]
    if not rendered:
        return user_message

    body = "\n\n".join(rendered)
    limit = max_seed_chars if isinstance(max_seed_chars, int) and max_seed_chars > 0 else 0
    if len(body) > limit:
        tail = body[-limit:] if limit else ""
        body = "[… earlier turns omitted …]\n\n" + tail

    meta = _metadata_lines(
        session_id=session_id,
        cwd=cwd,
        project_name=project_name,
        project_folders=project_folders,
    )
    header = _HEADER
    if meta:
        header = header + "\n" + "\n".join(meta)
    return (
        f"{header}\n\n"
        f"<prior_hermes_session_history>\n"
        f"{body}\n"
        f"</prior_hermes_session_history>\n\n"
        f"[CURRENT USER MESSAGE]\n"
        f"{user_message}"
    )


def build_t3_handoff_context(
    messages: Sequence[Mapping[str, Any]] | None,
    *,
    session_id: str | None = None,
    title: str | None = None,
    cwd: str | None = None,
    project_name: str | None = None,
    project_folders: Sequence[str] = (),
    max_seed_chars: int = DEFAULT_HISTORY_SEED_MAX_CHARS,
) -> str | None:
    """Render prior Hermes turns as redacted context for an idle T3 thread.

    Returns ``None`` when there are no renderable prior turns. The Hermes
    transcript is never modified and no T3 turn is started or charged.
    """
    rows: list[Any] = list(messages) if messages else []
    rendered = [_render_row(row) for row in rows if isinstance(row, Mapping)]
    rendered = [row for row in rendered if row]
    if not rendered:
        return None

    body = "\n\n".join(rendered)
    limit = max_seed_chars if isinstance(max_seed_chars, int) and max_seed_chars > 0 else 0
    if len(body) > limit:
        tail = body[-limit:] if limit else ""
        body = "[… earlier turns omitted …]\n\n" + tail

    meta = _metadata_lines(
        session_id=session_id,
        title=title,
        cwd=cwd,
        project_name=project_name,
        project_folders=project_folders,
    )
    header = _HANDOFF_HEADER + "\n" + HANDOFF_CAVEAT
    if meta:
        header = header + "\n" + "\n".join(meta)
    return (
        f"{header}\n\n"
        f"<prior_hermes_session_history>\n"
        f"{body}\n"
        f"</prior_hermes_session_history>"
    )
