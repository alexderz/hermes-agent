"""Freeform 16x16 sidebar icons stored beside role markdown, never inside it."""

from __future__ import annotations

import logging
import math
import re
from typing import Any

from .store import plugin_root, update_json

logger = logging.getLogger(__name__)

COLOR_PALETTE: dict[str, dict[str, str]] = {
    "teal": {"icon": "#2dd4bf", "label": "#94d2cb"},
    "amethyst": {"icon": "#c084fc", "label": "#c9a7eb"},
    "sapphire": {"icon": "#38bdf8", "label": "#9dc5dc"},
    "emerald": {"icon": "#34d399", "label": "#86e0b8"},
    "amber": {"icon": "#f59e0b", "label": "#f3c97b"},
    "rose": {"icon": "#fb7185", "label": "#f6a6b2"},
}
COLOR_NAMES = frozenset(COLOR_PALETTE)
PATH_RE = re.compile(r"^[MmLlHhVvCcSsQqTtAaZz0-9.,+\-\s]+$")
BUILTIN_ROLES = frozenset({"project-owner", "orchestrator"})

OWNER_PATHS = ["M2.2 12.5h11.6l1-7.2-3.3 2.5L8 3.2 4.5 7.8 1.2 5.3l1 7.2z"]
ORCH_PATHS = [
    "M4.6 8h9.2",
    "M4.3 7.1L13 3.2",
    "M4.3 8.9L13 12.8",
    "M11.6 6.2L13.8 8l-2.2 1.8",
    "M10.7 2.5l2.5.6-.8 2.4",
    "M10.7 13.5l2.5-.6-.8-2.4",
]
HEX_PATHS = ["M8 2l5.2 3v6L8 14l-5.2-3V5L8 2z"]

BUILTIN_SPECS: dict[str, dict[str, Any]] = {
    "project-owner": {
        "paths": OWNER_PATHS,
        "circles": [],
        "color": "teal",
        "stroke_width": "1.6",
    },
    "orchestrator": {
        "paths": ORCH_PATHS,
        "circles": [{"cx": 3.0, "cy": 8.0, "r": 1.6}],
        "color": "amethyst",
        "stroke_width": "1.55",
    },
}
HEXAGON: dict[str, Any] = {
    "paths": HEX_PATHS,
    "circles": [],
    "color": "sapphire",
    "stroke_width": "1.55",
}

_ICON_INSTRUCTIONS = (
    "Design one 16 by 16 line icon. Return JSON with paths (1 to 8 SVG path "
    "strings using only commands M L H V C S Q T A Z and numbers), optional "
    "circles (0 to 4 objects with cx, cy, and r inside a 0..16 viewBox; r from "
    "0.2 to 6), and color chosen from teal, amethyst, sapphire, emerald, amber, "
    "or rose."
)
_ICON_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["paths"],
    "properties": {
        "paths": {
            "type": "array",
            "minItems": 1,
            "maxItems": 8,
            "items": {"type": "string"},
        },
        "circles": {
            "type": "array",
            "maxItems": 4,
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["cx", "cy", "r"],
                "properties": {
                    "cx": {"type": "number"},
                    "cy": {"type": "number"},
                    "r": {"type": "number"},
                },
            },
        },
        "color": {"type": "string", "enum": sorted(COLOR_NAMES)},
    },
}


class IconSpecError(ValueError):
    """Explicit icon geometry or color was rejected."""


def meta_path():
    return plugin_root() / "role-meta.json"


def _finite(value: Any, low: float, high: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise IconSpecError("icon numbers must be finite")
    number = float(value)
    if not math.isfinite(number) or number < low or number > high:
        raise IconSpecError("icon numbers are out of range")
    return number


def validate_icon_spec(spec: Any) -> dict[str, Any]:
    """Return a normalized icon spec or raise ``IconSpecError``."""
    if not isinstance(spec, dict):
        raise IconSpecError("icon spec must be an object")
    allowed = {"paths", "circles", "color"}
    extra = set(spec) - allowed
    if extra:
        raise IconSpecError("icon spec has unexpected fields")
    paths = spec.get("paths")
    if not isinstance(paths, list) or not 1 <= len(paths) <= 8:
        raise IconSpecError("icon paths must be a list of 1 to 8 strings")
    clean_paths: list[str] = []
    for item in paths:
        if (
            not isinstance(item, str)
            or not 1 <= len(item) <= 256
            or PATH_RE.fullmatch(item) is None
        ):
            raise IconSpecError("icon path geometry is invalid")
        clean_paths.append(item)
    circles_raw = spec.get("circles", [])
    if circles_raw is None:
        circles_raw = []
    if not isinstance(circles_raw, list) or len(circles_raw) > 4:
        raise IconSpecError("icon circles must be a list of at most 4")
    circles: list[dict[str, float]] = []
    for item in circles_raw:
        if not isinstance(item, dict) or set(item) != {"cx", "cy", "r"}:
            raise IconSpecError("icon circle must have cx, cy, and r")
        circles.append(
            {
                "cx": _finite(item["cx"], 0.0, 16.0),
                "cy": _finite(item["cy"], 0.0, 16.0),
                "r": _finite(item["r"], 0.2, 6.0),
            }
        )
    color = spec.get("color", "sapphire")
    if color is None:
        color = "sapphire"
    if not isinstance(color, str) or color not in COLOR_NAMES:
        raise IconSpecError("icon color is not in the palette")
    return {"paths": clean_paths, "circles": circles, "color": color}


def _default_meta() -> dict[str, Any]:
    return {"schema_version": 1, "icons": {}}


def _load_meta() -> dict[str, Any]:
    path = meta_path()
    if not path.exists() and not path.is_symlink():
        return _default_meta()
    from .store import locked_file

    with locked_file(path):
        from .store import _read_json_file

        loaded = _read_json_file(path, _default_meta())
    icons = loaded.get("icons")
    if not isinstance(icons, dict):
        return _default_meta()
    return {"schema_version": 1, "icons": icons}


def get_icon(name: str) -> dict[str, Any] | None:
    entry = _load_meta()["icons"].get(name)
    if not isinstance(entry, dict):
        return None
    try:
        return validate_icon_spec(entry)
    except IconSpecError:
        return None


def save_icon(name: str, spec: dict[str, Any]) -> dict[str, Any]:
    clean = validate_icon_spec(spec)

    def mutate(doc: dict[str, Any]) -> dict[str, Any]:
        icons = dict(doc.get("icons") or {})
        icons[name] = clean
        return {"schema_version": 1, "icons": icons}

    update_json(meta_path(), mutate, _default_meta())
    return clean


def clear_icon(name: str) -> bool:
    removed = False

    def mutate(doc: dict[str, Any]) -> dict[str, Any]:
        nonlocal removed
        icons = dict(doc.get("icons") or {})
        removed = name in icons
        icons.pop(name, None)
        return {"schema_version": 1, "icons": icons}

    update_json(meta_path(), mutate, _default_meta())
    return removed


def public_icon(name: str) -> dict[str, Any]:
    custom = get_icon(name)
    if custom is not None:
        return {**custom, "source": "custom"}
    builtin = BUILTIN_SPECS.get(name)
    if builtin is not None:
        return {
            "paths": list(builtin["paths"]),
            "circles": [dict(item) for item in builtin["circles"]],
            "color": builtin["color"],
            "source": "builtin",
        }
    return {
        "paths": list(HEXAGON["paths"]),
        "circles": [],
        "color": HEXAGON["color"],
        "source": "fallback",
    }


def generate_icon(
    ctx: Any, name: str, body: str, hint: str | None = None
) -> dict[str, Any] | None:
    """Ask the host LLM for an icon. Any failure returns None so the role write still succeeds."""
    llm = getattr(ctx, "llm", None) if ctx is not None else None
    complete = getattr(llm, "complete_structured", None)
    if not callable(complete):
        return None
    motif = (hint or "").strip() or name
    excerpt = (body or "").strip()[:1500]
    user = f"Role name: {name}\nMotif: {motif}\nRole text:\n{excerpt}"
    try:
        result = complete(
            instructions=_ICON_INSTRUCTIONS,
            input=[{"type": "text", "text": user}],
            json_schema=_ICON_SCHEMA,
            schema_name="session_role_icon",
            purpose="session-roles.icon-gen",
            max_tokens=300,
            temperature=0.2,
        )
        parsed = getattr(result, "parsed", None)
        if not isinstance(parsed, dict):
            return None
        return validate_icon_spec(parsed)
    # health: allow BLE001 -- model errors can echo the prompt
    except Exception as exc:
        logger.warning("session-roles icon generation failed: %s", type(exc).__name__)
        return None
