"""Published legacy plugin imports resolve to the relocated implementations at runtime."""

import subprocess
import sys
import textwrap

from tests.fixtures.child_env import hermes_child_env


def test_public_approval_thread_and_environment_imports_survive_relocation(tmp_path):
    result = subprocess.run(
        [sys.executable, "-c", textwrap.dedent("""
            from tools.approval import (
                is_approval_bypass_active, request_tool_approval, check_all_command_guards,
            )
            from approval import gate
            from tools.thread_context import propagate_context_to_thread
            from tools.context import propagate_context_to_thread as current_propagate
            from tools import env_passthrough
            from terminal_backends.env_passthrough import register_env_passthrough

            assert is_approval_bypass_active is gate.is_approval_bypass_active
            assert request_tool_approval is gate.request_tool_approval
            assert check_all_command_guards is gate.check_all_command_guards
            assert propagate_context_to_thread is current_propagate
            assert env_passthrough.register_env_passthrough is register_env_passthrough
        """)],
        env=hermes_child_env(
            {"PATH", "HOME", "TMPDIR"}, HERMES_HOME=str(tmp_path), PYTHONDONTWRITEBYTECODE="1",
        ),
        capture_output=True, text=True, timeout=30, check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
