"""model-routing dashboard backend, mounted at /api/plugins/model-routing/. Read-only."""
from __future__ import annotations

import asyncio
import importlib.util
import logging
import math
import re
import sys
import threading
import time
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from fastapi import APIRouter

router = APIRouter()
_ROOT = Path(__file__).resolve().parent.parent
LOGGER = logging.getLogger(__name__)

_SAFE_LOGIN_ID = re.compile(r"^[a-z][a-z0-9_-]{0,47}$")
_SAFE_MODEL_ID = re.compile(r"^[A-Za-z0-9_.-]{1,80}$")
_POOL_IDS = ("agy-gemini", "agy-3p")
_ACCOUNT_STATUSES = frozenset({"ok", "failed", "signed_out"})
_EFFORT_SUFFIXES = ("-xhigh", "-high", "-medium", "-low")
_DEFAULT_STALE_AFTER_S = 7200
# Matches agy/login_accounts.entry_is_fresh: a reading further than 300 s in the future is stale.
_MAX_FUTURE_SKEW_S = 300.0
_PROVIDER_AUTO = frozenset({"", "auto"})
_OVERRIDE_SOURCES = frozenset({"grant", "fallback"})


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


def _finite(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if isinstance(value, int) and value.bit_length() > 1024:
        return None
    try:
        number = float(value)
    except (OverflowError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _percent(value: Any) -> float | None:
    number = _finite(value)
    if number is None or number < 0.0 or number > 100.0:
        return None
    return number


def _parse_iso(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip() or len(value) > 64:
        return None
    try:
        parsed = datetime.fromisoformat(value.strip())
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _iso(value: Any) -> str | None:
    parsed = _parse_iso(value)
    return value.strip() if parsed is not None and isinstance(value, str) else None


def _sanitize_pool(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, Mapping):
        return None
    health = raw.get("health")
    eligible = raw.get("eligible")
    return {
        "health": health.strip()[:32] if isinstance(health, str) and health.strip() else None,
        "eligible": eligible if isinstance(eligible, bool) else None,
        "weekly_left": _percent(raw.get("weekly_left")),
        "short_left": _percent(raw.get("short_left")),
        "weekly_reset_at": _iso(raw.get("weekly_reset_at")),
        "short_reset_at": _iso(raw.get("short_reset_at")),
        "pace": _finite(raw.get("pace")),
    }


def _sanitize_accounts(raw: Any) -> dict[str, Any] | None:
    """Public copy of state['agy_accounts'] with every root identity stripped.

    Invalid or partial projections return None so a broken config never turns into a
    guessed single-login display.
    """
    if not isinstance(raw, Mapping) or raw.get("schema") != 1:
        return None
    accounts = raw.get("accounts")
    if not isinstance(accounts, Mapping):
        return None
    stale_after_s = raw.get("stale_after_s")
    if isinstance(stale_after_s, bool) or not isinstance(stale_after_s, int) or stale_after_s < 0:
        stale_after_s = _DEFAULT_STALE_AFTER_S
    out: dict[str, Any] = {}
    for login_id, entry in accounts.items():
        if not isinstance(login_id, str) or not _SAFE_LOGIN_ID.match(login_id):
            return None
        if not isinstance(entry, Mapping):
            return None
        label = entry.get("label")
        if not isinstance(label, str) or not label.strip():
            label = login_id
        priority = entry.get("priority")
        if isinstance(priority, bool) or not isinstance(priority, int) or priority < 0:
            priority = 0
        status = entry.get("status")
        if status not in _ACCOUNT_STATUSES:
            status = "failed"
        clean: dict[str, Any] = {
            "label": label.strip()[:80],
            "priority": priority,
            "status": status,
            "observed_at": _iso(entry.get("observed_at")),
            "pools": {},
        }
        models = entry.get("models")
        if isinstance(models, list):
            clean["models"] = [
                model for model in models
                if isinstance(model, str) and _SAFE_MODEL_ID.match(model)
            ]
        pools = entry.get("pools")
        if isinstance(pools, Mapping):
            for pool_id in _POOL_IDS:
                pool = _sanitize_pool(pools.get(pool_id))
                if pool is not None:
                    clean["pools"][pool_id] = pool
        out[login_id] = clean
    return {"schema": 1, "stale_after_s": stale_after_s, "accounts": out}


def _payload(core, s):
    policy = _policy()
    document = policy.load_policy()
    summary = policy.summarize_policy(document)
    payload = {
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
    accounts = _sanitize_accounts(s.get("agy_accounts"))
    if accounts is not None:
        payload["agy_accounts"] = accounts
    return payload


def _base_model(model: Any) -> str:
    text = str(model or "").strip()
    low = text.casefold()
    for suffix in _EFFORT_SUFFIXES:
        if low.endswith(suffix) and len(text) > len(suffix):
            return text[: -len(suffix)]
    return text


def _pool_for_model(model: str | None) -> str | None:
    if not isinstance(model, str) or not model.strip():
        return None
    low = model.strip().casefold()
    if low.startswith("gemini"):
        return "agy-gemini"
    if "claude" in low or low.startswith("gpt"):
        return "agy-3p"
    return None


def _provider_hint(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    text = value.strip()
    return "" if text.casefold() in _PROVIDER_AUTO else text


def _session_provider(config: Mapping[str, Any]) -> str:
    """The session's provider hint in host row-reader precedence.

    Nested ``gateway_runtime.provider`` wins whole (persistence.gateway.routing.gateway_runtime),
    then the top-level direct ``provider``, then the departing ``_context_route`` (last-ran route).
    Empty and ``auto`` values are unspecified and fall through.
    """
    runtime = config.get("gateway_runtime")
    if isinstance(runtime, Mapping):
        nested = _provider_hint(runtime.get("provider"))
        if nested:
            return nested
    direct = _provider_hint(config.get("provider"))
    if direct:
        return direct
    context_route = config.get("_context_route")
    if isinstance(context_route, Mapping):
        return _provider_hint(context_route.get("provider"))
    return ""


def _saved_login_override(binding: Mapping[str, Any] | None) -> tuple[bool, dict[str, str] | None]:
    """(present, valid_override) for binding['login_override'].

    Mirrors the agy plugin's strict _valid_override: a present non-null override is
    either complete and valid (safe login id, non-empty root, source grant/fallback)
    or malformed; it never degrades into an absent override.
    """
    if not isinstance(binding, Mapping) or "login_override" not in binding:
        return False, None
    raw = binding.get("login_override")
    if raw is None:
        return False, None
    if not isinstance(raw, Mapping):
        return True, None
    login_id = raw.get("login_id")
    root_id = raw.get("login_root_id")
    source = raw.get("source")
    if not all(isinstance(item, str) and item.strip() for item in (login_id, root_id, source)):
        return True, None
    if source.strip() not in _OVERRIDE_SOURCES:
        return True, None
    login_id = login_id.strip()
    if not _SAFE_LOGIN_ID.match(login_id):
        return True, None
    return True, {
        "login_id": login_id,
        "login_root_id": root_id.strip(),
        "source": source.strip(),
    }


def _assignment_text(binding: Mapping[str, Any] | None, key: str) -> str:
    if not isinstance(binding, Mapping):
        return ""
    value = binding.get(key)
    return value.strip() if isinstance(value, str) and value.strip() else ""


def _pending_if_candidate(payload, provider: str, model_base: str, accounts_public: Mapping[str, Any]) -> dict[str, Any]:
    known_models = {
        model
        for account in accounts_public.values()
        for model in (account.get("models") or [])
    }
    if provider.casefold() == "hermes-agy" or (not provider and model_base and model_base in known_models):
        payload["state"] = "pending"
        payload["pending"] = True
    return payload


def _read_session_row(session_id: Any) -> Any:
    """The current physical tip row of a logical chat id in this profile's store, or None."""
    if not isinstance(session_id, str):
        return None
    sid = session_id.strip()
    if not sid or len(sid) > 256 or "\x00" in sid:
        return None
    try:
        from hermes_constants import get_hermes_home
        from persistence_assembly import open_persistence_reader
        with open_persistence_reader(get_hermes_home()) as db:
            tip = sid
            try:
                resolved_tip = db.lineage.tip(sid)
                if resolved_tip:
                    tip = str(resolved_tip)
            except Exception:  # health: allow BLE001 -- lineage lookup is optional; the direct row read below still answers
                LOGGER.debug("model-routing session tip lookup failed", exc_info=True)
                tip = sid
            row = db.sessions.get(tip)
            if row is None and tip != sid:
                row = db.sessions.get(sid)
            return row
    except Exception:  # health: allow BLE001 -- unreadable profile store is a meter gap, never a 500
        LOGGER.debug("model-routing session row read failed", exc_info=True)
        return None


def _is_stale(observed_at: Any, stale_after_s: Any, now: datetime | None) -> bool:
    observed = _parse_iso(observed_at)
    if observed is None:
        return True
    moment = now or datetime.now(UTC)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    try:
        after = float(stale_after_s)
    except (TypeError, ValueError):
        after = float(_DEFAULT_STALE_AFTER_S)
    age = (moment - observed).total_seconds()
    if age < -_MAX_FUTURE_SKEW_S:
        return True
    return age > after


def _session_usage_payload(core, state, session_id, now: datetime | None = None) -> dict[str, Any]:
    """Meter view of the SAVED login binding for one session. No raw binding fields cross."""
    raw_projection = state.get("agy_accounts") if isinstance(state, Mapping) else None
    public = _sanitize_accounts(raw_projection)
    payload: dict[str, Any] = {
        "configured": public is not None,
        "state": "none",
        "pending": False,
        "login": None,
    }
    if public is None:
        return payload
    row = _read_session_row(session_id)
    if row is None:
        return payload
    if getattr(row, "model_config_corrupt", False) is True:
        return payload
    config = row.model_config if isinstance(getattr(row, "model_config", None), Mapping) else {}
    raw_accounts = raw_projection.get("accounts") if isinstance(raw_projection, Mapping) else {}
    if not isinstance(raw_accounts, Mapping):
        raw_accounts = {}
    accounts_public = public["accounts"]

    provider = _session_provider(config)
    if provider and provider.casefold() != "hermes-agy":
        # An explicit non-AGY provider (including one switched away from AGY with stale
        # binding or departing-route hints) is never an AGY session.
        return payload

    binding_raw = config.get("hermes_agy_acp")
    binding = dict(binding_raw) if isinstance(binding_raw, Mapping) else None
    saved_model = row.model if isinstance(getattr(row, "model", None), str) else None
    model_base = _base_model((binding or {}).get("login_model") or saved_model)

    override_present, override = _saved_login_override(binding)
    if override_present and override is None:
        # Malformed saved override: fail closed, never fall back to ordinary/default.
        return payload

    if binding is None:
        return _pending_if_candidate(payload, provider, model_base, accounts_public)

    if override_present:
        login_id: str | None = override["login_id"]
        saved_root = override["login_root_id"]
    else:
        raw_login_id = _assignment_text(binding, "login_id")
        raw_root = _assignment_text(binding, "login_root_id")
        native_handle = _assignment_text(binding, "session_id") or _assignment_text(binding, "acp_session_id")
        if raw_login_id:
            login_id = raw_login_id if _SAFE_LOGIN_ID.match(raw_login_id) else None
            saved_root = binding.get("login_root_id")
        elif raw_root:
            # Partial identity (root without login id): fail closed, never default.
            return payload
        elif native_handle:
            # Genuine legacy binding: nonblank native ACP thread handle without a
            # login pin resolves to the historical default login.
            login_id = "default"
            saved_root = binding.get("login_root_id")
        else:
            # Restriction-only or otherwise unassigned binding: no login has been
            # selected yet, so report pending (same path as no binding), never default.
            return _pending_if_candidate(payload, provider, model_base, accounts_public)

    payload["state"] = "bound"
    account = accounts_public.get(login_id) if login_id else None
    raw_account = raw_accounts.get(login_id) if login_id and isinstance(raw_accounts, Mapping) else None
    label = account["label"] if account else (login_id or "Unknown")
    status = account["status"] if account else "missing"
    remapped = False
    if override_present:
        if account is not None:
            expected_root = raw_account.get("root_id") if isinstance(raw_account, Mapping) else None
            remapped = not (
                isinstance(expected_root, str)
                and bool(expected_root)
                and isinstance(saved_root, str)
                and bool(saved_root)
                and saved_root == expected_root
            )
    elif account is not None and isinstance(raw_account, Mapping):
        expected_root = raw_account.get("root_id")
        if isinstance(expected_root, str) and expected_root:
            if login_id == "default":
                remapped = isinstance(saved_root, str) and bool(saved_root) and saved_root != expected_root
            else:
                remapped = not (isinstance(saved_root, str) and bool(saved_root) and saved_root == expected_root)
    pool_id = None if (account is None or remapped) else _pool_for_model(model_base)
    pool = None
    if pool_id and account is not None and not remapped:
        pools = account.get("pools")
        if isinstance(pools, Mapping):
            candidate_pool = pools.get(pool_id)
            if isinstance(candidate_pool, Mapping):
                pool = _sanitize_pool(candidate_pool)
    observed = account.get("observed_at") if account else None
    payload["login"] = {
        "id": login_id,
        "label": label,
        "priority": account["priority"] if account else 0,
        "status": "remapped" if remapped else status,
        "observed_at": observed,
        "stale": _is_stale(observed, public["stale_after_s"], now),
        "model": model_base or None,
        "pool_id": pool_id,
        "pool": pool,
    }
    return payload


@router.get("/state")
async def state():
    core = _core()
    return _payload(core, core.load_state())


@router.get("/session-usage")
async def session_usage(session_id: str = ""):
    """Saved quota source for one session in the requesting profile's home. Read-only."""
    core = _core()
    current = core.load_state()
    return await asyncio.to_thread(_session_usage_payload, core, current, session_id)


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
