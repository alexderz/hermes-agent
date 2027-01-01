"""Content-free OpenTelemetry observability plugin for Hermes Agent.

Zero ``opentelemetry`` imports occur at module import time or when disabled/unconfigured.
Each ``register(ctx)`` call owns an isolated runtime instance wired to ``ctx.on_unload``.
"""

from __future__ import annotations

import logging
from typing import Any

from .config import load_otel_config

logger = logging.getLogger(__name__)


def register(ctx: Any) -> None:
    """Register OpenTelemetry lifecycle hooks when an OTLP endpoint is configured."""
    cfg = load_otel_config(ctx)
    if not cfg.active:
        return

    try:
        from .hooks import OtelHooks
        from .runtime import OtelObservabilityRuntime

        runtime = OtelObservabilityRuntime(cfg)
    except Exception as exc:  # health: allow BLE001 -- fail-open plugin init must never break Hermes startup
        logger.warning("otel-observability: failed to initialize runtime (%s); disabled", type(exc).__name__)
        return

    hooks = OtelHooks(runtime)
    for hook_name, callback in hooks.handlers().items():
        ctx.register_hook(hook_name, callback)

    if hasattr(ctx, "on_unload"):
        ctx.on_unload(runtime.shutdown)
