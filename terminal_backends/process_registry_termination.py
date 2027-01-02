"""Process-tree termination and post-kill survivor verification for ProcessRegistry."""

import logging
import os
import shlex
import signal
import subprocess
import time
from contextlib import suppress
from typing import TYPE_CHECKING, List, Optional

from hermes_cli._subprocess_compat import windows_hide_flags

if TYPE_CHECKING:
    from terminal_backends.process_registry import ProcessSession

logger = logging.getLogger("terminal_backends.process_registry")


class ProcessTerminationMixin:
    """The subclass supplies ``_host_pid_is_ours``, ``_is_host_pid_alive``,
    ``_detached_host_fate`` and ``_daemon_term_grace_seconds``. See ProcessRegistry."""

    @staticmethod
    def _proc_alive(proc) -> bool:
        """True if a psutil.Process is running and not a zombie (already dead, just unreaped)."""
        try:
            import psutil
            return proc.is_running() and proc.status() != psutil.STATUS_ZOMBIE
        except Exception:
            return False

    @classmethod
    def _terminate_host_pid(cls, pid: int, expected_start: Optional[int] = None) -> None:
        """Terminate a host-visible PID and its descendants.
        ``expected_start`` (kernel start time at spawn) is re-validated first: a mismatch
        or dead PID means the number was recycled onto a stranger and we refuse to touch
        it — a leaked orphan beats tree-killing someone's browser. POSIX: snapshot descendants,
        SIGTERM the parent alone so it can perform an orderly shutdown, then clean up snapshot
        descendants that survive its grace window. Survivors are SIGKILLed after a second
        ``terminal.daemon_term_grace_seconds`` window. Windows:
        ``taskkill /T /F`` (psutil's stale PPID links miss orphans there); ``os.kill``
        is the fallback."""
        from terminal_backends.process_registry import _IS_WINDOWS

        if expected_start is not None and not cls._host_pid_is_ours(pid, expected_start):
            logger.warning(
                "Refusing to terminate host pid %d: start-time mismatch — "
                "PID was recycled onto an unrelated process.", pid)
            return

        def _sigterm_quietly():
            with suppress(OSError, ProcessLookupError, PermissionError):
                os.kill(pid, signal.SIGTERM)
        if _IS_WINDOWS:
            try:
                try:
                    from hermes_platform.resolver.windows_system import system_tool  # health: allow PLC0415 -- a partly updated install may lack it
                    taskkill = system_tool("taskkill")
                except ImportError:  # partly updated install without the resolver: run it by name
                    taskkill = None
                subprocess.run(
                    ["taskkill", "/PID", str(pid), "/T", "/F"], executable=taskkill, capture_output=True, text=True,
                    encoding='utf-8', errors='replace', timeout=10, creationflags=windows_hide_flags(),
                    stdin=subprocess.DEVNULL, check=False)
            except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
                _sigterm_quietly()
            return
        import psutil
        gone = (psutil.NoSuchProcess, psutil.AccessDenied, OSError)
        try:
            parent = psutil.Process(pid)
        except psutil.NoSuchProcess:
            return
        except (OSError, PermissionError):
            _sigterm_quietly()
            return
        # Snapshot before signalling: once the parent exits, psutil can no longer
        # reliably find children that it failed to reap.
        try:
            descendants = parent.children(recursive=True)
        except gone:
            descendants = []

        # Let self-managing parents (notably Chromium/Electron) shut down their
        # tree before touching children. Killing their zygotes first can turn a
        # graceful browser shutdown into a crash dump.
        with suppress(gone):
            parent.terminate()

        grace = cls._daemon_term_grace_seconds()

        def _wait_for_exit(targets) -> None:
            if grace <= 0:
                return
            deadline = time.monotonic() + grace
            while time.monotonic() < deadline and any(cls._proc_alive(p) for p in targets):
                time.sleep(0.05)

        # Preserve descendants during the parent's configured shutdown window.
        _wait_for_exit([parent])

        # The snapshot is an anti-orphan guarantee: only descendants still alive
        # after the parent had its chance are asked to terminate themselves.
        remaining = descendants if grace <= 0 else [
            proc for proc in descendants if cls._proc_alive(proc)
        ]
        for proc in remaining:
            with suppress(gone):
                proc.terminate()

        # Preserve the existing SIGKILL escalation semantics for every owned
        # process that remains after its SIGTERM grace window. The parent is
        # included in case it ignored the first signal.
        targets = [parent, *remaining]
        # Escalate to SIGKILL for anything that ignored SIGTERM within the grace window.
        # ``psutil.wait_procs``' gone/alive partition is deliberately NOT trusted: it
        # reaps via ``Process.wait()`` and mis-partitions across zombie transitions in a
        # parent/child tree, leaving survivors un-killed. Re-probing every target is
        # deterministic.
        if grace <= 0:
            return
        _wait_for_exit(targets)
        # A parent that ignored SIGTERM (the interactive ``bash -lic`` wrapper does) keeps
        # running its script through both grace windows and can spawn children the first
        # snapshot never saw. Re-snapshot while it is still alive: once it is SIGKILLed
        # they reparent to init and nothing can find them again.
        with suppress(gone):
            if cls._proc_alive(parent):
                known = {proc.pid for proc in targets}
                targets.extend(p for p in parent.children(recursive=True) if p.pid not in known)
        for proc in targets:
            with suppress(gone):
                if cls._proc_alive(proc):
                    proc.kill()  # SIGKILL on POSIX
                    logger.info("Escalated to SIGKILL for pid %d (ignored SIGTERM within %.1fs grace)", proc.pid, grace)

    @staticmethod
    def _remote_session_identity(session: "ProcessSession") -> str:
        """Verify a remote (sandbox) PID's identity before signalling.

        Returns ``running`` (exit marker absent, boot_id/start-time/pgid match, pid alive),
        ``gone`` (exited or identity mismatch — never signal), or ``unreachable``."""
        env = getattr(session, "env_ref", None)
        pid = getattr(session, "remote_pid", None) or getattr(session, "pid", None)
        if env is None or not pid:
            return "unknown"
        try:
            pid_int = int(pid)
            pgid_raw = getattr(session, "remote_pgid", None)
            pgid = int(pgid_raw) if pgid_raw else None
        except (TypeError, ValueError):
            return "gone"
        if pid_int <= 0 or (pgid is not None and pgid <= 0):
            return "gone"
        q = shlex.quote
        checks = []
        exit_path = getattr(session, "exit_path", "") or ""
        if exit_path:
            checks.append(f"if [ -e {q(exit_path)} ]; then exit 3; fi;")
        boot = getattr(session, "remote_boot_id", "") or ""
        if boot:
            checks.append("b=$(cat /proc/sys/kernel/random/boot_id 2>/dev/null || true);")
            checks.append("[ -n \"$b\" ] || exit 4;")
            checks.append(f"[ \"$b\" = {q(boot)} ] || exit 4;")
        start = getattr(session, "remote_start_time", "") or ""
        if start:
            # Field 22 is untouched by spaces in ``comm``: strip through the LAST ") " then take field 20.
            checks.append(
                f"st=\"$(awk '{{s=$0; sub(/^.*\\) /, \"\", s); split(s, a, \" \"); print a[20]}}' "
                f"/proc/{pid_int}/stat 2>/dev/null || ps -o lstart= -p {pid_int} 2>/dev/null | tr -d '\\n')\";")
            checks.append("[ -n \"$st\" ] || exit 5;")
            checks.append(f"[ \"$st\" = {q(start)} ] || exit 5;")
        if pgid:
            checks.append(f"pg=$(ps -o pgid= -p {pid_int} 2>/dev/null | tr -d ' ');")
            checks.append("[ -n \"$pg\" ] || exit 6;")
            checks.append(f"[ \"$pg\" = {q(str(pgid))} ] || exit 6;")
        checks.append(f"kill -0 {pid_int} 2>/dev/null || exit 7; exit 0")
        script = " ".join(checks)
        try:
            res = env.execute(script, cwd="/", timeout=5)
        except Exception:  # health: allow BLE001 -- an unreachable backend is reported, never signalled
            return "unreachable"
        rc = res.get("returncode", res.get("exit_code")) if isinstance(res, dict) else getattr(res, "returncode", None)
        if rc == 0:
            return "running"
        if rc in (3, 4, 5, 6, 7):
            return "gone"
        return "unreachable"

    @staticmethod
    def _owner_profile_home(owner_profile_key: str):
        """Resolve a checkpointed ``owner_profile`` home key back to its profile directory."""
        from pathlib import Path  # health: allow PLC0415 -- lazy import avoids a tool-discovery/import cycle

        from hermes_constants import get_hermes_home, hermes_home_key  # health: allow PLC0415 -- lazy import avoids a tool-discovery/import cycle

        if not owner_profile_key:
            return None
        candidates = [Path(get_hermes_home())]
        try:
            from hermes_cli.profiles import _iter_named_profile_dirs  # health: allow PLC0415 -- lazy import avoids a tool-discovery/import cycle
            candidates.extend(_iter_named_profile_dirs())
        except Exception:  # health: allow BLE001 -- only widens the search; a miss fails closed
            logger.debug("named profile scan for remote kill failed", exc_info=True)
        for candidate in candidates:
            try:
                if hermes_home_key(candidate) == owner_profile_key:
                    return Path(candidate)
            except Exception:  # health: allow BLE001 -- an unresolvable candidate is skipped
                continue
        return None

    def _reconnect_remote_env(self, session: "ProcessSession"):
        """Authorize and build a temporary SSHEnvironment for a recovered remote process.

        Returns ``(env, None)`` when authorized, or ``(None, error_result)`` when the owner
        profile's live policy denies the machine, ``ssh -G`` drift is detected, or the pinned
        target cannot be constructed. Never signals anything.
        """
        from tools.user_device.remote_policy import (  # health: allow PLC0415 -- lazy import avoids a tool-discovery/import cycle
            RemoteNodePolicyError, RemoteNodeScope, resolve_machine, resolve_profile_policy,
            verify_ssh_drift)

        def _refused(reason: str) -> tuple[None, dict]:
            return None, {
                "status": "error",
                "error": f"remote kill refused: {reason}",
                "session_id": session.id,
                "process_running": True,
            }

        home = self._owner_profile_home(session.owner_profile)
        if home is None:
            return _refused("owning profile could not be resolved")
        try:
            from hermes_constants import profile_name_for_home  # health: allow PLC0415 -- lazy import avoids a tool-discovery/import cycle
            profile_name = profile_name_for_home(home) or "default"
            access = resolve_profile_policy(profile_name, home)
        except Exception as exc:  # health: allow BLE001 -- fail closed on any policy read error
            return _refused(f"owner policy unavailable ({type(exc).__name__})")
        if not access.enabled or session.machine_id not in access.allowed_machines:
            return _refused(f"machine {session.machine_id!r} is not allowed for its owning profile")
        scope = RemoteNodeScope(
            caller_kind="operator", profile_home=home,
            allowed_machines=frozenset(access.allowed_machines), is_subagent=False)
        try:
            policy = resolve_machine(
                session.machine_id, scope=scope, profile_name=profile_name, profile_home=home)
            verify_ssh_drift(policy.as_mapping())
        except RemoteNodePolicyError as exc:
            return _refused(str(exc))
        except Exception as exc:  # health: allow BLE001 -- verification drift/errors fail closed
            return _refused(f"policy or drift verification failed ({type(exc).__name__})")
        try:
            from terminal_backends.ssh import SSHEnvironment  # health: allow PLC0415 -- lazy import avoids a tool-discovery/import cycle
            env = SSHEnvironment(
                host=policy.host, user=policy.user, port=policy.port, key_path=policy.identity_file,
                cwd="~", timeout=15, sync_files=False, persistent=False, passthrough_env=False,
                host_key_policy=policy.host_key_policy, allow_tofu=policy.allow_tofu,
                known_hosts_file=policy.known_hosts_file,
            )
        except Exception as exc:  # health: allow BLE001 -- connection/setup failure is unreachable, not a kill
            return _refused(f"remote reconnect failed ({type(exc).__name__})")
        return env, None

    def _remote_kill_group(self, session: "ProcessSession") -> str:
        """SIGTERM -> grace -> SIGKILL the remote group; verify exit. ``exited``/``survivor``/``unreachable``."""
        env = getattr(session, "env_ref", None)
        pid = getattr(session, "remote_pid", None) or getattr(session, "pid", None)
        if env is None or not pid:
            return "unreachable"
        pgid = getattr(session, "remote_pgid", None)
        target = f"-{pgid}" if pgid else str(pid)
        grace = max(1, int(self._daemon_term_grace_seconds() or 2))
        q = shlex.quote
        script = (
            f"t={q(target)}; kill -TERM -- \"$t\" 2>/dev/null || kill -TERM {pid} 2>/dev/null; "
            f"i=0; while [ $i -lt {grace * 10} ]; do kill -0 {pid} 2>/dev/null || exit 0; sleep 0.1; i=$((i+1)); done; "
            f"kill -KILL -- \"$t\" 2>/dev/null || kill -KILL {pid} 2>/dev/null; "
            f"sleep 0.2; kill -0 {pid} 2>/dev/null && exit 44; exit 0"
        )
        try:
            res = env.execute(script, cwd="/", timeout=grace + 10)
        except Exception:  # health: allow BLE001 -- an unreachable backend is reported, never signalled
            return "unreachable"
        rc = res.get("returncode", res.get("exit_code")) if isinstance(res, dict) else getattr(res, "returncode", None)
        if rc == 0:
            return "exited"
        if rc == 44:
            return "survivor"
        return "unreachable"

    @staticmethod
    def _live_descendants(pid: int) -> list[int]:
        """PIDs of living non-zombie descendants of host PID ``pid`` (best-effort)."""
        try:
            import psutil
            children = psutil.Process(pid).children(recursive=True)
        except Exception:
            logger.debug("Could not list descendants of pid %s", pid, exc_info=True)
            return []
        return [c.pid for c in children if ProcessTerminationMixin._proc_alive(c)]

    # SIGKILL / taskkill are asynchronous: the kernel needs a scheduling tick to
    # tear the process down and the parent must reap it before poll()/isalive()
    # stop saying "alive". Verifying survivors in that window flagged every
    # escalated kill as incomplete.
    _KILL_SETTLE_SECONDS = 1.0

    def _post_kill_survivors(self, session: "ProcessSession") -> list[int]:
        """Host PIDs still alive once the kill signals have had time to land (#115490).

        Fail-closed: anything unverifiable counts as a survivor, so a kill
        that leaves a live tree can never write a killed receipt. Sandbox
        (env) sessions have no host-visible tree and are unverifiable by
        design — they return no survivors, preserving existing behavior."""
        deadline = time.monotonic() + self._KILL_SETTLE_SECONDS
        while True:
            survivors = self._probe_survivors(session)
            if not survivors or time.monotonic() >= deadline:
                return survivors
            time.sleep(0.05)

    def _probe_survivors(self, session: "ProcessSession") -> list[int]:
        survivors: list[int] = []
        proc = getattr(session, "process", None)
        if proc is not None:
            try:
                root_alive = proc.poll() is None
            except Exception:
                root_alive = True
            if root_alive:
                survivors.append(getattr(proc, "pid", None) or session.pid)
        pty = getattr(session, "_pty", None)
        if pty is not None:
            try:
                pty_alive = bool(pty.isalive())
            except Exception:
                pty_alive = self._is_host_pid_alive(session.pid)
            if pty_alive:
                survivors.append(session.pid)
        if session.pid_scope == "host" and session.pid:
            if self._detached_host_fate(session.pid, session.host_start_time) == "running":
                if session.pid not in survivors:
                    survivors.append(session.pid)
                survivors.extend(
                    pid for pid in self._live_descendants(session.pid)
                    if pid not in survivors)
            # A dead/recycled root has no PID-scope descendants left to find:
            # reparented orphans are outside PID scope (systemd scope stop,
            # issued before this check, covers the cgroup case).
        if getattr(session, "env_ref", None) is not None and (getattr(session, "remote_pid", None) or session.pid):
            # A sandbox/remote process can only be proven dead by asking the far side. An
            # unreachable host is unverifiable: count it as a survivor so a kill never
            # reports a false "killed".
            if not session.exited:
                fate = self._remote_session_identity(session)
                if fate != "gone":
                    pid = getattr(session, "remote_pid", None) or session.pid
                    if pid not in survivors:
                        survivors.append(pid)
        return [pid for pid in survivors if pid]
