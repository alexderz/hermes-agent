"""Direct local-operator slash command for exact project-owner session designation."""
from __future__ import annotations

from pathlib import Path

from gateway.owner_identity import host_owner_subject, same_owner


def _profile_name(home: Path) -> str:
    from hermes_cli.projects_db import shared_projects_root

    return shared_projects_root(home)[1]


def _project_label(home: Path, project_id: str) -> str:
    from hermes_cli import projects_db as pdb

    return pdb.project_display_name_readonly(home, project_id) or "this project"


def _operator_subject_and_refusal(actor, live, launched_by_hermes: bool) -> tuple[str, str | None]:
    subject = str(getattr(actor, "subject", "") or "").strip()
    if "session:operator" not in frozenset(getattr(actor, "capabilities", ())):
        return subject, "Refused: this command requires a verified direct operator connection."
    if not same_owner(subject, host_owner_subject()):
        return subject, "Refused: project-owner designation requires the host owner."
    source = getattr(live, "source", None)
    if (source is None or getattr(getattr(source, "platform", None), "value", None) != "local"
            or str(getattr(source, "chat_type", "") or "").lower() not in {"dm", "private"}):
        return subject, "Refused: project-owner designation is available only from a direct local session."
    if not same_owner(getattr(source, "user_id", None), subject):
        return subject, "Refused: this session is not owned by the operator."
    if launched_by_hermes:
        return subject, "Refused: a model-initiated local command cannot use project-owner designation."
    return subject, None


def _show_owner(pdb, home: Path, row, session_id: str) -> str:
    raw_project = getattr(row, "project_id", None)
    if raw_project is None:
        return "This session has automatic (folder-inferred) project membership; no explicit project to inspect."
    if raw_project == "":
        return "This session's project membership is detached; no explicit project to inspect."
    project_id = str(raw_project)
    label = _project_label(home, project_id)
    des = pdb.get_project_owner_session_readonly(home, project_id)
    if des is None:
        return f"No project-owner session is designated for {label}."
    if des.session_id == session_id:
        return f"This session is the designated project-owner session for {label}."
    return f"Another session is the designated project-owner session for {label}; this session is not the owner."


def _clear_owner(pdb, home: Path, profile_name: str, session_id: str) -> str:
    des = pdb.get_project_owner_session_by_session_readonly(home, session_id)
    if des is None:
        return "Refused: no project-owner session is designated for this session."
    label = _project_label(home, des.project_id)
    try:
        with pdb.connect_closing(pdb.projects_db_path(home), profile=profile_name) as conn:
            cleared = pdb.clear_project_owner_session(
                conn, des.project_id, session_id, profile=profile_name
            )
    except (ValueError, pdb.ProjectOwnerConflict):
        return "Refused: the project-owner designation changed; nothing was cleared."
    if not cleared:
        return "Refused: no project-owner session is designated for this session."
    return f"Cleared the project-owner designation for {label}."


def _set_owner(pdb, home: Path, profile_name: str, row, subject: str, session_id: str) -> str:
    from hermes_cli.project_owner import owner_project_membership_error

    raw_project = getattr(row, "project_id", None)
    if raw_project is None:
        return "Refused: this session has no explicit project membership (auto)."
    if raw_project == "":
        return "Refused: this session's project membership is detached."
    project_id = str(raw_project)
    if membership := owner_project_membership_error(home, row, project_id):
        return f"Refused: {membership}."
    label = _project_label(home, project_id)
    try:
        with pdb.connect_closing(pdb.projects_db_path(home), profile=profile_name) as conn:
            pdb.set_project_owner_session(
                conn, project_id, session_id, designated_by=subject, profile=profile_name
            )
    except pdb.ProjectOwnerConflict as exc:
        message = str(exc)
        if "another project" in message:
            return "Refused: this session is already designated for another project; clear it first."
        if "another owner" in message:
            return "Refused: the project-owner designation belongs to another owner; clear it first."
        return f"Refused: another session is already the designated project-owner session for {label}; clear it first."
    except ValueError:
        return "Refused: unknown or archived project."
    return f"This session is now the designated project-owner session for {label}."


def run_project_owner_command(authority, ref, live, actor, arg: str, *, launched_by_hermes: bool = False) -> str:
    """Run ``/project-owner show|set|clear`` for the current active original session."""
    from hermes_cli import projects_db as pdb
    from hermes_cli.project_owner import owner_session_facts

    parts = str(arg or "").strip().split()
    action = parts[0].lower() if parts else "show"
    if len(parts) > 1 or action not in {"show", "set", "clear"}:
        return "Usage: /project-owner [show|set|clear]"
    subject, refusal = _operator_subject_and_refusal(actor, live, launched_by_hermes)
    if refusal:
        return refusal

    home = Path(authority.profile_id)
    profile_name = _profile_name(home)
    row, error = owner_session_facts(ref.session_id, home)
    if error:
        return f"Refused: {error}."

    if action == "show":
        return _show_owner(pdb, home, row, ref.session_id)
    if action == "clear":
        return _clear_owner(pdb, home, profile_name, ref.session_id)
    return _set_owner(pdb, home, profile_name, row, subject, ref.session_id)
