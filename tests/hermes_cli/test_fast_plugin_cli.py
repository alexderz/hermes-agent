"""Tests for manifest-backed fast plugin CLI dispatch and lean intercom startup."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path
from unittest import mock

import pytest

from hermes_cli import _fast_plugin_cli

REPO_ROOT = Path(__file__).resolve().parents[2]


def _write_config(home: Path, text: str) -> None:
    home.mkdir(parents=True, exist_ok=True)
    (home / "config.yaml").write_text(text, encoding="utf-8")


def _enabled_config(extra: str = "") -> str:
    return "plugins:\n  enabled:\n    - intercom\n" + extra


def _run_cli_subprocess(
    home: Path,
    argv: list[str],
    *,
    env_extra: dict[str, str] | None = None,
    probe_imports: list[str] | None = None,
) -> subprocess.CompletedProcess:
    env = {**os.environ, "HERMES_HOME": str(home)}
    for key in (
        "HERMES_DISABLE_FAST_PLUGIN_CLI",
        "HERMES_SAFE_MODE",
        "HERMES_IGNORE_USER_CONFIG",
        "HERMES_DEV",
        "PYTEST_CURRENT_TEST",
    ):
        env.pop(key, None)
    if env_extra:
        env.update(env_extra)
    if probe_imports is not None:
        code = (
            "import json, sys\n"
            f"sys.path.insert(0, {str(REPO_ROOT)!r})\n"
            f"sys.argv = ['hermes', *{argv!r}]\n"
            "rc = 0\n"
            "try:\n"
            "    from hermes_cli.main import main\n"
            "    rc = main() or 0\n"
            "except SystemExit as exc:\n"
            "    rc = exc.code if isinstance(exc.code, int) else (0 if exc.code is None else 1)\n"
            f"loaded = sorted(m for m in {probe_imports!r} if m in sys.modules)\n"
            "print('__IMPORTS__=' + json.dumps(loaded), file=sys.stderr)\n"
            "raise SystemExit(rc)\n"
        )
    else:
        code = (
            "import sys\n"
            f"sys.path.insert(0, {str(REPO_ROOT)!r})\n"
            f"sys.argv = ['hermes', *{argv!r}]\n"
            "from hermes_cli.main import main\n"
            "raise SystemExit(main())\n"
        )
    return subprocess.run(
        [sys.executable, "-I", "-c", code],
        capture_output=True,
        text=True,
        timeout=30,
        env=env,
        check=False,
    )


def _create_session(store, session_id: str, *, source: str = "cli", parent_session_id: str | None = None,
                    model_config: dict | None = None, title: str | None = None, end_reason: str | None = None) -> None:
    from persistence.conversation.sessions import NewSession

    store.sessions.create(
        NewSession(
            session_id=session_id,
            source=source,
            parent_session_id=parent_session_id,
            model_config=model_config,
        )
    )
    if title:
        store.sessions.set_title(session_id, title)
    if end_reason:
        store.sessions.end(session_id, end_reason)


class TestFastPluginCliGuards:
    def test_disabled_env_escape_hatch_falls_back(self, tmp_path, monkeypatch):
        _write_config(tmp_path, _enabled_config())
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        monkeypatch.setenv("HERMES_DISABLE_FAST_PLUGIN_CLI", "1")
        assert _fast_plugin_cli.try_fast_plugin_cli(["intercom", "--help"]) is None

    def test_safe_mode_and_ignore_user_config_fall_back(self, tmp_path, monkeypatch):
        _write_config(tmp_path, _enabled_config())
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        for flag in ("--safe-mode", "--ignore-user-config", "--unknown-global"):
            assert _fast_plugin_cli.try_fast_plugin_cli([flag, "intercom", "list"]) is None
        monkeypatch.setenv("HERMES_SAFE_MODE", "1")
        assert _fast_plugin_cli.try_fast_plugin_cli(["intercom", "list"]) is None
        monkeypatch.delenv("HERMES_SAFE_MODE")
        monkeypatch.setenv("HERMES_IGNORE_USER_CONFIG", "1")
        assert _fast_plugin_cli.try_fast_plugin_cli(["intercom", "list"]) is None

    def test_plugin_disabled_in_config_never_bypasses(self, tmp_path, monkeypatch):
        _write_config(
            tmp_path,
            "plugins:\n  enabled:\n    - intercom\n  disabled:\n    - intercom\n",
        )
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        assert _fast_plugin_cli.try_fast_plugin_cli(["intercom", "--help"]) is None

    def test_plugin_not_enabled_in_config_falls_back(self, tmp_path, monkeypatch):
        _write_config(tmp_path, "plugins:\n  enabled: []\n")
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        assert _fast_plugin_cli.try_fast_plugin_cli(["intercom", "--help"]) is None

    def test_missing_config_fails_closed(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        assert _fast_plugin_cli.try_fast_plugin_cli(["intercom", "--help"]) is None

    def test_container_routing_wins_before_host_dispatch(self, tmp_path, monkeypatch):
        _write_config(tmp_path, _enabled_config())
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        with (
            mock.patch("hermes_cli._startup_fast.container_mode_may_be_active", return_value=True),
            mock.patch("hermes_cli.main_container.container_exec_info", return_value={"backend": "docker"}),
        ):
            assert _fast_plugin_cli.try_fast_plugin_cli(["intercom", "--help"]) is None

    def test_user_shadow_plugin_falls_back(self, tmp_path, monkeypatch):
        _write_config(tmp_path, _enabled_config())
        shadow = tmp_path / "plugins" / "intercom"
        shadow.mkdir(parents=True)
        (shadow / "plugin.yaml").write_text("name: intercom\nfast_cli: cli:main\n", encoding="utf-8")
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        assert _fast_plugin_cli.try_fast_plugin_cli(["intercom", "--help"]) is None

    def test_non_plugin_and_traversal_names_ignored(self, tmp_path, monkeypatch):
        _write_config(tmp_path, _enabled_config())
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        for bad in ("", "-h", "--help", "../intercom", "intercom/sub", "no_such_plugin"):
            assert _fast_plugin_cli.try_fast_plugin_cli([bad]) is None

    def test_manifest_scalar_parser_handles_fast_cli(self, tmp_path):
        manifest = tmp_path / "plugin.yaml"
        manifest.write_text(
            "name: sample\nkind: standalone\nfast_cli: cli:main  # entrypoint\n",
            encoding="utf-8",
        )
        (tmp_path / "cli.py").write_text("def main(argv): return 0\n", encoding="utf-8")
        parsed = _fast_plugin_cli._read_fast_manifest(tmp_path, "sample")
        assert parsed == {"name": "sample", "kind": "standalone", "module": "cli", "attr": "main"}

    def test_manifest_scalar_parser_rejects_traversal_and_missing_file(self, tmp_path):
        manifest = tmp_path / "plugin.yaml"
        manifest.write_text("name: sample\nkind: standalone\nfast_cli: ../evil:main\n", encoding="utf-8")
        assert _fast_plugin_cli._read_fast_manifest(tmp_path, "sample") is None
        manifest.write_text("name: sample\nkind: standalone\nfast_cli: missing:main\n", encoding="utf-8")
        assert _fast_plugin_cli._read_fast_manifest(tmp_path, "sample") is None

    @pytest.mark.skipif(os.name == "nt" or os.geteuid() == 0, reason="requires non-root POSIX permissions")
    def test_unreadable_managed_dir_fails_closed(self, tmp_path, monkeypatch):
        home = tmp_path / "home"
        _write_config(home, _enabled_config())
        managed = tmp_path / "managed"
        managed.mkdir()
        (managed / "config.yaml").write_text("plugins:\n  disabled:\n    - intercom\n", encoding="utf-8")
        monkeypatch.setenv("HERMES_HOME", str(home))
        monkeypatch.setenv("HERMES_MANAGED_DIR", str(managed))
        os.chmod(managed, 0o000)
        try:
            assert _fast_plugin_cli._managed_config_state() == "unreadable"
            assert _fast_plugin_cli._plugin_policy_allows("intercom", "intercom", home) is False
            assert _fast_plugin_cli.try_fast_plugin_cli(["intercom", "--help"]) is None
        finally:
            os.chmod(managed, 0o755)

    def test_library_import_does_not_execute_plugin_or_exit(self, tmp_path):
        _write_config(tmp_path, _enabled_config())
        env = {**os.environ, "HERMES_HOME": str(tmp_path)}
        env.pop("PYTEST_CURRENT_TEST", None)
        env.pop("HERMES_DISABLE_FAST_PLUGIN_CLI", None)
        for argv in (["pytest", "intercom", "tests/foo.py"], ["some_tool", "intercom", "list"]):
            code = (
                "import sys\n"
                f"sys.path.insert(0, {str(REPO_ROOT)!r})\n"
                f"sys.argv = {argv!r}\n"
                "import hermes_cli.main\n"
                "print('IMPORT_OK')\n"
            )
            proc = subprocess.run(
                [sys.executable, "-I", "-c", code],
                capture_output=True,
                text=True,
                timeout=30,
                env=env,
                check=False,
            )
            assert proc.returncode == 0, f"{argv}: {proc.stderr}"
            assert "IMPORT_OK" in proc.stdout

        # Shim-style invocation (`-c` with _hermes_pin_default_home=True) DOES take the fast path.
        shim_code = (
            "import sys\n"
            f"sys.path.insert(0, {str(REPO_ROOT)!r})\n"
            "sys._hermes_pin_default_home = True\n"
            "sys.argv = ['-c', 'intercom', '--help']\n"
            "from hermes_cli.main import main\n"
            "raise SystemExit(main())\n"
        )
        shim = subprocess.run(
            [sys.executable, "-I", "-c", shim_code],
            capture_output=True,
            text=True,
            timeout=30,
            env=env,
            check=False,
        )
        assert shim.returncode == 0, shim.stderr
        assert "wake-due" in shim.stdout

    def test_fast_config_reader_binding_restored_after_call(self, tmp_path, monkeypatch):
        from plugins.intercom import profiles

        _write_config(tmp_path, _enabled_config())
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        sentinel = object()
        profiles._fast_config_reader = sentinel
        try:
            rc = _fast_plugin_cli.try_fast_plugin_cli(["intercom", "--help"])
            assert rc == 0
            assert profiles._fast_config_reader is sentinel
        finally:
            profiles._fast_config_reader = None


class TestFastIntercomSubprocess:
    _HELP_HEAVY_MODULES = [
        "openai",
        "anthropic",
        "mcp",
        "pydantic",
        "run_agent",
        "persistence_assembly",
        "persistence.sqlite._backend",
        "agent.prompt_builder",
        "agent.model_metadata",
        "hermes_cli.config",
        "hermes_cli.plugins",
    ]
    _LIST_HEAVY_MODULES = [m for m in _HELP_HEAVY_MODULES if m != "persistence_assembly"]
    _SEND_HEAVY_MODULES = [m for m in _LIST_HEAVY_MODULES if m != "hermes_cli.config"]

    def test_help_fast_path_and_import_isolation(self, tmp_path):
        _write_config(tmp_path, _enabled_config())
        proc = _run_cli_subprocess(
            tmp_path,
            ["intercom", "--help"],
            probe_imports=self._HELP_HEAVY_MODULES,
        )
        assert proc.returncode == 0, proc.stderr
        assert "wake-due" in proc.stdout
        import_line = next(line for line in proc.stderr.splitlines() if line.startswith("__IMPORTS__="))
        loaded = json.loads(import_line.removeprefix("__IMPORTS__="))
        assert loaded == [], f"heavy modules imported on fast path: {loaded}"

    def test_send_exit_codes_and_import_isolation(self, tmp_path):
        _write_config(tmp_path, _enabled_config())
        usage = _run_cli_subprocess(tmp_path, ["intercom", "send", "--to", "nobody"])
        assert usage.returncode == 2
        unknown = _run_cli_subprocess(
            tmp_path,
            ["intercom", "send", "--to", "nonexistent-target-xyz", "--from", "bench", "--message", "hi"],
            probe_imports=self._SEND_HEAVY_MODULES,
        )
        assert unknown.returncode == 3, unknown.stderr
        assert "No session matches" in unknown.stderr
        import_line = next(line for line in unknown.stderr.splitlines() if line.startswith("__IMPORTS__="))
        loaded = json.loads(import_line.removeprefix("__IMPORTS__="))
        assert loaded == [], f"heavy modules imported on send unknown: {loaded}"
        status = _run_cli_subprocess(tmp_path, ["intercom", "status", "deadbeef"])
        assert status.returncode == 1

    def test_send_injection_off_exits_4_on_fast_path(self, tmp_path):
        from persistence_assembly import open_persistence, profile_scope

        _write_config(
            tmp_path,
            _enabled_config("  entries:\n    intercom:\n      allow_gateway_injection: false\n"),
        )
        with open_persistence(profile_scope(tmp_path)) as store:
            store.ready()
            _create_session(store, "local-target-1", source="cli", title="Target One")

        proc = _run_cli_subprocess(
            tmp_path,
            ["intercom", "send", "--to", "Target One", "--from", "bench", "--message", "hi"],
            probe_imports=self._SEND_HEAVY_MODULES,
        )
        assert proc.returncode == 4, proc.stderr
        assert "allow_gateway_injection" in proc.stderr
        import_line = next(line for line in proc.stderr.splitlines() if line.startswith("__IMPORTS__="))
        loaded = json.loads(import_line.removeprefix("__IMPORTS__="))
        assert loaded == [], f"heavy modules imported on send injection-off: {loaded}"

    def test_list_no_owner_exits_5_and_stays_isolated(self, tmp_path):
        _write_config(tmp_path, _enabled_config())
        proc = _run_cli_subprocess(
            tmp_path,
            ["intercom", "list", "--limit", "1"],
            probe_imports=self._LIST_HEAVY_MODULES,
        )
        assert proc.returncode == 5, proc.stderr
        assert "not running" in proc.stderr
        import_line = next(line for line in proc.stderr.splitlines() if line.startswith("__IMPORTS__="))
        loaded = json.loads(import_line.removeprefix("__IMPORTS__="))
        assert loaded == [], f"heavy modules imported on list: {loaded}"

    def test_profile_flags_resolve_named_profile(self, tmp_path):
        _write_config(tmp_path, "plugins:\n  enabled: []\n")
        prof = tmp_path / "profiles" / "worker"
        _write_config(prof, _enabled_config())
        for flag in ("-p", "--profile"):
            proc = _run_cli_subprocess(tmp_path, [flag, "worker", "intercom", "--help"])
            assert proc.returncode == 0, f"{flag}: {proc.stderr}"
            assert "wake-due" in proc.stdout
        root_proc = _run_cli_subprocess(tmp_path, ["intercom", "--help"])
        assert root_proc.returncode != 0

    def test_fast_path_disabled_flag_matches_help_output(self, tmp_path):
        _write_config(tmp_path, _enabled_config())
        fast = _run_cli_subprocess(tmp_path, ["intercom", "--help"])
        slow = _run_cli_subprocess(
            tmp_path,
            ["intercom", "--help"],
            env_extra={"HERMES_DISABLE_FAST_PLUGIN_CLI": "1"},
        )
        assert fast.returncode == slow.returncode == 0
        assert fast.stdout == slow.stdout

    def test_hermes_profile_env_does_not_override_home_like_full_dispatch(self, tmp_path):
        _write_config(tmp_path, "plugins:\n  enabled: []\n")
        prof = tmp_path / "profiles" / "worker"
        _write_config(prof, _enabled_config())
        fast = _run_cli_subprocess(
            tmp_path,
            ["intercom", "--help"],
            env_extra={"HERMES_PROFILE": "worker"},
        )
        slow = _run_cli_subprocess(
            tmp_path,
            ["intercom", "--help"],
            env_extra={"HERMES_PROFILE": "worker", "HERMES_DISABLE_FAST_PLUGIN_CLI": "1"},
        )
        assert fast.returncode == slow.returncode
        assert fast.returncode != 0


class TestFastSqliteSessionReaderParity:
    def test_matches_canonical_reader_on_chains_forks_reset_subagent_and_bot_chat(self, tmp_path, monkeypatch):
        from persistence_assembly import open_persistence, profile_scope

        _write_config(tmp_path, _enabled_config())
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))

        with open_persistence(profile_scope(tmp_path)) as store:
            store.ready()
            # Compression chain: s-root -> s-mid -> s-tip
            _create_session(store, "s-root", source="cli", title="Chain Title", end_reason="compression")
            _create_session(store, "s-mid", source="cli", parent_session_id="s-root", end_reason="compression")
            _create_session(store, "s-tip", source="cli", parent_session_id="s-mid")
            # Branch fork of compression-ended parent must NOT become tip
            _create_session(
                store,
                "s-branch",
                source="cli",
                parent_session_id="s-mid",
                model_config={"_branched_from": "s-mid"},
            )
            # Markerless created_source='subagent' child under compressed parent must NOT hijack tip
            _create_session(store, "s-sub", source="cli", parent_session_id="s-mid")
            # Compressed /new reset chat: r0 -> r1 (_reset_from=r0) -> r2 (compression continuation of r1)
            _create_session(store, "r0", source="cli", end_reason="compression")
            _create_session(
                store,
                "r1",
                source="cli",
                parent_session_id="r0",
                model_config={"_reset_from": "r0"},
                end_reason="compression",
            )
            _create_session(store, "r2", source="cli", parent_session_id="r1")
            # Retired Bot Chat
            _create_session(store, "bot-retired", source="gui", title="Bot Chat", end_reason="user_archive")
            store.sessions.set_archived("bot-retired", True)

        with sqlite3.connect(tmp_path / "state.db") as conn:
            conn.execute("UPDATE sessions SET created_source = 'subagent', last_activity_at = 9999999999 WHERE id = 's-sub'")
            conn.execute("UPDATE sessions SET last_activity_at = 1000 WHERE id = 's-tip'")
            conn.commit()

        probe = (
            "import json, os, sys\n"
            f"sys.path.insert(0, {str(REPO_ROOT)!r})\n"
            f"os.environ['HERMES_HOME'] = {str(tmp_path)!r}\n"
            "from plugins.intercom.state import SessionReader\n"
            "r = SessionReader()\n"
            "assert 'persistence.sqlite._backend' not in sys.modules\n"
            "out = {\n"
            "  'tip': r.get_compression_tip('s-root'),\n"
            "  'lineage': list(r.get_compression_lineage('s-mid')),\n"
            "  'branch_lineage': list(r.get_compression_lineage('s-branch')),\n"
            "  'reset_lineage_r1': list(r.get_compression_lineage('r1')),\n"
            "  'reset_lineage_r2': list(r.get_compression_lineage('r2')),\n"
            "  'by_title': (r.get_session_by_title('Chain Title') or {}).get('id'),\n"
            "  'bot_retired': r.get_session_by_title('Bot Chat'),\n"
            "  'resolve_exact': r.resolve_session_id('s-tip'),\n"
            "  'resolve_ambig': r.resolve_session_id('s-'),\n"
            "  'titled_ids': sorted(x['id'] for x in r.titled_rows()),\n"
            "  'prefix_ids': sorted(x['id'] for x in r.prefix_rows('s-')),\n"
            "}\n"
            "r.close()\n"
            "print(json.dumps(out))\n"
        )
        proc = subprocess.run([sys.executable, "-I", "-c", probe], capture_output=True, text=True, check=False)
        assert proc.returncode == 0, proc.stderr
        fast = json.loads(proc.stdout)

        with open_persistence(profile_scope(tmp_path)) as store:
            store.ready()
            assert fast["tip"] == store.lineage.tip("s-root") == "s-tip"
            assert fast["lineage"] == list(store.lineage.lineage("s-mid"))
            assert fast["branch_lineage"] == list(store.lineage.lineage("s-branch"))
            assert fast["reset_lineage_r1"] == list(store.lineage.lineage("r1")) == ["r1", "r2"]
            assert fast["reset_lineage_r2"] == list(store.lineage.lineage("r2")) == ["r1", "r2"]
            assert fast["by_title"] == store.sessions.get_by_title("Chain Title").session_id
            assert fast["bot_retired"] is None
            assert store.sessions.get_by_title("Bot Chat") is None
            assert fast["resolve_exact"] == store.sessions.resolve_id("s-tip")
            assert fast["resolve_ambig"] == store.sessions.resolve_id("s-")
            assert fast["titled_ids"] == ["s-root"]
            assert fast["prefix_ids"] == ["s-branch", "s-mid", "s-root", "s-sub", "s-tip"]

    def test_non_sqlite_persistence_provider_returns_none(self, tmp_path):
        from persistence_assembly import open_fast_session_reader

        assert open_fast_session_reader(tmp_path, config={"persistence": {"provider": "postgres"}}) is None
        assert open_fast_session_reader(tmp_path, config={"persistence": {"provider": "custom"}}) is None
        # Legacy storage.provider key is ignored — persistence.provider governs.
        reader = open_fast_session_reader(tmp_path, config={"storage": {"provider": "postgres"}})
        assert reader is not None
        reader.close()

    def test_older_schema_without_index_falls_back_to_none(self, tmp_path):
        from persistence_assembly import open_fast_session_reader

        db = tmp_path / "state.db"
        with sqlite3.connect(db) as conn:
            conn.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY, title TEXT)")
            conn.commit()
        assert open_fast_session_reader(tmp_path, config={}) is None
