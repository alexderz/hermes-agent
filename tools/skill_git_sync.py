"""Safe git persistence for repo-backed Tier 3 project skills.

Mutations under ``<repo>/.hermes/skills/`` are committed and pushed (per
``skills.project_git_sync``) with strict pre-flight safety checks: detached
HEAD, ongoing merge/rebase/cherry-pick/revert/bisect state, a dirty index,
oversized files, and secret-shaped content all refuse the sync instead of
sweeping unrelated work into an automated commit. Pushes are strictly
fast-forward (never ``--force`` / ``--force-with-lease``); a diverged remote is
merged with a real non-ff merge and aborted cleanly on conflict.
"""

from __future__ import annotations

import logging
import os
import re
import subprocess
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from pathlib import Path
from typing import Any, Iterable, Optional

logger = logging.getLogger(__name__)

MODE_COMMIT_AND_PUSH = "commit_and_push"
MODE_COMMIT_ONLY = "commit_only"
MODE_OFF = "off"
VALID_MODES = (MODE_COMMIT_AND_PUSH, MODE_COMMIT_ONLY, MODE_OFF)
DEFAULT_MODE = MODE_COMMIT_AND_PUSH

MAX_SYNC_FILE_BYTES = 5 * 1024 * 1024  # 5 MiB

_GIT_TIMEOUT = 30

_SECRET_PATTERNS = (
    re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b"),
    re.compile(r"\bsk-ant-[A-Za-z0-9_-]{16,}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{30,}\b"),
    re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"),
    re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{4,}\b"),
)


def git_sync_mode() -> str:
    """Configured ``skills.project_git_sync`` mode (validated, defaults to commit_and_push)."""
    try:
        from hermes_cli.config import cfg_get, load_config  # health: allow PLC0415 -- config stack is loaded only when syncing
        value = cfg_get(load_config(), "skills", "project_git_sync")
    except Exception:  # health: allow BLE001 -- unreadable config falls back to the safe default mode
        return DEFAULT_MODE
    if isinstance(value, str) and value.strip() in VALID_MODES:
        return value.strip()
    return DEFAULT_MODE


# Batch deferral: inner atomic-batch ops collect their tier-3 targets here; the batch
# runs git sync exactly once after every op succeeded (never mid-batch or on rollback).
_deferred_git_sync: ContextVar[Optional[list[dict[str, Any]]]] = ContextVar(
    "skill_git_sync_deferred", default=None)


@contextmanager
def defer_git_sync():
    """Collect git-sync jobs for the duration of an atomic batch."""
    jobs: list[dict[str, Any]] = []
    token = _deferred_git_sync.set(jobs)
    try:
        yield jobs
    finally:
        _deferred_git_sync.reset(token)


def _git_env() -> dict[str, str]:
    # health: allow PS-P05 -- git must inherit the invoking user's credential helpers (SSH_ASKPASS/credential env)
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def _git(cwd: Path, *args: str, timeout: int = _GIT_TIMEOUT) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        env=_git_env(),
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def _existing_probe_dir(path: Path) -> Optional[Path]:
    current = path
    for _ in range(64):
        try:
            if current.is_dir():
                return current
        except OSError:
            pass
        if current.parent == current:
            return None
        current = current.parent
    return None


def _repo_info(skill_dir: Path) -> Optional[tuple[Path, Path, Path]]:
    """``(toplevel, git_dir, common_dir)`` for the repo containing *skill_dir*, or None."""
    probe = _existing_probe_dir(skill_dir)
    if probe is None:
        return None
    try:
        top = _git(probe, "rev-parse", "--show-toplevel")
        if top.returncode != 0 or not top.stdout.strip():
            return None
        toplevel = Path(top.stdout.strip()).resolve()
        git_dir_proc = _git(toplevel, "rev-parse", "--git-dir")
        common_proc = _git(toplevel, "rev-parse", "--git-common-dir")
        if git_dir_proc.returncode != 0 or common_proc.returncode != 0:
            return None
        git_dir = Path(git_dir_proc.stdout.strip())
        if not git_dir.is_absolute():
            git_dir = (toplevel / git_dir).resolve()
        common_dir = Path(common_proc.stdout.strip())
        if not common_dir.is_absolute():
            common_dir = (toplevel / common_dir).resolve()
        return toplevel, git_dir, common_dir
    except (OSError, subprocess.SubprocessError):
        return None


def _strictly_under_project_skills(toplevel: Path, maybe_redirect: Path) -> Optional[Path]:
    """Resolved skill dir when it sits strictly inside ``<toplevel>/.hermes/skills/``."""
    try:
        root = (toplevel / ".hermes" / "skills").resolve()
        candidate = Path(os.path.realpath(maybe_redirect))
    except OSError:
        return None
    if candidate == root or not candidate.is_relative_to(root):
        return None
    return candidate


def _git_state_files(git_dir: Path) -> tuple[str, ...]:
    files = ("MERGE_HEAD", "REBASE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "BISECT_LOG")
    dirs = ("rebase-merge", "rebase-apply")
    return tuple(name for name in files if (git_dir / name).exists()) + tuple(
        name for name in dirs if (git_dir / name).exists())


def _changed_paths(toplevel: Path, rel_paths: list[str]) -> Optional[list[Path]]:
    """Existing changed/untracked files under *rel_paths* (non-deleted), or None on git error."""
    try:
        proc = _git(toplevel, "status", "--porcelain", "-z", "--untracked-files=all", "--", *rel_paths)
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    paths: list[Path] = []
    raw = proc.stdout.split("\0")
    i = 0
    while i < len(raw):
        entry = raw[i]
        i += 1
        if not entry or len(entry) < 4:
            continue
        status = entry[:2]
        path_text = entry[3:]
        if status[0] in ("R", "C") or status[1] in ("R", "C"):
            # rename/copy entries carry a second NUL-terminated origin path
            i += 1
        if "D" in status:
            continue
        candidate = toplevel / path_text
        if candidate.is_file():
            paths.append(candidate)
    return paths


def _looks_secret(path: Path) -> bool:
    try:
        size = path.stat().st_size
        if size > MAX_SYNC_FILE_BYTES:
            return False  # size check reports this separately
        data = path.read_bytes()
    except OSError:
        return False
    text = data.decode("utf-8", errors="ignore")
    return any(pattern.search(text) for pattern in _SECRET_PATTERNS)


def _preflight_files(toplevel: Path, rel_paths: list[str]) -> Optional[tuple[str, str]]:
    changed = _changed_paths(toplevel, rel_paths)
    if changed is None:
        return "git_status_failed", "could not inspect changed skill files"
    for path in changed:
        try:
            if path.stat().st_size > MAX_SYNC_FILE_BYTES:
                return "file_too_large", f"changed file exceeds 5 MiB: {path.name}"
        except OSError:
            continue
        if _looks_secret(path):
            return "secret_detected", f"changed file looks like it contains a secret: {path.name}"
    return None


def _refuse(reason: str, message: str, **extra: Any) -> dict[str, Any]:
    return {"synced": False, "committed": False, "pushed": False,
            "reason": reason, "message": message, **extra}


def _resolve_remote_and_branch(toplevel: Path) -> Optional[tuple[str, str]]:
    upstream = _git(toplevel, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}")
    if upstream.returncode == 0 and upstream.stdout.strip():
        remote, sep, branch = upstream.stdout.strip().partition("/")
        if sep and remote and branch:
            return remote, branch
    branch_proc = _git(toplevel, "symbolic-ref", "--short", "HEAD")
    if branch_proc.returncode != 0 or not branch_proc.stdout.strip():
        return None
    branch = branch_proc.stdout.strip()
    origin = _git(toplevel, "remote", "get-url", "origin")
    if origin.returncode == 0 and origin.stdout.strip():
        return "origin", branch
    return None


def _is_ancestor(toplevel: Path, ancestor_ref: str) -> Optional[bool]:
    proc = _git(toplevel, "merge-base", "--is-ancestor", ancestor_ref, "HEAD")
    if proc.returncode == 0:
        return True
    if proc.returncode == 1:
        return False
    return None


def _remote_branch_exists(toplevel: Path, remote: str, branch: str) -> Optional[bool]:
    """Return True if ``refs/heads/<branch>`` exists on *remote*, False if absent, None on error."""
    proc = _git(toplevel, "ls-remote", "--heads", remote, f"refs/heads/{branch}")
    if proc.returncode != 0:
        return None
    return bool(proc.stdout.strip())


def _merge_remote_branch(toplevel: Path, remote: str, branch: str, tracking_ref: str) -> str:
    """Merge ``tracking_ref`` into HEAD if needed -> 'ok' | 'merge_conflict' | 'merge_failed'."""
    ancestor = _is_ancestor(toplevel, tracking_ref)
    if ancestor is None:
        return "merge_failed"
    if ancestor:
        return "ok"
    proc = _git(toplevel, "merge", "--quiet", "--no-edit", "--no-ff",
                "-m", f"chore(skills): merge {remote}/{branch}", tracking_ref)
    if proc.returncode == 0:
        return "ok"
    with suppress(Exception):
        _git(toplevel, "merge", "--abort")
    return "merge_conflict"


def _push_no_force(toplevel: Path, remote: str, branch: str) -> bool:
    proc = _git(toplevel, "push", "--quiet", remote, f"HEAD:refs/heads/{branch}")
    return proc.returncode == 0


def _commit_message(action: str, skill_names: Iterable[str]) -> str:
    names = sorted({str(n).strip() for n in skill_names if str(n or "").strip()})
    label = ", ".join(names[:8])
    if len(names) > 8:
        label += f" (+{len(names) - 8} more)"
    action_text = str(action or "change").strip() or "change"
    return f"chore(skills): {action_text} {label}".strip()[:200]


def _rel_skill_paths(toplevel: Path, skill_dirs: list[Path]) -> list[str]:
    rel_paths: list[str] = []
    for skill_dir in skill_dirs:
        resolved = _strictly_under_project_skills(toplevel, skill_dir)
        if resolved is None:
            continue
        try:
            rel = resolved.relative_to(toplevel).as_posix()
        except ValueError:
            continue
        if rel not in rel_paths:
            rel_paths.append(rel)
    return rel_paths


def _unstage(toplevel: Path) -> None:
    with suppress(Exception):
        _git(toplevel, "reset", "-q")


def _repo_preflight(toplevel: Path, git_dir: Path, rel_paths: list[str]) -> Optional[dict[str, Any]]:
    head = _git(toplevel, "symbolic-ref", "--short", "HEAD")
    if head.returncode != 0 or not head.stdout.strip():
        return _refuse("detached_head", "refusing git sync on a detached HEAD")
    state = _git_state_files(git_dir)
    if state:
        return _refuse("ongoing_git_state", f"ongoing git state: {', '.join(state)}")
    staged = _git(toplevel, "diff", "--cached", "--name-only")
    if staged.returncode != 0:
        return _refuse("git_failed", "could not inspect the git index")
    if staged.stdout.strip():
        return _refuse("dirty_index", "refusing git sync with staged changes already in the index")
    preflight_error = _preflight_files(toplevel, rel_paths)
    if preflight_error is not None:
        reason, message = preflight_error
        return _refuse(reason, message)
    return None


def _active_rel_paths(toplevel: Path, rel_paths: list[str]) -> list[str]:
    """Keep only *rel_paths* that exist on disk or have tracked files in git."""
    active: list[str] = []
    for rel in rel_paths:
        if (toplevel / rel).exists():
            active.append(rel)
            continue
        tracked = _git(toplevel, "ls-files", "--", rel)
        if tracked.returncode == 0 and tracked.stdout.strip():
            active.append(rel)
    return active


def _stage_and_commit(
    toplevel: Path, rel_paths: list[str], *, action: str, skill_names: list[str],
) -> tuple[Optional[dict[str, Any]], str]:
    active_paths = _active_rel_paths(toplevel, rel_paths)
    if not active_paths:
        return {"synced": True, "committed": False, "pushed": False, "reason": "no_changes"}, ""
    add = _git(toplevel, "add", "-A", "--", *active_paths)
    if add.returncode != 0:
        return _refuse("git_add_failed", (add.stderr or "git add failed").strip()), ""
    staged_after = _git(toplevel, "diff", "--cached", "--name-only", "-z")
    if staged_after.returncode != 0:
        _unstage(toplevel)
        return _refuse("git_failed", "could not verify staged paths"), ""
    staged_paths = [p for p in staged_after.stdout.split("\0") if p]
    prefix_check = tuple(rel.rstrip("/") for rel in active_paths)
    outside = [
        p for p in staged_paths
        if not any(p == rel or p.startswith(rel + "/") for rel in prefix_check)
    ]
    if outside:
        _unstage(toplevel)
        return _refuse("unexpected_staged_paths",
                       f"staged paths escaped the skill paths: {', '.join(outside[:3])}"), ""
    quiet = _git(toplevel, "diff", "--cached", "--quiet")
    if quiet.returncode == 0:
        return {"synced": True, "committed": False, "pushed": False, "reason": "no_changes"}, ""
    message = _commit_message(action, skill_names)
    commit = _git(toplevel, "commit", "-q", "-m", message, "--", *active_paths)
    if commit.returncode != 0:
        _unstage(toplevel)
        return _refuse("commit_failed", (commit.stderr or "git commit failed").strip()), ""
    sha_proc = _git(toplevel, "rev-parse", "--short", "HEAD")
    return None, sha_proc.stdout.strip() if sha_proc.returncode == 0 else ""


def _push_after_commit(toplevel: Path, short_sha: str, mode: str) -> dict[str, Any]:
    if mode == MODE_COMMIT_ONLY:
        return {"synced": True, "committed": True, "commit": short_sha,
                "pushed": False, "reason": "commit_only"}
    remote_branch = _resolve_remote_and_branch(toplevel)
    if remote_branch is None:
        return {"synced": True, "committed": True, "commit": short_sha,
                "pushed": False, "reason": "no_remote"}
    remote, branch = remote_branch
    last_reason = "push_failed"
    for attempt in range(2):
        exists = _remote_branch_exists(toplevel, remote, branch)
        if exists is None:
            last_reason = "fetch_failed"
            break
        if not exists:
            if _push_no_force(toplevel, remote, branch):
                return {"synced": True, "committed": True, "commit": short_sha,
                        "pushed": True, "reason": "pushed"}
            last_reason = "push_rejected"
            if attempt == 0:
                continue
            break
        fetched = _git(toplevel, "fetch", "--quiet", remote, f"refs/heads/{branch}")
        if fetched.returncode != 0:
            last_reason = "fetch_failed"
            break
        merge_state = _merge_remote_branch(toplevel, remote, branch, "FETCH_HEAD")
        if merge_state == "merge_conflict":
            return {"synced": False, "committed": True, "commit": short_sha,
                    "pushed": False, "reason": "merge_conflict"}
        if merge_state != "ok":
            last_reason = "merge_failed"
            break
        if _push_no_force(toplevel, remote, branch):
            return {"synced": True, "committed": True, "commit": short_sha,
                    "pushed": True, "reason": "pushed"}
        last_reason = "push_rejected"
        if attempt == 0:
            continue
    return {"synced": False, "committed": True, "commit": short_sha,
            "pushed": False, "reason": last_reason}


def _sync_repo(
    toplevel: Path, git_dir: Path, common_dir: Path, skill_dirs: list[Path], *,
    action: str, skill_names: list[str], mode: str,
) -> Optional[dict[str, Any]]:
    from tools.skill_usage import skill_file_lock  # health: allow PLC0415 -- avoid import cycle with tool modules

    rel_paths = _rel_skill_paths(toplevel, skill_dirs)
    if not rel_paths:
        return None
    with skill_file_lock(common_dir / "hermes-skill-sync.lock"):
        refusal = _repo_preflight(toplevel, git_dir, rel_paths)
        if refusal is not None:
            return refusal
        refusal, short_sha = _stage_and_commit(
            toplevel, rel_paths, action=action, skill_names=skill_names)
        if refusal is not None:
            return refusal
        return _push_after_commit(toplevel, short_sha, mode)


def sync_project_skill_paths(
    skill_dirs: Iterable[Any], *, action: str, skill_names: Iterable[str],
    active_project: Optional[Any] = None,
) -> Optional[dict[str, Any]]:
    """Commit (and in commit_and_push mode, sync-push) Tier 3 skill mutations.

    Returns ``None`` when sync is off, the paths are not inside a git repo, or
    none resolve strictly under ``<toplevel>/.hermes/skills/``. Never raises.
    """
    try:
        mode = git_sync_mode()
        if mode == MODE_OFF:
            return None
        dirs = [Path(d) for d in skill_dirs if d is not None]
        if not dirs:
            return None
        names = [str(n) for n in skill_names if n]
        groups: dict[Path, tuple[Path, Path, list[Path]]] = {}
        for skill_dir in dirs:
            info = _repo_info(skill_dir)
            if info is None:
                continue
            toplevel, git_dir, common_dir = info
            if _strictly_under_project_skills(toplevel, skill_dir) is None:
                continue
            if toplevel not in groups:
                groups[toplevel] = (git_dir, common_dir, [])
            groups[toplevel][2].append(skill_dir)
        if not groups:
            return None
        results = []
        for toplevel, (git_dir, common_dir, repo_dirs) in groups.items():
            result = _sync_repo(toplevel, git_dir, common_dir, repo_dirs,
                                action=action, skill_names=names, mode=mode)
            if result is not None:
                results.append(result)
        if not results:
            return None
        if len(results) == 1:
            return results[0]
        return {
            "synced": all(r.get("synced") for r in results),
            "committed": any(r.get("committed") for r in results),
            "pushed": any(r.get("pushed") for r in results),
            "reason": ",".join(sorted({str(r.get("reason") or "") for r in results})),
            "repos": results,
        }
    except Exception as exc:
        logger.warning("skill git sync failed: %s", exc, exc_info=True)
        return {"synced": False, "committed": False, "pushed": False,
                "reason": "error", "message": str(exc)}


def schedule_git_sync(
    skill_dir: Any, *, action: str, skill_name: str,
    active_project: Optional[Any] = None,
) -> Optional[dict[str, Any]]:
    """Run git sync now, or append to the active batch's deferred job list."""
    if git_sync_mode() == MODE_OFF:
        return None
    pending = _deferred_git_sync.get()
    if pending is not None:
        pending.append({"skill_dir": Path(skill_dir), "action": action, "skill_name": skill_name})
        return None
    return sync_project_skill_paths(
        [skill_dir], action=action, skill_names=[skill_name], active_project=active_project)


def run_deferred_git_sync(jobs: Optional[list[dict[str, Any]]]) -> Optional[dict[str, Any]]:
    """Execute the collected batch jobs once after the whole batch succeeded."""
    if not jobs:
        return None
    dirs = [job["skill_dir"] for job in jobs]
    names = [job["skill_name"] for job in jobs]
    actions = [str(job.get("action") or "") for job in jobs]
    action = actions[0] if len(set(actions)) == 1 else "batch"
    return sync_project_skill_paths(dirs, action=action, skill_names=names)
