"""Environment and plugin-config parser for OpenTelemetry observability."""

from __future__ import annotations

import importlib.metadata
import logging
import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import unquote, urlsplit, urlunsplit

from .sanitize import sanitize_resource_attributes, scrub_text

logger = logging.getLogger(__name__)

_TRUTHY = frozenset({"1", "true", "yes", "on"})
_SUPPORTED_PROTOCOL = "http/protobuf"
_DEFAULT_SERVICE_NAME = "hermes-agent"


@dataclass(frozen=True)
class OtelConfig:
    """Resolved, validated configuration for one plugin runtime instance."""

    active: bool
    traces_enabled: bool = False
    metrics_enabled: bool = False
    traces_endpoint: str = ""
    metrics_endpoint: str = ""
    protocol: str = _SUPPORTED_PROTOCOL
    headers: dict[str, str] = field(default_factory=dict, repr=False)
    service_name: str = _DEFAULT_SERVICE_NAME
    resource_attributes: dict[str, str] = field(default_factory=dict)
    bsp_max_queue_size: int = 4096
    bsp_export_timeout_ms: int = 5000
    bsp_schedule_delay_ms: int = 5000
    bsp_max_export_batch_size: int = 512
    metric_export_interval_ms: int = 60000
    metric_export_timeout_ms: int = 5000
    disabled_reason: str = ""


def _get_cfg(ctx: Any, key: str) -> Any:
    if ctx is None or not hasattr(ctx, "get_config"):
        return None
    try:
        return ctx.get_config(key, None)
    except Exception:  # health: allow BLE001 -- fail-open read across varying PluginContext implementations
        return None


def _pick_str(ctx: Any, cfg_key: str, env_map: Mapping[str, str], env_key: str) -> str:
    raw = _get_cfg(ctx, cfg_key)
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    return str(env_map.get(env_key, "") or "").strip()


def _clamp_int(raw: Any, *, default: int, lo: int, hi: int) -> int:
    if raw is None or isinstance(raw, bool):
        return default
    text = str(raw).strip()
    if not text:
        return default
    try:
        value = int(text)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, value))


def _pick_int(ctx: Any, cfg_key: str | None, env_map: Mapping[str, str], env_key: str, *, default: int, lo: int, hi: int) -> int:
    if cfg_key is not None:
        raw_cfg = _get_cfg(ctx, cfg_key)
        if raw_cfg is not None:
            return _clamp_int(raw_cfg, default=default, lo=lo, hi=hi)
    return _clamp_int(env_map.get(env_key), default=default, lo=lo, hi=hi)


def _is_truthy(raw: str) -> bool:
    return raw.strip().lower() in _TRUTHY


def _parse_kv_pairs(raw: str) -> dict[str, str]:
    pairs: dict[str, str] = {}
    for entry in raw.split(","):
        item = entry.strip()
        if not item or "=" not in item:
            continue
        key, value = item.split("=", 1)
        clean_key = unquote(key.strip()).strip()
        clean_val = unquote(value.strip()).strip()
        if clean_key:
            pairs[clean_key] = clean_val
    return pairs


def _validate_http_url(url: str) -> str:
    if not url:
        return ""
    try:
        parts = urlsplit(url)
    except ValueError:
        return ""
    if parts.scheme.lower() not in {"http", "https"} or not parts.netloc:
        return ""
    return url


def _append_signal_path(base_url: str, signal_path: str) -> str:
    validated = _validate_http_url(base_url)
    if not validated:
        return ""
    parts = urlsplit(validated)
    path = parts.path.rstrip("/")
    if not path.endswith(signal_path):
        path = f"{path}{signal_path}"
    return urlunsplit((parts.scheme, parts.netloc, path, parts.query, ""))


def _resolve_signal_endpoint(explicit: str, base: str, signal_path: str, label: str) -> str:
    if explicit:
        validated = _validate_http_url(explicit)
        if not validated:
            logger.warning("otel-observability: invalid %s endpoint scheme; disabling %s", label, label)
        return validated
    if base:
        validated = _append_signal_path(base, signal_path)
        if not validated:
            logger.warning("otel-observability: invalid base OTLP endpoint scheme; disabling %s", label)
        return validated
    return ""


def _resolve_signal_enabled(ctx: Any, cfg_key: str, env_map: Mapping[str, str], env_key: str, endpoint: str, label: str) -> bool:
    if not endpoint:
        return False
    cfg_val = _get_cfg(ctx, cfg_key)
    if cfg_val is False:
        return False
    exporter = str(env_map.get(env_key, "") or "").strip().lower()
    if exporter in {"", "otlp"}:
        return True
    if exporter == "none":
        return False
    logger.warning("otel-observability: unsupported %s=%r; disabling %s", env_key, exporter, label)
    return False


def _build_resource_attrs(service_name: str, env_map: Mapping[str, str]) -> dict[str, str]:
    raw_pairs = _parse_kv_pairs(str(env_map.get("OTEL_RESOURCE_ATTRIBUTES", "") or ""))
    filtered = {k: str(v) for k, v in sanitize_resource_attributes(raw_pairs, max_str_len=128).items()}
    filtered["service.name"] = service_name
    if "service.version" not in filtered:
        try:
            version = scrub_text(importlib.metadata.version("hermes-agent"), max_len=64)
            if version:
                filtered["service.version"] = version
        except importlib.metadata.PackageNotFoundError:
            pass
    return filtered


def load_otel_config(ctx: Any = None, *, env: Mapping[str, str] | None = None) -> OtelConfig:
    """Resolve plugin config and standard ``OTEL_*`` environment variables."""
    env_map = os.environ if env is None else env

    if _is_truthy(str(env_map.get("OTEL_SDK_DISABLED", "") or "")):
        return OtelConfig(active=False, disabled_reason="sdk_disabled")
    if _get_cfg(ctx, "enabled") is False:
        return OtelConfig(active=False, disabled_reason="config_disabled")

    protocol = _pick_str(ctx, "protocol", env_map, "OTEL_EXPORTER_OTLP_PROTOCOL").lower() or _SUPPORTED_PROTOCOL
    if protocol != _SUPPORTED_PROTOCOL:
        logger.warning("otel-observability: unsupported protocol %r (only %s); disabled", protocol, _SUPPORTED_PROTOCOL)
        return OtelConfig(active=False, protocol=protocol, disabled_reason="unsupported_protocol")

    base_ep = _pick_str(ctx, "endpoint", env_map, "OTEL_EXPORTER_OTLP_ENDPOINT")
    traces_raw = _pick_str(ctx, "traces_endpoint", env_map, "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT")
    metrics_raw = _pick_str(ctx, "metrics_endpoint", env_map, "OTEL_EXPORTER_OTLP_METRICS_ENDPOINT")

    traces_ep = _resolve_signal_endpoint(traces_raw, base_ep, "/v1/traces", "traces")
    metrics_ep = _resolve_signal_endpoint(metrics_raw, base_ep, "/v1/metrics", "metrics")

    traces_on = _resolve_signal_enabled(ctx, "traces_enabled", env_map, "OTEL_TRACES_EXPORTER", traces_ep, "traces")
    metrics_on = _resolve_signal_enabled(ctx, "metrics_enabled", env_map, "OTEL_METRICS_EXPORTER", metrics_ep, "metrics")

    if not traces_on and not metrics_on:
        return OtelConfig(active=False, disabled_reason="no_active_signals")

    service_name = scrub_text(
        _pick_str(ctx, "service_name", env_map, "OTEL_SERVICE_NAME") or _DEFAULT_SERVICE_NAME,
        max_len=128,
    ) or _DEFAULT_SERVICE_NAME
    headers = _parse_kv_pairs(str(env_map.get("OTEL_EXPORTER_OTLP_HEADERS", "") or ""))
    resource_attrs = _build_resource_attrs(service_name, env_map)

    max_queue = _pick_int(ctx, "max_queue_size", env_map, "OTEL_BSP_MAX_QUEUE_SIZE", default=4096, lo=16, hi=65536)
    export_timeout = _pick_int(ctx, "export_timeout_ms", env_map, "OTEL_BSP_EXPORT_TIMEOUT", default=5000, lo=500, hi=30000)
    schedule_delay = _pick_int(ctx, None, env_map, "OTEL_BSP_SCHEDULE_DELAY", default=5000, lo=500, hi=60000)
    max_batch = _pick_int(ctx, None, env_map, "OTEL_BSP_MAX_EXPORT_BATCH_SIZE", default=512, lo=1, hi=max_queue)
    metric_interval = _pick_int(ctx, "metric_export_interval_ms", env_map, "OTEL_METRIC_EXPORT_INTERVAL", default=60000, lo=5000, hi=300000)
    metric_timeout = _pick_int(ctx, None, env_map, "OTEL_METRIC_EXPORT_TIMEOUT", default=5000, lo=500, hi=30000)

    return OtelConfig(
        active=True,
        traces_enabled=traces_on,
        metrics_enabled=metrics_on,
        traces_endpoint=traces_ep if traces_on else "",
        metrics_endpoint=metrics_ep if metrics_on else "",
        protocol=protocol,
        headers=headers,
        service_name=service_name,
        resource_attributes=resource_attrs,
        bsp_max_queue_size=max_queue,
        bsp_export_timeout_ms=export_timeout,
        bsp_schedule_delay_ms=schedule_delay,
        bsp_max_export_batch_size=max_batch,
        metric_export_interval_ms=metric_interval,
        metric_export_timeout_ms=metric_timeout,
    )
