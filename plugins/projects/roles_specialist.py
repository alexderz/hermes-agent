"""Create a visible session and tag it with a validated role."""

from __future__ import annotations

import importlib.util
import logging
import threading
from pathlib import Path
from typing import Any, Callable
from uuid import uuid4

from .roles_store import (
    CWD_MISSING,
    GATEWAY_DOWN,
    RoleError,
    RoleValidationError,
    active_scope,
    emit_event,
    explicit_entry,
    put_assignment,
    read_role,
    validate_role_name,
    validation_error,
)

logger = logging.getLogger(__name__)

_POLICY_MODULE: Any = None
_POLICY_MODULE_TRIED = False
_POLICY_MODULE_LOCK = threading.Lock()


def _is_explicit(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _model_policy_module() -> Any:
    """The model-routing policy module, or None. Never raises.

    The sibling ``policy.py`` imports nothing from its own plugin, so this stays
    fail-open when model-routing is disabled or absent. First-load is locked and
    marked done only after the result is stored, so concurrent session creation
    never sees a half-initialised cache.
    """
    global _POLICY_MODULE, _POLICY_MODULE_TRIED
    if _POLICY_MODULE_TRIED:
        return _POLICY_MODULE
    with _POLICY_MODULE_LOCK:
        if _POLICY_MODULE_TRIED:
            return _POLICY_MODULE
        module = None
        path = Path(__file__).resolve().parents[1] / "model-routing" / "policy.py"
        try:
            spec = importlib.util.spec_from_file_location("_hermes_model_policy", path)
            if spec is not None and spec.loader is not None:
                loaded = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(loaded)
                module = loaded
        except Exception:  # health: allow BLE001 -- a missing or broken sibling file leaves defaults unchanged
            logger.debug("sibling model-policy module unavailable", exc_info=True)
        _POLICY_MODULE = module
        _POLICY_MODULE_TRIED = True
        return _POLICY_MODULE


def _policy_defaults(
    role_name: str, model: str | None, provider: str | None, *, home: Path | None = None
) -> tuple[str | None, str | None]:
    """Fill omitted model/provider live from model-policy.yaml. Explicit pins always win."""
    if _is_explicit(model) or _is_explicit(provider):
        return model, provider
    module = _model_policy_module()
    if module is None:
        return model, provider
    try:
        resolved = module.resolve_role(role_name, home=home)
    except Exception:  # health: allow BLE001 -- an unreadable policy must not break session creation
        logger.debug("model policy resolve failed", exc_info=True)
        return model, provider
    if not isinstance(resolved, dict) or not resolved.get("found"):
        return model, provider
    if resolved.get("paused"):
        reason = resolved.get("hold_reason") or f"pool {resolved.get('pool')!r} is not available"
        raise RoleError(f"pool_paused: {reason}")
    return resolved.get("model") or model, resolved.get("provider") or provider


def build_create_payload(
    title: str,
    cwd: str | None = None,
    model: str | None = None,
    provider: str | None = None,
) -> dict[str, Any]:
    """Canonical ``session.create`` fields. ``source`` is omitted so the owner defaults to cli."""
    payload: dict[str, Any] = {
        "title": title,
        "request_id": f"session-role-{uuid4().hex}",
    }
    if cwd:
        try:
            resolved = Path(cwd).expanduser().resolve(strict=False)
        except OSError:
            resolved = Path(cwd).expanduser()
        if not resolved.is_dir():
            raise RoleError(CWD_MISSING)
        payload["cwd"] = str(resolved)
        payload["cwd_explicit"] = True
    if isinstance(model, str) and model.strip():
        payload["model"] = model.strip()
    if isinstance(provider, str) and provider.strip():
        payload["provider"] = provider.strip()
    return payload


def create_tagged_session(
    name: str,
    title: str,
    cwd: str | None = None,
    model: str | None = None,
    provider: str | None = None,
    *,
    session_create: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    try:
        clean = validate_role_name(name)
    except RoleValidationError as exc:
        return {"ok": False, "error": str(exc)}
    inspection = read_role(clean)
    if inspection.missing:
        return {
            "ok": False,
            "error": f"Unknown role {clean!r}. No session was created.",
        }
    if not inspection.valid:
        return {
            "ok": False,
            "error": f"{validation_error(inspection)} No session was created.",
        }
    scope = active_scope()
    try:
        model, provider = _policy_defaults(
            clean, model, provider, home=scope.profile_home
        )
        payload = build_create_payload(title, cwd=cwd, model=model, provider=provider)
    except RoleError as exc:
        return {"ok": False, "error": str(exc)}
    try:
        if session_create is not None:
            result = session_create(payload)
        else:
            sessions = scope.sessions
            if sessions is None:
                return {"ok": False, "error": GATEWAY_DOWN}
            created = sessions.create_session(
                title=str(payload["title"]),
                cwd=payload.get("cwd"),
                model=payload.get("model"),
                provider=payload.get("provider"),
                request_id=payload.get("request_id"),
            )
            if getattr(created, "available", True) is False:
                return {"ok": False, "error": GATEWAY_DOWN}
            result = {
                "session_id": getattr(created, "session_id", "") or "",
                "stored_session_id": getattr(created, "stored_session_id", None),
            }
    except RoleError as exc:
        return {"ok": False, "error": str(exc)}
    # health: allow BLE001 -- gateway errors stay type-only in the log
    except Exception as exc:
        logger.error("session roles session create failed: %s", type(exc).__name__)
        return {
            "ok": False,
            "error": "Could not create a session. No role was assigned.",
        }
    if not isinstance(result, dict):
        result = {}
    session_id = result.get("stored_session_id") or result.get("session_id")
    if not session_id:
        return {
            "ok": False,
            "error": "Gateway did not return a session id. No role was assigned.",
        }
    durable = str(session_id)
    put_assignment(durable, explicit_entry(clean))
    emit_event("assignments.changed", {"conversation_id": durable, "role": clean})
    return {"ok": True, "session_id": durable, "title": title, "role": clean}


__all__ = [
    "_model_policy_module",
    "_policy_defaults",
    "build_create_payload",
    "create_tagged_session",
]
