"""Account status and live model-picker catalog for the T3 Code provider plugin."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
import threading
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from hermes_cli.config import load_config
from hermes_constants import get_hermes_home

try:
    from .config import (
        T3ClientTokenStore,
        T3ConfigError,
        T3ProviderConfig,
        T3TokenExpiredError,
        T3TokenRecord,
        T3TokenStoreError,
        load_t3_provider_config,
    )
    from .model_route import DEFAULT_KNOWN_PROVIDERS, HOST_ALIAS_RE
    from .rpc_client import (
        T3AuthError,
        T3ConnectionError,
        T3RpcClient,
        T3RpcError,
        T3TransportSecurityError,
        validate_t3_base_url,
    )
except ImportError:  # pragma: no cover - direct / standalone import
    from config import (  # type: ignore[no-redef]
        T3ClientTokenStore,
        T3ConfigError,
        T3ProviderConfig,
        T3TokenExpiredError,
        T3TokenRecord,
        T3TokenStoreError,
        load_t3_provider_config,
    )
    from model_route import DEFAULT_KNOWN_PROVIDERS, HOST_ALIAS_RE  # type: ignore[no-redef]
    from rpc_client import (  # type: ignore[no-redef]
        T3AuthError,
        T3ConnectionError,
        T3RpcClient,
        T3RpcError,
        T3TransportSecurityError,
        validate_t3_base_url,
    )

__all__ = [
    "T3_ACCOUNT_CARD",
    "extract_ready_t3_models",
    "fetch_t3_picker_models",
    "t3_account_status",
    "t3_catalog_fingerprint",
]

logger = logging.getLogger(__name__)

T3_ACCOUNT_CARD: dict[str, str] = {
    "name": "T3 Code",
    "flow": "external",
    "cli_command": "hermes t3 pair",
}

# Order primary coding harnesses ahead of large aggregator harnesses so top-of-list
# models stay focused while keeping every ready harness searchable in the picker.
_PROVIDER_PRIORITY: tuple[str, ...] = (
    "codex",
    "claude",
    "grok",
    "antigravity",
    "omp",
    "opencode",
)
_CONTROL_OR_WS_RE = re.compile(r"[\s\x00-\x1f\x7f]")
_CATALOG_HOST_TIMEOUT_S = 5.0
_CATALOG_TOTAL_TIMEOUT_S = 12.0


def _truncate_token(value: str | None, visible: int = 6) -> str:
    if not value:
        return ""
    text = str(value)
    if text.count(".") >= 2:
        text = text.rsplit(".", 1)[-1]
    return text if len(text) <= visible else f"…{text[-visible:]}"


def _slugify_alias(label: str) -> str:
    return re.sub(r"[^a-z0-9-]+", "-", label.strip().lower()).strip("-")[:64]


def _load_raw_config() -> dict[str, Any]:
    try:
        cfg = load_config()
        return cfg if isinstance(cfg, dict) else {}
    except Exception:
        return {}


def _load_primary_record(
    config: T3ProviderConfig,
    token_store: T3ClientTokenStore,
) -> tuple[str, T3TokenRecord | None, str | None]:
    """Return ``(host_alias, record_or_none, error_message_or_none)`` for the primary host."""
    local_alias = config.local_host_alias
    primary_url = config.url_for_host(local_alias) or config.primary_url
    try:
        clean_url = validate_t3_base_url(primary_url)
    except T3TransportSecurityError as exc:
        return local_alias, None, str(exc)

    candidates = [local_alias]
    if local_alias != "primary":
        candidates.append("primary")

    expired_err: str | None = None
    for alias in candidates:
        try:
            record = token_store.load(alias, expected_base_url=clean_url, check_expiry=True)
        except T3TokenExpiredError:
            expired_err = "Pairing token expired. Run `hermes t3 pair`."
            continue
        except T3TokenStoreError as exc:
            if expired_err is None:
                expired_err = str(exc)
            continue
        if record is not None:
            return local_alias, record, None
    return local_alias, None, expired_err


def _list_paired_peer_aliases(
    config: T3ProviderConfig,
    token_store: T3ClientTokenStore,
    primary_alias: str,
) -> list[str]:
    """Discover non-expired paired peer host aliases locally without any network I/O."""
    found: list[str] = []
    seen: set[str] = {primary_alias, "primary"}
    # Configured hosts first (in stable sorted order), then any extra token files on disk.
    candidate_aliases: list[str] = sorted(config.hosts.keys())
    try:
        tokens_dir = token_store.tokens_dir
        if tokens_dir.is_dir() and not tokens_dir.is_symlink():
            for path in sorted(tokens_dir.iterdir(), key=lambda p: p.name):
                if path.suffix == ".json" and HOST_ALIAS_RE.fullmatch(path.stem):
                    if path.stem not in candidate_aliases:
                        candidate_aliases.append(path.stem)
    except OSError:
        pass

    for alias in candidate_aliases:
        if alias in seen:
            continue
        seen.add(alias)
        expected_url = config.url_for_host(alias)
        clean_expected: str | None = None
        if expected_url:
            try:
                clean_expected = validate_t3_base_url(expected_url)
            except T3TransportSecurityError:
                continue
        try:
            rec = token_store.load(alias, expected_base_url=clean_expected, check_expiry=True)
        except T3TokenStoreError:
            continue
        if rec is not None:
            found.append(alias)
    return found


def t3_account_status() -> dict[str, Any]:
    """Network- and subprocess-free pairing status for the Accounts card and picker."""
    try:
        config = load_t3_provider_config(_load_raw_config())
    except T3ConfigError as exc:
        return {"logged_in": False, "source": None, "error": str(exc)}

    token_store = T3ClientTokenStore(hermes_home=get_hermes_home())
    primary_alias, primary_record, err = _load_primary_record(config, token_store)
    if primary_record is None:
        out: dict[str, Any] = {"logged_in": False, "source": None}
        if err:
            out["source"] = "t3_token_store"
            out["source_label"] = f"T3 Code ({primary_alias})"
            out["error"] = err
        return out

    peers = _list_paired_peer_aliases(config, token_store, primary_alias)
    hosts_label = ", ".join([primary_alias, *peers])
    expires_iso: str | None = None
    with contextlib.suppress(OverflowError, OSError, ValueError):
        expires_iso = datetime.fromtimestamp(primary_record.expires_at, tz=UTC).isoformat()
    return {
        "logged_in": True,
        "source": "t3_token_store",
        "source_label": f"T3 Code ({hosts_label})",
        "token_preview": _truncate_token(primary_record.access_token),
        "expires_at": expires_iso,
        "has_refresh_token": False,
    }


def t3_catalog_fingerprint() -> str:
    """Stable, network-free identity of the catalog scope this home's T3 configuration opens.

    Adding a host, pointing one at a different URL, pinning a different ``environment_id`` or remapping
    an instance changes which ``t3/<host>/<provider>/<model>`` targets the picker can offer, so the
    cached catalog must miss. Token values never enter it: they live in the credential files the
    provider profile hashes instead.
    """
    config = load_t3_provider_config(_load_raw_config())
    payload = {
        "primary_url": config.primary_url,
        "local_host_alias": config.local_host_alias,
        "hosts": {
            alias: {
                "url": host_cfg.url or "",
                "environment_id": host_cfg.environment_id or "",
                "instance_map": dict(sorted(host_cfg.instance_map.items())),
            }
            for alias, host_cfg in config.hosts.items()
        },
        "instance_map": dict(sorted(config.instance_map.items())),
    }
    return json.dumps(payload, sort_keys=True, separators=(",", ":"))


def _provider_sort_key(provider_key: str) -> tuple[int, str]:
    try:
        return (_PROVIDER_PRIORITY.index(provider_key), provider_key)
    except ValueError:
        return (len(_PROVIDER_PRIORITY), provider_key)


def extract_ready_t3_models(
    host_alias: str,
    server_config: Mapping[str, Any],
    instance_map: Mapping[str, str],
) -> list[str]:
    """Extract ``t3/<host>/<provider>/<model>`` IDs for ready, Hermes-mapped instances only."""
    providers_raw = server_config.get("providers")
    if not isinstance(providers_raw, list):
        return []

    # Reverse-map configured instance IDs -> provider keys (never expose unmapped personal instances).
    instance_to_provider: dict[str, str] = {
        inst_id: prov_key for prov_key, inst_id in instance_map.items() if inst_id and prov_key
    }
    models_by_provider: dict[str, list[str]] = {}

    for entry in providers_raw:
        if not isinstance(entry, Mapping):
            continue
        inst_id = str(entry.get("instanceId") or entry.get("id") or "").strip()
        provider_key = instance_to_provider.get(inst_id)
        if not provider_key:
            continue
        if entry.get("enabled") is not True:
            continue
        if str(entry.get("status") or "").strip().lower() != "ready":
            continue
        raw_models = entry.get("models")
        if not isinstance(raw_models, list):
            continue
        bucket = models_by_provider.setdefault(provider_key, [])
        seen_in_bucket = set(bucket)
        for item in raw_models:
            if isinstance(item, Mapping):
                slug = str(item.get("slug") or item.get("id") or "").strip()
            elif isinstance(item, str):
                slug = item.strip()
            else:
                continue
            if not slug or _CONTROL_OR_WS_RE.search(slug) or slug in seen_in_bucket:
                continue
            seen_in_bucket.add(slug)
            bucket.append(slug)

    out: list[str] = []
    for provider_key in sorted(models_by_provider, key=_provider_sort_key):
        for slug in models_by_provider[provider_key]:
            out.append(f"t3/{host_alias}/{provider_key}/{slug}")
    return out


async def _query_host_models(
    host_alias: str,
    url: str,
    record: T3TokenRecord,
    config: T3ProviderConfig,
    token_store: T3ClientTokenStore,
    client_factory: Any = None,
) -> list[str]:
    clean_url = validate_t3_base_url(url)
    timeout_s = min(float(config.connect_timeout_s), _CATALOG_HOST_TIMEOUT_S)
    factory = client_factory or T3RpcClient
    client = factory(
        clean_url,
        access_token=record.access_token,
        connect_timeout_s=timeout_s,
        request_timeout_s=timeout_s,
        reconnect_max_attempts=1,
        token_store=token_store,
    )
    try:
        await asyncio.wait_for(client.connect(), timeout=timeout_s)
        server_cfg = await asyncio.wait_for(client.server_get_config(timeout=timeout_s), timeout=timeout_s)
    finally:
        with contextlib.suppress(Exception):
            await asyncio.wait_for(client.close(), timeout=2.0)
    return extract_ready_t3_models(host_alias, server_cfg, _effective_instance_map(config, host_alias))


def _effective_instance_map(config: T3ProviderConfig, host_alias: str) -> dict[str, str]:
    """Combine default ``<provider>-hermes`` mappings with configured global and per-host overrides."""
    merged = {prov: f"{prov}-hermes" for prov in DEFAULT_KNOWN_PROVIDERS}
    merged.update(config.instance_map_for_host(host_alias))
    return merged


async def _collect_t3_models_async(
    config: T3ProviderConfig,
    token_store: T3ClientTokenStore,
    client_factory: Any = None,
) -> list[str] | None:
    primary_alias, primary_record, _err = _load_primary_record(config, token_store)
    if primary_record is None:
        return None

    primary_url = config.url_for_host(primary_alias) or config.primary_url
    try:
        clean_primary_url = validate_t3_base_url(primary_url)
    except T3TransportSecurityError:
        return None

    timeout_s = min(float(config.connect_timeout_s), _CATALOG_HOST_TIMEOUT_S)
    factory = client_factory or T3RpcClient
    primary_client = factory(
        clean_primary_url,
        access_token=primary_record.access_token,
        connect_timeout_s=timeout_s,
        request_timeout_s=timeout_s,
        reconnect_max_attempts=1,
        token_store=token_store,
    )

    peer_links: list[dict[str, Any]] = []
    try:
        await asyncio.wait_for(primary_client.connect(), timeout=timeout_s)
        primary_cfg = await asyncio.wait_for(primary_client.server_get_config(timeout=timeout_s), timeout=timeout_s)
        with contextlib.suppress(T3RpcError, T3ConnectionError, T3AuthError, TimeoutError):
            peer_links = await asyncio.wait_for(primary_client.peer_links_list(timeout=timeout_s), timeout=timeout_s)
    except (T3RpcError, T3ConnectionError, T3AuthError, T3TransportSecurityError, TimeoutError, OSError) as exc:
        logger.debug("T3 primary catalog query failed for %s: %s", primary_alias, exc)
        return None
    finally:
        with contextlib.suppress(Exception):
            await asyncio.wait_for(primary_client.close(), timeout=2.0)

    host_models: list[tuple[str, list[str]]] = [
        (
            primary_alias,
            extract_ready_t3_models(
                primary_alias, primary_cfg, _effective_instance_map(config, primary_alias)
            ),
        )
    ]

    # Collect paired peer targets (configured hosts + paired peerLinks that already have a valid token).
    peer_targets: dict[str, tuple[str, T3TokenRecord]] = {}
    for alias, host_cfg in sorted(config.hosts.items()):
        if alias == primary_alias or not host_cfg.url:
            continue
        try:
            clean_url = validate_t3_base_url(host_cfg.url)
            rec = token_store.load(alias, expected_base_url=clean_url, check_expiry=True)
        except (T3TransportSecurityError, T3TokenStoreError):
            continue
        if rec is not None:
            peer_targets[alias] = (clean_url, rec)

    for link in peer_links:
        if not isinstance(link, Mapping):
            continue
        if str(link.get("status") or "").strip().lower() not in ("", "reachable", "connected", "online"):
            continue
        raw_label = str(link.get("label") or link.get("alias") or link.get("name") or "").strip()
        alias = _slugify_alias(raw_label)
        if not alias or alias == primary_alias or alias in peer_targets or not HOST_ALIAS_RE.fullmatch(alias):
            continue
        raw_urls = link.get("urls")
        candidate_url = ""
        if isinstance(raw_urls, list):
            for entry in raw_urls:
                if isinstance(entry, str) and entry.strip():
                    candidate_url = entry.strip()
                    break
                if isinstance(entry, Mapping):
                    val = entry.get("url") or entry.get("baseUrl") or entry.get("href")
                    if isinstance(val, str) and val.strip():
                        candidate_url = val.strip()
                        break
        elif isinstance(link.get("url"), str):
            candidate_url = str(link["url"]).strip()
        if not candidate_url:
            continue
        try:
            clean_url = validate_t3_base_url(candidate_url)
            rec = token_store.load(alias, expected_base_url=clean_url, check_expiry=True)
        except (T3TransportSecurityError, T3TokenStoreError):
            continue
        if rec is not None:
            peer_targets[alias] = (clean_url, rec)

    if peer_targets:
        ordered_peers = sorted(peer_targets.items())
        results = await asyncio.gather(
            *(
                _query_host_models(alias, url, rec, config, token_store, client_factory=factory)
                for alias, (url, rec) in ordered_peers
            ),
            return_exceptions=True,
        )
        for (alias, _), res in zip(ordered_peers, results, strict=True):
            if isinstance(res, list):
                host_models.append((alias, res))
            else:
                logger.debug("T3 peer catalog query skipped for %s: %s", alias, res)

    # Surface direct coding harnesses across all hosts before large aggregator harnesses (omp/opencode).
    aggregator_providers = {"omp", "opencode"}
    direct_models: list[str] = []
    aggregator_models: list[str] = []
    for _alias, models in host_models:
        for model_id in models:
            parts = model_id.split("/", 3)
            prov = parts[2] if len(parts) >= 4 else ""
            if prov in aggregator_providers:
                aggregator_models.append(model_id)
            else:
                direct_models.append(model_id)

    deduped = list(dict.fromkeys([*direct_models, *aggregator_models]))
    return deduped or None


def _run_coro_bounded(coro: Any, timeout_s: float) -> Any:
    """Run an async coroutine synchronously on a daemon thread with a hard wall-clock bound.

    Applies the same caller-side deadline whether or not the caller already owns an
    event loop, schedules task cancellation if the deadline expires, and uses a daemon
    thread so cancellation-resistant I/O can never pin the caller or interpreter exit.
    """
    done = threading.Event()
    state: dict[str, Any] = {"value": None, "error": None, "loop": None, "task": None}

    def _worker() -> None:
        loop = asyncio.new_event_loop()
        state["loop"] = loop
        asyncio.set_event_loop(loop)
        task: asyncio.Task[Any] | None = None
        try:
            task = loop.create_task(coro)
            state["task"] = task
            state["value"] = loop.run_until_complete(asyncio.wait_for(task, timeout=timeout_s))
        except BaseException as exc:
            state["error"] = exc
        finally:
            if task is not None and not task.done():
                task.cancel()
                with contextlib.suppress(BaseException):
                    loop.run_until_complete(asyncio.wait_for(task, timeout=0.5))
            with contextlib.suppress(Exception):
                loop.close()
            done.set()

    thread = threading.Thread(target=_worker, name="t3-catalog", daemon=True)
    thread.start()
    if not done.wait(timeout=timeout_s + 0.5):
        loop = state.get("loop")
        task = state.get("task")
        if loop is not None and task is not None:
            with contextlib.suppress(Exception):
                loop.call_soon_threadsafe(task.cancel)
        raise TimeoutError(f"T3 catalog query exceeded hard timeout of {timeout_s:.1f}s")
    if state["error"] is not None:
        raise state["error"]
    return state["value"]


def fetch_t3_picker_models(force_refresh: bool = False) -> list[str] | None:
    """Fetch live ``t3/<host>/<provider>/<model>`` targets across paired T3 hosts."""
    del force_refresh  # disk cache TTL & refresh are owned by hermes_cli.models
    try:
        config = load_t3_provider_config(_load_raw_config())
        token_store = T3ClientTokenStore(hermes_home=get_hermes_home())
        return _run_coro_bounded(
            _collect_t3_models_async(config, token_store),
            timeout_s=_CATALOG_TOTAL_TIMEOUT_S,
        )
    except Exception as exc:
        logger.debug("T3 picker catalog fetch failed: %s", exc)
        return None
