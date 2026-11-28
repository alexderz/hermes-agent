"""Role writes, assignment changes, seeding, and the desktop state snapshot."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from .events import emit_assignments, emit_roles
from .icons import (
    BUILTIN_ROLES,
    generate_icon,
    get_icon,
    public_icon,
    save_icon,
    validate_icon_spec,
)
from .lineage import call_with_persistence, resolve_lineage_root, resolve_lineage_tip
from .resolver import is_branch_or_reset
from .store import (
    assignment_map,
    cleared_entry,
    delete_assignment,
    display_roles_dir,
    explicit_entry,
    list_roles,
    put_assignment,
    read_role,
    require_valid_role,
    roles_dir,
    validate_role_body,
    validate_role_name,
    write_role_file,
)

logger = logging.getLogger(__name__)


def format_write_message(info: dict[str, Any]) -> str:
    return (
        f"Updated {info['role']} ({info['body_chars']:,} / {info['max_body_chars']:,} body chars; "
        f"{info['rendered_chars']:,} / 4,000 rendered chars including "
        f"{info['header_chars']:,}-char header). Queued next-turn prompt refresh for "
        f"{info['refreshed_sessions']} active sessions holding this role; "
        "in-flight turns are untouched."
    )


def confirm_set(name: str, turn_one: bool) -> str:
    if turn_one:
        return f"Role set to {name} (explicit; active on Turn 1)."
    return f"Role set to {name} (explicit). Takes effect on the next turn."


def confirm_clear(turn_one: bool) -> str:
    if turn_one:
        return "Role cleared (explicit; active on Turn 1)."
    return "Role cleared (explicit). Takes effect on the next turn."


def _count(record: Any) -> int:
    try:
        return int(getattr(record, "message_count", 0) or 0)
    except (TypeError, ValueError):
        return 0


def _refresh_holders(name: str) -> list[str]:
    holders = [
        cid
        for cid, entry in assignment_map().items()
        if isinstance(entry, dict) and entry.get("role") == name
    ]
    if not holders:
        return []

    def work(db: Any) -> list[str]:
        refreshed: list[str] = []
        for cid in holders:
            try:
                if db.sessions.get(cid) is None:
                    continue
                tip = resolve_lineage_tip(cid, persistence=db)
                if db.sessions.get(tip) is None:
                    continue
                db.sessions.request_prompt_refresh(tip)
                refreshed.append(str(tip))
            except Exception:
                logger.error(
                    "session-roles prompt refresh skipped for %s", cid, exc_info=True
                )
        return refreshed

    try:
        return call_with_persistence(work, None)
    except Exception:
        logger.error("session-roles holder refresh failed", exc_info=True)
        return []


def write_role_and_refresh(name: str, content: str) -> dict[str, Any]:
    inspection = write_role_file(name, content)
    refreshed = _refresh_holders(inspection.name)
    emit_roles(inspection.name)
    info = {
        "ok": True,
        "role": inspection.name,
        "body_chars": inspection.body_chars,
        "header_chars": inspection.header_chars,
        "rendered_chars": inspection.rendered_chars,
        "max_body_chars": inspection.max_body_chars,
        "max_chars": 4000,
        "refreshed_sessions": len(refreshed),
        "refreshed": refreshed,
    }
    info["message"] = format_write_message(info)
    return info


def write_role_with_icon(
    name: str,
    content: str,
    *,
    icon: dict[str, Any] | None = None,
    icon_hint: str | None = None,
    auto_icon: bool = True,
    ctx: Any = None,
) -> dict[str, Any]:
    """Validate an explicit icon before the markdown write. Generation failure stays non-fatal."""
    clean = validate_role_name(name)
    body = validate_role_body(clean, content)
    explicit = validate_icon_spec(icon) if icon is not None else None
    info = write_role_and_refresh(clean, body)
    saved = None
    hint = (icon_hint or "").strip()
    if explicit is not None:
        saved = save_icon(clean, explicit)
        emit_roles(clean)
    else:
        needs_icon = bool(hint) or (
            auto_icon and clean not in BUILTIN_ROLES and get_icon(clean) is None
        )
        if needs_icon:
            generated = generate_icon(ctx, clean, body, hint or None)
            if generated is not None:
                saved = save_icon(clean, generated)
                emit_roles(clean)
            else:
                info["icon_warning"] = (
                    f"Could not generate an icon for {clean!r} "
                    "(the icon generator was unavailable or returned invalid geometry). "
                    "The role keeps the default hexagon."
                )
    info["icon"] = saved
    return info


def _refresh_one(db: Any, root: str, record: Any) -> None:
    if _count(record) <= 0:
        return
    tip = resolve_lineage_tip(root, persistence=db)
    if db.sessions.get(tip) is None:
        return
    db.sessions.request_prompt_refresh(tip)


def assign_role(session_id: str, name: str) -> dict[str, Any]:
    inspection = require_valid_role(name)

    def work(db: Any) -> dict[str, Any]:
        record = db.sessions.get(session_id) if session_id else None
        root = resolve_lineage_root(session_id, persistence=db)
        put_assignment(root, explicit_entry(inspection.name))
        emit_assignments(root, inspection.name)
        _refresh_one(db, root, record)
        turn_one = _count(record) == 0
        return {
            "ok": True,
            "role": inspection.name,
            "root": root,
            "turn_one": turn_one,
            "message": confirm_set(inspection.name, turn_one),
        }

    return call_with_persistence(work, None)


def clear_role(session_id: str) -> dict[str, Any]:
    def work(db: Any) -> dict[str, Any]:
        record = db.sessions.get(session_id) if session_id else None
        root = resolve_lineage_root(session_id, persistence=db)
        if is_branch_or_reset(record):
            put_assignment(root, cleared_entry())
        else:
            delete_assignment(root)
        emit_assignments(root, None)
        _refresh_one(db, root, record)
        turn_one = _count(record) == 0
        return {
            "ok": True,
            "root": root,
            "turn_one": turn_one,
            "message": confirm_clear(turn_one),
        }

    return call_with_persistence(work, None)


def holder_count(name: str) -> int:
    return sum(
        1
        for entry in assignment_map().values()
        if isinstance(entry, dict) and entry.get("role") == name
    )


def seed_starter_roles(force: bool = False) -> dict[str, Any]:
    bundled = Path(__file__).resolve().parent / "starter_roles"
    written: list[str] = []
    skipped: list[str] = []
    for path in sorted(bundled.glob("*.md")):
        name = validate_role_name(path.stem)
        existing = roles_dir() / f"{name}.md"
        if existing.is_file() and not existing.is_symlink() and not force:
            skipped.append(name)
            continue
        write_role_and_refresh(name, path.read_text(encoding="utf-8-sig"))
        written.append(name)
    return {"ok": True, "written": written, "skipped": skipped}


def empty_list_message() -> str:
    return f"No roles defined yet in {display_roles_dir()}."


def build_state() -> dict[str, Any]:
    roles = []
    for inspection in list_roles():
        roles.append(
            {
                "name": inspection.name,
                "chars": inspection.body_chars,
                "header_chars": inspection.header_chars,
                "rendered_chars": inspection.rendered_chars,
                "max_body_chars": inspection.max_body_chars,
                "valid": inspection.valid,
                "invalid_reason": inspection.invalid_reason,
                "icon": public_icon(inspection.name),
            }
        )
    assignments: dict[str, Any] = {}
    for cid, entry in assignment_map().items():
        role = entry.get("role")
        reason = None
        if role:
            inspection = read_role(str(role))
            if not inspection.valid:
                reason = inspection.invalid_reason
        assignments[cid] = {
            "role": role,
            "source": entry.get("source"),
            "invalid_reason": reason,
        }
    segments: dict[str, str] = {}
    try:

        def work(db: Any) -> dict[str, str]:
            mapping: dict[str, str] = {}
            for root in assignments:
                try:
                    chain = db.lineage.chain(root) or (root,)
                except Exception:
                    logger.debug(
                        "session-roles segment chain failed for %s",
                        root,
                        exc_info=True,
                    )
                    chain = (root,)
                for sid in chain:
                    mapping[str(sid)] = str(root)
                mapping[str(root)] = str(root)
            return mapping

        segments = call_with_persistence(work, None)
    except Exception:
        logger.error("session-roles segment map failed", exc_info=True)
        segments = {}
    return {
        "assignments": assignments,
        "roles": roles,
        "active_segment_to_root": segments,
    }
