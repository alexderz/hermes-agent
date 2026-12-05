"""Role writes, assignment changes, seeding, and the desktop state snapshot."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from hermes_constants import (
    PROFILE_ID_RE,
    get_hermes_home,
    named_profile_is_live,
    reset_hermes_home_override,
    set_hermes_home_override,
)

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


def _build_single_home_state() -> dict[str, Any]:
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


def _canonical_host_root(active: Path) -> Path:
    """Host root that owns *active*.

    Same shape as ``hermes_cli.profiles.profile_root_for_env_home`` and
    ``hermes_constants``: ``<root>/profiles/<name>`` unwraps to ``<root>``;
    every other home is its own root. Taken from the active home so a named
    profile is not scanned as if it were the root, and an isolated home is
    never replaced by the process-native default.
    """
    if active.parent.name == "profiles":
        return active.parent.parent
    return active


def _active_profile_name(active: Path, root: Path) -> str | None:
    """Named-profile id when *active* is ``<root>/profiles/<name>``, else None."""
    if active.parent != root / "profiles":
        return None
    name = active.name
    if name.startswith(".") or name == "default" or not PROFILE_ID_RE.match(name):
        return None
    return name


def _same_home(left: Path, right: Path) -> bool:
    try:
        return left.resolve(strict=False) == right.resolve(strict=False)
    except OSError:
        return str(left) == str(right)


def _multiplex_profiles_enabled() -> bool:
    """True when this host's default gateway serves every profile.

    Same reader as the dashboard and the other CLI surfaces
    (``default_gateway_multiplexes``): the live ``served_profiles`` record when
    a gateway is running, else the explicit flag on the canonical root, else
    off. An unset flag is not guessed on. The root is the active home's host
    root, so the read stays on that home even when process env names another.
    """
    try:
        from hermes_cli.gateway_multiplex_mode import default_gateway_multiplexes

        root = _canonical_host_root(get_hermes_home())
        return bool(default_gateway_multiplexes(root))
    except Exception:
        logger.debug("session-roles multiplex flag unreadable", exc_info=True)
        return False


def _sibling_icon(sib_icons: dict[str, Any], role: Any) -> Any:
    if not isinstance(role, str) or not role:
        return None
    icon = sib_icons.get(role)
    if icon:
        return icon
    return public_icon(role)


def _absorb_sibling(
    assignments: dict[str, Any],
    segments: dict[str, Any],
    profile_name: str,
    sib: dict[str, Any],
) -> None:
    roles = sib.get("roles") or []
    sib_icons = {
        role["name"]: role["icon"]
        for role in roles
        if isinstance(role, dict) and role.get("name") and role.get("icon")
    }
    for cid, entry in (sib.get("assignments") or {}).items():
        if cid in assignments or not isinstance(entry, dict):
            continue
        copied = dict(entry)
        copied["icon"] = _sibling_icon(sib_icons, entry.get("role"))
        copied["profile"] = profile_name
        assignments[cid] = copied
    for seg, root in (sib.get("active_segment_to_root") or {}).items():
        if seg not in segments:
            segments[seg] = root


def _is_other_live_named_profile(entry: Path, active: Path) -> bool:
    """A live named profile under the host root, other than the active home.

    ``PROFILE_ID_RE`` plus ``named_profile_is_live`` are the repo's gates.
    Dot-prefixed staging dirs and symlinks are not profiles.
    """
    if entry.name.startswith(".") or entry.name == "default":
        return False
    if entry.is_symlink() or not entry.is_dir():
        return False
    if not PROFILE_ID_RE.match(entry.name):
        return False
    if not named_profile_is_live(entry):
        return False
    return not _same_home(entry, active)


def _merge_home(
    assignments: dict[str, Any],
    segments: dict[str, Any],
    home: Path,
    profile_name: str,
) -> None:
    marker = home / "plugin-data" / "session-roles" / "assignments.json"
    try:
        if not marker.is_file():
            return
    except OSError:
        logger.debug(
            "session-roles sibling profile skipped: %s",
            profile_name,
            exc_info=True,
        )
        return
    try:
        token = set_hermes_home_override(str(home))
        try:
            sibling = _build_single_home_state()
            _absorb_sibling(assignments, segments, profile_name, sibling)
        finally:
            reset_hermes_home_override(token)
    except Exception:
        logger.debug(
            "session-roles sibling profile skipped: %s",
            profile_name,
            exc_info=True,
        )


def _sibling_homes(active: Path) -> list[tuple[Path, str]]:
    """Other live homes under the active home's host root.

    A named active profile includes the default root. Named profiles are the
    live dirs under ``<root>/profiles`` except the active home itself.
    """
    root = _canonical_host_root(active)
    homes: list[tuple[Path, str]] = []
    if _active_profile_name(active, root) is not None and root.is_dir():
        homes.append((root, "default"))
    profiles_dir = root / "profiles"
    try:
        children = (
            sorted(profiles_dir.iterdir(), key=lambda path: path.name)
            if profiles_dir.is_dir()
            else []
        )
    except OSError:
        logger.debug("session-roles sibling profile scan failed", exc_info=True)
        return homes
    for entry in children:
        try:
            if _is_other_live_named_profile(entry, active):
                homes.append((entry, entry.name))
        except OSError:
            logger.debug(
                "session-roles sibling profile skipped: %s",
                entry.name,
                exc_info=True,
            )
    return homes


def _merge_sibling_profile_states(state: dict[str, Any]) -> None:
    """Copy sibling assignments into ``state`` without touching this home's roles.

    Each copied row keeps the sibling profile's resolved icon, so a shared role
    name cannot pick up the launch profile's color. The active home's rows and
    ``state["roles"]`` stay as ``_build_single_home_state`` wrote them.
    """
    if not _multiplex_profiles_enabled():
        return
    assignments = state.setdefault("assignments", {})
    segments = state.setdefault("active_segment_to_root", {})
    if not isinstance(assignments, dict) or not isinstance(segments, dict):
        return
    for home, name in _sibling_homes(get_hermes_home()):
        _merge_home(assignments, segments, home, name)


def build_state() -> dict[str, Any]:
    state = _build_single_home_state()
    _merge_sibling_profile_states(state)
    return state
