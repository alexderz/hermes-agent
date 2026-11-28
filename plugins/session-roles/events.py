"""Gateway broadcasts for sidebar refresh. Delivery failure never fails a write."""

from __future__ import annotations

import logging
from typing import Any

from hermes_cli.plugin_events import broadcast_plugin_event

logger = logging.getLogger(__name__)

PLUGIN_ID = "session-roles"


def _emit(event: str, payload: dict[str, Any]) -> None:
    try:
        broadcast_plugin_event(PLUGIN_ID, event, payload)
    except Exception:
        logger.error("session-roles event %s failed", event, exc_info=True)


def emit_assignments(conversation_id: str, role: str | None) -> None:
    _emit("assignments.changed", {"conversation_id": conversation_id, "role": role})


def emit_roles(role: str) -> None:
    _emit("roles.changed", {"role": role})
