"""Profile-scoped role files, icons sidecar and role assignments in ``projects.db``.

The active profile's data directory is bound per call through :func:`role_scope`
(``services.data_dir`` / ``services.profile_home`` in the plugin, a disposable
directory in tests).  Legacy ``plugin-data/session-roles`` files are migrated
once into this layout and left untouched as a backup.
"""

from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
import stat
import sys
import tempfile
import threading
import time
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterator, NoReturn

from .store import ProjectStore

logger = logging.getLogger(__name__)

ROLE_NAME_RE_TEXT = r"^[a-z0-9][a-z0-9_-]{0,47}$"
RESERVED_ROLE_NAMES = frozenset(
    {"off", "none", "clear", "remove", "show", "list", "help", "icon"}
)
MAX_RENDERED_CHARS = 4000
MAX_READ_BYTES = 256 * 1024
MAX_JSON_BYTES = 16 * 1024 * 1024
MARKER_START = "<!-- hermes-plugin-sections:start"
MARKER_END = "<!-- hermes-plugin-sections:end -->"
MIGRATION_KEY = "session_roles_migrated_v1"

OPERATOR_ONLY = "Role writes are allowed only from operator-owned interactive sessions."
UNINITIALIZED = (
    "This chat does not have a session yet. Send a message or run /new first, "
    "then run /role <name>."
)
NO_ROLE = "No role assigned to this session."
GATEWAY_DOWN = "Gateway owner is not running for this profile; no session was created."
CWD_MISSING = "cwd must be an existing directory; no session was created."

_LOCKS: dict[str, threading.RLock] = {}
_LOCKS_GUARD = threading.Lock()
_MIGRATING: set[str] = set()
_MIGRATING_GUARD = threading.Lock()


class RoleError(Exception):
    """User-facing role failure."""


class StoreError(RoleError):
    """A profile JSON file is corrupt and was left unchanged."""


class RoleValidationError(RoleError):
    """Name or body rejected before any write."""


class RoleTooLargeError(RoleValidationError):
    """Rendered section would exceed the 4,000-character ceiling."""


class UnknownRoleError(RoleError):
    """No role file with this name."""

    def __init__(self, name: str, available: list[str]):
        self.name = name
        self.available = available
        listed = ", ".join(available) if available else "(none)"
        super().__init__(
            f"Unknown role {name!r}. Available roles: {listed}. Run /role list to inspect."
        )


class RoleReadError(RoleError):
    """A role path was not a regular file we could read."""


class MigrationError(RoleError):
    """Legacy session-roles data could not be read, validated or copied safely."""


@dataclass(frozen=True, slots=True)
class RoleInspection:
    name: str
    valid: bool
    body: str
    body_chars: int
    header_chars: int
    rendered_chars: int
    max_body_chars: int
    invalid_reason: str | None
    missing: bool = False
    too_large: bool = False

    @property
    def rendered(self) -> str:
        if not self.valid:
            return ""
        return render_role_section(self.name, self.body)


@dataclass(frozen=True)
class RoleScope:
    """The profile a role operation serves."""

    data_dir: Path
    profile_home: Path
    sessions: Any = None
    llm: Any = None
    emit: Callable[[str, dict[str, Any]], Any] | None = None
    multiplexed: bool | None = None
    probe: Any = None


_SCOPE: ContextVar[RoleScope | None] = ContextVar("projects_role_scope", default=None)
_FALLBACK_SCOPES: dict[str, RoleScope] = {}
_FALLBACK_LOCK = threading.RLock()


def _profile_scope_key(profile_home: Path | str) -> str:
    home = Path(profile_home).expanduser()
    try:
        return str(home.resolve(strict=False))
    except OSError:
        return str(home.absolute())


@contextmanager
def role_scope(
    data_dir: Path,
    profile_home: Path | None = None,
    *,
    sessions: Any = None,
    llm: Any = None,
    emit: Callable[[str, dict[str, Any]], Any] | None = None,
    multiplexed: bool | None = None,
    probe: Any = None,
) -> Iterator[RoleScope]:
    """Bind the profile a role operation serves for this block."""
    data_path = Path(data_dir).expanduser()
    home = Path(profile_home).expanduser() if profile_home is not None else data_path.parent.parent
    scope = RoleScope(
        data_dir=data_path,
        profile_home=home,
        sessions=sessions,
        llm=llm,
        emit=emit,
        multiplexed=multiplexed,
        probe=probe,
    )
    token = _SCOPE.set(scope)
    try:
        yield scope
    finally:
        _SCOPE.reset(token)


def set_fallback_scope(scope: RoleScope | None) -> None:
    """Bind the profile used by adapters that receive no services (delegated bridge).

    Each profile keeps its own entry; ``None`` clears the whole registry for test teardown.
    """
    with _FALLBACK_LOCK:
        if scope is None:
            _FALLBACK_SCOPES.clear()
        else:
            _FALLBACK_SCOPES[_profile_scope_key(scope.profile_home)] = scope


def remove_fallback_scope(
    profile_home: Path | str, expected: RoleScope | None = None
) -> None:
    """Remove only one unloading profile's fallback scope; sibling profiles stay bound."""
    with _FALLBACK_LOCK:
        key = _profile_scope_key(profile_home)
        if expected is not None and _FALLBACK_SCOPES.get(key) is not expected:
            return
        _FALLBACK_SCOPES.pop(key, None)


def scope_for_current_profile() -> RoleScope | None:
    """The thread/task scope, else the registry entry for the active profile home."""
    scope = _SCOPE.get()
    if scope is not None:
        return scope
    home: Path | None = None
    constants = sys.modules.get("hermes_constants")
    resolver = getattr(constants, "get_hermes_home", None)
    if callable(resolver):
        try:
            home = Path(resolver())
        except Exception:  # health: allow BLE001 -- an unreadable active home falls back below
            home = None
    with _FALLBACK_LOCK:
        if home is not None:
            return _FALLBACK_SCOPES.get(_profile_scope_key(home))
        if len(_FALLBACK_SCOPES) == 1:
            return next(iter(_FALLBACK_SCOPES.values()))
        return None


def scope_or_none() -> RoleScope | None:
    return scope_for_current_profile()


def active_scope() -> RoleScope:
    scope = scope_or_none()
    if scope is None:
        raise RoleError("No profile is bound for role storage.")
    return scope


def emit_event(event: str, payload: dict[str, Any]) -> None:
    """Publish a role event through the bound profile, if any. Delivery never fails a write."""
    scope = scope_or_none()
    emitter = scope.emit if scope is not None else None
    if emitter is None:
        return
    try:
        emitter(event, payload)
    except Exception:  # health: allow BLE001 -- event delivery is best effort
        logger.error("session roles event %s failed", event, exc_info=True)


def header_chars(name: str) -> int:
    return len(f"# Session Role: {name}\n\n")


def render_role_section(name: str, body: str) -> str:
    return f"# Session Role: {name}\n\n{body.strip()}"


def display_roles_dir() -> str:
    return str(active_scope().data_dir / "roles") + "/"


def plugin_root() -> Path:
    return active_scope().data_dir


def roles_dir() -> Path:
    return active_scope().data_dir / "roles"


def assignments_path() -> Path:
    """The legacy JSON path, kept for the migration backup and diagnostics."""
    return active_scope().profile_home / "plugin-data" / "session-roles" / "assignments.json"


def legacy_root() -> Path:
    return active_scope().profile_home / "plugin-data" / "session-roles"


def store_path() -> Path:
    return active_scope().data_dir / "projects.db"


def validate_role_name(name: str) -> str:
    """Return the canonical role name, or raise ``RoleValidationError``."""
    cleaned = str(name or "").strip().lower()
    if cleaned in RESERVED_ROLE_NAMES:
        raise RoleValidationError(f"Role name {cleaned!r} is reserved.")
    if not re.fullmatch(ROLE_NAME_RE_TEXT, cleaned):
        shown = cleaned or str(name or "").strip()
        raise RoleValidationError(
            f"Role name {shown!r} is invalid. Use 1-48 characters: start with a "
            "letter or digit, then lowercase letters, digits, '_' or '-'."
        )
    return cleaned


def inspect_role_body(
    name: str, content: str, *, missing: bool = False
) -> RoleInspection:
    """Validate body text without raising. ``name`` must already be canonical."""
    header = header_chars(name)
    text = (content or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    body_len = len(text)
    rendered = body_len + header
    max_body = MAX_RENDERED_CHARS - header
    reason: str | None = None
    too_large = False
    if missing:
        reason = "role file is missing"
        text = ""
        body_len = 0
        rendered = header
    elif not text:
        reason = "role body is empty"
    elif MARKER_START in text or MARKER_END in text:
        reason = "role body contains a plugin section marker"
    elif rendered > MAX_RENDERED_CHARS:
        too_large = True
        over = rendered - MAX_RENDERED_CHARS
        reason = (
            f"rendered section is {rendered:,} chars "
            f"(body {body_len:,} + header {header:,}) > 4,000 max (+{over:,} chars). "
            f"Trim at least {over:,} chars and run a role write or edit the file."
        )
    return RoleInspection(
        name=name,
        valid=reason is None,
        body=text,
        body_chars=body_len,
        header_chars=header,
        rendered_chars=rendered if not missing else body_len + header,
        max_body_chars=max_body,
        invalid_reason=reason,
        missing=missing,
        too_large=too_large,
    )


def validation_error(inspection: RoleInspection) -> RoleError:
    if inspection.too_large:
        over = inspection.rendered_chars - MAX_RENDERED_CHARS
        return RoleTooLargeError(
            f"Role {inspection.name!r} is too long: rendered section is "
            f"{inspection.rendered_chars:,} chars (body {inspection.body_chars:,} + "
            f"header {inspection.header_chars:,}), exceeding the 4,000-char ceiling by "
            f"{over:,} chars. Trim at least {over:,} chars and retry; nothing was saved."
        )
    if inspection.invalid_reason == "role body is empty":
        return RoleValidationError(
            f"Role {inspection.name!r} is empty and was not saved."
        )
    if inspection.invalid_reason and "marker" in inspection.invalid_reason:
        return RoleValidationError(
            f"Role {inspection.name!r} contains a plugin section marker and was not saved."
        )
    return RoleValidationError(inspection.invalid_reason or "invalid role")


def validate_role_body(name: str, content: str) -> str:
    """Return the stripped body, or raise before the caller touches disk."""
    clean = validate_role_name(name)
    inspection = inspect_role_body(clean, content)
    if not inspection.valid:
        raise validation_error(inspection)
    return inspection.body


def _reject_symlink_dir(path: Path, label: str | None = None) -> None:
    if not path.exists() and not path.is_symlink():
        return
    try:
        info = path.lstat()
    except OSError as exc:
        raise RoleError(f"Could not stat {label or path.name}.") from exc
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise RoleError(f"{label or path.name} must be a real directory.")


def _ensure_real_dir(directory: Path, label: str | None = None) -> None:
    """Create ``directory`` at mode 0700, or refuse a symlink or non-directory."""
    name = label or directory.name
    if directory.is_symlink():
        raise RoleError(f"{name} must be a real directory.")
    _reject_symlink_dir(directory, name)
    try:
        directory.mkdir(mode=0o700, exist_ok=True)
    except FileExistsError as exc:
        raise RoleError(f"{name} must be a real directory.") from exc
    _reject_symlink_dir(directory, name)
    os.chmod(directory, 0o700)


def _profile_data_under_home(scope: RoleScope) -> bool:
    try:
        data = Path(os.path.abspath(scope.data_dir))
        home = Path(os.path.abspath(scope.profile_home))
        return data == home or home in data.parents
    except (OSError, ValueError):
        return False


def ensure_layout() -> Path:
    """Create the profile data directories at mode 0700. Never follows a symlink."""
    scope = active_scope()
    if _profile_data_under_home(scope):
        plugin_data = scope.profile_home / "plugin-data"
        _reject_symlink_dir(plugin_data, "plugin-data")
        _ensure_real_dir(plugin_data, "plugin-data")
    else:
        scope.data_dir.parent.mkdir(parents=True, exist_ok=True)
    for directory in (scope.data_dir, scope.data_dir / "roles"):
        _ensure_real_dir(directory)
    ensure_migration(scope)
    return scope.data_dir


def _migration_marker_present(scope: RoleScope) -> bool:
    """Read-only MIGRATION_KEY check so a completed migration opens no writer."""
    db_path = scope.data_dir / "projects.db"
    uri = _readonly_projects_uri(db_path)
    if uri is None:
        return False
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=0.5)
        row = conn.execute(
            "SELECT value FROM meta WHERE key=?", (MIGRATION_KEY,)
        ).fetchone()
    except sqlite3.Error:
        return False
    finally:
        if conn is not None:
            conn.close()
    return row is not None


def ensure_migration(scope: RoleScope | None = None) -> None:
    """Run the one-shot legacy ``session-roles`` import when legacy data exists."""
    active = scope or active_scope()
    legacy = active.profile_home / "plugin-data" / "session-roles"
    try:
        if legacy.is_symlink() or not legacy.is_dir():
            return
    except OSError:
        return
    key = str(active.data_dir)
    with _MIGRATING_GUARD:
        if key in _MIGRATING:
            return
        _MIGRATING.add(key)
    try:
        if _migration_marker_present(active):
            return
        store = _open_store(active)
        if store.get_meta(MIGRATION_KEY) is not None:
            return
        _migrate_legacy(store, active, legacy)
        store.set_meta(MIGRATION_KEY, str(int(time.time())))
    except Exception:  # health: allow BLE001 -- a broken legacy backup must not block role use
        logger.error(
            "session-roles legacy migration failed; migration marker left unset so the next call retries",
            exc_info=True,
        )
    finally:
        with _MIGRATING_GUARD:
            _MIGRATING.discard(key)


def _open_store(scope: RoleScope) -> ProjectStore:
    ensure_layout()
    return ProjectStore(scope.data_dir / "projects.db")


def _regular_file_kind(path: Path) -> str:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return "missing"
    except OSError:
        return "bad"
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        return "bad"
    return "regular"


def _readonly_projects_uri(db_path: Path) -> str | None:
    if _regular_file_kind(db_path) != "regular":
        return None
    wal = _regular_file_kind(db_path.with_name(db_path.name + "-wal"))
    shm = _regular_file_kind(db_path.with_name(db_path.name + "-shm"))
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


def _read_roles_map_readonly(db_path: Path) -> dict[str, dict[str, Any]]:
    uri = _readonly_projects_uri(db_path)
    if uri is None:
        return {}
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=0.5)
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT * FROM roles ORDER BY lineage_root ASC"
        ).fetchall()
    except sqlite3.Error:
        return {}
    finally:
        if conn is not None:
            conn.close()
    return {
        str(row["lineage_root"]): data
        for row in rows
        if str(row["lineage_root"] or "").strip()
        and (data := ProjectStore._role_row(row)) is not None
    }


def _read_legacy_assignments(legacy: Path) -> dict[str, Any]:
    path = legacy / "assignments.json"
    kind = _regular_file_kind(path)
    if kind == "missing":
        return {}
    if kind != "regular":
        raise MigrationError("legacy assignments.json is not a regular file")
    try:
        loaded = json.loads(_read_regular(path, max_bytes=MAX_JSON_BYTES))
    except (OSError, RoleReadError, ValueError) as exc:
        raise MigrationError(
            f"legacy assignments.json is unreadable or invalid: {exc}"
        ) from exc
    if not isinstance(loaded, dict):
        raise MigrationError("legacy assignments.json is not a JSON object")
    assignments = loaded.get("assignments", {})
    if not isinstance(assignments, dict):
        raise MigrationError("legacy assignments.json has an invalid assignments mapping")
    return assignments


def _copy_legacy_role_files(legacy: Path, destination: Path) -> None:
    source_dir = legacy / "roles"
    roles_destination = destination / "roles"
    try:
        source_info = source_dir.lstat()
    except FileNotFoundError:
        entries = None
    except OSError as exc:
        raise MigrationError("legacy roles directory is unreadable") from exc
    else:
        if stat.S_ISLNK(source_info.st_mode) or not stat.S_ISDIR(source_info.st_mode):
            raise MigrationError("legacy roles is not a real directory")
        try:
            entries = sorted(source_dir.iterdir(), key=lambda path: path.name)
        except OSError as exc:
            raise MigrationError("legacy roles directory could not be listed") from exc
    for entry in entries or ():
        if entry.suffix != ".md":
            continue
        if entry.is_symlink() or not entry.is_file():
            raise MigrationError(
                f"legacy role file {entry.name} is not a regular file"
            )
        try:
            clean = validate_role_name(entry.stem)
        except RoleValidationError as exc:
            raise MigrationError(
                f"legacy role file {entry.name} has an invalid name"
            ) from exc
        target = roles_destination / f"{clean}.md"
        if target.exists() or target.is_symlink():
            continue
        try:
            text = _read_regular(entry)
        except (OSError, RoleReadError) as exc:
            raise MigrationError(
                f"legacy role file {entry.name} is unreadable"
            ) from exc
        try:
            _atomic_text(target, text)
        except Exception as exc:  # health: allow BLE001 -- any copy failure aborts the marker
            raise MigrationError(
                f"legacy role file {entry.name} could not be copied"
            ) from exc

    folder = legacy / "role-meta.json"
    kind = _regular_file_kind(folder)
    if kind == "missing":
        return
    if kind != "regular":
        raise MigrationError("legacy role-meta.json is not a regular file")
    try:
        loaded = json.loads(_read_regular(folder, max_bytes=MAX_JSON_BYTES))
    except (OSError, RoleReadError, ValueError) as exc:
        raise MigrationError(
            f"legacy role-meta.json is unreadable or invalid: {exc}"
        ) from exc
    if not isinstance(loaded, dict):
        raise MigrationError("legacy role-meta.json is not a JSON object")
    icons = loaded.get("icons", {})
    if not isinstance(icons, dict):
        raise MigrationError("legacy role-meta.json has an invalid icons mapping")
    meta = destination / "role-meta.json"

    def mutate(doc: dict[str, Any]) -> dict[str, Any]:
        current = dict(doc.get("icons") or {})
        changed = False
        for name, spec in icons.items():
            if not isinstance(name, str) or name in current:
                continue
            current[name] = spec
            changed = True
        if not changed:
            return doc
        return {"schema_version": 1, "icons": current}

    try:
        update_json(meta, mutate, {"schema_version": 1, "icons": {}})
    except Exception as exc:  # health: allow BLE001 -- merge failure aborts the marker
        raise MigrationError(
            f"legacy role-meta.json could not be merged: {exc}"
        ) from exc


def _migrate_legacy(store: ProjectStore, scope: RoleScope, legacy: Path) -> None:
    """Copy legacy assignments, role markdown and icon metadata without overwriting."""
    assignments = _read_legacy_assignments(legacy)
    for root, entry in assignments.items():
        if not isinstance(root, str) or not root.strip() or not isinstance(entry, dict):
            raise MigrationError("legacy assignments.json has an invalid entry")
        role = entry.get("role")
        role_text: str | None = None
        if role is not None:
            if not isinstance(role, str) or not role.strip():
                raise MigrationError(f"legacy assignment {root!r} has an invalid role")
            try:
                role_text = validate_role_name(role)
            except RoleValidationError as exc:
                raise MigrationError(
                    f"legacy assignment {root!r} has an invalid role"
                ) from exc
        source_value = entry.get("source")
        if source_value is not None and not isinstance(source_value, str):
            raise MigrationError(f"legacy assignment {root!r} has an invalid source")
        source = str(source_value or ("cleared" if role_text is None else "explicit"))
        updated = entry.get("updated_at")
        if updated is None:
            stamp = None
        else:
            try:
                stamp = float(updated)
            except (TypeError, ValueError) as exc:
                raise MigrationError(
                    f"legacy assignment {root!r} has an invalid updated_at"
                ) from exc
        try:
            store.put_role_if_absent(
                root, role=role_text, source=source, updated_at=stamp
            )
        except sqlite3.Error as exc:
            raise MigrationError(
                f"legacy assignment {root!r} could not be stored: {exc}"
            ) from exc
    _ensure_real_dir(scope.data_dir / "roles")
    _copy_legacy_role_files(legacy, scope.data_dir)


def role_path(name: str) -> Path:
    clean = validate_role_name(name)
    directory = ensure_layout() / "roles"
    path = directory / f"{clean}.md"
    if path.parent != directory:
        raise RoleValidationError(f"Role name {clean!r} is invalid.")
    return path


def _read_regular(path: Path, *, max_bytes: int = MAX_READ_BYTES) -> str:
    flags = os.O_RDONLY
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    if nofollow:
        flags |= nofollow
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise RoleReadError("not a regular file") from exc
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise RoleReadError("not a regular file")
        if info.st_size > max_bytes:
            raise RoleReadError("file exceeds the read cap")
        with os.fdopen(fd, "rb") as stream:
            fd = -1
            raw = stream.read(max_bytes + 1)
    finally:
        if fd >= 0:
            os.close(fd)
    if len(raw) > max_bytes:
        raise RoleReadError("file exceeds the read cap")
    return raw.decode("utf-8", errors="replace")


def _atomic_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=path.parent, prefix=f".{path.name}.", suffix=".tmp"
    )
    tmp = Path(tmp_name)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
        os.chmod(path, 0o600)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise


def _located_role(name: str) -> tuple[str, Path]:
    clean = validate_role_name(name)
    directory = roles_dir()
    path = directory / f"{clean}.md"
    if path.parent != directory:
        raise RoleValidationError(f"Role name {clean!r} is invalid.")
    return clean, path


def read_role(name: str) -> RoleInspection:
    clean, path = _located_role(name)
    if path.is_symlink():
        return RoleInspection(
            name=clean,
            valid=False,
            body="",
            body_chars=0,
            header_chars=header_chars(clean),
            rendered_chars=header_chars(clean),
            max_body_chars=MAX_RENDERED_CHARS - header_chars(clean),
            invalid_reason="role file is not a regular file",
            missing=False,
        )
    if not path.exists():
        return inspect_role_body(clean, "", missing=True)
    try:
        text = _read_regular(path)
    except RoleReadError as exc:
        reason = (
            "role file exceeds the read cap"
            if "cap" in str(exc)
            else "role file is not a regular file"
        )
        return RoleInspection(
            name=clean,
            valid=False,
            body="",
            body_chars=0,
            header_chars=header_chars(clean),
            rendered_chars=header_chars(clean),
            max_body_chars=MAX_RENDERED_CHARS - header_chars(clean),
            invalid_reason=reason,
        )
    inspection = inspect_role_body(clean, text)
    if not inspection.valid:
        logger.error(
            "session role %s is invalid (%s) at %s",
            clean,
            inspection.invalid_reason,
            display_roles_dir(),
        )
    return inspection


def write_role_file(name: str, content: str) -> RoleInspection:
    clean = validate_role_name(name)
    inspection = inspect_role_body(clean, content)
    if not inspection.valid:
        raise validation_error(inspection)
    path = role_path(clean)
    _atomic_text(path, inspection.body + "\n")
    return inspection


def list_role_names() -> list[str]:
    directory = roles_dir()
    if directory.is_symlink() or not directory.is_dir():
        return []
    names: list[str] = []
    for entry in directory.iterdir():
        if entry.is_symlink() or not entry.is_file() or entry.suffix != ".md":
            continue
        try:
            names.append(validate_role_name(entry.stem))
        except RoleValidationError:
            continue
    return sorted(set(names))


def list_roles() -> list[RoleInspection]:
    ensure_migration()
    return [read_role(name) for name in list_role_names()]


def require_valid_role(name: str) -> RoleInspection:
    clean = validate_role_name(name)
    inspection = read_role(clean)
    if inspection.missing:
        raise UnknownRoleError(clean, list_role_names())
    if not inspection.valid:
        raise validation_error(inspection)
    return inspection


def _lock_error(lock_path: Path) -> RoleError:
    return RoleError(f"{lock_path.name} must be a regular lock file.")


@contextmanager
def locked_file(path: Path) -> Iterator[None]:
    """Sibling ``fcntl`` lock plus a process-local re-entrant lock."""
    ensure_layout()
    lock_path = path.with_name(f".{path.name}.lock")
    with _LOCKS_GUARD:
        thread_lock = _LOCKS.setdefault(str(lock_path), threading.RLock())
    with thread_lock:
        flags = os.O_CREAT | os.O_RDWR
        nofollow = getattr(os, "O_NOFOLLOW", 0)
        if nofollow:
            flags |= nofollow
        try:
            fd = os.open(lock_path, flags, 0o600)
        except OSError as exc:
            raise _lock_error(lock_path) from exc
        try:
            os.fchmod(fd, 0o600)
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise _lock_error(lock_path)
            with os.fdopen(fd, "a+b") as handle:
                fd = -1
                if os.name == "nt":  # pragma: no cover - Windows lock
                    import msvcrt

                    if handle.seek(0, os.SEEK_END) == 0:
                        handle.write(b"\0")
                        handle.flush()
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
                else:
                    import fcntl

                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
                try:
                    yield
                finally:
                    if os.name == "nt":  # pragma: no cover - Windows unlock
                        import msvcrt

                        handle.seek(0)
                        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                    else:
                        import fcntl

                        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        finally:
            if fd >= 0:
                os.close(fd)


def _read_json_file(path: Path, default: dict[str, Any]) -> dict[str, Any]:
    if path.is_symlink():
        logger.error("roles data file %s is a symlink; ignoring it", path.name)
        return dict(default)
    if not path.exists():
        return dict(default)
    try:
        text = _read_regular(path, max_bytes=MAX_JSON_BYTES)
        loaded = json.loads(text)
    except (OSError, RoleReadError, ValueError):
        logger.error(
            "roles data file %s is unreadable; treating it as empty", path.name
        )
        return dict(default)
    if not isinstance(loaded, dict):
        logger.error(
            "roles data file %s is not an object; treating it as empty", path.name
        )
        return dict(default)
    return loaded


def _refuse_corrupt(path: Path, reason: str) -> NoReturn:
    logger.error(
        "roles data file %s is corrupt or unreadable (%s); refusing to overwrite it",
        path.name,
        reason,
    )
    raise StoreError(
        f"{path.name} is corrupt or unreadable ({reason}) and was not overwritten. "
        "Repair or remove the file, then retry."
    )


def _load_json_for_update(path: Path, default: dict[str, Any]) -> dict[str, Any]:
    if path.is_symlink() or not path.exists():
        return dict(default)
    try:
        text = _read_regular(path, max_bytes=MAX_JSON_BYTES)
    except (OSError, RoleReadError):
        _refuse_corrupt(path, "unreadable")
    try:
        loaded = json.loads(text)
    except ValueError:
        _refuse_corrupt(path, "invalid JSON")
    if not isinstance(loaded, dict):
        _refuse_corrupt(path, "not a JSON object")
    return loaded


def update_json(
    path: Path,
    mutator: Callable[[dict[str, Any]], dict[str, Any]],
    default: dict[str, Any],
) -> dict[str, Any]:
    with locked_file(path):
        current = _load_json_for_update(path, default)
        updated = mutator(current)
        if updated is not current:
            _atomic_text(path, json.dumps(updated, indent=2) + "\n")
    return updated


# ── assignments in projects.db ──────────────────────────────────────────────


def _assignment_entry(row: dict[str, Any]) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "role": row.get("role"),
        "source": row.get("source"),
        "updated_at": row.get("updated_at"),
    }
    if row.get("project_id") is not None:
        entry["project_id"] = row["project_id"]
    if row.get("parent_root") is not None:
        entry["parent_root"] = row["parent_root"]
    return entry


def assignment_map() -> dict[str, dict[str, Any]]:
    scope = scope_or_none()
    if scope is None:
        return {}
    db_path = scope.data_dir / "projects.db"
    legacy = scope.profile_home / "plugin-data" / "session-roles"
    try:
        legacy_present = not legacy.is_symlink() and legacy.is_dir()
    except OSError:
        legacy_present = False
    if _regular_file_kind(db_path) != "regular" and not legacy_present:
        return {}
    try:
        if legacy_present:
            ensure_migration(scope)
        rows = _read_roles_map_readonly(db_path) if _regular_file_kind(db_path) == "regular" else {}
    except (RoleError, sqlite3.Error, OSError):
        logger.error("roles assignment read failed", exc_info=True)
        return {}
    return {root: _assignment_entry(row) for root, row in rows.items()}


def get_assignment(conversation_id: str) -> dict[str, Any] | None:
    if not conversation_id:
        return None
    scope = scope_or_none()
    if scope is None:
        return None
    try:
        ensure_migration(scope)
        row = _open_store(scope).get_role(conversation_id)
    except (RoleError, sqlite3.Error, OSError):
        logger.error("roles assignment read failed", exc_info=True)
        return None
    return _assignment_entry(row) if row is not None else None


def put_assignment(conversation_id: str, entry: dict[str, Any]) -> None:
    if not conversation_id:
        raise RoleError("assignment key is empty")
    scope = active_scope()
    ensure_migration(scope)
    _open_store(scope).put_role(
        conversation_id,
        role=entry.get("role"),
        source=str(entry.get("source") or ("cleared" if not entry.get("role") else "explicit")),
        project_id=entry.get("project_id"),
        parent_root=entry.get("parent_root"),
        updated_at=entry.get("updated_at"),
    )


def put_assignment_if_absent(
    root: str, entry: dict[str, Any]
) -> tuple[dict[str, Any], bool]:
    """Store ``entry`` only when ``root`` is absent. Check and write share one transaction."""
    if not root:
        raise ValueError("assignment key is empty")
    scope = active_scope()
    ensure_migration(scope)
    row, written = _open_store(scope).put_role_if_absent(
        root,
        role=entry.get("role"),
        source=str(entry.get("source") or ("cleared" if not entry.get("role") else "explicit")),
        project_id=entry.get("project_id"),
        parent_root=entry.get("parent_root"),
        updated_at=entry.get("updated_at"),
    )
    return _assignment_entry(row), written


def delete_assignment(conversation_id: str) -> bool:
    scope = active_scope()
    ensure_migration(scope)
    return _open_store(scope).delete_role(conversation_id)


def prune_assignments(ids: list[str]) -> list[str]:
    wanted = [item for item in ids if item]
    if not wanted:
        return []
    scope = active_scope()
    ensure_migration(scope)
    return _open_store(scope).prune_roles(wanted)


def explicit_entry(role: str) -> dict[str, Any]:
    return {"role": role, "source": "explicit", "updated_at": int(time.time())}


def cleared_entry() -> dict[str, Any]:
    return {"role": None, "source": "cleared", "updated_at": int(time.time())}


__all__ = [
    "CWD_MISSING",
    "GATEWAY_DOWN",
    "MARKER_END",
    "MARKER_START",
    "MAX_JSON_BYTES",
    "MAX_READ_BYTES",
    "MAX_RENDERED_CHARS",
    "MIGRATION_KEY",
    "NO_ROLE",
    "OPERATOR_ONLY",
    "RESERVED_ROLE_NAMES",
    "ROLE_NAME_RE_TEXT",
    "UNINITIALIZED",
    "MigrationError",
    "RoleError",
    "RoleInspection",
    "RoleReadError",
    "RoleScope",
    "RoleTooLargeError",
    "RoleValidationError",
    "StoreError",
    "UnknownRoleError",
    "active_scope",
    "assignment_map",
    "assignments_path",
    "cleared_entry",
    "delete_assignment",
    "display_roles_dir",
    "emit_event",
    "ensure_layout",
    "ensure_migration",
    "explicit_entry",
    "get_assignment",
    "header_chars",
    "inspect_role_body",
    "legacy_root",
    "list_role_names",
    "list_roles",
    "locked_file",
    "plugin_root",
    "prune_assignments",
    "put_assignment",
    "put_assignment_if_absent",
    "read_role",
    "remove_fallback_scope",
    "render_role_section",
    "require_valid_role",
    "role_path",
    "role_scope",
    "roles_dir",
    "scope_for_current_profile",
    "scope_or_none",
    "set_fallback_scope",
    "store_path",
    "update_json",
    "validate_role_body",
    "validate_role_name",
    "validation_error",
    "write_role_file",
]
