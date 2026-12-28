"""Host-level pinned policy, ContextVar caller scope, drift verification and audit log for
Hermes Remote Nodes (Steps 1-2).

The effective policy is a host-level file beside the machine UI-preferences store
(``<host_root>/remote-nodes-policy.yaml``). It fails closed: a missing, malformed or unreadable
file denies every profile, every machine and every scope. A profile's own ``config.yaml``
``remote_nodes:`` block can only narrow the host policy (never widen it or enable it), and
``allowed_machines`` never accepts ``"*"``.

``RemoteNodeScope`` is the central ContextVar every caller (operator turn, subagent, fork, cron,
oneshot) carries; its default value fails closed with an empty machine set so unscoped threads
and unknown caller kinds see zero machines.

This module is a correctness / accidental-leakage guard-rail, not a same-UID OS isolation
boundary (see the design note: profiles share a UID until a later step).
"""
from __future__ import annotations

import contextlib
import contextvars
import hashlib
import json
import logging
import os
import re
import stat
import subprocess
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from agent.redact import redact_sensitive_text
from hermes_cli import ui_preferences
from hermes_cli.config import read_user_config_raw
from hermes_cli.gateway_connections_ssh_transport import (
    SshReachError, build_scrubbed_ssh_env, hardened_ssh_options, resolve_ssh_binary, validate_ssh_target)
from hermes_cli.profiles import current_profile_name
from hermes_constants import get_hermes_home, profile_name_for_home

logger = logging.getLogger(__name__)

POLICY_NAME = "remote-nodes-policy.yaml"
AUDIT_DIR_NAME = "logs"
AUDIT_FILE_NAME = "remote-nodes-audit.jsonl"
TRUST_TIERS = frozenset({"house_compute", "house_workstation", "untrusted", "ephemeral_cloud"})
APPROVAL_MODES = frozenset({"off", "dangerous_only", "ask_all_writes", "ask_all", "deny"})
HOST_KEY_POLICIES = frozenset({"pinned", "ephemeral_pinned", "tofu_once"})
CALLER_KINDS = frozenset({"operator", "subagent", "fork", "cron", "oneshot", "unknown"})
SUPPORTED_KINDS = frozenset({"ssh"})
_RESERVED_MACHINE_IDS = frozenset({"", "agent", "local", "self", "user"})


class RemoteNodePolicyError(RuntimeError):
    """The policy, scope or resolved target refused a remote-node action (fail closed)."""


@dataclass(frozen=True)
class ProfilePolicy:
    name: str
    enabled: bool = False
    allowed_machines: frozenset[str] = frozenset()
    subagents_inherit: bool = False


@dataclass(frozen=True)
class MachinePolicy:
    machine_id: str
    kind: str
    trust_tier: str
    approval_mode: str
    allow_yolo_bypass: bool
    allow_unattended: bool
    host: str
    port: int
    user: str
    identity_file: str
    host_key_policy: str
    known_hosts_file: str
    allow_tofu: bool

    def as_mapping(self) -> dict:
        return {
            "id": self.machine_id, "machine_id": self.machine_id, "kind": self.kind,
            "trust_tier": self.trust_tier, "approval_mode": self.approval_mode,
            "allow_yolo_bypass": self.allow_yolo_bypass, "allow_unattended": self.allow_unattended,
            "host": self.host, "port": self.port, "user": self.user,
            "identity_file": self.identity_file, "host_key_policy": self.host_key_policy,
            "known_hosts_file": self.known_hosts_file, "allow_tofu": self.allow_tofu,
        }


@dataclass(frozen=True)
class HostPolicy:
    profiles: Mapping[str, ProfilePolicy] = field(default_factory=dict)
    machines: Mapping[str, MachinePolicy] = field(default_factory=dict)


@dataclass(frozen=True)
class EffectiveAccess:
    profile_name: str
    profile_home: Path
    enabled: bool = False
    allowed_machines: frozenset[str] = frozenset()
    subagents_inherit: bool = False


def _deny_access(profile_name: str = "default", profile_home: Optional[Path] = None) -> EffectiveAccess:
    home = Path(profile_home) if profile_home is not None else _current_home()
    return EffectiveAccess(profile_name=profile_name, profile_home=home)


def _current_home() -> Path:
    return Path(get_hermes_home())


def policy_path(root: Optional[Path] = None) -> Path:
    """Path of the host-level policy file (beside the machine UI-preferences store)."""
    if root is None:
        root = ui_preferences.store_path().parent
    return Path(root) / POLICY_NAME


def _as_bool(value: object, field_name: str, *, default: Optional[bool] = None) -> bool:
    if value is None and default is not None:
        return default
    if type(value) is not bool:
        raise RemoteNodePolicyError(f"{field_name} must be a boolean")
    return value


def _no_wildcard(values: Iterable[str], field_name: str) -> frozenset[str]:
    out = set()
    for value in values:
        if not isinstance(value, str) or not value.strip():
            raise RemoteNodePolicyError(f"{field_name} entries must be non-empty strings")
        if value.strip() == "*":
            raise RemoteNodePolicyError(f"{field_name} must not contain '*' (explicit IDs only)")
        out.add(value.strip())
    return frozenset(out)


def _parse_profile_entry(name: str, raw: object) -> ProfilePolicy:
    if not isinstance(name, str) or not name.strip():
        raise RemoteNodePolicyError("profile names must be non-empty strings")
    if not isinstance(raw, Mapping):
        raise RemoteNodePolicyError(f"profiles.{name} must be a mapping")
    enabled = _as_bool(raw.get("enabled"), f"profiles.{name}.enabled", default=False)
    allowed_raw = raw.get("allowed_machines")
    if allowed_raw is None:
        allowed = frozenset()
    elif isinstance(allowed_raw, list):
        allowed = _no_wildcard(allowed_raw, f"profiles.{name}.allowed_machines")
    else:
        raise RemoteNodePolicyError(f"profiles.{name}.allowed_machines must be a list")
    subagents = _as_bool(raw.get("subagents_inherit"), f"profiles.{name}.subagents_inherit", default=False)
    return ProfilePolicy(name=name, enabled=enabled, allowed_machines=allowed, subagents_inherit=subagents)


def _valid_path_text(value: object, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise RemoteNodePolicyError(f"{field_name} must be a non-empty string")
    text = value.strip()
    if text.startswith("-") or any(c.isspace() or ord(c) < 0x20 or ord(c) == 0x7f for c in text):
        raise RemoteNodePolicyError(f"{field_name} contains whitespace, control characters, or a leading dash")
    return text


def _parse_machine_entry(machine_id: str, raw: object) -> MachinePolicy:
    if not isinstance(machine_id, str) or not machine_id.strip() or machine_id.strip() in _RESERVED_MACHINE_IDS:
        raise RemoteNodePolicyError(f"invalid machine id: {machine_id!r}")
    if not isinstance(raw, Mapping):
        raise RemoteNodePolicyError(f"machines.{machine_id} must be a mapping")
    kind = raw.get("kind")
    if kind not in SUPPORTED_KINDS:
        raise RemoteNodePolicyError(f"machines.{machine_id}.kind {kind!r} is not supported (only 'ssh')")
    trust_tier = raw.get("trust_tier")
    if trust_tier not in TRUST_TIERS:
        raise RemoteNodePolicyError(f"machines.{machine_id}.trust_tier {trust_tier!r} is invalid")
    approval_mode = raw.get("approval_mode", "ask_all")
    # YAML 1.1 parses an unquoted ``off`` as boolean False (same as approvals.mode in config.yaml).
    if approval_mode is False:
        approval_mode = "off"
    if approval_mode not in APPROVAL_MODES:
        raise RemoteNodePolicyError(f"machines.{machine_id}.approval_mode {approval_mode!r} is invalid")
    allow_yolo = _as_bool(raw.get("allow_yolo_bypass"), f"machines.{machine_id}.allow_yolo_bypass", default=False)
    allow_unattended = _as_bool(raw.get("allow_unattended"), f"machines.{machine_id}.allow_unattended",
                                default=False)
    host_path = _valid_path_text(raw.get("host"), f"machines.{machine_id}.host")
    user = _valid_path_text(raw.get("user"), f"machines.{machine_id}.user")
    port = raw.get("port", 22)
    if type(port) is not int or not 1 <= port <= 65535:
        raise RemoteNodePolicyError(f"machines.{machine_id}.port {port!r} is invalid (must be 1-65535)")
    try:
        validate_ssh_target(host_path, user, port)
    except SshReachError as exc:
        raise RemoteNodePolicyError(f"machines.{machine_id} target is unsafe: {exc}") from exc
    identity_file = _valid_path_text(raw.get("identity_file"), f"machines.{machine_id}.identity_file")
    host_key_policy = raw.get("host_key_policy", "pinned")
    if host_key_policy not in HOST_KEY_POLICIES:
        raise RemoteNodePolicyError(f"machines.{machine_id}.host_key_policy {host_key_policy!r} is invalid")
    known_hosts_file = _valid_path_text(raw.get("known_hosts_file"), f"machines.{machine_id}.known_hosts_file")
    allow_tofu = _as_bool(raw.get("allow_tofu"), f"machines.{machine_id}.allow_tofu", default=False)
    if allow_tofu and host_key_policy != "tofu_once":
        raise RemoteNodePolicyError(f"machines.{machine_id}.allow_tofu is only valid with host_key_policy='tofu_once'")
    if host_key_policy == "tofu_once" and not allow_tofu:
        raise RemoteNodePolicyError(
            f"machines.{machine_id} host_key_policy='tofu_once' requires explicit allow_tofu: true")
    return MachinePolicy(
        machine_id=machine_id.strip(), kind=kind, trust_tier=trust_tier, approval_mode=approval_mode,
        allow_yolo_bypass=allow_yolo, allow_unattended=allow_unattended, host=host_path, port=port,
        user=user, identity_file=identity_file, host_key_policy=host_key_policy,
        known_hosts_file=known_hosts_file, allow_tofu=allow_tofu,
    )


def load_host_policy(root: Optional[Path] = None) -> HostPolicy:
    """Load **and validate** the host-level policy; fail closed (empty) on any error.

    Missing, malformed or unreadable files deny every profile and machine. Individual malformed
    profile/machine entries are dropped (fail closed for that entry) without granting anything.
    """
    path = policy_path(root)
    try:
        import yaml  # health: allow PLC0415 -- lazy import keeps this module import-light

        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(str(path), flags)
        try:
            handle = os.fdopen(fd, "r", encoding="utf-8-sig")
        except Exception:
            with contextlib.suppress(OSError):
                os.close(fd)
            raise
        with handle:
            raw = yaml.safe_load(handle)
    except FileNotFoundError:
        return HostPolicy()
    except Exception as exc:  # health: allow BLE001 -- fail closed: any policy read/parse error denies every profile and machine
        logger.warning("Remote nodes policy unavailable at %s (failing closed): %s", path, exc)
        return HostPolicy()
    if not isinstance(raw, Mapping):
        return HostPolicy()
    version = raw.get("version")
    if version != 1:
        logger.warning("Remote nodes policy has unsupported version %r (failing closed)", version)
        return HostPolicy()
    profiles: dict[str, ProfilePolicy] = {}
    raw_profiles = raw.get("profiles")
    if isinstance(raw_profiles, Mapping):
        for name, entry in raw_profiles.items():
            try:
                parsed = _parse_profile_entry(name, entry)
            except RemoteNodePolicyError as exc:
                logger.warning("Rejecting remote nodes profile entry %r: %s", name, exc)
                continue
            profiles[parsed.name] = parsed
    machines: dict[str, MachinePolicy] = {}
    raw_machines = raw.get("machines")
    if isinstance(raw_machines, Mapping):
        for machine_id, entry in raw_machines.items():
            try:
                parsed_machine = _parse_machine_entry(machine_id, entry)
            except RemoteNodePolicyError as exc:
                logger.warning("Rejecting remote nodes machine entry %r: %s", machine_id, exc)
                continue
            machines[parsed_machine.machine_id] = parsed_machine
    return HostPolicy(profiles=profiles, machines=machines)


def _profile_identity(profile_name: Optional[str] = None, profile_home: Optional[Path] = None) -> tuple[str, Path]:
    home = Path(profile_home) if profile_home is not None else _current_home()
    if profile_name is None:
        profile_name = current_profile_name(None) or profile_name_for_home(home) or "default"
    return str(profile_name), home


def _read_profile_narrowing(profile_home: Path) -> Optional[Mapping]:
    """The profile's own ``config.yaml`` ``remote_nodes:`` block, or None when absent.

    Raises :class:`RemoteNodePolicyError` when the block is present but malformed so the caller
    fails closed. An unreadable/corrupt config also fails closed.
    """
    config_path = profile_home / "config.yaml"
    if not config_path.exists():
        return None
    try:
        cfg = read_user_config_raw(config_path)
    except Exception as exc:
        raise RemoteNodePolicyError(f"profile config remote_nodes block is unreadable: {exc}") from exc
    if not isinstance(cfg, Mapping):
        raise RemoteNodePolicyError("profile config is unreadable")
    block = cfg.get("remote_nodes")
    if block is None:
        return None
    if not isinstance(block, Mapping):
        raise RemoteNodePolicyError("profile remote_nodes block must be a mapping")
    return block


def resolve_profile_policy(profile_name: Optional[str] = None, profile_home: Optional[Path] = None, *,
                           root: Optional[Path] = None) -> EffectiveAccess:
    """Live effective access for *profile_name*: host policy ∩ profile narrowing (narrow only)."""
    name, home = _profile_identity(profile_name, profile_home)
    try:
        host = load_host_policy(root)
    except Exception:  # health: allow BLE001 -- fail closed: an unreadable policy denies the profile
        return _deny_access(name, home)
    host_entry = host.profiles.get(name)
    if host_entry is None or not host_entry.enabled:
        return _deny_access(name, home)
    host_allowed = set(host_entry.allowed_machines)
    host_subagents = host_entry.subagents_inherit
    try:
        narrowing = _read_profile_narrowing(home)
    except RemoteNodePolicyError as exc:
        logger.warning("Profile %s remote_nodes config rejected (failing closed): %s", name, exc)
        return _deny_access(name, home)
    if narrowing is None:
        enabled, allowed, subagents = True, host_allowed, host_subagents
    else:
        try:
            p_enabled = _as_bool(narrowing.get("enabled"), "remote_nodes.enabled", default=True)
            p_allowed_raw = narrowing.get("allowed_machines")
            if p_allowed_raw is None:
                p_allowed = None
            elif isinstance(p_allowed_raw, list):
                p_allowed = set(_no_wildcard(p_allowed_raw, "remote_nodes.allowed_machines"))
            else:
                raise RemoteNodePolicyError("remote_nodes.allowed_machines must be a list")
            p_subagents = _as_bool(narrowing.get("subagents_inherit"), "remote_nodes.subagents_inherit",
                                   default=host_subagents)
        except RemoteNodePolicyError as exc:
            logger.warning("Profile %s remote_nodes narrowing rejected (failing closed): %s", name, exc)
            return _deny_access(name, home)
        enabled = bool(p_enabled)
        allowed = host_allowed & p_allowed if p_allowed is not None else set(host_allowed)
        subagents = bool(host_subagents and p_subagents)
    if not enabled:
        return _deny_access(name, home)
    usable = {mid for mid in allowed if mid in host.machines}
    return EffectiveAccess(profile_name=name, profile_home=home, enabled=True,
                           allowed_machines=frozenset(usable), subagents_inherit=bool(subagents))


def _validate_known_hosts_file(raw_path: str, host_key_policy: str, profile_home: Path) -> str:
    """Validate the pinned known_hosts path: no whitespace/control, real file, never a symlink.

    For ``ephemeral_pinned`` the path must live strictly inside
    ``<profile_home>/run/remote-nodes/known_hosts/``.
    """
    text = _valid_path_text(raw_path, "known_hosts_file")
    expanded = os.path.expanduser(text)
    if host_key_policy == "ephemeral_pinned":
        base = os.path.abspath(str(Path(profile_home) / "run" / "remote-nodes" / "known_hosts"))
        candidate = os.path.abspath(expanded)
        if os.path.commonpath([base, candidate]) != base or candidate == base:
            raise RemoteNodePolicyError(
                "ephemeral_pinned known_hosts_file must live inside the profile's run/remote-nodes/known_hosts dir")
        real_base = os.path.realpath(base)
        real_candidate = os.path.realpath(candidate)
        if os.path.commonpath([real_base, real_candidate]) != real_base or real_candidate == real_base:
            raise RemoteNodePolicyError("ephemeral_pinned known_hosts_file escapes its profile directory")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(expanded, flags)
    except OSError as exc:
        raise RemoteNodePolicyError(f"known_hosts_file is unreadable or is a symlink: {exc}") from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise RemoteNodePolicyError("known_hosts_file is not a regular file")
        if st.st_mode & 0o077:
            raise RemoteNodePolicyError("known_hosts_file must not be group/world accessible")
    finally:
        os.close(fd)
    return expanded


def resolve_machine(machine_id: str, *, scope: Optional["RemoteNodeScope"] = None, root: Optional[Path] = None,
                    profile_name: Optional[str] = None, profile_home: Optional[Path] = None) -> MachinePolicy:
    """Resolve *machine_id* under the live host policy ∩ profile narrowing ∩ caller scope.

    Raises :class:`RemoteNodePolicyError` on any denial or invalid pinned entry.
    """
    if not isinstance(machine_id, str) or not machine_id.strip() or machine_id.strip() in _RESERVED_MACHINE_IDS:
        raise RemoteNodePolicyError(f"Remote machine id {machine_id!r} is not allowed.")
    mid = machine_id.strip()
    scope = scope if scope is not None else current_remote_node_scope()
    if profile_home is None:
        profile_home = scope.profile_home or _current_home()
    _, home = _profile_identity(profile_name, profile_home)
    access = effective_access(scope, root=root, profile_name=profile_name, profile_home=home)
    if not access.enabled:
        raise RemoteNodePolicyError(f"Remote nodes are disabled for profile {access.profile_name!r}.")
    if mid not in access.allowed_machines:
        raise RemoteNodePolicyError(f"Remote machine {mid!r} is not allowed for profile {access.profile_name!r}.")
    host = load_host_policy(root)
    policy = host.machines.get(mid)
    if policy is None:
        raise RemoteNodePolicyError(f"Remote machine {mid!r} is not pinned in the host policy.")
    if policy.kind != "ssh":
        raise RemoteNodePolicyError(f"Remote machine {mid!r} kind {policy.kind!r} is not supported.")
    _validate_known_hosts_file(policy.known_hosts_file, policy.host_key_policy, home)
    return policy


# ---------------------------------------------------------------------------
# ContextVar caller scope
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class RemoteNodeScope:
    """Who is calling, for which profile home, and which machines they may touch.

    The default fails closed: unknown caller kind and zero allowed machines.
    """
    caller_kind: str = "unknown"
    profile_home: Optional[Path] = None
    allowed_machines: frozenset[str] = frozenset()
    is_subagent: bool = True


_DEFAULT_SCOPE = RemoteNodeScope()
_SCOPE: contextvars.ContextVar[RemoteNodeScope] = contextvars.ContextVar(
    "remote_node_scope", default=_DEFAULT_SCOPE)


def current_remote_node_scope() -> RemoteNodeScope:
    return _SCOPE.get()


def is_subagent_context(caller_kind: Optional[str] = None, scope: Optional[RemoteNodeScope] = None) -> bool:
    """Fail-closed predicate: only an explicit ``operator`` caller is not a subagent context."""
    kind = caller_kind if caller_kind is not None else (scope.caller_kind if scope is not None
                                                       else current_remote_node_scope().caller_kind)
    if kind == "operator":
        return False
    return True


def intersect_subagent_machines(parent_allowed: Iterable[str], requested: Optional[Iterable[str]] = None, *,
                                subagents_inherit: bool = False) -> frozenset[str]:
    """Strict parent-subset intersection for a child scope.

    No explicit *requested* subset yields the parent set only when ``subagents_inherit`` is set,
    otherwise the empty set (subagents are default-deny). An explicit request is always narrowed
    to the parent set, and ``"*"`` is refused.
    """
    parent = frozenset(str(m) for m in parent_allowed)
    if requested is None:
        return parent if subagents_inherit else frozenset()
    requested_set = frozenset(_no_wildcard(list(requested), "allowed_machines"))
    return parent & requested_set


@contextlib.contextmanager
def remote_node_scope(*, caller_kind: str = "unknown", profile_home: Optional[Path] = None,
                      allowed_machines: Optional[Iterable[str]] = None,
                      is_subagent: Optional[bool] = None) -> Iterator[RemoteNodeScope]:
    """Bind the ambient :class:`RemoteNodeScope` for this context.

    ``allowed_machines=None`` for an ``operator`` scope means the profile's live policy
    allowlist; every other caller kind defaults to the empty set (fail closed).
    """
    if caller_kind not in CALLER_KINDS:
        caller_kind = "unknown"
    home = Path(profile_home) if profile_home is not None else _current_home()
    if allowed_machines is None:
        if caller_kind == "operator":
            allowed = resolve_profile_policy(profile_home=home).allowed_machines
        else:
            allowed = frozenset()
    else:
        allowed = _no_wildcard(list(allowed_machines), "allowed_machines")
    scope = RemoteNodeScope(
        caller_kind=caller_kind, profile_home=home, allowed_machines=frozenset(allowed),
        is_subagent=is_subagent_context(caller_kind) if is_subagent is None else bool(is_subagent),
    )
    token = _SCOPE.set(scope)
    try:
        yield scope
    finally:
        _SCOPE.reset(token)


def effective_access(scope: Optional[RemoteNodeScope] = None, *, root: Optional[Path] = None,
                     profile_name: Optional[str] = None, profile_home: Optional[Path] = None) -> EffectiveAccess:
    """Live effective access = profile policy (host ∩ narrow) ∩ ambient caller scope."""
    scope = scope if scope is not None else current_remote_node_scope()
    home = profile_home or scope.profile_home or _current_home()
    live = resolve_profile_policy(profile_name, home, root=root)
    if not live.enabled:
        return _deny_access(live.profile_name, home)
    if is_subagent_context(scope.caller_kind, scope) or scope.is_subagent:
        allowed = live.allowed_machines & scope.allowed_machines
    else:
        allowed = live.allowed_machines & scope.allowed_machines
    return EffectiveAccess(profile_name=live.profile_name, profile_home=home, enabled=True,
                           allowed_machines=frozenset(allowed), subagents_inherit=live.subagents_inherit)


# ---------------------------------------------------------------------------
# Live ``ssh -G`` drift verification
# ---------------------------------------------------------------------------

_TRUE_VALUES = frozenset({"yes", "true"})
_FALSE_VALUES = frozenset({"no", "false"})


def _normalize_bool(value: str) -> str:
    text = value.strip().lower()
    if text in _TRUE_VALUES:
        return "yes"
    if text in _FALSE_VALUES:
        return "no"
    return text


def _ssh_drift_options(machine: Mapping) -> list[str]:
    return hardened_ssh_options(
        known_hosts_file=str(machine.get("known_hosts_file") or ""),
        host_key_policy=str(machine.get("host_key_policy") or "pinned"),
        allow_tofu=bool(machine.get("allow_tofu")),
        include_strict=True, include_clear_forwardings=True,
    )


def _ssh_g_argv(machine: Mapping, ssh_binary: str, *, include_clear_forwardings: bool = True) -> list[str]:
    host = str(machine["host"])
    user = str(machine.get("user") or "")
    port = int(machine.get("port") or 22)
    identity_file = str(machine.get("identity_file") or machine.get("key_path") or "")
    options = _ssh_drift_options(machine)
    if not include_clear_forwardings:
        with_caf = ["-o", "ClearAllForwardings=yes"]
        for i in range(len(options) - 1):
            if options[i:i + 2] == with_caf:
                options = options[:i] + options[i + 2:]
                break
    argv = [ssh_binary, "-G", "-o", "BatchMode=yes", *options]
    if port != 22:
        argv += ["-p", str(port)]
    argv += ["-o", "IdentitiesOnly=yes"]
    if identity_file:
        argv += ["-i", os.path.expanduser(identity_file)]
    argv += ["--", f"{user}@{host}" if user else host]
    return argv


def parse_ssh_g_output(stdout: str) -> dict[str, list[str]]:
    parsed: dict[str, list[str]] = {}
    for line in stdout.splitlines():
        key, sep, value = line.strip().partition(" ")
        if not sep:
            continue
        parsed.setdefault(key.lower(), []).append(value.strip())
    return parsed


def _norm_path(value: str) -> str:
    return os.path.realpath(os.path.expanduser(value.strip()))


def _resolved_ssh_binary(ssh_binary: Optional[str]) -> str:
    if ssh_binary is not None:
        return ssh_binary
    try:
        return resolve_ssh_binary()
    except Exception as exc:  # health: allow BLE001 -- a resolver failure falls back to /usr/bin/ssh or refuses
        if os.path.isfile("/usr/bin/ssh") and os.access("/usr/bin/ssh", os.X_OK):
            return "/usr/bin/ssh"
        raise RemoteNodePolicyError(f"OpenSSH client unavailable: {exc}") from exc


def _run_ssh_g(argv: list[str], timeout: float) -> str:
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, encoding="utf-8", errors="replace",
                              timeout=timeout, check=False, stdin=subprocess.DEVNULL,
                              env=build_scrubbed_ssh_env())
    except (OSError, subprocess.SubprocessError) as exc:
        raise RemoteNodePolicyError(f"ssh -G drift check failed to run: {exc}") from exc
    if proc.returncode != 0:
        raise RemoteNodePolicyError(f"ssh -G drift check failed: {proc.stderr.strip()[:200]}")
    return proc.stdout


def _verify_ssh_connection_options(parsed: dict[str, list[str]], machine: Mapping) -> dict[str, object]:
    """Check the resolved host/port/user and lockdown options; return the normalized values."""
    def first(key: str) -> Optional[str]:
        values = parsed.get(key)
        return values[0] if values else None

    expected_host = str(machine["host"]).strip()
    hostname = first("hostname")
    if hostname is None or hostname.strip().lower() != expected_host.lower():
        raise RemoteNodePolicyError(f"ssh -G hostname drift: {hostname!r} != {expected_host!r}")
    expected_port = int(machine.get("port") or 22)
    port_value = first("port")
    if port_value != str(expected_port):
        raise RemoteNodePolicyError(f"ssh -G port drift: {port_value!r} != {expected_port}")
    expected_user = str(machine.get("user") or "")
    user_value = first("user")
    if (user_value or "") != expected_user:
        raise RemoteNodePolicyError(f"ssh -G user drift: {user_value!r} != {expected_user!r}")

    host_key_policy = str(machine.get("host_key_policy") or "pinned")
    allow_tofu = bool(machine.get("allow_tofu"))
    strict_value = _normalize_bool(first("stricthostkeychecking") or "")
    expected_strict = "accept-new" if (allow_tofu and host_key_policy == "tofu_once") else "yes"
    if strict_value != expected_strict:
        raise RemoteNodePolicyError(
            f"ssh -G StrictHostKeyChecking drift: {strict_value!r} != {expected_strict!r}")

    for key in ("proxycommand", "proxyjump"):
        value = (first(key) or "none").strip().lower()
        if value != "none":
            raise RemoteNodePolicyError(f"ssh -G {key} must be 'none', got {value!r}")
    forward_agent = _normalize_bool(first("forwardagent") or "")
    if forward_agent != "no":
        raise RemoteNodePolicyError(f"ssh -G ForwardAgent must be 'no', got {forward_agent!r}")
    identities_only = _normalize_bool(first("identitiesonly") or "")
    if identities_only != "yes":
        raise RemoteNodePolicyError(f"ssh -G IdentitiesOnly must be 'yes', got {identities_only!r}")
    clear_all = _normalize_bool(first("clearallforwardings") or "")
    if clear_all != "yes":
        raise RemoteNodePolicyError(f"ssh -G ClearAllForwardings must be 'yes', got {clear_all!r}")
    for key, expected in (("forwardx11", "no"), ("forwardx11trusted", "no"), ("tunnel", "no"),
                          ("gssapiauthentication", "no"), ("permitlocalcommand", "no"),
                          ("updatehostkeys", "no"), ("canonicalizehostname", "no")):
        value = _normalize_bool(first(key) or "")
        if value != expected:
            raise RemoteNodePolicyError(f"ssh -G {key} must be {expected!r}, got {value!r}")
    return {
        "hostname": hostname, "port": expected_port, "user": user_value,
        "stricthostkeychecking": strict_value, "forwardagent": forward_agent,
        "proxycommand": (first("proxycommand") or "none"), "proxyjump": (first("proxyjump") or "none"),
    }


def _verify_ssh_paths(parsed: dict[str, list[str]], machine: Mapping) -> tuple[list[str], list[str]]:
    """Check the resolved identity and known_hosts paths; return the normalized lists."""
    identity_values = []
    for line in parsed.get("identityfile", []):
        for token in line.split():
            if token.lower() == "none":
                continue
            identity_values.append(_norm_path(token))
    pinned_identity = str(machine.get("identity_file") or machine.get("key_path") or "")
    expected_identity = _norm_path(pinned_identity)
    if set(identity_values) != {expected_identity}:
        raise RemoteNodePolicyError(
            f"ssh -G identityfile drift: resolved {sorted(set(identity_values))} != [{expected_identity}]")

    known_values: list[str] = []
    for line in parsed.get("userknownhostsfile", []):
        for token in line.split():
            if token.lower() == "none":
                continue
            normalized = _norm_path(token)
            if normalized not in known_values:
                known_values.append(normalized)
    expected_known = _norm_path(str(machine.get("known_hosts_file") or ""))
    if known_values != [expected_known]:
        raise RemoteNodePolicyError(
            f"ssh -G userknownhostsfile drift: resolved {known_values} != [{expected_known}]")
    if str(machine.get("host_key_policy") or "pinned") == "ephemeral_pinned":
        global_known = [_norm_path(t) for line in parsed.get("globalknownhostsfile", [])
                        for t in line.split() if t.lower() != "none"]
        if global_known != ["/dev/null"]:
            raise RemoteNodePolicyError(f"ssh -G GlobalKnownHostsFile drift: {global_known} != ['/dev/null']")
    return sorted(set(identity_values)), known_values


def verify_ssh_drift(machine: Mapping, *, ssh_binary: Optional[str] = None,
                     timeout: float = 10.0) -> dict[str, object]:
    """Run ``/usr/bin/ssh -G`` with the exact scrubbed env + lockdown options and compare the
    resolved tuple against the pinned policy; raise :class:`RemoteNodePolicyError` on ANY drift.
    """
    binary = _resolved_ssh_binary(ssh_binary)
    if hasattr(machine, "as_mapping"):
        machine = machine.as_mapping()
    stdout = _run_ssh_g(_ssh_g_argv(dict(machine), binary), timeout)
    parsed = parse_ssh_g_output(stdout)
    identity_values, known_values = _verify_ssh_paths(parsed, machine)
    options = _verify_ssh_connection_options(parsed, machine)
    return {
        "hostname": options["hostname"], "port": options["port"], "user": options["user"],
        "identityfile": identity_values, "userknownhostsfile": known_values,
        "stricthostkeychecking": options["stricthostkeychecking"], "forwardagent": options["forwardagent"],
        "proxycommand": options["proxycommand"], "proxyjump": options["proxyjump"],
    }


# ---------------------------------------------------------------------------
# Append-only 0600 audit logger
# ---------------------------------------------------------------------------

def audit_log_path(profile_home: Optional[Path] = None) -> Path:
    home = Path(profile_home) if profile_home is not None else _current_home()
    return home / AUDIT_DIR_NAME / AUDIT_FILE_NAME


def log_remote_action(*, machine_id: str, tool_name: str, payload: object, approval_decision: str,
                      outcome: str, resolved_target: str = "", session_id: str = "",
                      caller_kind: Optional[str] = None, profile_home: Optional[Path] = None,
                      profile: Optional[str] = None, extra: Optional[Mapping] = None) -> Path:
    """Append one JSONL audit record to ``<profile_home>/logs/remote-nodes-audit.jsonl`` (0600).

    The payload is hashed (SHA-256) and only a redacted preview (capped at 200 chars) is stored.
    """
    home = Path(profile_home) if profile_home is not None else _current_home()
    scope = current_remote_node_scope()
    kind = caller_kind if caller_kind is not None else scope.caller_kind
    profile_name, _home = _profile_identity(None, home)
    if profile is None:
        profile = profile_name
    try:
        redacted = redact_sensitive_text(str(payload), force=True)
    except Exception:  # health: allow BLE001 -- a redaction failure records a placeholder, never the raw payload
        redacted = "<redaction-unavailable>"
    payload_text = str(payload)
    record = {
        "timestamp": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "profile": profile, "session_id": str(session_id or ""), "caller_kind": kind,
        "machine_id": str(machine_id or ""), "resolved_target": str(resolved_target or ""),
        "tool_name": str(tool_name or ""),
        "payload_sha256": hashlib.sha256(payload_text.encode("utf-8", errors="replace")).hexdigest(),
        "redacted_preview": redacted[:200], "approval_decision": str(approval_decision or ""),
        "outcome": str(outcome or ""),
    }
    if extra:
        record.update(dict(extra))
    line = json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n"
    path = audit_log_path(home)
    try:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with contextlib.suppress(OSError):
            os.chmod(path.parent, 0o700)
        flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(str(path), flags, 0o600)
        try:
            with contextlib.suppress(OSError):
                os.fchmod(fd, 0o600)
            os.write(fd, line.encode("utf-8"))
        finally:
            os.close(fd)
    except OSError as exc:
        logger.warning("Could not append remote-nodes audit record at %s: %s", path, exc)
    return path
