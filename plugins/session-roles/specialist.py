"""Create a visible session and tag it with a validated role."""

from __future__ import annotations

import asyncio
import contextvars
import logging
import threading
from pathlib import Path
from typing import Any, Callable
from uuid import uuid4

from hermes_constants import get_hermes_home

from .events import emit_assignments
from .store import (
    CWD_MISSING,
    GATEWAY_DOWN,
    RoleError,
    RoleValidationError,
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

    Imported from the loaded plugin when available; otherwise the sibling ``policy.py`` is loaded
    standalone (it imports nothing from its own plugin), so this stays fail-open when model-routing
    is disabled or absent. First-load is locked and marked done only after the result is stored, so
    concurrent session creation never sees a half-initialised cache.
    """
    global _POLICY_MODULE, _POLICY_MODULE_TRIED
    if _POLICY_MODULE_TRIED:
        return _POLICY_MODULE
    with _POLICY_MODULE_LOCK:
        if _POLICY_MODULE_TRIED:
            return _POLICY_MODULE
        module = None
        try:
            from hermes_plugins.model_routing import policy as policy_mod

            module = policy_mod
        except Exception:  # health: allow BLE001 -- optional plugin; fall back to the sibling policy module
            logger.debug("model-routing policy import unavailable", exc_info=True)
        if module is None:
            import importlib.util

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


def _policy_defaults(role_name: str, model: str | None, provider: str | None) -> tuple[str | None, str | None]:
    """Fill omitted model/provider live from model-policy.yaml. Explicit pins always win."""
    if _is_explicit(model) or _is_explicit(provider):
        return model, provider
    module = _model_policy_module()
    if module is None:
        return model, provider
    try:
        resolved = module.resolve_role(role_name)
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


def _gateway_create(payload: dict[str, Any]) -> dict[str, Any]:
    from hermes_cli.gateway_runtime import discover_gateway_endpoint

    found = discover_gateway_endpoint(get_hermes_home(), timeout=2.0)
    endpoint = getattr(found, "endpoint", None)
    if getattr(found, "state", None) != "ready" or endpoint is None:
        raise RoleError(GATEWAY_DOWN)

    async def run() -> Any:
        from hermes_cli.gateway_client import connect_gateway

        async with connect_gateway(endpoint) as client:
            return await client.rpc("session.create", **payload)

    result: dict[str, Any] = {}
    error: dict[str, BaseException] = {}

    def target() -> None:
        try:
            result["value"] = asyncio.run(run())
        # health: allow BLE001 -- caller thread re-raises this error
        except Exception as exc:
            error["exc"] = exc

    thread = threading.Thread(target=contextvars.copy_context().run, args=(target,))
    thread.start()
    thread.join()
    if "exc" in error:
        raise error["exc"]
    value = result.get("value")
    return value if isinstance(value, dict) else {}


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
    try:
        model, provider = _policy_defaults(clean, model, provider)
        payload = build_create_payload(title, cwd=cwd, model=model, provider=provider)
    except RoleError as exc:
        return {"ok": False, "error": str(exc)}
    try:
        if session_create is not None:
            result = session_create(payload)
        else:
            result = _gateway_create(payload)
    except RoleError as exc:
        return {"ok": False, "error": str(exc)}
    # health: allow BLE001 -- gateway errors stay type-only in the log
    except Exception as exc:
        logger.error("session-roles session create failed: %s", type(exc).__name__)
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
    emit_assignments(durable, clean)
    return {"ok": True, "session_id": durable, "title": title, "role": clean}
