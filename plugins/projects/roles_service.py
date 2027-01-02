"""Role writes, assignment changes, seeding, and the desktop state snapshot."""

from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
import stat
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from .roles_icons import (
    BUILTIN_ROLES,
    BUILTIN_SPECS,
    COLOR_PALETTE,
    HEXAGON,
    IconSpecError,
    generate_icon,
    get_icon,
    public_icon,
    save_icon,
    validate_icon_spec,
)
from .roles_resolver import (
    is_branch_or_reset,
    resolve_lineage_root,
    resolve_lineage_tip,
)
from .roles_store import (
    MIGRATION_KEY,
    RoleError,
    RoleValidationError,
    UNINITIALIZED,
    active_scope,
    assignment_map,
    cleared_entry,
    delete_assignment,
    display_roles_dir,
    emit_event,
    ensure_migration,
    explicit_entry,
    get_assignment,
    inspect_role_body,
    list_roles,
    put_assignment,
    put_assignment_if_absent,
    read_role,
    require_valid_role,
    role_scope,
    roles_dir,
    scope_or_none,
    validate_role_body,
    validate_role_name,
    write_role_file,
)

logger = logging.getLogger(__name__)

_PROFILE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}\Z")
_PROFILE_IDENTITY_MARKERS = ("config.yaml", ".env", "SOUL.md", "profile.yaml", "auth.json", "state.db")
_SIBLING_READ_CAP = 256 * 1024
_CHAIN_CAP = 1000
_EPOCH_WINDOW = "BETWEEN 0.0 AND 4200000000.0"
_RESET_REASONS_SQL = (
    "'session_reset', 'session_switch', 'idle', 'daily', 'suspended', "
    "'resume_pending_expired'"
)


def emit_roles(role: str) -> None:
    emit_event("roles.changed", {"role": role})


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


def _field(record: Any, name: str, default: Any = None) -> Any:
    if isinstance(record, Mapping):
        return record.get(name, default)
    return getattr(record, name, default)


def _count(record: Any) -> int:
    if record is None:
        return 0
    try:
        return int(_field(record, "message_count", 0) or 0)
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
    scope = scope_or_none()
    sessions = scope.sessions if scope is not None else None
    if sessions is None:
        return []
    refreshed: list[str] = []
    for cid in holders:
        try:
            if sessions.get_meta(cid) is None:
                continue
            tip = resolve_lineage_tip(cid, sessions=sessions)
            if not tip or sessions.get_meta(tip) is None:
                continue
            sessions.request_prompt_refresh(tip)
            refreshed.append(str(tip))
        except Exception:
            logger.error(
                "session roles prompt refresh skipped for %s", cid, exc_info=True
            )
    return refreshed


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
    llm: Any = None,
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
            generated = generate_icon(llm, clean, body, hint or None)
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


def _refresh_one(record: Any, root: str) -> None:
    scope = scope_or_none()
    sessions = scope.sessions if scope is not None else None
    if sessions is None:
        return
    if _count(record) <= 0:
        return
    tip = _field(record, "tip", "") or root
    if not tip:
        tip = resolve_lineage_tip(root, sessions=sessions)
    if not tip or sessions.get_meta(tip) is None:
        return
    sessions.request_prompt_refresh(tip)


def _meta_for(session_id: str) -> Any:
    scope = scope_or_none()
    sessions = scope.sessions if scope is not None else None
    if sessions is None or not session_id:
        return None
    try:
        return sessions.get_meta(session_id)
    except Exception:
        logger.debug("session roles session metadata failed", exc_info=True)
        return None


def assign_role(session_id: str, name: str) -> dict[str, Any]:
    inspection = require_valid_role(name)
    record = _meta_for(session_id)
    root = resolve_lineage_root(session_id, sessions=(scope_or_none().sessions if scope_or_none() else None))
    if not root:
        root = session_id
    put_assignment(root, explicit_entry(inspection.name))
    emit_event("assignments.changed", {"conversation_id": root, "role": inspection.name})
    _refresh_one(record, root)
    turn_one = _count(record) == 0
    return {
        "ok": True,
        "role": inspection.name,
        "root": root,
        "turn_one": turn_one,
        "message": confirm_set(inspection.name, turn_one),
    }


def clear_role(session_id: str) -> dict[str, Any]:
    record = _meta_for(session_id)
    scope = scope_or_none()
    root = resolve_lineage_root(session_id, sessions=(scope.sessions if scope else None))
    if not root:
        root = session_id
    if is_branch_or_reset(record):
        put_assignment(root, cleared_entry())
    else:
        delete_assignment(root)
    emit_event("assignments.changed", {"conversation_id": root, "role": None})
    _refresh_one(record, root)
    turn_one = _count(record) == 0
    return {
        "ok": True,
        "root": root,
        "turn_one": turn_one,
        "message": confirm_clear(turn_one),
    }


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
    ensure_migration()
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
    scope = scope_or_none()
    sessions = scope.sessions if scope is not None else None
    if sessions is not None:
        try:
            mapping: dict[str, str] = {}
            for root in assignments:
                try:
                    chain = sessions.chain(root) or (root,)
                except Exception:
                    logger.debug(
                        "session roles segment chain failed for %s",
                        root,
                        exc_info=True,
                    )
                    chain = (root,)
                for sid in chain:
                    mapping[str(sid)] = str(root)
                mapping[str(root)] = str(root)
            segments = mapping
        except Exception:
            logger.error("session roles segment map failed", exc_info=True)
            segments = {}
    return {
        "assignments": assignments,
        "roles": roles,
        "active_segment_to_root": segments,
    }


def _canonical_host_root(active: Path) -> Path:
    if active.parent.name == "profiles":
        return active.parent.parent
    return active


def _active_profile_name(active: Path, root: Path) -> str | None:
    if active.parent != root / "profiles":
        return None
    name = active.name
    if name.startswith(".") or name == "default" or not _PROFILE_ID_RE.match(name):
        return None
    return name


def _same_home(left: Path, right: Path) -> bool:
    try:
        return left.resolve(strict=False) == right.resolve(strict=False)
    except OSError:
        return str(left) == str(right)


def _parse_bool_token(value: str) -> bool | None:
    text = value.strip().lower()
    if text in {"1", "true", "yes", "on"}:
        return True
    if text in {"0", "false", "no", "off"}:
        return False
    return None


def _parse_config_scalar(value: str) -> bool | None:
    text = value.strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in ("'", '"'):
        text = text[1:-1].strip()
    if not text:
        return None
    parsed = _parse_bool_token(text)
    return parsed


def _read_multiplex_flag_text(text: str) -> bool | None:
    """Read top-level or ``gateway.multiplex_profiles`` from a small config document."""
    in_gateway = False
    try:
        lines = text.splitlines()
    except AttributeError:
        return None
    for raw in lines:
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        if "\t" in raw:
            return None
        indent = len(raw) - len(raw.lstrip(" "))
        stripped = raw.strip()
        if ":" not in stripped:
            return None
        key, _, value = stripped.partition(":")
        key = key.strip()
        value = value.strip()
        if indent == 0:
            if key == "gateway":
                if value:
                    return None
                in_gateway = True
                continue
            in_gateway = False
            if key == "multiplex_profiles":
                return _parse_config_scalar(value)
        elif in_gateway and key == "multiplex_profiles":
            return _parse_config_scalar(value)
    return None


def _explicit_multiplex_flag(root: Path) -> bool | None:
    env = os.environ.get("GATEWAY_MULTIPLEX_PROFILES")
    if env is not None and env.strip():
        parsed = _parse_bool_token(env)
        if parsed is not None:
            return parsed
    path = root / "config.yaml"
    try:
        if path.is_symlink() or not path.is_file():
            return None
        text = path.read_text(encoding="utf-8-sig")
    except (OSError, ValueError):
        return None
    try:
        return _read_multiplex_flag_text(text)
    except Exception:  # health: allow BLE001 -- unreadable config reads as unset
        return None


def _multiplex_profiles_enabled(scope: Any = None) -> bool:
    """Mirror of the host's settled multiplex flag for read-only sibling aggregation.

    An explicit value (including the retired ``false``) counts as enabled; an unset flag
    stays off unless the caller bound the number of served profiles explicitly.
    """
    if scope is not None and scope.multiplexed is not None:
        return bool(scope.multiplexed)
    active = scope.profile_home if scope is not None and scope.profile_home else active_scope().profile_home
    try:
        flag = _explicit_multiplex_flag(_canonical_host_root(active))
    except Exception:
        logger.debug("session roles multiplex flag unreadable", exc_info=True)
        return False
    return flag is not None


def _json_extract(expression: str, path: str) -> str:
    safe = (
        f"(CASE WHEN json_valid({expression}) THEN {expression} "
        f"ELSE json_object() END)"
    )
    return f"json_extract({safe}, '{path}')"


def _reset_child_sql(alias: str) -> str:
    marker = _json_extract(f"{alias}.model_config", "$._reset_from")
    return (
        f"{marker} IS NOT NULL OR EXISTS ("
        f"SELECT 1 FROM sessions p WHERE p.id = {alias}.parent_session_id "
        f"AND p.end_reason IN ({_RESET_REASONS_SQL}) "
        f"AND {alias}.session_key IS NOT NULL AND {alias}.session_key != '' "
        f"AND {alias}.session_key = p.session_key)"
    )


def _last_active(alias: str) -> str:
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
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise OSError("not a regular file") from exc
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise OSError("not a regular file")
        if info.st_size > _SIBLING_READ_CAP:
            raise OSError("file exceeds the read cap")
        raw = os.read(fd, _SIBLING_READ_CAP + 1)
    finally:
        os.close(fd)
    if len(raw) > _SIBLING_READ_CAP:
        raise OSError("file exceeds the read cap")
    return raw.decode("utf-8", errors="replace")


def _read_json_object(path: Path) -> dict[str, Any] | None:
    try:
        loaded = json.loads(_read_regular_text(path))
    except (OSError, ValueError):
        return None
    if not isinstance(loaded, dict):
        return None
    return loaded


def _resolve_sibling_icon(meta_icons: dict[str, Any], role: str) -> dict[str, Any]:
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
    try:
        dir_info = roles_dir.lstat()
    except FileNotFoundError:
        return "role file is missing"
    except OSError:
        return "role file is not a regular file"
    if stat.S_ISLNK(dir_info.st_mode) or not stat.S_ISDIR(dir_info.st_mode):
        return "role file is not a regular file"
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
                    "session roles sibling segment chain failed for %s",
                    root,
                    exc_info=True,
                )
                chain = [root]
            for sid in chain:
                mapping[str(sid)] = str(root)
            mapping[str(root)] = str(root)
    except sqlite3.Error:
        logger.debug("session roles sibling state.db unreadable", exc_info=True)
        return {}
    finally:
        if conn is not None:
            conn.close()
    return mapping


def _sibling_db_roles(data: Path) -> tuple[dict[str, dict[str, Any]], bool] | None:
    """Read a sibling's role rows and migration marker read-only, or None without a DB."""
    uri = _sibling_db_uri(data / "projects.db")
    if uri is None:
        return None
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=1.0)
        try:
            rows = conn.execute(
                "SELECT lineage_root, role, source FROM roles ORDER BY lineage_root ASC"
            ).fetchall()
        except sqlite3.Error:
            rows = []
        try:
            migrated = conn.execute(
                "SELECT value FROM meta WHERE key=?", (MIGRATION_KEY,)
            ).fetchone() is not None
        except sqlite3.Error:
            migrated = False
    except sqlite3.Error:
        return None
    finally:
        if conn is not None:
            conn.close()
    raw = {
        str(row[0]): {
            "role": (str(row[1]) if row[1] else None),
            "source": row[2],
        }
        for row in rows
        if str(row[0] or "").strip()
    }
    return raw, migrated


def _legacy_sibling_dir(home: Path) -> Path | None:
    legacy = home / "plugin-data" / "session-roles"
    try:
        info = legacy.lstat()
    except OSError:
        return None
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        return None
    return legacy


def _legacy_sibling_assignments(legacy: Path) -> dict[str, Any]:
    doc = _read_json_object(legacy / "assignments.json")
    if not doc:
        return {}
    assignments = doc.get("assignments")
    return assignments if isinstance(assignments, dict) else {}


def _read_sibling_state(home: Path) -> dict[str, Any]:
    """Read one sibling profile without creating locks or a writer database."""
    data = home / "plugin-data" / "projects"
    db_state = _sibling_db_roles(data)
    if db_state is not None and (db_state[0] or db_state[1]):
        raw = db_state[0]
        meta = _read_json_object(data / "role-meta.json")
        roles_dir = data / "roles"
    else:
        legacy = _legacy_sibling_dir(home)
        if legacy is None:
            return {"assignments": {}, "roles": [], "active_segment_to_root": {}}
        raw = _legacy_sibling_assignments(legacy)
        meta = _read_json_object(legacy / "role-meta.json")
        roles_dir = legacy / "roles"
    meta_icons = meta.get("icons") if meta else None
    if not isinstance(meta_icons, dict):
        meta_icons = {}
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


def _named_profile_has_identity(home: Path) -> bool:
    return any(
        (home / marker).is_file() or (home / marker).is_symlink()
        for marker in _PROFILE_IDENTITY_MARKERS
    )


def _is_other_live_named_profile(entry: Path, active: Path) -> bool:
    if entry.name.startswith(".") or entry.name == "default":
        return False
    if entry.is_symlink() or not entry.is_dir():
        return False
    if not _PROFILE_ID_RE.match(entry.name):
        return False
    if not entry.is_dir() or not _named_profile_has_identity(entry):
        return False
    tombstone = entry.parent / ".deleted" / entry.name
    if tombstone.exists():
        return False
    return not _same_home(entry, active)


def _sibling_has_data(home: Path) -> bool:
    data = home / "plugin-data" / "projects"
    if _path_kind(data / "projects.db") == "regular":
        return True
    return _legacy_sibling_dir(home) is not None


def _merge_home(
    assignments: dict[str, Any],
    segments: dict[str, Any],
    profiles: dict[str, Any],
    home: Path,
    profile_name: str,
) -> None:
    try:
        if not _sibling_has_data(home):
            return
        sibling = _read_sibling_state(home)
        _absorb_sibling(assignments, segments, profile_name, sibling)
        profiles[profile_name] = {
            "assignments": dict(sibling.get("assignments") or {}),
            "active_segment_to_root": dict(sibling.get("active_segment_to_root") or {}),
        }
    except Exception:
        logger.debug(
            "session roles sibling profile skipped: %s",
            profile_name,
            exc_info=True,
        )


def _sibling_homes(active: Path) -> list[tuple[Path, str]]:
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
        logger.debug("session roles sibling profile scan failed", exc_info=True)
        return homes
    for entry in children:
        try:
            if _is_other_live_named_profile(entry, active):
                homes.append((entry, entry.name))
        except OSError:
            logger.debug(
                "session roles sibling profile skipped: %s",
                entry.name,
                exc_info=True,
            )
    return homes


def _merge_sibling_profile_states(state: dict[str, Any], scope: Any = None) -> None:
    bound = scope or scope_or_none()
    active = bound.profile_home if bound is not None else active_scope().profile_home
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
    if not _multiplex_profiles_enabled(bound):
        return
    for home, name in _sibling_homes(active):
        _merge_home(assignments, segments, profiles, home, name)


def build_state(multiplexed: bool | None = None) -> dict[str, Any]:
    scope = scope_or_none()
    token = None
    if scope is not None and multiplexed is not None:
        from dataclasses import replace

        from .roles_store import _SCOPE

        scope = replace(scope, multiplexed=multiplexed)
        token = _SCOPE.set(scope)
    try:
        state = _build_single_home_state()
        _merge_sibling_profile_states(state, scope)
    finally:
        if token is not None:
            from .roles_store import _SCOPE

            _SCOPE.reset(token)
    state["palette"] = COLOR_PALETTE
    role_names = {item["name"] for item in state.get("roles", []) if isinstance(item, dict)}
    icon_names = sorted(set(BUILTIN_ROLES) | role_names)
    state["icons"] = {name: public_icon(name) for name in icon_names}
    state["icons"]["__fallback__"] = public_icon("")
    return state


__all__ = [
    "assign_role",
    "build_state",
    "clear_role",
    "confirm_clear",
    "confirm_set",
    "emit_roles",
    "empty_list_message",
    "format_write_message",
    "holder_count",
    "seed_starter_roles",
    "write_role_and_refresh",
    "write_role_with_icon",
]
