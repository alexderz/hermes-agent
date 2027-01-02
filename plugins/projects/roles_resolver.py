"""Effective role for one turn, including worker exclusion and branch carryover."""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Any, Callable, Mapping

from .roles_store import (
    display_roles_dir,
    emit_event,
    explicit_entry,
    get_assignment,
    put_assignment_if_absent,
    read_role,
    scope_or_none,
)

_SECTIONS_START = "<!-- hermes-plugin-sections:start -->"
_SECTIONS_END = "<!-- hermes-plugin-sections:end -->"
_MAX_SECTION_CHARS = 4000
_ROLE_SECTION_ID = "session-roles.role"
_CONVERSATION_ANCHOR = "\n\nConversation started:"
_PROFILE_ANCHOR = "\n\nActive Hermes profile:"
_SECTION_FRAME_RE = re.compile(
    r"^## Plugin Context: (?P<id>[a-z0-9][a-z0-9._-]{0,127})\n"
    r"<!-- hermes-plugin-section-chars:(?P<chars>[0-9]{1,4}) -->\n\n",
    re.MULTILINE,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class EffectiveRole:
    name: str
    source: str


def emit_assignments(conversation_id: str, role: str | None) -> None:
    emit_event(
        "assignments.changed", {"conversation_id": conversation_id, "role": role}
    )


def _reader(sessions: Any | None = None) -> Any:
    if sessions is not None:
        return sessions
    scope = scope_or_none()
    return scope.sessions if scope is not None else None


def _probe(ctx: Any, name: str, default: Any) -> Any:
    if ctx is None:
        return default
    fn = getattr(ctx, name, None)
    if not callable(fn):
        return default
    try:
        return fn()
    except Exception:
        logger.debug("session roles probe %s failed", name, exc_info=True)
        return default


def _delegated(ctx: Any) -> bool:
    return bool(_probe(ctx, "in_delegated_child", False))


def _fork(ctx: Any) -> bool:
    return bool(_probe(ctx, "fork_origin", ""))


def is_fast_excluded(session_info: Mapping[str, Any] | None, ctx: Any = None) -> bool:
    """True for workers and detached forks. Does not touch persistence."""
    info = session_info or {}
    if info.get("platform") == "subagent":
        return True
    if bool(info.get("in_delegated_child")):
        return True
    if str(info.get("fork_origin") or ""):
        return True
    if _delegated(ctx):
        return True
    if _fork(ctx):
        return True
    return False


def _kind_value(value: Any) -> str:
    if value is None:
        return "none"
    return str(getattr(value, "value", None) or value)


def _field(record: Any, name: str, default: Any = None) -> Any:
    if isinstance(record, Mapping):
        return record.get(name, default)
    return getattr(record, name, default)


def _structurally_excluded(record: Any) -> bool:
    if record is None:
        return False
    if _field(record, "source") == "subagent":
        return True
    if _kind_value(_field(record, "lineage_kind")) == "delegate":
        return True
    config = _field(record, "model_config") or {}
    return isinstance(config, Mapping) and bool(config.get("_delegate_from"))


def _parent_marker(record: Any) -> str:
    if record is None:
        return ""
    parent = _field(record, "branched_from") or _field(record, "reset_from")
    if parent:
        return str(parent)
    config = _field(record, "model_config") or {}
    if not isinstance(config, Mapping):
        config = {}
    marker = config.get("_branched_from") or config.get("_reset_from")
    if marker:
        return str(marker)
    kind = _kind_value(_field(record, "lineage_kind"))
    if kind in ("branch", "reset"):
        fallback = _field(record, "parent_session_id")
        if fallback:
            return str(fallback)
    return ""


def is_branch_or_reset(record: Any) -> bool:
    if record is None:
        return False
    if _parent_marker(record):
        return True
    return _kind_value(_field(record, "lineage_kind")) in ("branch", "reset")


def resolve_lineage_root(session_id: str, sessions: Any | None = None) -> str:
    if not session_id:
        return ""
    reader = _reader(sessions)
    if reader is None:
        return session_id
    meta = None
    getter = getattr(reader, "get_meta", None)
    if callable(getter):
        try:
            meta = getter(session_id)
        except Exception:
            logger.debug("session roles session metadata lookup failed", exc_info=True)
            meta = None
    root_meta = _meta_field(meta, "lineage_root")
    if root_meta:
        return str(root_meta)
    try:
        chain = reader.lineage(session_id)
    except Exception:
        logger.debug("session roles lineage root lookup failed", exc_info=True)
        return session_id
    if not chain:
        return session_id
    root = str(chain[0])
    if root == session_id:
        rotated = _meta_field(meta, "lineage_root")
        if rotated:
            return str(rotated)
    return root


def _meta_field(meta: Any, name: str, default: Any = "") -> Any:
    if meta is None:
        return default
    if isinstance(meta, Mapping):
        return meta.get(name, default)
    return getattr(meta, name, default)


def resolve_lineage_tip(root: str, sessions: Any | None = None) -> str:
    if not root:
        return ""
    reader = _reader(sessions)
    if reader is None:
        return root
    getter = getattr(reader, "get_meta", None)
    if callable(getter):
        try:
            meta = getter(root)
        except Exception:
            logger.debug("session roles lineage tip lookup failed", exc_info=True)
            meta = None
        tip = _meta_field(meta, "tip")
        if tip:
            return str(tip)
    return root


def _copy_explicit(
    parent_entry: dict[str, Any] | None, child_root: str
) -> dict[str, Any] | None:
    if (
        not parent_entry
        or parent_entry.get("source") != "explicit"
        or not parent_entry.get("role")
    ):
        return None
    entry = explicit_entry(str(parent_entry["role"]))
    stored, written = put_assignment_if_absent(child_root, entry)
    if not stored:
        return None
    if written:
        emit_assignments(child_root, str(stored.get("role") or parent_entry["role"]))
    return stored


def maybe_materialize_carryover(
    session_id: str, sessions: Any | None = None
) -> dict[str, Any] | None:
    """Copy an explicit parent role onto a branch or reset child. Synchronous on Turn 1."""
    if not session_id:
        return None
    reader = _reader(sessions)
    if reader is None:
        return None
    getter = getattr(reader, "get_meta", None)
    if not callable(getter):
        return None
    try:
        record = getter(session_id)
    except Exception:
        logger.debug("session roles carryover lookup failed", exc_info=True)
        return None
    parent = _parent_marker(record)
    if not parent:
        return None
    child_root = resolve_lineage_root(session_id, sessions=reader)
    existing = get_assignment(child_root)
    if existing is not None:
        return existing
    parent_root = resolve_lineage_root(parent, sessions=reader)
    return _copy_explicit(get_assignment(parent_root), child_root)


def _format_canonical_container(sections: list[tuple[str, str]]) -> str:
    """Rebuild the length-framed container core persists. Empty is not a container."""
    if not sections:
        return ""
    blocks = [
        (
            f"## Plugin Context: {section_id}\n"
            f"<!-- hermes-plugin-section-chars:{len(content)} -->\n\n"
            f"{content}"
        )
        for section_id, content in sections
    ]
    return f"{_SECTIONS_START}\n" + "\n\n".join(blocks) + f"\n{_SECTIONS_END}"


def _parse_canonical_container(framed: str) -> list[tuple[str, str]] | None:
    """Return sections when ``framed`` round-trips to core's container bytes."""
    parsed: list[tuple[str, str]] = []
    for match in _SECTION_FRAME_RE.finditer(framed):
        content_len = int(match.group("chars"))
        content = framed[match.end() : match.end() + content_len]
        if content_len > _MAX_SECTION_CHARS or len(content) != content_len:
            continue
        parsed.append((match.group("id"), content))
    if _format_canonical_container(parsed) != framed:
        return None
    return parsed


def _tail_marks_persisted_container(after: str) -> bool:
    if after.strip("\n") == "":
        return True
    if after.startswith(_CONVERSATION_ANCHOR) or after.startswith(_PROFILE_ANCHOR):
        return True
    return after.startswith("\n\n") and _CONVERSATION_ANCHOR in after


def _last_framed_region(prompt: str) -> tuple[str, str] | None:
    start = prompt.rfind(_SECTIONS_START)
    if start < 0:
        return None
    end = prompt.find(_SECTIONS_END, start + len(_SECTIONS_START))
    if end < 0:
        return None
    after_end = end + len(_SECTIONS_END)
    return prompt[start:after_end], prompt[after_end:]


def _prompt_matches_effective(prompt: str, rendered: str) -> bool:
    """True when the stored prompt already matches the child's effective role."""
    region = _last_framed_region(prompt)
    if region is None:
        return rendered == ""
    framed, after = region
    parsed = (
        _parse_canonical_container(framed)
        if _tail_marks_persisted_container(after)
        else None
    )
    if parsed is None:
        if rendered:
            return False
        return "# Session Role:" not in framed
    stored = [
        content for section_id, content in parsed if section_id == _ROLE_SECTION_ID
    ]
    if rendered:
        return stored == [rendered]
    return not stored


def _rendered_assignment(entry: dict[str, Any] | None) -> str:
    if not entry or not entry.get("role"):
        return ""
    inspection = read_role(str(entry["role"]))
    if not inspection.valid:
        return ""
    return inspection.rendered


def sync_branch_carryover_and_refresh(
    session_id: str, sessions: Any | None = None
) -> bool:
    """Copy an explicit parent role and refresh a stale copied system prompt.

    A matching stored prompt is left alone so the warm cache survives. An empty
    stored prompt is also left alone: Turn 1 builds it from scratch.

    Returns ``True`` when the session lookup completed. Returns ``False`` when
    that lookup fails. Opening persistence still raises so the caller can retry.
    """
    if not session_id:
        return True
    reader = _reader(sessions)
    if reader is None:
        return False
    getter = getattr(reader, "get_meta", None)
    if not callable(getter):
        return False
    try:
        record = getter(session_id)
    except Exception:
        logger.debug("session roles carryover lookup failed", exc_info=True)
        return False
    if record is None or _structurally_excluded(record):
        return True
    if _parent_marker(record):
        maybe_materialize_carryover(session_id, sessions=reader)
    if not is_branch_or_reset(record):
        return True
    prompt = _field(record, "system_prompt")
    if not isinstance(prompt, str) or not prompt:
        return True
    root = resolve_lineage_root(session_id, sessions=reader)
    rendered = _rendered_assignment(get_assignment(root))
    if _prompt_matches_effective(prompt, rendered):
        return True
    try:
        reader.request_prompt_refresh(session_id)
    except Exception:
        logger.error(
            "session roles prompt refresh request failed for %s",
            session_id,
            exc_info=True,
        )
    return True


def _assignment_key(session_info: Mapping[str, Any], reader: Any) -> str:
    conversation = str(session_info.get("conversation_id") or "").strip()
    if conversation:
        return conversation
    session_id = str(session_info.get("session_id") or "").strip()
    if not session_id:
        return ""
    if reader is None:
        return session_id
    return resolve_lineage_root(session_id, sessions=reader)


def resolve_effective_role(
    session_info: Mapping[str, Any] | None,
    *,
    ctx: Any = None,
    sessions: Any | None = None,
    project_owner_resolver: Callable[[str], str | None] | None = None,
) -> EffectiveRole | None:
    info = dict(session_info or {})
    if is_fast_excluded(info, ctx):
        return None
    reader = _reader(sessions)
    session_id = str(info.get("session_id") or "").strip()
    record = None
    if session_id and reader is not None:
        getter = getattr(reader, "get_meta", None)
        if callable(getter):
            try:
                record = getter(session_id)
            except Exception:
                logger.debug("session roles session lookup failed", exc_info=True)
                record = None
    if _structurally_excluded(record):
        return None
    key = _assignment_key(info, reader)
    if not key:
        return None
    entry = get_assignment(key)
    if entry is None and session_id and reader is not None:
        entry = maybe_materialize_carryover(session_id, sessions=reader)
        if entry is None:
            entry = get_assignment(key)
    if entry is not None:
        if not entry.get("role"):
            return None
        source = str(entry.get("source") or "explicit")
        return EffectiveRole(name=str(entry["role"]), source=source)
    if project_owner_resolver is not None:
        owner = project_owner_resolver(key)
        if owner:
            return EffectiveRole(name=str(owner), source="project-owner")
    return None


def render_section(
    session_info: Mapping[str, Any] | None,
    *,
    ctx: Any = None,
    sessions: Any | None = None,
    project_owner_resolver: Callable[[str], str | None] | None = None,
) -> str:
    """Prompt text for this turn, or ``""`` when no injectable role applies."""
    try:
        if is_fast_excluded(session_info, ctx):
            return ""
        role = resolve_effective_role(
            session_info,
            ctx=ctx,
            sessions=sessions,
            project_owner_resolver=project_owner_resolver,
        )
        if role is None:
            return ""
        inspection = read_role(role.name)
        location = f"{display_roles_dir()}{role.name}.md"
        if inspection.missing:
            logger.error(
                "Assigned role %r is missing at %s; skipping injection",
                role.name,
                location,
            )
            return ""
        if not inspection.valid:
            logger.error(
                "Assigned role %r failed validation at %s: %s",
                role.name,
                location,
                inspection.invalid_reason,
            )
            return ""
        return inspection.rendered
    except Exception:
        logger.error("session roles prompt render failed", exc_info=True)
        return ""


__all__ = [
    "EffectiveRole",
    "emit_assignments",
    "is_branch_or_reset",
    "is_fast_excluded",
    "maybe_materialize_carryover",
    "render_section",
    "resolve_effective_role",
    "resolve_lineage_root",
    "resolve_lineage_tip",
    "sync_branch_carryover_and_refresh",
]
