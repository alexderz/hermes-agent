"""Trusted host facts for an explicit direct-operator slash command.

Neutral identity/status/target-scope seam for plugins that act before any model
turn. Nothing here imports a plugin, reads plugin config, or trusts caller
arguments as identity. The facts are derived from the authenticated local
authority context, the profile session store, and the profile's project store.
"""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator, Mapping

_SCHEMA = 1
_AUTOMATION_SOURCES = frozenset({
    "subagent", "cron", "kanban", "tool", "oneshot", "a2a", "webhook", "api_server",
})
_EXTRA_DISALLOWED_SOURCES = frozenset({
    "bot_room", "bot_peer_dm", "peer", "background_review", "delegate", "delegated", "fork",
})
_DISALLOWED_IDENTITY_SOURCES = _AUTOMATION_SOURCES | _EXTRA_DISALLOWED_SOURCES
_DIRECT_CHAT_TYPES = frozenset({"dm", "private"})
_PROJECT_OWNER_MISSING = "durable_project_owner_session_designation"


@dataclass
class CommandContext:
    runner: Any
    source: Any
    session_id: str
    session_key: str
    session_entry: Any = None
    actor: Any = None
    profile_id: str | None = None
    source_authorized: bool = False
    operator_verified: bool = False
    launched_by_hermes: bool = False
    active: bool = True


_COMMAND_CONTEXT: ContextVar[CommandContext | None] = ContextVar(
    "hermes_command_identity_context", default=None
)


@contextmanager
def bind_command_context(
    *,
    runner: Any,
    source: Any,
    session_id: str,
    session_key: str,
    session_entry: Any = None,
    actor: Any = None,
    profile_id: str | None = None,
    source_authorized: bool = False,
    operator_verified: bool = False,
    launched_by_hermes: bool = False,
) -> Iterator[CommandContext]:
    """Bind the gateway-verified command context for the handler's duration."""
    context = CommandContext(
        runner=runner,
        source=source,
        session_id=str(session_id or ""),
        session_key=str(session_key or ""),
        session_entry=session_entry,
        actor=actor,
        profile_id=None if profile_id is None else str(profile_id),
        source_authorized=bool(source_authorized),
        operator_verified=bool(operator_verified),
        launched_by_hermes=bool(launched_by_hermes),
    )
    token = _COMMAND_CONTEXT.set(context)
    try:
        yield context
    finally:
        context.active = False
        _COMMAND_CONTEXT.reset(token)


def current_command_context() -> CommandContext | None:
    return _COMMAND_CONTEXT.get()


def _profile_name(profile_home: Path) -> str:
    from hermes_constants import profile_layout_name

    return profile_layout_name(profile_home) or "default"


def _same_owner(stored: Any, subject: Any) -> bool:
    if not isinstance(stored, str) or not stored.strip() or not isinstance(subject, str) or not subject.strip():
        return False
    try:
        from gateway.owner_identity import same_owner

        return bool(same_owner(stored.strip(), subject.strip()))
    except Exception:  # health: allow BLE001 -- owner-rule check may cross plugin auth rules; any failure must deny a match
        return False


def _path_matches(ref: Any, profile_home: Path) -> bool:
    if not isinstance(ref, str) or not ref.strip():
        return False
    try:
        return Path(ref).expanduser().resolve(strict=False) == profile_home.resolve(strict=False)
    except (OSError, RuntimeError, ValueError):
        return False


def _profile_matches(ref: Any, profile_home: Path, profile_name: str) -> bool:
    if _path_matches(ref, profile_home):
        return True
    if isinstance(ref, str) and ref.strip() == profile_name:
        return True
    if isinstance(ref, str) and ref.strip():
        try:
            from hermes_cli.profiles import profile_matches_home

            return bool(profile_matches_home(ref.strip(), profile_home))
        except Exception:  # health: allow BLE001 -- profile registry lookup is best-effort; an unreadable registry must not match
            return False
    return False


def _project_is_active(profile_home: Path, project_id: str) -> bool:
    try:
        from hermes_cli.projects_db import is_active_project_id

        return bool(is_active_project_id(profile_home, project_id))
    except Exception:  # health: allow BLE001 -- projects store boundary: any read error means the project is not active
        return False


def _source_platform(source: Any) -> str:
    raw = getattr(source, "platform", None)
    return str(getattr(raw, "value", raw) or "").strip().lower()


def _session_facts(
    sessions: Any, session_id: str, profile_home: Path, actor_subject: str
) -> tuple[dict[str, Any], str]:
    facts: dict[str, Any] = {
        "session_id": session_id,
        "member": False,
        "active": False,
        "owned": False,
        "source": None,
        "chat_type": None,
        "lineage_kind": "none",
        "is_branch": False,
        "is_delegate": False,
        "is_reset": False,
        "parent_session_id": None,
        "project": {"state": "auto", "project_id": None, "project_active": False},
    }
    if not isinstance(session_id, str) or not session_id.strip():
        return facts, "session_missing"
    sid = session_id.strip()
    try:
        owned_by_profile = bool(sessions.owns_session(sid))
        row = sessions.get(sid) if owned_by_profile else None
    except Exception:  # health: allow BLE001 -- session store boundary: any read error must fail closed as unavailable
        return facts, "session_store_unavailable"
    if row is None:
        return facts, "session_missing"
    facts["member"] = True
    facts["active"] = row.ended_at is None
    facts["owned"] = _same_owner(row.user_id, actor_subject)
    facts["source"] = row.source
    facts["chat_type"] = row.chat_type
    kind = getattr(row, "lineage_kind", None)
    kind_value = str(getattr(kind, "value", kind) or "none")
    if kind_value == "none":
        if getattr(row, "branched_from", None):
            kind_value = "branch"
        elif getattr(row, "reset_from", None):
            kind_value = "reset"
    facts["lineage_kind"] = kind_value
    facts["is_branch"] = kind_value == "branch"
    facts["is_delegate"] = kind_value == "delegate"
    facts["is_reset"] = kind_value == "reset"
    parent = getattr(row, "parent_session_id", None)
    facts["parent_session_id"] = str(parent) if parent else None
    raw_project = getattr(row, "project_id", None)
    if raw_project is None:
        state, project_id = "auto", None
    elif raw_project == "":
        state, project_id = "detached", None
    else:
        state, project_id = "assigned", str(raw_project)
    active = bool(state == "assigned" and project_id and _project_is_active(profile_home, project_id))
    facts["project"] = {"state": state, "project_id": project_id, "project_active": active}
    if not facts["active"]:
        return facts, "session_ended"
    if not facts["owned"]:
        return facts, "session_not_owned"
    if is_disallowed_identity_source(
        facts["source"], getattr(row, "created_source", None)
    ):
        return facts, "session_automation_source"
    if str(facts["chat_type"] or "").strip().lower() not in _DIRECT_CHAT_TYPES:
        return facts, "session_not_direct"
    return facts, "ok"


def _designation_facts(
    profile_home: Path, current: dict[str, Any], actor_subject: str, host_owner: str,
) -> dict[str, Any]:
    """Read-only project-owner designation facts for the current session."""
    out = {
        "supported": True, "verified": False, "session_id": None,
        "designated_by": None, "designated_at": None,
        "missing": _PROJECT_OWNER_MISSING,
    }
    project = current.get("project") if isinstance(current, dict) else None
    project_id = project.get("project_id") if isinstance(project, dict) else None
    if project.get("state") != "assigned" or not project_id:
        return out
    try:
        from hermes_cli.projects_db import get_project_owner_session_readonly

        designation = get_project_owner_session_readonly(profile_home, project_id)
    except Exception:  # health: allow BLE001 -- projects store boundary: any read error leaves designation unverified
        designation = None
    if designation is None:
        return out
    out.update({
        "session_id": designation.session_id,
        "designated_by": designation.designated_by,
        "designated_at": designation.designated_at,
        "missing": "",
    })
    original = not (
        current.get("is_branch") or current.get("is_delegate") or current.get("is_reset")
    )
    out["verified"] = bool(
        current.get("member") and current.get("active") and current.get("owned")
        and project.get("project_active") is True
        and original
        and designation.session_id == current.get("session_id")
        and _same_owner(designation.designated_by, actor_subject)
        and (not host_owner or _same_owner(designation.designated_by, host_owner))
    )
    return out


def _blank_contract(reason: str) -> dict[str, Any]:
    return {
        "schema": _SCHEMA,
        "verified": False,
        "reason": reason,
        "profile": {"verified": False, "name": None},
        "operator": {
            "verified": False, "host_owner": False, "principal": None, "direct_local": False,
        },
        "source": {
            "platform": None, "chat_type": None, "bot": False, "local": False, "active": False,
        },
        "session": None,
        "project_owner": {
            "supported": True, "verified": False, "session_id": None,
            "designated_by": None, "designated_at": None,
            "missing": _PROJECT_OWNER_MISSING,
        },
        "target": {
            "requested": False, "kind": None, "session_id": None, "project_id": None,
            "authorized": False, "reason": "not_evaluated", "session": None,
        },
        "mutation_allowed": False,
    }


def _profile_ok(
    context: CommandContext, source: Any, actor: Any, profile_home: Path, profile_name: str,
) -> bool:
    profile_ok = _profile_matches(context.profile_id, profile_home, profile_name)
    source_profile = getattr(source, "profile", None)
    if isinstance(source_profile, str) and source_profile.strip():
        profile_ok = profile_ok and _profile_matches(source_profile.strip(), profile_home, profile_name)
    if actor is not None and not _profile_matches(
        getattr(actor, "profile_id", None), profile_home, profile_name
    ):
        return False
    return bool(profile_ok)


def _operator_state(
    *, context: CommandContext, platform: str, chat_type: str, is_bot: bool,
    actor: Any, actor_subject: str, source_user: str, host_owner_value: str,
    launched_by_hermes: bool, operator_verified: bool,
) -> tuple[bool, bool, bool, bool]:
    direct_local = bool(
        platform == "local"
        and chat_type in _DIRECT_CHAT_TYPES
        and not is_bot
        and context.source_authorized
        and operator_verified
        and actor is not None
        and actor_subject
        and not launched_by_hermes
    )
    host_owner = bool(actor_subject and _same_owner(actor_subject, host_owner_value))
    source_owner = bool(source_user and actor_subject and _same_owner(source_user, actor_subject))
    source_active = bool(
        direct_local
        and context.session_entry is not None
        and str(getattr(context.session_entry, "session_id", "") or "") == context.session_id
    )
    return direct_local, host_owner, source_owner, source_active


def _source_denial_reason(
    *, platform: str, context: CommandContext, operator_verified: bool, launched_by_hermes: bool,
    profile_ok: bool, actor: Any, actor_subject: str, host_owner: bool,
    direct_local: bool, source_owner: bool, source_active: bool,
) -> str:
    if platform != "local":
        return "not_local_surface"
    if not context.source_authorized:
        return "source_not_authenticated"
    if not operator_verified:
        return "operator_not_verified"
    if launched_by_hermes:
        return "model_initiated_command"
    if not profile_ok:
        return "profile_mismatch"
    if actor is None or not actor_subject:
        return "not_authenticated"
    if not host_owner:
        return "not_host_owner"
    if not direct_local or not source_owner:
        return "source_not_direct_operator"
    if not source_active:
        return "source_inactive"
    return ""


def _evaluate_target(
    result: dict[str, Any], *, context: CommandContext, sessions: Any, profile_home: Path,
    actor_subject: str, current: dict[str, Any], target_session_id: Any, target_project_id: Any,
) -> dict[str, Any]:
    session_requested = isinstance(target_session_id, str) and bool(target_session_id.strip())
    project_requested = isinstance(target_project_id, str) and bool(target_project_id.strip())
    if session_requested and project_requested:
        result["target"] = {
            "requested": True, "kind": None, "session_id": None, "project_id": None,
            "authorized": False, "reason": "invalid_target", "session": None,
        }
        return result
    if not session_requested and not project_requested:
        result["target"] = {
            "requested": False, "kind": None, "session_id": None, "project_id": None,
            "authorized": False, "reason": "target_not_requested", "session": None,
        }
        return result

    if session_requested:
        target_sid = target_session_id.strip()
        if target_sid == context.session_id:
            target_session, reason = current, "ok"
        else:
            target_session, reason = _session_facts(sessions, target_sid, profile_home, actor_subject)
            if reason != "ok":
                reason = "target_" + reason
        authorized = reason == "ok"
        result["target"] = {
            "requested": True, "kind": "session", "session_id": target_sid, "project_id": None,
            "authorized": authorized, "reason": reason, "session": target_session,
        }
        result["mutation_allowed"] = bool(authorized and result["verified"])
        return result

    # Project target: explicit project, explicit current-session membership, and a
    # durable non-inherited project-owner session designation (not available yet).
    target_pid = target_project_id.strip()
    target = {
        "requested": True, "kind": "project", "session_id": None, "project_id": target_pid,
        "authorized": False, "reason": "project_membership_mismatch", "session": None,
    }
    result["target"] = target
    if not _project_is_active(profile_home, target_pid):
        target["reason"] = "project_inactive"
        return result
    project = current["project"]
    if project["state"] == "auto":
        target["reason"] = "project_membership_auto"
        return result
    if project["state"] == "detached":
        target["reason"] = "project_membership_detached"
        return result
    if project["project_id"] != target_pid:
        target["reason"] = "project_membership_mismatch"
        return result
    if current["is_branch"] or current["is_delegate"] or current["is_reset"]:
        target["reason"] = "not_project_owner"
        return result
    owner = result["project_owner"]
    if owner["missing"]:
        target["reason"] = "designation_unavailable"
        return result
    if owner["session_id"] != context.session_id:
        target["reason"] = "not_project_owner"
        return result
    if not owner["verified"]:
        target["reason"] = "designation_invalid"
        return result
    target["authorized"] = True
    target["reason"] = "ok"
    result["mutation_allowed"] = True
    return result


def identity_from_context(
    *,
    context: CommandContext,
    sessions: Any,
    profile_home: Path | str,
    target_session_id: Any = None,
    target_project_id: Any = None,
) -> dict[str, Any]:
    """Read-only neutral facts for the bound command and optional explicit target."""
    profile_home = Path(profile_home).expanduser().resolve(strict=False)
    result = _blank_contract("not_authenticated")
    profile_name = _profile_name(profile_home)
    result["profile"] = {"verified": False, "name": profile_name}
    source = context.source
    actor = context.actor
    actor_subject = str(getattr(actor, "subject", "") or "").strip() if actor is not None else ""
    principal = actor_subject or None
    result["operator"]["principal"] = principal
    platform = _source_platform(source)
    chat_type = str(getattr(source, "chat_type", "") or "").strip().lower()
    is_bot = bool(getattr(source, "is_bot", False))
    source_user = str(getattr(source, "user_id", "") or "").strip()
    result["source"] = {
        "platform": platform or None,
        "chat_type": chat_type or None,
        "bot": is_bot,
        "local": platform == "local",
        "active": False,
    }

    # Profile: the authority's profile home must be this plugin's profile home.
    profile_ok = _profile_ok(context, source, actor, profile_home, profile_name)
    result["profile"]["verified"] = bool(profile_ok)

    # Operator/source: only the authenticated local owner surface.
    launched_by_hermes = bool(getattr(context, "launched_by_hermes", False))
    operator_verified = bool(getattr(context, "operator_verified", False))
    host_owner_value = _host_owner()
    direct_local, host_owner, source_owner, source_active = _operator_state(
        context=context, platform=platform, chat_type=chat_type, is_bot=is_bot,
        actor=actor, actor_subject=actor_subject, source_user=source_user,
        host_owner_value=host_owner_value, launched_by_hermes=launched_by_hermes,
        operator_verified=operator_verified,
    )
    result["source"]["active"] = source_active
    result["operator"] = {
        "verified": bool(direct_local and host_owner and source_owner and profile_ok),
        "host_owner": host_owner,
        "principal": principal,
        "direct_local": direct_local,
        "operator_verified": operator_verified,
        "provenance": "hermes_turn" if launched_by_hermes else "direct_local",
    }
    denial = _source_denial_reason(
        platform=platform, context=context, operator_verified=operator_verified,
        launched_by_hermes=launched_by_hermes, profile_ok=profile_ok, actor=actor,
        actor_subject=actor_subject, host_owner=host_owner, direct_local=direct_local,
        source_owner=source_owner, source_active=source_active,
    )
    if denial:
        result["reason"] = denial
        return result

    current, current_reason = _session_facts(
        sessions, context.session_id, profile_home, actor_subject
    )
    result["session"] = current
    if current_reason != "ok":
        result["reason"] = current_reason
        return result

    result["verified"] = True
    result["reason"] = "ok"
    result["project_owner"] = _designation_facts(
        profile_home, current, actor_subject, _host_owner()
    )
    return _evaluate_target(
        result, context=context, sessions=sessions, profile_home=profile_home,
        actor_subject=actor_subject, current=current,
        target_session_id=target_session_id, target_project_id=target_project_id,
    )


def _host_owner() -> str:
    try:
        from gateway.owner_identity import host_owner_subject

        return host_owner_subject()
    except Exception:  # health: allow BLE001 -- host owner identity boundary: failure yields empty owner and denies
        return ""


def denied_identity(reason: str) -> dict[str, Any]:
    """A fail-closed identity result with *reason* at both levels."""
    result = _blank_contract(reason)
    result["target"]["reason"] = reason
    return result


def command_identity(
    *,
    sessions: Any,
    profile_home: Path | str,
    target_session_id: Any = None,
    target_project_id: Any = None,
) -> dict[str, Any]:
    """Facts for the currently bound gateway command, or a fail-closed denial."""
    context = current_command_context()
    if context is None or not context.active:
        return denied_identity("no_command_context")
    try:
        return identity_from_context(
            context=context,
            sessions=sessions,
            profile_home=profile_home,
            target_session_id=target_session_id,
            target_project_id=target_project_id,
        )
    except Exception:  # health: allow BLE001 -- top-level fail-closed boundary: any identity evaluation error denies
        return denied_identity("identity_unavailable")


# Shared trusted membership helpers reused by the per-turn identity seam.
def normalized_profile_name(profile_home: Path | str) -> str:
    return _profile_name(Path(profile_home).expanduser().resolve(strict=False))


def profile_reference_matches(ref: Any, profile_home: Path | str) -> bool:
    home = Path(profile_home).expanduser().resolve(strict=False)
    return _profile_matches(ref, home, _profile_name(home))


def owner_subject_matches(stored: Any, subject: Any) -> bool:
    return _same_owner(stored, subject)


def host_owner_subject_or_empty() -> str:
    return _host_owner()


def session_membership_facts(
    sessions: Any, session_id: str, profile_home: Path | str, actor_subject: str,
) -> tuple[dict[str, Any], str]:
    home = Path(profile_home).expanduser().resolve(strict=False)
    return _session_facts(sessions, session_id, home, actor_subject)


def source_platform_value(source: Any) -> str:
    return _source_platform(source)


def is_automation_source(label: Any) -> bool:
    return not isinstance(label, str) or not label.strip() or label.strip().lower() in _AUTOMATION_SOURCES


def is_disallowed_identity_source(source: Any, created_source: Any = None) -> bool:
    """Shared source/created_source exclusion for command, owner and turn identity."""
    src = source.strip().lower() if isinstance(source, str) else ""
    created = created_source.strip().lower() if isinstance(created_source, str) else ""
    return (
        not src
        or src in _DISALLOWED_IDENTITY_SOURCES
        or created in _DISALLOWED_IDENTITY_SOURCES
    )


def is_direct_chat_type(value: Any) -> bool:
    return isinstance(value, str) and value.strip().lower() in _DIRECT_CHAT_TYPES


__all__ = [
    "CommandContext",
    "bind_command_context",
    "command_identity",
    "current_command_context",
    "denied_identity",
    "host_owner_subject_or_empty",
    "identity_from_context",
    "is_automation_source",
    "is_direct_chat_type",
    "is_disallowed_identity_source",
    "normalized_profile_name",
    "owner_subject_matches",
    "profile_reference_matches",
    "session_membership_facts",
    "source_platform_value",
]
