"""Read-only Hermes project lookup for local T3 workspace sync.

Reads the host's shared ``projects.db`` (or a named profile's legacy local DB
before migration) through a verified temporary snapshot copy and never writes,
migrates, or creates SQLite sidecar files in ``hermes_home``. On shared v1.1.0+
databases, projects are scoped to the home's profile via ``project_agents``.
A missing, unreadable, or unexpected database yields ``None`` so a turn can
still create a single-directory T3 project.
"""

from __future__ import annotations

import ipaddress
import json
import logging
import os
import shutil
import sqlite3
import stat
import tempfile
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Sequence, TypeVar
from urllib.parse import urlsplit

__all__ = [
    "MAX_TRACKED_FOLDERS",
    "HermesProjectContext",
    "find_hermes_project",
    "is_local_t3_target",
    "list_hermes_projects",
    "read_sqlite_snapshot",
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


_T = TypeVar("_T")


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


_SNAPSHOT_COPY_ATTEMPTS = 3


def _regular_file_sig(path: Path) -> tuple[bool, int, int, int, int] | None:
    """Return ``(exists, ino, size, mtime_ns, ctime_ns)``, or ``None`` for non-regular files."""
    try:
        st = os.stat(path)
    except FileNotFoundError:
        return (False, 0, 0, 0, 0)
    except OSError:
        return None
    if not stat.S_ISREG(st.st_mode):
        return None
    return (True, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def read_sqlite_snapshot(
    db_path: Path | str,
    loader: Callable[[sqlite3.Connection], _T],
    *,
    prefix: str = "hermes-t3-ro-",
) -> _T | None:
    """Run ``loader`` against a consistent zero-write temporary snapshot of ``db_path``.

    Copies the database plus any ``-wal`` / ``-journal`` sidecars into a private
    temporary directory, verifying file stat signatures before and after the copy
    so torn mid-write snapshots are retried or discarded. SQLite replays WAL or
    rolls back hot journals strictly on the disposable copy, so no write or
    sidecar file is ever created beside the live database.
    """
    path = Path(db_path)
    try:
        if not path.is_file():
            return None
        resolved = path.resolve()
    except OSError:
        return None

    wal_path = Path(f"{resolved}-wal")
    journal_path = Path(f"{resolved}-journal")
    try:
        with tempfile.TemporaryDirectory(prefix=prefix) as tmp_dir_str:
            tmp_dir = Path(tmp_dir_str)
            tmp_db = tmp_dir / "snapshot.db"
            tmp_wal = tmp_dir / "snapshot.db-wal"
            tmp_journal = tmp_dir / "snapshot.db-journal"

            copied = False
            for _ in range(_SNAPSHOT_COPY_ATTEMPTS):
                before = (
                    _regular_file_sig(resolved),
                    _regular_file_sig(wal_path),
                    _regular_file_sig(journal_path),
                )
                if any(sig is None for sig in before):
                    return None
                assert before[0] is not None and before[1] is not None and before[2] is not None
                if not before[0][0]:
                    return None
                for leftover in (tmp_db, tmp_wal, tmp_journal):
                    try:
                        leftover.unlink()
                    except FileNotFoundError:
                        pass
                try:
                    shutil.copyfile(resolved, tmp_db)
                    if before[1][0]:
                        shutil.copyfile(wal_path, tmp_wal)
                    if before[2][0]:
                        shutil.copyfile(journal_path, tmp_journal)
                except FileNotFoundError:
                    continue
                after = (
                    _regular_file_sig(resolved),
                    _regular_file_sig(wal_path),
                    _regular_file_sig(journal_path),
                )
                if before == after:
                    copied = True
                    break
            if not copied:
                logger.debug("Hermes database %s changed concurrently during snapshot copy", path.name)
                return None

            conn: sqlite3.Connection | None = None
            try:
                conn = sqlite3.connect(str(tmp_db))
                conn.row_factory = sqlite3.Row
                return loader(conn)
            except sqlite3.Error as exc:
                logger.debug("Hermes %s snapshot read failed: %s", path.name, type(exc).__name__)
                return None
            finally:
                if conn is not None:
                    try:
                        conn.close()
                    except (OSError, sqlite3.Error):
                        pass
    except (OSError, sqlite3.Error, ValueError):
        return None


def _projects_store(hermes_home: Path | str) -> tuple[Path, str]:
    """Return ``(db_path, profile)`` for ``hermes_home`` under v1.1.0 shared projects.

    Named profiles live at ``<root>/profiles/<name>`` and share ``<root>/projects.db``.
    When that shared DB is absent, a named profile falls back to its own legacy
    ``<profile_home>/projects.db``. Plain homes (including the default profile) keep
    using their own ``projects.db`` and map to profile ``default``.
    """
    home = Path(hermes_home)
    raw_name: str | None
    try:
        from hermes_constants import profile_layout_name, profile_layout_root
    except ImportError:
        if home.parent.name == "profiles":
            host_root = home.parent.parent
            raw_name = home.name
        else:
            host_root = home
            raw_name = None
    else:
        host_root = Path(profile_layout_root(home))
        raw_name = profile_layout_name(home)

    profile = raw_name.strip() if isinstance(raw_name, str) else ""
    if not profile or profile.casefold() == "default":
        profile = "default"
    else:
        profile = profile.lower()

    db_path = host_root / "projects.db"
    if host_root != home and not db_path.is_file():
        db_path = home / "projects.db"
    return db_path, profile


def _load_projects_from_home(hermes_home: Path) -> list[_Project] | None:
    """Load active projects for ``hermes_home``'s profile from a zero-write snapshot."""
    db_path, profile = _projects_store(hermes_home)
    return read_sqlite_snapshot(
        db_path,
        lambda conn: _load_projects(conn, profile=profile),
        prefix="hermes-t3-projects-ro-",
    )


def _project_agent_filter(conn: sqlite3.Connection, profile: str) -> tuple[str, tuple[str, ...]]:
    """SQL condition and params scoping projects to ``profile`` via ``project_agents``.

    Shared DBs (v1.1.0+) record per-profile ownership in ``project_agents``. The
    default profile also keeps legacy unattached projects. A database without the
    table (or its key columns) is pre-sharing and keeps the original unfiltered view.
    """
    columns = _table_columns(conn, "project_agents")
    if not {"project_id", "profile"} <= columns:
        return "", ()
    raw = profile.strip() if isinstance(profile, str) else ""
    name = "default" if not raw or raw.casefold() == "default" else raw.lower()
    if name == "default":
        clause = (
            "(EXISTS (SELECT 1 FROM project_agents pa "
            "WHERE pa.project_id = p.id AND pa.profile = ?) "
            "OR NOT EXISTS (SELECT 1 FROM project_agents pa WHERE pa.project_id = p.id))"
        )
        return clause, ("default",)
    clause = (
        "EXISTS (SELECT 1 FROM project_agents pa "
        "WHERE pa.project_id = p.id AND pa.profile = ?)"
    )
    return clause, (name,)


def _load_projects(conn: sqlite3.Connection, profile: str = "default") -> list[_Project]:
    agent_clause, params = _project_agent_filter(conn, profile)
    sql = _PROJECT_SQL if not agent_clause else f"{_PROJECT_SQL}\n  AND {agent_clause}"
    rows = conn.execute(sql, params).fetchall()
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


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    try:
        rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
    except sqlite3.Error:
        return set()
    return {str(row["name"]) for row in rows if row["name"]}


def _optional_text(row: sqlite3.Row, column: str) -> str:
    value = row[column] if column in row.keys() else None
    return value.strip() if isinstance(value, str) else ""


def _load_project_dicts(conn: sqlite3.Connection, profile: str = "default") -> list[dict[str, Any]]:
    project_cols = _table_columns(conn, "projects")
    if not project_cols or "id" not in project_cols:
        raise sqlite3.OperationalError("projects table missing")
    optional = [
        name
        for name in ("description", "icon", "color", "board_slug", "created_at")
        if name in project_cols
    ]
    conditions: list[str] = []
    agent_clause, params = _project_agent_filter(conn, profile)
    if "archived" in project_cols:
        conditions.append("COALESCE(p.archived, 0) = 0")
    if agent_clause:
        conditions.append(agent_clause)
    where_clause = f" WHERE {' AND '.join(conditions)}" if conditions else ""
    select_cols = ["p.id AS id", "p.slug AS slug", "p.name AS name", "p.primary_path AS primary_path"]
    select_cols.extend(f"p.{name} AS {name}" for name in optional)
    rows = conn.execute(
        f"SELECT {', '.join(select_cols)} FROM projects AS p{where_clause}", params
    ).fetchall()
    projects: dict[str, dict[str, Any]] = {}
    for row in rows:
        raw_id = row["id"]
        if not isinstance(raw_id, str) or not raw_id.strip():
            continue
        project_id = raw_id.strip()
        primary = normalize_strict_abs_path(
            row["primary_path"] if isinstance(row["primary_path"], str) else None
        )
        item: dict[str, Any] = {
            "id": project_id,
            "slug": (row["slug"] or "").strip() if isinstance(row["slug"], str) else "",
            "name": (row["name"] or "").strip() if isinstance(row["name"], str) else "",
            "description": _optional_text(row, "description"),
            "icon": _optional_text(row, "icon"),
            "color": _optional_text(row, "color"),
            "board_slug": _optional_text(row, "board_slug"),
            "primary_path": primary or None,
            "created_at": row["created_at"] if "created_at" in row.keys() else None,
            "folders": [],
        }
        projects[project_id] = item

    folder_cols = _table_columns(conn, "project_folders")
    if folder_cols and {"project_id", "path"} <= folder_cols:
        label_expr = "label" if "label" in folder_cols else "NULL AS label"
        primary_expr = "is_primary" if "is_primary" in folder_cols else "0 AS is_primary"
        folder_rows = conn.execute(
            f"SELECT project_id, path, {label_expr}, {primary_expr} FROM project_folders"
        ).fetchall()
        for row in folder_rows:
            project_id = row["project_id"]
            project = projects.get(project_id) if isinstance(project_id, str) else None
            if project is None:
                continue
            folder_path = normalize_strict_abs_path(row["path"] if isinstance(row["path"], str) else None)
            if not folder_path:
                continue
            project["folders"].append(
                {
                    "path": folder_path,
                    "label": (row["label"] or "").strip() if isinstance(row["label"], str) else "",
                    "is_primary": bool(row["is_primary"]),
                }
            )
    for project in projects.values():
        project["folders"].sort(key=lambda item: (0 if item["is_primary"] else 1, item["path"]))
    return sorted(projects.values(), key=lambda item: (item["slug"], item["id"]))


def list_hermes_projects(
    hermes_home: str | os.PathLike[str] | None = None,
) -> list[dict[str, Any]]:
    """Return non-archived Hermes projects and their folders from a read-only snapshot."""
    if hermes_home is None:
        from hermes_constants import get_hermes_home

        home = Path(get_hermes_home())
    else:
        home = Path(hermes_home)
    db_path, profile = _projects_store(home)
    projects = read_sqlite_snapshot(
        db_path,
        lambda conn: _load_project_dicts(conn, profile=profile),
        prefix="hermes-t3-projects-ro-",
    )
    return projects or []


def find_hermes_project(
    selector: str,
    hermes_home: str | os.PathLike[str] | None = None,
) -> dict[str, Any] | None:
    """Find an active Hermes project by ``id`` or ``slug``."""
    if not isinstance(selector, str) or not selector.strip():
        return None
    needle = selector.strip()
    projects = list_hermes_projects(hermes_home)
    for project in projects:
        if project["id"] == needle:
            return project
    for project in projects:
        if project["slug"] == needle:
            return project
    folded = needle.casefold()
    for project in projects:
        if project["slug"].casefold() == folded:
            return project
    return None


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

    projects = _load_projects_from_home(home)
    if projects is None:
        return None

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


def is_local_t3_target(
    *,
    host_alias: str,
    local_host_alias: str,
    base_url: str | None,
    explicit_local: bool = False,
) -> bool:
    """True when the route targets the local T3 host or an explicit local sibling.

    An explicit non-local ``host_alias`` takes precedence over URL locality,
    so a remote peer reached through a loopback port forward never reads local
    ``projects.db`` or receives local tracked folders. Setting
    ``explicit_local=True`` (from ``t3_provider.hosts.<alias>.local: true``)
    opts a configured co-located T3 server into local project sync. Loopback
    URL detection is used only when no host alias distinguishes local vs remote.
    """
    if explicit_local is True:
        return True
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


_INVALID_PATH_TAGS = frozenset({"ProjectInvalidError"})
_PATH_ACCESS_KEYWORDS = (
    "no such file",
    "does not exist",
    "not a directory",
    "permission denied",
    "eacces",
    "enoent",
    "unreadable",
    "not accessible",
    "invalid path",
    "workspace root",
)


def _invalid_path_error(exc: Any) -> bool:
    """True when T3 rejected a project or tracked folder path."""
    if exc.error_tag in _INVALID_PATH_TAGS:
        return True
    combined = f"{exc.error_tag or ''} {exc} {exc.error_data.get('message', '')}".lower()
    return any(keyword in combined for keyword in _PATH_ACCESS_KEYWORDS)


def _skip_reason(exc: Any) -> str:
    tag = (exc.error_tag or "").strip()
    return tag or str(exc)[:200]


def _thread_not_found(exc: Any) -> bool:
    combined = f"{exc.error_tag or ''} {exc}".lower()
    compact = combined.replace("_", "").replace("-", "")
    return (
        "notfound" in compact
        or "not found" in combined
        or "does not exist" in combined
        or "projectionstorethreadnotfound" in compact
    )


def _normalize_model_selection(value: Any) -> dict[str, str] | None:
    if not isinstance(value, Mapping):
        return None
    instance_id = value.get("instanceId") or value.get("instance_id")
    model = value.get("model")
    if isinstance(instance_id, str) and instance_id.strip() and isinstance(model, str) and model.strip():
        return {"instanceId": instance_id.strip(), "model": model.strip()}
    return None


def candidate_project_roots(
    workspace_root: str,
    tracked_folders: Sequence[Mapping[str, str]] | None,
    match_paths: Sequence[str] | None,
) -> list[str]:
    """Ordered, deduplicated workspaceRoot candidates for optimistic creation."""
    candidates: list[str] = []
    seen: set[str] = set()

    def add(raw: Any) -> None:
        if not isinstance(raw, str) or not raw.strip():
            return
        expanded = os.path.expanduser(raw.strip())
        if not os.path.isabs(expanded):
            return
        norm = normalize_strict_abs_path(expanded) or expanded
        if norm not in seen:
            seen.add(norm)
            candidates.append(norm)

    add(workspace_root)
    for folder in tracked_folders or ():
        if isinstance(folder, Mapping):
            add(folder.get("path"))
    for path in match_paths or ():
        add(path)
    return candidates


