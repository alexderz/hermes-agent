"""Sidebar plugin: Variant C geometry, import allowlist, and desktop materialization."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

PLUGIN_JS = Path(__file__).resolve().parents[1] / "desktop" / "plugin.js"
NODE_TEST = Path(__file__).resolve().parent / "desktop_plugin.test.mjs"
IMPORT_RE = re.compile(r"""(from\s*|import\s*\(\s*|import\s+)(['"])([^'"]+)\2""")
ALLOWED = {"@hermes/plugin-sdk", "react", "react/jsx-runtime", "react/jsx-dev-runtime"}


def test_plugin_js_imports_and_locked_geometry():
    text = PLUGIN_JS.read_text(encoding="utf-8-sig")
    specs = {match.group(3) for match in IMPORT_RE.finditer(text)}
    assert specs <= ALLOWED
    assert "@hermes/plugin-sdk" in specs
    assert "react/jsx-runtime" in specs
    assert "dangerouslySetInnerHTML" not in text
    assert "querySelector" not in text
    assert "eval(" not in text
    assert "session-roles.badge" in text
    assert "SESSION_ROW_AREAS.lead" in text
    assert "SESSION_ROW_AREAS.leading" in text
    assert "SESSION_ROW_AREAS.trailing" not in text
    assert "M2.2 12.5h11.6l1-7.2-3.3 2.5L8 3.2 4.5 7.8 1.2 5.3l1 7.2z" in text
    assert "M8 1.8L9.9 6.1L14.2 8L9.9 9.9L8 14.2L6.1 9.9L1.8 8L6.1 6.1z" in text
    assert "M6.8 1.8h2.4l.4 1.6 1.3.7 1.5-.6 1.2 2.1-1.2 1.1v2.6l1.2 1.1-1.2 2.1-1.5-.6-1.3.7-.4 1.6H6.8l-.4-1.6-1.3-.7-1.5.6-1.2-2.1 1.2-1.1V6.7L2.4 5.6l1.2-2.1 1.5.6 1.3-.7z M10 8a2 2 0 1 0-4 0 2 2 0 1 0 4 0z" in text
    assert "M3.6 5H12.4Q14.6 5 14.6 7.2V12.2Q14.6 14.4 12.4 14.4H3.6Q1.4 14.4 1.4 12.2V7.2Q1.4 5 3.6 5z M6.65 9.7a1.45 1.45 0 1 0-2.9 0 1.45 1.45 0 1 0 2.9 0z M12.25 9.7a1.45 1.45 0 1 0-2.9 0 1.45 1.45 0 1 0 2.9 0z" in text
    assert "M8 5V2.6" in text
    assert "cx: 8, cy: 1.9, r: 1" in text
    assert "M8 2l5.2 3v6L8 14l-5.2-3V5L8 2z" in text
    for token in (
        "#2dd4bf",
        "#c084fc",
        "#38bdf8",
        "#34d399",
        "#f59e0b",
        "#fb7185",
    ):
        assert token in text
    syntax = subprocess.run(
        ["node", "--check", str(PLUGIN_JS)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert syntax.returncode == 0, syntax.stderr
    behavior = subprocess.run(
        ["node", str(NODE_TEST)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert behavior.returncode == 0, behavior.stdout + behavior.stderr


def test_enabled_plugin_materializes_into_the_desktop_folder(tmp_path, monkeypatch):
    monkeypatch.delenv("HERMES_BUNDLED_PLUGINS", raising=False)
    home = tmp_path / "home"
    home.mkdir()
    (home / "config.yaml").write_text(
        "plugins:\n  enabled:\n    - session-roles\n",
        encoding="utf-8",
    )
    app_root = tmp_path / "desktop-plugins"
    app_root.mkdir()
    from hermes_cli.desktop_plugin_halves import (
        read_package_marker,
        reconcile_desktop_halves,
    )

    reconcile_desktop_halves(home, app_root)
    published = app_root / "session-roles" / "plugin.js"
    assert published.is_file()
    assert "session-roles.badge" in published.read_text(encoding="utf-8-sig")
    marker = read_package_marker(app_root / "session-roles")
    assert marker["defaultEnabled"] is True
