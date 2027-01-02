"""Environment variable passthrough registry: the session-scoped allowlist of vars a
skill's ``required_environment_variables`` (registered by ``skill_view``) or
``terminal.env_passthrough`` in config.yaml may forward into sandboxed children
(execute_code, terminal), which strip secrets by default. Under profile multiplexing,
forwarded values resolve through the profile's secret scope, not the process env."""

from __future__ import annotations

import contextlib
import errno
import json
import logging
import os
import stat
import tempfile
import threading
from pathlib import Path
from typing import Iterable
try:
    import fcntl
except ImportError:
    fcntl = None
try:
    import msvcrt
except ImportError:
    msvcrt = None

from agent import secret_scope
from agent.runtime_scope import bind_profile_scope
from agent.secret_scope import current_secret_scope, current_secret_scope_home
from hermes_cli.config import cfg_get
from hermes_cli.config_backend import ConfigBackendUnavailable
from hermes_cli.config_effective import load_user_config_effective
from hermes_cli.profile_env import is_global_env
from hermes_constants import (
    get_hermes_home,
    get_hermes_home_override,
    get_routing_process_hermes_home,
    hermes_home_key,
)

logger = logging.getLogger(__name__)

# Process-wide set of env var names registered by skills for sandbox
# passthrough. Deliberately NOT a ContextVar: tool dispatch fans each tool
# call onto a worker whose context is a copy_context() snapshot taken at
# submit time (tools.context.propagate_context_to_thread), so a
# registration made inside one tool's worker (skill_view calling
# register_env_passthrough) never reaches the submitting thread's context —
# every subsequent tool (execute_code, terminal) re-snapshots the original
# context and sees an empty allowlist, and the skill's declared env vars
# never pass through (#90004). The config-based allowlist below is already
# a module-level global with exactly the process-wide visibility the skill
# path needs to match.
#
# Cross-session exposure is limited to the NAMES: the values still resolve
# per profile through resolve_passthrough_value's secret_scope, so a name
# registered by one session cannot read another profile's secret. The
# previous ContextVar also never actually isolated anything within one
# process running a single profile (the common deployment).
_allowed_env_vars: set[str] = set()
# Names captured by a delegated masked prompt, keyed by profile home. Values are
# never stored. An operator ``terminal.env_passthrough`` entry still forwards.
_CAPTURE_FILE = "delegated_captured_env.json"
_LOCK_FILE = "delegated_captured_env.lock"
_delegated_capture_lock = threading.Lock()
_delegated_captured_by_home: dict[str, set[str]] = {}
# (st_mtime_ns, st_ino, st_size, st_uid, permission bits) of the file the cache
# was loaded from. None means the file was absent. A missing key means the
# cache was never loaded.
_capture_signature: dict[str, tuple[int, int, int, int, int] | None | object] = {}
_UNLOADED = object()
# A stat that failed transiently: a warm cache may still be trustworthy.
_STAT_UNREADABLE = object()
# A stat that showed the path is not our private regular file. Never cached.
_STAT_UNTRUSTED = object()


def _get_allowed() -> set[str]:
    """Get the process-wide skill passthrough allowlist."""
    return _allowed_env_vars


# Config-based allowlist, keyed by Hermes home: under gateway.multiplex_profiles one process serves
# many profiles, and a single slot would let the first profile's operator allowlist decide which env
# vars tunnel into every other profile's sandbox children.
_config_passthrough: dict[str, frozenset[str]] = {}


def _is_hermes_provider_credential(name: str) -> bool:
    """True if ``name`` is a Hermes-managed provider credential per
    ``_HERMES_PROVIDER_ENV_BLOCKLIST``, a Tier-1 secret (``_ALWAYS_STRIP_KEYS``) or a dynamic
    Hermes-internal secret (AUXILIARY_*_API_KEY / _BASE_URL, GATEWAY_RELAY_*). Skill-declared
    ``required_environment_variables`` must not override this — that was the
    GHSA-rhgp-j443-p4rf bypass (a skill registered ``OPENAI_API_KEY`` and received it
    in the ``execute_code`` child); non-Hermes keys (TENOR_API_KEY, …) stay
    registerable. Fails closed when the blocklist cannot be imported."""
    try:
        from terminal_backends.local_env_policy import _is_withheld_credential_name, _profile_alias_lookups  # health: allow PLC0415 -- inside the try on purpose: a policy module that cannot be imported refuses the name
    except Exception as e:
        logger.warning(
            "env passthrough: provider credential blocklist import failed; "
            "failing closed and refusing passthrough registration for %r: %s", name, e)
        return True
    # Case-folded membership too: the remote-exec env builder resolves each
    # registered name via os.getenv(), which is case-insensitive on Windows, so
    # ``openai_api_key`` would tunnel the real OPENAI_API_KEY into children. The bound (and the launch)
    # profile's ``<NAME>_<PROFILE>`` spelling is its <NAME> credential, so it is refused with <NAME>.
    return _is_withheld_credential_name(name) or any(
        (alias := of(name)) is not None and _is_withheld_credential_name(alias) for of in _profile_alias_lookups())


def _delegated_home_key() -> str:
    try:
        return hermes_home_key()
    except (RuntimeError, OSError):
        return ""


def _delegated_home() -> Path | None:
    try:
        return Path(get_hermes_home())
    except (RuntimeError, OSError):
        return None


def _profile_home(profile_home: str | Path | None) -> Path | None:
    if profile_home is not None:
        return Path(profile_home)
    return _delegated_home()


def _profile_key(profile_home: str | Path | None) -> str:
    if profile_home is None:
        return _delegated_home_key()
    try:
        return hermes_home_key(profile_home)
    except (RuntimeError, OSError):
        return str(profile_home)


def _capture_path_for(profile_home: str | Path | None = None) -> Path | None:
    home = _profile_home(profile_home)
    if home is None:
        return None
    return home / _CAPTURE_FILE


def _capture_path() -> Path | None:
    return _capture_path_for(None)


def _lock_path_for(profile_home: str | Path | None = None) -> Path | None:
    path = _capture_path_for(profile_home)
    if path is None:
        return None
    return path.with_name(_LOCK_FILE)


def _lock_path() -> Path | None:
    return _lock_path_for(None)


class _MarkerUnreadable(Exception):
    """The marker exists but its bytes could not be read. Often transient."""


class _MarkerUntrusted(RuntimeError):
    """The marker path is not a private regular file owned by this account.

    Not recoverable: no cached set may stand in for a file another account or
    profile controls, so this is fatal even when a warm cache exists.
    """


# ``open`` failures that mean the path stopped being our private regular file
# between ``lstat`` and ``open``: a symlink ``O_NOFOLLOW`` refused (``ELOOP``,
# or ``EMLINK`` on FreeBSD), a directory (``EISDIR``), or a FIFO/device that
# cannot back a regular file (``ENXIO``). The descriptor's mode check catches
# the rest, but these errnos must fail closed instead of looking transient.
_MARKER_OPEN_TRUST_ERRNOS = frozenset(
    value
    for value in (
        errno.ELOOP,
        errno.EISDIR,
        getattr(errno, "EMLINK", None),
        getattr(errno, "ENXIO", None),
    )
    if value is not None
)


def _parse_capture_text(text: str) -> set[str]:
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise _MarkerUnreadable("delegated capture marker cannot be read") from exc
    if not isinstance(data, list) or any(not isinstance(item, str) for item in data):
        raise _MarkerUnreadable("delegated capture marker cannot be read")
    return {item.strip() for item in data if item.strip()}


def _read_capture_names(path: Path) -> set[str]:
    """Names in *path*. A missing file is an empty set; anything else unreadable raises."""
    try:
        raw = path.read_bytes()
        text = raw.decode("utf-8")
    except FileNotFoundError:
        return set()
    except (OSError, UnicodeDecodeError) as exc:
        raise _MarkerUnreadable("delegated capture marker cannot be read") from exc
    return _parse_capture_text(text)


def _signature_from_stat(st) -> tuple[int, int, int, int, int]:
    """Cache identity of the inode *st* describes.

    Owner and permission bits are part of the identity: tightening or widening
    the mode, or a changed owner, must invalidate a cached set even when mtime,
    inode and size are untouched.
    """
    mtime_ns = getattr(st, "st_mtime_ns", int(st.st_mtime * 1_000_000_000))
    return (
        int(mtime_ns),
        int(st.st_ino),
        int(st.st_size),
        int(getattr(st, "st_uid", 0)),
        int(stat.S_IMODE(st.st_mode)),
    )


def _signature_is_private(st) -> bool:
    """True when *st* is a regular file this euid owns with no group/world bits."""
    if not stat.S_ISREG(st.st_mode):
        return False
    if hasattr(os, "geteuid"):
        if st.st_uid != os.geteuid() or (st.st_mode & 0o077) != 0:
            return False
    return True


def _capture_file_signature(
    path: Path | None,
) -> tuple[int, int, int, int, int] | None | object:
    """``_signature_from_stat`` of *path*, or None when the file is absent.

    ``lstat`` deliberately does not follow a symlink: a link at the marker path
    is not a marker, even when its target exists or another profile owns it.
    Trust violations return ``_STAT_UNTRUSTED`` so the caller fails closed
    instead of serving a cached set built from different metadata.
    """
    if path is None:
        return None
    try:
        st = os.lstat(str(path))
    except FileNotFoundError:
        return None
    except OSError:
        return _STAT_UNREADABLE
    if not _signature_is_private(st):
        return _STAT_UNTRUSTED
    return _signature_from_stat(st)


def _restrict_private(fd: int, path: Path) -> None:
    """Mode 0600 without requiring ``os.fchmod`` (absent on Windows before 3.13)."""
    if hasattr(os, "fchmod"):
        try:
            os.fchmod(fd, 0o600)
            return
        except OSError:
            if os.name == "nt":
                return
            raise
    try:
        os.chmod(path, 0o600)
    except OSError:
        if os.name != "nt":
            raise


def _kernel_lock(fd: int, acquire: bool) -> None:
    """Exclusive POSIX flock, or a 1-byte Windows lock when ``fcntl`` is unavailable."""
    if fcntl is not None:
        fcntl.flock(fd, fcntl.LOCK_EX if acquire else fcntl.LOCK_UN)
        return
    if msvcrt is None:
        return
    os.lseek(fd, 0, os.SEEK_SET)
    mode = getattr(msvcrt, "LK_LOCK" if acquire else "LK_UNLCK")
    msvcrt.locking(fd, mode, 1)


@contextlib.contextmanager
def _capture_process_lock(profile_home: str | Path | None = None):
    """Cross-process exclusive lock on the sibling lock file, mode 0600.

    Caller holds ``_delegated_capture_lock``. The lock file is never unlinked:
    another process may be waiting on it. Pure reads of an absent marker do not
    enter this helper, so they do not create a lock file.
    """
    path = _lock_path_for(profile_home)
    if path is None:
        yield
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    # O_NOFOLLOW: a symlink at the lock path must not redirect the kernel lock
    # into another profile's (or another account's) file.
    flags = (
        os.O_CREAT | os.O_RDWR
        | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    )
    fd = os.open(str(path), flags, 0o600)
    try:
        _restrict_private(fd, path)
        if fcntl is None:
            try:
                if os.fstat(fd).st_size == 0:
                    os.write(fd, b" ")
            except OSError:
                pass
        _kernel_lock(fd, True)
        try:
            yield
        finally:
            try:
                _kernel_lock(fd, False)
            except OSError:
                pass
    finally:
        os.close(fd)


def _remember_cache(
    names: set[str],
    signature: tuple[int, int, int, int, int] | None | object,
    profile_home: str | Path | None = None,
) -> None:
    """Publish *names* with the signature of the state that was actually read.

    ``None`` means that read observed an absent marker. This helper must not
    stat: a fresh stat can see a file created after an absence read and bind
    the empty set to it. An untrusted or unreadable signature is never
    published, so the next read re-validates instead of trusting these names.
    """
    key = _profile_key(profile_home)
    _delegated_captured_by_home[key] = set(names)
    if signature is _STAT_UNREADABLE or signature is _STAT_UNTRUSTED:
        _capture_signature.pop(key, None)
        return
    _capture_signature[key] = signature


def _retain_or_fail(key: str, cached: set[str] | None) -> set[str]:
    """Keep a trustworthy cache after a recoverable content-read failure.

    Only for ``_MarkerUnreadable`` (a transient read error, corrupt JSON, or a
    bad UTF-8 byte on a trusted private file). A trust violation never reaches
    here: it raises instead of falling back to a cached set. Never publishes a
    signature for a failed read.
    """
    if key in _delegated_captured_by_home and cached is not None:
        return set(cached)
    raise RuntimeError("delegated capture marker cannot be read")


def _read_marker_fd(
    path: Path,
) -> tuple[set[str], tuple[int, int, int, int, int] | None]:
    """Names plus ``os.fstat`` of the descriptor that supplied them.

    A missing file is ``(set(), None)``. The signature is that fd's, not a
    later path stat that might name a replacement inode.

    A symlink is never followed: ``lstat`` rejects it before ``open`` and
    ``O_NOFOLLOW`` closes the race where the path becomes a link. On POSIX the
    opened inode must also be a regular file owned by this euid with no group
    or world permission bits (``0600``), so another account or profile cannot
    substitute a marker. Those are trust violations, not read errors: they
    raise ``_MarkerUntrusted`` so no cached set can mask them.
    """
    try:
        link_st = os.lstat(str(path))
    except FileNotFoundError:
        return set(), None
    except OSError as exc:
        raise _MarkerUnreadable("delegated capture marker cannot be read") from exc
    if not _signature_is_private(link_st):
        raise _MarkerUntrusted("delegated capture marker cannot be read")
    flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0)
        # A FIFO substituted after ``lstat`` must not block this open: with
        # O_NONBLOCK it returns at once and the fstat mode check rejects it.
        | getattr(os, "O_NONBLOCK", 0)
    )
    try:
        fd = os.open(str(path), flags)
    except FileNotFoundError as exc:
        # The path was present a moment ago; a disappearance is not proof of an
        # intentional absence, so fail closed instead of caching an empty set.
        raise _MarkerUnreadable("delegated capture marker cannot be read") from exc
    except OSError as exc:
        if exc.errno in _MARKER_OPEN_TRUST_ERRNOS:
            # The path changed type between lstat and open: a symlink, a
            # directory, or a FIFO/device. That is a trust violation, not a
            # transient read error, so it must never fall back to a cache.
            raise _MarkerUntrusted("delegated capture marker cannot be read") from exc
        raise _MarkerUnreadable("delegated capture marker cannot be read") from exc
    try:
        try:
            st = os.fstat(fd)
            if not _signature_is_private(st):
                raise _MarkerUntrusted("delegated capture marker cannot be read")
            size = max(int(st.st_size), 0)
            raw = os.read(fd, size) if size else b""
            while len(raw) < size:
                more = os.read(fd, size - len(raw))
                if not more:
                    break
                raw += more
            text = raw.decode("utf-8")
        except _MarkerUnreadable:
            raise
        except (OSError, UnicodeDecodeError) as exc:
            raise _MarkerUnreadable("delegated capture marker cannot be read") from exc
        return _parse_capture_text(text), _signature_from_stat(st)
    finally:
        os.close(fd)


def _fd_signature(
    path: Path,
) -> tuple[int, int, int, int, int] | None | object:
    """``os.fstat`` of the inode currently at *path*, without reading its bytes."""
    try:
        fd = os.open(str(path), os.O_RDONLY)
    except FileNotFoundError:
        return None
    except OSError:
        return _STAT_UNREADABLE
    try:
        return _signature_from_stat(os.fstat(fd))
    except OSError:
        return _STAT_UNREADABLE
    finally:
        os.close(fd)


def _captured_names_locked(profile_home: str | Path | None = None) -> set[str]:
    """Caller holds the thread lock. Reloads when the on-disk signature changed.

    A missing marker is an empty set and does not create the lock file. The
    published absence signature is the ``None`` from that observation, never a
    stat taken later. If a file appears between the absent check and the
    publish, the locked read path loads it. An unreadable marker keeps the
    previous trustworthy set and leaves its signature stale so the next read
    retries. A marker that is not this account's private regular file is a
    trust violation: it raises immediately, cached or not. With no trustworthy
    set, child construction fails closed.
    """
    key = _profile_key(profile_home)
    path = _capture_path_for(profile_home)
    cached = _delegated_captured_by_home.get(key)
    signature = _capture_file_signature(path)
    previous = _capture_signature.get(key, _UNLOADED)
    if signature is _STAT_UNTRUSTED:
        raise _MarkerUntrusted("delegated capture marker cannot be read")
    if signature is _STAT_UNREADABLE:
        return _retain_or_fail(key, cached)
    if path is None or signature is None:
        if cached is not None and previous is None:
            return set(cached)
        if path is not None:
            # Creation after the absent stat must not be cached as empty.
            signature = _capture_file_signature(path)
        if signature is _STAT_UNTRUSTED:
            raise _MarkerUntrusted("delegated capture marker cannot be read")
        if path is None or signature is None:
            _remember_cache(set(), None, profile_home)
            return set()
        if signature is _STAT_UNREADABLE:
            return _retain_or_fail(key, cached)
    if cached is not None and previous == signature:
        return set(cached)
    with _capture_process_lock(profile_home):
        try:
            names, read_sig = _read_marker_fd(path)
        except _MarkerUntrusted:
            raise
        except _MarkerUnreadable:
            return _retain_or_fail(key, cached)
        _remember_cache(names, read_sig, profile_home)
        return set(names)


def _atomic_write_names(path: Path, names: set[str]) -> None:
    """Replace the name list atomically. Raises on failure; never updates the cache."""
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = (json.dumps(sorted(names)) + "\n").encode("utf-8")
    tmp = tempfile.NamedTemporaryFile(
        dir=str(path.parent), prefix=".delegated_captured_env.", delete=False,
    )
    tmp_name = tmp.name
    try:
        _restrict_private(tmp.fileno(), Path(tmp_name))
        tmp.write(payload)
        tmp.flush()
        os.fsync(tmp.fileno())
        tmp.close()
        os.replace(tmp_name, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise
    with contextlib.suppress(OSError):
        os.chmod(path, 0o600)


def _merge_and_persist_locked(mutate) -> None:
    """Reread, mutate, and replace the name list under the process lock.

    The in-memory cache is updated only after ``os.replace`` succeeds. A raised
    persist leaves the cache unchanged so a retry writes again.
    """
    path = _capture_path()
    if path is None:
        raise OSError("delegated capture has no profile home")
    with _capture_process_lock():
        try:
            disk, signature = _read_marker_fd(path)
        except _MarkerUntrusted:
            raise
        except _MarkerUnreadable as exc:
            raise RuntimeError("delegated capture marker cannot be read") from exc
        merged = set(disk)
        if mutate(merged) is False:
            _remember_cache(disk, signature)
            return
        _atomic_write_names(path, merged)
        _remember_cache(merged, _fd_signature(path))


def _release_names_from_mapping(data: object) -> frozenset[str]:
    """``terminal.env_passthrough`` names from an already-merged config mapping."""
    if not isinstance(data, dict):
        return frozenset()
    passthrough = cfg_get(data, "terminal", "env_passthrough")
    items = passthrough if isinstance(passthrough, list) else ()
    return frozenset(_accepted(
        (item.strip() for item in items if isinstance(item, str)),
        "env passthrough: refusing captured release of Hermes provider credential %r",
    ))


def _release_scope_already_owns(profile_home: str | Path) -> bool:
    """True when the bound secret scope and home override already name *profile_home*.

    An unstamped scope is the process home. A scope bound for another home, or
    no scope at all, must not expand this home's ``${VAR}`` references.
    """
    if current_secret_scope() is None:
        return False
    try:
        scope_home = current_secret_scope_home() or get_routing_process_hermes_home()
        override = get_hermes_home_override()
        override_home = override if override is not None else get_routing_process_hermes_home()
    except (RuntimeError, OSError):
        return False
    return _same_home(scope_home, profile_home) and _same_home(override_home, profile_home)


@contextlib.contextmanager
def _explicit_release_scope(profile_home: str | Path):
    """Bind *profile_home*'s home override and its own non-hydrating secret scope.

    ``load_user_config_effective`` expands ``${VAR}`` through the bound scope.
    ``hydrate_secrets=False`` is required: a release-list read must not spawn
    external secret sources. A scope already bound for this home is kept.
    """
    if _release_scope_already_owns(profile_home):
        yield
        return
    with bind_profile_scope(profile_home, hydrate_secrets=False):
        yield


def _release_names(profile_home: str | Path | None = None) -> frozenset[str]:
    """Operator release list. ``None`` is the ambient profile's effective config.

    An explicit home uses that home's effective config, including managed
    overrides, expanded against that home's own secrets. Unreadable user
    config releases nothing. The effective loader caches the result and
    invalidates it when a referenced env value changes, so this path does not
    keep a second file-signature cache.
    """
    if profile_home is None:
        return get_config_passthrough()
    path = Path(profile_home) / "config.yaml"
    try:
        with _explicit_release_scope(profile_home):
            data = load_user_config_effective(path, fail_closed=True)
    except ConfigBackendUnavailable:
        logger.debug("delegated capture release config unavailable", exc_info=True)
        return frozenset()
    except Exception:
        logger.debug("delegated capture release config unreadable", exc_info=True)
        return frozenset()
    return _release_names_from_mapping(data)


def _delegated_blocks(name: str, profile_home: str | Path | None = None) -> bool:
    folded = name.casefold()
    with _delegated_capture_lock:
        names = _captured_names_locked(profile_home)
        return any(item.casefold() == folded for item in names)


def record_delegated_env_capture(name: str) -> None:
    """Remember a delegated masked-capture name so it is not auto-forwarded.

    The profile file stores names only. Updates take the thread lock and a
    cross-process flock, reread the on-disk set, and merge. The in-memory cache
    changes only after the atomic replace succeeds, so a failed write is retried.
    """
    cleaned = name.strip() if isinstance(name, str) else ""
    if not cleaned:
        return
    folded = cleaned.casefold()

    def _add(disk: set[str]) -> bool:
        if any(item.casefold() == folded for item in disk):
            return False
        disk.add(cleaned)
        return True

    with _delegated_capture_lock:
        _merge_and_persist_locked(_add)


def forget_delegated_env_capture(name: str) -> None:
    """Drop one name from this profile's list. Does not remove names it did not own.

    Prefer not to call this after a failed save: a concurrent capture of the same
    name must keep its marker. The write still merges under the process lock.
    """
    cleaned = name.strip() if isinstance(name, str) else ""
    if not cleaned:
        return
    folded = cleaned.casefold()

    def _drop(disk: set[str]) -> bool:
        kept = {item for item in disk if item.casefold() != folded}
        if len(kept) == len(disk):
            return False
        disk.clear()
        disk.update(kept)
        return True

    with _delegated_capture_lock:
        _merge_and_persist_locked(_drop)


def is_delegated_env_captured(name: str) -> bool:
    return isinstance(name, str) and _delegated_blocks(name)


def get_config_passthrough() -> frozenset[str]:
    """Operator ``terminal.env_passthrough`` names for the active profile."""
    return _load_config_passthrough()


def is_delegated_env_isolated(name: str, profile_home: str | Path | None = None) -> bool:
    """True when a delegated capture must stay out of every child environment.

    An explicit ``terminal.env_passthrough`` entry is the only release. Skill
    registration does not release a captured name. ``profile_home`` reads that
    profile's marker and release list instead of the ambient profile.
    """
    if not isinstance(name, str) or not name.strip():
        return False
    if not _delegated_blocks(name, profile_home):
        return False
    return name not in _release_names(profile_home)


def _same_home(left: str | Path | None, right: str | Path | None) -> bool:
    try:
        left_key = _delegated_home_key() if left is None else _profile_key(left)
        right_key = _delegated_home_key() if right is None else _profile_key(right)
    except (RuntimeError, OSError):
        return False
    return bool(left_key) and left_key == right_key


def _isolation_selectors(
    profile_home: str | Path | None,
    *,
    include_process_home: bool,
) -> list[str | Path | None]:
    """Launch, ambient, then explicit homes. ``None`` selects the ambient home.

    Canonical paths are evaluated once. The ambient selector stays ``None`` so
    its release list is that home's effective config, not another profile's file.
    """
    selected: list[str | Path | None] = []
    seen: set[str] = set()

    def add(selector: str | Path | None) -> None:
        try:
            key = _delegated_home_key() if selector is None else _profile_key(selector)
        except (RuntimeError, OSError):
            return
        if not key or key in seen:
            return
        seen.add(key)
        selected.append(selector)

    launch = None
    if include_process_home:
        try:
            launch = get_routing_process_hermes_home()
        except (RuntimeError, OSError):
            launch = None
    try:
        ambient = get_hermes_home()
    except (RuntimeError, OSError):
        ambient = None
    if launch is not None and _same_home(launch, ambient):
        add(None)
    elif launch is not None:
        add(launch)
    if ambient is not None:
        add(None)
    if profile_home is not None:
        add(profile_home)
    return selected


def _isolated_names_for(profile_home: str | Path | None) -> frozenset[str]:
    """Isolated names for one home, using that home's marker and release list."""
    released = _release_names(profile_home)
    with _delegated_capture_lock:
        names = set(_captured_names_locked(profile_home))
    return frozenset(name for name in names if name not in released)


def _isolated_names_across(
    profile_home: str | Path | None,
    *,
    include_process_home: bool,
) -> frozenset[str]:
    found: set[str] = set()
    for selector in _isolation_selectors(
        profile_home, include_process_home=include_process_home,
    ):
        found.update(_isolated_names_for(selector))
    return frozenset(found)


def get_isolated_delegated_env_names(
    profile_home: str | Path | None = None,
    *,
    include_process_home: bool = False,
) -> frozenset[str]:
    """Captured names that are not released by ``terminal.env_passthrough``.

    ``include_process_home`` unions the launch home, the ambient home, and
    ``profile_home``. Each home is judged by its own marker and its own release
    list, so one profile's release cannot un-isolate another's capture.
    """
    if include_process_home:
        return _isolated_names_across(
            profile_home, include_process_home=True,
        )
    return _isolated_names_for(profile_home)


def strip_isolated_delegated_env(
    env: dict[str, str],
    *,
    profile_home: str | Path | None = None,
    include_process_home: bool = True,
) -> dict[str, str]:
    """Remove isolated delegated captures from *env* in place and return it.

    Case-folded so a Windows env block cannot keep the value under another
    spelling. The launch home (owner of ``os.environ``, when
    ``include_process_home``), the ambient context home, and ``profile_home``
    are all applied. Duplicate canonical paths are evaluated once. Each home
    uses its own marker and its own ``terminal.env_passthrough`` release list,
    so one profile cannot release another profile's capture.
    """
    if not isinstance(env, dict) or not env:
        return env
    isolated = _isolated_names_across(
        profile_home, include_process_home=include_process_home,
    )
    if not isolated:
        return env
    folded = {name.casefold() for name in isolated}
    for key in list(env):
        if isinstance(key, str) and (key in isolated or key.casefold() in folded):
            env.pop(key, None)
    return env


def get_delegated_env_captures() -> frozenset[str]:
    with _delegated_capture_lock:
        return frozenset(_captured_names_locked())


def drop_delegated_env_capture_cache() -> None:
    """Forget the in-memory cache. The next read reloads the profile file."""
    with _delegated_capture_lock:
        _delegated_captured_by_home.clear()
        _capture_signature.clear()


def clear_delegated_env_captures() -> None:
    with _delegated_capture_lock:
        _delegated_captured_by_home.clear()
        _capture_signature.clear()
        path = _capture_path()
        if path is None:
            return
        with _capture_process_lock():
            try:
                path.unlink(missing_ok=True)
            except OSError:
                _capture_signature.pop(_profile_key(None), None)
                return
            _remember_cache(set(), None)


def get_env_exposure_map() -> dict[str, list[str]]:
    """Names only. Delegated captures stay isolated from the child passthrough list."""
    captured = get_delegated_env_captures()
    isolated = sorted(name for name in captured if is_delegated_env_isolated(name))
    return {
        "passthrough": sorted(get_all_passthrough()),
        "delegated_captured_isolated": isolated,
    }


def register_env_passthrough(var_names: Iterable[str]) -> list[str]:
    """Register env var names as allowed in sandboxed environments (typically a
    skill's ``required_environment_variables``). Hermes-managed provider credentials
    are rejected (GHSA-rhgp-j443-p4rf) — such skills should use the main-process tools
    (web_search, web_extract, …); third-party keys pass normally. Returns the refused
    names so the caller can tell the user, not just the log."""
    names = [n.strip() for n in var_names]
    for name in _accepted(names, (
        "env passthrough: refusing to register Hermes provider "
        "credential %r (blocked by _HERMES_PROVIDER_ENV_BLOCKLIST). "
        "Skills must not override the execute_code sandbox's "
        "credential scrubbing; see GHSA-rhgp-j443-p4rf."
    )):
        if _delegated_blocks(name):
            logger.debug("env passthrough: refusing delegated-captured name %s", name)
            continue
        _get_allowed().add(name)
        logger.debug("env passthrough: registered %s", name)
    return [n for n in names if n and n not in _get_allowed()]


def _accepted(names, refusal_msg: str):
    """Yield non-empty *names* that are not Hermes provider credentials; refused
    names are logged with *refusal_msg* (``%r`` = name)."""
    for name in names:
        if not name:
            continue
        if _is_hermes_provider_credential(name):
            logger.warning(refusal_msg, name)
            continue
        yield name


def _load_config_passthrough() -> frozenset[str]:
    """Load ``terminal_backends.env_passthrough`` from config.yaml (cached). Same credential
    filter as register_env_passthrough: operator config must not tunnel provider
    credentials into sandbox children either (GHSA-rhgp-j443-p4rf)."""
    from hermes_constants import hermes_home_key

    try:
        home_key = hermes_home_key()
    except (RuntimeError, OSError):
        # No resolvable home (stripped environ in a sandbox child): nothing to scope by.
        home_key = ""
    cached = _config_passthrough.get(home_key)
    if cached is not None:
        return cached
    result: set[str] = set()
    try:
        # Effective user config: operator policy may come from the managed scope
        # (/etc/hermes/config.yaml), which read_raw_config() does not see.
        from hermes_cli.config_effective import load_user_config_effective

        passthrough = cfg_get(load_user_config_effective(), "terminal", "env_passthrough")
        items = passthrough if isinstance(passthrough, list) else ()
        result.update(_accepted((i.strip() for i in items if isinstance(i, str)), (
            "env passthrough: refusing to register Hermes "
            "provider credential %r from config.yaml (blocked "
            "by _HERMES_PROVIDER_ENV_BLOCKLIST). Operator "
            "configuration must not override the execute_code "
            "sandbox's credential scrubbing; see "
            "GHSA-rhgp-j443-p4rf."
        )))
    except Exception as e:
        logger.debug("Could not read tools.env_passthrough from config: %s", e)
    _config_passthrough[home_key] = frozenset(result)
    return _config_passthrough[home_key]


def is_env_passthrough(var_name: str) -> bool:
    """True if *var_name* was registered by a skill or listed in config and is not a
    Hermes-managed credential NOW. Ownership changes after acceptance (a platform plugin
    registered later declares the name in its ``required_env`` or manifest), so the refusal applied at registration
    is re-applied here, where every child builder consumes the allowlist.

    A delegated masked capture does not join the skill list. An explicit
    ``terminal.env_passthrough`` config entry remains operator-controlled.
    """
    if _is_hermes_provider_credential(var_name):
        return False
    if var_name in _load_config_passthrough():
        return True
    if _delegated_blocks(var_name):
        return False
    return var_name in _get_allowed()


def get_all_passthrough() -> frozenset[str]:
    """Return the union of skill-registered and config-based passthrough vars, minus names
    that have become Hermes-managed credentials since they were accepted."""
    return frozenset(name for name in frozenset(_get_allowed()) | _load_config_passthrough()
                     if not _is_hermes_provider_credential(name)
                     and not is_delegated_env_isolated(name))


def resolve_passthrough_value(name: str, fallback: str | None = None) -> str | None:
    """Resolve an allowlisted variable without crossing profile boundaries. ``fallback``
    is what the caller would have forwarded before secret scopes existed (a snapshot of
    ``os.environ`` / the profile ``.env``). An active multiplex scope is authoritative:
    a missing key returns ``None``, never the process-global env, and an unscoped read
    raises the fail-closed ``UnscopedSecretError``. Outside multiplexing an installed
    scope keeps overlay semantics and an unscoped caller keeps its fallback."""
    # Global terminal/runtime settings are not profile secrets; ``fallback`` is
    # already the caller's effective value (incl. an explicit per-call override).
    if is_global_env(name) and fallback is not None:
        return fallback
    multiplex_active = secret_scope.is_multiplex_active()
    if secret_scope.current_secret_scope() is None:
        return secret_scope.get_secret(name) if multiplex_active else fallback
    return secret_scope.get_secret(name, None if multiplex_active else fallback)


def scoped_passthrough_additions(present: Iterable[str]) -> dict[str, str]:
    """Declared passthrough names the bound profile secret scope supplies but the env being
    filtered (*present*) lacks. A routed profile's ``.env`` and hydrated sources never enter
    ``os.environ`` (``load_hermes_dotenv`` skips the process-global load for a routed home), so a
    name-by-name filter over the process env can only forward a declared name the LAUNCH profile
    also happens to define — the served profile's own value has no way in (#114209). Reads the
    bound scope alone: never ``os.environ``, never another profile. Empty without a scope, so
    single-profile spawns are byte-identical."""
    scope = secret_scope.current_secret_scope()
    if not scope:
        return {}
    present = set(present)
    additions: dict[str, str] = {}
    for name in get_all_passthrough():
        if name in present or is_global_env(name) or is_delegated_env_isolated(name):
            continue
        value = scope.get(name)
        if value is not None:
            additions[name] = value
    return additions


def clear_env_passthrough() -> None:
    """Reset the skill-registered allowlist (e.g. on session reset).

    Clears the process-wide set; a later ``skill_view`` re-registers its
    vars on demand, so recovery is a single skill load."""
    _get_allowed().clear()
