"""Read-only Hermes project lookup for local T3 workspace sync.

Opens ``<hermes_home>/projects.db`` with a SQLite ``mode=ro`` URI and never
migrates or writes. A missing, unreadable, or unexpected database yields
``None`` so a turn can still create a single-directory T3 project.
"""

from __future__ import annotations

import ipaddress
import logging
import os
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Sequence
from urllib.parse import urlsplit

__all__ = [
    "MAX_TRACKED_FOLDERS",
    "HermesProjectContext",
    "is_local_t3_target",
    "resolve_hermes_project_context",
]

logger = logging.getLogger(__name__)

MAX_TRACKED_FOLDERS = 128

_PROJECT_SQL = """
SELECT p.id AS project_id,
       p.slug AS slug,
       p.name AS name,
       p.primary_path AS primary_path,
       f.path AS path,
       f.label AS label,
       f.is_primary AS is_primary
FROM projects AS p
JOIN project_folders AS f ON f.project_id = p.id
WHERE COALESCE(p.archived, 0) = 0
"""


@dataclass(frozen=True)
class HermesProjectContext:
    """Hermes project that owns the current working directory.

    ``tracked_folders`` follows T3's tracked-folder rules: absolute paths,
    never the workspace root or an ancestor of it, deduplicated by realpath,
    capped at 128, each with a non-empty name. ``match_paths`` lists every
    project directory so an existing T3 project registered under any of them
    can be reused.
    """

    project_id: str
    slug: str
    name: str
    workspace_root: str
    tracked_folders: tuple[dict[str, str], ...]
    match_paths: tuple[str, ...]


@dataclass
class _Folder:
    path: str
    label: str | None
    is_primary: bool


@dataclass
class _Project:
    project_id: str
    slug: str
    name: str
    primary_path: str | None
    folders: list[_Folder]


def normalize_abs_path(path: str) -> str:
    """Absolute, user-expanded, slash-normalized path without a trailing slash."""
    text = path.strip() if isinstance(path, str) else ""
    if not text:
        return ""
    absolute = os.path.abspath(os.path.expanduser(text))
    normalized = os.path.normpath(absolute)
    if normalized != os.sep:
        normalized = normalized.rstrip("/\\")
    return normalized or os.sep


def normalize_strict_abs_path(path: str | None) -> str:
    """User-expanded, slash-normalized path when already absolute; ``""`` if relative.

    Database entries must never acquire the agent process's working directory
    through ``os.path.abspath``.
    """
    if not isinstance(path, str) or not path.strip():
        return ""
    expanded = os.path.expanduser(path.strip())
    if not os.path.isabs(expanded):
        return ""
    normalized = os.path.normpath(expanded)
    if normalized != os.sep:
        normalized = normalized.rstrip("/\\")
    return normalized or os.sep


def path_forms(path: str) -> tuple[str, ...]:
    """Normalized path plus its realpath, when that form differs."""
    norm = normalize_abs_path(path)
    if not norm:
        return ()
    forms = [norm]
    try:
        resolved = os.path.normpath(os.path.realpath(norm))
    except OSError:
        return tuple(forms)
    if resolved != os.sep:
        resolved = resolved.rstrip("/\\")
    resolved = resolved or os.sep
    if resolved not in forms:
        forms.append(resolved)
    return tuple(forms)


def is_within_root(path: str, root: str) -> bool:
    """True when ``path`` is ``root`` or a descendant of ``root`` on a path boundary.

    ``is_within_root(workspace_root, folder)`` is true when ``folder`` contains
    the workspace (it is the workspace itself or an ancestor). ``/work/app``
    does not contain ``/work/app2``.
    """
    if not path or not root or root == ".":
        return False
    try:
        Path(path).relative_to(root)
    except ValueError:
        return False
    return True


def folder_contains_workspace(folder: str, workspace_root: str) -> bool:
    """True when ``folder`` equals ``workspace_root`` or is an ancestor of it.

    Compares both the normalized path and the realpath of each side, because
    T3 rejects a tracked folder that contains ``workspaceRoot``.
    """
    folder_forms = path_forms(folder)
    root_forms = path_forms(workspace_root)
    for folder_form in folder_forms:
        for root_form in root_forms:
            if is_within_root(root_form, folder_form):
                return True
    return False


def _path_holds(folder: str, workspace: str) -> bool:
    """True when ``workspace`` is ``folder`` or a child of it, on a path boundary."""
    return is_within_root(workspace, folder)


def _match_length(folder: str, cwd_forms: Sequence[str]) -> int | None:
    """Length of the longest folder form that contains any cwd form, or None."""
    best: int | None = None
    for folder_form in path_forms(folder):
        for cwd_form in cwd_forms:
            if _path_holds(folder_form, cwd_form):
                length = len(folder_form)
                if best is None or length > best:
                    best = length
    return best


def _accessible_dir(path: str) -> bool:
    try:
        return os.path.isdir(path) and os.access(path, os.R_OK | os.X_OK)
    except OSError:
        return False


def _folder_name(path: str, label: str | None) -> str:
    if isinstance(label, str) and label.strip():
        return label.strip()
    base = Path(path).name
    if base:
        return base
    return path


def _open_projects_readonly(hermes_home: Path) -> sqlite3.Connection | None:
    """Open ``projects.db`` read-only. Never creates files and never migrates."""
    path = Path(hermes_home) / "projects.db"
    conn: sqlite3.Connection | None = None
    try:
        if not path.is_file():
            return None
        resolved = path.resolve()
        wal_path = Path(f"{resolved}-wal")
        shm_path = Path(f"{resolved}-shm")
        # file: URI keeps "?" and "#" in the home path encoded. When no WAL/SHM
        # sidecars exist, all committed rows are already in the main DB file and
        # immutable=1 prevents SQLite from creating -wal/-shm sidecars on a
        # cleanly closed WAL database. When either sidecar already exists, stay
        # on plain mode=ro so live uncheckpointed WAL frames remain visible.
        if not wal_path.exists() and not shm_path.exists():
            uri = resolved.as_uri() + "?mode=ro&immutable=1"
        else:
            uri = resolved.as_uri() + "?mode=ro"
        conn = sqlite3.connect(uri, uri=True)
        conn.execute("PRAGMA query_only = ON")
        conn.row_factory = sqlite3.Row
        return conn
    except (OSError, sqlite3.Error, ValueError):
        if conn is not None:
            try:
                conn.close()
            except (OSError, sqlite3.Error):
                pass
        return None


def _load_projects(conn: sqlite3.Connection) -> list[_Project]:
    rows = conn.execute(_PROJECT_SQL).fetchall()
    grouped: dict[str, _Project] = {}
    for row in rows:
        project_id = row["project_id"]
        raw_path = row["path"]
        if not isinstance(project_id, str) or not project_id.strip():
            continue
        folder_path = normalize_strict_abs_path(raw_path if isinstance(raw_path, str) else None)
        if not folder_path:
            continue
        project = grouped.get(project_id)
        if project is None:
            slug = row["slug"] if isinstance(row["slug"], str) else ""
            name = row["name"] if isinstance(row["name"], str) else ""
            raw_primary = row["primary_path"] if isinstance(row["primary_path"], str) else None
            primary = normalize_strict_abs_path(raw_primary) or None
            project = _Project(
                project_id=project_id.strip(),
                slug=slug.strip(),
                name=name.strip(),
                primary_path=primary,
                folders=[],
            )
            grouped[project_id] = project
        label = row["label"] if isinstance(row["label"], str) else None
        project.folders.append(
            _Folder(
                path=folder_path,
                label=label,
                is_primary=bool(row["is_primary"]),
            )
        )
    return list(grouped.values())


def _select_project(projects: Sequence[_Project], cwd: str) -> _Project | None:
    """Longest containing folder wins, then ``is_primary``, then smallest slug."""
    cwd_forms = path_forms(cwd)
    if not cwd_forms:
        return None
    best: tuple[int, int, str] | None = None
    chosen: _Project | None = None
    for project in projects:
        for folder in project.folders:
            strict_folder = normalize_strict_abs_path(folder.path)
            if not strict_folder:
                continue
            length = _match_length(strict_folder, cwd_forms)
            if length is None:
                continue
            # Ascending key: longest path, then primary, then lexicographically smallest slug.
            rank = (-length, 0 if folder.is_primary else 1, project.slug)
            if best is None or rank < best:
                best = rank
                chosen = project
    return chosen


def _choose_workspace_root(project: _Project, cwd: str) -> str:
    """Primary path when it is an accessible directory, else a project folder, else cwd."""
    cwd_norm = normalize_abs_path(cwd)
    if project.primary_path:
        primary = normalize_strict_abs_path(project.primary_path)
        if primary and _accessible_dir(primary):
            return primary

    cwd_forms = set(path_forms(cwd))
    accessible: list[tuple[_Folder, str]] = []
    for folder in project.folders:
        norm = normalize_strict_abs_path(folder.path)
        if norm and _accessible_dir(norm):
            accessible.append((folder, norm))
    if not accessible:
        return cwd_norm

    def preference(item: tuple[_Folder, str]) -> tuple[int, int, str]:
        folder, norm = item
        is_cwd = 0 if set(path_forms(norm)) & cwd_forms else 1
        return (0 if folder.is_primary else 1, is_cwd, norm)

    accessible.sort(key=preference)
    return accessible[0][1]


def _build_tracked_folders(project: _Project, workspace_root: str, cwd: str) -> tuple[dict[str, str], ...]:
    """Accessible sibling directories, filtered to T3's tracked-folder invariants."""
    candidates: list[tuple[str, str | None]] = []
    ordered = sorted(
        project.folders,
        key=lambda folder: (0 if folder.is_primary else 1, normalize_strict_abs_path(folder.path)),
    )
    for folder in ordered:
        norm = normalize_strict_abs_path(folder.path)
        if not norm or not _accessible_dir(norm):
            continue
        candidates.append((norm, folder.label))

    cwd_norm = normalize_abs_path(cwd)
    cwd_forms = set(path_forms(cwd_norm)) if cwd_norm else set()
    root_forms = set(path_forms(workspace_root))
    if (
        cwd_norm
        and os.path.isabs(cwd_norm)
        and _accessible_dir(cwd_norm)
        and cwd_forms.isdisjoint(root_forms)
    ):
        candidates.append((cwd_norm, None))

    seen: set[str] = set()
    tracked: list[dict[str, str]] = []
    for path, label in candidates:
        if folder_contains_workspace(path, workspace_root):
            continue
        forms = path_forms(path)
        if not forms or not os.path.isabs(forms[0]):
            continue
        if any(form in seen for form in forms):
            continue
        seen.update(forms)
        tracked.append({"path": forms[0], "name": _folder_name(forms[0], label)})
        if len(tracked) >= MAX_TRACKED_FOLDERS:
            break
    return tuple(tracked)


def _build_match_paths(project: _Project, workspace_root: str, cwd: str) -> tuple[str, ...]:
    """Workspace, cwd, then every absolute project folder, deduplicated, normalized."""
    ordered: list[str] = []

    def add(path: str | None, *, strict: bool = False) -> None:
        if not isinstance(path, str) or not path.strip():
            return
        norm = normalize_strict_abs_path(path) if strict else normalize_abs_path(path)
        if norm and norm not in ordered:
            ordered.append(norm)

    add(workspace_root)
    add(cwd)
    for folder in sorted(
        project.folders,
        key=lambda item: (0 if item.is_primary else 1, normalize_strict_abs_path(item.path)),
    ):
        add(folder.path, strict=True)
    return tuple(ordered)


def resolve_hermes_project_context(
    cwd: str,
    *,
    hermes_home: str | os.PathLike[str] | None = None,
) -> HermesProjectContext | None:
    """Return the active Hermes project that owns ``cwd``, or ``None``.

    The database is opened read-only. Missing files, unreadable files, and
    databases without the project tables all return ``None``.
    """
    if not isinstance(cwd, str) or not cwd.strip():
        return None
    if hermes_home is None:
        from hermes_constants import get_hermes_home

        home = get_hermes_home()
    else:
        home = Path(hermes_home)

    conn = _open_projects_readonly(home)
    if conn is None:
        return None
    try:
        try:
            projects = _load_projects(conn)
        except sqlite3.Error as exc:
            logger.debug("Hermes projects.db lookup failed: %s", type(exc).__name__)
            return None
    finally:
        try:
            conn.close()
        except (OSError, sqlite3.Error):
            pass

    project = _select_project(projects, cwd)
    if project is None:
        return None
    workspace_root = _choose_workspace_root(project, cwd)
    if not workspace_root:
        workspace_root = normalize_abs_path(cwd)
    return HermesProjectContext(
        project_id=project.project_id,
        slug=project.slug,
        name=project.name,
        workspace_root=workspace_root,
        tracked_folders=_build_tracked_folders(project, workspace_root, cwd),
        match_paths=_build_match_paths(project, workspace_root, cwd),
    )


def _hostname_is_loopback(hostname: str) -> bool:
    host = hostname.strip().lower().rstrip(".")
    if not host:
        return False
    if host == "localhost":
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return bool(ip.is_loopback)


def is_local_t3_target(*, host_alias: str, local_host_alias: str, base_url: str | None) -> bool:
    """True only when the route targets the local T3 host, not an explicit remote peer.

    An explicit non-local ``host_alias`` always takes precedence over URL
    locality, so a remote peer reached through a loopback port forward never
    reads local ``projects.db`` or receives local tracked folders. Loopback URL
    detection is used only when no host alias distinguishes local vs remote.
    """
    host = host_alias.strip() if isinstance(host_alias, str) else ""
    local = local_host_alias.strip() if isinstance(local_host_alias, str) else ""
    if host and local:
        return host == local
    if not isinstance(base_url, str) or not base_url.strip():
        return False
    try:
        hostname = urlsplit(base_url.strip()).hostname or ""
    except ValueError:
        return False
    return _hostname_is_loopback(hostname)
