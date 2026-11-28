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
