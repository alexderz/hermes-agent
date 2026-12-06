"""Delegated capture marker IO, kernel lock, and cross-process merge regressions."""
from __future__ import annotations

import contextlib
import json
import os
import signal
import stat
from pathlib import Path
from types import SimpleNamespace

import pytest

from hermes_constants import (
    reset_hermes_home_key_cache,
    reset_hermes_home_override,
    set_hermes_home_override,
)

pytestmark = pytest.mark.platforms("posix")


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("HOME", str(tmp_path))
    token = set_hermes_home_override(tmp_path)
    reset_hermes_home_key_cache()
    from terminal_backends.env_passthrough import (
        clear_delegated_env_captures,
        clear_env_passthrough,
    )

    clear_env_passthrough()
    clear_delegated_env_captures()
    yield tmp_path
    clear_env_passthrough()
    clear_delegated_env_captures()
    reset_hermes_home_override(token)
    reset_hermes_home_key_cache()


def test_capture_io_is_portable_and_skips_lock_when_absent(isolated, monkeypatch):
    import terminal_backends.env_passthrough as ep

    ep.drop_delegated_env_capture_cache()
    marker = isolated / "delegated_captured_env.json"
    lock = isolated / "delegated_captured_env.lock"
    marker.unlink(missing_ok=True)
    lock.unlink(missing_ok=True)
    assert ep.get_isolated_delegated_env_names() == frozenset()
    assert not lock.exists()

    monkeypatch.delattr(os, "fchmod", raising=False)
    ep.record_delegated_env_capture("WEATHER_TOKEN")
    assert "WEATHER_TOKEN" in ep.get_delegated_env_captures()
    assert stat.S_IMODE(marker.stat().st_mode) == 0o600


def test_capture_lock_uses_windows_byte_range_without_fcntl(isolated, monkeypatch):
    import terminal_backends.env_passthrough as ep

    calls = []

    class _Msvcrt:
        LK_LOCK = 1
        LK_UNLCK = 0

        @staticmethod
        def locking(_fd, mode, length):
            calls.append((mode, length))

    monkeypatch.setattr(ep, "fcntl", None)
    monkeypatch.setattr(ep, "msvcrt", _Msvcrt)
    ep.record_delegated_env_capture("BYTE_LOCK_TOKEN")
    assert calls
    assert all(length == 1 for _mode, length in calls)
    text = (isolated / "delegated_captured_env.json").read_text(encoding="utf-8")
    assert "BYTE_LOCK_TOKEN" in text


def test_cross_process_merge_excludes_and_refreshes(isolated):
    import subprocess
    import sys

    import terminal_backends.env_passthrough as ep

    repo = Path(__file__).resolve().parents[2]
    script = (
        "import os, sys\n"
        "os.environ['HERMES_HOME'] = sys.argv[1]\n"
        "from terminal_backends.env_passthrough import record_delegated_env_capture\n"
        "record_delegated_env_capture(sys.argv[2])\n"
        "print('OK')\n"
    )
    env = os.environ.copy()
    env["HERMES_HOME"] = str(isolated)
    env["PYTHONPATH"] = os.pathsep.join([str(repo), env.get("PYTHONPATH", "")])
    names = [f"PROC_TOKEN_{index}" for index in range(6)]
    procs = [
        subprocess.Popen(
            [sys.executable, "-c", script, str(isolated), name],
            cwd=str(repo), env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        for name in names
    ]
    for proc in procs:
        _out, err = proc.communicate(timeout=30)
        assert proc.returncode == 0, err
    text = (isolated / "delegated_captured_env.json").read_text(encoding="utf-8")
    for name in names:
        assert name in text
    ep.drop_delegated_env_capture_cache()
    assert set(names) <= set(ep.get_delegated_env_captures())
    ep.record_delegated_env_capture("PARENT_TOKEN")
    child = subprocess.run(
        [sys.executable, "-c", script, str(isolated), "CHILD_REFRESH_TOKEN"],
        cwd=str(repo), env=env, capture_output=True, text=True, timeout=30, check=False,
    )
    assert child.returncode == 0, child.stderr
    refreshed = ep.get_delegated_env_captures()
    assert "CHILD_REFRESH_TOKEN" in refreshed
    assert "PARENT_TOKEN" in refreshed
    assert set(names) <= set(refreshed)


# --- warm-cache trust violations -------------------------------------------------
#
# A cache entry must never stand in for a marker whose trust changed. These
# tests deliberately keep the cache warm: clearing it before asserting would
# hide exactly the fail-open bug they cover.


def _marker_for(home: Path) -> Path:
    return home / "delegated_captured_env.json"


def _assert_trust_violation_is_fatal(ep) -> None:
    """Both entry points must raise, and the child env must stay untouched."""
    assert issubclass(ep._MarkerUntrusted, RuntimeError)
    assert not issubclass(ep._MarkerUntrusted, ep._MarkerUnreadable)
    with pytest.raises(RuntimeError, match="cannot be read"):
        ep.get_isolated_delegated_env_names()
    env = {"PATH": "/bin", "WEATHER_TOKEN": "marker-value"}
    with pytest.raises(RuntimeError, match="cannot be read"):
        ep.strip_isolated_delegated_env(env)
    assert env["WEATHER_TOKEN"] == "marker-value"


def _dangling_symlink(marker: Path, home: Path) -> None:
    marker.symlink_to(home / "absent-target.json")


def _cross_profile_symlink(marker: Path, home: Path) -> None:
    other = home / "other-profile"
    other.mkdir()
    target = other / "delegated_captured_env.json"
    target.write_text(json.dumps(["OTHER_PROFILE_TOKEN"]) + "\n", encoding="utf-8")
    os.chmod(target, 0o600)
    marker.symlink_to(target)


def _directory(marker: Path, _home: Path) -> None:
    marker.mkdir()


def _fifo(marker: Path, _home: Path) -> None:
    os.mkfifo(marker, 0o600)


@pytest.mark.parametrize(
    "make",
    [_dangling_symlink, _cross_profile_symlink, _directory, _fifo],
    ids=["dangling-symlink", "cross-profile-symlink", "directory", "fifo"],
)
def test_absent_cache_then_untrusted_marker_is_fatal(isolated, make):
    """Caching an absence must not swallow a later symlink/dir/fifo marker."""
    import terminal_backends.env_passthrough as ep

    ep.drop_delegated_env_capture_cache()
    marker = _marker_for(isolated)
    marker.unlink(missing_ok=True)
    assert ep.get_isolated_delegated_env_names() == frozenset()
    key = ep._delegated_home_key()
    assert ep._delegated_captured_by_home.get(key) == set()
    assert ep._capture_signature.get(key) is None

    make(marker, isolated)
    assert ep._delegated_captured_by_home.get(key) == set()
    _assert_trust_violation_is_fatal(ep)


def test_warm_cache_mode_widening_is_fatal(isolated):
    """chmod 0644 with unchanged mtime/inode/size must not serve cached names."""
    import terminal_backends.env_passthrough as ep

    ep.record_delegated_env_capture("WEATHER_TOKEN")
    marker = _marker_for(isolated)
    before = os.lstat(marker)
    assert ep.get_isolated_delegated_env_names() == frozenset({"WEATHER_TOKEN"})
    key = ep._delegated_home_key()
    assert ep._capture_signature.get(key) == ep._capture_file_signature(marker)

    os.chmod(marker, 0o644)
    os.utime(marker, ns=(before.st_atime_ns, before.st_mtime_ns))
    after = os.lstat(marker)
    assert (after.st_mtime_ns, after.st_ino, after.st_size) == (
        before.st_mtime_ns, before.st_ino, before.st_size
    )
    assert stat.S_IMODE(after.st_mode) == 0o644
    _assert_trust_violation_is_fatal(ep)


def test_warm_cache_wrong_owner_is_fatal(isolated, monkeypatch):
    """A foreign uid with identical mtime/inode/size must not serve cached names."""
    import terminal_backends.env_passthrough as ep

    ep.record_delegated_env_capture("WEATHER_TOKEN")
    marker = _marker_for(isolated)
    assert ep.get_isolated_delegated_env_names() == frozenset({"WEATHER_TOKEN"})
    key = ep._delegated_home_key()
    assert ep._capture_signature.get(key) == ep._capture_file_signature(marker)

    real_lstat = os.lstat
    foreign_uid = os.geteuid() + 1

    def owner_changed(path):
        found = real_lstat(path)
        if Path(path) == marker:
            return SimpleNamespace(
                st_mode=found.st_mode,
                st_uid=foreign_uid,
                st_nlink=found.st_nlink,
                st_ino=found.st_ino,
                st_size=found.st_size,
                st_mtime_ns=found.st_mtime_ns,
                st_mtime=found.st_mtime,
            )
        return found

    monkeypatch.setattr(ep.os, "lstat", owner_changed)
    assert owner_changed(marker).st_size == real_lstat(marker).st_size
    _assert_trust_violation_is_fatal(ep)


# --- lstat-to-open races ---------------------------------------------------------
#
# ``lstat`` sees a private regular file and the path is replaced before
# ``open``. The swap happens inside the module's ``os.open`` call, which is the
# only way to hit that window deterministically: replacing the marker earlier
# would be caught by ``lstat`` and would not exercise the open-failure path.


def _swap_marker_at_open(ep, monkeypatch, marker: Path, replace) -> dict:
    """Replace *marker* inside the marker ``open`` that follows ``lstat``."""
    real_open = ep.os.open
    state = {"swapped": False}

    def swapping_open(path, flags, *args, **kwargs):
        if not state["swapped"] and Path(path) == marker:
            state["swapped"] = True
            marker.unlink(missing_ok=True)
            replace(marker)
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(ep.os, "open", swapping_open)
    return state


@contextlib.contextmanager
def _deadline(seconds: float):
    """Fail instead of hanging when a blocking open never returns."""

    def _timed_out(_signum, _frame):
        raise TimeoutError("delegated capture marker open blocked")

    previous = signal.signal(signal.SIGALRM, _timed_out)
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


def _warm_empty_cache(ep, marker: Path) -> None:
    ep.drop_delegated_env_capture_cache()
    marker.unlink(missing_ok=True)
    assert ep.get_isolated_delegated_env_names() == frozenset()
    assert ep._delegated_captured_by_home.get(ep._delegated_home_key()) == set()
    marker.write_text(json.dumps(["WEATHER_TOKEN"]) + "\n", encoding="utf-8")
    os.chmod(marker, 0o600)


def _warm_nonempty_cache(ep, marker: Path) -> None:
    ep.drop_delegated_env_capture_cache()
    ep.record_delegated_env_capture("WEATHER_TOKEN")
    assert ep.get_isolated_delegated_env_names() == frozenset({"WEATHER_TOKEN"})
    # A changed size/mtime makes the cache signature stale, so the read path
    # runs instead of answering from cache before the race window.
    marker.write_text(
        json.dumps(["WEATHER_TOKEN", "MAIL_TOKEN"]) + "\n", encoding="utf-8",
    )
    os.chmod(marker, 0o600)


@pytest.mark.parametrize(
    "warm", [_warm_empty_cache, _warm_nonempty_cache], ids=["empty-cache", "warm-cache"],
)
def test_warm_cache_symlink_after_lstat_is_fatal(isolated, monkeypatch, warm):
    """A symlink swapped in after lstat (O_NOFOLLOW -> ELOOP) must be fatal."""
    import terminal_backends.env_passthrough as ep

    marker = _marker_for(isolated)
    warm(ep, marker)
    key = ep._delegated_home_key()
    cached = set(ep._delegated_captured_by_home[key])
    signature = ep._capture_signature.get(key)

    state = _swap_marker_at_open(
        ep, monkeypatch, marker,
        lambda path: path.symlink_to(isolated / "absent-target.json"),
    )
    _assert_trust_violation_is_fatal(ep)

    assert state["swapped"] is True
    assert marker.is_symlink()
    assert ep._delegated_captured_by_home.get(key) == cached
    assert ep._capture_signature.get(key) == signature


def test_warm_cache_fifo_after_lstat_fails_fast(isolated, monkeypatch):
    """A FIFO swapped in after lstat must be rejected, not block the open."""
    import terminal_backends.env_passthrough as ep

    marker = _marker_for(isolated)
    _warm_nonempty_cache(ep, marker)
    key = ep._delegated_home_key()
    cached = set(ep._delegated_captured_by_home[key])

    state = _swap_marker_at_open(
        ep, monkeypatch, marker, lambda path: os.mkfifo(path, 0o600),
    )
    with _deadline(10):
        _assert_trust_violation_is_fatal(ep)

    assert state["swapped"] is True
    assert stat.S_ISFIFO(os.lstat(marker).st_mode)
    assert ep._delegated_captured_by_home.get(key) == cached
