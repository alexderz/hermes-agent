"""Freeform SVG icons: validation, slash command, tool write, and CLI."""

from __future__ import annotations

import argparse
import json
import stat

import pytest

from hermes_plugins.session_roles.commands import (
    handle_role_command,
    run_cli,
    setup_cli,
)
from hermes_plugins.session_roles.icons import (
    BUILTIN_SPECS,
    COLOR_PALETTE,
    HEX_PATHS,
    MANAGER_PATHS,
    OWNER_PATHS,
    WORKER_PATHS,
    CHIEF_CIRCLES,
    CHIEF_PATHS,
    IconSpecError,
    clear_icon,
    generate_icon,
    meta_path,
    public_icon,
    save_icon,
    validate_icon_spec,
)
from hermes_plugins.session_roles.service import build_state, write_role_with_icon
from hermes_plugins.session_roles.store import roles_dir, write_role_file
from hermes_plugins.session_roles.tool import handle_session_role, install

HEX = {"paths": ["M8 2l5.2 3v6L8 14l-5.2-3V5L8 2z"], "color": "sapphire"}


class Result:
    def __init__(self, parsed):
        self.parsed = parsed


class LLM:
    def __init__(self, parsed=None, boom=False):
        self.parsed = parsed
        self.boom = boom
        self.kwargs = None

    def complete_structured(self, **kwargs):
        self.kwargs = kwargs
        if self.boom:
            raise RuntimeError("unavailable")
        return Result(self.parsed)


class Ctx:
    def __init__(self, llm):
        self.llm = llm


def _cli(argv):
    parser = argparse.ArgumentParser(prog="hermes")
    setup_cli(parser)
    return parser.parse_args(argv)


def test_validator_accepts_palette_geometry_and_rejects_markup():
    spec = validate_icon_spec(
        {
            "paths": ["M2 2h4", "M4 4"],
            "circles": [{"cx": 3, "cy": 8, "r": 1.6}],
            "color": None,
        }
    )
    assert spec["color"] == "sapphire"
    assert spec["circles"][0]["r"] == 1.6
    with pytest.raises(IconSpecError):
        validate_icon_spec({"paths": ["<script>alert(1)</script>"]})
    with pytest.raises(IconSpecError):
        validate_icon_spec({"paths": ["M1e2 3"]})
    with pytest.raises(IconSpecError):
        validate_icon_spec({"paths": ["M1 2"], "onclick": "no"})
    with pytest.raises(IconSpecError):
        validate_icon_spec(
            {"paths": ["M1 2"], "circles": [{"cx": True, "cy": 1, "r": 1}]}
        )
    with pytest.raises(IconSpecError):
        validate_icon_spec({"paths": ["M1 2"] * 9})
    assert set(COLOR_PALETTE) == {
        "teal",
        "amethyst",
        "sapphire",
        "emerald",
        "amber",
        "rose",
    }
    assert OWNER_PATHS[0].startswith("M2.2 12.5")
    assert MANAGER_PATHS[0].startswith("M8 1.8")
    assert WORKER_PATHS[0].startswith("M6.8 1.8")
    assert CHIEF_PATHS[0].startswith("M3.6 5H12.4")
    assert len(CHIEF_PATHS[0]) <= 256
    assert CHIEF_PATHS[0].count("z") == 3
    assert CHIEF_PATHS[1] == "M8 5V2.6"
    assert not CHIEF_PATHS[1].endswith("z")
    assert CHIEF_CIRCLES == [{"cx": 8.0, "cy": 1.9, "r": 1.0}]
    assert HEX_PATHS[0].startswith("M8 2")
    assert BUILTIN_SPECS["chief"]["color"] == "amber"
    assert BUILTIN_SPECS["chief"]["stroke_width"] == "1.55"
    for spec in BUILTIN_SPECS.values():
        validate_icon_spec({k: spec[k] for k in ("paths", "circles", "color")})


def test_explicit_icon_is_rejected_before_the_markdown_write():
    with pytest.raises(IconSpecError):
        write_role_with_icon("reviewer", "Look closely.", icon={"paths": ["<bad>"]})
    assert not (roles_dir() / "reviewer.md").exists()


def test_generation_failure_keeps_the_role_and_the_hexagon():
    llm = LLM(boom=True)
    info = write_role_with_icon(
        "reviewer", "Look closely.", ctx=Ctx(llm), auto_icon=True
    )
    assert info["ok"] is True
    assert "default hexagon" in info["icon_warning"]
    assert public_icon("reviewer")["source"] == "fallback"
    assert (roles_dir() / "reviewer.md").is_file()
    for role_name in ("owner", "manager", "worker", "chief"):
        llm.kwargs = None
        builtin = write_role_with_icon(
            role_name, "Do the job.", ctx=Ctx(llm), auto_icon=True
        )
        assert "icon_warning" not in builtin
        assert llm.kwargs is None
        assert public_icon(role_name)["source"] == "builtin"


def test_successful_generation_records_purpose_and_sidecar(db):
    parsed = {
        "paths": ["M1 1h4"],
        "circles": [{"cx": 2, "cy": 2, "r": 0.5}],
        "color": "emerald",
    }
    llm = LLM(parsed)
    info = write_role_with_icon(
        "reviewer", "Look closely.", icon_hint="glass", ctx=Ctx(llm)
    )
    assert info["icon"]["color"] == "emerald"
    assert llm.kwargs["purpose"] == "session-roles.icon-gen"
    assert llm.kwargs["max_tokens"] == 300
    assert llm.kwargs["temperature"] == 0.2
    assert llm.kwargs["schema_name"] == "session_role_icon"
    assert llm.kwargs["input"] == [
        {"type": "text", "text": llm.kwargs["input"][0]["text"]}
    ]
    assert "glass" in llm.kwargs["input"][0]["text"]
    path = meta_path()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert path.with_name(".role-meta.json.lock").exists()
    stored = json.loads(path.read_text(encoding="utf-8-sig"))
    assert stored["schema_version"] == 1
    body = (roles_dir() / "reviewer.md").read_text(encoding="utf-8-sig")
    assert "<svg" not in body
    state = build_state()
    icon = next(item["icon"] for item in state["roles"] if item["name"] == "reviewer")
    assert icon["source"] == "custom"
    assert icon["color"] == "emerald"
    assert clear_icon("reviewer") is True
    assert public_icon("reviewer")["source"] == "fallback"


def test_slash_icon_path_json_hint_and_reset(db):
    write_role_file("reviewer", "Look closely.")
    saved = handle_role_command("icon reviewer path M1 1h4 | M2 2h2 color emerald")
    assert saved == "Saved a custom icon for 'reviewer' (emerald)."
    rejected = handle_role_command("icon reviewer path <script>")
    assert rejected.startswith("Icon for 'reviewer' was not saved:")
    assert public_icon("reviewer")["color"] == "emerald"
    raw = json.dumps({"paths": ["M4 4h2"], "color": "rose"})
    assert handle_role_command(f"icon reviewer {raw}").endswith("(rose).")
    llm = LLM({"paths": ["M9 9"], "color": "amber"})
    install(Ctx(llm))
    hinted = handle_role_command("icon reviewer magnifying glass")
    assert hinted == "Saved a custom icon for 'reviewer' (amber)."
    assert "magnifying glass" in llm.kwargs["input"][0]["text"]
    assert (
        handle_role_command("icon reviewer reset")
        == "Cleared the custom icon for 'reviewer'."
    )
    assert public_icon("reviewer")["source"] == "fallback"
    install(Ctx(LLM(boom=True)))
    failed = handle_role_command("icon reviewer")
    assert "default hexagon" in failed


def test_builtin_generation_failure_names_the_builtin(db):
    write_role_file("owner", "Own it.")
    install(Ctx(LLM(boom=True)))
    text = handle_role_command("icon owner lantern")
    assert "built-in icon" in text


def test_tool_and_cli_icon_surfaces(capsys, db):
    raw = handle_session_role(
        {
            "action": "write",
            "name": "reviewer",
            "content": "Look closely.",
            "icon": HEX,
            "auto_icon": False,
        },
        session_id="caller",
    )
    payload = json.loads(raw)
    assert payload["ok"] is True
    assert payload["icon"]["color"] == "sapphire"
    bad = json.loads(
        handle_session_role(
            {
                "action": "write",
                "name": "other",
                "content": "Text.",
                "icon": {"paths": ["bad e"]},
            },
            session_id="caller",
        )
    )
    assert bad["ok"] is False
    assert not (roles_dir() / "other.md").exists()
    assert run_cli(_cli(["icon", "reviewer", "--reset", "--json"])) == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True
    assert (
        run_cli(_cli(["icon", "reviewer", "--path", "M1 1h2", "--color", "amber"])) == 0
    )
    assert "amber" in capsys.readouterr().out
    assert generate_icon(None, "reviewer", "body") is None
    assert save_icon("reviewer", HEX)["paths"] == HEX["paths"]
