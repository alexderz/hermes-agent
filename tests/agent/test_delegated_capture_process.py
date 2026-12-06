"""Delegated capture marker IO, kernel lock, and cross-process merge regressions."""
from __future__ import annotations

import json
import os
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
