"""Static role-to-model policy, read live from one YAML file.

The policy names the provider and model for each session role and owns the operational switch for
every subscription pool (``normal``, ``pause``, ``substitute``, ``manual_only``). It is deployment
configuration, not state: every reader reads the file fresh from disk, so a long-lived session can
never act on a policy it remembered hours ago.

Path resolution is shared across profiles: a profile's own ``model-policy.yaml`` wins when it is a
real file, otherwise the host root's file applies. System-wide writes go to the host root.

This module deliberately imports nothing from the rest of the plugin so other plugins can load it
standalone without the model-routing plugin being enabled.
"""
from __future__ import annotations

import contextlib
import errno
import os
import stat
import tempfile
from pathlib import Path
from typing import Any, Optional

POLICY_FILENAME = "model-policy.yaml"
POOL_STATUSES = ("normal", "pause", "substitute", "manual_only")
_MANUAL_STATUSES = frozenset({"manual_only", "manual"})
_PAUSE_STATUSES = frozenset({"pause", "paused"})


class PolicyError(ValueError):
    """A policy read or write that cannot be completed as asked."""


def _yaml_load(text: str) -> Any:
    try:
        from hermes_yaml import safe_load
    except ImportError:
        try:
            import yaml
        except ImportError as exc:
            raise PolicyError("no YAML reader is available") from exc
        return yaml.safe_load(text)
    return safe_load(text)


def _yaml_dump(data: dict[str, Any]) -> str:
    try:
        from hermes_yaml import safe_dump
    except ImportError:
        try:
            import yaml
        except ImportError as exc:
            raise PolicyError("no YAML writer is available") from exc
        return yaml.safe_dump(data, sort_keys=False)
    return safe_dump(data, sort_keys=False)


def _clean(value: Any) -> Optional[str]:
    if not isinstance(value, str):
        return None
    text = value.strip()
    return text or None


def _text(value: Any) -> Optional[str]:
    """JSON-safe text for display fields; YAML may hand back dates, numbers or booleans."""
    if value is None:
        return None
    if isinstance(value, str):
        return value.strip() or None
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def _regular_file(path: Path) -> bool:
    try:
        return stat.S_ISREG(path.lstat().st_mode)
    except OSError:
        return False


def _read_regular_file(path: Path) -> Optional[str]:
    """Read UTF-8 text from a regular file, refusing symlinks and special files.

    ``None`` means the file does not exist. A symlink, directory or unreadable
    file raises ``PolicyError`` so callers can refuse cleanly instead of
    following a link or crashing on corrupt bytes.
    """
    try:
        st = path.lstat()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise PolicyError(f"policy file cannot be inspected: {path}") from exc
    if stat.S_ISLNK(st.st_mode):
        raise PolicyError(f"policy file is a symlink: {path}")
    if not stat.S_ISREG(st.st_mode):
        raise PolicyError(f"policy path is not a regular file: {path}")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(path), flags)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise PolicyError(f"policy file is a symlink: {path}") from exc
        raise PolicyError(f"policy file cannot be read: {path}") from exc
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise PolicyError(f"policy path is not a regular file: {path}")
        with os.fdopen(fd, "r", encoding="utf-8") as handle:
            fd = -1
            try:
                return handle.read()
            except UnicodeDecodeError as exc:
                raise PolicyError(f"policy file is not UTF-8 text: {path}") from exc
    finally:
        if fd >= 0:
            os.close(fd)


def active_home(home: Any = None) -> Path:
    if home is not None:
        return Path(home).expanduser()
    try:
        from hermes_constants import get_hermes_home
    except ImportError:
        fallback = os.environ.get("HERMES_HOME") or Path.home() / ".hermes"  # health: allow HX001 -- only when hermes_constants is unavailable to a standalone load
        return Path(fallback)
    return Path(get_hermes_home())


def host_root(home: Any = None) -> Path:
    """The host root that owns *home*: ``<root>/profiles/<name>`` unwraps to ``<root>``."""
    active = active_home(home)
    if active.parent.name == "profiles":
        return active.parent.parent
    return active


def policy_path(home: Any = None) -> Path:
    """Live policy file: a profile's own regular file wins, else the host root's file.

    A symlinked or non-regular profile entry is never followed; it falls back to
    the host-root path, where ``load_policy`` reports a refusal.
    """
    profile = active_home(home) / POLICY_FILENAME
    if _regular_file(profile):
        return profile
    return default_write_path(home)


def default_write_path(home: Any = None) -> Path:
    """Where a system-wide policy change lands: one shared file at the host root."""
    return host_root(home) / POLICY_FILENAME


def load_policy(home: Any = None) -> Optional[dict[str, Any]]:
    """Read the policy fresh from disk. ``None`` only when no policy file exists."""
    path = policy_path(home)
    base: dict[str, Any] = {"version": 1, "roles": {}, "pools": {}, "manual_only": [], "path": str(path)}
    try:
        text = _read_regular_file(path)
    except PolicyError as exc:
        base["error"] = str(exc)
        return base
    if text is None:
        return None
    if not text.strip():
        base["error"] = "empty policy file"
        return base
    try:
        data = _yaml_load(text)
    except Exception as exc:  # health: allow BLE001 -- a bad policy file is reported, never raised at callers
        base["error"] = f"malformed YAML ({type(exc).__name__})"
        return base
    if data is None:
        return base
    if not isinstance(data, dict):
        base["error"] = "policy root is not a mapping"
        return base
    out: dict[str, Any] = dict(data)
    out.pop("error", None)  # an untrusted key never masquerades as a parser error
    out.setdefault("version", 1)
    roles: dict[str, Any] = {}
    raw_roles = out.get("roles")
    if isinstance(raw_roles, dict):
        for name, spec in raw_roles.items():
            key = str(name).strip().casefold()
            if key:
                roles[key] = spec
    elif raw_roles is not None:
        base["error"] = "roles is not a mapping"
    out["roles"] = roles
    raw_pools = out.get("pools")
    out["pools"] = {str(k).strip(): v for k, v in raw_pools.items() if str(k).strip()} if isinstance(raw_pools, dict) else {}
    raw_manual = out.get("manual_only")
    out["manual_only"] = [row for row in raw_manual if isinstance(row, dict)] if isinstance(raw_manual, list) else []
    out["path"] = str(path)
    if "error" in base:
        out["error"] = base["error"]
    return out


def _pool_entry(policy: Optional[dict[str, Any]], pool_id: Optional[str]) -> dict[str, Any]:
    if not isinstance(policy, dict) or not pool_id:
        return {}
    pools = policy.get("pools")
    if not isinstance(pools, dict):
        return {}
    entry = pools.get(pool_id)
    return entry if isinstance(entry, dict) else {}


def pool_status(policy: Optional[dict[str, Any]], pool_id: Optional[str]) -> str:
    """Operational status for one pool; a pool with no entry is ``normal``."""
    status = _clean(_pool_entry(policy, pool_id).get("status"))
    return status.casefold() if status else "normal"


def resolve_role(role_name: str, policy: Optional[dict[str, Any]] = None, *,
                 home: Any = None) -> dict[str, Any]:
    """Resolve one role against the live policy.

    ``paused`` is True for ``pause``, ``manual_only``, a substitute pool with no usable
    substitute, and an unknown status: a caller must hold rather than silently downgrade.
    """
    key = str(role_name or "").strip().casefold()
    if policy is None:
        policy = load_policy(home)
    roles = policy.get("roles") if isinstance(policy, dict) else None
    spec = roles.get(key) if isinstance(roles, dict) else None
    if not isinstance(spec, dict):
        return {"found": False, "role": role_name}
    provider = _clean(spec.get("provider"))
    model = _clean(spec.get("model"))
    pool = _clean(spec.get("pool"))
    status = pool_status(policy, pool)
    out: dict[str, Any] = {
        "found": True,
        "role": key,
        "pool": pool,
        "status": status,
        "paused": False,
        "substitute_active": False,
        "provider": provider,
        "model": model,
    }
    if status.casefold() in _PAUSE_STATUSES:
        out.update(paused=True, provider=None, model=None,
                   hold_reason=(f"Pool '{pool}' is paused; wait for recovery or explicitly "
                                f"switch pool status to substitute."))
        return out
    if status.casefold() in _MANUAL_STATUSES:
        out.update(paused=True, provider=None, model=None,
                   hold_reason=f"Pool '{pool}' is manual-only; request it explicitly to use it.")
        return out
    if status == "substitute":
        substitute = _pool_entry(policy, pool).get("substitute")
        sub_provider = _clean(substitute.get("provider")) if isinstance(substitute, dict) else None
        sub_model = _clean(substitute.get("model")) if isinstance(substitute, dict) else None
        if not sub_provider or not sub_model:
            out.update(status="substitute", paused=True, provider=None, model=None,
                       hold_reason=(f"Pool '{pool}' is set to substitute but has no complete "
                                    f"substitute provider and model."))
            return out
        out.update(substitute_active=True, provider=sub_provider, model=sub_model)
        return out
    if status != "normal":
        out.update(paused=True, provider=None, model=None,
                   hold_reason=f"Pool '{pool}' has unknown status '{status}'; treat it as paused.")
        return out
    return out


def set_pool_status(pool_id: str, status: str, *, provider: Optional[str] = None,
                    model: Optional[str] = None, path: Optional[Path] = None,
                    home: Any = None) -> dict[str, Any]:
    """Set one pool's status and write the policy atomically (0600, ``os.replace``)."""
    pool = str(pool_id or "").strip()
    if not pool:
        raise PolicyError("a pool id is required")
    wanted = str(status or "").strip().casefold()
    if wanted not in POOL_STATUSES:
        raise PolicyError(f"status must be one of {', '.join(POOL_STATUSES)}")
    target = Path(path) if path is not None else default_write_path(home)
    data: dict[str, Any] = {}
    existing_text = _read_regular_file(target)
    if existing_text is not None:
        try:
            raw = _yaml_load(existing_text)
        except Exception as exc:  # health: allow BLE001 -- reported as a PolicyError with the parser type
            raise PolicyError(f"existing policy is not readable YAML ({type(exc).__name__})") from exc
        if raw is None:
            raw = {}
        if not isinstance(raw, dict):
            raise PolicyError("existing policy root is not a mapping")
        data = dict(raw)
    data.setdefault("version", 1)
    pools = data.get("pools")
    if not isinstance(pools, dict):
        pools = {}
    entry = pools.get(pool)
    entry = dict(entry) if isinstance(entry, dict) else {}
    explicit_provider = _clean(provider)
    explicit_model = _clean(model)
    if (explicit_provider and not explicit_model) or (explicit_model and not explicit_provider):
        raise PolicyError("substitute needs both --provider and --model")
    if wanted == "substitute":
        existing = entry.get("substitute")
        existing = existing if isinstance(existing, dict) else {}
        if explicit_provider and explicit_model:
            entry["substitute"] = {"provider": explicit_provider, "model": explicit_model}
        elif not (_clean(existing.get("provider")) and _clean(existing.get("model"))):
            raise PolicyError("substitute needs --provider and --model (or an existing substitute block)")
    entry["status"] = wanted
    pools[pool] = entry
    data["pools"] = pools
    if not isinstance(data.get("roles"), dict):
        data["roles"] = {}
    if not isinstance(data.get("manual_only"), list):
        data["manual_only"] = []
    _write_policy(target, data)
    return {"ok": True, "pool": pool, "status": wanted, "path": str(target),
            "policy": summarize_policy(_with_path(data, target))}


def _with_path(data: dict[str, Any], path: Path) -> dict[str, Any]:
    out = dict(data)
    out["path"] = str(path)
    return out


def _write_policy(path: Path, data: dict[str, Any]) -> None:
    try:
        st = path.lstat()
    except FileNotFoundError:
        st = None
    except OSError as exc:
        raise PolicyError(f"policy file cannot be inspected: {path}") from exc
    if st is not None and (stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode)):
        raise PolicyError(f"policy path is not a regular file: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    text = _yaml_dump(data)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".model-policy-", suffix=".yaml")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def summarize_policy(policy: Optional[dict[str, Any]]) -> Optional[dict[str, Any]]:
    """Compact machine-readable view for state.json, the popover and ``/routing``."""
    if not isinstance(policy, dict):
        return None
    raw_roles = policy.get("roles")
    roles_in: dict[str, Any] = raw_roles if isinstance(raw_roles, dict) else {}
    raw_pools = policy.get("pools")
    pools_in: dict[str, Any] = raw_pools if isinstance(raw_pools, dict) else {}
    roles: dict[str, dict[str, Any]] = {}
    groups: list[dict[str, Any]] = []
    for name, spec in roles_in.items():
        if not isinstance(spec, dict):
            continue
        provider, model, pool = _clean(spec.get("provider")), _clean(spec.get("model")), _clean(spec.get("pool"))
        roles[name] = {"provider": provider, "model": model, "pool": pool}
        group: Optional[dict[str, Any]] = next(
            (g for g in groups if (g["provider"], g["model"]) == (provider, model)), None)
        if group is None:
            group = {"roles": [], "provider": provider, "model": model}
            groups.append(group)
        group["roles"].append(name)
    pools: dict[str, dict[str, Any]] = {}
    for pid, entry in pools_in.items():
        if not isinstance(entry, dict):
            continue
        item: dict[str, Any] = {"status": (_clean(entry.get("status")) or "normal").casefold()}
        substitute = entry.get("substitute")
        if isinstance(substitute, dict) and (_clean(substitute.get("provider")) or _clean(substitute.get("model"))):
            item["substitute"] = {"provider": _clean(substitute.get("provider")),
                                  "model": _clean(substitute.get("model"))}
        pools[pid] = item
    manual: list[dict[str, Any]] = []
    for row in policy.get("manual_only") or []:
        if not isinstance(row, dict):
            continue
        item: dict[str, Any] = {}
        for key in ("provider", "model", "note"):
            text = _text(row.get(key))
            if text is not None:
                item[key] = text
        if item:
            manual.append(item)
    raw_version = policy.get("version", 1)
    if isinstance(raw_version, bool) or not isinstance(raw_version, int):
        raw_version = 1 if raw_version is None else (_text(raw_version) or 1)
    out: dict[str, Any] = {
        "version": raw_version,
        "path": _text(policy.get("path")),
        "roles": roles,
        "role_groups": groups,
        "pools": pools,
        "manual_only": manual,
        "paused_pools": sorted(
            pid for pid, item in pools.items()
            if item["status"] in (_PAUSE_STATUSES | _MANUAL_STATUSES)
        ),
    }
    error_text = _text(policy.get("error"))
    if error_text:
        out["error"] = error_text
    return out


def render_policy_text(policy: Optional[dict[str, Any]]) -> str:
    """Concise plain-text rendering for ``/routing`` and the CLI. Empty when no policy exists."""
    summary = summarize_policy(policy)
    if summary is None:
        return ""
    lines = [f"Role policy ({summary.get('path') or POLICY_FILENAME}):"]
    for group in summary["role_groups"]:
        roles = " / ".join(group["roles"])
        lines.append(f"  {roles} -> {group['provider'] or '?'} / {group['model'] or '?'}")
    if summary["pools"]:
        bits = []
        for pid, entry in summary["pools"].items():
            substitute = entry.get("substitute")
            tail = (f" (substitute {substitute['provider'] or '?'} / {substitute['model'] or '?'})"
                    if substitute else "")
            bits.append(f"{pid} {entry['status']}{tail}")
        lines.append("  Pools: " + "; ".join(bits))
    if summary["manual_only"]:
        lines.append("  Manual only: " + "; ".join(
            f"{row.get('provider') or '?'} / {row.get('model') or '?'}" for row in summary["manual_only"]))
    if summary.get("error"):
        lines.append(f"  Warning: {summary['error']}")
    return "\n".join(lines)
