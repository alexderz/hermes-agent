"""Profile-scoped role files and chat assignments.

Storage is resolved on every call from ``get_hermes_home()`` so two profiles never
share a cache. Role markdown stays plain prompt text; icons live in a sidecar.
"""

from __future__ import annotations

import json
import logging
import os
import re
import stat
import tempfile
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterator, NoReturn

from hermes_constants import display_hermes_home, get_hermes_home

logger = logging.getLogger(__name__)

ROLE_NAME_RE_TEXT = r"^[a-z0-9][a-z0-9_-]{0,47}$"
RESERVED_ROLE_NAMES = frozenset(
    {"off", "none", "clear", "remove", "show", "list", "help", "icon"}
)
MAX_RENDERED_CHARS = 4000
MAX_READ_BYTES = 256 * 1024
MARKER_START = "<!-- hermes-plugin-sections:start"
MARKER_END = "<!-- hermes-plugin-sections:end"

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


def header_chars(name: str) -> int:
    return len(f"# Session Role: {name}\n\n")


def render_role_section(name: str, body: str) -> str:
    return f"# Session Role: {name}\n\n{body.strip()}"


def display_roles_dir() -> str:
    return f"{display_hermes_home()}/plugin-data/session-roles/roles/"


def plugin_root() -> Path:
    return get_hermes_home() / "plugin-data" / "session-roles"


def roles_dir() -> Path:
    return plugin_root() / "roles"


def assignments_path() -> Path:
    return plugin_root() / "assignments.json"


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


def _reject_symlink_dir(path: Path) -> None:
    if not path.exists() and not path.is_symlink():
        return
    try:
        info = path.lstat()
    except OSError as exc:
        raise RoleError(f"Could not stat {path.name}.") from exc
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise RoleError(f"{path.name} must be a real directory.")


def _ensure_real_dir(directory: Path) -> None:
    """Create ``directory`` at mode 0700, or refuse a symlink or non-directory."""
    if directory.is_symlink():
        raise RoleError(f"{directory.name} must be a real directory.")
    _reject_symlink_dir(directory)
    try:
        directory.mkdir(mode=0o700, exist_ok=True)
    except FileExistsError as exc:
        raise RoleError(f"{directory.name} must be a real directory.") from exc
    _reject_symlink_dir(directory)
    os.chmod(directory, 0o700)


def ensure_layout() -> Path:
    """Create the profile data directories at mode 0700. Never follows a symlink."""
    plugin_data = get_hermes_home() / "plugin-data"
    _ensure_real_dir(plugin_data)
    root = plugin_data / "session-roles"
    for directory in (root, root / "roles"):
        _ensure_real_dir(directory)
    return root


def role_path(name: str) -> Path:
    clean = validate_role_name(name)
    directory = ensure_layout() / "roles"
    path = directory / f"{clean}.md"
    if path.parent != directory:
        raise RoleValidationError(f"Role name {clean!r} is invalid.")
    return path


def _read_regular(path: Path) -> str:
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
        raw = os.read(fd, MAX_READ_BYTES + 1)
    finally:
        os.close(fd)
    if len(raw) > MAX_READ_BYTES:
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
        inspection = inspect_role_body(clean, "", missing=False)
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
    """Sibling ``fcntl`` lock plus a process-local re-entrant lock.

    The lock file is created at mode 0600 and opened with ``O_NOFOLLOW`` so a
    planted symlink cannot redirect the lock onto another file.
    """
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


def _default_assignments() -> dict[str, Any]:
    return {"schema_version": 1, "assignments": {}}


def _read_json_file(path: Path, default: dict[str, Any]) -> dict[str, Any]:
    if path.is_symlink():
        logger.error("session-roles data file %s is a symlink; ignoring it", path.name)
        return dict(default)
    if not path.exists():
        return dict(default)
    try:
        text = _read_regular(path)
        loaded = json.loads(text)
    except (OSError, RoleReadError, ValueError):
        logger.error(
            "session-roles data file %s is unreadable; treating it as empty", path.name
        )
        return dict(default)
    if not isinstance(loaded, dict):
        logger.error(
            "session-roles data file %s is not an object; treating it as empty",
            path.name,
        )
        return dict(default)
    return loaded


def _refuse_corrupt(path: Path, reason: str) -> NoReturn:
    logger.error(
        "session-roles data file %s is corrupt or unreadable (%s); "
        "refusing to overwrite it",
        path.name,
        reason,
    )
    raise StoreError(
        f"{path.name} is corrupt or unreadable ({reason}) and was not overwritten. "
        "Repair or remove the file, then retry."
    )


def _load_json_for_update(path: Path, default: dict[str, Any]) -> dict[str, Any]:
    """Load JSON for a mutating update.

    A missing file, or a symlink that the caller will replace in place, uses
    ``default``. An existing regular file that is unreadable, truncated, or not
    a JSON object is refused so other sessions' rows are not wiped.
    """
    if path.is_symlink() or not path.exists():
        return dict(default)
    try:
        text = _read_regular(path)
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
        # Returning the same object means the mutator declined the write.
        # Replace the path itself. The shared JSON helper resolves symlinks
        # first, which would write the link target outside this profile.
        if updated is not current:
            _atomic_text(path, json.dumps(updated, indent=2) + "\n")
    return updated


def assignment_document() -> dict[str, Any]:
    path = assignments_path()
    if not path.exists() and not path.is_symlink():
        return _default_assignments()
    lock_path = path.with_name(f".{path.name}.lock")
    if lock_path.is_symlink():
        logger.error(
            "session-roles lock %s is a symlink; reading %s without it",
            lock_path.name,
            path.name,
        )
        loaded = _read_json_file(path, _default_assignments())
    else:
        with locked_file(path):
            loaded = _read_json_file(path, _default_assignments())
    assignments = loaded.get("assignments")
    if not isinstance(assignments, dict):
        return _default_assignments()
    return {"schema_version": 1, "assignments": assignments}


def assignment_map() -> dict[str, dict[str, Any]]:
    raw = assignment_document()["assignments"]
    clean: dict[str, dict[str, Any]] = {}
    for key, entry in raw.items():
        if isinstance(key, str) and isinstance(entry, dict):
            clean[key] = entry
    return clean


def get_assignment(conversation_id: str) -> dict[str, Any] | None:
    if not conversation_id:
        return None
    entry = assignment_map().get(conversation_id)
    return dict(entry) if isinstance(entry, dict) else None


def put_assignment(conversation_id: str, entry: dict[str, Any]) -> None:
    def mutate(doc: dict[str, Any]) -> dict[str, Any]:
        assignments = dict(doc.get("assignments") or {})
        assignments[conversation_id] = entry
        return {"schema_version": 1, "assignments": assignments}

    update_json(assignments_path(), mutate, _default_assignments())


def put_assignment_if_absent(
    root: str, entry: dict[str, Any]
) -> tuple[dict[str, Any], bool]:
    """Store ``entry`` only when ``root`` is absent. Check and write share one lock."""
    if not root:
        raise ValueError("assignment key is empty")
    stored = dict(entry)
    written = False

    def mutate(doc: dict[str, Any]) -> dict[str, Any]:
        nonlocal stored, written
        assignments = doc.get("assignments")
        if isinstance(assignments, dict) and root in assignments:
            current = assignments[root]
            stored = dict(current) if isinstance(current, dict) else {}
            written = False
            return doc
        updated = dict(assignments) if isinstance(assignments, dict) else {}
        updated[root] = dict(entry)
        stored = dict(entry)
        written = True
        return {"schema_version": 1, "assignments": updated}

    update_json(assignments_path(), mutate, _default_assignments())
    return stored, written


def delete_assignment(conversation_id: str) -> bool:
    removed = False

    def mutate(doc: dict[str, Any]) -> dict[str, Any]:
        nonlocal removed
        assignments = dict(doc.get("assignments") or {})
        removed = conversation_id in assignments
        assignments.pop(conversation_id, None)
        return {"schema_version": 1, "assignments": assignments}

    update_json(assignments_path(), mutate, _default_assignments())
    return removed


def prune_assignments(ids: list[str]) -> list[str]:
    wanted = {item for item in ids if item}
    removed: list[str] = []

    def mutate(doc: dict[str, Any]) -> dict[str, Any]:
        assignments = dict(doc.get("assignments") or {})
        for key in list(assignments):
            if key in wanted:
                removed.append(key)
                del assignments[key]
        return {"schema_version": 1, "assignments": assignments}

    if wanted:
        update_json(assignments_path(), mutate, _default_assignments())
    return removed


def explicit_entry(role: str) -> dict[str, Any]:
    return {"role": role, "source": "explicit", "updated_at": int(time.time())}


def cleared_entry() -> dict[str, Any]:
    return {"role": None, "source": "cleared", "updated_at": int(time.time())}
