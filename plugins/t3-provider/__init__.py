"""Bundled opt-in T3 Code delegated-loop provider plugin for Hermes Agent."""

from __future__ import annotations

from typing import Any

from agent.delegated_runtime import DelegatedRuntimeSpec
from agent.turn_recovery import activate_delegated_runtime_fallback
from providers import register_provider, unregister_provider
from providers.base import ProviderProfile

try:
    from .cli import handle_t3_command, setup_t3_parser
    from .config import DEFAULT_PRIMARY_URL
    from .runtime import close_t3_session, run_t3_delegated_turn
except ImportError:  # pragma: no cover - direct / standalone import
    from cli import handle_t3_command, setup_t3_parser  # type: ignore[no-redef]
    from config import DEFAULT_PRIMARY_URL  # type: ignore[no-redef]
    from runtime import close_t3_session, run_t3_delegated_turn  # type: ignore[no-redef]

__all__ = [
    "T3_API_MODE",
    "T3_PROVIDER_PROFILE",
    "register",
]

T3_API_MODE = "t3_delegated"

T3_PROVIDER_PROFILE = ProviderProfile(
    name="t3",
    api_mode=T3_API_MODE,
    display_name="T3 Code",
    description="T3 Code delegated-loop provider (local and peer coding harnesses)",
    env_vars=(),
    base_url=DEFAULT_PRIMARY_URL,
    auth_type="oauth_external",
    supports_streaming=True,
    supports_health_check=False,
    supports_model_listing=False,
)


def register(ctx: Any) -> None:
    """Register the ``t3`` provider profile, ``t3_delegated`` runtime, and ``hermes t3`` CLI."""
    register_provider(T3_PROVIDER_PROFILE)
    ctx.on_unload(lambda: unregister_provider("t3", expected=T3_PROVIDER_PROFILE))

    spec = DelegatedRuntimeSpec(
        api_mode=T3_API_MODE,
        run_turn=run_t3_delegated_turn,
        activate_fallback=activate_delegated_runtime_fallback,
        owns_authoritative_thread=True,
        supports_hermes_compaction=False,
        refuses_checkpoint_required=True,
        background_review_fallback_mode=None,
        close_session=close_t3_session,
    )
    ctx.register_delegated_runtime(spec)

    ctx.register_cli_command(
        "t3",
        help="Manage T3 Code delegated-loop provider (pair, status, tools-token)",
        setup_fn=setup_t3_parser,
        handler_fn=handle_t3_command,
        description=(
            "Pair with T3 Code servers, inspect local/peer status, and manage "
            "per-host Bearer tokens for the authenticated hermes-tools HTTP endpoint."
        ),
    )
