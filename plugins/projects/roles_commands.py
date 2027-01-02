"""Slash command ``/role`` and ``hermes role`` CLI."""

from __future__ import annotations

import argparse
import json
import re
import sys
from typing import Any, Mapping

from hermes_sdk import CliArgument, CliResult

from .roles_icons import (
    BUILTIN_ROLES,
    IconSpecError,
    clear_icon,
    generate_icon,
    public_icon,
    save_icon,
    validate_icon_spec,
)
from .roles_resolver import resolve_effective_role, resolve_lineage_root
from .roles_service import (
    assign_role,
    build_state,
    clear_role,
    empty_list_message,
    emit_roles,
    holder_count,
    seed_starter_roles,
    write_role_with_icon,
)
from .roles_store import (
    NO_ROLE,
    UNINITIALIZED,
    RoleError,
    UnknownRoleError,
    active_scope,
    get_assignment,
    list_role_names,
    list_roles,
    read_role,
    scope_or_none,
    validate_role_name,
)
from .roles_specialist import create_tagged_session

HELP = """\
/role — session behavioral roles

/role <name>                 Assign a role to this chat
/role off                    Clear this chat's role (aliases: clear, none, remove)
/role show                   Show the current role and character budget
/role list                   List roles in this profile
/role icon <name>            Generate a sidebar icon from the role text
/role icon <name> <hint>     Generate an icon using a visual motif
/role icon <name> path <d>   Save explicit SVG paths (join paths with |)
/role icon <name> {json}     Save an explicit icon spec
/role icon <name> reset      Remove a custom icon
/role help                   Show this help
"""

_CLEAR_ALIASES = frozenset({"off", "clear", "none", "remove"})


def _show_invalid(name: str, source: str, reason: str) -> str:
    text = reason if reason.endswith(".") else f"{reason}."
    return f"Role: {name} (source: {source}) — INVALID (not injected): {text}"


def _show_valid(inspection: Any, source: str) -> str:
    icon = public_icon(inspection.name)
    math = (
        f"{inspection.body_chars:,} body + {inspection.header_chars:,} header = "
        f"{inspection.rendered_chars:,} / 4,000 chars (max body: {inspection.max_body_chars:,})"
    )
    icon_line = f"Icon: {icon['source']} {icon['color']}"
    return f"Role: {inspection.name} (source: {source})\n{math}\n{icon_line}\n\n{inspection.body}"


def show_current(session_id: str, *, probe: Any = None) -> str:
    if not session_id:
        return NO_ROLE
    scope = scope_or_none()
    sessions = scope.sessions if scope is not None else None
    role = resolve_effective_role(
        {"session_id": session_id, "conversation_id": ""}, ctx=probe, sessions=sessions
    )
    if role is None:
        root = resolve_lineage_root(session_id, sessions=sessions) or session_id
        entry = get_assignment(root)
        if not entry or not entry.get("role"):
            return NO_ROLE
        inspection = read_role(str(entry["role"]))
        source = str(entry.get("source") or "explicit")
        if not inspection.valid:
            return _show_invalid(
                inspection.name, source, inspection.invalid_reason or "invalid"
            )
        return _show_valid(inspection, source)
    inspection = read_role(role.name)
    if not inspection.valid:
        return _show_invalid(
            role.name, role.source, inspection.invalid_reason or "invalid"
        )
    return _show_valid(inspection, role.source)


def format_list(session_id: str = "", *, probe: Any = None) -> str:
    roles = list_roles()
    if not roles:
        return empty_list_message()
    active = ""
    if session_id:
        scope = scope_or_none()
        sessions = scope.sessions if scope is not None else None
        current = resolve_effective_role(
            {"session_id": session_id}, ctx=probe, sessions=sessions
        )
        active = current.name if current else ""
    lines = []
    for inspection in roles:
        holders = holder_count(inspection.name)
        marker = "  ← active" if inspection.name == active else ""
        if not inspection.valid:
            lines.append(
                f"{inspection.name}  INVALID: {inspection.invalid_reason}  "
                f"sessions {holders}{marker}"
            )
            continue
        headroom = inspection.max_body_chars - inspection.body_chars
        lines.append(
            f"{inspection.name}  {inspection.body_chars:,} body  "
            f"headroom {headroom:,}  sessions {holders}{marker}"
        )
    return "\n".join(lines)


def _generation_failure(name: str) -> str:
    fallback = "built-in icon" if name in BUILTIN_ROLES else "default hexagon"
    return (
        f"Could not generate an icon for {name!r} "
        "(the icon generator was unavailable or returned invalid geometry). "
        f"The role keeps the {fallback}."
    )


def _save_explicit(name: str, spec: dict[str, Any]) -> str:
    save_icon(name, spec)
    emit_roles(name)
    return f"Saved a custom icon for {name!r} ({spec['color']})."


def parse_path_spec(text: str, color: str | None = None) -> dict[str, Any]:
    body = text.strip()
    chosen = color or "sapphire"
    if color is None:
        match = re.search(r"\s+color\s+([a-z]+)\s*$", body)
        if match:
            chosen = match.group(1)
            body = body[: match.start()]
    paths = [part.strip() for part in body.split("|") if part.strip()]
    return validate_icon_spec({"paths": paths, "color": chosen, "circles": []})


def handle_icon(rest: str, *, llm: Any = None) -> str:
    text = rest.strip()
    if not text:
        return "Usage: /role icon <name> [hint | path <d> | {json} | reset]"
    name_token, _, tail = text.partition(" ")
    try:
        clean = validate_role_name(name_token)
    except RoleError as exc:
        return str(exc)
    inspection = read_role(clean)
    if inspection.missing:
        return str(UnknownRoleError(clean, list_role_names()))
    tail = tail.strip()
    lower_tail = tail.lower()
    try:
        if lower_tail == "reset":
            clear_icon(clean)
            emit_roles(clean)
            return f"Cleared the custom icon for {clean!r}."
        if tail.startswith("{"):
            return _save_explicit(clean, validate_icon_spec(json.loads(tail)))
        if lower_tail == "path" or lower_tail.startswith("path "):
            raw = tail[4:].strip() if lower_tail.startswith("path") else ""
            return _save_explicit(clean, parse_path_spec(raw))
    except (IconSpecError, json.JSONDecodeError, RoleError) as exc:
        return f"Icon for {clean!r} was not saved: {exc}"
    spec = generate_icon(llm, clean, inspection.body, tail or None)
    if spec is None:
        return _generation_failure(clean)
    return _save_explicit(clean, spec)


def handle_role_command(
    raw_args: str = "",
    *,
    session_id: str = "",
    session_key: str = "",
    platform: str = "",
    source: Any = None,
    probe: Any = None,
    **kwargs: Any,
) -> str:
    text = (raw_args or "").strip()
    lower = text.lower()
    if not lower or lower == "show":
        return show_current(session_id, probe=probe)
    if lower == "list":
        return format_list(session_id, probe=probe)
    if lower == "help":
        return HELP
    if lower in _CLEAR_ALIASES:
        if not session_id:
            return UNINITIALIZED
        try:
            return str(clear_role(session_id)["message"])
        except RoleError as exc:
            return str(exc)
    head, _, rest = text.partition(" ")
    if head.lower() == "icon":
        scope = scope_or_none()
        return handle_icon(rest, llm=scope.llm if scope is not None else None)
    if rest:
        listed = ", ".join(list_role_names()) or "(none)"
        return (
            f"Unknown role {text!r}. Available roles: {listed}. "
            "Use /role off to clear, or /role list to inspect."
        )
    try:
        clean = validate_role_name(head)
    except RoleError as exc:
        return str(exc)
    if not session_id:
        return UNINITIALIZED
    try:
        return str(assign_role(session_id, clean)["message"])
    except UnknownRoleError as exc:
        listed = ", ".join(exc.available) or "(none)"
        return (
            f"Unknown role {exc.name!r}. Available roles: {listed}. "
            "Use /role off to clear, or /role list to inspect."
        )
    except RoleError as exc:
        return str(exc)


# ── CLI behavior ────────────────────────────────────────────────────────────


def _cli_list(as_json: bool) -> tuple[str, int]:
    roles = list_roles()
    if as_json:
        state = build_state()
        return json.dumps({"roles": state["roles"]}, indent=2), 0
    if not roles:
        return empty_list_message(), 0
    lines = ["ROLE  CHARS  SESSIONS  STATUS"]
    for inspection in roles:
        status = "ok" if inspection.valid else f"INVALID: {inspection.invalid_reason}"
        lines.append(
            f"{inspection.name}  {inspection.body_chars:,}  "
            f"{holder_count(inspection.name)}  {status}"
        )
    return "\n".join(lines), 0


def _cli_show(name: str, as_json: bool) -> tuple[str, int]:
    try:
        clean = validate_role_name(name)
    except RoleError as exc:
        text = json.dumps({"ok": False, "error": str(exc)}, indent=2) if as_json else str(exc)
        return text, 1
    inspection = read_role(clean)
    payload = {
        "name": inspection.name,
        "body_chars": inspection.body_chars,
        "header_chars": inspection.header_chars,
        "rendered_chars": inspection.rendered_chars,
        "max_body_chars": inspection.max_body_chars,
        "valid": inspection.valid,
        "invalid_reason": inspection.invalid_reason,
        "missing": inspection.missing,
        "body": inspection.body,
    }
    if as_json:
        return json.dumps(payload, indent=2), (0 if not inspection.missing else 1)
    if inspection.missing:
        return str(UnknownRoleError(clean, list_role_names())), 1
    source = "explicit"
    if not inspection.valid:
        return (
            _show_invalid(inspection.name, source, inspection.invalid_reason or "invalid"),
            0,
        )
    return _show_valid(inspection, source), 0


def _resolve_session(token: str) -> str:
    scope = scope_or_none()
    sessions = scope.sessions if scope is not None else None
    found = None
    if sessions is not None:
        try:
            found = sessions.resolve_session(token)
        except Exception:  # health: allow BLE001 -- a store failure reports no matching session
            found = None
    if not found:
        raise RoleError(f"No session matches {token!r}.")
    return str(found)


def _cli_write(
    name: str,
    *,
    body: str,
    icon_json: str | None,
    icon_hint: str | None,
    auto_icon: bool,
    as_json: bool,
) -> tuple[str, int]:
    try:
        icon = json.loads(icon_json) if icon_json else None
    except json.JSONDecodeError as exc:
        message = f"Icon was not saved: {exc}"
        return (json.dumps({"ok": False, "error": message}) if as_json else message), 1
    scope = scope_or_none()
    info = write_role_with_icon(
        name,
        body,
        icon=icon,
        icon_hint=icon_hint,
        auto_icon=auto_icon,
        llm=scope.llm if scope is not None else None,
    )
    return (json.dumps(info, indent=2) if as_json else str(info["message"])), 0


def _cli_set(session: str, name: str, as_json: bool) -> tuple[str, int]:
    session_id = _resolve_session(session)
    info = assign_role(session_id, name)
    return (json.dumps(info, indent=2) if as_json else str(info["message"])), 0


def _cli_clear(session: str, as_json: bool) -> tuple[str, int]:
    session_id = _resolve_session(session)
    info = clear_role(session_id)
    return (json.dumps(info, indent=2) if as_json else str(info["message"])), 0


def _cli_create_session(
    role: str | None,
    title: str | None,
    *,
    cwd: str | None,
    model: str | None,
    provider: str | None,
    as_json: bool,
) -> tuple[str, int]:
    if not role or not title:
        message = "create-session requires --role and --title."
        return (json.dumps({"ok": False, "error": message}) if as_json else message), 1
    info = create_tagged_session(role, title, cwd=cwd, model=model, provider=provider)
    if as_json:
        return json.dumps(info, indent=2), (0 if info.get("ok") else 1)
    return (str(info["session_id"]) if info.get("ok") else str(info.get("error", ""))), (
        0 if info.get("ok") else 1
    )


def _cli_icon(
    name: str,
    *,
    hint: str | None,
    paths: tuple[str, ...] | list[str] | None,
    color: str | None,
    reset: bool,
    as_json: bool,
) -> tuple[str, int]:
    clean = validate_role_name(name)
    inspection = read_role(clean)
    if inspection.missing:
        raise UnknownRoleError(clean, list_role_names())
    if reset:
        clear_icon(clean)
        emit_roles(clean)
        message = f"Cleared the custom icon for {clean!r}."
        payload = {"ok": True, "role": clean, "message": message}
        return (json.dumps(payload, indent=2) if as_json else message), 0
    if paths:
        spec = validate_icon_spec(
            {
                "paths": list(paths),
                "color": color or "sapphire",
                "circles": [],
            }
        )
        message = _save_explicit(clean, spec)
        payload = {"ok": True, "role": clean, "icon": spec, "message": message}
        return (json.dumps(payload, indent=2) if as_json else message), 0
    scope = scope_or_none()
    spec = generate_icon(
        scope.llm if scope is not None else None, clean, inspection.body, hint
    )
    if spec is None:
        message = _generation_failure(clean)
        payload = {"ok": False, "error": message}
        return (json.dumps(payload, indent=2) if as_json else message), 1
    message = _save_explicit(clean, spec)
    payload = {"ok": True, "role": clean, "icon": spec, "message": message}
    return (json.dumps(payload, indent=2) if as_json else message), 0


def _cli_seed(force: bool, as_json: bool) -> tuple[str, int]:
    info = seed_starter_roles(force=force)
    if as_json:
        return json.dumps(info, indent=2), 0
    parts = []
    if info["written"]:
        parts.append("Seeded " + ", ".join(info["written"]) + ".")
    if info["skipped"]:
        parts.append("Left existing " + ", ".join(info["skipped"]) + " in place.")
    return " ".join(parts) or "No starter roles found.", 0


def _print(payload: Any, as_json: bool) -> None:
    if as_json:
        print(json.dumps(payload, indent=2))
    elif isinstance(payload, str):
        print(payload)
    else:
        print(
            payload.get("message")
            or payload.get("error")
            or json.dumps(payload, indent=2)
        )


def setup_cli(parser: argparse.ArgumentParser) -> None:
    """Argparse tree for the ``hermes role`` compatibility CLI tests."""
    sub = parser.add_subparsers(dest="role_cmd", required=True)
    list_cmd = sub.add_parser("list", help="List roles in this profile")
    list_cmd.add_argument("--json", action="store_true")
    show = sub.add_parser("show", help="Show one role")
    show.add_argument("name")
    show.add_argument("--json", action="store_true")
    write = sub.add_parser("write", help="Write a role from a file or stdin")
    write.add_argument("name")
    write.add_argument("--file")
    write.add_argument("--stdin", action="store_true")
    write.add_argument("--icon-json")
    write.add_argument("--icon-hint")
    write.add_argument("--no-auto-icon", action="store_true")
    write.add_argument("--json", action="store_true")
    set_cmd = sub.add_parser("set", help="Assign a role to a session")
    set_cmd.add_argument("session")
    set_cmd.add_argument("name")
    set_cmd.add_argument("--json", action="store_true")
    clear = sub.add_parser("clear", help="Clear a session role")
    clear.add_argument("session")
    clear.add_argument("--json", action="store_true")
    create = sub.add_parser("create-session", help="Create and tag a visible session")
    create.add_argument("--role", required=True)
    create.add_argument("--title", required=True)
    create.add_argument("--cwd")
    create.add_argument("--model")
    create.add_argument("--provider")
    create.add_argument("--json", action="store_true")
    icon = sub.add_parser("icon", help="Set or clear a role icon")
    icon.add_argument("name")
    icon.add_argument("--hint")
    icon.add_argument("--path", action="append", dest="paths")
    icon.add_argument("--color")
    icon.add_argument("--reset", action="store_true")
    icon.add_argument("--json", action="store_true")
    seed = sub.add_parser("seed", help="Install the bundled starter roles")
    seed.add_argument("--force", action="store_true")
    seed.add_argument("--json", action="store_true")


def _read_write_body(args: argparse.Namespace) -> str | None:
    if bool(args.file) == bool(args.stdin):
        return None
    if args.stdin:
        return sys.stdin.read()
    from pathlib import Path

    return Path(args.file).read_text(encoding="utf-8-sig")


def _cli_create_session_args(args: argparse.Namespace, as_json: bool) -> tuple[str, int]:
    return _cli_create_session(
        args.role,
        args.title,
        cwd=args.cwd,
        model=args.model,
        provider=args.provider,
        as_json=as_json,
    )


def _cli_write_args(args: argparse.Namespace, as_json: bool) -> tuple[str, int]:
    body = _read_write_body(args)
    if body is None:
        message = "Pass exactly one of --file or --stdin."
        return (json.dumps({"ok": False, "error": message}) if as_json else message), 1
    return _cli_write(
        args.name,
        body=body,
        icon_json=args.icon_json,
        icon_hint=args.icon_hint,
        auto_icon=not args.no_auto_icon,
        as_json=as_json,
    )


def _cli_icon_args(args: argparse.Namespace, as_json: bool) -> tuple[str, int]:
    return _cli_icon(
        args.name,
        hint=args.hint,
        paths=args.paths,
        color=args.color,
        reset=args.reset,
        as_json=as_json,
    )


def run_cli(args: argparse.Namespace) -> int:
    command = getattr(args, "role_cmd", None)
    as_json = bool(getattr(args, "json", False))
    handlers = {
        "list": lambda: _cli_list(as_json),
        "show": lambda: _cli_show(args.name, as_json),
        "write": lambda: _cli_write_args(args, as_json),
        "set": lambda: _cli_set(args.session, args.name, as_json),
        "clear": lambda: _cli_clear(args.session, as_json),
        "create-session": lambda: _cli_create_session_args(args, as_json),
        "icon": lambda: _cli_icon_args(args, as_json),
        "seed": lambda: _cli_seed(bool(args.force), as_json),
    }
    handler = handlers.get(str(command or ""))
    if handler is None:
        print("Usage: hermes role list|show|write|set|clear|create-session|icon|seed")
        return 1
    try:
        text, code = handler()
    except RoleError as exc:
        _print({"ok": False, "error": str(exc)} if as_json else str(exc), as_json)
        return 1
    except IconSpecError as exc:
        message = f"Icon was not saved: {exc}"
        _print({"ok": False, "error": message} if as_json else message, as_json)
        return 1
    if text:
        print(text)
    return code


# ── SDK CLI handlers ────────────────────────────────────────────────────────


def _cli_result(text: str, status: int) -> CliResult:
    return CliResult(text, status)


def _cli_failure(exc: RoleError | IconSpecError, as_json: bool) -> CliResult:
    message = f"Icon was not saved: {exc}" if isinstance(exc, IconSpecError) else str(exc)
    text = json.dumps({"ok": False, "error": message}) if as_json else message
    return _cli_result(text, 1)


def cli_role_list(ctx: Any, values: Mapping[str, Any]) -> CliResult:
    """List roles in this profile."""
    try:
        text, code = _cli_list(bool(values.get("json")))
    except (RoleError, IconSpecError) as exc:
        return _cli_failure(exc, bool(values.get("json")))
    return _cli_result(text, code)


def cli_role_show(ctx: Any, values: Mapping[str, Any]) -> CliResult:
    """Show one role."""
    try:
        text, code = _cli_show(str(values.get("name") or ""), bool(values.get("json")))
    except (RoleError, IconSpecError) as exc:
        return _cli_failure(exc, bool(values.get("json")))
    return _cli_result(text, code)


def cli_role_write(ctx: Any, values: Mapping[str, Any]) -> CliResult:
    """Write a role from a file or stdin."""
    as_json = bool(values.get("json"))
    file_name = values.get("file")
    use_stdin = bool(values.get("stdin"))
    if bool(file_name) == use_stdin:
        return _cli_result("Pass exactly one of --file or --stdin.", 1)
    try:
        if file_name:
            from pathlib import Path

            body = Path(str(file_name)).read_text(encoding="utf-8-sig")
        else:
            ui = getattr(ctx, "ui", None)
            body = ui.read_input() if ui is not None else sys.stdin.read()
    except RoleError as exc:
        return _cli_failure(exc, as_json)
    except OSError as exc:
        return _cli_result(f"Could not read role body: {exc}", 1)
    try:
        text, code = _cli_write(
            str(values.get("name") or ""),
            body=body,
            icon_json=values.get("icon_json"),
            icon_hint=values.get("icon_hint"),
            auto_icon=not bool(values.get("no_auto_icon")),
            as_json=as_json,
        )
    except (RoleError, IconSpecError) as exc:
        return _cli_failure(exc, as_json)
    return _cli_result(text, code)


def cli_role_set(ctx: Any, values: Mapping[str, Any]) -> CliResult:
    """Assign a role to a session."""
    as_json = bool(values.get("json"))
    try:
        text, code = _cli_set(
            str(values.get("session") or ""),
            str(values.get("name") or ""),
            as_json,
        )
    except (RoleError, IconSpecError) as exc:
        return _cli_failure(exc, as_json)
    return _cli_result(text, code)


def cli_role_clear(ctx: Any, values: Mapping[str, Any]) -> CliResult:
    """Clear a session role."""
    as_json = bool(values.get("json"))
    try:
        text, code = _cli_clear(str(values.get("session") or ""), as_json)
    except (RoleError, IconSpecError) as exc:
        return _cli_failure(exc, as_json)
    return _cli_result(text, code)


def cli_role_create_session(ctx: Any, values: Mapping[str, Any]) -> CliResult:
    """Create and tag a visible session."""
    as_json = bool(values.get("json"))
    try:
        text, code = _cli_create_session(
            values.get("role"),
            values.get("title"),
            cwd=values.get("cwd"),
            model=values.get("model"),
            provider=values.get("provider"),
            as_json=as_json,
        )
    except (RoleError, IconSpecError) as exc:
        return _cli_failure(exc, as_json)
    return _cli_result(text, code)


def cli_role_icon(ctx: Any, values: Mapping[str, Any]) -> CliResult:
    """Set or clear a role icon."""
    as_json = bool(values.get("json"))
    try:
        text, code = _cli_icon(
            str(values.get("name") or ""),
            hint=values.get("hint"),
            paths=values.get("path") or values.get("paths"),
            color=values.get("color"),
            reset=bool(values.get("reset")),
            as_json=as_json,
        )
    except (RoleError, IconSpecError) as exc:
        return _cli_failure(exc, as_json)
    return _cli_result(text, code)


def cli_role_seed(ctx: Any, values: Mapping[str, Any]) -> CliResult:
    """Install the bundled starter roles."""
    as_json = bool(values.get("json"))
    try:
        text, code = _cli_seed(bool(values.get("force")), as_json)
    except (RoleError, IconSpecError) as exc:
        return _cli_failure(exc, as_json)
    return _cli_result(text, code)


ROLE_CLI_ARGUMENTS: dict[str, tuple[CliArgument, ...]] = {
    "role list": (CliArgument("--json", help="Emit JSON", flag=True),),
    "role show": (
        CliArgument("name", help="Role name"),
        CliArgument("--json", help="Emit JSON", flag=True),
    ),
    "role write": (
        CliArgument("name", help="Role name"),
        CliArgument("--file", help="Read the markdown body from this file"),
        CliArgument("--stdin", help="Read the markdown body from stdin", flag=True),
        CliArgument("--icon-json", help="Explicit icon spec JSON"),
        CliArgument("--icon-hint", help="Visual motif for icon generation"),
        CliArgument("--no-auto-icon", help="Do not generate an icon", flag=True),
        CliArgument("--json", help="Emit JSON", flag=True),
    ),
    "role set": (
        CliArgument("session", help="Session id, prefix or title"),
        CliArgument("name", help="Role name"),
        CliArgument("--json", help="Emit JSON", flag=True),
    ),
    "role clear": (
        CliArgument("session", help="Session id, prefix or title"),
        CliArgument("--json", help="Emit JSON", flag=True),
    ),
    "role create-session": (
        CliArgument("--role", help="Role name"),
        CliArgument("--title", help="New session title"),
        CliArgument("--cwd"),
        CliArgument("--model"),
        CliArgument("--provider"),
        CliArgument("--json", help="Emit JSON", flag=True),
    ),
    "role icon": (
        CliArgument("name", help="Role name"),
        CliArgument("--hint"),
        CliArgument("--path", help="Explicit SVG path (repeatable)", repeat=True),
        CliArgument("--color"),
        CliArgument("--reset", flag=True),
        CliArgument("--json", help="Emit JSON", flag=True),
    ),
    "role seed": (
        CliArgument("--force", help="Overwrite existing starter roles", flag=True),
        CliArgument("--json", help="Emit JSON", flag=True),
    ),
}

ROLE_CLI_HANDLERS: dict[str, Any] = {
    "role list": cli_role_list,
    "role show": cli_role_show,
    "role write": cli_role_write,
    "role set": cli_role_set,
    "role clear": cli_role_clear,
    "role create-session": cli_role_create_session,
    "role icon": cli_role_icon,
    "role seed": cli_role_seed,
}


__all__ = [
    "HELP",
    "ROLE_CLI_ARGUMENTS",
    "ROLE_CLI_HANDLERS",
    "format_list",
    "handle_icon",
    "handle_role_command",
    "parse_path_spec",
    "run_cli",
    "setup_cli",
    "show_current",
]
