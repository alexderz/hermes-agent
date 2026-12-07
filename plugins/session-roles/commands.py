"""Slash command ``/role`` and ``hermes role`` CLI."""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any

from .events import emit_roles
from .icons import (
    BUILTIN_ROLES,
    IconSpecError,
    clear_icon,
    generate_icon,
    save_icon,
    validate_icon_spec,
)
from .lineage import call_with_persistence
from .service import (
    assign_role,
    build_state,
    clear_role,
    empty_list_message,
    holder_count,
    seed_starter_roles,
    write_role_with_icon,
)
from .store import (
    NO_ROLE,
    UNINITIALIZED,
    RoleError,
    UnknownRoleError,
    list_role_names,
    list_roles,
    read_role,
    validate_role_name,
)
from .resolver import resolve_effective_role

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


def current_ctx() -> Any:
    from .tool import installed_context

    return installed_context()


def _show_invalid(name: str, source: str, reason: str) -> str:
    text = reason if reason.endswith(".") else f"{reason}."
    return f"Role: {name} (source: {source}) — INVALID (not injected): {text}"


def _show_valid(inspection: Any, source: str) -> str:
    from .icons import public_icon

    icon = public_icon(inspection.name)
    math = (
        f"{inspection.body_chars:,} body + {inspection.header_chars:,} header = "
        f"{inspection.rendered_chars:,} / 4,000 chars (max body: {inspection.max_body_chars:,})"
    )
    icon_line = f"Icon: {icon['source']} {icon['color']}"
    return f"Role: {inspection.name} (source: {source})\n{math}\n{icon_line}\n\n{inspection.body}"


def show_current(session_id: str) -> str:
    if not session_id:
        return NO_ROLE
    role = resolve_effective_role({"session_id": session_id, "conversation_id": ""})
    # conversation_id empty forces a lineage walk of session_id.
    if role is None:
        # Tombstone and unassigned both look like no injected role. Show the
        # stored assignment when one exists so an explicit clear is visible.
        from .lineage import resolve_lineage_root
        from .store import get_assignment

        root = resolve_lineage_root(session_id)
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


def format_list(session_id: str = "") -> str:
    roles = list_roles()
    if not roles:
        return empty_list_message()
    active = ""
    if session_id:
        current = resolve_effective_role({"session_id": session_id})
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
    import re

    body = text.strip()
    chosen = color or "sapphire"
    if color is None:
        match = re.search(r"\s+color\s+([a-z]+)\s*$", body)
        if match:
            chosen = match.group(1)
            body = body[: match.start()]
    paths = [part.strip() for part in body.split("|") if part.strip()]
    return validate_icon_spec({"paths": paths, "color": chosen, "circles": []})


def handle_icon(rest: str) -> str:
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
    spec = generate_icon(current_ctx(), clean, inspection.body, tail or None)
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
    **kwargs: Any,
) -> str:
    text = (raw_args or "").strip()
    lower = text.lower()
    if not lower or lower == "show":
        return show_current(session_id)
    if lower == "list":
        return format_list(session_id)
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
        return handle_icon(rest)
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


def _resolve_session(token: str) -> str:
    def work(db: Any) -> str:
        found = db.sessions.resolve_id(token)
        if found is None:
            found = db.sessions.resolve_by_title(token)
        if found is None:
            raise RoleError(f"No session matches {token!r}.")
        return str(found)

    return call_with_persistence(work, None)


def setup_cli(parser: argparse.ArgumentParser) -> None:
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


def _cli_list(as_json: bool) -> int:
    roles = list_roles()
    if as_json:
        state = build_state()
        _print({"roles": state["roles"]}, True)
        return 0
    if not roles:
        print(empty_list_message())
        return 0
    lines = ["ROLE  CHARS  SESSIONS  STATUS"]
    for inspection in roles:
        status = "ok" if inspection.valid else f"INVALID: {inspection.invalid_reason}"
        lines.append(
            f"{inspection.name}  {inspection.body_chars:,}  "
            f"{holder_count(inspection.name)}  {status}"
        )
    print("\n".join(lines))
    return 0


def _cli_show(name: str, as_json: bool) -> int:
    try:
        clean = validate_role_name(name)
    except RoleError as exc:
        _print({"ok": False, "error": str(exc)} if as_json else str(exc), as_json)
        return 1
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
        _print(payload, True)
        return 0 if not inspection.missing else 1
    if inspection.missing:
        print(str(UnknownRoleError(clean, list_role_names())))
        return 1
    source = "explicit"
    if not inspection.valid:
        print(
            _show_invalid(
                inspection.name, source, inspection.invalid_reason or "invalid"
            )
        )
        return 0
    print(_show_valid(inspection, source))
    return 0


def _read_write_body(args: argparse.Namespace) -> str | None:
    if bool(args.file) == bool(args.stdin):
        return None
    if args.stdin:
        return sys.stdin.read()
    from pathlib import Path

    return Path(args.file).read_text(encoding="utf-8-sig")


def run_cli(args: argparse.Namespace) -> int:
    command = getattr(args, "role_cmd", None)
    as_json = bool(getattr(args, "json", False))
    try:
        if command == "list":
            return _cli_list(as_json)
        if command == "show":
            return _cli_show(args.name, as_json)
        if command == "write":
            body = _read_write_body(args)
            if body is None:
                message = "Pass exactly one of --file or --stdin."
                _print({"ok": False, "error": message} if as_json else message, as_json)
                return 1
            icon = json.loads(args.icon_json) if args.icon_json else None
            info = write_role_with_icon(
                args.name,
                body,
                icon=icon,
                icon_hint=args.icon_hint,
                auto_icon=not args.no_auto_icon,
                ctx=current_ctx(),
            )
            _print(info if as_json else info["message"], as_json)
            return 0
        if command == "set":
            session_id = _resolve_session(args.session)
            info = assign_role(session_id, args.name)
            _print(info if as_json else info["message"], as_json)
            return 0
        if command == "clear":
            session_id = _resolve_session(args.session)
            info = clear_role(session_id)
            _print(info if as_json else info["message"], as_json)
            return 0
        if command == "create-session":
            from .specialist import create_tagged_session

            info = create_tagged_session(
                args.role,
                args.title,
                cwd=args.cwd,
                model=args.model,
                provider=args.provider,
            )
            if as_json:
                _print(info, True)
            elif info.get("ok"):
                print(info["session_id"])
            else:
                print(info.get("error", ""))
            return 0 if info.get("ok") else 1
        if command == "icon":
            return _cli_icon(args, as_json)
        if command == "seed":
            info = seed_starter_roles(force=bool(args.force))
            if as_json:
                _print(info, True)
            else:
                parts = []
                if info["written"]:
                    parts.append("Seeded " + ", ".join(info["written"]) + ".")
                if info["skipped"]:
                    parts.append(
                        "Left existing " + ", ".join(info["skipped"]) + " in place."
                    )
                print(" ".join(parts) or "No starter roles found.")
            return 0
    except RoleError as exc:
        _print({"ok": False, "error": str(exc)} if as_json else str(exc), as_json)
        return 1
    except IconSpecError as exc:
        message = f"Icon was not saved: {exc}"
        _print({"ok": False, "error": message} if as_json else message, as_json)
        return 1
    print("Usage: hermes role list|show|write|set|clear|create-session|icon|seed")
    return 1


def _cli_icon(args: argparse.Namespace, as_json: bool) -> int:
    clean = validate_role_name(args.name)
    inspection = read_role(clean)
    if inspection.missing:
        raise UnknownRoleError(clean, list_role_names())
    if args.reset:
        clear_icon(clean)
        emit_roles(clean)
        message = f"Cleared the custom icon for {clean!r}."
        _print(
            {"ok": True, "role": clean, "message": message} if as_json else message,
            as_json,
        )
        return 0
    if args.paths:
        spec = validate_icon_spec(
            {
                "paths": list(args.paths),
                "color": args.color or "sapphire",
                "circles": [],
            }
        )
        message = _save_explicit(clean, spec)
        _print(
            {"ok": True, "role": clean, "icon": spec, "message": message}
            if as_json
            else message,
            as_json,
        )
        return 0
    spec = generate_icon(current_ctx(), clean, inspection.body, args.hint)
    if spec is None:
        message = _generation_failure(clean)
        _print({"ok": False, "error": message} if as_json else message, as_json)
        return 1
    message = _save_explicit(clean, spec)
    _print(
        {"ok": True, "role": clean, "icon": spec, "message": message}
        if as_json
        else message,
        as_json,
    )
    return 0
