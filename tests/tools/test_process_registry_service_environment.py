"""The service wrapper preserves the spawn map, not shell-generated environment values."""

import shutil
import subprocess

import pytest

from tools.process_registry_service import _worker_command
from tests.fixtures.child_env import hermes_child_env


@pytest.mark.platforms("posix")
@pytest.mark.parametrize("shell_values", [{}, {"PWD": "/work/with spaces", "SHLVL": "0"}, {"SHLVL": "7"}])
def test_simple_worker_restores_explicit_shell_values(shell_values):
    env = hermes_child_env((), PATH="/usr/bin:/bin", **shell_values)
    binary = shutil.which("env")
    assert binary is not None
    result = subprocess.run(
        ["/bin/sh", "-c", _worker_command(f"{binary} -0", env)],
        env=env, capture_output=True, check=True, timeout=10,
    )
    observed = dict(item.decode().split("=", 1) for item in result.stdout.split(b"\0") if item)
    observed.pop("_", None)
    assert observed == env
