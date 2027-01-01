"""Tests for the isolated `--background-review` stdio MCP transport path (DER-1040).

Proves:
- `--background-review` never exposes or runs default/stateless tools (even when
  the UDS listener is missing, rejected, or omits `background_review: true`).
- The host is the authorization authority: the flag or client tool name cannot
  grant access on a non-review agent or on inconsistent/mutable review markers.
- A valid bound fork review lease exposes and dispatches ONLY the intersection
  of its immutable `_delegated_review_tools`, effective session policy, and the
  closed background-review handler set, sourcing schemas and calls over the
  authenticated stdio bridge.
- Real end-to-end read-before-write over the bridge patches an isolated Tier 3
  project skill, while Tier 1/2 skills, unattended create/delete, ungranted
  tools, memory-only restrictions, and direct `invoke_session_tool` attempts
  all fail closed.
- Non-review leases and ordinary bridge surfaces are unchanged.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent.delegated_mcp_scope import issue_lease, revoke_lease
from agent.runtime_cwd import reset_session_cwd, set_session_cwd
from agent.transports import delegated_mcp_tools as dmt
from agent.transports import delegated_mcp_uds as uds
from agent.transports import hermes_tools_mcp_server as server_mod
from tools.skill_manager_guards import _reset_background_review_read_marks
from tools.skill_provenance import (
    BACKGROUND_REVIEW,
    reset_current_write_origin,
    reset_review_attended,
    set_current_write_origin,
    set_review_attended,
)

FULL_REVIEW_TOOLS = frozenset({
    "skill_view",
    "skills_list",
    "skill_manage",
    "memory",
    "read_file",
    "search_files",
})


class _ReviewAgent:
    def __init__(
        self,
        session_id: str = "sess-review-1",
        *,
        parent=None,
        review_tools=FULL_REVIEW_TOOLS,
        persist_disabled: bool = True,
        write_origin: str = "background_review",
        review_attended: bool = False,
        enabled_toolsets=None,
        disabled_toolsets=None,
    ) -> None:
        self.session_id = session_id
        self.platform = "cli"
        self._current_turn_id = "turn-review-1"
        self._delegate_depth = 0
        self._oneshot_session = False
        self._persist_disabled = persist_disabled
        self._memory_write_origin = write_origin
        self._review_attended = review_attended
        self._delegated_review_parent = parent
        self._delegated_review_tools = review_tools
        self._delegated_mcp_lease = None
        self.enabled_toolsets = enabled_toolsets
        self.disabled_toolsets = disabled_toolsets


class _OperatorAgent:
    def __init__(self, session_id: str = "sess-op-1") -> None:
        self.session_id = session_id
        self.platform = "cli"
        self._current_turn_id = "turn-op-1"
        self._delegate_depth = 0
        self._oneshot_session = False
        self._persist_disabled = False
        self._memory_write_origin = "assistant_tool"
        self._delegated_mcp_lease = None
        self.enabled_toolsets = None
        self.disabled_toolsets = None


def _names(server) -> list[str]:
    return [tool.name for tool in asyncio.run(server.list_tools())]


def _payload(result) -> dict:
    return json.loads(result.content[0].text)


def _clear_skill_caches() -> None:
    from agent import skill_utils

    skill_utils._external_dirs_cache_clear()
    try:
        from hermes_cli import config as cfg

        cfg._LOAD_CONFIG_CACHE.clear()
        cfg._RAW_CONFIG_CACHE.clear()
    except Exception:
        pass


def _write_skill(
    skill_dir: Path,
    name: str,
    *,
    managed_by: str | None = "hermes",
    owner: str | None = "demo",
    body: str = "\n# Demo Skill\n\nRule: verify before patching.\n",
) -> Path:
    skill_dir.mkdir(parents=True, exist_ok=True)
    lines = ["---", f"name: {name}", f"description: Test skill {name}."]
    if managed_by is not None or owner is not None:
        lines.append("metadata:")
        lines.append("  hermes:")
        if managed_by is not None:
            lines.append(f"    managed_by: {managed_by}")
        if owner is not None:
            lines.append(f"    owner_project: {owner}")
    lines.append("---")
    (skill_dir / "SKILL.md").write_text("\n".join(lines) + body, encoding="utf-8")
    return skill_dir


@contextmanager
def _review_lease_ctx(
    agent,
    *,
    cwd: Path | None = None,
    origin: str = BACKGROUND_REVIEW,
    attended: bool = False,
    reset_read_marks: bool = True,
    host_id: str = "stdio",
    turn_id: str | None = None,
):
    origin_tok = set_current_write_origin(origin)
    attended_tok = set_review_attended(attended)
    cwd_tok = set_session_cwd(str(cwd)) if cwd is not None else None
    if reset_read_marks:
        _reset_background_review_read_marks()
    lease = None
    try:
        tid = turn_id if turn_id is not None else agent._current_turn_id
        lease = issue_lease(agent, turn_id=tid, host_id=host_id, cwd=str(cwd) if cwd else None)
        agent._delegated_mcp_lease = lease
        yield lease
    finally:
        if lease is not None:
            revoke_lease(lease.token)
        agent._delegated_mcp_lease = None
        if cwd_tok is not None:
            reset_session_cwd(cwd_tok)
        reset_review_attended(attended_tok)
        reset_current_write_origin(origin_tok)


def _close_bridge_client() -> None:
    client = getattr(server_mod, "_BRIDGE_CLIENT", None)
    if client is not None:
        client.close()
        server_mod._BRIDGE_CLIENT = None


@pytest.fixture
def isolated_review_env(tmp_path, monkeypatch):
    """Isolated HERMES_HOME (with short AF_UNIX socket dir), projects.db, Tier 1/2/3 skills."""
    home = tmp_path / "home"
    local_skills = home / "skills"
    local_skills.mkdir(parents=True)
    memories = home / "memories"
    memories.mkdir(parents=True)
    proj = tmp_path / "proj"
    proj.mkdir()
    proj_skills = proj / ".hermes" / "skills"
    proj_skills.mkdir(parents=True)
    ext_ro = tmp_path / "ext_ro"
    ext_ro.mkdir()

    # Keep AF_UNIX socket path under sun_path (108 bytes).
    sock_home = Path(tempfile.mkdtemp(prefix="hmr-", dir="/tmp"))
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.delenv("TERMINAL_CWD", raising=False)
    monkeypatch.setattr(uds, "_BOUND_NAME", None)
    monkeypatch.setattr(uds, "bridge_path", lambda: sock_home / "run" / "delegated-mcp" / "bridge.sock")

    (home / "config.yaml").write_text(
        f"skills:\n"
        f"  external_dirs:\n"
        f"    - path: {ext_ro}\n"
        f"      read_only: true\n"
        f"  project_discovery: true\n",
        encoding="utf-8",
    )
    _clear_skill_caches()

    # Register active project in projects.db.
    from hermes_cli import projects_db

    conn = projects_db.connect()
    try:
        projects_db.create_project(
            conn, name="Demo Project", slug="demo", primary_path=str(proj), folders=[str(proj)],
        )
    finally:
        conn.close()

    tier3_dir = _write_skill(proj_skills / "demo-t3", "demo-t3", managed_by="hermes", owner="demo")
    tier2_global_dir = _write_skill(local_skills / "global-t2", "global-t2", managed_by=None, owner=None)
    tier1_ro_dir = _write_skill(ext_ro / "ext-t1", "ext-t1", managed_by=None, owner=None)
    # Also create a manual project skill (no managed_by/owner -> Tier 1/unmanaged).
    tier1_manual_dir = _write_skill(
        proj_skills / "manual-t1", "manual-t1", managed_by=None, owner=None,
    )

    # Reset listener cleanly before and after.
    while uds._refs > 0:
        uds.release_listener()
    _close_bridge_client()

    yield SimpleNamespace(
        tmp_path=tmp_path,
        home=home,
        local_skills=local_skills,
        memories=memories,
        proj=proj,
        proj_skills=proj_skills,
        ext_ro=ext_ro,
        tier3_dir=tier3_dir,
        tier2_global_dir=tier2_global_dir,
        tier1_ro_dir=tier1_ro_dir,
        tier1_manual_dir=tier1_manual_dir,
        sock_home=sock_home,
    )

    _close_bridge_client()
    while uds._refs > 0:
        uds.release_listener()
    _clear_skill_caches()
    import shutil

    shutil.rmtree(sock_home, ignore_errors=True)


def _raw_uds_hello(sock_path: Path, payload: dict) -> dict:
    import socket

    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(2.0)
    try:
        s.connect(str(sock_path))
        s.sendall((json.dumps(payload) + "\n").encode("utf-8"))
        buf = b""
        while b"\n" not in buf:
            chunk = s.recv(65536)
            if not chunk:
                break
            buf += chunk
        return json.loads(buf.split(b"\n", 1)[0].decode("utf-8"))
    finally:
        s.close()


def _raw_uds_call(sock_path: Path, hello_payload: dict, tool_name: str, args: dict, lease_token: str | None = None) -> tuple[dict, dict]:
    import socket

    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(2.0)
    try:
        s.connect(str(sock_path))
        s.sendall((json.dumps(hello_payload) + "\n").encode("utf-8"))
        buf = b""
        while b"\n" not in buf:
            chunk = s.recv(65536)
            if not chunk:
                raise AssertionError("socket closed before hello_ok")
            buf += chunk
        line, buf = buf.split(b"\n", 1)
        hello_ok = json.loads(line.decode("utf-8"))
        call_frame = {
            "type": "tool_call",
            "id": "c1",
            "name": tool_name,
            "arguments": args,
            "lease": lease_token if lease_token is not None else hello_ok.get("lease"),
        }
        s.sendall((json.dumps(call_frame) + "\n").encode("utf-8"))
        while b"\n" not in buf:
            chunk = s.recv(65536)
            if not chunk:
                raise AssertionError("socket closed before tool response")
            buf += chunk
        reply = json.loads(buf.split(b"\n", 1)[0].decode("utf-8"))
        return hello_ok, reply
    finally:
        s.close()


def test_default_surfaces_never_expose_review_only_tools():
    assert "skill_manage" not in server_mod.EXPOSED_TOOLS
    assert "read_file" not in server_mod.EXPOSED_TOOLS
    assert "search_files" not in server_mod.EXPOSED_TOOLS
    assert "skill_manage" not in dmt.SESSION_TOOL_NAMES
    assert "read_file" not in dmt.SESSION_TOOL_NAMES
    assert "search_files" not in dmt.SESSION_TOOL_NAMES
    assert "skill_manage" not in dmt.OPT_IN_STDIO_SESSION_TOOLS
    assert "read_file" not in dmt.OPT_IN_STDIO_SESSION_TOOLS
    assert "search_files" not in dmt.OPT_IN_STDIO_SESSION_TOOLS


def test_flag_missing_listener_exposes_zero_tools_and_blocks_stateless(monkeypatch, tmp_path):
    monkeypatch.setenv("HERMES_DELEGATED_MCP_SOCKET", str(tmp_path / "missing.sock"))
    monkeypatch.setenv("HERMES_DELEGATED_MCP_BOOTSTRAP", "b" * 43)

    dispatched = []
    monkeypatch.setattr("tools.calls.handle_function_call", lambda name, args, **kw: dispatched.append(name) or "{}")
    monkeypatch.setattr(
        server_mod,
        "_ensure_exposed_tools_discovered",
        lambda: (_ for _ in ()).throw(AssertionError("stateless discovery must not run in review mode")),
    )

    server = server_mod._build_server(background_review=True)
    assert _names(server) == []
    for blocked in ("web_search", "web_extract", "skills_list", "skill_view", "todo_list", "intercom", "skill_manage"):
        res = asyncio.run(server.call_tool(blocked, {}))
        parsed = _payload(res)
        assert parsed.get("error") in {"session_tool_unavailable", "caller_forbidden"}, (blocked, parsed)
    assert dispatched == []


def test_flag_against_nonreview_agent_denies_all_access(isolated_review_env, monkeypatch):
    op_agent = _OperatorAgent("sess-op-flag")
    assert uds.acquire_listener() is True
    secret = uds.register_child(op_agent)
    try:
        with _review_lease_ctx(op_agent, cwd=isolated_review_env.proj, origin="assistant_tool", attended=False) as lease:
            monkeypatch.setenv("HERMES_DELEGATED_MCP_SOCKET", str(uds.bridge_path()))
            monkeypatch.setenv("HERMES_DELEGATED_MCP_BOOTSTRAP", secret)

            server = server_mod._build_server(background_review=True)
            assert _names(server) == []

            hello_ok, reply = _raw_uds_call(
                uds.bridge_path(),
                {"type": "hello", "bootstrap": secret, "pid": os.getpid(), "background_review": True},
                "intercom",
                {"action": "list"},
                lease_token=lease.token,
            )
            assert hello_ok["background_review"] is True
            assert hello_ok["background_review_tools"] == []
            assert hello_ok.get("lease") is None
            assert hello_ok["inline_secret_capture"] is False
            assert hello_ok["remote_nodes_enabled"] is False
            assert hello_ok["browser_tools"] == []
            assert hello_ok["computer_use_enabled"] is False
            assert json.loads(reply["text"])["error"] == "caller_forbidden"
    finally:
        uds.unregister_child(op_agent)


def test_review_parent_without_flag_confirmation_fails_closed(isolated_review_env, monkeypatch):
    parent = _OperatorAgent("sess-no-confirm")
    review = _ReviewAgent("sess-no-confirm", parent=parent)
    assert uds.acquire_listener() is True
    secret = uds.register_child(review)
    try:
        with _review_lease_ctx(review, cwd=isolated_review_env.proj):
            monkeypatch.setenv("HERMES_DELEGATED_MCP_SOCKET", str(uds.bridge_path()))
            monkeypatch.setenv("HERMES_DELEGATED_MCP_BOOTSTRAP", secret)

            # Simulate an older parent omitting background_review=True in hello_ok.
            def _fake_connect(self, timeout, *, background_review=False):
                self.background_review = False
                self.background_review_tools = ("skill_view",)
                self.background_review_tool_specs = []
                return True

            monkeypatch.setattr(uds.StdioBridgeClient, "connect", _fake_connect)
            server = server_mod._build_server(background_review=True)
            assert _names(server) == []
    finally:
        uds.unregister_child(review)


def test_real_tier3_read_then_patch_and_blocks_tier1_tier2_and_extras(isolated_review_env, monkeypatch):
    env = isolated_review_env
    parent = _OperatorAgent("sess-t3")
    granted_with_extras = FULL_REVIEW_TOOLS | {"terminal", "write_file", "intercom", "web_search", "secret_capture"}
    review = _ReviewAgent("sess-t3", parent=parent, review_tools=granted_with_extras)

    monkeypatch.setattr(
        server_mod,
        "_ensure_exposed_tools_discovered",
        lambda: (_ for _ in ()).throw(AssertionError("stateless discovery must not run in review mode")),
    )
    assert uds.acquire_listener() is True
    secret = uds.register_child(review)
    try:
        with _review_lease_ctx(review, cwd=env.proj) as lease:
            monkeypatch.setenv("HERMES_DELEGATED_MCP_SOCKET", str(uds.bridge_path()))
            monkeypatch.setenv("HERMES_DELEGATED_MCP_BOOTSTRAP", secret)
            monkeypatch.chdir(env.proj)

            server = server_mod._build_server(background_review=True)
            listed = _names(server)
            assert set(listed) == FULL_REVIEW_TOOLS
            assert not (set(listed) & {"terminal", "write_file", "intercom", "web_search", "secret_capture"})

            # Patch BEFORE reading must be refused by read-before-write guard.
            before_refusal = _payload(asyncio.run(server.call_tool("skill_manage", {
                "operations": [{
                    "name": "demo-t3",
                    "action": "patch",
                    "old_string": "Rule: verify before patching.",
                    "new_string": "Rule: read the real file before patching.",
                }],
            })))
            assert before_refusal["success"] is False
            assert before_refusal.get("_read_before_write_required") is True

            # skill_view over bridge succeeds and marks read in the host lease context.
            viewed = _payload(asyncio.run(server.call_tool("skill_view", {
                "name": "demo-t3",
                "toolSummary": "Inspect demo-t3",
            })))
            assert viewed["success"] is True
            assert "verify before patching" in viewed["content"]

            # Patch AFTER skill_view succeeds and updates disk.
            patched = _payload(asyncio.run(server.call_tool("skill_manage", {
                "operations": [{
                    "name": "demo-t3",
                    "action": "patch",
                    "old_string": "Rule: verify before patching.",
                    "new_string": "Rule: read the real file before patching.",
                }],
                "toolSummary": "Patch demo-t3",
            })))
            assert patched["success"] is True, patched
            assert "Rule: read the real file before patching." in (env.tier3_dir / "SKILL.md").read_text(encoding="utf-8")

            # Also verify read_file -> skill_manage(patch) sequence works over bridge.
            t3_skill_md = env.tier3_dir / "SKILL.md"
            read_res = _payload(asyncio.run(server.call_tool("read_file", {"path": str(t3_skill_md)})))
            assert "read the real file before patching" in str(read_res)
            patched2 = _payload(asyncio.run(server.call_tool("skill_manage", {
                "operations": [{
                    "name": "demo-t3",
                    "action": "patch",
                    "old_string": "Rule: read the real file before patching.",
                    "new_string": "Rule: read via read_file or skill_view before patching.",
                }],
            })))
            assert patched2["success"] is True, patched2
            assert "read via read_file or skill_view" in t3_skill_md.read_text(encoding="utf-8")

            # Tier 1 (read-only external) blocked even after reading.
            t1_before = (env.tier1_ro_dir / "SKILL.md").read_text(encoding="utf-8")
            asyncio.run(server.call_tool("skill_view", {"name": "ext-t1"}))
            t1_refusal = _payload(asyncio.run(server.call_tool("skill_manage", {
                "operations": [{
                    "name": "ext-t1",
                    "action": "patch",
                    "old_string": "Rule: verify before patching.",
                    "new_string": "Rule: mutated.",
                }],
            })))
            assert t1_refusal["success"] is False
            assert (env.tier1_ro_dir / "SKILL.md").read_text(encoding="utf-8") == t1_before

            # Tier 1 manual project skill blocked.
            t1m_before = (env.tier1_manual_dir / "SKILL.md").read_text(encoding="utf-8")
            asyncio.run(server.call_tool("skill_view", {"name": "manual-t1"}))
            t1m_refusal = _payload(asyncio.run(server.call_tool("skill_manage", {
                "operations": [{
                    "name": "manual-t1",
                    "action": "patch",
                    "old_string": "Rule: verify before patching.",
                    "new_string": "Rule: mutated.",
                }],
            })))
            assert t1m_refusal["success"] is False
            assert t1m_refusal.get("_tier_blocked") is True
            assert (env.tier1_manual_dir / "SKILL.md").read_text(encoding="utf-8") == t1m_before

            # Tier 2 global skill blocked.
            t2_before = (env.tier2_global_dir / "SKILL.md").read_text(encoding="utf-8")
            asyncio.run(server.call_tool("skill_view", {"name": "global-t2"}))
            t2_refusal = _payload(asyncio.run(server.call_tool("skill_manage", {
                "operations": [{
                    "name": "global-t2",
                    "action": "patch",
                    "old_string": "Rule: verify before patching.",
                    "new_string": "Rule: mutated.",
                }],
            })))
            assert t2_refusal["success"] is False
            assert t2_refusal.get("_tier_blocked") is True
            assert (env.tier2_global_dir / "SKILL.md").read_text(encoding="utf-8") == t2_before

            # Unattended create and delete blocked on Tier 3 too.
            create_refusal = _payload(asyncio.run(server.call_tool("skill_manage", {
                "operations": [{
                    "name": "new-unattended",
                    "action": "create",
                    "scope": "project",
                    "content": "---\nname: new-unattended\ndescription: Nope.\n---\n# Nope\n",
                }],
            })))
            assert create_refusal["success"] is False
            assert create_refusal.get("_tier_blocked") is True

            delete_refusal = _payload(asyncio.run(server.call_tool("skill_manage", {
                "operations": [{"name": "demo-t3", "action": "delete"}],
            })))
            assert delete_refusal["success"] is False
            assert delete_refusal.get("_tier_blocked") is True
            assert (env.tier3_dir / "SKILL.md").exists()

            # Direct attempts against ungranted/ordinary tools fail closed.
            for forbidden_tool in (
                "intercom", "delegate_task", "cronjob_manage", "session_role",
                "model_policy", "todo_list", "tool_search", "tool_describe",
                "tool_call", "session_context", "session_question_register",
                "session_search", "secret_capture", "browser_exec",
                "remote_exec", "write_file", "terminal", "web_search",
            ):
                direct = json.loads(dmt.invoke_session_tool(forbidden_tool, {}, lease))
                assert direct["error"] == "caller_forbidden", (forbidden_tool, direct)
                mcp_res = _payload(asyncio.run(server.call_tool(forbidden_tool, {})))
                assert mcp_res["error"] == "caller_forbidden", (forbidden_tool, mcp_res)

            # Parent live state stayed untouched.
            assert parent.session_id == "sess-t3"
            assert parent._delegated_mcp_lease is None
    finally:
        uds.unregister_child(review)


def test_memory_only_review_blocks_skill_manage_and_stages_delete(isolated_review_env, monkeypatch):
    env = isolated_review_env
    parent = _OperatorAgent("sess-mem")
    mem_only = frozenset({"skill_view", "skills_list", "memory", "read_file", "search_files"})
    review = _ReviewAgent("sess-mem", parent=parent, review_tools=mem_only)

    assert uds.acquire_listener() is True
    secret = uds.register_child(review)
    try:
        with _review_lease_ctx(review, cwd=env.proj, attended=False) as lease:
            monkeypatch.setenv("HERMES_DELEGATED_MCP_SOCKET", str(uds.bridge_path()))
            monkeypatch.setenv("HERMES_DELEGATED_MCP_BOOTSTRAP", secret)

            server = server_mod._build_server(background_review=True)
            listed = _names(server)
            assert set(listed) == mem_only
            assert "skill_manage" not in listed

            # Direct skill_manage call is refused both through MCP and direct host invoke.
            assert _payload(asyncio.run(server.call_tool("skill_manage", {
                "operations": [{"name": "demo-t3", "action": "patch", "old_string": "a", "new_string": "b"}],
            })))["error"] == "caller_forbidden"
            assert json.loads(dmt.invoke_session_tool("skill_manage", {}, lease))["error"] == "caller_forbidden"

            # memory add succeeds in isolated HERMES_HOME (using advertised operations shape).
            added = _payload(asyncio.run(server.call_tool("memory", {
                "target": "memory",
                "operations": [{
                    "action": "add",
                    "content": "Isolated memory fact for DER-1040 test.",
                }],
                "toolSummary": "Add memory fact",
            })))
            assert added.get("success") is True, added
            assert "DER-1040 test" in (env.memories / "MEMORY.md").read_text(encoding="utf-8")

            # Unattended memory remove is staged (not deleted).
            removed = _payload(asyncio.run(server.call_tool("memory", {
                "target": "memory",
                "operations": [{
                    "action": "remove",
                    "old_text": "DER-1040 test",
                }],
            })))
            assert removed.get("staged") is True or removed.get("success") is False, removed
            assert "DER-1040 test" in (env.memories / "MEMORY.md").read_text(encoding="utf-8")
    finally:
        uds.unregister_child(review)


def test_skill_only_review_blocks_memory_and_omits_flag_cannot_bypass(isolated_review_env, monkeypatch):
    env = isolated_review_env
    parent = _OperatorAgent("sess-skill-only")
    skill_only = frozenset({"skill_view", "skills_list", "skill_manage", "read_file", "search_files"})
    review = _ReviewAgent("sess-skill-only", parent=parent, review_tools=skill_only)

    assert uds.acquire_listener() is True
    secret = uds.register_child(review)
    try:
        with _review_lease_ctx(review, cwd=env.proj) as lease:
            # Even if a client omits background_review=True on hello, host enforces review-only.
            hello_ok, reply = _raw_uds_call(
                uds.bridge_path(),
                {"type": "hello", "bootstrap": secret, "pid": os.getpid()},
                "memory",
                {"action": "add", "target": "memory", "content": "should not land"},
                lease_token=lease.token,
            )
            assert hello_ok["background_review"] is True
            assert "memory" not in hello_ok["background_review_tools"]
            assert hello_ok["inline_secret_capture"] is False
            assert hello_ok["remote_nodes_enabled"] is False
            assert hello_ok["browser_tools"] == []
            assert json.loads(reply["text"])["error"] == "caller_forbidden"
            assert not (env.memories / "MEMORY.md").exists()

            # Direct secret_capture/browser/remote over UDS are also refused (never enter offlock executors).
            for tool_name in ("secret_capture", "browser_exec", "remote_exec", "intercom"):
                _h, r = _raw_uds_call(
                    uds.bridge_path(),
                    {"type": "hello", "bootstrap": secret, "pid": os.getpid()},
                    tool_name,
                    {},
                    lease_token=lease.token,
                )
                assert json.loads(r["text"])["error"] == "caller_forbidden", (tool_name, r)
    finally:
        uds.unregister_child(review)


def test_inconsistent_or_mutable_review_markers_fail_closed(isolated_review_env):
    env = isolated_review_env
    parent = _OperatorAgent("sess-bad")

    # Missing parent
    r1 = _ReviewAgent("sess-bad", parent=None)
    with _review_lease_ctx(r1, cwd=env.proj) as lease:
        assert json.loads(dmt.invoke_session_tool("skill_view", {"name": "demo-t3"}, lease))["error"] == "caller_forbidden"

    # Self-parent
    r2 = _ReviewAgent("sess-bad", parent=None)
    r2._delegated_review_parent = r2
    with _review_lease_ctx(r2, cwd=env.proj) as lease:
        assert json.loads(dmt.invoke_session_tool("skill_view", {"name": "demo-t3"}, lease))["error"] == "caller_forbidden"

    # Mismatched parent session_id
    other_parent = _OperatorAgent("sess-other")
    r3 = _ReviewAgent("sess-bad", parent=other_parent)
    with _review_lease_ctx(r3, cwd=env.proj) as lease:
        assert json.loads(dmt.invoke_session_tool("skill_view", {"name": "demo-t3"}, lease))["error"] == "caller_forbidden"

    # _persist_disabled = False
    r4 = _ReviewAgent("sess-bad", parent=parent, persist_disabled=False)
    with _review_lease_ctx(r4, cwd=env.proj) as lease:
        assert json.loads(dmt.invoke_session_tool("skill_view", {"name": "demo-t3"}, lease))["error"] == "caller_forbidden"

    # Wrong write origin on agent
    r5 = _ReviewAgent("sess-bad", parent=parent, write_origin="foreground")
    with _review_lease_ctx(r5, cwd=env.proj, origin="background_review") as lease:
        assert json.loads(dmt.invoke_session_tool("skill_view", {"name": "demo-t3"}, lease))["error"] == "caller_forbidden"

    # Mutable set instead of frozenset
    r6 = _ReviewAgent("sess-bad", parent=parent, review_tools=set(FULL_REVIEW_TOOLS))
    with _review_lease_ctx(r6, cwd=env.proj) as lease:
        assert json.loads(dmt.invoke_session_tool("skill_view", {"name": "demo-t3"}, lease))["error"] == "caller_forbidden"

    # Lease context missing background_review origin
    r7 = _ReviewAgent("sess-bad", parent=parent)
    with _review_lease_ctx(r7, cwd=env.proj, origin="foreground") as lease:
        assert json.loads(dmt.invoke_session_tool("skill_view", {"name": "demo-t3"}, lease))["error"] == "caller_forbidden"

    # Revoked lease
    r8 = _ReviewAgent("sess-bad", parent=parent)
    with _review_lease_ctx(r8, cwd=env.proj) as lease:
        revoke_lease(lease.token)
        assert json.loads(dmt.invoke_session_tool("skill_view", {"name": "demo-t3"}, lease))["error"] == "caller_forbidden"

    # Disabled toolset blocks granted tool
    r9 = _ReviewAgent("sess-bad", parent=parent, disabled_toolsets=["memory"])
    with _review_lease_ctx(r9, cwd=env.proj) as lease:
        assert json.loads(dmt.invoke_session_tool("memory", {"action": "add", "target": "memory", "content": "x"}, lease))["error"] == "caller_forbidden"

    # Non-stdio host_id fails closed
    r10 = _ReviewAgent("sess-bad", parent=parent)
    with _review_lease_ctx(r10, cwd=env.proj, host_id="http") as lease:
        assert json.loads(dmt.invoke_session_tool("skill_view", {"name": "demo-t3"}, lease))["error"] == "caller_forbidden"

    # Stale turn_id fails closed
    r11 = _ReviewAgent("sess-bad", parent=parent)
    with _review_lease_ctx(r11, cwd=env.proj, turn_id="old-turn") as lease:
        assert json.loads(dmt.invoke_session_tool("skill_view", {"name": "demo-t3"}, lease))["error"] == "caller_forbidden"

    # Disabled skills toolset blocks skill_manage even if granted
    r12 = _ReviewAgent("sess-bad", parent=parent, disabled_toolsets=["skills"])
    with _review_lease_ctx(r12, cwd=env.proj) as lease:
        assert json.loads(dmt.invoke_session_tool("skill_manage", {"operations": []}, lease))["error"] == "caller_forbidden"


def test_main_passes_background_review_flag(monkeypatch):
    seen = []

    class _FakeServer:
        def run(self):
            seen.append("run")

    def _fake_build(*, background_review=False):
        seen.append(("build", background_review))
        return _FakeServer()

    monkeypatch.setattr(server_mod, "_build_server", _fake_build)
    assert server_mod.main(["--background-review"]) == 0
    assert seen == [("build", True), "run"]

    seen.clear()
    assert server_mod.main([]) == 0
    assert seen == [("build", False), "run"]


def test_review_search_files_and_skills_list_over_bridge(isolated_review_env, monkeypatch):
    env = isolated_review_env
    parent = _OperatorAgent("sess-read")
    review = _ReviewAgent(
        "sess-read",
        parent=parent,
        review_tools=frozenset({"skills_list", "search_files"}),
    )
    assert uds.acquire_listener() is True
    secret = uds.register_child(review)
    try:
        with _review_lease_ctx(review, cwd=env.proj):
            monkeypatch.setenv("HERMES_DELEGATED_MCP_SOCKET", str(uds.bridge_path()))
            monkeypatch.setenv("HERMES_DELEGATED_MCP_BOOTSTRAP", secret)
            server = server_mod._build_server(background_review=True)
            assert set(_names(server)) == {"skills_list", "search_files"}

            listed = _payload(asyncio.run(server.call_tool("skills_list", {})))
            assert listed.get("success") is True
            assert "demo-t3" in json.dumps(listed)

            searched = _payload(asyncio.run(server.call_tool("search_files", {
                "pattern": "verify before patching",
                "path": str(env.tier3_dir),
            })))
            assert "SKILL.md" in json.dumps(searched)
    finally:
        uds.unregister_child(review)


def test_nonreview_operator_bridge_is_not_broadened(isolated_review_env, monkeypatch):
    env = isolated_review_env
    op = _OperatorAgent("sess-op-normal")
    assert uds.acquire_listener() is True
    secret = uds.register_child(op)
    try:
        with _review_lease_ctx(op, cwd=env.proj, origin="assistant_tool") as lease:
            hello_ok = _raw_uds_hello(
                uds.bridge_path(),
                {"type": "hello", "bootstrap": secret, "pid": os.getpid()},
            )
            assert "background_review" not in hello_ok
            assert hello_ok["lease"] == lease.token

            monkeypatch.setenv("HERMES_DELEGATED_MCP_SOCKET", str(uds.bridge_path()))
            monkeypatch.setenv("HERMES_DELEGATED_MCP_BOOTSTRAP", secret)
            server = server_mod._build_server()
            names = _names(server)
            expected = list(server_mod.EXPOSED_TOOLS) + list(dmt.SESSION_TOOL_NAMES)
            assert names == expected
            assert "skill_manage" not in names
            assert "read_file" not in names
            assert "search_files" not in names
    finally:
        uds.unregister_child(op)


def test_review_prompt_callbacks_stay_isolated(isolated_review_env):
    env = isolated_review_env
    from agent.vault_backends import unlock as vault_unlock
    from hermes_cli.plugins import clear_thread_tool_whitelist, set_thread_tool_whitelist
    from tools import skills_tool
    from tools import terminal_tool as tt

    interactive_approval = lambda *a, **kw: "allow_always"
    interactive_sudo = lambda *a, **kw: "sudo-secret"
    interactive_unlock = lambda *a, **kw: "vault-secret"
    interactive_save = lambda *a, **kw: "save-secret"
    interactive_code = lambda *a, **kw: "code-secret"
    interactive_secret = lambda *a, **kw: {"success": True, "skipped": False, "value": "x"}
    worker_sentinel = lambda *a, **kw: "worker-sentinel"
    parent = _OperatorAgent("sess-cb")
    review = _ReviewAgent("sess-cb", parent=parent, review_tools=frozenset({"skill_view"}))

    prior_approval = tt._get_approval_callback()
    prior_sudo = tt._get_sudo_password_callback()
    prior_unlock = vault_unlock.get_unlock_prompt_callback()
    prior_save = vault_unlock.get_save_login_prompt_callback()
    prior_code = vault_unlock.get_code_prompt_callback()
    prior_vault_sid = vault_unlock.get_current_session_id()
    orig_dispatch = dmt._handle_function_call
    try:
        # Install interactive callbacks BEFORE issue_lease so they are captured inside the lease.
        tt.set_approval_callback(interactive_approval)
        tt.set_sudo_password_callback(interactive_sudo)
        vault_unlock.set_unlock_prompt_callback(interactive_unlock)
        vault_unlock.set_save_login_prompt_callback(interactive_save)
        vault_unlock.set_code_prompt_callback(interactive_code)
        vault_unlock.set_current_session_id("parent-vault-sid")
        set_thread_tool_whitelist({"skill_view"})
        with skills_tool.bind_turn_secret_capture(interactive_secret):
            with _review_lease_ctx(review, cwd=env.proj) as lease:
                # Worker thread has its own prior callback installed too.
                tt.set_approval_callback(worker_sentinel)
                tt.set_sudo_password_callback(None)
                vault_unlock.set_unlock_prompt_callback(None)
                vault_unlock.set_save_login_prompt_callback(None)
                vault_unlock.set_code_prompt_callback(None)
                vault_unlock.set_current_session_id(None)
                clear_thread_tool_whitelist()

                observed = {}

                def _spy(name, args, **kw):
                    from hermes_cli.plugins import _thread_tool_whitelist
                    from tools.skills_tool_setup import resolve_secret_capture_callback

                    approval_cb = tt._get_approval_callback()
                    secret_cb = resolve_secret_capture_callback()
                    observed["approval_is_interactive"] = approval_cb is interactive_approval or approval_cb is worker_sentinel
                    observed["approval_verdict"] = approval_cb("rm -rf /", "probe") if callable(approval_cb) else None
                    observed["sudo_cb"] = tt._get_sudo_password_callback()
                    observed["unlock_cb"] = vault_unlock.get_unlock_prompt_callback()
                    observed["save_cb"] = vault_unlock.get_save_login_prompt_callback()
                    observed["code_cb"] = vault_unlock.get_code_prompt_callback()
                    observed["vault_sid"] = vault_unlock.get_current_session_id()
                    observed["whitelist"] = getattr(_thread_tool_whitelist, "allowed", None)
                    observed["secret_is_interactive"] = secret_cb is interactive_secret
                    observed["secret_res"] = secret_cb("API_KEY", "need key") if callable(secret_cb) else None
                    return orig_dispatch(name, args, **kw)

                dmt._handle_function_call = _spy
                try:
                    res = json.loads(dmt.invoke_session_tool("skill_view", {"name": "demo-t3"}, lease))
                    assert res["success"] is True
                    assert observed["approval_is_interactive"] is False
                    assert observed["approval_verdict"] == "deny"
                    assert observed["sudo_cb"] is None
                    assert observed["unlock_cb"] is None
                    assert observed["save_cb"] is None
                    assert observed["code_cb"] is None
                    assert observed["vault_sid"] is None
                    assert observed["whitelist"] == {"skill_view"}
                    assert observed["secret_is_interactive"] is False
                    assert isinstance(observed["secret_res"], dict) and observed["secret_res"].get("skipped") is True
                    # Prior worker-thread callback is restored on return.
                    assert tt._get_approval_callback() is worker_sentinel

                    # And restored on exception too.
                    def _boom(name, args, **kw):
                        raise RuntimeError("boom")

                    dmt._handle_function_call = _boom
                    with pytest.raises(RuntimeError, match="boom"):
                        dmt.invoke_session_tool("skill_view", {"name": "demo-t3"}, lease)
                    assert tt._get_approval_callback() is worker_sentinel
                finally:
                    dmt._handle_function_call = orig_dispatch
    finally:
        clear_thread_tool_whitelist()
        tt.set_approval_callback(prior_approval)
        tt.set_sudo_password_callback(prior_sudo)
        vault_unlock.set_unlock_prompt_callback(prior_unlock)
        vault_unlock.set_save_login_prompt_callback(prior_save)
        vault_unlock.set_code_prompt_callback(prior_code)
        vault_unlock.set_current_session_id(prior_vault_sid)


def test_omitted_flag_on_default_server_fails_closed_list_and_call_before_list(isolated_review_env, monkeypatch):
    """B1: default server without --background-review must fail closed against a review host."""
    env = isolated_review_env
    parent = _OperatorAgent("sess-omit-flag")
    review = _ReviewAgent("sess-omit-flag", parent=parent, review_tools=frozenset({"skill_view"}))
    stateless_calls = []
    monkeypatch.setattr(
        "tools.calls.handle_function_call",
        lambda name, args, **kw: stateless_calls.append(name) or '{"stateless_ran": true}',
    )
    assert uds.acquire_listener() is True
    secret = uds.register_child(review)
    try:
        with _review_lease_ctx(review, cwd=env.proj):
            monkeypatch.setenv("HERMES_DELEGATED_MCP_SOCKET", str(uds.bridge_path()))
            monkeypatch.setenv("HERMES_DELEGATED_MCP_BOOTSTRAP", secret)

            # Case 1: list_tools first -> clears all stateless tools, registers zero session tools.
            server1 = server_mod._build_server(background_review=False)
            assert _names(server1) == []
            res1 = _payload(asyncio.run(server1.call_tool("web_search", {"query": "test"})))
            assert res1["error"] == "caller_forbidden"
            assert stateless_calls == []
            _close_bridge_client()

            # Case 2: call_tool BEFORE list_tools -> still checks live socket and refuses stateless tool.
            server2 = server_mod._build_server(background_review=False)
            res2 = _payload(asyncio.run(server2.call_tool("web_search", {"query": "test"})))
            assert res2["error"] == "caller_forbidden"
            assert _names(server2) == []
            assert stateless_calls == []
    finally:
        uds.unregister_child(review)


def test_direct_invoke_rejects_cross_home_lease(isolated_review_env, monkeypatch, tmp_path):
    """B3.1: direct invoke_session_tool rejects a review lease from another HERMES_HOME."""
    env = isolated_review_env
    other_home = tmp_path / "other-home"
    other_home.mkdir()
    parent = _OperatorAgent("sess-xhome")
    review = _ReviewAgent("sess-xhome", parent=parent, review_tools=frozenset({"skills_list"}))
    with _review_lease_ctx(review, cwd=env.proj) as lease:
        monkeypatch.setenv("HERMES_HOME", str(other_home))
        res = json.loads(dmt.invoke_session_tool("skills_list", {}, lease))
        assert res["error"] == "caller_forbidden"


def test_satellite_profile_review_hello_uses_satellite_config_and_memory_targets(isolated_review_env, monkeypatch, tmp_path):
    """B3.2: satellite review hello builds schemas in agent scope and enforces memory targets."""
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override

    sat_home = tmp_path / "sat-home"
    (sat_home / "skills").mkdir(parents=True)
    (sat_home / "memories").mkdir(parents=True)
    (sat_home / "config.yaml").write_text(
        "skills:\n  index_desc_limit: 123\n  project_discovery: true\n"
        "memory:\n  memory_enabled: true\n  user_profile_enabled: false\n",
        encoding="utf-8",
    )
    (isolated_review_env.home / "config.yaml").write_text(
        "skills:\n  index_desc_limit: 200\n  project_discovery: true\n"
        "memory:\n  memory_enabled: true\n  user_profile_enabled: true\n",
        encoding="utf-8",
    )
    _clear_skill_caches()

    parent = _OperatorAgent("sess-sat")
    review = _ReviewAgent("sess-sat", parent=parent, review_tools=frozenset({"skill_manage", "memory"}))
    assert uds.acquire_listener() is True
    tok = set_hermes_home_override(str(sat_home))
    try:
        secret = uds.register_child(review)
        with _review_lease_ctx(review, cwd=isolated_review_env.proj) as lease:
            # Switch ambient context back to default home (simulating multiplexed gateway demux thread).
            reset_hermes_home_override(tok)
            tok = None
            _clear_skill_caches()

            hello_ok = _raw_uds_hello(
                uds.bridge_path(),
                {"type": "hello", "bootstrap": secret, "pid": os.getpid(), "background_review": True},
            )
            by_name = {s["name"]: s for s in hello_ok["background_review_tool_specs"]}
            assert "123" in by_name["skill_manage"]["description"]
            assert "200" not in by_name["skill_manage"]["description"]
            assert by_name["memory"]["parameters"]["properties"]["target"]["enum"] == ["memory"]

            # Writing disabled target='user' is refused even when memory is granted.
            tok = set_hermes_home_override(str(sat_home))
            _clear_skill_caches()
            user_write = json.loads(dmt.invoke_session_tool(
                "memory",
                {"target": "user", "operations": [{"action": "add", "content": "nope"}]},
                lease,
            ))
            assert user_write.get("error") == "caller_forbidden"
            assert not (sat_home / "memories" / "USER.md").exists()
    finally:
        if tok is not None:
            reset_hermes_home_override(tok)
        uds.unregister_child(review)


def test_memory_omitted_when_both_stores_disabled(isolated_review_env, monkeypatch):
    env = isolated_review_env
    (env.home / "config.yaml").write_text(
        "skills:\n  project_discovery: true\n"
        "memory:\n  memory_enabled: false\n  user_profile_enabled: false\n",
        encoding="utf-8",
    )
    _clear_skill_caches()
    parent = _OperatorAgent("sess-nomem")
    review = _ReviewAgent("sess-nomem", parent=parent, review_tools=frozenset({"skill_view", "memory"}))
    assert uds.acquire_listener() is True
    secret = uds.register_child(review)
    try:
        with _review_lease_ctx(review, cwd=env.proj) as lease:
            hello_ok = _raw_uds_hello(
                uds.bridge_path(),
                {"type": "hello", "bootstrap": secret, "pid": os.getpid(), "background_review": True},
            )
            assert hello_ok["background_review_tools"] == ["skill_view"]
            refused = json.loads(dmt.invoke_session_tool(
                "memory",
                {"target": "memory", "operations": [{"action": "add", "content": "nope"}]},
                lease,
            ))
            assert refused["error"] == "caller_forbidden"
    finally:
        uds.unregister_child(review)


def test_early_review_hello_before_lease_does_not_latch_empty(isolated_review_env, monkeypatch):
    """N1: an unauthorized early hello must not permanently latch 0 tools."""
    env = isolated_review_env
    parent = _OperatorAgent("sess-early")
    review = _ReviewAgent("sess-early", parent=parent, review_tools=frozenset({"skills_list"}))
    assert uds.acquire_listener() is True
    secret = uds.register_child(review)
    try:
        monkeypatch.setenv("HERMES_DELEGATED_MCP_SOCKET", str(uds.bridge_path()))
        monkeypatch.setenv("HERMES_DELEGATED_MCP_BOOTSTRAP", secret)
        server = server_mod._build_server(background_review=True)
        # Before lease exists: 0 tools, and NOT latched.
        assert _names(server) == []
        assert getattr(server, "_background_review_tools_attached", False) is False
        assert server_mod._BRIDGE_CLIENT is None

        # Once a valid lease exists, next list_tools() connects cleanly.
        with _review_lease_ctx(review, cwd=env.proj):
            assert _names(server) == ["skills_list"]
            assert getattr(server, "_background_review_tools_attached", False) is True
    finally:
        uds.unregister_child(review)


def test_review_tool_cancel_forwards_and_honors_tool_timeouts(monkeypatch):
    """N2: client-side cancellation sends tool_cancel and honors hello_ok tool_timeouts."""
    started = threading.Event()
    release = threading.Event()
    seen_timeouts = []
    cancelled = []

    class _Client:
        _sock = object()
        background_review = True
        background_review_tools = ("skills_list",)
        background_review_tool_specs = ({
            "name": "skills_list",
            "description": "List skills.",
            "parameters": {"type": "object", "properties": {}},
        },)
        lease_token = "tok"
        tool_timeouts = {"skills_list": 12.5}

        def begin_tool_call(self):
            return {"id": "77"}

        def tool_call(self, name, arguments, *, timeout, on_started=None, call_state=None, cancel_on_timeout=False):
            seen_timeouts.append((name, timeout, cancel_on_timeout))
            if on_started:
                on_started("77")
            started.set()
            release.wait(2.0)
            return "{}"

        def cancel_tool_call(self, call_id):
            cancelled.append(call_id)
            release.set()

        def close(self):
            pass

    monkeypatch.setenv("HERMES_DELEGATED_MCP_SOCKET", "/tmp/fake-review.sock")
    monkeypatch.setenv("HERMES_DELEGATED_MCP_BOOTSTRAP", "b" * 43)
    monkeypatch.setattr(server_mod, "_BRIDGE_CLIENT", _Client())
    server = server_mod._build_server(background_review=True)
    assert _names(server) == ["skills_list"]

    async def _run_cancel():
        task = asyncio.create_task(server.call_tool("skills_list", {}))
        deadline = time.monotonic() + 2.0
        while not started.wait(0.01):
            await asyncio.sleep(0.005)
            if time.monotonic() > deadline:
                raise AssertionError("review handler did not start")
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(_run_cancel())
    assert seen_timeouts == [("skills_list", 22.5, True)]
    assert cancelled == ["77"]
    server_mod._BRIDGE_CLIENT = None


def test_hosted_tool_refusal_blocks_memory_direct_and_hello(isolated_review_env, monkeypatch):
    """N3: hosted_tool_refusal applies to memory just like handle_function_call tools."""
    import tools.context as tool_context

    env = isolated_review_env
    parent = _OperatorAgent("sess-hosted")
    review = _ReviewAgent("sess-hosted", parent=parent, review_tools=frozenset({"skill_view", "memory"}))
    monkeypatch.setattr(
        tool_context,
        "hosted_tool_refusal",
        lambda name: "blocked in hosted scope" if name == "memory" else None,
    )
    assert uds.acquire_listener() is True
    secret = uds.register_child(review)
    try:
        with _review_lease_ctx(review, cwd=env.proj) as lease:
            hello_ok = _raw_uds_hello(
                uds.bridge_path(),
                {"type": "hello", "bootstrap": secret, "pid": os.getpid(), "background_review": True},
            )
            assert hello_ok["background_review_tools"] == ["skill_view"]
            res = json.loads(dmt.invoke_session_tool(
                "memory",
                {"target": "memory", "operations": [{"action": "add", "content": "x"}]},
                lease,
            ))
            assert res["error"] == "caller_forbidden"
    finally:
        uds.unregister_child(review)


def test_review_arg_allowlists_cover_all_live_schema_properties(isolated_review_env):
    """N4: _REVIEW_ARG_ALLOWLISTS stays in sync with live host schemas."""
    from agent.transports import background_review_mcp as brm

    specs = brm.background_review_tool_specs(brm.BACKGROUND_REVIEW_TOOL_NAMES)
    assert {spec["name"] for spec in specs} == brm.BACKGROUND_REVIEW_TOOL_NAMES
    for spec in specs:
        name = spec["name"]
        props = set((spec["parameters"].get("properties") or {}).keys())
        allow = brm._REVIEW_ARG_ALLOWLISTS[name]
        assert props <= allow, (name, sorted(props - allow))


def test_main_explicit_empty_argv_ignores_sys_argv(monkeypatch):
    """N4: main([]) must not fall back to sys.argv flags."""
    seen = []

    class _FakeServer:
        def run(self):
            seen.append("run")

    def _fake_build(*, background_review=False):
        seen.append(("build", background_review))
        return _FakeServer()

    monkeypatch.setattr(sys, "argv", ["hermes_tools_mcp_server", "--background-review"])
    monkeypatch.setattr(server_mod, "_build_server", _fake_build)
    assert server_mod.main([]) == 0
    assert seen == [("build", False), "run"]


def test_relative_file_paths_anchor_to_lease_cwd_not_process_cwd(isolated_review_env, monkeypatch, tmp_path):
    """Probe 6: relative search_files and read_file resolve against lease.cwd without chdir."""
    env = isolated_review_env
    other_cwd = tmp_path / "other-cwd"
    other_cwd.mkdir()
    (env.proj / "note.txt").write_text("FROM_PROJECT\n", encoding="utf-8")
    (other_cwd / "note.txt").write_text("FROM_OTHER_CWD\n", encoding="utf-8")
    monkeypatch.chdir(other_cwd)

    parent = _OperatorAgent("sess-relcwd")
    review = _ReviewAgent("sess-relcwd", parent=parent, review_tools=frozenset({"read_file", "search_files"}))
    with _review_lease_ctx(review, cwd=env.proj) as lease:
        searched = json.loads(dmt.invoke_session_tool(
            "search_files",
            {"pattern": "FROM_", "path": "."},
            lease,
        ))
        assert "FROM_PROJECT" in json.dumps(searched)
        assert "FROM_OTHER_CWD" not in json.dumps(searched)

        read_res = json.loads(dmt.invoke_session_tool(
            "read_file",
            {"path": "note.txt"},
            lease,
        ))
        assert "FROM_PROJECT" in json.dumps(read_res)
        assert "FROM_OTHER_CWD" not in json.dumps(read_res)
        assert os.getcwd() == str(other_cwd)


def test_relative_file_paths_beat_conflicting_ambient_terminal_cwd(isolated_review_env, monkeypatch, tmp_path):
    """R2 B1: conflicting ambient TERMINAL_CWD must not hijack relative/default review file paths."""
    env = isolated_review_env
    ambient_dir = tmp_path / "ambient-cwd"
    other_cwd = tmp_path / "other-cwd"
    (env.proj / "sub").mkdir(exist_ok=True)
    ambient_dir.mkdir()
    other_cwd.mkdir()
    (env.proj / "note.txt").write_text("FROM_PROJECT\n", encoding="utf-8")
    (env.proj / "sub" / "child.txt").write_text("FROM_PROJECT_SUB\n", encoding="utf-8")
    (ambient_dir / "note.txt").write_text("FROM_AMBIENT\n", encoding="utf-8")
    (other_cwd / "note.txt").write_text("FROM_OTHER_CWD\n", encoding="utf-8")
    monkeypatch.setenv("TERMINAL_CWD", str(ambient_dir))
    monkeypatch.chdir(other_cwd)

    parent = _OperatorAgent("sess-ambcwd")
    review = _ReviewAgent("sess-ambcwd", parent=parent, review_tools=frozenset({"read_file", "search_files"}))
    with _review_lease_ctx(review, cwd=env.proj) as lease:
        r_rel = json.loads(dmt.invoke_session_tool("read_file", {"path": "note.txt"}, lease))
        assert "FROM_PROJECT" in json.dumps(r_rel)
        assert "FROM_AMBIENT" not in json.dumps(r_rel)

        s_dot = json.loads(dmt.invoke_session_tool("search_files", {"pattern": "FROM_", "path": "."}, lease))
        assert "FROM_PROJECT" in json.dumps(s_dot)
        assert "FROM_AMBIENT" not in json.dumps(s_dot)

        s_omit = json.loads(dmt.invoke_session_tool("search_files", {"pattern": "FROM_"}, lease))
        assert "FROM_PROJECT" in json.dumps(s_omit)
        assert "FROM_AMBIENT" not in json.dumps(s_omit)

        s_sub = json.loads(dmt.invoke_session_tool("search_files", {"pattern": "FROM_", "path": "sub"}, lease))
        assert "FROM_PROJECT_SUB" in json.dumps(s_sub)
        assert "FROM_AMBIENT" not in json.dumps(s_sub)

        # Absolute paths still follow normal rules.
        r_abs = json.loads(dmt.invoke_session_tool("read_file", {"path": str(ambient_dir / "note.txt")}, lease))
        assert "FROM_AMBIENT" in json.dumps(r_abs)


def test_per_agent_memory_target_flags_enforced_in_schema_and_dispatch(isolated_review_env):
    """R2 B2: per-agent _memory_enabled/_user_profile_enabled bind both schema enum and actual writes."""
    from agent.transports import background_review_mcp as brm
    from tools.memory_tool import _memory_surface_flags

    env = isolated_review_env
    (env.home / "config.yaml").write_text(
        "skills:\n  project_discovery: true\n"
        "memory:\n  memory_enabled: true\n  user_profile_enabled: true\n",
        encoding="utf-8",
    )
    _clear_skill_caches()

    # Case 1: memory=True, user=False on agent while config enables both.
    parent = _OperatorAgent("sess-m-only")
    review = _ReviewAgent("sess-m-only", parent=parent, review_tools=frozenset({"memory"}))
    review._memory_enabled = True
    review._user_profile_enabled = False
    assert uds.acquire_listener() is True
    secret = uds.register_child(review)
    try:
        with _review_lease_ctx(review, cwd=env.proj) as lease:
            sentinel = (False, True)
            tok = _memory_surface_flags.set(sentinel)
            try:
                hello_ok = _raw_uds_hello(
                    uds.bridge_path(),
                    {"type": "hello", "bootstrap": secret, "pid": os.getpid(), "background_review": True},
                )
                mem_spec = hello_ok["background_review_tool_specs"][0]
                assert mem_spec["parameters"]["properties"]["target"]["enum"] == ["memory"]
                # Verify schema builder did not pollute caller's ContextVar.
                specs = brm.background_review_tool_specs(frozenset({"memory"}), agent=review)
                assert specs[0]["parameters"]["properties"]["target"]["enum"] == ["memory"]
                assert _memory_surface_flags.get() == sentinel
            finally:
                _memory_surface_flags.reset(tok)

            # Direct write to disabled 'user' target refused without writing disk.
            bad_user = json.loads(dmt.invoke_session_tool(
                "memory",
                {"target": "user", "operations": [{"action": "add", "content": "LEAK"}]},
                lease,
            ))
            assert bad_user["error"] == "caller_forbidden"
            assert not (env.memories / "USER.md").exists()

            # Socket write to disabled 'user' target refused too.
            _h, reply = _raw_uds_call(
                uds.bridge_path(),
                {"type": "hello", "bootstrap": secret, "pid": os.getpid(), "background_review": True},
                "memory",
                {"target": "user", "operations": [{"action": "add", "content": "LEAK_UDS"}]},
                lease_token=lease.token,
            )
            assert json.loads(reply["text"])["error"] == "caller_forbidden"
            assert not (env.memories / "USER.md").exists()

            # Nested op target='user' inside target='memory' batch refused.
            bad_nested = json.loads(dmt.invoke_session_tool(
                "memory",
                {"target": "memory", "operations": [{"action": "add", "target": "user", "content": "LEAK"}]},
                lease,
            ))
            assert bad_nested.get("error") in {"caller_forbidden", "invalid_arguments"}
            assert not (env.memories / "USER.md").exists()

            # Unattended remove on disabled target refused without staging.
            bad_rm = json.loads(dmt.invoke_session_tool(
                "memory",
                {"target": "user", "operations": [{"action": "remove", "old_text": "anything"}]},
                lease,
            ))
            assert bad_rm["error"] == "caller_forbidden"
            assert not bad_rm.get("staged")

            # Omitted / malformed targets and operations refused cleanly.
            for bad_args in (
                {"operations": [{"action": "add", "content": "x"}]},
                {"target": "", "operations": [{"action": "add", "content": "x"}]},
                {"target": 123, "operations": [{"action": "add", "content": "x"}]},
                {"target": "bogus", "operations": [{"action": "add", "content": "x"}]},
                {"target": "memory", "operations": "not-a-list"},
            ):
                res = json.loads(dmt.invoke_session_tool("memory", bad_args, lease))
                assert res.get("error") in {"invalid_arguments", "caller_forbidden"}, (bad_args, res)

            # Positive control: enabled 'memory' target still writes.
            ok_mem = json.loads(dmt.invoke_session_tool(
                "memory",
                {"target": "memory", "operations": [{"action": "add", "content": "ALLOWED_MEMORY"}]},
                lease,
            ))
            assert ok_mem.get("success") is True, ok_mem
            assert "ALLOWED_MEMORY" in (env.memories / "MEMORY.md").read_text(encoding="utf-8")
    finally:
        uds.unregister_child(review)

    # Case 2: Inverse (memory=False, user=True on agent while config enables both).
    parent2 = _OperatorAgent("sess-u-only")
    review2 = _ReviewAgent("sess-u-only", parent=parent2, review_tools=frozenset({"memory"}))
    review2._memory_enabled = False
    review2._user_profile_enabled = True
    secret2 = uds.register_child(review2)
    try:
        with _review_lease_ctx(review2, cwd=env.proj) as lease2:
            hello_ok2 = _raw_uds_hello(
                uds.bridge_path(),
                {"type": "hello", "bootstrap": secret2, "pid": os.getpid(), "background_review": True},
            )
            assert hello_ok2["background_review_tool_specs"][0]["parameters"]["properties"]["target"]["enum"] == ["user"]
            refused_mem = json.loads(dmt.invoke_session_tool(
                "memory",
                {"target": "memory", "operations": [{"action": "add", "content": "NOPE"}]},
                lease2,
            ))
            assert refused_mem["error"] == "caller_forbidden"
            ok_user = json.loads(dmt.invoke_session_tool(
                "memory",
                {"target": "user", "operations": [{"action": "add", "content": "ALLOWED_USER"}]},
                lease2,
            ))
            assert ok_user.get("success") is True, ok_user
            assert "ALLOWED_USER" in (env.memories / "USER.md").read_text(encoding="utf-8")
    finally:
        uds.unregister_child(review2)

    # Case 3: Both disabled on agent while config enables both -> omitted & refused.
    parent3 = _OperatorAgent("sess-none")
    review3 = _ReviewAgent("sess-none", parent=parent3, review_tools=frozenset({"skill_view", "memory"}))
    review3._memory_enabled = False
    review3._user_profile_enabled = False
    secret3 = uds.register_child(review3)
    try:
        with _review_lease_ctx(review3, cwd=env.proj) as lease3:
            hello_ok3 = _raw_uds_hello(
                uds.bridge_path(),
                {"type": "hello", "bootstrap": secret3, "pid": os.getpid(), "background_review": True},
            )
            assert hello_ok3["background_review_tools"] == ["skill_view"]
            refused3 = json.loads(dmt.invoke_session_tool(
                "memory",
                {"target": "memory", "operations": [{"action": "add", "content": "NOPE"}]},
                lease3,
            ))
            assert refused3["error"] == "caller_forbidden"
    finally:
        uds.unregister_child(review3)


def test_unregister_child_reaps_worker_and_releases_agent_while_sibling_lives(isolated_review_env):
    """R2 B3: repeated review unregisters reclaim workers/agents while listener and sibling live."""
    import gc
    import socket
    import weakref

    env = isolated_review_env
    sibling = _OperatorAgent("sess-sibling")
    assert uds.acquire_listener() is True
    sib_secret = uds.register_child(sibling)
    try:
        # Keep sibling active over UDS throughout repeated review cycles.
        sib_hello = _raw_uds_hello(
            uds.bridge_path(),
            {"type": "hello", "bootstrap": sib_secret, "pid": os.getpid()},
        )
        assert sib_hello.get("server_id")
        sib_worker = uds._workers.get(id(sibling))
        assert sib_worker is not None and sib_worker.thread.is_alive()

        for i in range(3):
            parent = _OperatorAgent(f"sess-gc-{i}")
            review = _ReviewAgent(f"sess-gc-{i}", parent=parent, review_tools=frozenset({"skills_list"}))
            review_id = id(review)
            review_ref = weakref.ref(review)
            secret = uds.register_child(review)
            with _review_lease_ctx(review, cwd=env.proj):
                # Hold a raw connection open so we can also test stale enqueue after unregister.
                sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                sock.settimeout(2.0)
                sock.connect(str(uds.bridge_path()))
                try:
                    sock.sendall((json.dumps({
                        "type": "hello", "bootstrap": secret, "pid": os.getpid(), "background_review": True,
                    }) + "\n").encode("utf-8"))
                    buf = b""
                    while b"\n" not in buf:
                        buf += sock.recv(65536)
                    hello_ok = json.loads(buf.split(b"\n", 1)[0].decode("utf-8"))
                    assert hello_ok["background_review_tools"] == ["skills_list"]
                    worker = uds._workers.get(review_id)
                    assert worker is not None and worker.thread.is_alive()

                    uds.unregister_child(review)
                    assert review_id not in uds._workers
                    deadline = time.monotonic() + 2.0
                    while worker.thread.is_alive() and time.monotonic() < deadline:
                        time.sleep(0.01)
                    assert not worker.thread.is_alive()

                    # Stale enqueue on open conn must NOT recreate a worker.
                    sock.sendall((json.dumps({
                        "type": "tool_call", "id": "stale", "name": "skills_list",
                        "arguments": {}, "lease": hello_ok.get("lease"),
                    }) + "\n").encode("utf-8"))
                    rest = buf.split(b"\n", 1)[1]
                    while b"\n" not in rest:
                        chunk = sock.recv(65536)
                        if not chunk:
                            break
                        rest += chunk
                    reply = json.loads(rest.split(b"\n", 1)[0].decode("utf-8"))
                    assert reply["type"] == "error" and reply["code"] == "lease_revoked"
                    assert review_id not in uds._workers

                    # Stale _hello after unregister must also NOT recreate a worker.
                    stale_hello = _raw_uds_hello(
                        uds.bridge_path(),
                        {"type": "hello", "bootstrap": secret, "pid": os.getpid(), "background_review": True},
                    )
                    assert stale_hello["type"] == "error" and stale_hello["code"] == "bootstrap_rejected"
                    assert review_id not in uds._workers
                finally:
                    sock.close()
            del worker, review, parent
            gc.collect()
            assert review_ref() is None

        # Queued item on an unregistered worker is drained and rejected without recreating a worker.
        queued_agent = _ReviewAgent("sess-queued", parent=_OperatorAgent("sess-queued"), review_tools=frozenset({"skills_list"}))
        queued_id = id(queued_agent)
        uds.register_child(queued_agent)
        w_q = uds._ensure_worker(queued_agent, require_registered=True)
        assert w_q is not None
        # Fill queue deterministically on a paused worker to verify unregister drains & replies lease_revoked.
        class _FakeConn:
            def __init__(self, target):
                self._target = target
                self.closed = False
                self.pending = None
                self.outbox = __import__("queue").Queue(maxsize=4)
                self.unregistered = False
            def agent(self):
                return self._target

        fake_conn = _FakeConn(queued_agent)
        q_item = {"conn": fake_conn, "id": "q1", "cancel": threading.Event(), "commit_lock": threading.Lock()}
        paused = threading.Event()
        release_pause = threading.Event()
        orig_run_call = uds._run_call

        def _hold_first(agent, item):
            if item.get("id") == "hold":
                paused.set()
                release_pause.wait(2.0)
                return
            orig_run_call(agent, item)

        uds._run_call = _hold_first
        try:
            w_q.queue.put_nowait({"conn": fake_conn, "id": "hold", "cancel": threading.Event(), "commit_lock": threading.Lock()})
            assert paused.wait(1.0)
            w_q.queue.put_nowait(q_item)
            uds.unregister_child(queued_agent)
            assert queued_id not in uds._workers
            assert q_item["cancel"].is_set() is True
            drained_frame = json.loads(fake_conn.outbox.get(timeout=1.0).decode("utf-8"))
            assert drained_frame["type"] == "error" and drained_frame["code"] == "lease_revoked"
        finally:
            release_pause.set()
            uds._run_call = orig_run_call
        deadline = time.monotonic() + 2.0
        while w_q.thread.is_alive() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert not w_q.thread.is_alive()
        del w_q, queued_agent

        # Sibling worker is untouched and alive.
        assert uds._workers.get(id(sibling)) is sib_worker
        assert sib_worker.thread.is_alive()
    finally:
        uds.unregister_child(sibling)


def test_review_local_timeout_sends_tool_cancel_over_uds(isolated_review_env, monkeypatch):
    """R2 N2: local client timeout on a review call sends tool_cancel so the host stops running."""
    import agent.transports.background_review_mcp as brm

    env = isolated_review_env
    parent = _OperatorAgent("sess-ltimeout")
    review = _ReviewAgent("sess-ltimeout", parent=parent, review_tools=frozenset({"skills_list"}))
    saw_cancel = threading.Event()
    orig_invoke = brm.invoke_background_review_tool

    def _slow_invoke(name, arguments, lease, *, expected_home_key=None):
        from tools.context import call_cancel_requested

        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            if call_cancel_requested():
                saw_cancel.set()
                return json.dumps({"cancelled": True})
            time.sleep(0.01)
        return json.dumps({"cancelled": False})

    monkeypatch.setattr(brm, "invoke_background_review_tool", _slow_invoke)
    assert uds.acquire_listener() is True
    secret = uds.register_child(review)
    try:
        with _review_lease_ctx(review, cwd=env.proj):
            monkeypatch.setenv("HERMES_DELEGATED_MCP_SOCKET", str(uds.bridge_path()))
            monkeypatch.setenv("HERMES_DELEGATED_MCP_BOOTSTRAP", secret)
            client = uds.StdioBridgeClient()
            assert client.connect(uds.LIST_CONNECT_BUDGET_S, background_review=True) is True
            try:
                res = json.loads(client.tool_call("skills_list", {}, timeout=0.05, cancel_on_timeout=True))
                assert res["error"] == "tool_timeout"
                assert saw_cancel.wait(1.5) is True
            finally:
                client.close()
    finally:
        monkeypatch.setattr(brm, "invoke_background_review_tool", orig_invoke)
        uds.unregister_child(review)


def _read_frames(sock, buf: bytes, count: int, timeout: float = 1.5) -> tuple[list[dict], bytes]:
    frames: list[dict] = []
    deadline = time.monotonic() + timeout
    while len(frames) < count:
        while b"\n" in buf:
            line, buf = buf.split(b"\n", 1)
            if line:
                frames.append(json.loads(line.decode("utf-8")))
            if len(frames) == count:
                return frames, buf
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        sock.settimeout(remaining)
        try:
            chunk = sock.recv(65536)
        except TimeoutError:
            break
        if not chunk:
            break
        buf += chunk
    return frames, buf


@pytest.mark.parametrize("is_review", [True, False])
def test_idle_enqueue_racing_unregister_never_loses_reply(isolated_review_env, monkeypatch, is_review):
    """R3 B1 (idle, Probes 1A/1B): put_nowait racing unregister_child must reply lease_revoked, never drop."""
    import socket

    env = isolated_review_env
    sibling = _OperatorAgent(f"sess-sib-idle-{is_review}")
    agent = (
        _ReviewAgent(f"sess-race-idle-{is_review}", parent=_OperatorAgent(f"sess-race-idle-{is_review}"), review_tools=frozenset({"skills_list"}))
        if is_review else _OperatorAgent(f"sess-race-idle-{is_review}")
    )
    tool_ran = threading.Event()
    if is_review:
        import agent.transports.background_review_mcp as brm

        monkeypatch.setattr(brm, "invoke_background_review_tool", lambda *a, **kw: (tool_ran.set(), "{}")[1])
    else:
        monkeypatch.setattr(uds, "_invoke_session_tool", lambda *a, **kw: (tool_ran.set(), "{}")[1])

    assert uds.acquire_listener() is True
    sib_secret = uds.register_child(sibling)
    secret = uds.register_child(agent)
    try:
        sib_hello = _raw_uds_hello(uds.bridge_path(), {"type": "hello", "bootstrap": sib_secret, "pid": os.getpid()})
        assert sib_hello.get("server_id")

        with _review_lease_ctx(agent, cwd=env.proj, origin=BACKGROUND_REVIEW if is_review else "assistant_tool") as lease:
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            sock.settimeout(2.0)
            sock.connect(str(uds.bridge_path()))
            try:
                hello_frame = {"type": "hello", "bootstrap": secret, "pid": os.getpid()}
                if is_review:
                    hello_frame["background_review"] = True
                sock.sendall((json.dumps(hello_frame) + "\n").encode("utf-8"))
                [_hello_ok], buf = _read_frames(sock, b"", 1, timeout=2.0)
                worker = uds._workers[id(agent)]
                unreg_started, unreg_done = threading.Event(), threading.Event()
                unreg_thread = threading.Thread(target=lambda: (unreg_started.set(), uds.unregister_child(agent), unreg_done.set()))
                orig_run_call = uds._run_call

                def _gated_run_call(call_agent, item):
                    if call_agent is agent:
                        assert unreg_done.wait(2.0), "unregister_child did not complete before dispatch"
                    return orig_run_call(call_agent, item)

                monkeypatch.setattr(uds, "_run_call", _gated_run_call)
                orig_put, triggered = worker.queue.put_nowait, False

                def _racy_put(item):
                    nonlocal triggered
                    if not triggered and isinstance(item, dict):
                        triggered = True
                        unreg_thread.start()
                        assert unreg_started.wait(2.0), "unregister thread did not start"
                        assert not unreg_done.is_set(), "unregister_child bypassed _state while enqueueing"
                    return orig_put(item)

                worker.queue.put_nowait = _racy_put
                sock.sendall((json.dumps({
                    "type": "tool_call", "id": "c-idle",
                    "name": "skills_list" if is_review else "todo_list",
                    "arguments": {}, "lease": lease.token,
                }) + "\n").encode("utf-8"))

                frames, buf = _read_frames(sock, buf, 1, timeout=1.5)
                assert unreg_done.wait(2.0), "unregister_child did not complete"
                unreg_thread.join(timeout=1.0)
                assert len(frames) == 1, f"expected 1 reply frame, got {frames!r}"
                assert frames[0]["type"] == "error" and frames[0]["code"] == "lease_revoked"
                # Ensure no duplicate frame follows.
                extra, _ = _read_frames(sock, buf, 1, timeout=0.15)
                assert extra == []
                assert not tool_ran.is_set()
                assert not any(isinstance(entry, dict) for entry in list(worker.queue.queue))
                assert id(agent) not in uds._workers
                deadline = time.monotonic() + 2.0
                while worker.thread.is_alive() and time.monotonic() < deadline:
                    time.sleep(0.01)
                assert not worker.thread.is_alive()
            finally:
                sock.close()

        # Sibling stays healthy.
        sib_w = uds._workers.get(id(sibling))
        assert sib_w is not None and sib_w.thread.is_alive()
    finally:
        uds.unregister_child(agent)
        uds.unregister_child(sibling)


@pytest.mark.parametrize("is_review", [True, False])
def test_busy_drain_vs_put_racing_unregister_never_loses_reply(isolated_review_env, monkeypatch, is_review):
    """R3 B1 (busy, Probe 1C): second call landing between drain and sentinel must receive lease_revoked."""
    import socket

    env = isolated_review_env
    agent = (
        _ReviewAgent(f"sess-race-busy-{is_review}", parent=_OperatorAgent(f"sess-race-busy-{is_review}"), review_tools=frozenset({"skills_list"}))
        if is_review else _OperatorAgent(f"sess-race-busy-{is_review}")
    )
    in_first = threading.Event()
    saw_cancel = threading.Event()
    second_ran = threading.Event()

    def _stub(name, arguments, lease, **kw):
        from tools.context import call_cancel_requested

        if not in_first.is_set():
            in_first.set()
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                if call_cancel_requested():
                    saw_cancel.set()
                    return json.dumps({"cancelled": True})
                time.sleep(0.01)
            return json.dumps({"cancelled": False})
        second_ran.set()
        return json.dumps({"second": True})

    if is_review:
        import agent.transports.background_review_mcp as brm

        monkeypatch.setattr(brm, "invoke_background_review_tool", _stub)
    else:
        monkeypatch.setattr(uds, "_invoke_session_tool", lambda lease, name, arguments, *a: _stub(name, arguments, lease))

    assert uds.acquire_listener() is True
    secret = uds.register_child(agent)
    try:
        with _review_lease_ctx(agent, cwd=env.proj, origin=BACKGROUND_REVIEW if is_review else "assistant_tool") as lease:
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            sock.settimeout(2.0)
            sock.connect(str(uds.bridge_path()))
            try:
                hello_frame = {"type": "hello", "bootstrap": secret, "pid": os.getpid()}
                if is_review:
                    hello_frame["background_review"] = True
                sock.sendall((json.dumps(hello_frame) + "\n").encode("utf-8"))
                [_hello_ok], buf = _read_frames(sock, b"", 1, timeout=2.0)
                worker = uds._workers[id(agent)]

                sock.sendall((json.dumps({
                    "type": "tool_call", "id": "hold-c",
                    "name": "skills_list" if is_review else "todo_list",
                    "arguments": {}, "lease": lease.token,
                }) + "\n").encode("utf-8"))
                assert in_first.wait(2.0)

                orig_get = worker.queue.get_nowait
                second_sent = threading.Event()
                second_item = {
                    "conn": next(c for c in uds._conns if c.agent() is agent),
                    "id": "second-c",
                    "name": "skills_list" if is_review else "todo_list",
                    "arguments": {},
                    "lease": lease.token,
                    "cancel": threading.Event(),
                    "commit_lock": threading.Lock(),
                    "committed": False,
                    "aborted": False,
                    "deadline_monotonic": time.monotonic() + 5.0,
                    "done": False,
                }
                put_done = threading.Event()
                put_thread = threading.Thread(target=lambda: (
                    uds._enqueue_call(
                        second_item["conn"],
                        {
                            "type": "tool_call", "id": "second-c",
                            "name": second_item["name"], "arguments": {}, "lease": lease.token,
                        },
                    ),
                    put_done.set(),
                ))

                def _racy_get():
                    try:
                        return orig_get()
                    finally:
                        if not second_sent.is_set():
                            second_sent.set()
                            put_thread.start()
                            put_done.wait(timeout=0.08)

                worker.queue.get_nowait = _racy_get
                uds.unregister_child(agent)
                put_thread.join(timeout=2.0)
                assert not put_thread.is_alive()

                frames, buf = _read_frames(sock, buf, 2, timeout=2.0)
                by_id = {f["id"]: f for f in frames}
                assert set(by_id) == {"hold-c", "second-c"}, f"got frames: {frames!r}"
                assert by_id["second-c"]["type"] == "error" and by_id["second-c"]["code"] == "lease_revoked"
                assert by_id["hold-c"]["type"] == "tool_result" and by_id["hold-c"]["text"] == "tool_timeout"
                assert saw_cancel.is_set() is True
                assert not second_ran.is_set()
                assert not any(isinstance(entry, dict) for entry in list(worker.queue.queue))
                assert id(agent) not in uds._workers
                deadline = time.monotonic() + 2.0
                while worker.thread.is_alive() and time.monotonic() < deadline:
                    time.sleep(0.01)
                assert not worker.thread.is_alive()
            finally:
                sock.close()
    finally:
        uds.unregister_child(agent)


def test_unregister_between_validate_and_track_refuses_before_execution(isolated_review_env, monkeypatch):
    """R3 N1: popped item unregistered before _track_call must refuse lease_revoked without running tool."""
    import socket
    import agent.transports.background_review_mcp as brm

    env = isolated_review_env
    agent = _ReviewAgent("sess-val-track", parent=_OperatorAgent("sess-val-track"), review_tools=frozenset({"skills_list"}))
    tool_ran = threading.Event()
    monkeypatch.setattr(brm, "invoke_background_review_tool", lambda *a, **kw: (tool_ran.set(), "{}")[1])

    orig_track = uds._track_call
    triggered = False

    def _racy_track(conn, item):
        nonlocal triggered
        if not triggered and item.get("id") == "vt-1":
            triggered = True
            # Unregister BEFORE lease is revoked!
            uds.unregister_child(agent)
        return orig_track(conn, item)

    monkeypatch.setattr(uds, "_track_call", _racy_track)
    assert uds.acquire_listener() is True
    secret = uds.register_child(agent)
    try:
        with _review_lease_ctx(agent, cwd=env.proj) as lease:
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            sock.settimeout(2.0)
            sock.connect(str(uds.bridge_path()))
            try:
                sock.sendall((json.dumps({
                    "type": "hello", "bootstrap": secret, "pid": os.getpid(), "background_review": True,
                }) + "\n").encode("utf-8"))
                [_hello_ok], buf = _read_frames(sock, b"", 1, timeout=2.0)
                sock.sendall((json.dumps({
                    "type": "tool_call", "id": "vt-1", "name": "skills_list",
                    "arguments": {}, "lease": lease.token,
                }) + "\n").encode("utf-8"))
                frames, _ = _read_frames(sock, buf, 1, timeout=2.0)
                assert len(frames) == 1
                assert frames[0]["type"] == "error" and frames[0]["code"] == "lease_revoked"
                assert not tool_ran.is_set()
                assert id(agent) not in uds._workers
            finally:
                sock.close()
    finally:
        uds.unregister_child(agent)


def test_committed_result_preserved_when_unregister_races_return(isolated_review_env, monkeypatch):
    """Committed in-flight call still delivers its result when unregister_child runs after claim_call_commit."""
    import socket
    import agent.transports.background_review_mcp as brm

    env = isolated_review_env
    agent = _ReviewAgent("sess-commit", parent=_OperatorAgent("sess-commit"), review_tools=frozenset({"skills_list"}))
    committed = threading.Event()
    finish = threading.Event()

    def _committing_invoke(name, arguments, lease, **kw):
        from tools.context import claim_call_commit

        assert claim_call_commit() is True
        committed.set()
        assert finish.wait(2.0)
        return json.dumps({"committed_ok": True})

    monkeypatch.setattr(brm, "invoke_background_review_tool", _committing_invoke)
    assert uds.acquire_listener() is True
    secret = uds.register_child(agent)
    try:
        with _review_lease_ctx(agent, cwd=env.proj) as lease:
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            sock.settimeout(2.0)
            sock.connect(str(uds.bridge_path()))
            try:
                sock.sendall((json.dumps({
                    "type": "hello", "bootstrap": secret, "pid": os.getpid(), "background_review": True,
                }) + "\n").encode("utf-8"))
                [_hello_ok], buf = _read_frames(sock, b"", 1, timeout=2.0)
                sock.sendall((json.dumps({
                    "type": "tool_call", "id": "cm-1", "name": "skills_list",
                    "arguments": {}, "lease": lease.token,
                }) + "\n").encode("utf-8"))
                assert committed.wait(2.0)
                uds.unregister_child(agent)
                finish.set()
                frames, _ = _read_frames(sock, buf, 1, timeout=2.0)
                assert len(frames) == 1
                assert frames[0]["type"] == "tool_result" and frames[0]["ok"] is True
                assert json.loads(frames[0]["text"]) == {"committed_ok": True}
                assert id(agent) not in uds._workers
            finally:
                sock.close()
    finally:
        finish.set()
        uds.unregister_child(agent)
