"""Authenticated main-host API for preview mount lifecycle (C2).

``POST /api/preview/mounts`` resolves a requested file, validates it against the
same sensitivity/containment guards the file browser uses, computes an ancestor-safe
mount root, and returns either a preview-origin URL or a graceful fallback. The route
only exists on the browser-hosted Webapp surface and is never reachable on a preview
origin itself.
"""
from __future__ import annotations

import asyncio
import os
import re
from pathlib import Path, PurePath
from typing import Any, Optional

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from hermes_cli import browser_credential
from hermes_cli import preview_mounts
from hermes_cli import web_server_file_tickets as file_tickets
from hermes_cli import webapp_sign_in

router = APIRouter()

_NO_STORE = {"Cache-Control": "no-store"}
_MOUNT_ID_RE = re.compile(r"^[0-9a-f]{32}$")


class PreviewMountRequest(BaseModel):
    path: str
    session_id: Optional[str] = None
    profile: Optional[str] = None


def _fallback(reason: str) -> JSONResponse:
    return JSONResponse({"mode": "fallback", "fallback_reason": reason}, headers=_NO_STORE)


async def _config_for_request(request: Request) -> preview_mounts.PreviewOriginConfig:
    config = getattr(request.app.state, "preview_origin_config", None)
    if config is not None:
        return config
    trusted = getattr(request.app.state, "trusted_public_hosts", frozenset())
    public = getattr(request.app.state, "listener_public_url", None)
    return await asyncio.to_thread(
        preview_mounts.resolve_preview_origin_config, None,
        public_url=public, trusted_public_hosts=trusted,
    )


def _owner_home(profile: Optional[str]) -> Path:
    from hermes_cli.web_routers.sessions import _history_profile_home
    return Path(_history_profile_home(profile))


def _prepare_target(requested_path: str, target: Path, profile_home: Optional[Path],
                    session: Optional[dict], owner: Path) -> dict[str, Any]:
    """Validate *target* off the event loop and capture its mount root and authority."""
    from hermes_cli.web_routers.files import (
        _fs_regular_file, _is_local_sensitive_path, _is_sensitive_path, _link_chain,
        _refuse_live_database,
    )
    from hermes_cli.web_server_files import _hosted_fs_read_guard
    from hermes_constants import named_profile_home

    if preview_mounts.is_vcs_metadata_path(requested_path):
        raise HTTPException(status_code=403, detail="Version control metadata is not previewable")
    hops = _link_chain(target)
    if hops is None or any(
        preview_mounts.is_vcs_metadata_path(hop) or _is_sensitive_path(hop) for hop in hops
    ):
        raise HTTPException(status_code=403, detail="Sensitive file is not previewable")
    real = Path(os.path.realpath(target))
    if preview_mounts.is_vcs_metadata_path(real) or preview_mounts.is_vcs_metadata_path(target):
        raise HTTPException(status_code=403, detail="Version control metadata is not previewable")
    _hosted_fs_read_guard(real)
    if _is_sensitive_path(PurePath(requested_path.replace("\\", "/"))) or _is_local_sensitive_path(real):
        raise HTTPException(status_code=403, detail="Sensitive file is not previewable")
    _checked, _stat = _fs_regular_file(target, profile_home)
    real = Path(os.path.realpath(_checked))
    _refuse_live_database(real)
    session_cwd = str((session or {}).get("cwd") or "")
    mount_root, single_file_only = preview_mounts.resolve_mount_root(real, session_cwd)
    try:
        entry_rel = real.relative_to(mount_root).as_posix()
    except ValueError:
        mount_root, single_file_only = real.parent, True
        entry_rel = real.name
    homes: list[Path] = []
    for home in (owner, named_profile_home(real), named_profile_home(mount_root)):
        if home is not None and Path(home) not in homes:
            homes.append(Path(home))
    authority = file_tickets.FileAuthority(target=mount_root, homes=tuple(homes))
    authority.check_live()
    hints = preview_mounts.extract_html_entry_hints(real) if real.suffix.lower() in {".html", ".htm"} else {}
    return {
        "mount_root": mount_root,
        "single_file_only": single_file_only,
        "entry_rel_path": entry_rel,
        "mime_type": preview_mounts.preview_mime_type(real),
        "entry_hints": hints,
        "authority": authority,
    }


def _credential_binding(request: Request) -> tuple[Optional[str], bool]:
    from hermes_cli.dashboard_auth.cookies import read_session_cookies

    generation = webapp_sign_in.sign_in_of(request)
    if generation is None:
        token = file_tickets.session_token_of(request)
        if token is not None:
            generation = browser_credential.generation_of(token)
    cookie_authenticated = bool(
        getattr(request.state, "session", None)
        and any(read_session_cookies(request, webapp_sign_in.cookie_gateway(request)))
    )
    return generation, cookie_authenticated


def _mount_payload(config: preview_mounts.PreviewOriginConfig,
                   mount: preview_mounts.PreviewMount) -> dict[str, Any]:
    return {
        "mode": "mount",
        "mount_id": mount.mount_id,
        "preview_url": config.preview_url(mount.mount_id, mount.entry_rel_path),
        "preview_origin": config.preview_origin(mount.mount_id),
        "entry_rel_path": mount.entry_rel_path,
        "single_file_only": bool(mount.single_file_only),
        "mime_type": mount.mime_type,
        "idle_ttl_seconds": mount.idle_ttl_seconds,
        "entry_hints": mount.entry_hints,
    }


@router.post("/api/preview/mounts")
async def create_preview_mount(payload: PreviewMountRequest, request: Request):
    from hermes_cli.web_server import _require_token
    from hermes_cli.web_routers.files import (
        _fs_download_path, _fs_owned_session, _fs_profile_home, _remote_fs_backend,
    )

    _require_token(request)
    store = getattr(request.app.state, "preview_mount_store", None)
    if store is None:
        store = preview_mounts.PREVIEW_MOUNTS
    with store._lock:
        start_logout_epoch = store.logout_epoch
    config = await _config_for_request(request)
    if not config.configured:
        return _fallback("unconfigured")
    if not preview_mounts.preview_origin_request_is_safe(config, request):
        return _fallback("unsafe_scheme_or_prefix")
    if not payload.path.strip():
        raise HTTPException(status_code=400, detail="path is required")

    owner = await asyncio.to_thread(_owner_home, payload.profile)
    session = await _fs_owned_session(payload.session_id, payload.profile)
    backend = await asyncio.to_thread(_remote_fs_backend, payload.path, payload.profile)
    if backend is not None:
        return _fallback("ssh_workspace")
    target = await _fs_download_path(payload.path, payload.profile, payload.session_id, session=session)
    profile_home = await asyncio.to_thread(_fs_profile_home, payload.profile)
    try:
        prepared = await asyncio.to_thread(
            _prepare_target, payload.path, target, profile_home, session, owner,
        )
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Preview owner profile is unavailable") from exc
    generation, cookie_authenticated = _credential_binding(request)
    with store._lock:
        if ((generation is not None and not webapp_sign_in.is_current(generation))
                or (cookie_authenticated and store.logout_epoch != start_logout_epoch)):
            raise HTTPException(status_code=401, detail="Signed out")
        mount, _created = store.get_or_mint(
            root=prepared["mount_root"], entry_rel_path=prepared["entry_rel_path"],
            single_file_only=prepared["single_file_only"], mime_type=prepared["mime_type"],
            authority=prepared["authority"], entry_hints=prepared["entry_hints"],
            profile_key=str(payload.profile or ""), generation=generation,
            cookie_authenticated=cookie_authenticated, logout_epoch=store.logout_epoch,
        )
    return JSONResponse(_mount_payload(config, mount), headers=_NO_STORE)


@router.delete("/api/preview/mounts/{mount_id}")
async def delete_preview_mount(mount_id: str, request: Request):
    from hermes_cli.web_server import _require_token

    _require_token(request)
    if not _MOUNT_ID_RE.fullmatch(mount_id):
        raise HTTPException(status_code=400, detail="Invalid preview mount id")
    store = getattr(request.app.state, "preview_mount_store", None)
    if store is None:
        store = preview_mounts.PREVIEW_MOUNTS
    return JSONResponse({"revoked": bool(store.revoke(mount_id))}, headers=_NO_STORE)
