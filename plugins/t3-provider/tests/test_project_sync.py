"""Read-only Hermes project lookup and local-target checks."""

from __future__ import annotations

import os
import sqlite3
import sys
from pathlib import Path
from typing import Any

import pytest

_PLUGIN_DIR = str(Path(__file__).resolve().parents[1])
if _PLUGIN_DIR not in sys.path:
    sys.path.insert(0, _PLUGIN_DIR)

from project_sync import (
    MAX_TRACKED_FOLDERS,
    find_hermes_project,
    is_local_t3_target,
    list_hermes_projects,
    resolve_hermes_project_context,
)
import project_sync


def _write_db(
    home: Path,
    projects: list[dict],
    *,
    profiles_by_project: dict[str, list[str]] | None = None,
) -> Path:
    home.mkdir(parents=True, exist_ok=True)
    db_path = home / "projects.db"
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE projects (
            id TEXT PRIMARY KEY,
            slug TEXT NOT NULL,
            name TEXT NOT NULL,
            primary_path TEXT,
            archived INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE project_folders (
            project_id TEXT NOT NULL,
            path TEXT NOT NULL,
            label TEXT,
            is_primary INTEGER NOT NULL DEFAULT 0
        );
        """
    )
    if profiles_by_project is not None:
        conn.execute(
            """
            CREATE TABLE project_agents (
                project_id TEXT NOT NULL,
                profile TEXT NOT NULL,
                added_at INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (project_id, profile)
            )
            """
        )
    for project in projects:
        conn.execute(
            "INSERT INTO projects (id, slug, name, primary_path, archived) VALUES (?, ?, ?, ?, ?)",
            (
                project["id"],
                project["slug"],
                project["name"],
                project.get("primary_path"),
                project.get("archived", 0),
            ),
        )
        for folder in project.get("folders", []):
            conn.execute(
                "INSERT INTO project_folders (project_id, path, label, is_primary) VALUES (?, ?, ?, ?)",
                (
                    project["id"],
                    folder["path"],
                    folder.get("label"),
                    1 if folder.get("is_primary") else 0,
                ),
            )
        for profile in (profiles_by_project or {}).get(project["id"], []):
            conn.execute(
                "INSERT INTO project_agents (project_id, profile) VALUES (?, ?)",
                (project["id"], profile),
            )
    conn.commit()
    conn.close()
    return db_path


def _project(
    project_id: str,
    slug: str,
    name: str,
    folders: list[dict],
    *,
    primary_path: str | None = None,
    archived: int = 0,
) -> dict:
    return {
        "id": project_id,
        "slug": slug,
        "name": name,
        "primary_path": primary_path,
        "archived": archived,
        "folders": folders,
    }


def test_longest_prefix_and_path_boundary(tmp_path: Path) -> None:
    work = tmp_path / "work"
    app = work / "app"
    app2 = work / "app2"
    nested = work / "alpha" / "app"
    (app / "src").mkdir(parents=True)
    (app2 / "src").mkdir(parents=True)
    (nested / "src").mkdir(parents=True)
    home = tmp_path / "home"
    _write_db(
        home,
        [
            _project("p-app", "app", "App", [{"path": str(app), "is_primary": 1}], primary_path=str(app)),
            _project("p-app2", "app2", "App Two", [{"path": str(app2), "is_primary": 1}], primary_path=str(app2)),
            _project(
                "p-outer",
                "outer",
                "Outer",
                [{"path": str(work / "alpha"), "is_primary": 1}],
                primary_path=str(work / "alpha"),
            ),
            _project(
                "p-inner",
                "inner",
                "Inner",
                [{"path": str(nested), "is_primary": 1}],
                primary_path=str(nested),
            ),
        ],
    )

    app_ctx = resolve_hermes_project_context(str(app / "src"), hermes_home=home)
    assert app_ctx is not None and app_ctx.slug == "app"
    app2_ctx = resolve_hermes_project_context(str(app2 / "src"), hermes_home=home)
    assert app2_ctx is not None and app2_ctx.slug == "app2"
    # ``/work/app`` must not own ``/work/app2``.
    assert resolve_hermes_project_context(str(app2), hermes_home=home).slug == "app2"  # type: ignore[union-attr]
    inner = resolve_hermes_project_context(str(nested / "src"), hermes_home=home)
    assert inner is not None and inner.slug == "inner"
    assert inner.workspace_root == os.path.normpath(str(nested))


def test_tie_break_primary_then_smallest_slug(tmp_path: Path) -> None:
    shared = str(tmp_path / "shared")
    home = tmp_path / "home"
    _write_db(
        home,
        [
            _project("p-apple", "apple", "Apple", [{"path": shared, "is_primary": 0}]),
            _project("p-app", "app", "App", [{"path": shared, "is_primary": 0}]),
        ],
    )
    ctx = resolve_hermes_project_context(str(Path(shared) / "src"), hermes_home=home)
    assert ctx is not None and ctx.slug == "app"

    home_primary = tmp_path / "home-primary"
    _write_db(
        home_primary,
        [
            _project("p-alpha", "alpha", "Alpha", [{"path": shared, "is_primary": 0}]),
            _project("p-zeta", "zeta", "Zeta", [{"path": shared, "is_primary": 1}]),
        ],
    )
    primary = resolve_hermes_project_context(str(Path(shared) / "src"), hermes_home=home_primary)
    assert primary is not None and primary.slug == "zeta"

    short = str(tmp_path / "tree")
    long = str(tmp_path / "tree" / "leaf")
    home_len = tmp_path / "home-len"
    _write_db(
        home_len,
        [
            _project("p-short", "a", "Short", [{"path": short, "is_primary": 1}]),
            _project("p-long", "z", "Long", [{"path": long, "is_primary": 0}]),
        ],
    )
    longest = resolve_hermes_project_context(str(Path(long) / "src"), hermes_home=home_len)
    assert longest is not None and longest.slug == "z"


def test_symlink_and_realpath_forms_match(tmp_path: Path) -> None:
    real = tmp_path / "real" / "alpha"
    (real / "child").mkdir(parents=True)
    link = tmp_path / "link-alpha"
    link.symlink_to(real, target_is_directory=True)

    home_link = tmp_path / "home-link"
    _write_db(
        home_link,
        [
            _project(
                "p1",
                "alpha",
                "Alpha",
                [{"path": str(link), "label": "Alpha", "is_primary": 1}],
                primary_path=str(link),
            )
        ],
    )
    via_real = resolve_hermes_project_context(str(real / "child"), hermes_home=home_link)
    assert via_real is not None and via_real.slug == "alpha"
    assert via_real.workspace_root == os.path.normpath(str(link))

    home_real = tmp_path / "home-real"
    _write_db(
        home_real,
        [
            _project(
                "p1",
                "alpha",
                "Alpha",
                [{"path": str(real), "is_primary": 1}],
                primary_path=str(real),
            )
        ],
    )
    via_link = resolve_hermes_project_context(str(link / "child"), hermes_home=home_real)
    assert via_link is not None and via_link.slug == "alpha"


def test_archived_projects_are_skipped(tmp_path: Path) -> None:
    work = tmp_path / "work"
    outer = work / "outer"
    inner = outer / "inner"
    (inner / "src").mkdir(parents=True)
    home = tmp_path / "home"
    _write_db(
        home,
        [
            _project(
                "p-arch",
                "archived-inner",
                "Archived",
                [{"path": str(inner), "is_primary": 1}],
                primary_path=str(inner),
                archived=1,
            ),
            _project(
                "p-live",
                "live-outer",
                "Live",
                [{"path": str(outer), "is_primary": 1}],
                primary_path=str(outer),
            ),
        ],
    )
    ctx = resolve_hermes_project_context(str(inner / "src"), hermes_home=home)
    assert ctx is not None and ctx.slug == "live-outer"

    only_archived = tmp_path / "only-archived"
    _write_db(
        only_archived,
        [
            _project(
                "p-arch",
                "gone",
                "Gone",
                [{"path": str(outer), "is_primary": 1}],
                archived=1,
            )
        ],
    )
    assert resolve_hermes_project_context(str(inner / "src"), hermes_home=only_archived) is None


def test_null_archived_column_stays_active(tmp_path: Path) -> None:
    folder = tmp_path / "alpha"
    folder.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    conn = sqlite3.connect(home / "projects.db")
    conn.executescript(
        """
        CREATE TABLE projects (
            id TEXT PRIMARY KEY,
            slug TEXT NOT NULL,
            name TEXT NOT NULL,
            primary_path TEXT,
            archived INTEGER
        );
        CREATE TABLE project_folders (
            project_id TEXT NOT NULL,
            path TEXT NOT NULL,
            label TEXT,
            is_primary INTEGER NOT NULL DEFAULT 0
        );
        """
    )
    conn.execute(
        "INSERT INTO projects (id, slug, name, primary_path, archived) VALUES (?, ?, ?, ?, NULL)",
        ("p1", "nullarch", "Null Arch", str(folder)),
    )
    conn.execute(
        "INSERT INTO project_folders (project_id, path, label, is_primary) VALUES (?, ?, ?, 1)",
        ("p1", str(folder), "Alpha"),
    )
    conn.commit()
    conn.close()
    ctx = resolve_hermes_project_context(str(folder), hermes_home=home)
    assert ctx is not None and ctx.slug == "nullarch"


def test_missing_corrupt_and_schemaless_db_return_none(tmp_path: Path) -> None:
    missing = tmp_path / "missing-home"
    assert resolve_hermes_project_context(str(tmp_path), hermes_home=missing) is None
    assert not (missing / "projects.db").exists()

    corrupt = tmp_path / "corrupt"
    corrupt.mkdir()
    (corrupt / "projects.db").write_bytes(b"this is not a sqlite database")
    assert resolve_hermes_project_context(str(tmp_path), hermes_home=corrupt) is None

    empty = tmp_path / "empty-schema"
    empty.mkdir()
    conn = sqlite3.connect(empty / "projects.db")
    conn.execute("CREATE TABLE unrelated (id TEXT)")
    conn.commit()
    conn.close()
    assert resolve_hermes_project_context(str(tmp_path), hermes_home=empty) is None

    assert resolve_hermes_project_context("", hermes_home=missing) is None
    assert resolve_hermes_project_context("   ", hermes_home=missing) is None


def test_readonly_uri_does_not_migrate_or_write(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    folder = tmp_path / "alpha"
    folder.mkdir()
    home = tmp_path / "home"
    db_path = _write_db(
        home,
        [_project("p1", "alpha", "Alpha", [{"path": str(folder), "is_primary": 1}], primary_path=str(folder))],
    )
    before = db_path.read_bytes()
    seen: dict[str, object] = {}
    real_connect = sqlite3.connect

    def spy(target, *args, **kwargs):
        seen["target"] = target
        seen["uri"] = kwargs.get("uri")
        return real_connect(target, *args, **kwargs)

    monkeypatch.setattr(project_sync.sqlite3, "connect", spy)
    ctx = resolve_hermes_project_context(str(folder), hermes_home=home)
    assert ctx is not None and ctx.project_id == "p1"
    target = Path(str(seen["target"])).resolve()
    assert target != db_path.resolve()
    assert home.resolve() not in target.parents
    assert db_path.read_bytes() == before
    assert sorted(p.name for p in home.iterdir()) == ["projects.db"]


def test_primary_path_fallback_order(tmp_path: Path) -> None:
    primary = tmp_path / "primary"
    other = tmp_path / "other"
    cwd_dir = tmp_path / "cwd-dir"
    primary.mkdir()
    other.mkdir()
    cwd_dir.mkdir()
    home = tmp_path / "home"
    _write_db(
        home,
        [
            _project(
                "p1",
                "alpha",
                "Alpha",
                [
                    {"path": str(other), "label": "Other", "is_primary": 0},
                    {"path": str(cwd_dir), "label": "Cwd", "is_primary": 0},
                ],
                primary_path=str(primary),
            )
        ],
    )
    chosen = resolve_hermes_project_context(str(cwd_dir), hermes_home=home)
    assert chosen is not None
    assert chosen.workspace_root == os.path.normpath(str(primary))

    home_folder = tmp_path / "home-folder"
    _write_db(
        home_folder,
        [
            _project(
                "p1",
                "alpha",
                "Alpha",
                [
                    {"path": str(other), "is_primary": 0},
                    {"path": str(primary), "label": "Primary", "is_primary": 1},
                ],
                primary_path=str(tmp_path / "missing-primary"),
            )
        ],
    )
    fallback = resolve_hermes_project_context(str(other), hermes_home=home_folder)
    assert fallback is not None
    assert fallback.workspace_root == os.path.normpath(str(primary))

    home_cwd = tmp_path / "home-cwd"
    _write_db(
        home_cwd,
        [
            _project(
                "p1",
                "alpha",
                "Alpha",
                [
                    {"path": str(other), "is_primary": 0},
                    {"path": str(cwd_dir), "is_primary": 0},
                ],
                primary_path=str(tmp_path / "missing-primary"),
            )
        ],
    )
    prefer_cwd = resolve_hermes_project_context(str(cwd_dir), hermes_home=home_cwd)
    assert prefer_cwd is not None
    assert prefer_cwd.workspace_root == os.path.normpath(str(cwd_dir))

    home_none = tmp_path / "home-none"
    missing_root = tmp_path / "also-missing"
    missing_cwd = missing_root / "nested"
    _write_db(
        home_none,
        [
            _project(
                "p1",
                "alpha",
                "Alpha",
                [{"path": str(missing_root), "is_primary": 1}],
                primary_path=str(tmp_path / "missing-primary"),
            )
        ],
    )
    nowhere = resolve_hermes_project_context(str(missing_cwd), hermes_home=home_none)
    assert nowhere is not None
    assert nowhere.workspace_root == os.path.normpath(str(missing_cwd))
    assert nowhere.tracked_folders == ()
    assert os.path.normpath(str(tmp_path / "also-missing")) in nowhere.match_paths


def test_tracked_folder_filters_ancestor_equal_duplicate_and_cap(tmp_path: Path) -> None:
    root = tmp_path / "proj" / "app"
    root.mkdir(parents=True)
    parent = tmp_path / "proj"
    # Sort after "proj" and "sibling" so labeled folders stay inside the 128 cap.
    extras_root = tmp_path / "zzz"
    extras: list[Path] = []
    for index in range(130):
        path = extras_root / f"e{index:03d}"
        path.mkdir(parents=True)
        extras.append(path)
    sibling = tmp_path / "sibling"
    sibling.mkdir()
    sibling_link = tmp_path / "sibling-link"
    sibling_link.symlink_to(sibling, target_is_directory=True)
    not_dir = tmp_path / "notes.txt"
    not_dir.write_text("x", encoding="utf-8")
    nested = root / "src"
    nested.mkdir()

    home = tmp_path / "home"
    folders = [
        {"path": str(parent), "label": "Parent"},
        {"path": str(root), "label": "Root", "is_primary": 1},
        {"path": str(sibling), "label": "  Sibling  "},
        {"path": str(sibling_link), "label": "Link"},
        {"path": str(not_dir), "label": "File"},
        {"path": "relative/folder", "label": "Relative"},
        {"path": str(nested), "label": "   "},
    ]
    folders.extend({"path": str(path), "label": ""} for path in extras)
    _write_db(
        home,
        [
            _project(
                "p1",
                "alpha",
                "Alpha",
                folders,
                primary_path=str(root),
            )
        ],
    )
    ctx = resolve_hermes_project_context(str(nested), hermes_home=home)
    assert ctx is not None
    assert ctx.workspace_root == os.path.normpath(str(root))
    assert ctx.name == "Alpha"
    paths = [entry["path"] for entry in ctx.tracked_folders]
    assert os.path.normpath(str(root)) not in paths
    assert os.path.normpath(str(parent)) not in paths
    assert "relative/folder" not in paths
    assert str(not_dir) not in paths
    assert len(ctx.tracked_folders) == MAX_TRACKED_FOLDERS
    realpaths = {os.path.realpath(path) for path in paths}
    assert len(realpaths) == len(paths)
    assert os.path.realpath(str(sibling)) in realpaths
    assert all(entry["name"].strip() for entry in ctx.tracked_folders)
    sibling_entry = next(entry for entry in ctx.tracked_folders if os.path.realpath(entry["path"]) == os.path.realpath(str(sibling)))
    assert sibling_entry["name"] == "Sibling"
    nested_entry = next(entry for entry in ctx.tracked_folders if entry["path"] == os.path.normpath(str(nested)))
    assert nested_entry["name"] == nested.name

    match_paths = ctx.match_paths
    assert match_paths[0] == ctx.workspace_root
    assert os.path.normpath(str(nested)) in match_paths
    assert os.path.normpath(str(sibling)) in match_paths
    assert os.path.normpath(str(parent)) in match_paths
    assert list(match_paths) == list(dict.fromkeys(match_paths))


@pytest.mark.parametrize(
    ("host_alias", "local_alias", "base_url", "explicit_local", "expected"),
    [
        ("primary", "primary", "https://peer.example.test", False, True),
        ("primary", "primary", "http://127.0.0.1:3775", False, True),
        ("primary", "primary", None, False, True),
        ("", "primary", "http://127.0.0.1:3773", False, True),
        ("", "primary", "http://localhost:3773", False, True),
        ("", "primary", "http://[::1]:3773", False, True),
        ("", "primary", "http://127.0.0.2:9", False, True),
        ("local-sibling", "primary", "http://127.0.0.1:3775", True, True),
        ("local-sibling", "primary", "https://local-proxy.example.test", True, True),
        ("peer-a", "primary", "http://127.0.0.1:3773", False, False),
        ("peer-a", "primary", "http://localhost:4773", False, False),
        ("peer-a", "primary", "http://[::1]:4773", False, False),
        ("peer-a", "primary", "https://peer.example.test", False, False),
        ("peer-a", "primary", "http://192.0.2.20:3773", False, False),
        ("peer-a", "primary", "http://worker.tailnet.ts.net:3773", False, False),
        ("peer-a", "primary", None, False, False),
        ("peer-a", "primary", "", False, False),
    ],
)
def test_is_local_t3_target(
    host_alias: str,
    local_alias: str,
    base_url: str | None,
    explicit_local: bool,
    expected: bool,
) -> None:
    assert (
        is_local_t3_target(
            host_alias=host_alias,
            local_host_alias=local_alias,
            base_url=base_url,
            explicit_local=explicit_local,
        )
        is expected
    )


def test_wal_mode_zero_sidecar_writes_and_live_wal_reads(tmp_path: Path) -> None:
    alpha = tmp_path / "alpha"
    beta = tmp_path / "beta"
    gamma = tmp_path / "gamma"
    alpha.mkdir()
    beta.mkdir()
    gamma.mkdir()

    home = tmp_path / "home-wal"
    db_path = _write_db(
        home,
        [
            _project(
                "p1",
                "alpha",
                "Alpha",
                [{"path": str(alpha), "is_primary": 1}, {"path": str(beta), "label": "Beta"}],
                primary_path=str(alpha),
            )
        ],
    )
    # Switch to WAL mode and close cleanly so no -wal/-shm sidecars exist.
    conn = sqlite3.connect(db_path)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.close()
    assert sorted(p.name for p in home.iterdir()) == ["projects.db"]

    ctx = resolve_hermes_project_context(str(beta), hermes_home=home)
    assert ctx is not None
    assert ctx.slug == "alpha"
    assert sorted(p.name for p in home.iterdir()) == ["projects.db"]

    # Now keep a live writer open with an uncheckpointed WAL commit.
    writer = sqlite3.connect(db_path)
    try:
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute(
            "INSERT INTO project_folders (project_id, path, label, is_primary) VALUES (?, ?, ?, ?)",
            ("p1", str(gamma), "Gamma", 0),
        )
        writer.commit()
        assert (home / "projects.db-wal").exists()
        live_ctx = resolve_hermes_project_context(str(gamma), hermes_home=home)
        assert live_ctx is not None
        assert live_ctx.slug == "alpha"
        assert any(entry["path"] == os.path.normpath(str(gamma)) for entry in live_ctx.tracked_folders)
    finally:
        writer.close()


def test_relative_db_paths_never_resolve_against_process_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    proc_cwd = tmp_path / "proc-cwd"
    decoy = proc_cwd / "unrelated"
    decoy.mkdir(parents=True)
    real_dir = tmp_path / "real-proj"
    real_dir.mkdir()

    home = tmp_path / "home-rel"
    _write_db(
        home,
        [
            _project(
                "p1",
                "real",
                "Real",
                [
                    {"path": str(real_dir), "is_primary": 1},
                    {"path": "unrelated", "label": "Decoy"},
                ],
                primary_path="unrelated",
            )
        ],
    )
    monkeypatch.chdir(proc_cwd)
    ctx = resolve_hermes_project_context(str(real_dir), hermes_home=home)
    assert ctx is not None
    assert ctx.workspace_root == os.path.normpath(str(real_dir))
    assert os.path.normpath(str(decoy)) not in ctx.match_paths
    assert all(entry["path"] != os.path.normpath(str(decoy)) for entry in ctx.tracked_folders)
    assert resolve_hermes_project_context(str(decoy), hermes_home=home) is None


def test_hot_rollback_journal_rolls_back_uncommitted_data_without_writes(tmp_path: Path) -> None:
    import subprocess
    import sys

    alpha = tmp_path / "alpha"
    decoy = tmp_path / "decoy"
    alpha.mkdir()
    decoy.mkdir()
    home = tmp_path / "home-hot"
    db_path = _write_db(
        home,
        [
            _project(
                "p1",
                "alpha",
                "Committed Alpha",
                [{"path": str(alpha), "is_primary": 1}],
                primary_path=str(alpha),
            )
        ],
    )
    child = (
        "import os, sqlite3, sys; "
        "c = sqlite3.connect(sys.argv[1]); "
        "c.execute('PRAGMA cache_size=1'); "
        "c.execute('BEGIN IMMEDIATE'); "
        "c.execute('UPDATE projects SET name=?, primary_path=?', ('UNCOMMITTED', sys.argv[2])); "
        "c.executemany('INSERT INTO project_folders VALUES (?,?,?,?)', "
        "[('p1', '/unused/' + str(i), 'x' * 3000, 0) for i in range(100)]); "
        "os._exit(0)"
    )
    subprocess.run([sys.executable, "-c", child, str(db_path), str(decoy)], check=True)
    journal_path = home / "projects.db-journal"
    assert journal_path.is_file()
    before_files = sorted(p.name for p in home.iterdir())
    before_db = db_path.read_bytes()
    before_journal = journal_path.read_bytes()

    ctx = resolve_hermes_project_context(str(alpha), hermes_home=home)
    assert ctx is not None
    assert ctx.name == "Committed Alpha"
    assert ctx.workspace_root == os.path.normpath(str(alpha))
    assert sorted(p.name for p in home.iterdir()) == before_files
    assert db_path.read_bytes() == before_db
    assert journal_path.read_bytes() == before_journal


def test_wal_only_crash_state_reads_committed_without_creating_shm(tmp_path: Path) -> None:
    import subprocess
    import sys

    alpha = tmp_path / "alpha"
    alpha.mkdir()
    home = tmp_path / "home-wal-only"
    db_path = _write_db(
        home,
        [
            _project(
                "p1",
                "alpha",
                "Initial",
                [{"path": str(alpha), "is_primary": 1}],
                primary_path=str(alpha),
            )
        ],
    )
    child = (
        "import os, sqlite3, sys; "
        "c = sqlite3.connect(sys.argv[1]); "
        "c.execute('PRAGMA locking_mode=EXCLUSIVE'); "
        "c.execute('PRAGMA journal_mode=WAL'); "
        "c.execute('PRAGMA wal_autocheckpoint=0'); "
        "c.execute('UPDATE projects SET name=?', ('WAL Committed',)); "
        "c.commit(); "
        "os._exit(0)"
    )
    subprocess.run([sys.executable, "-c", child, str(db_path)], check=True)
    assert sorted(p.name for p in home.iterdir()) == ["projects.db", "projects.db-wal"]
    before_db = db_path.read_bytes()
    before_wal = (home / "projects.db-wal").read_bytes()

    ctx = resolve_hermes_project_context(str(alpha), hermes_home=home)
    assert ctx is not None
    assert ctx.name == "WAL Committed"
    assert sorted(p.name for p in home.iterdir()) == ["projects.db", "projects.db-wal"]
    assert db_path.read_bytes() == before_db
    assert (home / "projects.db-wal").read_bytes() == before_wal


def test_concurrent_writer_during_snapshot_retries_or_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import shutil
    import project_sync as ps

    alpha = tmp_path / "alpha"
    alpha.mkdir()
    home = tmp_path / "home-race"
    db_path = _write_db(
        home,
        [
            _project(
                "p1",
                "alpha",
                "Before Race",
                [{"path": str(alpha), "is_primary": 1}],
                primary_path=str(alpha),
            )
        ],
    )
    init = sqlite3.connect(db_path)
    init.execute("PRAGMA journal_mode=WAL")
    init.close()

    real_copy = shutil.copyfile
    writer = sqlite3.connect(db_path)
    try:
        writer.execute("PRAGMA wal_autocheckpoint=0")
        calls = {"n": 0}

        def commit_on_first_copy(src: Any, dst: Any, *args: Any, **kwargs: Any) -> Any:
            res = real_copy(src, dst, *args, **kwargs)
            calls["n"] += 1
            if calls["n"] == 1:
                writer.execute("UPDATE projects SET name=?", ("After Race",))
                writer.commit()
            return res

        monkeypatch.setattr(ps.shutil, "copyfile", commit_on_first_copy)
        ctx = resolve_hermes_project_context(str(alpha), hermes_home=home)
        assert ctx is not None
        assert ctx.name == "After Race"
        assert calls["n"] >= 2

        # Continuous concurrent mutation across all retry attempts fails closed to None.
        counter = {"i": 0}

        def always_mutate(src: Any, dst: Any, *args: Any, **kwargs: Any) -> Any:
            res = real_copy(src, dst, *args, **kwargs)
            counter["i"] += 1
            writer.execute("UPDATE projects SET name=?", (f"Churn-{counter['i']}",))
            writer.commit()
            return res

        monkeypatch.setattr(ps.shutil, "copyfile", always_mutate)
        assert resolve_hermes_project_context(str(alpha), hermes_home=home) is None
    finally:
        writer.close()


def test_shared_db_default_profile_sees_default_and_legacy_only(tmp_path: Path) -> None:
    root = tmp_path / "hermes"
    default_dir = tmp_path / "default-proj"
    legacy_dir = tmp_path / "legacy-proj"
    other_dir = tmp_path / "other-proj"
    for path in (default_dir, legacy_dir, other_dir):
        path.mkdir()

    _write_db(
        root,
        [
            _project(
                "p-default",
                "default-proj",
                "Default Project",
                [{"path": str(default_dir), "is_primary": 1}],
                primary_path=str(default_dir),
            ),
            _project(
                "p-legacy",
                "legacy-proj",
                "Legacy Project",
                [{"path": str(legacy_dir), "is_primary": 1}],
                primary_path=str(legacy_dir),
            ),
            _project(
                "p-other",
                "other-proj",
                "Other Project",
                [{"path": str(other_dir), "is_primary": 1}],
                primary_path=str(other_dir),
            ),
        ],
        profiles_by_project={"p-default": ["default"], "p-other": ["other"]},
    )

    listed_ids = {project["id"] for project in list_hermes_projects(root)}
    assert listed_ids == {"p-default", "p-legacy"}
    assert find_hermes_project("p-default", root) is not None
    assert find_hermes_project("p-legacy", root) is not None
    assert find_hermes_project("p-other", root) is None

    assert resolve_hermes_project_context(str(default_dir), hermes_home=root).slug == "default-proj"  # type: ignore[union-attr]
    assert resolve_hermes_project_context(str(legacy_dir), hermes_home=root).slug == "legacy-proj"  # type: ignore[union-attr]
    assert resolve_hermes_project_context(str(other_dir), hermes_home=root) is None


def test_named_profile_reads_shared_db_and_sees_only_its_projects(tmp_path: Path) -> None:
    root = tmp_path / "hermes"
    profile_home = root / "profiles" / "other"
    profile_home.mkdir(parents=True)
    default_dir = tmp_path / "default-proj"
    legacy_dir = tmp_path / "legacy-proj"
    other_dir = tmp_path / "other-proj"
    for path in (default_dir, legacy_dir, other_dir):
        path.mkdir()

    _write_db(
        root,
        [
            _project(
                "p-default",
                "default-proj",
                "Default Project",
                [{"path": str(default_dir), "is_primary": 1}],
                primary_path=str(default_dir),
            ),
            _project(
                "p-legacy",
                "legacy-proj",
                "Legacy Project",
                [{"path": str(legacy_dir), "is_primary": 1}],
                primary_path=str(legacy_dir),
            ),
            _project(
                "p-other",
                "other-proj",
                "Other Project",
                [{"path": str(other_dir), "is_primary": 1}],
                primary_path=str(other_dir),
            ),
        ],
        profiles_by_project={"p-default": ["default"], "p-other": ["other"]},
    )
    assert not (profile_home / "projects.db").exists()

    listed = list_hermes_projects(profile_home)
    assert [project["id"] for project in listed] == ["p-other"]
    assert find_hermes_project("p-other", profile_home)["slug"] == "other-proj"  # type: ignore[index]
    assert find_hermes_project("p-default", profile_home) is None
    assert find_hermes_project("p-legacy", profile_home) is None

    ctx = resolve_hermes_project_context(str(other_dir), hermes_home=profile_home)
    assert ctx is not None and ctx.project_id == "p-other"
    assert resolve_hermes_project_context(str(default_dir), hermes_home=profile_home) is None
    assert resolve_hermes_project_context(str(legacy_dir), hermes_home=profile_home) is None


def test_project_attached_to_both_profiles_is_visible_to_both(tmp_path: Path) -> None:
    root = tmp_path / "hermes"
    profile_home = root / "profiles" / "other"
    profile_home.mkdir(parents=True)
    shared_dir = tmp_path / "shared-proj"
    shared_dir.mkdir()

    _write_db(
        root,
        [
            _project(
                "p-shared",
                "shared-proj",
                "Shared Project",
                [{"path": str(shared_dir), "is_primary": 1}],
                primary_path=str(shared_dir),
            )
        ],
        profiles_by_project={"p-shared": ["default", "other"]},
    )

    for home in (root, profile_home):
        assert [project["id"] for project in list_hermes_projects(home)] == ["p-shared"]
        assert find_hermes_project("p-shared", home) is not None
        ctx = resolve_hermes_project_context(str(shared_dir), hermes_home=home)
        assert ctx is not None and ctx.project_id == "p-shared"


def test_legacy_projects_db_without_project_agents_is_unchanged(tmp_path: Path) -> None:
    root = tmp_path / "legacy-home"
    alpha_dir = tmp_path / "alpha"
    beta_dir = tmp_path / "beta"
    alpha_dir.mkdir()
    beta_dir.mkdir()

    _write_db(
        root,
        [
            _project(
                "p-alpha",
                "alpha",
                "Alpha",
                [{"path": str(alpha_dir), "is_primary": 1}],
                primary_path=str(alpha_dir),
            ),
            _project(
                "p-beta",
                "beta",
                "Beta",
                [{"path": str(beta_dir), "is_primary": 1}],
                primary_path=str(beta_dir),
            ),
        ],
    )

    assert {project["id"] for project in list_hermes_projects(root)} == {"p-alpha", "p-beta"}
    assert find_hermes_project("beta", root)["id"] == "p-beta"  # type: ignore[index]
    assert resolve_hermes_project_context(str(alpha_dir), hermes_home=root).slug == "alpha"  # type: ignore[union-attr]


def test_named_profile_falls_back_to_local_db_when_shared_missing(tmp_path: Path) -> None:
    root = tmp_path / "hermes"
    profile_home = root / "profiles" / "other"
    local_dir = tmp_path / "local-proj"
    local_dir.mkdir()
    _write_db(
        profile_home,
        [
            _project(
                "p-local",
                "local-proj",
                "Local Project",
                [{"path": str(local_dir), "is_primary": 1}],
                primary_path=str(local_dir),
            )
        ],
    )
    assert not (root / "projects.db").exists()

    assert [project["id"] for project in list_hermes_projects(profile_home)] == ["p-local"]
    ctx = resolve_hermes_project_context(str(local_dir), hermes_home=profile_home)
    assert ctx is not None and ctx.project_id == "p-local"
