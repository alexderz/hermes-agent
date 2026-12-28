"""Transport-agnostic, fail-closed remote-node tool dispatcher.

Every call re-evaluates the live ``remote-nodes-policy.yaml`` ∩ profile narrowing ∩
:class:`RemoteNodeScope` allowlist (never a cached ``hello_ok`` or pinned
``agent.agent_machines`` snapshot), verifies the resolved SSH tuple against the pinned policy
with ``ssh -G``, and runs ``approval.tool_policy.tool_policy_block`` before touching any
transport. Only ``kind == "ssh"`` is accepted in Steps 1–2; the transport registry is closed
so an unknown kind fails closed with no dynamic import by string.

Calls are serialized per ``(session, machine)`` so concurrent calls to different machines run
in parallel while two calls to one machine never race the shared SSH environment or its cwd.
Each active call holds an in-flight refcount on the cached environment so the idle reaper or a
config reload cannot tear down a live ControlMaster mid-call.

This module never falls back to ``LocalEnvironment`` or ``device_dispatch``'s local branch.
"""
from __future__ import annotations

import contextlib
import json
import logging
import threading
from pathlib import Path
from typing import Any, Callable, Iterator, Mapping, Optional

logger = logging.getLogger(__name__)

REMOTE_NODE_TOOL_ORDER = (
    "remote_machines",
    "remote_exec",
    "remote_read_file",
    "remote_write_file",
    "remote_patch",
    "remote_search_files",
    "remote_process",
)
REMOTE_NODE_MCP_TOOLS = frozenset(REMOTE_NODE_TOOL_ORDER)
_RESERVED_MACHINE_VALUES = frozenset({"", "agent", "local", "self", "user"})
_REMOTE_EXEC_MAX_TIMEOUT_S = 300
_REMOTE_EXEC_DEFAULT_TIMEOUT_S = 120
_UNTRUSTED_TIERS = frozenset({"untrusted", "ephemeral_cloud"})

_TOOL_DESCRIPTIONS: dict[str, str] = {
    "remote_machines": (
        "List the saved SSH machines this session may use right now. Live policy only; returns "
        "machine id, label, user@host summary, trust tier, approval mode and note."
    ),
    "remote_exec": (
        "Run a shell command on a saved SSH machine from remote_machines. Pass machine and "
        "shell_command; never escape manually with ssh. Use background=true for long jobs and "
        "remote_process to poll or kill them."
    ),
    "remote_read_file": (
        "Read a file on a saved SSH machine from remote_machines. Pass machine and an absolute "
        "path (or ~). Sensitive credential and device paths remain guarded."
    ),
    "remote_write_file": (
        "Write a complete file on a saved SSH machine from remote_machines. Pass machine, an "
        "absolute path and content; the write is atomic and guarded on the remote host."
    ),
    "remote_patch": (
        "Edit a file on a saved SSH machine from remote_machines with one of two shapes: "
        "machine + path + old_string + new_string (find-and-replace), or machine + patch "
        "alone (a V4A '*** Begin Patch' ... '*** End Patch' body). Do not mix the two shapes."
    ),
    "remote_search_files": (
        "Search file contents or list files on a saved SSH machine from remote_machines. Pass "
        "machine and pattern, with optional target, path, file_glob and limit."
    ),
    "remote_process": (
        "Manage background commands started by remote_exec(background=true): action list, "
        "poll, log, wait or kill. Pass machine for any action other than an all-machines list."
    ),
}

_REMOTE_MACHINES_PARAMETERS: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {},
    "required": [],
}

_REMOTE_EXEC_PARAMETERS: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "machine": {"type": "string", "description": "Machine id returned by remote_machines."},
        "shell_command": {"type": "string", "description": "POSIX shell command to run on the remote machine."},
        "cwd": {"type": "string", "description": "Working directory on the remote machine."},
        "timeout": {
            "type": "integer", "minimum": 1, "maximum": _REMOTE_EXEC_MAX_TIMEOUT_S,
            "default": _REMOTE_EXEC_DEFAULT_TIMEOUT_S, "description": "Max seconds for a foreground command.",
        },
        "background": {"type": "boolean", "default": False, "description": "Start in the background and return a process id."},
    },
    "required": ["machine", "shell_command"],
}

_REMOTE_READ_PARAMETERS: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "machine": {"type": "string"},
        "path": {"type": "string", "description": "Absolute path or ~ on the remote machine."},
        "offset": {"type": "integer", "minimum": 1},
        "limit": {"type": "integer", "minimum": 1},
    },
    "required": ["machine", "path"],
}

_REMOTE_WRITE_PARAMETERS: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "machine": {"type": "string"},
        "path": {"type": "string"},
        "content": {"type": "string"},
    },
    "required": ["machine", "path", "content"],
}

_REMOTE_PATCH_PARAMETERS: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "machine": {"type": "string"},
        "path": {"type": "string", "description": "File path for find-and-replace; omit for a V4A patch."},
        "mode": {"type": "string", "enum": ["replace", "v4a"]},
        "old_string": {"type": "string"},
        "new_string": {"type": "string"},
        "replace_all": {"type": "boolean"},
        "patch": {"type": "string", "description": "V4A patch text (including Delete File / Move File entries)."},
    },
    "required": ["machine"],
}

_REMOTE_SEARCH_PARAMETERS: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "machine": {"type": "string"},
        "pattern": {"type": "string"},
        "target": {"type": "string", "enum": ["content", "files"]},
        "path": {"type": "string"},
        "file_glob": {"type": "string"},
        "limit": {"type": "integer", "minimum": 1},
    },
    "required": ["machine", "pattern"],
}

_REMOTE_PROCESS_PARAMETERS: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "action": {"type": "string", "enum": ["list", "poll", "log", "wait", "kill"]},
        "machine": {"type": "string"},
        "process_id": {"type": "string"},
        "timeout": {"type": "integer", "minimum": 1},
        "offset": {"type": "integer", "minimum": 0},
        "limit": {"type": "integer", "minimum": 1},
    },
    "required": ["action"],
}

_TOOL_PARAMETERS: dict[str, dict[str, Any]] = {
    "remote_machines": _REMOTE_MACHINES_PARAMETERS,
    "remote_exec": _REMOTE_EXEC_PARAMETERS,
    "remote_read_file": _REMOTE_READ_PARAMETERS,
    "remote_write_file": _REMOTE_WRITE_PARAMETERS,
    "remote_patch": _REMOTE_PATCH_PARAMETERS,
    "remote_search_files": _REMOTE_SEARCH_PARAMETERS,
    "remote_process": _REMOTE_PROCESS_PARAMETERS,
}


class RemoteToolError(RuntimeError):
    """A remote tool call was refused (fail closed)."""


class _RemoteBusy(RemoteToolError):
    """The remote environment for this machine is currently mid-reload/hand-off."""


def tool_specs() -> list[tuple[str, str, dict[str, Any]]]:
    """``(name, description, parameters)`` for all seven remote tools, in order."""
    return [
        (name, _TOOL_DESCRIPTIONS[name], json.loads(json.dumps(_TOOL_PARAMETERS[name])))
        for name in REMOTE_NODE_TOOL_ORDER
    ]


def tool_schema(name: str) -> tuple[str, dict[str, Any]]:
    if name not in REMOTE_NODE_MCP_TOOLS:
        raise KeyError(name)
    return _TOOL_DESCRIPTIONS[name], json.loads(json.dumps(_TOOL_PARAMETERS[name]))


# ---------------------------------------------------------------------------
# Result helpers
# ---------------------------------------------------------------------------

def _error(message: str, *, code: str = "remote_refused") -> str:
    return json.dumps({"success": False, "error": message, "error_code": code}, ensure_ascii=False)


def _cancelled(tool_name: str) -> str:
    return json.dumps({"success": False, "error": "cancelled before commit",
                       "error_code": "cancelled", "tool": tool_name}, ensure_ascii=False)


def _success(payload: Any) -> str:
    if isinstance(payload, str):
        return payload
    return json.dumps({"success": True, "result": payload}, ensure_ascii=False)


def _safe_text(exc: BaseException) -> str:
    try:
        from agent.redact import redact_sensitive_text  # health: allow PLC0415 -- lazy import avoids a tool-discovery/import cycle
        return redact_sensitive_text(str(exc), force=True)
    except Exception:  # health: allow BLE001 -- redaction fallback returns only the exception type
        return type(exc).__name__


# ---------------------------------------------------------------------------
# Input normalization
# ---------------------------------------------------------------------------

def _normalize_machine(raw: Any) -> str:
    if not isinstance(raw, str):
        raise RemoteToolError("Remote machine id must be a non-empty string.")
    text = raw.strip()
    if text.lower() in _RESERVED_MACHINE_VALUES:
        raise RemoteToolError(
            "Remote machine id must name a saved remote machine from remote_machines; "
            "local/agent/self/user ids are refused.")
    if any(c.isspace() or ord(c) < 0x20 or ord(c) == 0x7f for c in text):
        raise RemoteToolError("Remote machine id contains whitespace or control characters.")
    return text


def _require_str(args: Mapping[str, Any], key: str, *, required: bool = True) -> Optional[str]:
    value = args.get(key)
    if value is None:
        if required:
            raise RemoteToolError(f"Missing required argument: {key}.")
        return None
    if not isinstance(value, str):
        raise RemoteToolError(f"Argument {key} must be a string.")
    if required and not value:
        raise RemoteToolError(f"Argument {key} must not be empty.")
    return value


def _optional_int(args: Mapping[str, Any], key: str, *, minimum: int = 1,
                  maximum: Optional[int] = None) -> Optional[int]:
    value = args.get(key)
    if value is None:
        return None
    if type(value) is not int or value < minimum or (maximum is not None and value > maximum):
        bound = f" between {minimum} and {maximum}" if maximum is not None else f" >= {minimum}"
        raise RemoteToolError(f"Argument {key} must be an integer{bound}.")
    return value


def _optional_bool(args: Mapping[str, Any], key: str, default: bool = False) -> bool:
    value = args.get(key)
    if value is None:
        return default
    if type(value) is not bool:
        raise RemoteToolError(f"Argument {key} must be a boolean.")
    return value


def _prepare_exec(args: Mapping[str, Any]) -> dict[str, Any]:
    machine = _normalize_machine(args.get("machine"))
    command = _require_str(args, "shell_command")
    cwd = _require_str(args, "cwd", required=False)
    timeout = _optional_int(args, "timeout", minimum=1, maximum=_REMOTE_EXEC_MAX_TIMEOUT_S)
    background = _optional_bool(args, "background", False)
    return {
        "machine": machine, "shell_command": command, "cwd": cwd,
        "timeout": timeout if timeout is not None else _REMOTE_EXEC_DEFAULT_TIMEOUT_S,
        "background": background,
    }


def _prepare_read(args: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "machine": _normalize_machine(args.get("machine")),
        "path": _require_str(args, "path"),
        "offset": _optional_int(args, "offset", minimum=1),
        "limit": _optional_int(args, "limit", minimum=1),
    }


def _prepare_write(args: Mapping[str, Any]) -> dict[str, Any]:
    machine = _normalize_machine(args.get("machine"))
    path = _require_str(args, "path")
    content = args.get("content")
    if not isinstance(content, str):
        raise RemoteToolError("Argument content must be a string.")
    return {"machine": machine, "path": path, "content": content}


def _patch_shape_for_mode(shape_mode: Optional[str], path: Optional[str], old: Optional[str],
                          patch: Optional[str]) -> Any:
    """Resolve the patch shape; an explicit mode picks that shape and never falls back."""
    from tools.builtin.files.v4a import PATCH_SHAPE_ERROR, PatchShape, patch_shape  # health: allow PLC0415 -- lazy import avoids a tool-discovery/import cycle

    if shape_mode == "replace":
        return PatchShape.REPLACE
    if shape_mode == "patch":
        return PatchShape.V4A
    shape = patch_shape({"mode": shape_mode, "path": path, "old_string": old, "patch": patch})
    if shape is None:
        if isinstance(patch, str) and patch.strip() and ((path and path.strip()) or (old and old.strip())):
            raise RemoteToolError(
                "Ambiguous remote_patch arguments: a V4A patch cannot be combined with path or old_string "
                "unless mode selects one shape. " + PATCH_SHAPE_ERROR)
        raise RemoteToolError(PATCH_SHAPE_ERROR)
    return shape


def _prepare_patch(args: Mapping[str, Any]) -> dict[str, Any]:
    from tools.builtin.files.v4a import PATCH_SHAPE_ERROR, PatchShape  # health: allow PLC0415 -- lazy import avoids a tool-discovery/import cycle

    machine = _normalize_machine(args.get("machine"))
    mode = args.get("mode")
    if mode is not None and mode not in ("replace", "v4a", "patch"):
        raise RemoteToolError("Argument mode must be 'replace' or 'v4a'.")
    shape_mode = "replace" if mode == "replace" else ("patch" if mode is not None else None)
    path = _require_str(args, "path", required=False)
    for key in ("old_string", "new_string", "patch"):
        value = args.get(key)
        if value is not None and not isinstance(value, str):
            raise RemoteToolError(f"Argument {key} must be a string.")
    old = args.get("old_string")
    new = args.get("new_string")
    patch = args.get("patch")
    replace_all = _optional_bool(args, "replace_all", False)
    shape = _patch_shape_for_mode(shape_mode, path, old, patch)
    if shape is PatchShape.REPLACE:
        if not path:
            raise RemoteToolError("remote_patch find-and-replace requires a non-empty path.")
        if old is None or new is None:
            raise RemoteToolError("remote_patch find-and-replace requires old_string and new_string.")
        return {
            "machine": machine, "path": path, "old_string": old, "new_string": new,
            "replace_all": replace_all,
            "mode": "replace", "patch": None,
        }
    if not isinstance(patch, str) or not patch.strip():
        raise RemoteToolError(PATCH_SHAPE_ERROR)
    return {
        "machine": machine, "path": None, "old_string": None, "new_string": None,
        "replace_all": False, "mode": "v4a", "patch": patch,
    }


def _prepare_search(args: Mapping[str, Any]) -> dict[str, Any]:
    machine = _normalize_machine(args.get("machine"))
    pattern = _require_str(args, "pattern", required=False) or ""
    target = args.get("target", "content")
    if target not in ("content", "files"):
        raise RemoteToolError("Argument target must be 'content' or 'files'.")
    if target == "content" and not pattern:
        raise RemoteToolError("remote_search_files needs a non-empty pattern for a content search.")
    return {
        "machine": machine, "pattern": pattern, "target": target,
        "path": _require_str(args, "path", required=False),
        "file_glob": _require_str(args, "file_glob", required=False),
        "limit": _optional_int(args, "limit", minimum=1),
    }


def _prepare_process(args: Mapping[str, Any]) -> dict[str, Any]:
    action = args.get("action")
    if action not in ("list", "poll", "log", "wait", "kill"):
        raise RemoteToolError("Argument action must be list, poll, log, wait or kill.")
    out: dict[str, Any] = {
        "action": action,
        "timeout": _optional_int(args, "timeout", minimum=1),
        "offset": _optional_int(args, "offset", minimum=0),
        "limit": _optional_int(args, "limit", minimum=1),
    }
    raw_machine = args.get("machine")
    if raw_machine is not None and not (action == "list" and raw_machine in (None, "")):
        out["machine"] = _normalize_machine(raw_machine)
    if action == "list":
        if args.get("process_id") not in (None, ""):
            raise RemoteToolError("process_id is not used with action='list'.")
        return out
    if "machine" not in out:
        raise RemoteToolError("machine is required for remote_process actions other than list.")
    process_id = args.get("process_id")
    if not isinstance(process_id, str) or not process_id.strip():
        raise RemoteToolError("process_id is required for remote_process actions other than list.")
    from tools.process_registry_access import valid_process_id  # health: allow PLC0415 -- lazy import avoids a tool-discovery/import cycle
    if not valid_process_id(process_id):
        raise RemoteToolError("process_id has an invalid shape.")
    out["process_id"] = process_id
    return out


_PREPARE_TABLE: dict[str, Callable[[Mapping[str, Any]], dict[str, Any]]] = {
    "remote_machines": lambda args: {},
    "remote_exec": _prepare_exec,
    "remote_read_file": _prepare_read,
    "remote_write_file": _prepare_write,
    "remote_patch": _prepare_patch,
    "remote_search_files": _prepare_search,
    "remote_process": _prepare_process,
}


def prepare_remote_arguments(tool_name: str, arguments: Any) -> dict[str, Any]:
    """Validate and normalize the tool's declared arguments. Raises :class:`RemoteToolError`."""
    if tool_name not in REMOTE_NODE_MCP_TOOLS:
        raise RemoteToolError(f"Unknown remote tool: {tool_name!r}.")
    if not isinstance(arguments, dict):
        raise RemoteToolError("Arguments must be an object.")
    args = dict(arguments)
    allowed = set(_TOOL_PARAMETERS[tool_name].get("properties") or {})
    for key in args:
        if key not in allowed and key != "toolSummary":
            raise RemoteToolError(f"Unknown argument: {key}.")
    args.pop("toolSummary", None)
    return _PREPARE_TABLE[tool_name](args)


# ---------------------------------------------------------------------------
# Per-(session, machine) serialization and environment refcounts
# ---------------------------------------------------------------------------

_PAIR_LOCK_GUARD = threading.Lock()
_PAIR_LOCKS: dict[tuple[str, str], threading.Lock] = {}
_ENV_REF_GUARD = threading.Lock()
_ENV_REFS: dict[str, int] = {}


def _pair_lock(owner: str, machine_id: str) -> threading.RLock:
    key = (str(owner or "default"), str(machine_id))
    with _PAIR_LOCK_GUARD:
        lock = _PAIR_LOCKS.get(key)
        if lock is None:
            # Reentrant: the shell bind's cwd callback runs on the call's own thread.
            lock = threading.RLock()
            _PAIR_LOCKS[key] = lock
        return lock


def active_machine_calls(env_task: str) -> int:
    with _ENV_REF_GUARD:
        return int(_ENV_REFS.get(env_task, 0))


def _increment_env_ref(env_task: str) -> None:
    with _ENV_REF_GUARD:
        _ENV_REFS[env_task] = _ENV_REFS.get(env_task, 0) + 1


def _decrement_env_ref(env_task: str) -> None:
    with _ENV_REF_GUARD:
        left = _ENV_REFS.get(env_task, 0) - 1
        if left > 0:
            _ENV_REFS[env_task] = left
        else:
            _ENV_REFS.pop(env_task, None)


def _clear_machine_cwds(current: Mapping[str, Any]) -> None:
    from tools.terminal_tool import clear_session_cwd  # health: allow PLC0415 -- lazy import avoids a tool-discovery/import cycle
    for key in current.get("ssh_child_cwds", ()) or ():
        clear_session_cwd(key)


@contextlib.contextmanager
def _ssh_machine_scope(entry: Mapping[str, Any], *, machine_id: str, owner: str) -> Iterator[str]:
    """Bind the caller to a serialized, refcounted SSH environment for ``(owner, machine)``."""
    from terminal_backends.lifecycle import _call_in_flight, cleanup_vm  # health: allow PLC0415 -- lazy import avoids a tool-discovery/import cycle
    from tools.terminal_tool import record_session_cwd, register_task_env_overrides, resolve_task_overrides  # health: allow PLC0415 -- lazy import avoids a tool-discovery/import cycle
    from tools.user_device.binding import (  # health: allow PLC0415 -- lazy import avoids a tool-discovery/import cycle
        bind_machine_shell, bind_process_owner, ssh_machine_env_key, ssh_machine_shell_chain)
    from tools.user_device.machines import ssh_machine_overrides  # health: allow PLC0415 -- lazy import avoids a tool-discovery/import cycle

    env_task = ssh_machine_env_key(machine_id, owner)
    lock = _pair_lock(owner, machine_id)
    lock.acquire()
    try:
        desired = ssh_machine_overrides(entry)
        with _call_in_flight(env_task):
            current = resolve_task_overrides(env_task)
            if any(current.get(key) != value for key, value in desired.items()):
                if active_machine_calls(env_task) > 0:
                    raise _RemoteBusy("The remote environment for this machine is busy reloading.")
                if current:
                    cleanup_vm(env_task)
                    _clear_machine_cwds(current)
                register_task_env_overrides(env_task, desired)
                record_session_cwd(env_task, "~")
                current = desired
            chain = ssh_machine_shell_chain(env_task, owner, current)
            _increment_env_ref(env_task)

            def record_cwd(key: str, cwd: str) -> None:
                with _pair_lock(owner, machine_id):
                    if resolve_task_overrides(env_task) is current:
                        record_session_cwd(key, cwd)

            try:
                with bind_machine_shell(env_task, chain, record_cwd), bind_process_owner(owner, machine_id=machine_id):
                    yield env_task
            finally:
                _decrement_env_ref(env_task)
    finally:
        lock.release()


# ---------------------------------------------------------------------------
# Live resolution and policy preflight
# ---------------------------------------------------------------------------

def _resolve_live_machine(raw_machine: Any) -> tuple[str, Any, dict[str, Any]]:
    """Normalize, resolve under live host policy ∩ profile ∩ caller scope, and check registry tuple."""
    from tools.user_device.machines import resolve_agent_machine  # health: allow PLC0415 -- lazy import avoids a tool-discovery/import cycle
    from tools.user_device.remote_policy import RemoteNodePolicyError, resolve_machine  # health: allow PLC0415 -- lazy import avoids a tool-discovery/import cycle

    machine_id = _normalize_machine(raw_machine)
    try:
        policy = resolve_machine(machine_id)
    except RemoteNodePolicyError as exc:
        raise RemoteToolError(str(exc)) from exc
    if policy.kind != "ssh" or policy.kind not in _TRANSPORT_EXECUTORS:
        raise RemoteToolError(f"Remote machine {machine_id!r} transport kind {policy.kind!r} is not supported.")
    entry = resolve_agent_machine(machine_id)
    if entry is None or entry.get("id") != policy.machine_id:
        raise RemoteToolError(
            f"Remote machine {machine_id!r} is not in the machine registry with a pinned tuple.")
    return machine_id, policy, entry


def _audit(tool_name: str, machine_id: str, payload: object, decision: str, outcome: str,
           *, session_id: str, target: str = "") -> None:
    from tools.user_device.remote_policy import current_remote_node_scope, log_remote_action  # health: allow PLC0415 -- lazy import avoids a tool-discovery/import cycle

    scope = current_remote_node_scope()
    try:
        log_remote_action(
            machine_id=machine_id, tool_name=tool_name, payload=payload,
            approval_decision=decision, outcome=outcome, resolved_target=target,
            session_id=str(session_id or ""), caller_kind=scope.caller_kind,
            profile_home=scope.profile_home)
    except Exception:  # health: allow BLE001 -- audit failures must not open the gate
        logger.debug("remote audit log failed", exc_info=True)


def _policy_preflight(tool_name: str, args: Mapping[str, Any]) -> str | None:
    from approval.tool_policy import tool_policy_block  # health: allow PLC0415 -- lazy import avoids a tool-discovery/import cycle

    return tool_policy_block(tool_name, dict(args))


def _machine_summary(entry: Mapping[str, Any], policy: Any) -> dict[str, Any]:
    from hermes_cli.machine_facts import hardware_summary  # health: allow PLC0415 -- lazy import avoids a tool-discovery/import cycle
    from tools.user_device.machines import machine_target  # health: allow PLC0415 -- lazy import avoids a tool-discovery/import cycle

    untrusted = policy.trust_tier in _UNTRUSTED_TIERS
    facts = {} if untrusted else (entry.get("facts") or {})
    out: dict[str, Any] = {
        "machine": policy.machine_id,
        "label": entry.get("label") or policy.machine_id,
        "target": machine_target(entry),
        "trust_tier": policy.trust_tier,
        "approval_mode": policy.approval_mode,
    }
    if untrusted:
        out["hardware"] = ""
    else:
        out["hardware"] = hardware_summary(facts)
    note = entry.get("description")
    if note:
        out["note"] = note
    return out


# ---------------------------------------------------------------------------
# Handlers
# ---------------------------------------------------------------------------

def _remote_machines(args: Mapping[str, Any], *, session_id: str = "") -> str:
    from approval.tool_policy import tool_policy_block  # health: allow PLC0415 -- lazy import avoids a tool-discovery/import cycle
    from tools.user_device.machines import list_agent_machines  # health: allow PLC0415 -- lazy import avoids a tool-discovery/import cycle

    blocked = tool_policy_block("remote_machines", dict(args))
    if blocked:
        return _error(blocked, code="policy_blocked")
    machines = list_agent_machines()
    rows = []
    for entry in machines:
        try:
            from tools.user_device.remote_policy import resolve_machine  # health: allow PLC0415 -- lazy import avoids a tool-discovery/import cycle
            policy = resolve_machine(entry["id"])
        except Exception:  # health: allow BLE001 -- one unresolvable machine is skipped in the live list
            continue
        rows.append(_machine_summary(entry, policy))
    return json.dumps({"success": True, "machines": rows}, ensure_ascii=False)


def _dispatch_exec(tool_name: str, args: Mapping[str, Any], env_task: str) -> tuple[str, bool]:
    """Run remote_exec inside the bound SSH scope. Returns ``(result_text, commit_needed)``."""
    from tools.terminal_tool import terminal_tool  # health: allow PLC0415 -- lazy import avoids a tool-discovery/import cycle

    result = terminal_tool(
        command=str(args["shell_command"]),
        background=bool(args.get("background")),
        timeout=int(args.get("timeout") or _REMOTE_EXEC_DEFAULT_TIMEOUT_S),
        task_id=env_task,
        workdir=args.get("cwd"),
    )
    return result, True


def _dispatch_read(tool_name: str, args: Mapping[str, Any], env_task: str) -> tuple[str, bool]:
    from tools.builtin.files.models import DEFAULT_READ_LIMIT  # health: allow PLC0415 -- lazy import avoids a tool-discovery/import cycle
    from tools.builtin.files.tool import read_file_tool  # health: allow PLC0415 -- lazy import avoids a tool-discovery/import cycle

    result = read_file_tool(
        path=str(args["path"]),
        offset=int(args.get("offset") or 1),
        limit=int(args.get("limit") or DEFAULT_READ_LIMIT),
        task_id=env_task,
    )
    return result, False


def _dispatch_write(tool_name: str, args: Mapping[str, Any], env_task: str) -> tuple[str, bool]:
    from tools.builtin.files.tool import write_file_tool  # health: allow PLC0415 -- lazy import avoids a tool-discovery/import cycle

    result = write_file_tool(path=str(args["path"]), content=str(args["content"]), task_id=env_task)
    return result, True


def _dispatch_patch(tool_name: str, args: Mapping[str, Any], env_task: str) -> tuple[str, bool]:
    from tools.builtin.files.tool import patch_tool  # health: allow PLC0415 -- lazy import avoids a tool-discovery/import cycle

    result = patch_tool(
        mode="patch" if args.get("mode") == "v4a" else args.get("mode"),
        path=args.get("path"), old_string=args.get("old_string"),
        new_string=args.get("new_string"), replace_all=bool(args.get("replace_all")),
        patch=args.get("patch"), task_id=env_task,
    )
    return result, True


def _dispatch_search(tool_name: str, args: Mapping[str, Any], env_task: str) -> tuple[str, bool]:
    from tools.builtin.files.tool import search_tool  # health: allow PLC0415 -- lazy import avoids a tool-discovery/import cycle

    result = search_tool(
        pattern=str(args.get("pattern") or ""),
        target=str(args.get("target") or "content"),
        path=str(args.get("path") or "."),
        file_glob=args.get("file_glob"),
        limit=int(args.get("limit") or 50),
        task_id=env_task,
    )
    return result, False


def _dispatch_process(tool_name: str, args: Mapping[str, Any], env_task: str,
                      *, owner: str, machine_id: str) -> tuple[str, bool]:
    from tools.process_manage_tool import _handle_process  # health: allow PLC0415 -- lazy import avoids a tool-discovery/import cycle

    action = str(args["action"])
    call_args: dict[str, Any] = {"action": action}
    if args.get("process_id"):
        call_args["session_id"] = args["process_id"]
    if args.get("timeout") is not None:
        call_args["timeout"] = args["timeout"]
    if args.get("offset") is not None:
        call_args["offset"] = args["offset"]
    if args.get("limit") is not None:
        call_args["limit"] = args["limit"]
    result = _handle_process(call_args, task_id=owner)
    if action == "list":
        from terminal_backends.process_registry import process_registry  # health: allow PLC0415 -- lazy import avoids a tool-discovery/import cycle
        try:
            parsed = json.loads(result)
        except (TypeError, ValueError):
            return result, False
        rows = []
        for item in parsed.get("processes") or []:
            sid = item.get("session_id") if isinstance(item, dict) else None
            sess = process_registry.get(sid) if isinstance(sid, str) else None
            if sess is not None and getattr(sess, "machine_id", "") == machine_id:
                rows.append(item)
        parsed["processes"] = rows
        result = json.dumps(parsed, ensure_ascii=False)
    return result, False


_DISPATCH_TABLE: dict[str, Callable[..., tuple[str, bool]]] = {
    "remote_exec": _dispatch_exec,
    "remote_read_file": _dispatch_read,
    "remote_write_file": _dispatch_write,
    "remote_patch": _dispatch_patch,
    "remote_search_files": _dispatch_search,
    "remote_process": _dispatch_process,
}


def _result_allows_commit(result_text: str) -> bool:
    try:
        parsed = json.loads(result_text)
    except (TypeError, ValueError):
        return True
    if not isinstance(parsed, dict):
        return True
    if parsed.get("success") is False or parsed.get("error"):
        return False
    return True


def _extract_process_id(result_text: str) -> Optional[str]:
    try:
        parsed = json.loads(result_text)
    except (TypeError, ValueError):
        return None
    if not isinstance(parsed, dict):
        return None
    value = parsed.get("session_id") or parsed.get("process_id")
    if isinstance(value, str) and value:
        return value
    return None


def _call_remote_handler(tool_name: str, args: Mapping[str, Any], env_task: str,
                         *, owner: str, machine_id: str) -> tuple[str, bool]:
    handler = _DISPATCH_TABLE[tool_name]
    if tool_name == "remote_process":
        if args.get("action") == "list" and not args.get("machine"):
            # All-machines list is handled before resolution.
            raise RemoteToolError("internal dispatch error")
        return handler(tool_name, args, env_task, owner=owner, machine_id=machine_id)
    return handler(tool_name, args, env_task)


def _finalize_remote_commit(tool_name: str, args: Mapping[str, Any], result_text: str) -> str | None:
    """Apply the explicit commit fence; return a cancellation result or None when committed."""
    from tools.context import call_cancel_requested, claim_call_commit  # health: allow PLC0415 -- lazy import avoids a tool-discovery/import cycle

    commit_needed = True
    if tool_name in ("remote_write_file", "remote_patch"):
        # Claim only after the atomic remote write/patch actually succeeded.
        commit_needed = _result_allows_commit(result_text)
    if not commit_needed:
        return None
    is_background = tool_name == "remote_exec" and bool(args.get("background"))
    if not is_background and tool_name == "remote_exec" and call_cancel_requested():
        return _cancelled(tool_name)
    if claim_call_commit():
        return None
    if is_background:
        pid = _extract_process_id(result_text)
        if pid:
            try:
                from terminal_backends.process_registry import process_registry  # health: allow PLC0415 -- lazy import avoids a tool-discovery/import cycle
                process_registry.kill_process(pid)
            except Exception:  # health: allow BLE001 -- best-effort kill after a refused commit
                logger.debug("remote background kill after failed commit failed", exc_info=True)
    return _cancelled(tool_name)


def _run_remote_ssh(tool_name: str, machine_id: str, policy: Any, entry: Mapping[str, Any],
                    args: Mapping[str, Any], *, session_id: str) -> str:
    from tools.user_device.machines import measure_new_machine  # health: allow PLC0415 -- lazy import avoids a tool-discovery/import cycle

    owner = str(session_id or "default")
    try:
        with _ssh_machine_scope(entry, machine_id=machine_id, owner=owner) as env_task:
            result_text, commit_needed = _call_remote_handler(
                tool_name, args, env_task, owner=owner, machine_id=machine_id)
            if commit_needed:
                cancelled = _finalize_remote_commit(tool_name, args, result_text)
                if cancelled is not None:
                    return cancelled
            measure_new_machine(entry)
            return result_text
    except RemoteToolError:
        raise
    except Exception as exc:
        logger.debug("remote tool %s failed", tool_name, exc_info=True)
        return _error(_safe_text(exc), code="tool_failed")


def _list_processes_all(args: Mapping[str, Any], *, session_id: str) -> str:
    from hermes_constants import hermes_home_key  # health: allow PLC0415 -- lazy import avoids a tool-discovery/import cycle
    from terminal_backends.process_registry import _redact_process_result, process_registry  # health: allow PLC0415 -- lazy import avoids a tool-discovery/import cycle
    from tools.process_registry_access import caller_session_key  # health: allow PLC0415 -- lazy import avoids a tool-discovery/import cycle
    from tools.user_device.remote_policy import effective_access  # health: allow PLC0415 -- lazy import avoids a tool-discovery/import cycle

    access = effective_access()
    owner = str(session_id or "default")
    try:
        profile_key = hermes_home_key()
    except Exception:  # health: allow BLE001 -- an unresolvable profile key fails closed to an empty list
        profile_key = ""
    if not profile_key:
        return json.dumps({"success": True, "processes": []}, ensure_ascii=False)
    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    for session in process_registry.list_sessions(
        task_id=owner, session_key=caller_session_key() or None, include_retained=True,
    ):
        mid = getattr(session, "machine_id", "") or ""
        if mid not in access.allowed_machines:
            continue
        if getattr(session, "owner_profile", "") not in ("", profile_key):
            continue
        if session.id in seen:
            continue
        seen.add(session.id)
        rows.append(_redact_process_result(session))
    return json.dumps({"success": True, "processes": rows}, ensure_ascii=False)


def dispatch_remote_tool(tool_name: Any, arguments: Any, *, session_id: str = "") -> str:
    """Dispatch one remote-node tool with live policy re-evaluation. Returns a JSON string."""
    if not isinstance(tool_name, str) or tool_name not in REMOTE_NODE_MCP_TOOLS:
        return _error("Unknown remote tool.", code="invalid_tool")
    try:
        args = prepare_remote_arguments(tool_name, arguments)
    except RemoteToolError as exc:
        return _error(str(exc), code="invalid_arguments")

    if tool_name == "remote_machines":
        return _remote_machines(args, session_id=session_id)

    if tool_name == "remote_process" and args["action"] == "list" and not args.get("machine"):
        blocked = _policy_preflight(tool_name, args)
        if blocked:
            _audit(tool_name, "", args, "policy_blocked", "denied", session_id=session_id)
            return _error(blocked, code="policy_blocked")
        _audit(tool_name, "", args, "allowed_by_policy", "allowed", session_id=session_id)
        result = _list_processes_all(args, session_id=session_id)
        _audit(tool_name, "", args, "allowed_by_policy", "completed", session_id=session_id)
        return result

    try:
        machine_id, policy, entry = _resolve_live_machine(args.get("machine"))
    except RemoteToolError as exc:
        _audit(tool_name, str(args.get("machine") or ""), args, "denied_by_policy", "denied", session_id=session_id)
        return _error(str(exc), code="machine_denied")

    target = str(entry.get("host") or "")
    blocked = _policy_preflight(tool_name, args)
    if blocked:
        _audit(tool_name, machine_id, args, "policy_blocked", "denied", session_id=session_id, target=target)
        return _error(blocked, code="policy_blocked")

    from tools.user_device.remote_policy import RemoteNodePolicyError, verify_ssh_drift  # health: allow PLC0415 -- lazy import avoids a tool-discovery/import cycle
    try:
        verify_ssh_drift(entry)
    except RemoteNodePolicyError as exc:
        _audit(tool_name, machine_id, args, "drift_refused", "denied", session_id=session_id, target=target)
        return _error(f"SSH target drift refused for machine {machine_id!r}: {exc}", code="drift_refused")

    executor = _TRANSPORT_EXECUTORS.get(policy.kind)
    if executor is None:
        _audit(tool_name, machine_id, args, "unsupported_transport", "denied", session_id=session_id, target=target)
        return _error(f"Unsupported remote transport kind {policy.kind!r}.", code="unsupported_transport")

    decision = f"allowed_by_policy:{policy.approval_mode}"
    _audit(tool_name, machine_id, args, decision, "allowed", session_id=session_id, target=target)
    try:
        result = executor(tool_name, machine_id, policy, entry, args, session_id=session_id)
    except RemoteToolError as exc:
        _audit(tool_name, machine_id, args, decision, "refused", session_id=session_id, target=target)
        return _error(str(exc), code="remote_refused")
    except Exception as exc:  # health: allow BLE001 -- tool failures become a public error result, logged in _safe_text callers
        _audit(tool_name, machine_id, args, decision, "error", session_id=session_id, target=target)
        return _error(_safe_text(exc), code="tool_failed")
    _audit(tool_name, machine_id, args, decision, "completed", session_id=session_id, target=target)
    return result if isinstance(result, str) else _success(result)


# Closed transport registry: only SSH is accepted in Steps 1–2. Step 3 will register
# ``local_socket`` explicitly with its own trust tier and approval class; no dynamic
# import by string, ever.
_TRANSPORT_EXECUTORS: dict[str, Callable[..., str]] = {
    "ssh": lambda tool_name, machine_id, policy, entry, args, *, session_id: _run_remote_ssh(
        tool_name, machine_id, policy, entry, args, session_id=session_id),
}
