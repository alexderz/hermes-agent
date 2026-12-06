"""Environment variable passthrough registry: the session-scoped allowlist of vars a
skill's ``required_environment_variables`` (registered by ``skill_view``) or
``terminal.env_passthrough`` in config.yaml may forward into sandboxed children
(execute_code, terminal), which strip secrets by default. Under profile multiplexing,
forwarded values resolve through the profile's secret scope, not the process env."""

from __future__ import annotations

import contextlib
import json
import logging
import os
import tempfile
import threading
from pathlib import Path
from typing import Iterable

try:
    import fcntl
except ImportError:
    fcntl = None

from hermes_cli.config import cfg_get
from hermes_constants import get_hermes_home, hermes_home_key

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
# (st_mtime_ns, st_ino, st_size) of the file the cache was loaded from.
# None means the file was absent. A missing key means the cache was never loaded.
_capture_signature: dict[str, tuple[int, int, int] | None | object] = {}
_UNLOADED = object()
_STAT_UNREADABLE = object()


def _get_allowed() -> set[str]:
    """Get the process-wide skill passthrough allowlist."""
    return _allowed_env_vars


# Config-based allowlist, keyed by Hermes home: under gateway.multiplex_profiles one process serves
# many profiles, and a single slot would let the first profile's operator allowlist decide which env
# vars tunnel into every other profile's sandbox children.
_config_passthrough: dict[str, frozenset[str]] = {}


def _is_hermes_provider_credential(name: str) -> bool:
    """True if ``name`` is a Hermes-managed provider credential per
    ``_HERMES_PROVIDER_ENV_BLOCKLIST`` or a dynamic Hermes-internal secret
    (AUXILIARY_*_API_KEY / _BASE_URL, GATEWAY_RELAY_*). Skill-declared
    ``required_environment_variables`` must not override this — that was the
    GHSA-rhgp-j443-p4rf bypass (a skill registered ``OPENAI_API_KEY`` and received it
    in the ``execute_code`` child); non-Hermes keys (TENOR_API_KEY, …) stay
    registerable. Fails closed when the blocklist cannot be imported."""
    try:
        from terminal_backends.local_env_policy import (
            _is_hermes_internal_secret, _is_provider_env_blocklisted)
    except Exception as e:
        logger.warning(
            "env passthrough: provider credential blocklist import failed; "
            "failing closed and refusing passthrough registration for %r: %s", name, e)
        return True
    # Case-folded membership too: the remote-exec env builder resolves each
    # registered name via os.getenv(), which is case-insensitive on Windows, so
    # ``openai_api_key`` would tunnel the real OPENAI_API_KEY into children.
    return _is_hermes_internal_secret(name) or _is_provider_env_blocklisted(name)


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


def _capture_path() -> Path | None:
    home = _delegated_home()
    if home is None:
        return None
    return home / _CAPTURE_FILE


def _read_capture_names(path: Path) -> set[str]:
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return set()
    except OSError:
        logger.debug("delegated capture list unreadable", exc_info=True)
        return set()
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        logger.debug("delegated capture list is not a name list")
        return set()
    if not isinstance(data, list):
        return set()
    return {item.strip() for item in data if isinstance(item, str) and item.strip()}


def _lock_path() -> Path | None:
    path = _capture_path()
    if path is None:
        return None
    return path.with_name(_LOCK_FILE)


def _capture_file_signature(path: Path | None) -> tuple[int, int, int] | None | object:
    """``(st_mtime_ns, st_ino, st_size)``, or None when the file is absent."""
    if path is None:
        return None
    try:
        st = path.stat()
    except FileNotFoundError:
        return None
    except OSError:
        return _STAT_UNREADABLE
    mtime_ns = getattr(st, "st_mtime_ns", int(st.st_mtime * 1_000_000_000))
    return (int(mtime_ns), int(st.st_ino), int(st.st_size))


@contextlib.contextmanager
def _capture_process_lock():
    """Cross-process exclusive lock on the sibling lock file, mode 0600.

    Caller holds ``_delegated_capture_lock``. The lock file is never unlinked:
    another process may be waiting on it.
    """
    path = _lock_path()
    if path is None:
        yield
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(path), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        os.fchmod(fd, 0o600)
        if fcntl is not None:
            fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            yield
        finally:
            if fcntl is not None:
                try:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                except OSError:
                    pass
    finally:
        os.close(fd)


def _remember_cache(names: set[str], path: Path | None) -> None:
    """Publish *names* only after the matching on-disk state is durable."""
    key = _delegated_home_key()
    _delegated_captured_by_home[key] = set(names)
    signature = _capture_file_signature(path)
    if signature is _STAT_UNREADABLE:
        _capture_signature.pop(key, None)
        return
    _capture_signature[key] = signature


def _atomic_write_names(path: Path, names: set[str]) -> None:
    """Replace the name list atomically. Raises on failure; never updates the cache."""
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = (json.dumps(sorted(names)) + "\n").encode("utf-8")
    tmp = tempfile.NamedTemporaryFile(
        dir=str(path.parent), prefix=".delegated_captured_env.", delete=False,
    )
    tmp_name = tmp.name
    try:
        os.fchmod(tmp.fileno(), 0o600)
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


def _captured_names_locked() -> set[str]:
    """Caller holds the thread lock. Reloads when the on-disk signature changed."""
    key = _delegated_home_key()
    path = _capture_path()
    cached = _delegated_captured_by_home.get(key)
    signature = _capture_file_signature(path)
    if signature is _STAT_UNREADABLE:
        return cached if cached is not None else set()
    previous = _capture_signature.get(key, _UNLOADED)
    if cached is not None and previous == signature:
        return cached
    with _capture_process_lock():
        signature = _capture_file_signature(path)
        present = signature is not None and signature is not _STAT_UNREADABLE
        names = _read_capture_names(path) if path is not None and present else set()
        after = _capture_file_signature(path)
        if after != signature:
            signature = after
            present = signature is not None and signature is not _STAT_UNREADABLE
            names = _read_capture_names(path) if path is not None and present else set()
        _remember_cache(names, path)
        return _delegated_captured_by_home[key]


def _merge_and_persist_locked(mutate) -> None:
    """Reread, mutate, and replace the name list under the process lock.

    The in-memory cache is updated only after ``os.replace`` succeeds. A raised
    persist leaves the cache unchanged so a retry writes again.
    """
    path = _capture_path()
    if path is None:
        raise OSError("delegated capture has no profile home")
    with _capture_process_lock():
        disk = _read_capture_names(path)
        merged = set(disk)
        if mutate(merged) is False:
            _remember_cache(disk, path)
            return
        _atomic_write_names(path, merged)
        _remember_cache(merged, path)


def _delegated_blocks(name: str) -> bool:
    folded = name.casefold()
    with _delegated_capture_lock:
        names = _captured_names_locked()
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


def is_delegated_env_isolated(name: str) -> bool:
    """True when a delegated capture must stay out of every child environment.

    An explicit ``terminal.env_passthrough`` entry is the only release. Skill
    registration does not release a captured name.
    """
    if not isinstance(name, str) or not name.strip():
        return False
    if not _delegated_blocks(name):
        return False
    return name not in get_config_passthrough()


def get_isolated_delegated_env_names() -> frozenset[str]:
    """Captured names that are not released by ``terminal.env_passthrough``."""
    released = get_config_passthrough()
    with _delegated_capture_lock:
        names = set(_captured_names_locked())
    return frozenset(name for name in names if name not in released)


def strip_isolated_delegated_env(env: dict[str, str]) -> dict[str, str]:
    """Remove isolated delegated captures from *env* in place and return it.

    Case-folded so a Windows env block cannot keep the value under another
    spelling. An operator ``terminal.env_passthrough`` release is left in place.
    """
    if not isinstance(env, dict) or not env:
        return env
    isolated = get_isolated_delegated_env_names()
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
                pass
            _remember_cache(set(), path)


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
    from agent.secret_scope import (
        _is_global_env, current_secret_scope, get_secret, is_multiplex_active)
    # Global terminal/runtime settings are not profile secrets; ``fallback`` is
    # already the caller's effective value (incl. an explicit per-call override).
    if _is_global_env(name) and fallback is not None:
        return fallback
    multiplex_active = is_multiplex_active()
    if current_secret_scope() is None:
        return get_secret(name) if multiplex_active else fallback
    return get_secret(name, None if multiplex_active else fallback)


def scoped_passthrough_additions(present: Iterable[str]) -> dict[str, str]:
    """Declared passthrough names the bound profile secret scope supplies but the env being
    filtered (*present*) lacks. A routed profile's ``.env`` and hydrated sources never enter
    ``os.environ`` (``load_hermes_dotenv`` skips the process-global load for a routed home), so a
    name-by-name filter over the process env can only forward a declared name the LAUNCH profile
    also happens to define — the served profile's own value has no way in (#114209). Reads the
    bound scope alone: never ``os.environ``, never another profile. Empty without a scope, so
    single-profile spawns are byte-identical."""
    from agent.secret_scope import _is_global_env, current_secret_scope
    scope = current_secret_scope()
    if not scope:
        return {}
    present = set(present)
    additions: dict[str, str] = {}
    for name in get_all_passthrough():
        if name in present or _is_global_env(name) or is_delegated_env_isolated(name):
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
