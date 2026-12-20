"""T3 provider dashboard backend, mounted at ``/api/plugins/t3-provider/``.

Exposes project/session sync to T3 Code for the active profile. Every route
checks that ``t3-provider`` is enabled in that profile's ``config.yaml`` and
returns HTTP 403 ``{"ok": false, "error": "plugin_disabled"}`` otherwise.
Request bodies are strictly validated; tokens, pairing codes and raw exception
details are never returned.
"""

from __future__ import annotations

import importlib
import json
import sys
import threading
import types
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from hermes_constants import get_hermes_home

PLUGIN_ID = "t3-provider"

router = APIRouter()

_ROOT = Path(__file__).resolve().parent.parent
_PACKAGE_NAME = "_t3_provider_dashboard_pkg"
_IMPORT_LOCK = threading.Lock()

_SECRET_FIELDS = frozenset(
    {
        "token",
        "access_token",
        "refresh_token",
        "pairing_code",
        "password",
        "secret",
        "api_key",
        "apikey",
        "credential",
        "credentials",
        "value",
        "code",
    }
)
_SECRET_MARKERS = ("secret", "token", "password", "credential", "pairing", "api_key", "apikey")
_SYNC_ALLOWED = frozenset({"project_id", "slug", "all", "host", "with_sessions", "dry_run"})
_OPEN_ALLOWED = frozenset({"session_id", "host", "force_new", "seed_history"})


def _workspace_module() -> Any:
    """Load the plugin's workspace_sync module under a private package."""
    with _IMPORT_LOCK:
        if _PACKAGE_NAME not in sys.modules:
            package = types.ModuleType(_PACKAGE_NAME)
            package.__path__ = [str(_ROOT)]  # type: ignore[attr-defined]
            package.__package__ = _PACKAGE_NAME
            sys.modules[_PACKAGE_NAME] = package
        return importlib.import_module(f"{_PACKAGE_NAME}.workspace_sync")


def _refuse(status: int, error: str) -> JSONResponse:
    return JSONResponse(status_code=status, content={"ok": False, "error": error})


def _profile_config(home: Path) -> dict[str, Any]:
    path = home / "config.yaml"
    try:
        if not path.is_file():
            return {}
        text = path.read_text(encoding="utf-8")
    except OSError:
        return {}
    try:
        from hermes_yaml import safe_load

        data = safe_load(text)
    except Exception:  # health: allow BLE001 -- malformed profile config fails closed
        return {}
    return dict(data) if isinstance(data, Mapping) else {}


def _plugin_enabled(config: Mapping[str, Any]) -> bool:
    plugins = config.get("plugins")
    if not isinstance(plugins, Mapping):
        return False
    disabled = plugins.get("disabled")
    if isinstance(disabled, list) and PLUGIN_ID in disabled:
        return False
    entries = plugins.get("entries")
    entry = entries.get(PLUGIN_ID) if isinstance(entries, Mapping) else None
    if isinstance(entry, Mapping) and entry.get("enabled") is False:
        return False
    enabled = plugins.get("enabled")
    if isinstance(enabled, list) and PLUGIN_ID in enabled:
        return True
    return isinstance(entry, Mapping) and entry.get("enabled") is True


def _enabled_refusal(home: Path, config: Mapping[str, Any]) -> JSONResponse | None:
    if _plugin_enabled(config):
        return None
    return _refuse(403, "plugin_disabled")


def _is_secret_field(key: str) -> bool:
    lowered = key.strip().lower()
    if lowered in _SECRET_FIELDS:
        return True
    return any(marker in lowered for marker in _SECRET_MARKERS)


async def _parse_body(
    request: Request,
    allowed: frozenset[str],
) -> tuple[dict[str, Any] | None, JSONResponse | None]:
    raw = await request.body()
    if not raw:
        return {}, None
    try:
        data = json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        return None, _refuse(400, "invalid_json")
    if not isinstance(data, dict):
        return None, _refuse(400, "invalid_body")
    keys = set(data)
    if any(_is_secret_field(str(key)) for key in keys):
        return None, _refuse(400, "secret_field_refused")
    if keys - allowed:
        return None, _refuse(400, "unexpected_field")
    return data, None


def _bad_type(name: str) -> JSONResponse:
    return _refuse(400, f"invalid_{name}")


def _optional_bool(body: Mapping[str, Any], name: str) -> tuple[bool, JSONResponse | None]:
    if name not in body:
        return False, None
    value = body[name]
    if not isinstance(value, bool):
        return False, _bad_type(name)
    return value, None


def _optional_string(body: Mapping[str, Any], name: str) -> tuple[str | None, JSONResponse | None]:
    if name not in body:
        return None, None
    value = body[name]
    if not isinstance(value, str) or not value.strip():
        return None, _bad_type(name)
    return value.strip(), None


def _map_error(ws: Any, exc: BaseException) -> JSONResponse:
    if isinstance(exc, ws.T3ProjectNotFoundError):
        return _refuse(404, "project_not_found")
    if isinstance(exc, ws.T3SessionNotFoundError):
        return _refuse(404, "session_not_found")
    if isinstance(exc, ws.T3AuthError):
        return _refuse(502, "t3_auth_failed")
    if isinstance(exc, ws.T3ConnectionError):
        return _refuse(503, "t3_unavailable")
    if isinstance(exc, ws.T3TransportSecurityError):
        return _refuse(502, "t3_transport_error")
    if isinstance(exc, ws.T3TokenStoreError):
        return _refuse(400, "token_store_error")
    if isinstance(exc, ws.T3RpcError):
        return _refuse(502, "t3_rpc_failed")
    if isinstance(exc, ws.T3ConfigError):
        return _refuse(400, "invalid_config")
    if isinstance(exc, ws.T3SyncError):
        message = str(exc).lower()
        if "no reachable" in message or "not paired" in message or "connect" in message:
            return _refuse(503, "t3_unavailable")
        return _refuse(400, "sync_failed")
    return _refuse(500, "internal_error")


@router.get("/hosts")
async def list_hosts() -> Any:
    home = Path(get_hermes_home())
    config = _profile_config(home)
    refusal = _enabled_refusal(home, config)
    if refusal is not None:
        return refusal
    ws = _workspace_module()
    try:
        hosts = await ws.list_t3_hosts(config=config, hermes_home=home)
        provider_config = ws.T3ProviderConfig.from_dict(config)
    except Exception as exc:  # health: allow BLE001 -- HTTP boundary maps any error to a safe code
        return _map_error(ws, exc)
    default_local_host = provider_config.local_host_alias
    web_url = ws._scrub_url(provider_config.web_url_for_host(default_local_host))
    return {
        "ok": True,
        "hosts": hosts,
        "default_local_host": default_local_host,
        "web_url": web_url,
    }


@router.post("/sync-project")
async def sync_project(request: Request) -> Any:
    home = Path(get_hermes_home())
    config = _profile_config(home)
    refusal = _enabled_refusal(home, config)
    if refusal is not None:
        return refusal
    body, refusal = await _parse_body(request, _SYNC_ALLOWED)
    if refusal is not None or body is None:
        return refusal

    project_id, refusal = _optional_string(body, "project_id")
    if refusal is not None:
        return refusal
    slug, refusal = _optional_string(body, "slug")
    if refusal is not None:
        return refusal
    host, refusal = _optional_string(body, "host")
    if refusal is not None:
        return refusal
    sync_all, refusal = _optional_bool(body, "all")
    if refusal is not None:
        return refusal
    with_sessions, refusal = _optional_bool(body, "with_sessions")
    if refusal is not None:
        return refusal
    dry_run, refusal = _optional_bool(body, "dry_run")
    if refusal is not None:
        return refusal

    chosen = sum(1 for item in (project_id, slug, sync_all is True) if item)
    if chosen != 1:
        return _refuse(400, "invalid_selector")

    ws = _workspace_module()
    try:
        if sync_all:
            result = await ws.sync_all_projects_to_t3(
                host=host,
                with_sessions=with_sessions,
                dry_run=dry_run,
                config=config,
                hermes_home=home,
            )
        else:
            result = await ws.sync_project_to_t3(
                project_id or slug,
                host=host,
                with_sessions=with_sessions,
                dry_run=dry_run,
                config=config,
                hermes_home=home,
            )
    except Exception as exc:  # health: allow BLE001 -- HTTP boundary maps any error to a safe code
        return _map_error(ws, exc)
    return result


@router.post("/open-session")
async def open_session(request: Request) -> Any:
    home = Path(get_hermes_home())
    config = _profile_config(home)
    refusal = _enabled_refusal(home, config)
    if refusal is not None:
        return refusal
    body, refusal = await _parse_body(request, _OPEN_ALLOWED)
    if refusal is not None or body is None:
        return refusal

    session_id, refusal = _optional_string(body, "session_id")
    if refusal is not None:
        return refusal
    if session_id is None:
        return _refuse(400, "missing_session_id")
    host, refusal = _optional_string(body, "host")
    if refusal is not None:
        return refusal
    force_new, refusal = _optional_bool(body, "force_new")
    if refusal is not None:
        return refusal
    seed_history, refusal = _optional_bool(body, "seed_history")
    if refusal is not None:
        return refusal

    ws = _workspace_module()
    try:
        result = await ws.open_session_in_t3(
            session_id,
            host=host,
            force_new=force_new,
            seed_history=seed_history,
            config=config,
            hermes_home=home,
        )
    except Exception as exc:  # health: allow BLE001 -- HTTP boundary maps any error to a safe code
        return _map_error(ws, exc)
    return result
