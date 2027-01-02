"""Per-profile Projects runtime registry (lazy, no I/O at import time)."""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Any, Optional

from .delivery import DeliveryTransport, IntercomToolTransport
from .service import ProjectService

_LOCK = threading.RLock()
_RUNTIMES: dict[str, ProjectService] = {}
_BOUND: dict[str, object] = {}
_TEST_RUNTIME = object()


def _key(data_dir: Path) -> str:
    return str(Path(data_dir).expanduser().resolve())


def _profile_home(services: Any) -> Optional[Path]:
    try:
        home = services.profile_home
    except Exception:  # health: allow BLE001 -- standalone test services may omit profile_home
        return None
    return Path(home) if home else None


def _services_key(services: Any) -> Optional[str]:
    try:
        return _key(Path(services.data_dir))
    except Exception:  # health: allow BLE001 -- standalone test services may omit data_dir
        return None


def _bind(service: ProjectService, services: Any) -> None:
    sessions = getattr(services, "sessions", None)
    if sessions is not None and callable(getattr(sessions, "lineage", None)):
        service.lineage_lookup = lambda sid, reader=sessions: reader.lineage(sid)
    tools = getattr(services, "tools", None)
    if tools is not None and not service._custom_transport:
        service.set_transport(IntercomToolTransport(tools_service=tools), custom=False)
    events = getattr(services, "events", None)
    emit = getattr(events, "emit", None)
    if callable(emit):
        service.set_event_sink(emit)


def runtime_for_context(
    ctx: Any, *, transport: Optional[DeliveryTransport] = None
) -> ProjectService:
    """Resolve (and lazily open) the serving profile's Projects runtime."""
    services = ctx.services
    data_dir = Path(services.data_dir)
    key = _key(data_dir)
    home = _profile_home(services)
    with _LOCK:
        service = _RUNTIMES.get(key)
        bound = _BOUND.get(key)
        if service is not None and bound is _TEST_RUNTIME:
            if transport is not None:
                service.set_transport(transport)
            if service.profile_home is None and home is not None:
                service.profile_home = home
            return service
        if service is None or bound != id(services):
            service = ProjectService(data_dir, transport=transport, profile_home=home)
            _bind(service, services)
            _RUNTIMES[key] = service
            _BOUND[key] = id(services)
        else:
            if transport is not None:
                service.set_transport(transport)
            if service.profile_home is None and home is not None:
                service.profile_home = home
        return service


def set_runtime(data_dir: Path, service: ProjectService) -> None:
    """Register a prepared runtime (used by isolated tests).

    The sentinel keeps ``runtime_for_context`` from replacing the injected runtime
    when a tool call supplies its own services; ``forget_runtime`` clears it.
    """
    key = _key(data_dir)
    with _LOCK:
        _RUNTIMES[key] = service
        _BOUND[key] = _TEST_RUNTIME


def forget_runtime(data_dir: Path) -> None:
    key = _key(data_dir)
    with _LOCK:
        _RUNTIMES.pop(key, None)
        _BOUND.pop(key, None)


def cleanup_services(services: Any) -> None:
    """Drop cached runtimes owned by an unloaded activation's services."""
    key = _services_key(services)
    with _LOCK:
        if key is not None and _BOUND.get(key) == id(services):
            _RUNTIMES.pop(key, None)
            _BOUND.pop(key, None)
        ident = id(services)
        for stale_key in [k for k, bound in _BOUND.items() if bound == ident]:
            _RUNTIMES.pop(stale_key, None)
            _BOUND.pop(stale_key, None)


__all__ = ["cleanup_services", "forget_runtime", "runtime_for_context", "set_runtime"]
