"""Role writes, assignment changes, seeding, and the desktop state snapshot."""

from __future__ import annotations

import json
import logging
import sqlite3
import stat
from pathlib import Path
from typing import Any

from hermes_constants import (
    PROFILE_ID_RE,
    get_hermes_home,
    named_profile_is_live,
)

from .events import emit_assignments, emit_roles
from .icons import (
    BUILTIN_ROLES,
    BUILTIN_SPECS,
    HEXAGON,
    IconSpecError,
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
    inspect_role_body,
    list_roles,
    put_assignment,
    read_role,
    require_valid_role,
    RoleValidationError,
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
    (``default_gateway_multiplexes``): true when a live gateway's
    ``served_profiles`` record lists profiles, or, when no live record exists,
    when the multiplex flag or env is explicitly set. A retired explicit false
    counts as set. False only when that choice is unset, or when a live
    gateway recorded an empty served set. The root is the active home's host
    root, so the read stays on that home even when process env names another.
    """
    try:
        from hermes_cli.gateway_multiplex_mode import default_gateway_multiplexes

        root = _canonical_host_root(get_hermes_home())
        return bool(default_gateway_multiplexes(root))
    except Exception:
        logger.debug("session-roles multiplex flag unreadable", exc_info=True)
        return False


_SIBLING_READ_CAP = 256 * 1024
_CHAIN_CAP = 1000
# Compression-continuation step, inlined from the store walk so a sibling read
# does not import a private module. Keep the predicates and the last-active
# ordering aligned with persistence/sqlite/conversation/_store/compression.py.
_EPOCH_WINDOW = "BETWEEN 0.0 AND 4200000000.0"
_RESET_REASONS_SQL = (
    "'session_reset', 'session_switch', 'idle', 'daily', 'suspended', "
    "'resume_pending_expired'"
)


def _json_extract(expression: str, path: str) -> str:
    """Non-throwing JSON marker lookup. Invalid text reads as an empty object."""
    safe = (
        f"(CASE WHEN json_valid({expression}) THEN {expression} "
        f"ELSE json_object() END)"
    )
    return f"json_extract({safe}, '{path}')"


def _reset_child_sql(alias: str) -> str:
    """Reset fork: the marker, or the pre-marker same-key heuristic."""
    marker = _json_extract(f"{alias}.model_config", "$._reset_from")
    return (
        f"{marker} IS NOT NULL OR EXISTS ("
        f"SELECT 1 FROM sessions p WHERE p.id = {alias}.parent_session_id "
        f"AND p.end_reason IN ({_RESET_REASONS_SQL}) "
        f"AND {alias}.session_key IS NOT NULL AND {alias}.session_key != '' "
        f"AND {alias}.session_key = p.session_key)"
    )


def _last_active(alias: str) -> str:
    """Freshest of last_activity_at and the latest message time, else started_at."""
    msg_max = (
        f"(SELECT MAX(_act_m.timestamp) FROM messages _act_m "
        f"INDEXED BY idx_messages_session "
        f"WHERE _act_m.session_id = {alias}.id "
        f"AND _act_m.timestamp {_EPOCH_WINDOW})"
    )
    return (
        f"COALESCE((SELECT MAX(_act_v.v) FROM ("
        f"SELECT {alias}.last_activity_at AS v UNION ALL SELECT {msg_max}"
        f") _act_v WHERE _act_v.v {_EPOCH_WINDOW}), "
        f"(SELECT _win.v FROM (SELECT {alias}.started_at AS v) _win "
        f"WHERE _win.v {_EPOCH_WINDOW}))"
    )


def _chain_step_sql(*, exclude_markerless_subagents: bool) -> str:
    """One compression-continuation step.

    A chat does not continue into a child its subagent created when that child
    has no ``_delegate_from`` marker, the parent is not itself a worker, and
    the child was not adopted onto the chat. A store from before
    ``created_source`` cannot express that case; the walker drops the clause.
    """
    worker_parent = (
        f"((COALESCE(parent.created_source, '') = 'subagent' "
        f"OR COALESCE(parent.source, '') = 'subagent' "
        f"OR COALESCE({_json_extract('parent.model_config', '$._delegate_from')}, '') <> '') "
        f"AND {_json_extract('parent.model_config', '$._chat_adopted')} IS NULL)"
    )
    delegate_child = (
        f"((COALESCE({_json_extract('child.model_config', '$._delegate_from')}, '') <> '' "
        f"OR COALESCE(child.created_source, '') = 'subagent') "
        f"AND {_json_extract('child.model_config', '$._reset_from')} IS NULL "
        f"AND {_json_extract('child.model_config', '$._chat_adopted')} IS NULL)"
    )
    subagent_clause = (
        f"  AND NOT (NOT {worker_parent} AND {delegate_child})\n"
        if exclude_markerless_subagents
        else ""
    )
    return f"""
SELECT child.id
FROM sessions parent
JOIN sessions child ON child.parent_session_id = parent.id
WHERE parent.id = ?
  AND parent.end_reason = 'compression'
  AND {_json_extract('child.model_config', '$._branched_from')} IS NULL
  AND {_json_extract('child.model_config', '$._delegate_from')} IS NULL
  AND NOT ({_reset_child_sql('child')})
  AND COALESCE(child.source, '') != 'tool'
{subagent_clause}ORDER BY
  CASE
    WHEN child.end_reason = 'compression' THEN 0
    WHEN child.ended_at IS NULL THEN 1
    ELSE 2
  END,
  {_last_active('child')} DESC,
  child.started_at DESC,
  child.id DESC
LIMIT 1
"""


_CHAIN_STEP_SQL = _chain_step_sql(exclude_markerless_subagents=True)
_CHAIN_STEP_SQL_WITHOUT_CREATED = _chain_step_sql(exclude_markerless_subagents=False)


def _read_regular_text(path: Path) -> str:
    """Read a regular file. A symlink or a missing path is an error, not a create."""
    if path.is_symlink() or not path.is_file():
        raise OSError("not a regular file")
    if path.stat().st_size > _SIBLING_READ_CAP:
        raise OSError("file exceeds the read cap")
    return path.read_text(encoding="utf-8")


def _read_json_object(path: Path) -> dict[str, Any] | None:
    try:
        loaded = json.loads(_read_regular_text(path))
    except (OSError, ValueError):
        return None
    if not isinstance(loaded, dict):
        return None
    return loaded


def _resolve_sibling_icon(meta_icons: dict[str, Any], role: str) -> dict[str, Any]:
    """Builtin, custom, or fallback icon from an already-loaded meta map.

    Does not call ``get_icon`` or ``public_icon``: those load ``role-meta.json``
    through ``locked_file``, which creates a lock file.
    """
    spec = meta_icons.get(role)
    if isinstance(spec, dict):
        try:
            clean = validate_icon_spec(spec)
        except IconSpecError:
            clean = None
        if clean is not None:
            return {**clean, "source": "custom"}
    builtin = BUILTIN_SPECS.get(role)
    if builtin is not None:
        return {
            "paths": list(builtin["paths"]),
            "circles": [dict(item) for item in builtin["circles"]],
            "color": builtin["color"],
            "source": "builtin",
        }
    return {
        "paths": list(HEXAGON["paths"]),
        "circles": [],
        "color": HEXAGON["color"],
        "source": "fallback",
    }


def _sibling_invalid_reason(roles_dir: Path, role: str) -> str | None:
    try:
        clean = validate_role_name(role)
    except RoleValidationError as exc:
        return str(exc)
    path = roles_dir / f"{clean}.md"
    if path.parent != roles_dir or path.is_symlink():
        return "role file is not a regular file"
    if not path.is_file():
        return "role file is missing"
    try:
        text = _read_regular_text(path)
    except OSError as exc:
        if "cap" in str(exc):
            return "role file exceeds the read cap"
        return "role file is not a regular file"
    inspection = inspect_role_body(clean, text)
    if not inspection.valid:
        return inspection.invalid_reason
    return None


def _path_kind(path: Path) -> str:
    """``regular``, ``missing``, or ``bad`` from lstat. Never follows a symlink."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return "missing"
    except OSError:
        return "bad"
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        return "bad"
    return "regular"


def _sibling_db_uri(db_path: Path) -> str | None:
    """Read-only URI that neither creates sidecars nor reads a stale checkpoint.

    ``mode=ro`` on a paired WAL database reads the live tip and creates nothing.
    ``immutable=1`` on a checkpointed database (no sidecars) reads the main file
    and creates nothing. An unpaired sidecar, a symlink, or a non-regular file
    fails closed: SQLite would otherwise create the missing half or ignore a
    live WAL and return the checkpoint.
    """
    if _path_kind(db_path) != "regular":
        return None
    wal = _path_kind(db_path.with_name(db_path.name + "-wal"))
    shm = _path_kind(db_path.with_name(db_path.name + "-shm"))
    if wal == "bad" or shm == "bad":
        return None
    try:
        uri = db_path.as_uri()
    except ValueError:
        return None
    if wal == "regular" and shm == "regular":
        return f"{uri}?mode=ro"
    if wal == "missing" and shm == "missing":
        return f"{uri}?mode=ro&immutable=1"
    return None


def _compression_chain(conn: sqlite3.Connection, root: str) -> list[str]:
    chain = [root] if root else []
    seen = set(chain)
    current = root
    sql = _CHAIN_STEP_SQL
    for _ in range(_CHAIN_CAP):
        try:
            row = conn.execute(sql, (current,)).fetchone()
        except sqlite3.OperationalError as exc:
            if sql is _CHAIN_STEP_SQL_WITHOUT_CREATED or "created_source" not in str(exc):
                raise
            sql = _CHAIN_STEP_SQL_WITHOUT_CREATED
            row = conn.execute(sql, (current,)).fetchone()
        child = row[0] if row else None
        if not child or child in seen:
            return chain
        child = str(child)
        seen.add(child)
        chain.append(child)
        current = child
    return chain


def _sibling_segments(home: Path, roots: list[str]) -> dict[str, str]:
    """Map compression segments for *roots*. An unsafe database stays empty."""
    if not roots:
        return {}
    uri = _sibling_db_uri(home / "state.db")
    if uri is None:
        return {}
    mapping: dict[str, str] = {}
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=1.0)
        for root in roots:
            try:
                chain = _compression_chain(conn, root) or [root]
            except sqlite3.Error:
                logger.debug(
                    "session-roles sibling segment chain failed for %s",
                    root,
                    exc_info=True,
                )
                chain = [root]
            for sid in chain:
                mapping[str(sid)] = str(root)
            mapping[str(root)] = str(root)
    except sqlite3.Error:
        logger.debug("session-roles sibling state.db unreadable", exc_info=True)
        return {}
    finally:
        if conn is not None:
            conn.close()
    return mapping


def _read_sibling_state(home: Path) -> dict[str, Any]:
    """Read one sibling profile without creating locks or a writer database.

    ``assignments.json`` and ``role-meta.json`` are plain reads. Role files are
    plain reads. ``state.db`` is opened only when it already exists, its WAL
    sidecars are paired or both absent, and there is at least one assignment,
    and only with a URI that does not create sidecars.
    """
    data = home / "plugin-data" / "session-roles"
    loaded = _read_json_object(data / "assignments.json")
    raw = loaded.get("assignments") if loaded else None
    if not isinstance(raw, dict) or not raw:
        return {"assignments": {}, "roles": [], "active_segment_to_root": {}}
    meta = _read_json_object(data / "role-meta.json")
    meta_icons = meta.get("icons") if meta else None
    if not isinstance(meta_icons, dict):
        meta_icons = {}
    roles_dir = data / "roles"
    assignments: dict[str, Any] = {}
    roles: list[dict[str, Any]] = []
    seen: set[str] = set()
    for cid, entry in raw.items():
        if not isinstance(cid, str) or not isinstance(entry, dict):
            continue
        role = entry.get("role")
        reason = None
        if isinstance(role, str) and role:
            reason = _sibling_invalid_reason(roles_dir, role)
            if role not in seen:
                seen.add(role)
                roles.append(
                    {"name": role, "icon": _resolve_sibling_icon(meta_icons, role)}
                )
        assignments[cid] = {
            "role": role,
            "source": entry.get("source"),
            "invalid_reason": reason,
        }
    return {
        "assignments": assignments,
        "roles": roles,
        "active_segment_to_root": _sibling_segments(home, list(assignments)),
    }


def _sibling_icon(sib_icons: dict[str, Any], role: Any) -> Any:
    if not isinstance(role, str) or not role:
        return None
    icon = sib_icons.get(role)
    if icon:
        return icon
    return _resolve_sibling_icon({}, role)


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
    profiles: dict[str, Any],
    home: Path,
    profile_name: str,
) -> None:
    marker = home / "plugin-data" / "session-roles" / "assignments.json"
    try:
        if marker.is_symlink() or not marker.is_file():
            return
    except OSError:
        logger.debug(
            "session-roles sibling profile skipped: %s",
            profile_name,
            exc_info=True,
        )
        return
    try:
        sibling = _read_sibling_state(home)
        _absorb_sibling(assignments, segments, profile_name, sibling)
        profiles[profile_name] = {
            "assignments": dict(sibling.get("assignments") or {}),
            "active_segment_to_root": dict(sibling.get("active_segment_to_root") or {}),
        }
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
    name cannot pick up the launch profile's color. Sibling files are read
    only: no lock file, no layout directory, and no ``state.db`` is created.
    The active home's rows and ``state["roles"]`` stay as
    ``_build_single_home_state`` wrote them.
    """
    active = get_hermes_home()
    active_name = _active_profile_name(active, _canonical_host_root(active)) or "default"
    assignments = state.setdefault("assignments", {})
    segments = state.setdefault("active_segment_to_root", {})
    if not isinstance(assignments, dict) or not isinstance(segments, dict):
        return
    profiles = state.setdefault("profiles", {})
    if isinstance(profiles, dict):
        profiles[active_name] = {
            "assignments": dict(assignments),
            "active_segment_to_root": dict(segments),
        }
    if not _multiplex_profiles_enabled():
        return
    for home, name in _sibling_homes(active):
        _merge_home(assignments, segments, profiles, home, name)


def build_state() -> dict[str, Any]:
    state = _build_single_home_state()
    _merge_sibling_profile_states(state)
    return state
