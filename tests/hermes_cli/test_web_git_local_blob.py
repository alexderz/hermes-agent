"""Unit and route tests for the local GitHub blob resolver (C3)."""
from __future__ import annotations

import base64
import os
import subprocess
from pathlib import Path

import pytest
from starlette.requests import Request
from starlette.testclient import TestClient

from hermes_cli import web_git_local_blob as wg, web_server
from hermes_cli.dashboard_auth.middleware import _OTHER_PAGE_REFUSED_READS, _cookie_write_refusal

OWNER = "octocat"
REPO = "widgets"
SLASHED = "alex/v0.23.1-canary-1110"
PNG_BYTES = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"


def _run_git(repo: Path, *args: str) -> subprocess.CompletedProcess:
    env = os.environ.copy()
    env.update({
        "GIT_AUTHOR_NAME": "Test", "GIT_AUTHOR_EMAIL": "test@example.test",
        "GIT_COMMITTER_NAME": "Test", "GIT_COMMITTER_EMAIL": "test@example.test",
        "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
    })
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True,
                          env=env, check=True)


def _init_repo(root: Path, remote: str = f"https://github.com/{OWNER}/{REPO}.git") -> Path:
    root.mkdir(parents=True)
    _run_git(root, "init", "-q", "-b", "main")
    _run_git(root, "remote", "add", "origin", remote)
    (root / "old.txt").write_text("old text\n")
    (root / "old.png").write_bytes(PNG_BYTES)
    (root / "doc.pdf").write_bytes(b"%PDF-1.4\nold\n")
    (root / "app.py").write_text("print('hello')\n")
    (root / "script.sh").write_text("#!/bin/sh\necho script\n")
    (root / "blob.bin").write_bytes(b"\x00\x01\x02binary\xff\x00")
    (root / "link.txt").symlink_to("old.txt")
    _run_git(root, "add", "-A")
    _run_git(root, "commit", "-q", "-m", "base")
    # A tag whose name is also the first slash component of the branch exercises
    # longest-prefix resolution: tag ``alex`` resolves, but the full branch must win.
    _run_git(root, "tag", "alex")
    _run_git(root, "checkout", "-q", "-b", SLASHED)
    (root / "demos").mkdir()
    (root / "demos" / "canvas.html").write_text("<canvas width='900' height='500'></canvas>")
    (root / "run.sh").write_text("#!/bin/sh\necho hi\n")
    (root / "run.sh").chmod(0o755)
    _run_git(root, "add", "-A")
    _run_git(root, "commit", "-q", "-m", "branch work")
    return root


def _base_commit(repo: Path) -> str:
    return _run_git(repo, "rev-parse", "main").stdout.strip()


def _branch_commit(repo: Path) -> str:
    return _run_git(repo, "rev-parse", SLASHED).stdout.strip()


@pytest.fixture
def repo(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    hermes = tmp_path / "hermes"
    hermes.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("HERMES_HOME", str(hermes))
    root = home / "projects" / REPO
    _init_repo(root)
    # A submodule entry (mode 160000) in a follow-up commit on the branch.
    _run_git(root, "update-index", "--add", "--cacheinfo", f"160000,{_base_commit(root)},submod")
    _run_git(root, "commit", "-q", "-m", "submodule entry")
    wg._clear_local_blob_cache()
    yield root
    wg._clear_local_blob_cache()


# ── pure validation helpers ─────────────────────────────────────────────────


@pytest.mark.parametrize("url,expected", [
    ("git@github.com:octocat/widgets.git", True),
    ("git@github.com:octocat/widgets", True),
    ("ssh://git@github.com/octocat/widgets.git", True),
    ("ssh://git@github.com:22/octocat/widgets", True),
    ("https://github.com/octocat/widgets.git", True),
    ("http://github.com/Octocat/Widgets", True),
    ("https://evil-github.com/octocat/widgets.git", False),
    ("https://github.com.evil.test/octocat/widgets.git", False),
    ("https://gitlab.com/octocat/widgets.git", False),
    ("https://github.com/other/widgets.git", False),
    ("git@github.com:octocat/other.git", False),
])
def test_match_github_remote_is_strict(url, expected):
    assert wg.match_github_remote(url, OWNER, REPO) is expected


@pytest.mark.parametrize("owner", ["", "-bad", "bad-", "a" * 40, "bad/name", "bad name"])
def test_validate_owner_rejects_bad_values(owner):
    with pytest.raises(wg.LocalBlobError) as exc:
        wg.validate_owner(owner)
    assert exc.value.status_code == 400


@pytest.mark.parametrize("repo", [".", "..", "", "a/b", "bad name", "a" * 101])
def test_validate_repo_rejects_bad_values(repo):
    with pytest.raises(wg.LocalBlobError) as exc:
        wg.validate_repo(repo)
    assert exc.value.status_code == 400


@pytest.mark.parametrize("ref", [
    "", "-main", "--upload-pack=x", "/main", "main/", "main.", "main..other", "a//b",
    "main/foo.lock", ".hidden", "feature/.hidden", "main~1", "HEAD:path", "a b",
])
def test_validate_blob_ref_rejects_unsafe_refs(ref):
    with pytest.raises(wg.LocalBlobError) as exc:
        wg.validate_blob_ref(ref)
    assert exc.value.status_code == 400


@pytest.mark.parametrize("path", [
    "", "/abs.txt", "-flag.txt", "a\\b.txt", "a\x00b.txt", "a\x07b.txt",
    "a/../b.txt", "./a.txt", "a//b.txt", ".git/config", "a/.HG/hgrc",
    "a/.svn/wc.db", "a/.git",
])
def test_validate_blob_path_rejects_unsafe_paths(path):
    with pytest.raises(wg.LocalBlobError) as exc:
        wg.validate_blob_path(path)
    assert exc.value.status_code == 400


def test_validate_blob_path_accepts_normal_paths():
    for path in ("demos/canvas.html", "a/b-c_d.txt", ".gitignore", "dir/file.lock.txt"):
        assert wg.validate_blob_path(path) == path


# ── resolution ──────────────────────────────────────────────────────────────


def test_resolve_working_tree_with_slashed_branch_longest_prefix(repo):
    result = wg.resolve_local_github_blob(
        owner=OWNER, repo=REPO, blob_path=f"{SLASHED}/demos/canvas.html", cwd=str(repo),
    )
    assert result["matched"] is True
    assert result["ref"] == SLASHED
    assert result["resolved_commit"] == _branch_commit(repo)
    assert result["path"] == "demos/canvas.html"
    assert result["source_kind"] == "working_tree"
    assert result["head_matches_ref"] is True
    assert result["local_path"] == str((repo / "demos" / "canvas.html").resolve())
    assert result["mime_type"] == "text/html" and result["preview_kind"] == "html"
    assert result["text"] is None and result["data_url"] is None and result["truncated_blob"] is False


def test_resolve_explicit_ref_git_object_text_image_and_executable(repo):
    base = _base_commit(repo)
    text = wg.resolve_local_github_blob(owner=OWNER, repo=REPO, ref=base, path="old.txt", cwd=str(repo))
    assert text["matched"] is True and text["source_kind"] == "git_object"
    assert text["head_matches_ref"] is False and text["text"] == "old text\n"
    assert text["data_url"] is None and text["local_path"] is None
    image = wg.resolve_local_github_blob(owner=OWNER, repo=REPO, ref=base, path="old.png", cwd=str(repo))
    assert image["matched"] is True and image["text"] is None
    assert image["preview_kind"] == "image" and image["mime_type"] == "image/png"
    prefix, encoded = image["data_url"].split(",", 1)
    assert prefix == "data:image/png;base64"
    assert base64.b64decode(encoded) == PNG_BYTES
    script = wg.resolve_local_github_blob(
        owner=OWNER, repo=REPO, ref=_branch_commit(repo), path="run.sh", cwd=str(repo),
    )
    assert script["source_kind"] == "working_tree" and script["preview_kind"] == "code"


def test_resolve_git_object_octet_stream_text_and_binary(repo):
    base = _base_commit(repo)
    for name, expected in (("app.py", "print('hello')\n"),
                           ("script.sh", "#!/bin/sh\necho script\n")):
        result = wg.resolve_local_github_blob(
            owner=OWNER, repo=REPO, ref=base, path=name, cwd=str(repo),
        )
        assert result["matched"] is True and result["source_kind"] == "git_object"
        assert result["head_matches_ref"] is False
        assert result["mime_type"] == "application/octet-stream"
        assert result["text"] == expected
    for name in ("doc.pdf", "blob.bin"):
        result = wg.resolve_local_github_blob(
            owner=OWNER, repo=REPO, ref=base, path=name, cwd=str(repo),
        )
        assert result["matched"] is True and result["source_kind"] == "git_object"
        assert result["text"] is None


def test_resolve_git_object_binary_mime_returns_no_text(repo):
    pdf = wg.resolve_local_github_blob(
        owner=OWNER, repo=REPO, ref=_base_commit(repo), path="doc.pdf", cwd=str(repo),
    )
    assert pdf["matched"] is True and pdf["source_kind"] == "git_object"
    assert pdf["mime_type"] == "application/pdf" and pdf["preview_kind"] == "pdf"
    assert pdf["text"] is None and pdf["data_url"] is None


def test_resolve_blob_over_size_limit_flags_truncated(repo, monkeypatch):
    monkeypatch.setattr(wg, "_MAX_BLOB_BYTES", 4)
    result = wg.resolve_local_github_blob(
        owner=OWNER, repo=REPO, ref=_base_commit(repo), path="old.txt", cwd=str(repo),
    )
    assert result["matched"] is True and result["source_kind"] == "git_object"
    assert result["truncated_blob"] is True and result["text"] is None and result["data_url"] is None


def test_resolve_refuses_symlink_and_submodule_modes(repo):
    base = _base_commit(repo)
    with pytest.raises(wg.LocalBlobError) as symlink:
        wg.resolve_local_github_blob(owner=OWNER, repo=REPO, ref=base, path="link.txt", cwd=str(repo))
    assert symlink.value.status_code == 403
    branch = _branch_commit(repo)
    with pytest.raises(wg.LocalBlobError) as submodule:
        wg.resolve_local_github_blob(owner=OWNER, repo=REPO, ref=branch, path="submod", cwd=str(repo))
    assert submodule.value.status_code == 403


def test_resolve_rejects_working_tree_symlink_escape_and_sensitive_paths(repo, tmp_path):
    outside = tmp_path / "outside_secret.txt"
    outside.write_text("OUTSIDE_SECRET")
    (repo / "escape.txt").symlink_to(outside)
    with pytest.raises(wg.LocalBlobError) as escaped:
        wg.resolve_local_github_blob(
            owner=OWNER, repo=REPO, blob_path=f"{SLASHED}/escape.txt", cwd=str(repo),
        )
    assert escaped.value.status_code == 403
    with pytest.raises(wg.LocalBlobError) as sensitive:
        wg.resolve_local_github_blob(
            owner=OWNER, repo=REPO, blob_path=f"{SLASHED}/.env", cwd=str(repo),
        )
    assert sensitive.value.status_code == 403
    with pytest.raises(wg.LocalBlobError) as dotgit:
        wg.resolve_local_github_blob(
            owner=OWNER, repo=REPO, blob_path=f"{SLASHED}/.git/config", cwd=str(repo),
        )
    assert dotgit.value.status_code == 400


def test_resolve_rejects_ref_expression_injection_and_bad_blob_paths(repo):
    for ref in ("--upload-pack=evil", "HEAD~1", "main..x", "main/foo.lock", "-x"):
        with pytest.raises(wg.LocalBlobError) as exc:
            wg.resolve_local_github_blob(owner=OWNER, repo=REPO, ref=ref, path="old.txt", cwd=str(repo))
        assert exc.value.status_code == 400
    with pytest.raises(wg.LocalBlobError) as exc:
        wg.resolve_local_github_blob(owner=OWNER, repo=REPO, blob_path="--flag/old.txt", cwd=str(repo))
    assert exc.value.status_code == 400
    with pytest.raises(wg.LocalBlobError) as exc:
        wg.resolve_local_github_blob(owner=OWNER, repo=REPO, ref=_base_commit(repo),
                                     path="../escape.txt", cwd=str(repo))
    assert exc.value.status_code == 400


def test_resolve_unknown_ref_and_missing_path(repo):
    assert wg.resolve_local_github_blob(
        owner=OWNER, repo=REPO, ref="no-such-branch", path="old.txt", cwd=str(repo),
    ) == {"matched": False, "reason": "ref_not_found"}
    assert wg.resolve_local_github_blob(
        owner=OWNER, repo=REPO, ref=_base_commit(repo), path="missing.txt", cwd=str(repo),
    ) == {"matched": False, "reason": "path_not_found"}


def test_resolve_non_local_repo_and_spoofed_remote(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    evil = _init_repo(tmp_path / "home" / "projects" / "spoof",
                      remote="https://evil-github.com/octocat/widgets.git")
    wg._clear_local_blob_cache()
    assert wg.resolve_local_github_blob(
        owner=OWNER, repo=REPO, ref="main", path="old.txt", cwd=str(evil),
    ) == {"matched": False, "reason": "repo_not_local"}


def test_locked_root_outside_cwd_is_refused_without_spawning_git(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    locked = tmp_path / "locked"
    locked.mkdir()
    outside = _init_repo(tmp_path / "outside" / "widgets")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes"))
    monkeypatch.setenv("HERMES_DASHBOARD_FILES_ROOT", str(locked))
    wg._clear_local_blob_cache()
    spawned: list[str] = []

    def recording_run(argv, *args, **kwargs):
        spawned.append(str(argv[0]))
        raise AssertionError("git must not be spawned for an outside cwd")

    monkeypatch.setattr(wg.subprocess, "run", recording_run)
    try:
        with pytest.raises(wg.LocalBlobError) as exc:
            wg.resolve_local_github_blob(
                owner=OWNER, repo=REPO, ref="main", path="old.txt", cwd=str(outside),
            )
        assert exc.value.status_code == 403
        assert "managed read boundary" in exc.value.detail
        assert spawned == []
    finally:
        wg._clear_local_blob_cache()


def test_locked_root_outside_cwd_route_returns_403(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    locked = tmp_path / "locked"
    locked.mkdir()
    outside = _init_repo(tmp_path / "outside" / "widgets")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes"))
    monkeypatch.setenv("HERMES_DASHBOARD_FILES_ROOT", str(locked))
    wg._clear_local_blob_cache()
    saved = {name: getattr(web_server.app.state, name, None)
             for name in ("auth_required", "bound_host", "ui_surface", "preview_origin_config")}
    web_server.app.state.auth_required = False
    web_server.app.state.bound_host = None
    web_server.app.state.ui_surface = "webapp"
    spawned: list[str] = []
    real_run = subprocess.run

    def recording_run(argv, *args, **kwargs):
        spawned.append(str(argv[0]))
        return real_run(argv, *args, **kwargs)

    monkeypatch.setattr(wg.subprocess, "run", recording_run)
    client = TestClient(web_server.app, base_url="https://hermes.example.test")
    client.headers[web_server._SESSION_HEADER_NAME] = web_server._SESSION_TOKEN
    try:
        response = client.get("/api/git/local-blob", params={
            "owner": OWNER, "repo": REPO, "ref": "main", "path": "old.txt", "cwd": str(outside),
        })
        assert response.status_code == 403, response.text
        assert spawned == []
    finally:
        client.close()
        wg._clear_local_blob_cache()
        for name, value in saved.items():
            setattr(web_server.app.state, name, value)


def test_locked_root_skips_enclosing_git_root_above_it(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    enclosing = _init_repo(tmp_path / "enclosing")
    locked = enclosing / "locked"
    locked.mkdir()
    nested = locked / "nested"
    nested.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes"))
    monkeypatch.setenv("HERMES_DASHBOARD_FILES_ROOT", str(locked))
    wg._clear_local_blob_cache()
    try:
        roots = wg._discover_repo_roots(str(nested), None)
        assert enclosing.resolve() not in roots
        assert roots == []
        assert wg.resolve_local_github_blob(
            owner=OWNER, repo=REPO, ref="main", path="old.txt", cwd=str(nested),
        ) == {"matched": False, "reason": "repo_not_local"}
    finally:
        wg._clear_local_blob_cache()


def test_locked_root_repo_inside_still_resolves(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    locked = tmp_path / "locked"
    locked.mkdir()
    repo = _init_repo(locked / "widgets")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes"))
    monkeypatch.setenv("HERMES_DASHBOARD_FILES_ROOT", str(locked))
    wg._clear_local_blob_cache()
    try:
        result = wg.resolve_local_github_blob(
            owner=OWNER, repo=REPO, blob_path=f"{SLASHED}/demos/canvas.html", cwd=str(repo),
        )
        assert result["matched"] is True and result["source_kind"] == "working_tree"
    finally:
        wg._clear_local_blob_cache()


def test_resolve_never_invokes_gh(repo, monkeypatch):
    seen: list[str] = []
    real_run = subprocess.run

    def recording_run(argv, *args, **kwargs):
        seen.append(str(argv[0]))
        return real_run(argv, *args, **kwargs)

    monkeypatch.setattr(wg.subprocess, "run", recording_run)
    result = wg.resolve_local_github_blob(
        owner=OWNER, repo=REPO, ref=_base_commit(repo), path="old.png", cwd=str(repo),
    )
    assert result["matched"] is True
    assert all(Path(argv0).name != "gh" for argv0 in seen)


# ── route & middleware ──────────────────────────────────────────────────────


def test_local_blob_route_and_validation(repo, monkeypatch):
    saved = {name: getattr(web_server.app.state, name, None)
             for name in ("auth_required", "bound_host", "ui_surface", "preview_origin_config")}
    web_server.app.state.auth_required = False
    web_server.app.state.bound_host = None
    web_server.app.state.ui_surface = "webapp"
    client = TestClient(web_server.app, base_url="https://hermes.example.test")
    client.headers[web_server._SESSION_HEADER_NAME] = web_server._SESSION_TOKEN
    try:
        response = client.get("/api/git/local-blob", params={
            "owner": OWNER, "repo": REPO, "blob_path": f"{SLASHED}/demos/canvas.html", "cwd": str(repo),
        })
        assert response.status_code == 200, response.text
        data = response.json()
        assert data["matched"] is True and data["source_kind"] == "working_tree"
        bad = client.get("/api/git/local-blob", params={"owner": "-bad", "repo": REPO, "ref": "main",
                                                       "path": "old.txt", "cwd": str(repo)})
        assert bad.status_code == 400
    finally:
        client.close()
        for name, value in saved.items():
            setattr(web_server.app.state, name, value)


def test_local_blob_is_refused_for_other_page_cookie_reads():
    assert "/api/git/local-blob" in _OTHER_PAGE_REFUSED_READS
    scope = {
        "type": "http", "method": "GET", "path": "/api/git/local-blob", "raw_path": b"/api/git/local-blob",
        "query_string": b"", "scheme": "https", "http_version": "1.1",
        "headers": [(b"host", b"hermes.example.test"), (b"sec-fetch-site", b"same-site")],
        "client": ("127.0.0.1", 50000), "server": ("127.0.0.1", 9120),
    }
    request = Request(scope)
    response = _cookie_write_refusal(request, own_origin=False, other_page=True, has_cookies=True)
    assert response is not None and response.status_code == 403
