"""Remote-machine approval posture and machine-qualified grant keys for :mod:`approval.gate`.

Kept in its own module so ``approval/gate.py`` stays under its line cap. The tool modules
lazily import ``tools.user_device`` (which pulls in the tool registry), so these helpers keep
the imports lazy while the gate imports them at module top.
"""

from approval.detection.patterns import _approval_key_aliases

_APPROVED = {"approved": True, "message": None}


def _current_machine_id():
    try:
        from tools.user_device.binding import current_machine_id  # health: allow PLC0415 -- approval loads before the tool registry
        return current_machine_id()
    except Exception:  # health: allow BLE001 -- an unresolvable machine id means the local host scope
        return None


def _machine_grant_prefix() -> str:
    """``"machine:<id>:"`` on a named SSH machine, else ``"agent:"`` for the local host."""
    machine_id = _current_machine_id()
    return f"machine:{machine_id}:" if machine_id else "agent:"


def _qualify_grant_key(pattern_key: str, *, prefix: str | None = None) -> str:
    """Prefix a pattern key with its machine scope if it is not already qualified."""
    prefix = _machine_grant_prefix() if prefix is None else prefix
    key = str(pattern_key)
    if key.startswith("machine:") or key.startswith("agent:"):
        return key
    return prefix + key


def _qualified_grant_aliases(pattern_key: str, *, prefix: str | None = None) -> list[str]:
    """Every stored-key spelling that matches ``pattern_key`` on the CURRENT machine.

    A remote machine matches ONLY keys prefixed ``machine:<id>:``. The local host matches its
    ``agent:`` keys plus legacy unqualified entries (which can therefore never match a remote)."""
    prefix = _machine_grant_prefix() if prefix is None else prefix
    aliases = _approval_key_aliases(pattern_key)
    keys = [prefix + alias for alias in aliases]
    if prefix == "agent:":
        keys.extend(alias for alias in aliases if not alias.startswith(("machine:", "agent:")))
    return keys


def qualify_permanent_key(pattern_key: str) -> str:
    """``pattern_key`` qualified for the active machine: bare locally, ``machine:<id>:`` remotely."""
    key = str(pattern_key)
    if key.startswith(("machine:", "agent:")):
        return key
    if machine_id := _current_machine_id():
        return f"machine:{machine_id}:{key}"
    return key


def _remote_posture():
    """The active named SSH machine's decoupled approval posture, or None on the local host.

    A machine id that cannot resolve to a valid policy fails closed as ``deny``."""
    machine_id = _current_machine_id()
    if not machine_id:
        return None
    try:
        from tools.user_device.remote_policy import resolve_machine  # health: allow PLC0415 -- approval loads before the tool registry
        policy = resolve_machine(machine_id)
        return (machine_id, policy.approval_mode, bool(policy.allow_yolo_bypass), bool(policy.allow_unattended))
    except Exception:  # health: allow BLE001 -- fail closed: any policy/import error denies the remote machine
        return (machine_id, "deny", False, False)


def _remote_deny(remote, reason: str = "policy denies remote execution") -> dict:
    mid = remote[0] if isinstance(remote, tuple) else str(remote)
    return {
        "approved": False,
        "message": (f"BLOCKED: remote machine '{mid}' {reason}. Do not retry; ask the user to allow it in "
                    "remote-nodes-policy.yaml."),
        "pattern_key": f"remote_deny:{mid}",
        "description": f"Remote machine {mid} {reason}",
    }


def remote_requires_human(remote) -> bool:
    """True when the posture asks a human for every action (independent of unattended permission)."""
    return remote is not None and remote[1] in ("ask_all", "ask_all_writes")


def remote_action_precheck(remote, *, unattended: bool, require_human: bool) -> dict | None:
    """The action-gate result before the normal bypasses on a named machine, else None."""
    if remote is None:
        return None
    if remote[1] == "deny":
        return _remote_deny(remote)
    if unattended and not remote[3]:
        return _remote_deny(remote, "refuses unattended actions (allow_unattended is false)")
    if remote[1] == "off" and not require_human:
        return dict(_APPROVED)
    return None


def remote_shell_precheck(remote, *, unattended: bool, protected_write: str | None) -> dict | None:
    """The shell-gate result before the normal guards on a named machine, else None."""
    if remote is None:
        return None
    if remote[1] == "deny":
        return _remote_deny(remote)
    if unattended and not remote[3]:
        return _remote_deny(remote, "refuses unattended shells (allow_unattended is false)")
    if remote[1] == "off" and not protected_write:
        return dict(_APPROVED)
    return None


def remote_shell_findings(findings: list[tuple[str, str]], remote,
                          protected_write: str | None) -> list[tuple[str, str]]:
    """Prepend the remote-machine and protected-config findings to a shell command's findings."""
    if remote_requires_human(remote) and not findings:
        findings = [("remote_command", f"Remote command on machine {remote[0]}")]
    if protected_write:
        findings = [("protected_config_write",
                     f"Shell write to protected configuration file {protected_write}")] + findings
    return findings


def remote_unattended_block(remote) -> dict | None:
    """Block an unattended call when the machine does not allow unattended runs."""
    if remote is not None and not remote[3]:
        return _remote_deny(remote, "refuses unattended shells (allow_unattended is false)")
    return None


def remote_coalesce_scope() -> str:
    """Suffix that keeps gateway approval coalescing per machine (two hosts never share one card)."""
    machine_id = _current_machine_id()
    return f"machine:{machine_id}:" if machine_id else ""


def remote_description(description: str) -> str:
    """Prefix an approval description with the active named machine, if any."""
    if machine_id := _current_machine_id():
        return f"[machine: {machine_id}] {description}"
    return description
