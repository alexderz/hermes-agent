"""Resolve GitHub blob links against local checkouts only (C3).

Never calls ``gh``, never fetches from GitHub and never executes external HTML.
A blob URL's owner/repo is matched against local git checkouts' remotes (strictly
anchored to host ``github.com``), the ref is resolved with the revision expression
injection guard, and the blob is read either from the matching working tree (when
``HEAD`` equals the resolved commit) or read-only from the object database through a
binary-safe git runner. Regular-file mode is verified via ``ls-tree`` before any
object read; symlinks and submodules are refused.
"""
from __future__ import annotations

import base64
import logging
import os
import re
import stat
import subprocess
import threading
import time
from pathlib import Path, PurePath, PurePosixPath
from typing import Any, Optional

from hermes_cli._subprocess_compat import (
    FILTER_DISCOVERY_FAILED,
    _git_argv0_unusable,
    harden_git_argv,
    workspace_git,
)
from hermes_cli import web_git as _web_git

OWNER_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9]|-(?=[A-Za-z0-9])){0,38}$")
REPO_RE = re.compile(r"^[A-Za-z0-9._-]{1,100}$")
REF_RE = re.compile(r"^[A-Za-z0-9._/-]{1,256}$")
_COMMIT_RE = re.compile(r"^[0-9a-f]{40,64}$")
_VCS_COMPONENTS = frozenset({".git", ".hg", ".svn"})
_IMAGE_EXTS = frozenset({".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".ico"})
_MAX_BLOB_BYTES = 8 * 1024 * 1024
_DISCOVERY_TTL_SECONDS = 30.0
_MAX_CACHE_ENTRIES = 128

_REMOTE_PATTERNS = (
    re.compile(r"^git@github\.com:([^/]+)/([^/]+?)(?:\.git)?$", re.IGNORECASE),
    re.compile(r"^ssh://(?:[^@/]+@)?github\.com(?::\d+)?/([^/]+)/([^/]+?)(?:\.git)?$", re.IGNORECASE),
    re.compile(r"^https?://github\.com/([^/]+)/([^/]+?)(?:\.git)?$", re.IGNORECASE),
)

_log = logging.getLogger(__name__)
_discovery_lock = threading.Lock()
_discovery_cache: dict[tuple, tuple[float, tuple[Path, ...]]] = {}


class LocalBlobError(Exception):
    """A client-visible refusal with an HTTP status."""

    def __init__(self, detail: str, status_code: int = 400) -> None:
        super().__init__(detail)
        self.detail = detail
        self.status_code = status_code


def validate_owner(owner: str) -> str:
    if not isinstance(owner, str) or not OWNER_RE.fullmatch(owner):
        raise LocalBlobError("Invalid owner", 400)
    return owner


def validate_repo(repo: str) -> str:
    if not isinstance(repo, str) or not REPO_RE.fullmatch(repo) or repo in {".", ".."}:
        raise LocalBlobError("Invalid repo", 400)
    return repo


def validate_blob_ref(ref: str) -> str:
    if not isinstance(ref, str) or not REF_RE.fullmatch(ref):
        raise LocalBlobError("Invalid ref", 400)
    if ref.startswith("-") or ref.startswith("/") or ref.endswith("/") or ref.endswith("."):
        raise LocalBlobError("Invalid ref", 400)
    if ".." in ref or "//" in ref:
        raise LocalBlobError("Invalid ref", 400)
    for part in ref.split("/"):
        if not part or part.startswith(".") or part.lower().endswith(".lock"):
            raise LocalBlobError("Invalid ref", 400)
    return ref


def validate_blob_path(path: str) -> str:
    if not isinstance(path, str) or not path:
        raise LocalBlobError("Invalid path", 400)
    if path.startswith("/") or path.startswith("-"):
        raise LocalBlobError("Invalid path", 400)
    if "\\" in path or "\x00" in path:
        raise LocalBlobError("Invalid path", 400)
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in path):
        raise LocalBlobError("Invalid path", 400)
    for part in path.split("/"):
        if part in {"", ".", ".."} or part.lower() in _VCS_COMPONENTS:
            raise LocalBlobError("Invalid path", 400)
    return path


def _git_bytes(cwd: str, args: list[str]) -> tuple[int, bytes, bytes]:
    """Binary-safe READ-ONLY git call (sibling of ``web_git._git``)."""
    guarded = workspace_git(cwd)
    if guarded is None:
        return 1, b"", FILTER_DISCOVERY_FAILED.encode("utf-8", errors="replace")
    git, env = guarded
    argv = [git, *harden_git_argv(args)]
    if _git_argv0_unusable(argv, env, cwd=cwd):
        return 1, b"", b"git invocation failed"
    try:
        proc = subprocess.run(
            argv, cwd=cwd, capture_output=True, timeout=_web_git._GIT_TIMEOUT,
            stdin=subprocess.DEVNULL, env=env, check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return 1, b"", str(exc).encode("utf-8", errors="replace")
    return proc.returncode, proc.stdout, proc.stderr


def match_github_remote(url: str, owner: str, repo: str) -> bool:
    """True only when *url* is strictly a github.com remote for *owner*/*repo*."""
    text = (url or "").strip()
    for pattern in _REMOTE_PATTERNS:
        match = pattern.fullmatch(text)
        if match:
            return match.group(1).lower() == owner.lower() and match.group(2).lower() == repo.lower()
    return False


def _clear_local_blob_cache() -> None:
    with _discovery_lock:
        _discovery_cache.clear()


def _git_root_of(directory: str | Path) -> Optional[Path]:
    try:
        path = Path(directory)
        if not path.is_dir():
            return None
    except OSError:
        return None
    code, out, _err = _web_git._git(str(path), ["rev-parse", "--show-toplevel"])
    if code != 0 or not out.strip():
        return None
    root_text = out.strip().splitlines()[0]
    try:
        root = Path(os.path.realpath(root_text))
    except (OSError, ValueError):
        return None
    return root if root.is_dir() else None


def _hosted_guard_allows(path: Path) -> bool:
    try:
        from fastapi import HTTPException
        from hermes_cli.web_server_files import _hosted_fs_read_guard
        _hosted_fs_read_guard(path)
    except HTTPException:
        return False
    except (ImportError, OSError, ValueError) as exc:
        _log.debug("Hosted files guard could not judge %s: %s", path, exc)
        return True
    return True


def _project_roots(home: Path) -> list[Path]:
    roots: list[Path] = []
    for base_name in ("projects", "src"):
        base = home / base_name
        try:
            if not base.is_dir() or not _hosted_guard_allows(base):
                continue
            children = sorted(base.iterdir())
        except OSError:
            continue
        for child in children:
            try:
                if not child.is_dir():
                    continue
            except OSError:
                continue
            if (child / ".git").exists():
                if _hosted_guard_allows(child):
                    roots.append(Path(os.path.realpath(child)))
                continue
            try:
                grandchildren = sorted(child.iterdir())
            except OSError:
                continue
            for grand in grandchildren:
                try:
                    if grand.is_dir() and (grand / ".git").exists() and _hosted_guard_allows(grand):
                        roots.append(Path(os.path.realpath(grand)))
                except OSError:
                    continue
    return roots


def _configured_terminal_cwd() -> str:
    try:
        from hermes_cli.config import load_config
        terminal = load_config().get("terminal") or {}
    except (ImportError, OSError, ValueError) as exc:
        _log.warning("Terminal cwd config could not be loaded for local blob discovery: %s", exc,
                     exc_info=True)
        return ""
    raw = str(terminal.get("cwd") or "").strip()
    if raw in {"", ".", "auto", "cwd"}:
        return ""
    return raw


def _discover_repo_roots(cwd: Optional[str], profile: Optional[str]) -> list[Path]:
    home = Path.home()
    terminal_cwd = _configured_terminal_cwd()
    cache_key = (str(profile or ""), str(cwd or ""), terminal_cwd, str(home))
    now = time.monotonic()
    with _discovery_lock:
        cached = _discovery_cache.get(cache_key)
        if cached is not None and now - cached[0] < _DISCOVERY_TTL_SECONDS:
            return list(cached[1])
    roots: list[Path] = []
    for candidate_dir in (cwd, terminal_cwd):
        if candidate_dir:
            root = _git_root_of(candidate_dir)
            if root is not None and _hosted_guard_allows(root) and root not in roots:
                roots.append(root)
    for root in _project_roots(home):
        if root not in roots:
            roots.append(root)
    with _discovery_lock:
        while len(_discovery_cache) >= _MAX_CACHE_ENTRIES:
            _discovery_cache.pop(next(iter(_discovery_cache)))
        _discovery_cache[cache_key] = (now, tuple(roots))
    return roots


def _normalize_cwd(cwd: Optional[str]) -> Optional[str]:
    if cwd is None or not str(cwd).strip():
        return None
    from fastapi import HTTPException
    from hermes_cli.web_server_files import _fs_path

    try:
        resolved = _fs_path(str(cwd))
    except HTTPException as exc:
        raise LocalBlobError("Invalid cwd", 400) from exc
    _guard_repo_root(resolved)
    if not resolved.is_dir():
        raise LocalBlobError("Invalid cwd", 400)
    return str(resolved)


def _remote_matches(root: Path, owner: str, repo: str) -> bool:
    code, out, _err = _web_git._git(str(root), ["remote", "-v"])
    if code != 0:
        return False
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 2 and match_github_remote(parts[1], owner, repo):
            return True
    return False


def _guard_repo_root(root: Path) -> None:
    try:
        from fastapi import HTTPException
        from hermes_cli.web_server_files import _hosted_fs_read_guard
        _hosted_fs_read_guard(root)
    except HTTPException as exc:
        raise LocalBlobError(str(exc.detail), 403) from exc


def _reject_sensitive_path(path: str) -> None:
    from hermes_cli.web_routers.files import _is_sensitive_path

    if any(part.lower() in _VCS_COMPONENTS for part in path.split("/")) or _is_sensitive_path(PurePosixPath(path)):
        raise LocalBlobError("Sensitive file is not allowed", 403)


def _guard_working_tree(repo_root: Path, path: str) -> Path:
    from fastapi import HTTPException
    from hermes_cli.preview_mounts import is_vcs_metadata_path
    from hermes_cli.web_routers.files import _is_local_sensitive_path, _is_sensitive_path, _link_chain
    from hermes_cli.web_server_files import _hosted_fs_read_guard, _path_is_under

    candidate = repo_root / PurePosixPath(path)
    hops = _link_chain(candidate)
    if hops is None:
        raise LocalBlobError("Path escapes repository", 403)
    if any(is_vcs_metadata_path(hop) for hop in hops):
        raise LocalBlobError("Version control metadata is not allowed", 403)
    if any(_is_sensitive_path(hop) for hop in hops):
        raise LocalBlobError("Sensitive file is not allowed", 403)
    real = Path(os.path.realpath(candidate))
    if not _path_is_under(repo_root, real):
        raise LocalBlobError("Path escapes repository", 403)
    if is_vcs_metadata_path(real):
        raise LocalBlobError("Version control metadata is not allowed", 403)
    if _is_local_sensitive_path(real):
        raise LocalBlobError("Sensitive file is not allowed", 403)
    try:
        _hosted_fs_read_guard(real)
    except HTTPException as exc:
        raise LocalBlobError(str(exc.detail), 403) from exc
    return real


def _try_resolve_ref(repo_root: Path, ref: str) -> Optional[str]:
    code, out, _err = _web_git._git(
        str(repo_root), ["rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}"],
    )
    if code != 0:
        return None
    commit = out.strip()
    return commit if _COMMIT_RE.fullmatch(commit) else None


def _resolve_blob_reference(repo_root: Path, blob_path: Optional[str], ref: Optional[str],
                            path: Optional[str]) -> tuple[Optional[str], Optional[str], Optional[str]]:
    if ref is not None or path is not None:
        if ref is None or path is None:
            raise LocalBlobError("ref and path must be provided together", 400)
        validate_blob_ref(ref)
        validate_blob_path(path)
        return _try_resolve_ref(repo_root, ref), ref, path
    if not blob_path:
        raise LocalBlobError("blob_path or ref+path is required", 400)
    if "\\" in blob_path or "\x00" in blob_path or any(ord(c) < 32 or ord(c) == 127 for c in blob_path):
        raise LocalBlobError("Invalid blob_path", 400)
    parts = blob_path.split("/")
    if len(parts) < 2:
        raise LocalBlobError("blob_path must include a ref and a path", 400)
    valid_candidate = False
    for count in range(min(8, len(parts) - 1), 0, -1):
        candidate_ref = "/".join(parts[:count])
        candidate_path = "/".join(parts[count:])
        try:
            validate_blob_ref(candidate_ref)
        except LocalBlobError:
            continue
        valid_candidate = True
        try:
            validate_blob_path(candidate_path)
            path_error = None
        except LocalBlobError as exc:
            path_error = exc
        commit = _try_resolve_ref(repo_root, candidate_ref)
        if commit is None:
            continue
        if path_error is not None:
            raise path_error
        return commit, candidate_ref, candidate_path
    if not valid_candidate:
        raise LocalBlobError("Invalid ref", 400)
    return None, None, None


def _preview_kind(path: str) -> str:
    suffix = PurePosixPath(path).suffix.lower()
    if suffix in {".html", ".htm"}:
        return "html"
    if suffix in {".md", ".markdown"}:
        return "markdown"
    if suffix == ".svg":
        return "svg"
    if suffix in _IMAGE_EXTS:
        return "image"
    if suffix == ".pdf":
        return "pdf"
    if suffix in {".js", ".mjs", ".css", ".json", ".ts", ".tsx", ".jsx", ".py", ".sh", ".yml", ".yaml"}:
        return "code"
    return "text"


def _mime_for_path(path: str) -> str:
    from hermes_cli.preview_mounts import preview_mime_type
    return preview_mime_type(path)


def _mime_is_text(mime_type: str) -> bool:
    """True when a blob with *mime_type* is textual and safe to decode as UTF-8 text."""
    return (mime_type.startswith("text/")
            or mime_type in {"application/json", "application/xml", "application/manifest+json",
                             "image/svg+xml"}
            or mime_type.endswith("+json") or mime_type.endswith("+xml"))


def _base_payload(owner: str, repo: str, ref: str, resolved_commit: str, path: str,
                  repo_root: Path, source_kind: str, local_path: Optional[str],
                  head_matches: bool) -> dict[str, Any]:
    return {
        "matched": True,
        "owner": owner,
        "repo": repo,
        "ref": ref,
        "resolved_commit": resolved_commit,
        "path": path,
        "repo_root": str(repo_root),
        "source_kind": source_kind,
        "local_path": local_path,
        "head_matches_ref": head_matches,
        "mime_type": _mime_for_path(path),
        "preview_kind": _preview_kind(path),
        "text": None,
        "data_url": None,
        "truncated_blob": False,
    }


def _head_commit(repo_root: Path) -> Optional[str]:
    code, out, _err = _web_git._git(str(repo_root), ["rev-parse", "HEAD"])
    if code != 0:
        return None
    value = out.strip()
    return value if _COMMIT_RE.fullmatch(value) else None


def _working_tree_file(real: Path) -> bool:
    try:
        info = os.stat(real)
    except OSError:
        return False
    return stat.S_ISREG(info.st_mode)


def _ls_tree_mode(repo_root: Path, commit: str, path: str) -> Optional[str]:
    code, out, _err = _web_git._git(str(repo_root), ["ls-tree", "-z", commit, "--", path])
    if code != 0:
        return None
    for record in out.split("\0"):
        if not record:
            continue
        header, sep, entry_path = record.partition("\t")
        if sep and entry_path == path:
            fields = header.split()
            return fields[0] if fields else None
    return None


def _blob_size(repo_root: Path, commit: str, path: str) -> Optional[int]:
    code, out, _err = _web_git._git(str(repo_root), ["cat-file", "-s", f"{commit}:{path}"])
    if code != 0:
        return None
    try:
        return int(out.strip())
    except ValueError:
        return None


def _resolve_git_object(repo_root: Path, owner: str, repo: str, ref: str, commit: str,
                        path: str, head_matches: bool) -> Optional[dict[str, Any]]:
    mode = _ls_tree_mode(repo_root, commit, path)
    if mode is None:
        return None
    if mode not in {"100644", "100755"}:
        raise LocalBlobError("Blob is not a regular file", 403)
    size = _blob_size(repo_root, commit, path)
    if size is None:
        return None
    payload = _base_payload(owner, repo, ref, commit, path, repo_root, "git_object", None, head_matches)
    if size > _MAX_BLOB_BYTES:
        payload["truncated_blob"] = True
        return payload
    code, data, _err = _git_bytes(str(repo_root), ["show", f"{commit}:{path}"])
    if code != 0:
        return None
    if PurePosixPath(path).suffix.lower() in _IMAGE_EXTS:
        encoded = base64.b64encode(data).decode("ascii")
        payload["data_url"] = f"data:{payload['mime_type']};base64,{encoded}"
    elif (_mime_is_text(str(payload["mime_type"]))
          or (payload["mime_type"] == "application/octet-stream"
              and b"\x00" not in data[:8192])):
        payload["text"] = data.decode("utf-8", errors="replace")
    return payload


def resolve_local_github_blob(
    owner: str, repo: str, blob_path: Optional[str] = None, ref: Optional[str] = None,
    path: Optional[str] = None, cwd: Optional[str] = None, profile: Optional[str] = None,
) -> dict[str, Any]:
    """Resolve a GitHub blob URL against a local checkout for the active profile scope."""
    validate_owner(owner)
    validate_repo(repo)
    normalized_cwd = _normalize_cwd(cwd)
    roots = _discover_repo_roots(normalized_cwd, profile)
    matched_root = next((root for root in roots if _remote_matches(root, owner, repo)), None)
    if matched_root is None:
        return {"matched": False, "reason": "repo_not_local"}
    _guard_repo_root(matched_root)
    commit, chosen_ref, chosen_path = _resolve_blob_reference(matched_root, blob_path, ref, path)
    if commit is None or chosen_ref is None or chosen_path is None:
        return {"matched": False, "reason": "ref_not_found"}
    _reject_sensitive_path(chosen_path)
    real = _guard_working_tree(matched_root, chosen_path)
    head_matches = _head_commit(matched_root) == commit
    if head_matches and _working_tree_file(real):
        return _base_payload(owner, repo, chosen_ref, commit, chosen_path, matched_root,
                             "working_tree", str(real), True)
    payload = _resolve_git_object(matched_root, owner, repo, chosen_ref, commit, chosen_path, head_matches)
    if payload is None:
        return {"matched": False, "reason": "path_not_found"}
    return payload
