"""Remote (SSH) ``$HOME``-aware guard helpers for the file tools.

Resolves a path on the remote backend (``readlink -f`` on the existing target or its
deepest existing ancestor, plus ``lstat`` symlink flag and parent ``(dev, ino)``
fingerprint) and fails closed when the backend cannot be reached or the probe output
cannot be parsed. The remote user's detected ``$HOME`` (plus ``/root``) is threaded
into :mod:`agent.file_safety` as an extra guard home.
"""
from __future__ import annotations

import base64
import contextlib
import posixpath
import shlex
from dataclasses import dataclass

from agent.file_safety import (
    get_write_denied_error, is_blocked_device_path, is_pseudo_filesystem_write_path, remote_guard_homes)
from terminal_backends.workspace_paths import (
    _live_or_started_env, _resolve_path_for_task, _terminal_env_type_for_task)


class RemoteGuardError(RuntimeError):
    """The remote path could not be canonicalized or checked (fail closed)."""


@dataclass(frozen=True)
class RemoteGuardPath:
    lexical: str
    canonical: str
    is_symlink: bool
    exists: bool
    parent_dev_ino: str
    extra_homes: tuple[str, ...]


def is_ssh_task(task_id: str) -> bool:
    try:
        return _terminal_env_type_for_task(task_id) == "ssh"
    except Exception:  # health: allow BLE001 -- an unresolvable backend is treated as non-ssh (local) for path guards
        return False


def remote_home_state(task_id: str) -> tuple[str | None, bool]:
    """``(home, detected)`` for the task's SSH backend."""
    try:
        env = _live_or_started_env(task_id)
    except Exception:  # health: allow BLE001 -- any backend connect failure leaves the home undetected (fail closed)
        return None, False
    if env is None:
        return None, False
    detected = bool(getattr(env, "_remote_home_detected", False))
    home = getattr(env, "_remote_home", None)
    if not (detected and isinstance(home, str) and posixpath.isabs(home)):
        return None, detected
    return home, True


def remote_extra_homes(task_id: str) -> tuple[str, ...]:
    home, detected = remote_home_state(task_id)
    if not detected or not home:
        return ()
    homes = [home]
    if "/root" not in homes:
        homes.append("/root")
    return tuple(homes)


@contextlib.contextmanager
def remote_home_guard_scope(task_id: str):
    """Bind the remote extra guard homes for file-safety checks during this block."""
    with remote_guard_homes(remote_extra_homes(task_id)):
        yield


def home_detection_error(path: str, task_id: str) -> str | None:
    """Refusal when the SSH ``$HOME`` is undetected and ``path`` is ``~``/relative."""
    if not is_ssh_task(task_id):
        return None
    _home, detected = remote_home_state(task_id)
    if detected:
        return None
    text = str(path or "")
    if text == "~" or text.startswith("~") or not posixpath.isabs(text):
        return (
            f"Refusing to access {path!r}: the remote home directory could not be detected, "
            "so a tilde or relative path cannot be guarded. Pass an absolute path.")
    return None


_CANON_SCRIPT = r"""
p={path}
if [ -L "$p" ]; then link=1; else link=0; fi
if [ -e "$p" ]; then exists=1; else exists=0; fi
canon="$(readlink -f -- "$p" 2>/dev/null || true)"
if [ -z "$canon" ]; then
  cur="$p"; rest=""
  while [ ! -e "$cur" ] && [ "$cur" != "/" ] && [ -n "$cur" ]; do
    base="$(basename -- "$cur")"
    rest="/$base$rest"
    cur="$(dirname -- "$cur")"
  done
  c="$(readlink -f -- "$cur" 2>/dev/null || printf '%s' "$cur")"
  canon="${{c%/}}$rest"
fi
[ -n "$canon" ] || {{ echo "canonical path resolution failed" >&2; exit 2; }}
parent="$(dirname -- "$p")"
pin=""
if [ -d "$parent" ]; then
  pin="$(stat -c '%d:%i' -- "$parent" 2>/dev/null || stat -f '%d:%i' -- "$parent" 2>/dev/null || true)"
fi
printf '%s\n%s\n%s\n%s\n' "$canon" "$link" "$exists" "$pin"
"""


def _parse_probe(output: str) -> tuple[str, bool, bool, str] | None:
    lines = [line.strip() for line in (output or "").splitlines()]
    # Skip leading sentinel/fence noise lines until a line starting with '/'.
    start = next((i for i, line in enumerate(lines) if line.startswith("/")), None)
    if start is None or len(lines) - start < 4:
        return None
    canon, link, exists, pin = lines[start:start + 4]
    if not canon.startswith("/"):
        return None
    return canon, link == "1", exists == "1", pin


def resolve_remote_guard_path(path: str, task_id: str) -> RemoteGuardPath:
    """Resolve and fingerprint ``path`` on the task's SSH backend. Fails closed."""
    if err := home_detection_error(path, task_id):
        raise RemoteGuardError(err)
    try:
        env = _live_or_started_env(task_id)
    except Exception as exc:  # noqa: BLE001 -- any backend failure fails closed
        raise RemoteGuardError(f"Remote environment unavailable for path guard: {exc}") from exc
    if env is None:
        raise RemoteGuardError("Remote environment unavailable for path guard.")
    try:
        lexical = str(_resolve_path_for_task(path, task_id))
    except Exception as exc:  # noqa: BLE001
        raise RemoteGuardError(f"Could not resolve remote path {path!r}: {exc}") from exc
    if lexical.startswith("~") or not posixpath.isabs(lexical):
        raise RemoteGuardError(
            f"Refusing to access {path!r}: the remote home directory could not be detected, "
            "so a tilde or relative path cannot be guarded. Pass an absolute path.")
    return resolve_remote_guard_path_for_env(env, path, lexical, extra_homes=remote_extra_homes(task_id))


def env_is_ssh(env) -> bool:
    if env is None:
        return False
    if getattr(env, "env_type", "") == "ssh":
        return True
    if getattr(env, "_hermes_backend_name", "") == "ssh":
        return True
    return "ssh" in env.__class__.__name__.lower()


def env_extra_homes(env) -> tuple[str, ...]:
    """The remote ``$HOME`` (when detected) plus ``/root`` for an SSH env."""
    if not env_is_ssh(env):
        return ()
    detected = bool(getattr(env, "_remote_home_detected", False))
    home = getattr(env, "_remote_home", None)
    if not (detected and isinstance(home, str) and posixpath.isabs(home)):
        return ()
    homes = [home]
    if "/root" not in homes:
        homes.append("/root")
    return tuple(homes)


def _python_probe_command(lexical: str) -> str:
    """Single remote python helper: canonical path, symlink flag, exists, parent dev:ino."""
    code = (
        "import os,sys\n"
        "p=sys.argv[1]\n"
        "canon=os.path.realpath(p)\n"
        "link='1' if os.path.islink(p) else '0'\n"
        "exists='1' if os.path.lexists(p) else '0'\n"
        "try:\n"
        "    st=os.stat(os.path.dirname(p) or '/')\n"
        "    pin=f'{st.st_dev}:{st.st_ino}'\n"
        "except OSError:\n"
        "    pin=''\n"
        "print(canon); print(link); print(exists); print(pin)\n"
    )
    encoded = base64.b64encode(code.encode()).decode()
    return (f"python3 -c \"import base64;exec(base64.b64decode('{encoded}').decode())\" "
            f"{shlex.quote(lexical)}")


def resolve_remote_guard_path_for_env(env, path: str, lexical: str,
                                      *, extra_homes: tuple[str, ...] = ()) -> RemoteGuardPath:
    """Canonicalize *lexical* through *env* (fail closed on any probe failure)."""
    if lexical.startswith("~") or not posixpath.isabs(lexical):
        raise RemoteGuardError(
            f"Refusing to access {path!r}: the remote home directory could not be detected, "
            "so a tilde or relative path cannot be guarded. Pass an absolute path.")
    script = _CANON_SCRIPT.format(path=shlex.quote(lexical))
    try:
        result = env.execute(script, cwd="/", timeout=10)
    except Exception as exc:  # noqa: BLE001
        raise RemoteGuardError(f"Remote canonicalization failed for {path!r}: {exc}") from exc
    output = ""
    rc = None
    if isinstance(result, dict):
        output = str(result.get("output") or "")
        rc = result.get("returncode", result.get("exit_code"))
    else:
        output = str(getattr(result, "output", "") or "")
        rc = getattr(result, "returncode", getattr(result, "exit_code", None))
    parsed = _parse_probe(output) if rc in (0, None) else None
    if parsed is None and rc == 0:
        # Shell probe unavailable/failed to parse: try the python helper.
        try:
            py = env.execute(_python_probe_command(lexical), cwd="/", timeout=10)
            py_out = py.get("output") if isinstance(py, dict) else getattr(py, "output", "")
            parsed = _parse_probe(str(py_out or ""))
        except Exception:  # health: allow BLE001 -- a failed python probe falls through to the fail-closed RemoteGuardError
            parsed = None
    if parsed is None:
        raise RemoteGuardError(f"Remote canonicalization failed for {path!r}.")
    canon, is_link, exists, pin = parsed
    return RemoteGuardPath(
        lexical=lexical, canonical=canon, is_symlink=is_link, exists=exists,
        parent_dev_ino=pin, extra_homes=tuple(extra_homes))


def remote_read_block_error(guard: RemoteGuardPath) -> str | None:
    """Blocked-device / sensitive read guard evaluated on BOTH lexical and canonical paths."""
    candidates = tuple(dict.fromkeys((guard.lexical, guard.canonical)))
    for candidate in candidates:
        if is_pseudo_filesystem_write_path(candidate) or is_blocked_device_path(candidate):
            return (f"Read denied: '{candidate}' is a device, kernel pseudo-filesystem, or "
                    "process-state path that cannot be read remotely.")
    with remote_guard_homes(guard.extra_homes):
        for candidate in candidates:
            if denial := get_write_denied_error(candidate, verb="Read"):
                return denial
    return None
