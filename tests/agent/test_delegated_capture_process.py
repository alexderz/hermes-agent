"""Delegated capture marker IO, kernel lock, and cross-process merge regressions."""
from __future__ import annotations

import os
import stat
from pathlib import Path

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
