"""Neutral read-only per-turn host identity for registered runtime plugins.

Derives the current physical session's verified identity from the host-bound
turn context and a fresh read of the plugin profile's session store. It never
trusts caller text, model metadata, titles, cwd, or a prior snapshot; project
membership and ownership are re-verified on every call.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

_SCHEMA = 1
_SAME_SESSION_REVIEW_ORIGIN = "background_review"


def _blank(reason: str) -> dict[str, Any]:
    return {
        "schema": _SCHEMA,
        "verified": False,
        "reason": reason,
        "profile_id": None,
        "session_id": None,
        "project_id": None,
        "project_state": None,
        "source": None,
        "lineage": None,
    }


def denied_turn_identity(reason: str) -> dict[str, Any]:
    """A fail-closed per-turn identity result with *reason* set."""
    return _blank(reason)


def turn_identity(
    sessions: Any,
    profile_home: Path | str,
    expected_session_id: Any = None,
) -> dict[str, Any]:
    """Return the verified identity for the currently bound gateway turn."""
    try:
        return _turn_identity(
            sessions=sessions, profile_home=profile_home,
            expected_session_id=expected_session_id,
        )
    except Exception:  # health: allow BLE001 -- top-level fail-closed boundary: any identity error denies
        return _blank("identity_unavailable")


def _bound_values() -> tuple[str, str, str, str, str, str, str, str]:
    from gateway.session_context import bound_session_env, bound_session_key

    return (
        bound_session_env("HERMES_SESSION_PLATFORM").strip().lower(),
        bound_session_env("HERMES_SESSION_CHAT_ID").strip(),
        bound_session_env("HERMES_SESSION_CHAT_TYPE").strip().lower(),
        bound_session_env("HERMES_SESSION_USER_ID").strip(),
        bound_session_env("HERMES_SESSION_ACTOR_ID").strip(),
        bound_session_key().strip(),
        bound_session_env("HERMES_SESSION_ID").strip(),
        bound_session_env("HERMES_SESSION_PROFILE").strip(),
    )


def _context_denial(
    *, platform: str, session_id: str, session_key: str, expected_session_id: Any,
    bound_profile: str, home: Path,
) -> str:
    from gateway.command_identity import profile_reference_matches

    if not platform or not session_id or not session_key:
        return "no_turn_context"
    if expected_session_id is not None:
        if not isinstance(expected_session_id, str) or not expected_session_id.strip():
            return "invalid_session_id"
        if expected_session_id.strip() != session_id:
            return "session_mismatch"
    if bound_profile and not profile_reference_matches(bound_profile, home):
        return "profile_mismatch"
    return ""


def _authority_profile(home: Path) -> tuple[Any, str]:
    from gateway.command_identity import profile_reference_matches

    try:
        from gateway.run import _gateway_runner_ref
        from gateway.session_authorities import active_authority

        runner = _gateway_runner_ref()
        authority = active_authority(runner) if runner is not None else None
        if authority is not None and not profile_reference_matches(
            getattr(authority, "profile_id", None), home,
        ):
            return None, "profile_mismatch"
        return authority, ""
    except Exception:  # health: allow BLE001 -- optional gateway runner/authority lookup; old hosts leave authority None
        return None, ""


def _principal_denial(*, bound_subject: str, host_owner: str, user_id: str, actor_id: str) -> str:
    from gateway.command_identity import owner_subject_matches

    if not bound_subject or not host_owner or not owner_subject_matches(bound_subject, host_owner):
        return "not_host_owner"
    if user_id and not owner_subject_matches(user_id, host_owner):
        return "not_host_owner"
    if actor_id and user_id and actor_id != user_id and not owner_subject_matches(actor_id, user_id):
        return "not_host_owner"
    return ""


def _session_checks(
    sessions: Any, *, session_id: str, home: Path, bound_subject: str, session_key: str,
    chat_id: str, chat_type: str,
) -> tuple[Any, dict[str, Any], str, str]:
    from gateway.command_identity import (
        is_disallowed_identity_source,
        is_direct_chat_type,
        session_membership_facts,
    )

    facts, reason = session_membership_facts(sessions, session_id, home, bound_subject)
    if reason != "ok":
        return None, facts, "", reason
    try:
        row = sessions.get(session_id)
    except Exception:  # health: allow BLE001 -- session store boundary: any read error must fail closed
        return None, facts, "", "session_store_unavailable"
    if row is None:
        return None, facts, "", "session_missing"
    row_route = getattr(row, "session_key", None)
    if row_route and str(row_route) != session_key:
        return None, facts, "", "session_route_mismatch"
    row_chat = getattr(row, "chat_id", None)
    if chat_id and row_chat and str(row_chat) != chat_id:
        return None, facts, "", "session_route_mismatch"

    source_label = str(facts.get("source") or "").strip().lower()
    created_source = str(getattr(row, "created_source", None) or "").strip().lower()
    if is_disallowed_identity_source(source_label, created_source):
        return None, facts, source_label, "session_automation_source"
    if not is_direct_chat_type(facts.get("chat_type")):
        return None, facts, source_label, "session_not_direct"
    if chat_type and not is_direct_chat_type(chat_type):
        return None, facts, source_label, "session_not_direct"
    return row, facts, source_label, ""


def _environment_denial() -> tuple[str, str]:
    try:
        from hermes_cli import plugin_session as _plugin_session

        if _plugin_session.turn_origin() is not None:
            return "", "turn_origin_not_allowed"
    except Exception:  # health: allow BLE001 -- optional plugin-session turn-origin boundary; error denies
        return "", "identity_unavailable"
    try:
        from agent import delegation_context as _delegation_context

        if _delegation_context.is_delegated_child_context():
            return "", "delegated_child"
    except Exception:  # health: allow BLE001 -- optional delegation-context boundary; error denies
        return "", "identity_unavailable"
    try:
        from agent import turn_facade as _turn_facade

        fork_origin = str(_turn_facade.detached_fork_origin() or "")
    except Exception:  # health: allow BLE001 -- optional turn-facade fork-origin boundary; error denies
        return "", "identity_unavailable"
    if fork_origin and fork_origin != _SAME_SESSION_REVIEW_ORIGIN:
        return fork_origin, "detached_fork"
    return fork_origin, ""


def _project_facts(facts: dict[str, Any]) -> tuple[str | None, str | None, str]:
    project = facts.get("project") if isinstance(facts.get("project"), dict) else {}
    project_state = project.get("state")
    project_id = project.get("project_id")
    if project_state == "assigned":
        if not isinstance(project_id, str) or not project_id.strip():
            return project_id, project_state, "project_inactive"
        if project.get("project_active") is not True:
            return project_id, project_state, "project_inactive"
        return project_id, project_state, ""
    if project_state in ("auto", "detached"):
        return None, project_state, ""
    return project_id, project_state, "project_inactive"


def _live_route_denial(authority: Any, session_id: str, session_key: str) -> str:
    if authority is None:
        return ""
    sessions_map = getattr(authority, "sessions", None)
    if sessions_map is None:
        return ""
    try:
        live = sessions_map.get(session_id)
    except Exception:  # health: allow BLE001 -- optional live authority map lookup; read error skips route check
        live = None
    if live is not None and getattr(live, "route", None) and str(live.route) != session_key:
        return "session_route_mismatch"
    return ""


def _turn_identity(
    *,
    sessions: Any,
    profile_home: Path | str,
    expected_session_id: Any,
) -> dict[str, Any]:
    from gateway.command_identity import (
        current_command_context,
        host_owner_subject_or_empty,
        normalized_profile_name,
    )

    home = Path(profile_home).expanduser().resolve(strict=False)
    profile_name = normalized_profile_name(home)

    context = current_command_context()
    if context is not None and getattr(context, "active", False):
        return _blank("command_context")

    (
        platform, chat_id, chat_type, user_id, actor_id, session_key, session_id, bound_profile,
    ) = _bound_values()
    denial = _context_denial(
        platform=platform, session_id=session_id, session_key=session_key,
        expected_session_id=expected_session_id, bound_profile=bound_profile, home=home,
    )
    if denial:
        return _blank(denial)

    authority, denial = _authority_profile(home)
    if denial:
        return _blank(denial)

    bound_subject = actor_id or user_id
    host_owner = host_owner_subject_or_empty()
    denial = _principal_denial(
        bound_subject=bound_subject, host_owner=host_owner, user_id=user_id, actor_id=actor_id,
    )
    if denial:
        return _blank(denial)

    _row, facts, source_label, denial = _session_checks(
        sessions, session_id=session_id, home=home, bound_subject=bound_subject,
        session_key=session_key, chat_id=chat_id, chat_type=chat_type,
    )
    if denial:
        return _blank(denial)

    fork_origin, denial = _environment_denial()
    if denial:
        return _blank(denial)

    lineage_kind = str(facts.get("lineage_kind") or "none")
    if lineage_kind == "delegate":
        return _blank("lineage_delegate")

    project_id, project_state, denial = _project_facts(facts)
    if denial:
        return _blank(denial)

    denial = _live_route_denial(authority, session_id, session_key)
    if denial:
        return _blank(denial)

    return {
        "schema": _SCHEMA,
        "verified": True,
        "reason": "ok",
        "profile_id": profile_name,
        "session_id": session_id,
        "project_id": project_id,
        "project_state": project_state,
        "source": {
            "platform": platform or None,
            "label": source_label or None,
            "chat_type": str(facts.get("chat_type") or "") or None,
            "local": platform == "local",
            "direct": True,
            "automation": False,
            "turn_origin": None,
            "delegated_child": False,
            "fork_origin": fork_origin or None,
            "same_session_review": fork_origin == _SAME_SESSION_REVIEW_ORIGIN,
        },
        "lineage": {
            "kind": lineage_kind,
            "parent_session_id": facts.get("parent_session_id"),
        },
    }


__all__ = ["denied_turn_identity", "turn_identity"]
