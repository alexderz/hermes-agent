"""SSH-only agent machines: probe them without pretending they are remote Hermes gateways.

An SSH row saved with ``agentExec`` and no remote Hermes path/profile is used as a
remote shell by the agent, not as a remote Hermes gateway. :func:`probe_ssh_agent`
runs :func:`hermes_cli.machines_cmd.probe_ssh_machine` (one non-interactive SSH
exec) and caches what it found per connection, invalidated when the entry changes.

The cache also carries the terminal ``hermes-not-found`` failure recorded by
:mod:`hermes_cli.gateway_connections_ssh`: a remote Hermes entry that answered
"no hermes executable" is not redialed every poll until something changes or a
five-minute TTL elapses.
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass

from hermes_cli import gateway_connections as store

logger = logging.getLogger(__name__)

REACHABLE_TTL_S = 60.0
UNREACHABLE_TTL_S = 30.0
HERMES_NOT_FOUND_TTL_S = 300.0

__all__ = [
    "HERMES_NOT_FOUND_TTL_S",
    "REACHABLE_TTL_S",
    "UNREACHABLE_TTL_S",
    "SshAgentProbeResult",
    "cached_hermes_not_found",
    "cached_probe",
    "cached_ssh_only",
    "clear_all_state",
    "clear_connection_state",
    "entry_fingerprint",
    "is_ssh_agent_candidate",
    "mark_hermes_not_found",
    "probe_ssh_agent",
    "public_probe_error",
]


@dataclass(frozen=True)
class SshAgentProbeResult:
    mode: str
    reachable: bool
    hermes_installed: bool
    hostname: str | None = None
    os: str | None = None
    arch: str | None = None
    error_kind: str | None = None
    error: str | None = None
    probed_at: float = 0.0


@dataclass(frozen=True)
class _ProbeEntry:
    fingerprint: tuple
    result: SshAgentProbeResult
    expires_at: float


@dataclass(frozen=True)
class _NotFoundEntry:
    fingerprint: tuple
    expires_at: float


_lock = threading.Lock()
_locks: dict[str, threading.Lock] = {}
_probes: dict[str, _ProbeEntry] = {}
_not_found: dict[str, _NotFoundEntry] = {}
# Bumped whenever cached state is cleared, so an in-flight probe that started before the
# invalidation cannot repopulate the cache with its stale result.
_global_generation = 0
_generations: dict[str, int] = {}

_ERROR_MESSAGES: dict[str, str] = {
    "auth-failed": (
        "SSH authentication failed. Check the SSH key or ssh-agent setup, then retry."
    ),
    "host-key-changed": (
        "The host key has changed since the last connection. Verify the change, then connect again."
    ),
    "host-key-untrusted": (
        "The host key is not trusted yet. Connect once in a terminal to trust it, then retry."
    ),
    "unreachable": "Could not reach the host over SSH. Check the host, port, and network.",
    "timeout": "The SSH connection timed out. The host may be unreachable or blocked.",
    "interactive-auth": (
        "The host requires an interactive browser sign-in. Complete it in a terminal, then retry."
    ),
    "unsupported-platform": "This platform does not support the SSH tunnel Hermes needs.",
    "windows-mux-required": "SSH connections need OpenSSH ControlMaster, which Windows does not support.",
    "bad-host": "The saved SSH host is not valid. Check the connection settings.",
    "bad-key": "The saved SSH key is not usable. Check the connection settings.",
    "no-ssh": "The OpenSSH client (ssh) is not installed on the gateway host.",
    "hermes-not-found": "Hermes is not installed on the remote host (no hermes executable found).",
    "ready-timeout": "The remote Hermes serve did not become ready in time.",
    "credential": "The remote gateway refused the saved credential.",
    "unknown": "SSH probe failed.",
}


def public_probe_error(error_kind: object) -> tuple[str, str]:
    """A concise browser-safe ``(error_kind, message)`` for a failed probe.

    The raw SSH stderr (local key paths, known_hosts paths, remote banners) is never echoed.
    """
    kind = str(error_kind or "").strip() or "unknown"
    return kind, _ERROR_MESSAGES.get(kind, _ERROR_MESSAGES["unknown"])


def is_ssh_agent_candidate(entry: dict) -> bool:
    """True for an SSH row meant for agent tools only (no remote Hermes gateway)."""
    return (
        entry.get("kind") == "ssh"
        and entry.get("agentExec") is True
        and not str(entry.get("remoteHermesPath") or "").strip()
        and not str(entry.get("remoteProfile") or "").strip()
    )


def entry_fingerprint(entry: dict) -> tuple:
    """Everything about an SSH row that can change what a probe or tunnel means."""
    return (
        str(entry.get("host") or ""),
        str(entry.get("user") or ""),
        str(entry.get("port") or 22),
        str(entry.get("keyPath") or ""),
        str(entry.get("remoteHermesPath") or ""),
        str(entry.get("remoteProfile") or ""),
        entry.get("agentExec") is True,
    )


def _connection_lock(connection_id: str) -> threading.Lock:
    with _lock:
        return _locks.setdefault(connection_id, threading.Lock())


def _ok_result(res: dict) -> SshAgentProbeResult:
    installed = res.get("hermes_installed") is True
    return SshAgentProbeResult(
        mode="gateway" if installed else "ssh-only",
        reachable=True,
        hermes_installed=installed,
        hostname=res.get("hostname") or None,
        os=res.get("os") or None,
        arch=res.get("arch") or None,
        probed_at=time.time(),
    )


def _failed_result(res: dict) -> SshAgentProbeResult:
    kind, message = public_probe_error(res.get("error_kind"))
    return SshAgentProbeResult(
        mode="ssh-only",
        reachable=False,
        hermes_installed=False,
        error_kind=kind,
        error=message,
        probed_at=time.time(),
    )


def _run_probe(entry: dict) -> dict:
    from hermes_cli import machines_cmd

    try:
        return machines_cmd.probe_ssh_machine(entry)
    except Exception as exc:  # health: allow BLE001 -- a probe must answer, not fail the request
        logger.debug("SSH agent probe raised %s", type(exc).__name__)
        return {"ok": False, "error_kind": "unknown", "error": "SSH probe failed."}


def _save_facts(entry: dict, res: dict) -> None:
    if res.get("ok") is not True or not res.get("os"):
        return
    try:
        store.save_machine_facts(entry, res.get("facts") or {})
    except (store.ConnectionStoreBusy, store.ConnectionStoreError, OSError) as exc:
        logger.debug("Could not save SSH machine facts: %s", type(exc).__name__)


def probe_ssh_agent(entry: dict, *, force: bool = False) -> SshAgentProbeResult:
    """Probe *entry* (cached unless *force*) and return its SSH-only/gateway facts."""
    connection_id = str(entry.get("id") or "")
    if not connection_id:
        return _probe_and_store(entry)
    with _connection_lock(connection_id):
        fingerprint = entry_fingerprint(entry)
        cached = _cached_valid_probe(connection_id, fingerprint)
        if cached is not None and not force:
            return cached.result
        with _lock:
            generations = (_global_generation, _generations.get(connection_id, 0))
        outcome = _probe_and_store(entry)
        _store_probe(connection_id, fingerprint, outcome, generations)
        return outcome


def _cached_valid_probe(connection_id: str, fingerprint: tuple) -> _ProbeEntry | None:
    with _lock:
        cached = _probes.get(connection_id)
        if cached is None or cached.fingerprint != fingerprint:
            return None
        if cached.expires_at <= time.monotonic():
            _probes.pop(connection_id, None)
            return None
        return cached


def _probe_and_store(entry: dict) -> SshAgentProbeResult:
    res = _run_probe(entry)
    if res.get("ok") is True:
        result = _ok_result(res)
        _save_facts(entry, res)
        return result
    return _failed_result(res)


def _store_probe(connection_id: str, fingerprint: tuple, result: SshAgentProbeResult,
                 generations: tuple[int, int]) -> None:
    ttl = REACHABLE_TTL_S if result.reachable else UNREACHABLE_TTL_S
    expires_at = time.monotonic() + ttl
    global_gen, conn_gen = generations
    with _lock:
        if (_global_generation != global_gen
                or _generations.get(connection_id, 0) != conn_gen):
            return
        _probes[connection_id] = _ProbeEntry(fingerprint, result, expires_at)
        if result.reachable and result.hermes_installed:
            _not_found.pop(connection_id, None)


def cached_probe(entry: dict) -> SshAgentProbeResult | None:
    """The unexpired cached probe for *entry*, or None (never spawns SSH)."""
    connection_id = str(entry.get("id") or "")
    if not connection_id:
        return None
    cached = _cached_valid_probe(connection_id, entry_fingerprint(entry))
    return cached.result if cached is not None else None


def cached_ssh_only(entry: dict) -> bool:
    """True when the cached probe says this host answers SSH but has no remote Hermes."""
    result = cached_probe(entry)
    return result is not None and result.reachable and not result.hermes_installed


def cached_hermes_not_found(entry: dict) -> bool:
    """True while *entry* is inside the terminal hermes-not-found negative window."""
    connection_id = str(entry.get("id") or "")
    if not connection_id:
        return False
    with _lock:
        cached = _not_found.get(connection_id)
        if cached is None or cached.fingerprint != entry_fingerprint(entry):
            return False
        if cached.expires_at <= time.monotonic():
            _not_found.pop(connection_id, None)
            return False
        return True


def mark_hermes_not_found(entry: dict) -> None:
    """Remember that *entry* reached SSH but has no remote Hermes executable."""
    connection_id = str(entry.get("id") or "")
    if not connection_id:
        return
    with _lock:
        _not_found[connection_id] = _NotFoundEntry(
            entry_fingerprint(entry), time.monotonic() + HERMES_NOT_FOUND_TTL_S
        )


def clear_connection_state(connection_id: str) -> None:
    """Drop both cached probe facts and any negative hermes-not-found mark."""
    with _lock:
        _probes.pop(connection_id, None)
        _not_found.pop(connection_id, None)
        _generations[connection_id] = _generations.get(connection_id, 0) + 1


def clear_all_state() -> None:
    """Drop every connection's cached state (tests and process shutdown)."""
    global _global_generation
    with _lock:
        _probes.clear()
        _not_found.clear()
        _global_generation += 1
        _generations.clear()
