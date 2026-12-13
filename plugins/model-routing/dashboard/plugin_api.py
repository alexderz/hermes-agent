"""model-routing dashboard backend, mounted at /api/plugins/model-routing/. Read-only."""
from __future__ import annotations

import asyncio
import importlib.util
import sys
import threading
import time
from pathlib import Path

from fastapi import APIRouter

router = APIRouter()
_ROOT = Path(__file__).resolve().parent.parent


def _core():
    """Load the plugin directory as a private package so core.py's relative imports work."""
    pkg = "_model_routing_dashboard_pkg"
    if pkg not in sys.modules:
        spec = importlib.util.spec_from_file_location(pkg, _ROOT / "__init__.py",
                                                      submodule_search_locations=[str(_ROOT)])
        m = importlib.util.module_from_spec(spec)
        sys.modules[pkg] = m
        spec.loader.exec_module(m)
    return importlib.import_module(pkg + ".core")


def _policy():
    _core()
    return importlib.import_module("_model_routing_dashboard_pkg.policy")


_REFRESH_LOCK = threading.Lock()
_REFRESH_MIN_S = 60.0
_last_refresh = 0.0


def _payload(core, s):
    policy = _policy()
    document = policy.load_policy()
    summary = policy.summarize_policy(document)
    return {
        "written_at": s.get("written_at"),
        "cards": core.cards(s) if s else [],
        "openrouter": (s.get("openrouter") or {}).get("spend"),
        "cheaperinference": s.get("cheaperinference") or {},
        "pick": None,
        "on_demand": {"active": False, "reason": "fuel-gauge mode"},
        "warning": s.get("warning"),
        "policy": summary,
        "text": core.render_text(s),
    }


@router.get("/state")
async def state():
    core = _core()
    return _payload(core, core.load_state())


@router.get("/policy")
async def policy_state():
    """Live role-to-model policy plus every role resolved against it. Read-only."""
    policy = _policy()
    document = policy.load_policy()
    summary = policy.summarize_policy(document)
    roles = summary["roles"] if summary else {}
    return {
        "present": document is not None,
        "path": str(policy.policy_path()),
        "policy": summary,
        "resolved_roles": {name: policy.resolve_role(name, document) for name in roles},
        "summary": summary,
    }


def _collect_once():
    global _last_refresh
    core = _core()
    with _REFRESH_LOCK:
        if time.monotonic() - _last_refresh >= _REFRESH_MIN_S:
            core.collect()
            _last_refresh = time.monotonic()
        return _payload(core, core.load_state())


@router.post("/refresh")
async def refresh():
    """Read every provider now (read-only quota GETs, no tokens); at most once a minute."""
    return await asyncio.to_thread(_collect_once)


@router.get("/models-24h")
async def models_24h():
    """Read-only 24-hour model usage from Hermes's existing state.db."""
    core = _core()
    return await asyncio.to_thread(core.model_usage_24h)
