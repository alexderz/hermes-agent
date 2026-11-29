"""Unit and smoke tests for T3 provider host shims and Pi / Oh My Pi extension."""

from __future__ import annotations

import http.server
import json
import os
import re
import shutil
import socketserver
import stat
import subprocess
import sys
import textwrap
import threading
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
    assert servers[1] == {
        "name": "hermes-tools",
        "type": "http",
        "url": TEST_TOOLS_URL,
        "headers": [{"name": "Authorization", "value": f"Bearer {CANARY_TOKEN}"}],
    }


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
    assert hermes_entries[0] == {
        "name": "hermes-tools",
        "type": "http",
        "url": TEST_TOOLS_URL,
        "headers": [{"name": "Authorization", "value": f"Bearer {CANARY_TOKEN}"}],
    }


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
