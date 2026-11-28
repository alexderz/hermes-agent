"""Effective role for one turn, including worker exclusion and branch carryover."""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Any, Callable, Mapping

from persistence.conversation.sessions import SessionLineageKind

from .events import emit_assignments
from .lineage import call_with_persistence, resolve_lineage_root
from .store import (
    display_roles_dir,
    explicit_entry,
    get_assignment,
    put_assignment_if_absent,
    read_role,
)

_SECTIONS_START = "<!-- hermes-plugin-sections:start -->"
_SECTIONS_END = "<!-- hermes-plugin-sections:end -->"
_ROLE_HEADER = re.compile(r"^# Session Role: .+$", re.MULTILINE)

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class EffectiveRole:
    name: str
    source: str


def _probe(ctx: Any, name: str, default: Any) -> Any:
    if ctx is None:
        return default
    fn = getattr(ctx, name, None)
    if not callable(fn):
        return default
    try:
        return fn()
    except Exception:
        logger.debug("session-roles probe %s failed", name, exc_info=True)
        return default


def _delegated(ctx: Any) -> bool:
    if ctx is not None:
        return bool(_probe(ctx, "in_delegated_child", False))
    from hermes_cli.plugin_session import in_delegated_child

    return bool(in_delegated_child())


def _fork(ctx: Any) -> bool:
    if ctx is not None:
        return bool(_probe(ctx, "fork_origin", ""))
    from hermes_cli.plugin_session import fork_origin

    return bool(fork_origin())


def is_fast_excluded(session_info: Mapping[str, Any] | None, ctx: Any = None) -> bool:
    """True for workers and detached forks. Does not touch persistence."""
    info = session_info or {}
    if info.get("platform") == "subagent":
        return True
    if _delegated(ctx):
        return True
    if _fork(ctx):
        return True
    return False


def _structurally_excluded(record: Any) -> bool:
    if record is None:
        return False
    if getattr(record, "source", None) == "subagent":
        return True
    if getattr(record, "lineage_kind", None) == SessionLineageKind.DELEGATE:
        return True
    config = getattr(record, "model_config", None) or {}
    return bool(config.get("_delegate_from"))


def _parent_marker(record: Any) -> str:
    if record is None:
        return ""
    parent = getattr(record, "branched_from", None) or getattr(
        record, "reset_from", None
    )
    if parent:
        return str(parent)
    config = getattr(record, "model_config", None) or {}
    if not isinstance(config, Mapping):
        config = {}
    marker = config.get("_branched_from") or config.get("_reset_from")
    if marker:
        return str(marker)
    kind = getattr(record, "lineage_kind", None)
    if kind in (SessionLineageKind.BRANCH, SessionLineageKind.RESET):
        fallback = getattr(record, "parent_session_id", None)
        if fallback:
            return str(fallback)
    return ""


def is_branch_or_reset(record: Any) -> bool:
    if record is None:
        return False
    if _parent_marker(record):
        return True
    kind = getattr(record, "lineage_kind", None)
    return kind in (SessionLineageKind.BRANCH, SessionLineageKind.RESET)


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
    session_id: str, persistence: Any | None = None
) -> dict[str, Any] | None:
    """Copy an explicit parent role onto a branch or reset child. Synchronous on Turn 1."""
    if not session_id:
        return None

    def work(db: Any) -> dict[str, Any] | None:
        try:
            record = db.sessions.get(session_id)
        except Exception:
            logger.debug("session-roles carryover lookup failed", exc_info=True)
            return None
        parent = _parent_marker(record)
        if not parent:
            return None
        child_root = resolve_lineage_root(session_id, persistence=db)
        existing = get_assignment(child_root)
        if existing is not None:
            return existing
        parent_root = resolve_lineage_root(parent, persistence=db)
        return _copy_explicit(get_assignment(parent_root), child_root)

    return call_with_persistence(work, persistence)


def _sections_block(prompt: str) -> str | None:
    start = prompt.find(_SECTIONS_START)
    if start < 0:
        return None
    content = start + len(_SECTIONS_START)
    end = prompt.find(_SECTIONS_END, content)
    if end < 0:
        return None
    return prompt[content:end]


def _at_section_boundary(tail: str) -> bool:
    """True when ``tail`` ends the role section instead of continuing its body."""
    rest = tail.lstrip(" \t")
    if rest == "":
        return True
    if not rest.startswith("\n"):
        return False
    after = rest.lstrip("\n")
    return after == "" or after.startswith("## ") or after.startswith("<!--")


def _appears_verbatim(block: str, rendered: str) -> bool:
    start = 0
    while True:
        index = block.find(rendered, start)
        if index < 0:
            return False
        if _at_section_boundary(block[index + len(rendered) :]):
            return True
        start = index + 1


def _prompt_matches_effective(prompt: str, rendered: str) -> bool:
    """True when the stored prompt already matches the child's effective role."""
    block = _sections_block(prompt)
    if rendered:
        if block is None or not _appears_verbatim(block, rendered):
            return False
        expected = rendered.split("\n", 1)[0]
        headers = _ROLE_HEADER.findall(block)
        return all(header == expected for header in headers)
    if block is None:
        return True
    return "# Session Role:" not in block


def _rendered_assignment(entry: dict[str, Any] | None) -> str:
    if not entry or not entry.get("role"):
        return ""
    inspection = read_role(str(entry["role"]))
    if not inspection.valid:
        return ""
    return inspection.rendered


def sync_branch_carryover_and_refresh(
    session_id: str, persistence: Any | None = None
) -> None:
    """Copy an explicit parent role and refresh a stale copied system prompt.

    A matching stored prompt is left alone so the warm cache survives. An empty
    stored prompt is also left alone: Turn 1 builds it from scratch.
    """
    if not session_id:
        return

    def work(db: Any) -> None:
        try:
            record = db.sessions.get(session_id)
        except Exception:
            logger.debug("session-roles carryover lookup failed", exc_info=True)
            return
        if record is None or _structurally_excluded(record):
            return
        if _parent_marker(record):
            maybe_materialize_carryover(session_id, persistence=db)
        if not is_branch_or_reset(record):
            return
        prompt = getattr(record, "system_prompt", None)
        if not isinstance(prompt, str) or not prompt:
            return
        root = resolve_lineage_root(session_id, persistence=db)
        rendered = _rendered_assignment(get_assignment(root))
        if _prompt_matches_effective(prompt, rendered):
            return
        try:
            db.sessions.request_prompt_refresh(session_id)
        except Exception:
            logger.error(
                "session-roles prompt refresh request failed for %s",
                session_id,
                exc_info=True,
            )

    call_with_persistence(work, persistence)


def _assignment_key(session_info: Mapping[str, Any], db: Any) -> str:
    conversation = str(session_info.get("conversation_id") or "").strip()
    if conversation:
        return conversation
    session_id = str(session_info.get("session_id") or "").strip()
    if not session_id:
        return ""
    return resolve_lineage_root(session_id, persistence=db)


def resolve_effective_role(
    session_info: Mapping[str, Any] | None,
    *,
    ctx: Any = None,
    persistence: Any | None = None,
    project_owner_resolver: Callable[[str], str | None] | None = None,
) -> EffectiveRole | None:
    info = dict(session_info or {})
    if is_fast_excluded(info, ctx):
        return None

    def work(db: Any) -> EffectiveRole | None:
        session_id = str(info.get("session_id") or "").strip()
        record = None
        if session_id:
            try:
                record = db.sessions.get(session_id)
            except Exception:
                logger.debug("session-roles session lookup failed", exc_info=True)
                record = None
        if _structurally_excluded(record):
            return None
        key = _assignment_key(info, db)
        if not key:
            return None
        entry = get_assignment(key)
        if entry is None and session_id:
            entry = maybe_materialize_carryover(session_id, persistence=db)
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

    return call_with_persistence(work, persistence)


def render_section(
    session_info: Mapping[str, Any] | None,
    *,
    ctx: Any = None,
    persistence: Any | None = None,
    project_owner_resolver: Callable[[str], str | None] | None = None,
) -> str:
    """Prompt text for this turn, or ``""`` when no injectable role applies."""
    try:
        if is_fast_excluded(session_info, ctx):
            return ""
        role = resolve_effective_role(
            session_info,
            ctx=ctx,
            persistence=persistence,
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
        logger.error("session-roles prompt render failed", exc_info=True)
        return ""
