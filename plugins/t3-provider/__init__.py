"""Bundled opt-in T3 Code delegated-loop provider plugin for Hermes Agent."""

from __future__ import annotations

from typing import Any

from agent.delegated_runtime import DelegatedRuntimeSpec
from agent.turn_recovery import activate_delegated_runtime_fallback
from providers import register_provider, unregister_provider
from providers.base import ProviderProfile

try:
    from .catalog import (
        T3_ACCOUNT_CARD,
        fetch_t3_picker_models,
        t3_account_status,
        t3_catalog_fingerprint,
    )
    from .cli import handle_t3_command, setup_t3_parser
    from .config import DEFAULT_PRIMARY_URL
    from .runtime import close_t3_session, run_t3_delegated_turn, t3_lease_host_id
except ImportError:  # pragma: no cover - direct / standalone import
    from catalog import (  # type: ignore[no-redef]
        T3_ACCOUNT_CARD,
        fetch_t3_picker_models,
        t3_account_status,
        t3_catalog_fingerprint,
    )
    from cli import handle_t3_command, setup_t3_parser  # type: ignore[no-redef]
    from config import DEFAULT_PRIMARY_URL  # type: ignore[no-redef]
    from runtime import close_t3_session, run_t3_delegated_turn, t3_lease_host_id  # type: ignore[no-redef]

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
    supports_model_listing=True,
    account_card=dict(T3_ACCOUNT_CARD),
    account_status=t3_account_status,
    picker_catalog=fetch_t3_picker_models,
    # Paired host tokens are this provider's own credentials; the config fingerprint covers host /
    # environment / instance scope, so neither an unrelated login refresh nor a re-pair is ignored.
    catalog_credential_files=("plugin-data/t3-provider/tokens",),
    catalog_fingerprint=t3_catalog_fingerprint,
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
        lease_host_id=t3_lease_host_id,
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
