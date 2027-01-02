"""Real local Webapp/desktop command route and bare-project reservation targeting.

Plugin-dependent proofs require an explicit paired core+agy root in
HERMES_GRANT_UNION_ROOT (unset skips cleanly; configured invalid pair errors).
Host-only CLI dispatch proof runs unconditionally.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shutil
import signal
import sys
import threading
import types
from datetime import UTC, datetime, timedelta
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from websockets.asyncio.client import connect as ws_connect

from tests.gateway.fixtures.local_recovery_probe import Model, child_env, daemon, rpc, websocket
from tests.gateway.test_normal_runtime_boot import control

_MODEL = "gemini-4-neon"


def _paired_root() -> Path:
    raw = os.environ.get("HERMES_GRANT_UNION_ROOT")
    if not raw:
        pytest.skip("paired proof requires HERMES_GRANT_UNION_ROOT pointing at core+agy root")
    root = Path(raw).resolve()
    if not (root / "core").is_dir() or not (root / "agy").is_dir():
        raise RuntimeError(f"invalid HERMES_GRANT_UNION_ROOT: {root}")
    return root


def _root(d: Path) -> str:
    return hashlib.sha256(os.path.realpath(str(d)).encode("utf-8")).hexdigest()


def _meter_state(primary: Path, reserve: Path) -> dict:
    observed = (datetime.now(UTC) - timedelta(seconds=30)).isoformat()

    def acct(d: Path, priority: int) -> dict:
        pool = {"health": "ok", "eligible": True, "weekly_left": 80.0, "short_left": 70.0,
                "weekly_reset_at": None, "short_reset_at": None, "pace": 10.0}
        return {"label": "x", "priority": priority, "root_id": _root(d), "status": "ok",
                "observed_at": observed, "models": [_MODEL],
                "pools": {"agy-gemini": pool, "agy-3p": pool}}

    return {"agy_accounts": {"schema": 1, "stale_after_s": 7200, "accounts": {
        "primary": acct(primary, 0), "reserve": acct(reserve, 1)}}}


def _no_raw_handles(text: str, *values: str) -> None:
    assert isinstance(text, str)
    for value in values:
        if value:
            assert value not in text, "raw target/session/user value echoed in output"
    assert "designated_by=" not in text
    assert "session_id" not in text and "project_id" not in text and "uid:" not in text


class Ingress:
    def __init__(self, tmp_path: Path):
        pair = _paired_root()
        self.root = pair / "core"
        self.ingress = pair / "agy"
        self.home = tmp_path / "state"
        self.user = tmp_path / "user"
        self.work = tmp_path / "work"
        for d in (self.home, self.user, self.work):
            d.mkdir(parents=True, exist_ok=True)
        self.primary = self.home / "gemini-primary"
        self.reserve = self.home / "gemini-reserve"
        for d in (self.primary, self.reserve):
            d.mkdir(parents=True, exist_ok=True)
        plugin = self.home / "plugins" / "hermes-agy"
        plugin.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(
            self.ingress, plugin,
            ignore=shutil.ignore_patterns(".git", "__pycache__", ".pytest_cache", ".ruff_cache", "tests"),
        )
        bundled = tmp_path / "empty-bundled"
        bundled.mkdir()
        self.bin = tmp_path / "bin"
        self.bin.mkdir()
        self.spawn_log = tmp_path / "agy-spawn.log"
        agy = self.bin / "agy"
        agy.write_text(f"#!/bin/sh\necho \"$@\" >> {self.spawn_log}\nexit 1\n", encoding="utf-8")
        agy.chmod(0o755)
        accounts = {
            "primary": {"label": "Primary", "priority": 0, "gemini_dir": str(self.primary)},
            "reserve": {"label": "Reserve", "priority": 1,
                        "gemini_dir": str(self.reserve), "reserve": True},
        }
        cfg = {
            "gateway": {"multiplex_profiles": False},
            "model": {"provider": "custom", "default": _MODEL, "base_url": "PLACEHOLDER"},
            "auxiliary": {"title_generation": {"enabled": False}},
            "platform_toolsets": {"cli": []},
            "plugins": {
                "enabled": ["hermes-agy"],
                "entries": {"hermes-agy": {
                    "granted_capabilities": ["delegated_runtime"],
                    "config": {"accounts": accounts},
                }},
            },
        }
        self.peer = ThreadingHTTPServer(("127.0.0.1", 0), Model)
        self.peer.requests = []
        self.peer.blocked, self.peer.release = threading.Event(), threading.Event()
        self.thread = threading.Thread(target=self.peer.serve_forever, daemon=True)
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.peer.server_port}/v1"
        cfg["model"]["base_url"] = self.url
        (self.home / "config.yaml").write_text(json.dumps(cfg), encoding="utf-8")
        state_path = self.home / "plugin-data" / "model-routing" / "state.json"
        state_path.parent.mkdir(parents=True, exist_ok=True)
        state_path.write_text(json.dumps(_meter_state(self.primary, self.reserve)), encoding="utf-8")
        self.env = child_env()
        self.env.update(
            HOME=str(self.user), USERPROFILE=str(self.user), HERMES_HOME=str(self.home),
            PYTHONPATH=str(self.root), OPENAI_API_KEY="loopback-only", OPENAI_BASE_URL=self.url,
            PYTHONUNBUFFERED="1", PYTHONDONTWRITEBYTECODE="1",
            HERMES_BUNDLED_PLUGINS=str(bundled), HERMES_ENABLE_PROJECT_PLUGINS="0",
            HERMES_DASHBOARD_SESSION_TOKEN="ingress-ordinary-token",
            PATH=f"{self.bin}:{os.environ.get('PATH', '')}",
        )

    def create_project(self, name: str, slug: str) -> str:
        from hermes_cli import projects_db as pdb
        folder = self.work / f"proj-{slug}"
        folder.mkdir(parents=True, exist_ok=True)
        with pdb.connect_closing(pdb.projects_db_path(self.home), profile="default") as conn:
            return pdb.create_project(conn, name=name, slug=slug, agents=["default"],
                                      folders=[str(folder)], profile="default")

    def close(self) -> None:
        self.peer.release.set()
        self.peer.shutdown()
        self.peer.server_close()
        self.thread.join(timeout=5)


async def _call(ws, method, **params):
    return await rpc(ws, method, **params)


async def _ticket_ws(home, desc, purpose):
    grant = control(home, "session-ticket", {
        "profile_id": str(home), "instance_id": desc["instance_id"], "purpose": purpose,
    })
    url = desc["api_origin"].replace("http:", "ws:") + "/api/ws"
    return await ws_connect(url, subprotocols=["hermes-gateway-v1",
                                               "hermes-gateway-ticket." + grant["ticket"]],
                            proxy=None, max_queue=None)


_MODEL_CLIENT = r"""
import asyncio, json, sys
from hermes_cli.gateway_client import connect_gateway, GatewayRPCError

async def main():
    out = {}
    async with connect_gateway() as client:
        for name, cmd in (("project_owner_set", "project-owner set"),
                          ("project_owner_show", "project-owner show"),
                          ("reserve_apply", "agy-reserve apply reserve 30 project"),
                          ("reserve_status", "agy-reserve status project")):
            try:
                out[name] = await client.rpc("slash.exec", session_id=sys.argv[1], command=cmd)
            except GatewayRPCError as exc:
                out[name] = {"error": str(exc)}
    print(json.dumps(out, default=str))

asyncio.run(main())
"""


@pytest.fixture
def world(tmp_path):
    w = Ingress(tmp_path)
    try:
        yield w, tmp_path
    finally:
        w.close()


def test_real_webapp_desktop_bare_project_flow_and_controls(world):
    w, _tmp_path = world
    p1 = w.create_project("Alpha", "alpha")
    p2 = w.create_project("Bravo", "bravo")

    async def flow():
        async with websocket(w.home, desc) as ws:
            async def create(request_id, project_id=None):
                params = dict(request_id=request_id, source="gui", cwd=str(w.work),
                              model=_MODEL, toolsets=[])
                if project_id is not None:
                    params["project_id"] = project_id
                reply = await _call(ws, "session.create", **params)
                assert "result" in reply
                return reply["result"]["session_id"]

            sid_owner = await create("ingress-owner", p1)
            sid_other = await create("ingress-other", p1)
            sid_unrelated = await create("ingress-unrelated", p2)
            sid_auto = await create("ingress-auto")

            catalog = (await _call(ws, "commands.catalog", session_id=sid_owner))["result"]
            pairs = {pair[0] for cat in catalog.get("categories", [])
                     for pair in cat.get("pairs", [])}
            assert "Plugin commands" in {cat["name"] for cat in catalog.get("categories", [])}
            assert "/agy-reserve" in pairs and "/project-owner" in pairs
            assert "/project-owner" in catalog.get("commands", {})
            complete_project = {
                item.get("display") or item.get("text")
                for item in (await _call(ws, "complete.slash", text="/project",
                                        session_id=sid_owner))["result"].get("items", [])
            }
            complete_agy = {
                item.get("display") or item.get("text")
                for item in (await _call(ws, "complete.slash", text="/agy",
                                        session_id=sid_owner))["result"].get("items", [])
            }
            assert "/project-owner" in complete_project
            assert "/agy-reserve" in complete_agy

            async def slash(sid, cmd):
                reply = await _call(ws, "slash.exec", session_id=sid, command=cmd)
                assert "result" in reply, reply.get("error", {}).get("message")
                text = reply["result"].get("output", "")
                _no_raw_handles(text, p1, p2, sid_owner, sid_other, sid_unrelated, sid_auto)
                return text

            show0 = await slash(sid_owner, "project-owner show")
            assert "No project-owner session is designated for Alpha" in show0
            help_out = await slash(sid_owner, "agy-reserve help")
            assert "project [id]" in help_out and "Bare `project`" in help_out
            assert "remain unavailable" not in help_out

            # Non-operator real ticket cannot run either command and writes nothing.
            nonop = await _ticket_ws(w.home, desc, "worker-adoption")
            try:
                for cmd in ("project-owner set", "agy-reserve apply reserve 30 project"):
                    rep = await _call(nonop, "slash.exec", session_id=sid_owner, command=cmd)
                    assert rep["error"]["message"] == "permission_denied"
            finally:
                await nonop.close()

            # Model-launched local client (real connect_gateway inherits HERMES_TURN_LINEAGE
            # into the host ticket) is refused for both commands, including bare project.
            import subprocess as _sp
            proc = await asyncio.to_thread(
                _sp.run, [sys.executable, "-c", _MODEL_CLIENT, sid_owner],
                cwd=w.root, env=dict(w.env, HERMES_TURN_LINEAGE="1"),
                capture_output=True, text=True, timeout=120, check=False,
            )
            assert proc.returncode == 0
            model_out = json.loads(proc.stdout.strip().splitlines()[-1])
            assert "model-initiated" in model_out["project_owner_set"]["output"]
            assert "model-initiated" in model_out["project_owner_show"]["output"]
            assert "verified direct operator" in model_out["reserve_apply"]["output"]
            assert "verified direct operator" in model_out["reserve_status"]["output"]

            assert "No project-owner session is designated" in (
                await slash(sid_owner, "project-owner show"))
            status_neg = await slash(sid_owner, "agy-reserve status project")
            assert "project-scoped reservations are unavailable" in status_neg
            store_path = w.home / "plugin-data" / "hermes-agy" / "reservations.sqlite3"
            assert not store_path.exists()

            # Set the exact project owner, then exercise bare `project` apply/status/release.
            set_out = await slash(sid_owner, "project-owner set")
            assert "designated project-owner session for Alpha" in set_out
            assert "designated project-owner session for Alpha" in (
                await slash(sid_owner, "project-owner show"))
            assert "Another session is the designated project-owner session for Alpha" in (
                await slash(sid_other, "project-owner show"))

            # Non-designated same-project session, auto session, foreign project and
            # ambiguous syntax are all refused before any store access.
            assert "requires a verified direct operator context" in (
                await slash(sid_other, "agy-reserve apply reserve 30 project"))
            assert "requires a verified direct operator context" in (
                await slash(sid_other, f"agy-reserve apply reserve 30 project {p1}"))
            assert "bare `project` requires this session's verified explicit assigned active project" in (
                await slash(sid_auto, "agy-reserve apply reserve 30 project"))
            assert "requires a verified direct operator context" in (
                await slash(sid_owner, f"agy-reserve apply reserve 30 project {p2}"))
            assert "ambiguous or invalid target" in (
                await slash(sid_owner, f"agy-reserve apply reserve 30 session {sid_owner} project"))
            assert not store_path.exists()

            # Invalid user-supplied login is not echoed in the refusal.
            bad_login = await slash(sid_owner, "agy-reserve apply SecretLogin 30 project")
            assert "not configured" in bad_login and "SecretLogin" not in bad_login
            assert not store_path.exists()

            applied = await slash(sid_owner, "agy-reserve apply reserve 30 project")
            assert "Reservation recorded" in applied and "Scope: project" in applied
            status = await slash(sid_owner, "agy-reserve status project")
            assert "Recorded reservations" in status and "Scope: project" in status
            status_this = await slash(sid_owner, "agy-reserve status")
            assert "Recorded reservations" in status_this
            released = await slash(sid_owner, "agy-reserve release project")
            assert "Reservation released" in released and "Scope: project" in released
            assert "No recorded reservation" in (
                await slash(sid_owner, "agy-reserve status project"))

            # Explicit project id syntax remains exact-target and works only for the owner.
            explicit = await slash(sid_owner, f"agy-reserve apply reserve 30 project {p1}")
            assert "Reservation recorded" in explicit
            assert "Recorded reservations" in (
                await slash(sid_owner, f"agy-reserve status project {p1}"))
            assert "Reservation released" in (
                await slash(sid_owner, f"agy-reserve release project {p1}"))

            cleared = await slash(sid_owner, "project-owner clear")
            assert "Cleared the project-owner designation for Alpha" in cleared
            assert "No project-owner session is designated" in (
                await slash(sid_owner, "project-owner show"))
            assert "No project-owner session is designated for Bravo" in (
                await slash(sid_unrelated, "project-owner show"))

    try:
        with daemon(w.root, w.home, w.env, barrier=False) as (proc, desc):
            asyncio.run(flow())
            proc.send_signal(signal.SIGINT)
            proc.wait(timeout=20)
    finally:
        w.close()

    assert w.peer.requests == []
    assert not w.spawn_log.exists() or not w.spawn_log.read_bytes().strip()


@pytest.mark.asyncio
async def test_messaging_and_peer_command_paths_refuse_without_state_change(tmp_path, monkeypatch):
    """Real plugin command handler + real messaging/peer gateway bindings; no operator context => no change."""
    import importlib
    from contextlib import nullcontext
    from gateway.config import GatewayConfig, Platform
    from gateway.platforms.event import MessageEvent
    from gateway.run import GatewayRunner
    from gateway.session import SessionEntry, SessionSource
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override
    from hermes_cli.plugin_command_dispatch import invoke_plugin_command
    from hermes_cli.plugin_sdk.sessions import HostSessions

    w = Ingress(tmp_path)
    token = set_hermes_home_override(w.home)
    for key, value in w.env.items():
        if key.startswith(("HERMES_", "HOME", "USERPROFILE")):
            monkeypatch.setenv(key, value)
    monkeypatch.setenv("HERMES_HOME", str(w.home))
    monkeypatch.setenv("HOME", str(w.user))
    plugin_dir = str(w.home / "plugins" / "hermes-agy")
    monkeypatch.syspath_prepend(plugin_dir)
    reservation_command = importlib.import_module("reservation_command")

    class PluginCtx:
        def __init__(self):
            self.plugin_id = "hermes-agy"
            self.profile_name = "default"
            self.sessions = HostSessions(self, lambda: w.home)
            self.commands = {}

        def register_command(self, name, handler, **kwargs):
            self.commands[name] = handler
            return {"name": name}

    ctx = PluginCtx()
    reservation_command.register_command(ctx)
    handler = ctx.commands["agy-reserve"]
    try:
        async def _run_exec(fn, *args):
            return await asyncio.to_thread(fn, *args)

        runner = SimpleNamespace(
            config=GatewayConfig(), _resident_agent_for=lambda *a, **k: None,
            _session_key_for_source=lambda source: "session-key",
            _session_env_scope=lambda context: nullcontext(),
            _run_in_executor_with_context=_run_exec,
        )
        runner._hm_run_plugin_handler = types.MethodType(GatewayRunner._hm_run_plugin_handler, runner)
        runner._hm_dispatch_plugin_command = types.MethodType(GatewayRunner._hm_dispatch_plugin_command, runner)
        now = datetime.now()
        entry = SessionEntry(session_key="session-key", session_id="session-id",
                             created_at=now, updated_at=now)

        source = SessionSource(platform=Platform.TELEGRAM, user_id=os.environ.get("USER", "owner"),
                               chat_id="c1", chat_type="dm", user_name="owner")
        event = MessageEvent(text="/agy-reserve apply reserve 30 project", source=source)
        out = await runner._hm_run_plugin_handler(
            handler, event, source, entry, args="apply reserve 30 project",
        )
        assert "requires a verified direct operator context" in out

        peer_source = SimpleNamespace(platform="peer", chat_type="dm", user_id="peer:1", is_bot=False)
        out_peer = invoke_plugin_command(handler, "apply reserve 30 project",
                                         session_id="session-id", source=peer_source)
        assert "requires a verified direct operator context" in out_peer

        from gateway.slash_commands import GatewaySlashCommandsMixin
        out_po = await GatewaySlashCommandsMixin._handle_project_owner_command(
            SimpleNamespace(), event, source=source, session_key="session-key",
        )
        assert "available only from a direct local operator session" in out_po

        from hermes_cli import projects_db as pdb
        assert pdb.get_project_owner_session_readonly(w.home, "p_any") is None
        store_path = w.home / "plugin-data" / "hermes-agy" / "reservations.sqlite3"
        assert not store_path.exists()
    finally:
        reservation_command.uninstall()
        reset_hermes_home_override(token)
        w.close()


def _identity(*, project_state="assigned", project_id="p_one", session_id="sid",
              profile_name="default", target_authorized=False, mutation_allowed=False,
              target_reason="", operator_verified=True, requested=False):
    project = {"state": project_state, "project_id": project_id if project_state == "assigned" else None,
               "project_active": project_state == "assigned"}
    return {
        "schema": 1,
        "verified": True,
        "reason": "ok",
        "profile": {"verified": True, "name": profile_name},
        "operator": {"verified": operator_verified, "host_owner": True,
                     "principal": "uid:0", "direct_local": operator_verified,
                     "operator_verified": operator_verified,
                     "provenance": "direct_local"},
        "source": {"platform": "local", "chat_type": "dm", "bot": False,
                   "local": True, "active": True},
        "session": {"session_id": session_id, "member": True, "active": True, "owned": True,
                    "source": "gui", "chat_type": "dm", "lineage_kind": "none",
                    "is_branch": False, "is_delegate": False, "is_reset": False,
                    "parent_session_id": None, "project": project},
        "project_owner": {"supported": True, "verified": target_authorized,
                          "session_id": session_id if target_authorized else None,
                          "designated_by": "uid:0" if target_authorized else None,
                          "designated_at": 1 if target_authorized else None,
                          "missing": "" if target_authorized else "durable_project_owner_session_designation"},
        "target": {"requested": requested, "kind": "project" if requested else None,
                   "session_id": None, "project_id": project_id if requested else None,
                   "authorized": target_authorized, "reason": target_reason or ("ok" if target_authorized else "target_not_requested"),
                   "session": None},
        "mutation_allowed": mutation_allowed,
    }


class _FakeCtx:
    def __init__(self, identity_fn=None):
        self.plugin_id = "hermes-agy"
        self.sessions = SimpleNamespace() if identity_fn is None else SimpleNamespace(command_identity=identity_fn)


def _load_reservation_command(pair: Path):
    import importlib
    agy = str(pair / "agy")
    if agy not in sys.path:
        sys.path.insert(0, agy)
    return importlib.import_module("reservation_command")


def test_bare_project_reassignment_between_resolution_and_fresh_target_has_no_effect(tmp_path):
    pair = _paired_root()
    cmd = _load_reservation_command(pair)
    calls = []
    p_one = _identity(project_state="assigned", project_id="p_one", mutation_allowed=True)
    p_one["mutation_allowed"] = True  # metadata read must never authorize a write
    reassigned = _identity(project_state="assigned", project_id="p_two",
                           target_authorized=False, mutation_allowed=False,
                           target_reason="project_membership_mismatch")

    def identity_fn(*, target_session_id=None, target_project_id=None):
        calls.append((target_session_id, target_project_id))
        if target_project_id is None:
            return p_one
        assert target_project_id == "p_one"
        return reassigned

    out = cmd.handle_command("apply reserve 30 project", session_id="sid",
                             ctx=_FakeCtx(identity_fn), home=tmp_path)
    assert "requires a verified direct operator context" in out
    assert calls == [(None, None), (None, "p_one")]
    assert not (tmp_path / "plugin-data" / "hermes-agy" / "reservations.sqlite3").exists()


@pytest.mark.parametrize("meta", [
    _identity(project_state="auto", project_id=None),
    _identity(project_state="detached", project_id=None),
    _identity(project_state="assigned", project_id="p_one"),
])
def test_bare_project_requires_explicit_assigned_metadata_and_same_session_profile(tmp_path, meta):
    pair = _paired_root()
    cmd = _load_reservation_command(pair)
    calls = []
    if meta["session"]["project"]["state"] == "assigned":
        # Metadata verified, but the fresh target read changes profile or session id.
        fresh_bad_profile = _identity(project_id="p_one", profile_name="other",
                                      target_authorized=True, mutation_allowed=True)
        fresh_bad_session = _identity(project_id="p_one", session_id="other-sid",
                                      target_authorized=True, mutation_allowed=True)
        for fresh in (fresh_bad_profile, fresh_bad_session):
            calls.clear()

            def identity_fn(*, target_session_id=None, target_project_id=None, fresh=fresh):
                calls.append((target_session_id, target_project_id))
                return meta if target_project_id is None else fresh

            out = cmd.handle_command("apply reserve 30 project", session_id="sid",
                                     ctx=_FakeCtx(identity_fn), home=tmp_path)
            assert "requires a verified direct operator context" in out
            assert calls == [(None, None), (None, "p_one")]
            assert not (tmp_path / "plugin-data" / "hermes-agy" / "reservations.sqlite3").exists()
        return
    calls.clear()

    def identity_fn(*, target_session_id=None, target_project_id=None):
        calls.append((target_session_id, target_project_id))
        return meta

    out = cmd.handle_command("apply reserve 30 project", session_id="sid",
                             ctx=_FakeCtx(identity_fn), home=tmp_path)
    assert "bare `project` requires this session's verified explicit assigned active project" in out
    assert calls == [(None, None)]
    assert not (tmp_path / "plugin-data" / "hermes-agy" / "reservations.sqlite3").exists()


def test_bare_project_refuses_old_host_and_foreign_explicit_without_store(tmp_path):
    pair = _paired_root()
    cmd = _load_reservation_command(pair)
    old = cmd.handle_command("apply reserve 30 project", session_id="sid",
                             ctx=_FakeCtx(None), home=tmp_path)
    assert "verified host command identity is unavailable" in old
    assert not (tmp_path / "plugin-data" / "hermes-agy" / "reservations.sqlite3").exists()

    foreign = _identity(project_id="p_foreign", target_authorized=False,
                        target_reason="project_membership_mismatch")

    def identity_fn(*, target_session_id=None, target_project_id=None):
        return foreign

    out = cmd.handle_command("apply reserve 30 project p_foreign", session_id="sid",
                             ctx=_FakeCtx(identity_fn), home=tmp_path)
    assert "requires a verified direct operator context" in out
    assert "p_foreign" not in out
    assert not (tmp_path / "plugin-data" / "hermes-agy" / "reservations.sqlite3").exists()


def test_cli_project_owner_dispatch_forwards_to_gateway_and_refuses_without_one(monkeypatch, capsys):
    """Host-only: actual CLI dispatch forwards through gateway_setting_commands, no local authority."""
    from cli import HermesCLI
    from hermes_cli import gateway_setting_commands
    from hermes_cli.commands import resolve_command

    assert resolve_command("project-owner").gateway_only is False
    assert HermesCLI._slash_handler("project-owner") is not None
    assert "project-owner" in gateway_setting_commands.GATEWAY_SETTINGS

    class _Conn:
        def __init__(self):
            self.calls = []

        def call(self, method, **params):
            self.calls.append((method, params))
            return {"type": "exec",
                    "output": "This session is now the designated project-owner session for Alpha."}

    def make_cli():
        cli = HermesCLI.__new__(HermesCLI)
        cli.config = {}
        cli.console = MagicMock()
        cli.agent = None
        cli.conversation_history = []
        cli.session_id = "local-cli-session"
        cli._pending_resume_sessions = None
        return cli

    # Gateway connection present: process_command forwards to slash.exec via existing helper.
    conn = _Conn()
    monkeypatch.setattr("hermes_cli.gateway_side.connection_for", lambda cli: conn)
    cli = make_cli()
    assert cli.process_command("/project-owner set") is True
    assert conn.calls == [("slash.exec", {"session_id": "local-cli-session",
                                          "command": "project-owner set"})]
    assert "designated project-owner session for Alpha" in capsys.readouterr().out

    # No gateway connection: local handler only prints a refusal, no local authority/write.
    monkeypatch.setattr("hermes_cli.gateway_side.connection_for", lambda cli: None)

    def no_local(*_a, **_k):
        raise AssertionError("project-owner must not use a local authority path")
    monkeypatch.setattr("hermes_cli.projects_db.set_project_owner_session", no_local)
    cli = make_cli()
    assert cli.process_command("/project-owner clear") is True
    out = capsys.readouterr().out
    assert "available only through a live gateway session" in out
