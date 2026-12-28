"""Saved SSH machines the agent may run tools on via ``device="<id>"``.

Authorization is evaluated live on every call against the host-level ``remote-nodes-policy.yaml``
intersected with the calling profile's narrowing and the ambient :class:`RemoteNodeScope`
(``tools.user_device.remote_policy``). The shared machine registry
(``hermes_cli.gateway_connections``) supplies labels, descriptions and measured facts; a machine
the policy does not pin — or that the caller scope may not touch — is never exposed.
"""
from __future__ import annotations

import logging
from typing import Any, Mapping, Optional

from agent.memory_provider import spawn_context_thread
from hermes_cli.gateway_connections import find_connection, read_registry
from hermes_cli.gateway_connections_normalize import RESERVED_DEVICE_NAMES
from hermes_cli.gateway_connections_ssh_transport import SshReachError, validate_key_path, validate_ssh_target
from hermes_cli.machine_facts import normalize_description, normalize_facts
from tools.user_device.remote_policy import (
    MachinePolicy, RemoteNodePolicyError, effective_access, resolve_machine)

logger = logging.getLogger(__name__)


def _machine_entry(entry: Mapping[str, Any], policy: MachinePolicy) -> Optional[dict[str, Any]]:
    if entry.get("kind") != "ssh" or entry.get("agentExec") is not True:
        return None
    mid = str(entry.get("id") or "").strip()
    host = str(entry.get("host") or "").strip()
    if not mid or not host or mid in RESERVED_DEVICE_NAMES or mid != policy.machine_id:
        return None
    user = str(entry.get("user") or "").strip()
    port = int(entry.get("port") or 22)
    # The host policy pins the full tuple; a registry row drifting from it fails closed.
    if host.lower() != policy.host.lower() or (user and user != policy.user) or port != policy.port:
        logger.warning("Skipping SSH machine %r: registry tuple differs from pinned policy", mid)
        return None
    key_path = str(entry.get("keyPath") or "").strip()
    if key_path and key_path != policy.identity_file:
        logger.warning("Skipping SSH machine %r: registry key differs from pinned policy", mid)
        return None
    try:
        validate_ssh_target(host, user, port)
        if key_path:
            validate_key_path(key_path)
    except SshReachError as exc:
        logger.warning("Skipping unsafe SSH machine %r: %s", mid, exc)
        return None
    label = " ".join(str(entry.get("label") or mid).split()) or mid
    return {
        "id": mid, "label": label, "host": policy.host, "user": policy.user, "port": policy.port,
        "key_path": policy.identity_file, "identity_file": policy.identity_file,
        "known_hosts_file": policy.known_hosts_file, "host_key_policy": policy.host_key_policy,
        "allow_tofu": policy.allow_tofu, "kind": policy.kind, "trust_tier": policy.trust_tier,
        "approval_mode": policy.approval_mode, "allow_yolo_bypass": policy.allow_yolo_bypass,
        "allow_unattended": policy.allow_unattended,
        "description": normalize_description(entry.get("description")),
        "facts": normalize_facts(entry.get("facts")),
    }


def list_agent_machines() -> tuple[dict[str, Any], ...]:
    """Machines the active profile + caller scope may use right now, sorted by id."""
    try:
        access = effective_access()
    except Exception:
        logger.debug("Could not evaluate remote nodes access", exc_info=True)
        return ()
    if not access.enabled or not access.allowed_machines:
        return ()
    try:
        registry = read_registry()
    except Exception:
        logger.debug("Could not read saved machines for agent device list", exc_info=True)
        return ()
    allowed = access.allowed_machines
    rows = []
    for entry in registry.get("connections") or ():
        if not isinstance(entry, Mapping):
            continue
        mid = str(entry.get("id") or "").strip()
        if mid not in allowed:
            continue
        try:
            policy = resolve_machine(mid)
        except RemoteNodePolicyError as exc:
            logger.debug("Skipping machine %r: %s", mid, exc)
            continue
        item = _machine_entry(entry, policy)
        if item is not None:
            rows.append(item)
    rows.sort(key=lambda item: item["id"])
    return tuple(rows)


def agent_machines(agent: Any) -> tuple[dict[str, Any], ...]:
    """The enabled SSH machines *agent* was built with, pinned on first read."""
    if "agent_machines" not in getattr(agent, "__dict__", {}):
        machines = list_agent_machines()
        try:
            agent.agent_machines = machines
        except AttributeError:
            return machines
    raw = getattr(agent, "agent_machines", ())
    return tuple(raw) if isinstance(raw, (list, tuple)) else ()


def find_agent_machine(device_id: str) -> Optional[dict[str, Any]]:
    """The currently allowed SSH machine matching *device_id*, else None (live policy)."""
    return resolve_agent_machine(device_id)


def resolve_agent_machine(device_id: str) -> Optional[dict[str, Any]]:
    """Resolve *device_id* live: host policy ∩ profile narrowing ∩ ambient scope."""
    try:
        policy = resolve_machine(device_id)
        registry = read_registry()
    except Exception:  # health: allow BLE001 -- an unresolvable machine is never exposed
        return None
    for entry in registry.get("connections") or ():
        if isinstance(entry, Mapping) and str(entry.get("id") or "").strip() == policy.machine_id:
            return _machine_entry(entry, policy)
    return None


def machine_target(machine: Mapping[str, Any]) -> str:
    """Human-readable ``[user@]host[:port]`` summary for *machine*."""
    host = str(machine.get("host") or "")
    user = str(machine.get("user") or "")
    port = int(machine.get("port") or 22)
    base = f"{user}@{host}" if user else host
    return f"{base}:{port}" if port != 22 else base


_measured: set[str] = set()
_NO_AUTO_PROBE_TIERS = frozenset({"untrusted", "ephemeral_cloud"})


def measure_new_machine(machine: Mapping[str, Any]) -> None:
    """Measure a machine saved without a probe once it has answered a tool call, so the next chat
    knows its hardware. Never auto-probes ``untrusted`` / ``ephemeral_cloud`` machines (operator
    runs ``hermes machines test`` explicitly). In the background, at most once per process."""
    if machine.get("trust_tier") in _NO_AUTO_PROBE_TIERS:
        return
    if machine.get("facts") or machine["id"] in _measured:
        return
    _measured.add(machine["id"])

    def run() -> None:
        from hermes_cli.machines_cmd import probe_and_save_facts  # health: allow PLC0415 -- the CLI module imports machine_target from here
        try:
            if entry := find_connection(machine["id"]):
                probe_and_save_facts(entry)
        except Exception:
            logger.warning("Could not measure SSH machine %r; run `hermes machines test %s`",
                           machine["id"], machine["id"], exc_info=True)

    spawn_context_thread(run, name="measure-machine").start()


def ssh_machine_overrides(machine: Mapping[str, Any]) -> dict[str, Any]:
    """Per-task terminal overrides that bind a task to *machine* over SSH without syncing local Hermes state."""
    return {
        "env_type": "ssh",
        "ssh_host": str(machine["host"]),
        "ssh_user": str(machine.get("user") or ""),
        "ssh_port": int(machine.get("port") or 22),
        "ssh_key": str(machine.get("key_path") or ""),
        "ssh_sync_files": False,
        "ssh_passthrough_env": False,
        "ssh_persistent": False,
        "ssh_allow_empty_user": True,
        "ssh_known_hosts_file": str(machine.get("known_hosts_file") or ""),
        "ssh_host_key_policy": str(machine.get("host_key_policy") or "pinned"),
        "ssh_allow_tofu": bool(machine.get("allow_tofu")),
    }
