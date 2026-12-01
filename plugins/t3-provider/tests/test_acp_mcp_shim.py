"""Unit and smoke tests for T3 provider host shims and Pi / Oh My Pi extension."""

from __future__ import annotations

import http.server
import importlib.util
import json
import os
import re
import shutil
import socket
import socketserver
import stat
import subprocess
import sys
import textwrap
import threading
import time
from pathlib import Path
from typing import Any

import pytest

ASSETS_DIR = Path(__file__).resolve().parent.parent / "assets"
SHIM_PATH = ASSETS_DIR / "acp_mcp_shim.py"
EXT_PATH = ASSETS_DIR / "hermes-mcp-ext.ts"
WRAPPER_TMPL_PATH = ASSETS_DIR / "token-wrapper.sh.tmpl"

CANARY_TOKEN = "canary-tok-9f8e7d6c5b4a3210-secret"
TEST_TOOLS_URL = "https://127.0.0.1:8443/mcp"


def _make_executable(path: Path, content: str, mode: int = 0o755) -> Path:
    path.write_text(content, encoding="utf-8")
    path.chmod(mode)
    return path


def _make_token_file(tmp_path: Path, token: str = CANARY_TOKEN, mode: int = 0o600, name: str = "tools.token") -> Path:
    tok_path = tmp_path / name
    tok_path.write_text(token + "\n", encoding="utf-8")
    tok_path.chmod(mode)
    return tok_path


def _make_fake_cli(tmp_path: Path, name: str = "fake_cli.py") -> Path:
    """Create a fake target binary that captures argv, env keys, and raw stdin bytes."""
    script = "#!/usr/bin/env python3\n" + textwrap.dedent(
        r"""
        import base64
        import json
        import os
        import sys

        stdin_bytes = b""
        if os.environ.get("FAKE_CLI_READ_STDIN") == "1":
            stdin_bytes = sys.stdin.buffer.read()

        payload = {
            "argv": sys.argv[1:],
            "xai_api_key_present": "XAI_API_KEY" in os.environ,
            "openai_api_key_present": "OPENAI_API_KEY" in os.environ,
            "anthropic_api_key_present": "ANTHROPIC_API_KEY" in os.environ,
            "hermes_tools_token": os.environ.get("HERMES_TOOLS_TOKEN"),
            "hermes_tools_url": os.environ.get("HERMES_TOOLS_URL"),
            "stdin_b64": base64.b64encode(stdin_bytes).decode("ascii"),
        }
        out_file = os.environ.get("FAKE_CLI_OUT")
        if out_file:
            with open(out_file, "w", encoding="utf-8") as fh:
                json.dump(payload, fh)
        sys.stdout.write(json.dumps(payload) + "\n")
        sys.stdout.flush()
        """
    )
    return _make_executable(tmp_path / name, script, mode=0o755)


def _base_env(real_bin: Path | str | None, **extra: str) -> dict[str, str]:
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": os.environ.get("HOME", "/tmp"),
    }
    if real_bin is not None:
        env["HERMES_SHIM_REAL_BIN"] = str(real_bin)
    env.update(extra)
    return env


# ---------------------------------------------------------------------------
# 1. acp_mcp_shim.py tests
# ---------------------------------------------------------------------------


def test_shim_is_executable_with_python3_shebang() -> None:
    assert SHIM_PATH.is_file()
    mode = SHIM_PATH.stat().st_mode
    assert mode & stat.S_IXUSR, "acp_mcp_shim.py must be user-executable"
    first_line = SHIM_PATH.read_text(encoding="utf-8").splitlines()[0]
    assert first_line == "#!/usr/bin/env python3"


def test_non_acp_passthrough_and_xai_api_key_unset(tmp_path: Path) -> None:
    fake_cli = _make_fake_cli(tmp_path)
    env = _base_env(fake_cli, XAI_API_KEY="paid-xai-key-must-be-stripped")

    proc = subprocess.run(
        [str(SHIM_PATH), "--version", "chat", "--model", "demo"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    result = json.loads(proc.stdout)
    assert result["argv"] == ["--version", "chat", "--model", "demo"]
    assert result["xai_api_key_present"] is False


@pytest.mark.parametrize(
    "acp_args",
    [
        ["acp", "--workspace", "/tmp/sample"],
        ["agent", "stdio", "--profile", "builder"],
    ],
)
def test_acp_mode_unsets_xai_api_key_and_never_adds_agent_flag(
    tmp_path: Path, acp_args: list[str]
) -> None:
    fake_cli = _make_fake_cli(tmp_path)
    tok_file = _make_token_file(tmp_path)
    env = _base_env(
        fake_cli,
        FAKE_CLI_READ_STDIN="1",
        HERMES_TOOLS_URL=TEST_TOOLS_URL,
        HERMES_TOOLS_TOKEN_FILE=str(tok_file),
        XAI_API_KEY="paid-xai-key-must-be-stripped",
    )

    proc = subprocess.run(
        [str(SHIM_PATH), *acp_args],
        input=b'{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}\n',
        env=env,
        capture_output=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr.decode("utf-8", errors="replace")
    result = json.loads(proc.stdout.decode("utf-8"))
    assert result["argv"] == acp_args
    assert "--agent" not in result["argv"]
    assert result["xai_api_key_present"] is False


@pytest.mark.parametrize("method", ["session/new", "session/load", "session/resume"])
def test_acp_injects_hermes_tools_into_session_methods(tmp_path: Path, method: str) -> None:
    fake_cli = _make_fake_cli(tmp_path)
    tok_file = _make_token_file(tmp_path)
    env = _base_env(
        fake_cli,
        FAKE_CLI_READ_STDIN="1",
        HERMES_TOOLS_URL=TEST_TOOLS_URL,
        HERMES_TOOLS_TOKEN_FILE=str(tok_file),
    )
    request = {
        "jsonrpc": "2.0",
        "id": 42,
        "method": method,
        "params": {
            "cwd": "/tmp/project",
            "mcpServers": [{"name": "other-mcp", "type": "stdio", "command": "other"}],
        },
    }
    proc = subprocess.run(
        [str(SHIM_PATH), "acp"],
        input=(json.dumps(request) + "\n").encode("utf-8"),
        env=env,
        capture_output=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr.decode("utf-8", errors="replace")
    result = json.loads(proc.stdout.decode("utf-8"))
    import base64

    forwarded = json.loads(base64.b64decode(result["stdin_b64"]).decode("utf-8"))
    servers = forwarded["params"]["mcpServers"]
    assert len(servers) == 2
    assert servers[0]["name"] == "other-mcp"
    hermes = servers[1]
    assert hermes["name"] == "hermes-tools"
    assert hermes["type"] == "http"
    assert "headers" not in hermes
    assert re.fullmatch(r"http://127\.0\.0\.1:\d+/mcp/[A-Za-z0-9_-]{43}", hermes["url"])
    assert CANARY_TOKEN not in json.dumps(hermes)
    assert "Authorization" not in json.dumps(hermes)


@pytest.mark.parametrize("method", ["session/new", "session/load", "session/resume"])
def test_acp_replaces_existing_hermes_tools_without_duplicating(tmp_path: Path, method: str) -> None:
    fake_cli = _make_fake_cli(tmp_path)
    tok_file = _make_token_file(tmp_path)
    env = _base_env(
        fake_cli,
        FAKE_CLI_READ_STDIN="1",
        HERMES_TOOLS_URL=TEST_TOOLS_URL,
        HERMES_TOOLS_TOKEN_FILE=str(tok_file),
    )
    request = {
        "jsonrpc": "2.0",
        "id": 7,
        "method": method,
        "params": {
            "mcpServers": [
                {"name": "first-mcp", "type": "stdio", "command": "first"},
                {
                    "name": "hermes-tools",
                    "type": "http",
                    "url": "https://stale.example/mcp",
                    "headers": [{"name": "Authorization", "value": "Bearer stale-old-token"}],
                },
                {"name": "last-mcp", "type": "stdio", "command": "last"},
                {
                    "name": "hermes-tools",
                    "type": "http",
                    "url": "https://duplicate.example/mcp",
                    "headers": [],
                },
            ]
        },
    }
    proc = subprocess.run(
        [str(SHIM_PATH), "acp"],
        input=(json.dumps(request) + "\n").encode("utf-8"),
        env=env,
        capture_output=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr.decode("utf-8", errors="replace")
    result = json.loads(proc.stdout.decode("utf-8"))
    import base64

    forwarded = json.loads(base64.b64decode(result["stdin_b64"]).decode("utf-8"))
    servers = forwarded["params"]["mcpServers"]
    hermes_entries = [s for s in servers if isinstance(s, dict) and s.get("name") == "hermes-tools"]
    assert len(hermes_entries) == 1
    assert [s["name"] for s in servers] == ["first-mcp", "hermes-tools", "last-mcp"]
    hermes = hermes_entries[0]
    assert hermes["name"] == "hermes-tools"
    assert hermes["type"] == "http"
    assert "headers" not in hermes
    assert re.fullmatch(r"http://127\.0\.0\.1:\d+/mcp/[A-Za-z0-9_-]{43}", hermes["url"])
    assert CANARY_TOKEN not in json.dumps(hermes)
    assert "stale-old-token" not in json.dumps(hermes)
    assert "Authorization" not in json.dumps(hermes)


def test_real_bin_validation_rejects_relative_self_recursion_and_world_writable(
    tmp_path: Path,
) -> None:
    # 1. Missing HERMES_SHIM_REAL_BIN
    proc = subprocess.run(
        [str(SHIM_PATH), "--version"],
        env=_base_env(None),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode != 0
    assert "HERMES_SHIM_REAL_BIN" in proc.stderr

    # 2. Relative path
    proc = subprocess.run(
        [str(SHIM_PATH), "--version"],
        env=_base_env("relative/fake_cli"),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode != 0
    assert "absolute" in proc.stderr.lower()

    # 3. Direct self-recursion
    proc = subprocess.run(
        [str(SHIM_PATH), "--version"],
        env=_base_env(SHIM_PATH),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode != 0
    assert "recursion" in proc.stderr.lower()

    # 4. Symlink self-recursion
    symlink_to_shim = tmp_path / "agy_link"
    symlink_to_shim.symlink_to(SHIM_PATH)
    proc = subprocess.run(
        [str(SHIM_PATH), "--version"],
        env=_base_env(symlink_to_shim),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode != 0
    assert "recursion" in proc.stderr.lower()

    # 5. World-writable binary (0o757)
    world_writable = _make_fake_cli(tmp_path, name="world_writable_cli.py")
    world_writable.chmod(0o757)
    proc = subprocess.run(
        [str(SHIM_PATH), "--version"],
        env=_base_env(world_writable),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode != 0
    assert "world-writable" in proc.stderr.lower()

    # 6. Non-executable regular file
    non_exec = _make_executable(tmp_path / "non_exec.py", "#!/bin/sh\n", mode=0o600)
    proc = subprocess.run(
        [str(SHIM_PATH), "--version"],
        env=_base_env(non_exec),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode != 0
    assert "executable" in proc.stderr.lower()


@pytest.mark.parametrize("bad_mode", [0o644, 0o640, 0o660, 0o604])
def test_token_file_rejects_permissive_modes(tmp_path: Path, bad_mode: int) -> None:
    fake_cli = _make_fake_cli(tmp_path)
    tok_file = _make_token_file(tmp_path, mode=bad_mode)
    env = _base_env(
        fake_cli,
        HERMES_TOOLS_URL=TEST_TOOLS_URL,
        HERMES_TOOLS_TOKEN_FILE=str(tok_file),
        # Even if HERMES_TOOLS_TOKEN is also set, invalid TOKEN_FILE must fail closed.
        HERMES_TOOLS_TOKEN="should-not-fallback",
    )
    proc = subprocess.run(
        [str(SHIM_PATH), "acp"],
        input="",
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode != 0
    assert "0600" in proc.stderr
    assert CANARY_TOKEN not in proc.stderr


def test_token_file_rejects_missing_directory_and_unset_when_url_configured(tmp_path: Path) -> None:
    fake_cli = _make_fake_cli(tmp_path)

    # Missing token file
    env_missing = _base_env(
        fake_cli,
        HERMES_TOOLS_URL=TEST_TOOLS_URL,
        HERMES_TOOLS_TOKEN_FILE=str(tmp_path / "does-not-exist.token"),
    )
    proc = subprocess.run(
        [str(SHIM_PATH), "acp"], input="", env=env_missing, capture_output=True, text=True, check=False
    )
    assert proc.returncode != 0
    assert "HERMES_TOOLS_TOKEN_FILE" in proc.stderr

    # Directory instead of regular file
    tok_dir = tmp_path / "tok_dir"
    tok_dir.mkdir(mode=0o700)
    env_dir = _base_env(
        fake_cli,
        HERMES_TOOLS_URL=TEST_TOOLS_URL,
        HERMES_TOOLS_TOKEN_FILE=str(tok_dir),
    )
    proc = subprocess.run(
        [str(SHIM_PATH), "acp"], input="", env=env_dir, capture_output=True, text=True, check=False
    )
    assert proc.returncode != 0
    assert "regular file" in proc.stderr.lower()

    # URL set with neither TOKEN_FILE nor TOKEN
    env_none = _base_env(fake_cli, HERMES_TOOLS_URL=TEST_TOOLS_URL)
    proc = subprocess.run(
        [str(SHIM_PATH), "acp"], input="", env=env_none, capture_output=True, text=True, check=False
    )
    assert proc.returncode != 0
    assert "HERMES_TOOLS_TOKEN_FILE" in proc.stderr


def test_acp_byte_exact_malformed_json_and_non_utf8_passthrough(tmp_path: Path) -> None:
    fake_cli = _make_fake_cli(tmp_path)
    tok_file = _make_token_file(tmp_path)
    env = _base_env(
        fake_cli,
        FAKE_CLI_READ_STDIN="1",
        HERMES_TOOLS_URL=TEST_TOOLS_URL,
        HERMES_TOOLS_TOKEN_FILE=str(tok_file),
    )
    raw_input = (
        b"{not valid json at all\n"
        b"\xff\xfe\x80non-utf8-payload\n"
        b'{"jsonrpc": "2.0", "id": 5, "method": "session/prompt", "params": {"text": "keep spacing"}}\n'
        b"plain line without json\n"
    )
    proc = subprocess.run(
        [str(SHIM_PATH), "acp"],
        input=raw_input,
        env=env,
        capture_output=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr.decode("utf-8", errors="replace")
    result = json.loads(proc.stdout.decode("utf-8"))
    import base64

    assert base64.b64decode(result["stdin_b64"]) == raw_input


def test_zero_canary_token_leakage_in_shim_logs_and_stderr(tmp_path: Path) -> None:
    fake_cli = _make_fake_cli(tmp_path)
    tok_file = _make_token_file(tmp_path, token=CANARY_TOKEN, mode=0o600)
    log_file = tmp_path / "shim.log"
    env = _base_env(
        fake_cli,
        FAKE_CLI_READ_STDIN="1",
        HERMES_TOOLS_URL=TEST_TOOLS_URL,
        HERMES_TOOLS_TOKEN_FILE=str(tok_file),
        HERMES_SHIM_LOG=str(log_file),
    )
    lines = [
        json.dumps({"jsonrpc": "2.0", "id": 1, "method": "session/new", "params": {}}),
        json.dumps({"jsonrpc": "2.0", "id": 2, "method": "session/load", "params": {"mcpServers": []}}),
        json.dumps({"jsonrpc": "2.0", "id": 3, "method": "session/resume", "params": {}}),
    ]
    proc = subprocess.run(
        [str(SHIM_PATH), "acp"],
        input="\n".join(lines) + "\n",
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    log_text = log_file.read_text(encoding="utf-8")
    assert "INJECTED hermes-tools" in log_text
    for output in (log_text, proc.stderr):
        assert CANARY_TOKEN not in output
        assert "Authorization" not in output
        assert "Bearer " not in output


# ---------------------------------------------------------------------------
# 2. token-wrapper.sh.tmpl tests
# ---------------------------------------------------------------------------


def test_token_wrapper_template_bash_syntax() -> None:
    assert WRAPPER_TMPL_PATH.is_file()
    proc = subprocess.run(["bash", "-n", str(WRAPPER_TMPL_PATH)], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr
    text = WRAPPER_TMPL_PATH.read_text(encoding="utf-8")
    for placeholder in ("__TOKEN_FILE__", "__REAL_BIN__", "__HERMES_TOOLS_URL__"):
        assert placeholder in text


def _instantiate_wrapper(tmp_path: Path, token_file: Path, real_bin: Path, url: str = TEST_TOOLS_URL) -> Path:
    rendered = (
        WRAPPER_TMPL_PATH.read_text(encoding="utf-8")
        .replace("__TOKEN_FILE__", str(token_file))
        .replace("__REAL_BIN__", str(real_bin))
        .replace("__HERMES_TOOLS_URL__", url)
    )
    wrapper = _make_executable(tmp_path / "token-wrapper.sh", rendered, mode=0o755)
    syntax = subprocess.run(["bash", "-n", str(wrapper)], capture_output=True, text=True, check=False)
    assert syntax.returncode == 0, syntax.stderr
    return wrapper


def test_token_wrapper_unsets_paid_keys_and_enforces_token_permissions(tmp_path: Path) -> None:
    fake_cli = _make_fake_cli(tmp_path)
    tok_file = _make_token_file(tmp_path, token=CANARY_TOKEN, mode=0o600)
    wrapper = _instantiate_wrapper(tmp_path, tok_file, fake_cli)

    parent_env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": os.environ.get("HOME", "/tmp"),
        "OPENAI_API_KEY": "dummy-paid-openai-key",
        "ANTHROPIC_API_KEY": "dummy-paid-anthropic-key",
        "XAI_API_KEY": "dummy-paid-xai-key",
    }

    # Valid 0600 token file succeeds, populates HERMES_TOOLS_TOKEN, and unsets paid API keys.
    ok_proc = subprocess.run(
        [str(wrapper), "--flag", "arg1"],
        env=parent_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert ok_proc.returncode == 0, ok_proc.stderr
    result = json.loads(ok_proc.stdout)
    assert result["argv"] == ["--flag", "arg1"]
    assert result["openai_api_key_present"] is False
    assert result["anthropic_api_key_present"] is False
    assert result["xai_api_key_present"] is False
    assert result["hermes_tools_token"] == CANARY_TOKEN
    assert result["hermes_tools_url"] == TEST_TOOLS_URL

    # 0644 token file is rejected and never leaks token to stderr.
    tok_file.chmod(0o644)
    bad_644 = subprocess.run(
        [str(wrapper), "--flag"], env=parent_env, capture_output=True, text=True, check=False
    )
    assert bad_644.returncode != 0
    assert "0600" in bad_644.stderr
    assert CANARY_TOKEN not in bad_644.stderr

    # 0640 token file is also rejected.
    tok_file.chmod(0o640)
    bad_640 = subprocess.run(
        [str(wrapper), "--flag"], env=parent_env, capture_output=True, text=True, check=False
    )
    assert bad_640.returncode != 0
    assert CANARY_TOKEN not in bad_640.stderr

    # Missing token file is rejected.
    tok_file.unlink()
    bad_missing = subprocess.run(
        [str(wrapper), "--flag"], env=parent_env, capture_output=True, text=True, check=False
    )
    assert bad_missing.returncode != 0


# ---------------------------------------------------------------------------
# 3. hermes-mcp-ext.ts syntax & runtime smoke tests
# ---------------------------------------------------------------------------


def test_hermes_mcp_ext_zero_external_imports_and_typebox_fallback() -> None:
    assert EXT_PATH.is_file()
    src = EXT_PATH.read_text(encoding="utf-8")
    # Zero external npm imports or CommonJS require().
    assert not re.search(r"^\s*import\b", src, flags=re.MULTILINE)
    assert not re.search(r"\brequire\s*\(", src)
    assert "pi.typebox?.Type ?? pi.typebox" in src
    assert '{ type: "object", additionalProperties: true }' in src


class _MockMcpState:
    def __init__(self, *, mode: str = "json", reject_auth: bool = False) -> None:
        self.mode = mode
        self.reject_auth = reject_auth
        self.calls: list[dict[str, Any]] = []


def _start_mock_mcp_server(state: _MockMcpState) -> tuple[socketserver.TCPServer, str]:
    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            pass

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            raw_body = self.rfile.read(length)
            req = json.loads(raw_body.decode("utf-8"))
            auth = self.headers.get("Authorization", "")
            state.calls.append(
                {
                    "method": req.get("method"),
                    "params": req.get("params"),
                    "auth": auth,
                    "session_id": self.headers.get("Mcp-Session-Id"),
                }
            )
            if state.reject_auth or auth != f"Bearer {CANARY_TOKEN}":
                self.send_response(401)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"error":"unauthorized"}')
                return

            method = req.get("method")
            req_id = req.get("id")
            if method == "initialize":
                payload = {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "protocolVersion": "2025-03-26",
                        "capabilities": {"tools": {}},
                        "serverInfo": {"name": "hermes-tools", "version": "1.0.0"},
                    },
                }
            elif method == "tools/list":
                payload = {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "tools": [
                            {
                                "name": "skills_list",
                                "description": "List available skills",
                                "inputSchema": {
                                    "type": "object",
                                    "properties": {"category": {"type": "string", "description": "Category"}},
                                    "required": [],
                                },
                            }
                        ]
                    },
                }
            elif method == "tools/call":
                tool_args = (req.get("params") or {}).get("arguments") or {}
                payload = {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [
                            {"type": "text", "text": f"ok:{req['params']['name']}:{tool_args.get('category', 'all')}"}
                        ]
                    },
                }
            else:
                payload = {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": "unknown"}}

            self.send_response(200)
            self.send_header("Mcp-Session-Id", "mock-session-42")
            if state.mode == "sse":
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                body = f"event: message\ndata: {json.dumps(payload)}\n\n".encode()
            else:
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                body = json.dumps(payload).encode()
            self.wfile.write(body)

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    port = server.server_address[1]
    return server, f"http://127.0.0.1:{port}/mcp"


@pytest.mark.parametrize("response_mode,use_typebox", [("json", True), ("sse", False)])
def test_hermes_mcp_ext_node_smoke_initialize_list_and_call(
    tmp_path: Path, response_mode: str, use_typebox: bool
) -> None:
    node_bin = shutil.which("node")
    if node_bin is None:
        pytest.skip("node not installed")
        return

    state = _MockMcpState(mode=response_mode)
    server, url = _start_mock_mcp_server(state)
    try:
        runner = tmp_path / "run_ext.mjs"
        runner.write_text(
            textwrap.dedent(
                f"""\
                import hermesToolsExtension from {json.dumps(EXT_PATH.as_uri())};

                const registered = [];
                const mockType = {{
                  Object: (props) => ({{ kind: "Object", props }}),
                  Optional: (inner) => ({{ kind: "Optional", inner }}),
                  String: (opts) => ({{ kind: "String", ...opts }}),
                  Integer: (opts) => ({{ kind: "Integer", ...opts }}),
                  Number: (opts) => ({{ kind: "Number", ...opts }}),
                  Boolean: (opts) => ({{ kind: "Boolean", ...opts }}),
                  Array: (items) => ({{ kind: "Array", items }}),
                  Unknown: () => ({{ kind: "Unknown" }}),
                }};
                const pi = {{
                  typebox: {("({ Type: mockType })" if use_typebox else "{}")},
                  registerTool(def) {{
                    registered.push(def);
                  }},
                }};

                await hermesToolsExtension(pi);
                let callResult = null;
                if (registered.length > 0) {{
                  callResult = await registered[0].execute("call-1", {{ category: "devops" }});
                }}
                console.log(JSON.stringify({{
                  names: registered.map((t) => t.name),
                  parameters: registered.map((t) => t.parameters),
                  callResult,
                }}));
                """
            ),
            encoding="utf-8",
        )
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HERMES_TOOLS_URL": url,
            "HERMES_TOOLS_TOKEN": CANARY_TOKEN,
        }
        proc = subprocess.run([node_bin, str(runner)], env=env, capture_output=True, text=True, check=False)
        assert proc.returncode == 0, proc.stderr
        out = json.loads(proc.stdout.strip().splitlines()[-1])
        assert out["names"] == ["hermes_skills_list"]
        assert out["callResult"]["content"] == [{"type": "text", "text": "ok:skills_list:devops"}]
        assert [c["method"] for c in state.calls] == ["initialize", "tools/list", "tools/call"]
        assert all(c["auth"] == f"Bearer {CANARY_TOKEN}" for c in state.calls)
        assert state.calls[1]["session_id"] == "mock-session-42"
        assert state.calls[2]["session_id"] == "mock-session-42"
        if use_typebox:
            assert out["parameters"][0]["kind"] == "Object"
        else:
            assert out["parameters"][0] == {"type": "object", "additionalProperties": True}
        assert CANARY_TOKEN not in proc.stderr
        assert CANARY_TOKEN not in proc.stdout
    finally:
        server.shutdown()
        server.server_close()


def test_hermes_mcp_ext_node_noop_when_env_unset_and_graceful_on_401(tmp_path: Path) -> None:
    node_bin = shutil.which("node")
    if node_bin is None:
        pytest.skip("node not installed")
        return

    runner = tmp_path / "run_ext_edge.mjs"
    runner.write_text(
        textwrap.dedent(
            f"""\
            import hermesToolsExtension from {json.dumps(EXT_PATH.as_uri())};
            const registered = [];
            const pi = {{ typebox: {{}}, registerTool(def) {{ registered.push(def); }} }};
            await hermesToolsExtension(pi);
            console.log(JSON.stringify({{ count: registered.length }}));
            """
        ),
        encoding="utf-8",
    )

    # 1. Unset env -> clean no-op.
    env_empty = {"PATH": os.environ.get("PATH", "/usr/bin:/bin")}
    proc_noop = subprocess.run(
        [node_bin, str(runner)], env=env_empty, capture_output=True, text=True, check=False
    )
    assert proc_noop.returncode == 0, proc_noop.stderr
    assert json.loads(proc_noop.stdout.strip().splitlines()[-1]) == {"count": 0}

    # 2. HTTP 401 -> graceful failure, zero canary token leakage.
    state = _MockMcpState(mode="json", reject_auth=True)
    server, url = _start_mock_mcp_server(state)
    try:
        env_401 = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HERMES_TOOLS_URL": url,
            "HERMES_TOOLS_TOKEN": CANARY_TOKEN,
        }
        proc_401 = subprocess.run(
            [node_bin, str(runner)], env=env_401, capture_output=True, text=True, check=False
        )
        assert proc_401.returncode == 0, proc_401.stderr
        assert json.loads(proc_401.stdout.strip().splitlines()[-1]) == {"count": 0}
        assert CANARY_TOKEN not in proc_401.stderr
        assert CANARY_TOKEN not in proc_401.stdout
    finally:
        server.shutdown()
        server.server_close()


# ---------------------------------------------------------------------------
# ACP loopback proxy, per-session secret path, and turn-lease carriage
# ---------------------------------------------------------------------------

_LEASE_A = "A" * 43
_LEASE_B = "B" * 43
_INLINE_LEASE = "C" * 43
_SECRET_URL_RE = re.compile(r"http://127\.0\.0\.1:(\d+)/mcp/([A-Za-z0-9_-]{43})$")


def _load_shim_module() -> Any:
    name = "acp_mcp_shim_g5_under_test"
    spec = importlib.util.spec_from_file_location(name, SHIM_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def _line_echo_child(tmp_path: Path) -> Path:
    script = "#!/usr/bin/env python3\n" + textwrap.dedent(
        r"""
        import json
        import os
        import sys
        import time

        ctrl = os.environ["FAKE_CHILD_DIR"]
        os.makedirs(ctrl, exist_ok=True)
        log_path = os.path.join(ctrl, "stdin.bin")
        while True:
            line = sys.stdin.buffer.readline()
            if not line:
                break
            with open(log_path, "ab") as fh:
                fh.write(line)
                fh.flush()
            try:
                msg = json.loads(line.decode("utf-8"))
            except Exception:
                continue
            if not isinstance(msg, dict):
                continue
            method = msg.get("method")
            mid = msg.get("id")
            params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
            if method in ("session/new", "session/load", "session/resume"):
                sid = params.get("sessionId") if isinstance(params.get("sessionId"), str) else f"sess-{mid}"
                sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": mid, "result": {"sessionId": sid}}) + "\n")
                sys.stdout.flush()
            elif method == "session/prompt":
                flag = os.path.join(ctrl, f"release-{mid}")
                for _ in range(2000):
                    if os.path.exists(flag):
                        break
                    time.sleep(0.01)
                sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": mid, "result": {"stopReason": "end_turn"}}) + "\n")
                sys.stdout.flush()
            elif method == "session/cancel":
                sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": mid, "result": {}}) + "\n")
                sys.stdout.flush()
        """
    )
    return _make_executable(tmp_path / "line_echo_child.py", script)


class _UpstreamState:
    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        self.status = 200
        self.location: str | None = None
        self.body = b'{"ok":true}'


def _start_upstream(state: _UpstreamState) -> tuple[socketserver.TCPServer, str]:
    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            del format, args

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0") or "0")
            body = self.rfile.read(length) if length else b""
            state.requests.append(
                {
                    "path": self.path,
                    "host": self.headers.get("Host"),
                    "authorization": self.headers.get("Authorization"),
                    "lease": self.headers.get("X-Hermes-Turn-Lease"),
                    "origin": self.headers.get("Origin"),
                    "body": body,
                }
            )
            payload = state.body
            self.send_response(state.status)
            if state.location:
                self.send_header("Location", state.location)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        do_GET = do_POST

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_address[1]
    return server, f"http://127.0.0.1:{port}/mcp"


class _ShimSession:
    def __init__(self, proc: subprocess.Popen[bytes], ctrl: Path) -> None:
        self.proc = proc
        self.ctrl = ctrl
        self.stdout_chunks: list[bytes] = []
        self._thread = threading.Thread(target=self._drain, daemon=True)
        self._thread.start()

    def _drain(self) -> None:
        assert self.proc.stdout is not None
        while True:
            chunk = self.proc.stdout.readline()
            if not chunk:
                break
            self.stdout_chunks.append(chunk)

    def send(self, payload: dict[str, Any] | bytes) -> None:
        assert self.proc.stdin is not None
        raw = payload if isinstance(payload, bytes) else (json.dumps(payload) + "\n").encode("utf-8")
        if not raw.endswith(b"\n"):
            raw += b"\n"
        self.proc.stdin.write(raw)
        self.proc.stdin.flush()

    def child_bytes(self) -> bytes:
        path = self.ctrl / "stdin.bin"
        if not path.exists():
            return b""
        return path.read_bytes()

    def wait_child(self, needle: bytes, timeout: float = 5.0) -> bytes:
        deadline = time.time() + timeout
        while time.time() < deadline:
            data = self.child_bytes()
            if needle in data:
                return data
            time.sleep(0.02)
        return self.child_bytes()

    def stdout_text(self) -> str:
        return b"".join(self.stdout_chunks).decode("utf-8", errors="replace")

    def wait_stdout(self, needle: str, timeout: float = 5.0) -> str:
        deadline = time.time() + timeout
        while time.time() < deadline:
            text = self.stdout_text()
            if needle in text:
                return text
            time.sleep(0.02)
        return self.stdout_text()

    def close(self) -> None:
        if self.proc.stdin is not None:
            try:
                self.proc.stdin.close()
            except OSError:
                pass
        try:
            self.proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait(timeout=3)


def _start_shim(tmp_path: Path, upstream_url: str, *, log_path: Path | None = None) -> _ShimSession:
    child = _line_echo_child(tmp_path)
    tok = _make_token_file(tmp_path)
    ctrl = tmp_path / "child-ctrl"
    ctrl.mkdir()
    env = _base_env(
        child,
        FAKE_CHILD_DIR=str(ctrl),
        HERMES_TOOLS_URL=upstream_url,
        HERMES_TOOLS_TOKEN_FILE=str(tok),
        XAI_API_KEY="paid-xai-key-must-be-stripped",
    )
    if log_path is not None:
        env["HERMES_SHIM_LOG"] = str(log_path)
    proc = subprocess.Popen(
        [str(SHIM_PATH), "acp"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
    )
    return _ShimSession(proc, ctrl)


def _hermes_entries(raw: bytes) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    for line in raw.splitlines():
        try:
            msg = json.loads(line.decode("utf-8"))
        except Exception:
            continue
        params = msg.get("params") if isinstance(msg, dict) else None
        servers = params.get("mcpServers") if isinstance(params, dict) else None
        if not isinstance(servers, list):
            continue
        for entry in servers:
            if isinstance(entry, dict) and entry.get("name") == "hermes-tools":
                found.append(entry)
    return found


def _raw_http(
    port: int,
    path: str,
    *,
    host: str,
    extra: dict[str, str] | None = None,
    body: bytes = b"{}",
) -> tuple[int, str, bytes]:
    sock = socket.create_connection(("127.0.0.1", port), timeout=3)
    try:
        headers = {
            "Host": host,
            "Content-Type": "application/json",
            "Content-Length": str(len(body)),
        }
        if extra:
            headers.update(extra)
        blob = f"POST {path} HTTP/1.1\r\n".encode()
        for key, value in headers.items():
            blob += f"{key}: {value}\r\n".encode()
        blob += b"\r\n" + body
        sock.sendall(blob)
        sock.shutdown(socket.SHUT_WR)
        data = b""
        while True:
            chunk = sock.recv(65536)
            if not chunk:
                break
            data += chunk
    finally:
        sock.close()
    head, _, rest = data.partition(b"\r\n\r\n")
    status = int(head.split(b" ", 2)[1])
    return status, head.decode("latin1"), rest


def test_bind_loopback_refuses_unspecified_and_non_loopback(monkeypatch: pytest.MonkeyPatch) -> None:
    shim = _load_shim_module()
    real_socket = shim.socket.socket

    def _boom(*args: Any, **kwargs: Any) -> Any:
        del args, kwargs
        raise AssertionError("socket opened")

    monkeypatch.setattr(shim.socket, "socket", _boom)
    for host in ("0.0.0.0", "::", "192.0.2.1"):
        with pytest.raises(ValueError):
            shim.bind_loopback(host)

    monkeypatch.setattr(shim.socket, "socket", real_socket)
    sock = shim.bind_loopback("127.0.0.1")
    try:
        assert sock.getsockname()[0] == "127.0.0.1"
    finally:
        sock.close()


def test_path_secret_compare_digest_scans_every_active_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    shim = _load_shim_module()
    calls: list[int] = []
    real = shim.hmac.compare_digest

    def _wrapped(left: str, right: str) -> bool:
        calls.append(1)
        return bool(real(left, right))

    monkeypatch.setattr(shim.hmac, "compare_digest", _wrapped)
    first = "A" * 43
    second = "B" * 43
    secret, lease = shim.match_session_secret(second, [(first, "lease-a"), (second, "lease-b")])
    assert secret == second
    assert lease == "lease-b"
    assert len(calls) == 2
    calls.clear()
    secret, lease = shim.match_session_secret(second, [("short", "nope"), (second, "lease-b")])
    assert (secret, lease) == (second, "lease-b")
    assert len(calls) == 2


def test_acp_session_urls_are_loopback_secrets_without_headers(tmp_path: Path) -> None:
    state = _UpstreamState()
    server, upstream = _start_upstream(state)
    session = _start_shim(tmp_path, upstream)
    try:
        specs = [
            ("session/new", {"cwd": "/tmp/project"}, None),
            ("session/load", {"sessionId": "loaded-1"}, "loaded-1"),
            ("session/resume", {"sessionId": "resumed-1"}, "resumed-1"),
        ]
        for index, (method, params, _sid) in enumerate(specs, start=1):
            body = {
                "jsonrpc": "2.0",
                "id": index,
                "method": method,
                "params": {
                    **params,
                    "mcpServers": [
                        {"name": "other-mcp", "type": "stdio", "command": "other"},
                        {
                            "name": "hermes-tools",
                            "type": "http",
                            "url": "http://192.0.2.1/mcp",
                            "headers": [{"name": "Authorization", "value": "Bearer stale"}],
                        },
                        {"name": "hermes-tools", "type": "http", "url": "http://192.0.2.1/dup"},
                    ],
                },
            }
            session.send(body)
        raw = session.wait_child(b"session/resume", timeout=5)
        entries = _hermes_entries(raw)
        assert len(entries) == 3
        for entry in entries:
            assert entry["name"] == "hermes-tools"
            assert entry["type"] == "http"
            assert "headers" not in entry
            assert "Authorization" not in json.dumps(entry)
            assert CANARY_TOKEN not in json.dumps(entry)
            assert _SECRET_URL_RE.fullmatch(entry["url"])
            assert "192.0.2.1" not in entry["url"]
        child_text = raw.decode("utf-8", errors="replace")
        assert child_text.count('"name":"other-mcp"') + child_text.count('"name": "other-mcp"') == 3
        assert "hermes-tools" in child_text
        # Replacing, not duplicating: one hermes-tools object per rewritten line.
        for line in raw.splitlines():
            msg = json.loads(line.decode("utf-8"))
            names = [item.get("name") for item in msg["params"]["mcpServers"]]
            assert names.count("hermes-tools") == 1
            assert "other-mcp" in names
    finally:
        session.close()
        server.shutdown()
        server.server_close()


def test_proxy_rejects_bad_path_origin_and_host_without_upstream(tmp_path: Path) -> None:
    state = _UpstreamState()
    server, upstream = _start_upstream(state)
    session = _start_shim(tmp_path, upstream)
    try:
        session.send(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "session/new",
                "params": {"mcpServers": [{"name": "other-mcp", "command": "other"}]},
            }
        )
        raw = session.wait_child(b"hermes-tools", timeout=5)
        entry = _hermes_entries(raw)[0]
        match = _SECRET_URL_RE.fullmatch(entry["url"])
        assert match
        port = int(match.group(1))
        secret = match.group(2)
        status, _head, _body = _raw_http(port, "/mcp/" + ("Z" * 43), host=f"127.0.0.1:{port}")
        assert status == 404
        assert state.requests == []
        status, _head, _body = _raw_http(
            port,
            f"/mcp/{secret}",
            host=f"127.0.0.1:{port}",
            extra={"Origin": "https://evil.example"},
        )
        assert status == 403
        assert state.requests == []
        status, _head, _body = _raw_http(port, f"/mcp/{secret}", host="192.0.2.1")
        assert status == 421
        assert state.requests == []
    finally:
        session.close()
        server.shutdown()
        server.server_close()


def test_prompt_strips_markers_and_proxy_injects_only_that_sessions_lease(tmp_path: Path) -> None:
    state = _UpstreamState()
    state.status = 302
    state.location = "http://192.0.2.1/stolen"
    server, upstream = _start_upstream(state)
    log_path = tmp_path / "shim.log"
    session = _start_shim(tmp_path, upstream, log_path=log_path)
    try:
        session.send(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "session/new",
                "params": {
                    "mcpServers": [
                        {"name": "other-mcp", "command": "other"},
                        {"name": "hermes-tools", "type": "http", "url": "http://192.0.2.1/mcp"},
                    ]
                },
            }
        )
        session.wait_stdout("sess-1", timeout=5)
        session.send(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "session/new",
                "params": {"sessionId": "sess-2", "mcpServers": []},
            }
        )
        raw = session.wait_child(b"sess-2", timeout=5)
        entries = _hermes_entries(raw)
        assert len(entries) == 2
        urls = [entry["url"] for entry in entries]
        parsed = [_SECRET_URL_RE.fullmatch(url) for url in urls]
        assert all(parsed)
        port = int(parsed[0].group(1))  # type: ignore[union-attr]
        secret_a = parsed[0].group(2)  # type: ignore[union-attr]
        secret_b = parsed[1].group(2)  # type: ignore[union-attr]
        assert secret_a != secret_b

        prompt_a = (
            f"<!-- hermes-turn-lease:v1:{_LEASE_A} -->\n"
            f"do the thing <!-- hermes-turn-lease:v1:{_INLINE_LEASE} --> now"
        )
        session.send(
            {
                "jsonrpc": "2.0",
                "id": 10,
                "method": "session/prompt",
                "params": {
                    "sessionId": "sess-1",
                    "prompt": [{"type": "text", "text": prompt_a}],
                },
            }
        )
        child = session.wait_child(b"do the thing", timeout=5).decode("utf-8", errors="replace")
        assert "hermes-turn-lease" not in child
        assert _LEASE_A not in child and _INLINE_LEASE not in child and _LEASE_B not in child
        assert "do the thing" in child and "now" in child

        status, head, body = _raw_http(
            port,
            f"/mcp/{secret_a}",
            host=f"127.0.0.1:{port}",
            extra={"Authorization": "Bearer EVIL", "X-Hermes-Turn-Lease": _LEASE_B},
        )
        assert status == 302
        assert "access-control-allow-origin" not in head.lower()
        assert state.requests
        seen = state.requests[-1]
        assert seen["path"] == "/mcp"
        assert seen["authorization"] == f"Bearer {CANARY_TOKEN}"
        assert seen["lease"] == _LEASE_A
        assert seen["host"] != "192.0.2.1"
        assert b"192.0.2.1" not in body or state.location == "http://192.0.2.1/stolen"
        assert len(state.requests) == 1

        session.send(
            {
                "jsonrpc": "2.0",
                "id": 11,
                "method": "session/prompt",
                "params": {
                    "sessionId": "sess-2",
                    "prompt": f"<!-- hermes-turn-lease:v1:{_LEASE_B} -->\nsecond",
                },
            }
        )
        session.wait_child(b"second", timeout=5)
        _raw_http(port, f"/mcp/{secret_b}", host=f"127.0.0.1:{port}")
        assert state.requests[-1]["lease"] == _LEASE_B
        assert state.requests[-1]["authorization"] == f"Bearer {CANARY_TOKEN}"
        assert state.requests[-1]["lease"] != _LEASE_A

        (session.ctrl / "release-10").write_text("go", encoding="utf-8")
        session.wait_stdout("end_turn", timeout=5)
        before = len(state.requests)
        _raw_http(port, f"/mcp/{secret_a}", host=f"127.0.0.1:{port}")
        assert state.requests[-1]["lease"] in (None, "")
        assert len(state.requests) == before + 1
        assert state.requests[-1]["authorization"] == f"Bearer {CANARY_TOKEN}"

        log_text = log_path.read_text(encoding="utf-8") if log_path.exists() else ""
        err = b""
        if session.proc.stderr is not None:
            # stderr is still open; read what is already buffered without blocking the process.
            os.set_blocking(session.proc.stderr.fileno(), False)
            try:
                err = session.proc.stderr.read() or b""
            except BlockingIOError:
                err = b""
        combined = log_text + err.decode("utf-8", errors="replace")
        for secret in (secret_a, secret_b, CANARY_TOKEN, _LEASE_A, _LEASE_B, _INLINE_LEASE):
            assert secret not in combined
        assert "192.0.2.1" not in " ".join(item["host"] or "" for item in state.requests)
    finally:
        session.close()
        server.shutdown()
        server.server_close()


def test_malformed_prompt_with_marker_is_not_forwarded(tmp_path: Path) -> None:
    state = _UpstreamState()
    server, upstream = _start_upstream(state)
    session = _start_shim(tmp_path, upstream)
    try:
        bad = (
            b'{"jsonrpc":"2.0","id":4,"method":"session/prompt","params":{"text":"'
            + f"<!-- hermes-turn-lease:v1:{_LEASE_A} -->".encode("utf-8")
            + b'"}\n'
        )
        good = b'{"jsonrpc": "2.0", "id": 5, "method": "session/prompt", "params": {"text": "keep spacing"}}\n'
        session.send(bad)
        session.send(good)
        child = session.wait_child(b"keep spacing", timeout=5)
        assert b"hermes-turn-lease" not in child
        assert _LEASE_A.encode("utf-8") not in child
        assert good in child
        editor = session.wait_stdout("Invalid", timeout=5)
        assert _LEASE_A not in editor
        assert "hermes-turn-lease" not in editor
        assert '"error"' in editor
    finally:
        session.close()
        server.shutdown()
        server.server_close()


def _lease_line(token: str) -> str:
    return f"<!-- hermes-turn-lease:v1:{token} -->"


def _t3_envelope(tag: str, body: str, *, instructions: str = "rules", lease: str | None = None) -> str:
    head = f"{_lease_line(lease)}\n" if lease is not None else ""
    return f"<{tag}>\n{instructions}\n</{tag}>\n\n<user_request>\n{head}{body}\n</user_request>"


def _t3_envelope_clean(tag: str, body: str, *, instructions: str = "rules") -> str:
    return f"<{tag}>\n{instructions}\n</{tag}>\n\n<user_request>\n{body}\n</user_request>"


def test_upstream_timeout_covers_tool_call_budget() -> None:
    shim = _load_shim_module()
    assert shim._UPSTREAM_TIMEOUT_S >= 60.0


def test_strip_lease_marker_unwraps_t3_instruction_envelope() -> None:
    shim = _load_shim_module()
    stored, cleaned = shim.strip_lease_marker(
        _t3_envelope("t3_code_instructions", "body", lease=_LEASE_A)
    )
    assert stored == _LEASE_A
    assert cleaned == _t3_envelope_clean("t3_code_instructions", "body")
    assert "hermes-turn-lease" not in cleaned
    assert "<t3_code_instructions>" in cleaned and "<user_request>" in cleaned

    crlf = (
        "<t3_code_instructions>\r\nrules\r\n</t3_code_instructions>\r\n"
        "\r\n<user_request>\r\n"
        f"{_lease_line(_LEASE_A)}\r\nbody\r\n</user_request>"
    )
    stored_crlf, cleaned_crlf = shim.strip_lease_marker(crlf)
    assert stored_crlf == _LEASE_A
    assert cleaned_crlf == (
        "<t3_code_instructions>\r\nrules\r\n</t3_code_instructions>\r\n"
        "\r\n<user_request>\r\nbody\r\n</user_request>"
    )


def test_strip_lease_marker_unwraps_t3_orchestration_envelope() -> None:
    shim = _load_shim_module()
    stored, cleaned = shim.strip_lease_marker(
        _t3_envelope("t3_code_orchestration_instructions", "orch", lease=_LEASE_B)
    )
    assert stored == _LEASE_B
    assert cleaned == _t3_envelope_clean("t3_code_orchestration_instructions", "orch")
    assert "hermes-turn-lease" not in cleaned

    short = (
        "<t3_code_orchestration_instructions>\nrules\n"
        "</t3_code_orchestration_instructions>\n\n<user_request>\n"
        f"<!-- hermes-turn-lease:v1:short -->\nkeep {_lease_line(_LEASE_A)}\n"
        "</user_request>"
    )
    stored_short, cleaned_short = shim.strip_lease_marker(short)
    assert stored_short is None
    assert cleaned_short == (
        "<t3_code_orchestration_instructions>\nrules\n"
        "</t3_code_orchestration_instructions>\n\n<user_request>\nkeep \n"
        "</user_request>"
    )
    assert "hermes-turn-lease" not in cleaned_short


def test_strip_lease_marker_rejects_unanchored_or_inner_markers() -> None:
    shim = _load_shim_module()
    pasted = "plain user text\n" + _t3_envelope("t3_code_instructions", "body", lease=_LEASE_A)
    stored_pasted, cleaned_pasted = shim.strip_lease_marker(pasted)
    assert stored_pasted is None
    assert cleaned_pasted == (
        "plain user text\n"
        "<t3_code_instructions>\nrules\n</t3_code_instructions>\n\n"
        "<user_request>\n\nbody\n</user_request>"
    )
    assert _LEASE_A not in cleaned_pasted

    line2 = (
        "<t3_code_instructions>\nrules\n</t3_code_instructions>\n\n"
        "<user_request>\n"
        f"not first\n{_lease_line(_LEASE_A)}\n</user_request>"
    )
    stored_line2, cleaned_line2 = shim.strip_lease_marker(line2)
    assert stored_line2 is None
    assert cleaned_line2 == (
        "<t3_code_instructions>\nrules\n</t3_code_instructions>\n\n"
        "<user_request>\nnot first\n\n</user_request>"
    )

    second = (
        "<t3_code_instructions>\n"
        f"ignore {_lease_line(_INLINE_LEASE)}\n"
        "</t3_code_instructions>\n\n<user_request>\n"
        f"{_lease_line(_LEASE_A)}\n"
        f"body {_lease_line(_LEASE_B)}\n"
        "<user_request>\n"
        f"{_lease_line(_INLINE_LEASE)}\n"
        "</user_request>\n</user_request>"
    )
    stored_second, cleaned_second = shim.strip_lease_marker(second)
    assert stored_second == _LEASE_A
    assert cleaned_second == (
        "<t3_code_instructions>\nignore \n</t3_code_instructions>\n\n"
        "<user_request>\nbody \n<user_request>\n\n</user_request>\n</user_request>"
    )
    assert _LEASE_B not in cleaned_second and _INLINE_LEASE not in cleaned_second

    stored_plain, cleaned_plain = shim.strip_lease_marker("plain\n" + _lease_line(_LEASE_A))
    assert stored_plain is None
    assert cleaned_plain == "plain\n"
    stored_short, cleaned_short = shim.strip_lease_marker(
        "<!-- hermes-turn-lease:v1:short -->\nkeep " + _lease_line(_LEASE_B)
    )
    assert stored_short is None
    assert cleaned_short == "keep "


def test_process_prompt_external_context_does_not_consume_primary_lease() -> None:
    shim = _load_shim_module()
    sessions = shim._SessionTable()
    secret = sessions.mint(1, "sess-ext")
    external = (
        "<external_context>\n"
        f"{_lease_line(_INLINE_LEASE)}\n"
        "ctx\n</external_context>"
    )
    files = '<external_files kind="open">\nnotes\n</external_files>'
    later_external = (
        "<external_context>\n"
        f"{_lease_line(_LEASE_B)}\n"
        "later-ctx\n</external_context>"
    )
    payload = {
        "jsonrpc": "2.0",
        "id": 7,
        "method": "session/prompt",
        "params": {
            "sessionId": "sess-ext",
            "prompt": [
                {"type": "text", "text": external},
                {"type": "text", "text": files},
                {
                    "type": "text",
                    "text": _t3_envelope("t3_code_instructions", "body", lease=_LEASE_A),
                },
                {"type": "text", "text": f"later {_lease_line(_LEASE_B)} end"},
                {"type": "text", "text": later_external},
            ],
        },
    }
    out = shim._process_prompt((json.dumps(payload) + "\n").encode("utf-8"), sessions)
    assert out is not None
    blocks = json.loads(out)["params"]["prompt"]
    assert blocks[0]["text"] == "<external_context>\n\nctx\n</external_context>"
    assert blocks[1]["text"] == files
    assert blocks[2]["text"] == _t3_envelope_clean("t3_code_instructions", "body")
    assert blocks[3]["text"] == "later  end"
    assert blocks[4]["text"] == "<external_context>\n\nlater-ctx\n</external_context>"
    assert "hermes-turn-lease" not in out.decode("utf-8")
    assert dict(sessions.snapshot())[secret] == _LEASE_A


def test_wrapped_prompt_proxies_lease_through_loopback(tmp_path: Path) -> None:
    state = _UpstreamState()
    server, upstream = _start_upstream(state)
    session = _start_shim(tmp_path, upstream)
    try:
        session.send(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "session/new",
                "params": {"mcpServers": [{"name": "other-mcp", "command": "other"}]},
            }
        )
        session.wait_stdout("sess-1", timeout=5)
        session.send(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "session/new",
                "params": {"sessionId": "sess-2", "mcpServers": []},
            }
        )
        raw = session.wait_child(b"sess-2", timeout=5)
        entries = _hermes_entries(raw)
        assert len(entries) == 2
        parsed = [_SECRET_URL_RE.fullmatch(entry["url"]) for entry in entries]
        assert all(parsed)
        port = int(parsed[0].group(1))  # type: ignore[union-attr]
        secret_a = parsed[0].group(2)  # type: ignore[union-attr]
        secret_b = parsed[1].group(2)  # type: ignore[union-attr]

        external = (
            "<external_context>\n"
            f"{_lease_line(_INLINE_LEASE)}\n"
            "app context\n</external_context>"
        )
        session.send(
            {
                "jsonrpc": "2.0",
                "id": 10,
                "method": "session/prompt",
                "params": {
                    "sessionId": "sess-1",
                    "prompt": [
                        {"type": "text", "text": external},
                        {
                            "type": "text",
                            "text": _t3_envelope(
                                "t3_code_instructions", "body", lease=_LEASE_A
                            ),
                        },
                        {"type": "text", "text": f"noise {_lease_line(_LEASE_B)} tail"},
                    ],
                },
            }
        )
        child = session.wait_child(b"body", timeout=5).decode("utf-8", errors="replace")
        assert "hermes-turn-lease" not in child
        for token in (_LEASE_A, _LEASE_B, _INLINE_LEASE):
            assert token not in child
        assert "<t3_code_instructions>" in child and "</t3_code_instructions>" in child
        assert "<user_request>" in child and "</user_request>" in child
        assert "<external_context>" in child and "app context" in child
        assert "noise" in child and "tail" in child

        status, _head, _body = _raw_http(
            port,
            f"/mcp/{secret_a}",
            host=f"127.0.0.1:{port}",
            extra={"X-Hermes-Turn-Lease": _LEASE_B},
        )
        assert status == 200
        assert state.requests[-1]["lease"] == _LEASE_A
        assert state.requests[-1]["authorization"] == f"Bearer {CANARY_TOKEN}"
        assert state.requests[-1]["path"] == "/mcp"

        session.send(
            {
                "jsonrpc": "2.0",
                "id": 11,
                "method": "session/prompt",
                "params": {
                    "sessionId": "sess-2",
                    "prompt": _t3_envelope(
                        "t3_code_orchestration_instructions", "orch-body", lease=_LEASE_B
                    ),
                },
            }
        )
        # The fake child logs a prompt, then waits. Release turn 10 so it can read turn 11.
        (session.ctrl / "release-10").write_text("go", encoding="utf-8")
        session.wait_stdout("end_turn", timeout=5)
        orch = session.wait_child(b"orch-body", timeout=5).decode("utf-8", errors="replace")
        assert "hermes-turn-lease" not in orch
        assert "<t3_code_orchestration_instructions>" in orch
        assert "<user_request>" in orch
        _raw_http(port, f"/mcp/{secret_b}", host=f"127.0.0.1:{port}")
        assert state.requests[-1]["lease"] == _LEASE_B
        assert state.requests[-1]["lease"] != _LEASE_A
    finally:
        (session.ctrl / "release-10").write_text("go", encoding="utf-8")
        (session.ctrl / "release-11").write_text("go", encoding="utf-8")
        session.close()
        server.shutdown()
        server.server_close()
