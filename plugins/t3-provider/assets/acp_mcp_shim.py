#!/usr/bin/env python3
"""Stdio ACP shim injecting a loopback `hermes-tools` MCP proxy.

For non-ACP invocations, replaces this process via `os.execv` preserving argv
verbatim. In ACP mode (`acp` or `agent` + `stdio` in argv), preserves argv
verbatim without mutating flags (never adds `--agent`), spawns the real binary
on stdio, and injects or replaces (never duplicates) the `hermes-tools` HTTP
MCP server entry on `session/new`, `session/load`, and `session/resume`.

The entry points at a loopback proxy bound to `127.0.0.1` and an ephemeral
port. Each ACP session gets its own 256-bit path secret. The proxy checks the
secret in constant time, then forwards only to `HERMES_TOOLS_URL` with the
Bearer token read from a `0600` file. A turn lease is taken from one exact
marker line on `session/prompt` — the first line, or the first line inside a
leading T3 `<user_request>` envelope — and sent as `X-Hermes-Turn-Lease`.

Security invariants:
- Validates `HERMES_SHIM_REAL_BIN` is absolute, exists, is a regular executable
  file, does not resolve to this shim (preventing exec recursion), and is not
  world-writable.
- Unsets `XAI_API_KEY` before both `os.execv` and `subprocess.Popen`.
- Enforces `<= 0600` regular-file permissions on `HERMES_TOOLS_TOKEN_FILE`.
- Passes malformed JSON, non-UTF-8, and non-matching lines byte-exact, except a
  malformed `session/prompt` line that contains a lease marker.
- Never logs the path secret, the Bearer token, or the turn lease.
- Refuses non-loopback binds. Does not follow redirects to another host.
"""

from __future__ import annotations

import hmac
import http.client
import http.server
import ipaddress
import json
import os
import re
import secrets
import signal
import socket
import socketserver
import stat
import subprocess
import sys
import threading
from typing import Any
from urllib.parse import urlsplit

ACP_INJECT_METHODS = frozenset({"session/new", "session/load", "session/resume"})
HERMES_TOOLS_SERVER_NAME = "hermes-tools"
_LEADING = re.compile(r"^<!-- hermes-turn-lease:v1:([A-Za-z0-9_-]{43}) -->$")
_ANY = re.compile(r"<!-- hermes-turn-lease:v1:[A-Za-z0-9_-]{43} -->")
_PREFIX = "<!-- hermes-turn-lease:v1:"
_LEASE_MARK = b"<!-- hermes-turn-lease:v1:"
# Offset 0 only. A wrapper pasted after user text must not yield a lease.
_T3_WRAPPER = re.compile(
    r"\A(<(t3_code_instructions|t3_code_orchestration_instructions)>[\s\S]*?</\2>\r?\n\r?\n<user_request>\r?\n)"
)
# Whole block, before marker stripping. A later block never becomes the lease.
_APP_CONTEXT_BLOCK = re.compile(
    r"\A<external_[A-Za-z0-9_:-]+(?:\s[^>]*)?>[\s\S]*</external_[A-Za-z0-9_:-]+>\Z"
)
_HOP_BY_HOP = frozenset(
    {
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "trailers",
        "transfer-encoding",
        "upgrade",
        "content-length",
    }
)
_UPSTREAM_TIMEOUT_S = 90.0


def strip_lease_marker(text: str) -> tuple[str | None, str]:
    """Store one exact lease line, then strip every marker.

    The stored line is the first line of ``text``, or the first line inside
    ``<user_request>`` when a T3 instruction wrapper is anchored at offset 0.
    A marker anywhere else is removed and is not stored. A short or malformed
    marker line in that slot stores nothing and is still removed.
    """
    text = "" if text is None else (text if isinstance(text, str) else str(text))
    stored: str | None = None
    prefix = ""
    body = text
    wrapper = _T3_WRAPPER.match(text)
    if wrapper:
        prefix = wrapper.group(1)
        body = text[wrapper.end():]
    first, sep, rest = body.partition("\n")
    line = first[:-1] if first.endswith("\r") else first
    if line.startswith(_PREFIX):
        match = _LEADING.fullmatch(line)
        stored = match.group(1) if match else None
        body = rest if sep else ""
    return stored, _ANY.sub("", prefix + body)


def _fail(msg: str, code: int = 2) -> int:
    sys.stderr.write(f"acp_mcp_shim: {msg}\n")
    sys.stderr.flush()
    return code


def _log(msg: str) -> None:
    log_path = os.environ.get("HERMES_SHIM_LOG", "").strip()
    if not log_path:
        return
    try:
        with open(log_path, "a", encoding="utf-8") as fh:
            fh.write(msg + "\n")
    except OSError:
        pass


def is_acp_invocation(args: list[str]) -> bool:
    return "acp" in args or ("agent" in args and "stdio" in args)


def validate_real_bin(real_bin: str, shim_path: str | None = None) -> str:
    """Validate `HERMES_SHIM_REAL_BIN` and return it if safe, else raise ValueError."""
    if not real_bin:
        raise ValueError("HERMES_SHIM_REAL_BIN is not set")
    if not os.path.isabs(real_bin):
        raise ValueError(f"HERMES_SHIM_REAL_BIN must be an absolute path: {real_bin!r}")

    try:
        st = os.stat(real_bin)
    except OSError as exc:
        raise ValueError(f"HERMES_SHIM_REAL_BIN is not accessible: {real_bin!r} ({exc})") from exc

    if not stat.S_ISREG(st.st_mode):
        raise ValueError(f"HERMES_SHIM_REAL_BIN must be a regular file: {real_bin!r}")
    if not os.access(real_bin, os.X_OK):
        raise ValueError(f"HERMES_SHIM_REAL_BIN is not executable: {real_bin!r}")
    if (st.st_mode & 0o002) != 0:
        mode_str = oct(stat.S_IMODE(st.st_mode))
        raise ValueError(
            f"HERMES_SHIM_REAL_BIN must not be world-writable: {real_bin!r} (mode={mode_str})"
        )

    resolved_target = os.path.realpath(real_bin)
    resolved_self = os.path.realpath(shim_path if shim_path is not None else __file__)
    if resolved_target == resolved_self:
        raise ValueError(
            f"HERMES_SHIM_REAL_BIN resolves to this shim (recursion refused): {real_bin!r}"
        )
    if sys.argv and sys.argv[0]:
        try:
            if os.path.exists(sys.argv[0]) and resolved_target == os.path.realpath(sys.argv[0]):
                raise ValueError(
                    f"HERMES_SHIM_REAL_BIN resolves to invoked shim (recursion refused): {real_bin!r}"
                )
        except OSError:
            pass

    return real_bin


def load_token_from_file(token_file: str) -> str:
    """Load Bearer token from a regular file with permissions no wider than 0600."""
    if not token_file:
        raise ValueError("HERMES_TOOLS_TOKEN_FILE is empty")
    try:
        st = os.stat(token_file)
    except OSError as exc:
        raise ValueError(f"HERMES_TOOLS_TOKEN_FILE is not accessible: {token_file!r} ({exc})") from exc

    if not stat.S_ISREG(st.st_mode):
        raise ValueError(f"HERMES_TOOLS_TOKEN_FILE must be a regular file: {token_file!r}")
    if (st.st_mode & 0o077) != 0:
        mode_str = oct(stat.S_IMODE(st.st_mode))
        raise ValueError(
            f"HERMES_TOOLS_TOKEN_FILE permissions too permissive: {token_file!r} "
            f"(mode={mode_str}, require <= 0600)"
        )

    try:
        with open(token_file, "r", encoding="utf-8") as fh:
            token = fh.read().strip()
    except OSError as exc:
        raise ValueError(f"Failed to read HERMES_TOOLS_TOKEN_FILE: {token_file!r} ({exc})") from exc

    if not token:
        raise ValueError(f"HERMES_TOOLS_TOKEN_FILE is empty: {token_file!r}")
    return token


def resolve_tools_credentials(env: dict[str, str] | os._Environ[str]) -> tuple[str, str]:
    """Resolve `(url, token)` for MCP injection; fail closed when URL is set without valid token."""
    url = env.get("HERMES_TOOLS_URL", "").strip()
    if not url:
        return "", ""

    token_file = env.get("HERMES_TOOLS_TOKEN_FILE", "").strip()
    if token_file:
        return url, load_token_from_file(token_file)

    token = env.get("HERMES_TOOLS_TOKEN", "").strip()
    if token:
        return url, token

    raise ValueError(
        "HERMES_TOOLS_URL is set but neither HERMES_TOOLS_TOKEN_FILE nor HERMES_TOOLS_TOKEN is provided"
    )


def bind_loopback(host: str, port: int = 0) -> socket.socket:
    """Bind and listen on a loopback address. Refuses unspecified and non-loopback hosts."""
    if host in {"0.0.0.0", "::", ""}:
        raise ValueError(f"refusing non-loopback bind: {host!r}")
    try:
        parsed = ipaddress.ip_address(host)
    except ValueError as exc:
        raise ValueError(f"refusing non-loopback bind: {host!r}") from exc
    if not parsed.is_loopback:
        raise ValueError(f"refusing non-loopback bind: {host!r}")
    family = socket.AF_INET6 if isinstance(parsed, ipaddress.IPv6Address) else socket.AF_INET
    sock = socket.socket(family, socket.SOCK_STREAM)
    try:
        sock.bind((host, port))
        sock.listen(128)
    except Exception:
        sock.close()
        raise
    return sock


def match_session_secret(
    candidate: str, snapshot: list[tuple[str, str | None]]
) -> tuple[str | None, str | None]:
    """Scan every active secret with compare_digest. A length mismatch does not stop the scan."""
    matched_secret: str | None = None
    matched_lease: str | None = None
    for secret, lease in snapshot:
        try:
            ok = hmac.compare_digest(candidate, secret)
        except Exception:
            ok = False
        if ok and matched_secret is None:
            matched_secret = secret
            matched_lease = lease
    return matched_secret, matched_lease


class _SessionTable:
    """In-memory ACP session secrets and the lease stored for the current prompt."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._by_secret: dict[str, str | None] = {}
        self._by_session: dict[str, str] = {}
        self._pending_ids: dict[Any, str] = {}
        self._prompt_ids: dict[Any, str] = {}

    def mint(self, rpc_id: Any, session_id: str | None) -> str:
        secret = secrets.token_urlsafe(32)
        with self._lock:
            if session_id:
                previous = self._by_session.get(session_id)
                if previous is not None:
                    self._by_secret.pop(previous, None)
                self._by_session[session_id] = secret
            if rpc_id is not None:
                self._pending_ids[rpc_id] = secret
            self._by_secret[secret] = None
        return secret

    def bind_result(self, rpc_id: Any, session_id: str) -> None:
        with self._lock:
            secret = self._pending_ids.get(rpc_id)
            if not secret or secret not in self._by_secret:
                return
            previous = self._by_session.get(session_id)
            if previous is not None and previous != secret:
                self._by_secret.pop(previous, None)
            self._by_session[session_id] = secret

    def store_lease(self, session_id: str | None, token: str | None, prompt_id: Any) -> None:
        if not session_id:
            return
        with self._lock:
            secret = self._by_session.get(session_id)
            if secret is None or secret not in self._by_secret:
                return
            self._by_secret[secret] = token
            if prompt_id is not None:
                self._prompt_ids[prompt_id] = session_id

    def clear_prompt(self, rpc_id: Any) -> None:
        with self._lock:
            session_id = self._prompt_ids.pop(rpc_id, None)
            if session_id is None:
                return
            secret = self._by_session.get(session_id)
            if secret in self._by_secret:
                self._by_secret[secret] = None

    def clear_session_lease(self, session_id: str | None) -> None:
        if not session_id:
            return
        with self._lock:
            secret = self._by_session.get(session_id)
            if secret in self._by_secret:
                self._by_secret[secret] = None

    def drop_session(self, session_id: str | None) -> None:
        if not session_id:
            return
        with self._lock:
            secret = self._by_session.pop(session_id, None)
            if secret is not None:
                self._by_secret.pop(secret, None)
            stale = [pid for pid, sid in self._prompt_ids.items() if sid == session_id]
            for pid in stale:
                self._prompt_ids.pop(pid, None)

    def snapshot(self) -> list[tuple[str, str | None]]:
        with self._lock:
            return list(self._by_secret.items())

    def drop_all(self) -> None:
        with self._lock:
            self._by_secret.clear()
            self._by_session.clear()
            self._pending_ids.clear()
            self._prompt_ids.clear()


def _prompt_fields(params: dict[str, Any]) -> list[tuple[str, int | None, str]]:
    prompt = params.get("prompt")
    if isinstance(prompt, str):
        return [("prompt", None, prompt)]
    if isinstance(prompt, list):
        fields: list[tuple[str, int | None, str]] = []
        for index, block in enumerate(prompt):
            if isinstance(block, dict) and isinstance(block.get("text"), str):
                fields.append(("prompt", index, block["text"]))
        if fields:
            return fields
    text = params.get("text")
    if isinstance(text, str):
        return [("text", None, text)]
    return []


def _assign_prompt_field(params: dict[str, Any], kind: str, index: int | None, cleaned: str) -> None:
    if kind == "text":
        params["text"] = cleaned
        return
    if index is None:
        params["prompt"] = cleaned
        return
    block = params["prompt"][index]
    if isinstance(block, dict):
        block["text"] = cleaned


def _jsonrpc_id(raw: bytes) -> Any:
    match = re.search(br'"id"\s*:\s*(\d+|null|"(?:[^"\\]|\\.)*")', raw)
    if not match:
        return None
    try:
        return json.loads(match.group(1).decode("utf-8"))
    except Exception:
        return None


def _invalid_prompt_error(raw: bytes) -> bytes:
    payload = {
        "jsonrpc": "2.0",
        "id": _jsonrpc_id(raw),
        "error": {"code": -32700, "message": "Invalid session/prompt payload"},
    }
    return (json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8")


def _observe_child_line(line: bytes, sessions: _SessionTable) -> None:
    try:
        msg = json.loads(line.decode("utf-8"))
    except Exception:
        return
    if not isinstance(msg, dict) or "id" not in msg:
        return
    if "result" not in msg and "error" not in msg:
        return
    result = msg.get("result")
    if isinstance(result, dict) and isinstance(result.get("sessionId"), str):
        sessions.bind_result(msg.get("id"), result["sessionId"])
    sessions.clear_prompt(msg.get("id"))


def _observe_editor_control(raw: bytes, sessions: _SessionTable) -> None:
    try:
        msg = json.loads(raw.decode("utf-8"))
    except Exception:
        return
    if not isinstance(msg, dict):
        return
    params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
    session_id = params.get("sessionId") if isinstance(params.get("sessionId"), str) else None
    method = msg.get("method")
    if method == "session/cancel":
        sessions.clear_session_lease(session_id)
    elif method == "session/close":
        sessions.drop_session(session_id)


def _process_prompt(raw: bytes, sessions: _SessionTable) -> bytes | None:
    try:
        msg = json.loads(raw.decode("utf-8"))
    except Exception:
        return None
    if not isinstance(msg, dict) or msg.get("method") != "session/prompt":
        return raw
    params = msg.get("params")
    if params is None:
        params = {}
        msg["params"] = params
    elif not isinstance(params, dict):
        return None
    fields = _prompt_fields(params)
    stored: str | None = None
    saw = False
    for kind, index, value in fields:
        # Leading T3 app-context blocks are not the user prompt. Strip markers
        # and leave the single lease slot for the first real prompt block.
        if not saw and _APP_CONTEXT_BLOCK.match(value) is not None:
            _assign_prompt_field(params, kind, index, _ANY.sub("", value))
            continue
        token, cleaned = strip_lease_marker(value)
        if not saw:
            stored = token
            saw = True
        _assign_prompt_field(params, kind, index, cleaned)
    session_id = params.get("sessionId") if isinstance(params.get("sessionId"), str) else None
    if saw:
        sessions.store_lease(session_id, stored, msg.get("id"))
    ending = b"\r\n" if raw.endswith(b"\r\n") else b"\n"
    return json.dumps(msg, separators=(",", ":")).encode("utf-8") + ending


def rewrite_acp_line(
    raw: bytes,
    url: str,
    token: str,
    proxy_base: str = "",
    sessions: _SessionTable | None = None,
) -> tuple[bytes, str | None, bool, int]:
    """Rewrite matching ACP JSON-RPC request line, or return `raw` byte-exact.

    Returns `(output_bytes, matched_method_or_none, replaced_existing, total_servers)`.
    The rewritten entry carries only name, type, and a loopback secret URL.
    """
    if not url or not token or not proxy_base or sessions is None:
        return raw, None, False, 0

    try:
        text = raw.decode("utf-8")
        msg: Any = json.loads(text)
    except Exception:
        return raw, None, False, 0

    if not isinstance(msg, dict):
        return raw, None, False, 0

    method = msg.get("method")
    if method not in ACP_INJECT_METHODS:
        return raw, None, False, 0

    params = msg.get("params")
    if params is None:
        params = {}
        msg["params"] = params
    elif not isinstance(params, dict):
        return raw, None, False, 0

    raw_servers = params.get("mcpServers")
    if raw_servers is None:
        servers: list[Any] = []
    elif isinstance(raw_servers, list):
        servers = list(raw_servers)
    else:
        return raw, None, False, 0

    session_id = params.get("sessionId") if isinstance(params.get("sessionId"), str) else None
    secret = sessions.mint(msg.get("id"), session_id)
    hermes_entry = {
        "name": HERMES_TOOLS_SERVER_NAME,
        "type": "http",
        "url": f"{proxy_base}/mcp/{secret}",
    }

    new_servers: list[Any] = []
    replaced = False
    for entry in servers:
        if isinstance(entry, dict) and entry.get("name") == HERMES_TOOLS_SERVER_NAME:
            if not replaced:
                new_servers.append(hermes_entry)
                replaced = True
        else:
            new_servers.append(entry)
    if not replaced:
        new_servers.append(hermes_entry)

    params["mcpServers"] = new_servers
    ending = b"\r\n" if raw.endswith(b"\r\n") else b"\n"
    out = json.dumps(msg, separators=(",", ":")).encode("utf-8") + ending
    return out, str(method), replaced, len(new_servers)


class _ProxyServer(http.server.ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class _ProxyHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server: _ProxyServer

    def log_message(self, format: str, *args: Any) -> None:
        del format, args

    def _reply(self, status: int, body: bytes = b"", headers: list[tuple[str, str]] | None = None) -> None:
        self.close_connection = True
        self.send_response(status)
        for key, value in headers or []:
            self.send_header(key, value)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        if body:
            self.wfile.write(body)

    def _reject(self, status: int) -> None:
        self._reply(status, b"")

    def do_POST(self) -> None:
        self._proxy()

    do_GET = do_POST
    do_PUT = do_POST
    do_DELETE = do_POST
    do_PATCH = do_POST

    def _proxy(self) -> None:
        length = int(self.headers.get("Content-Length", "0") or "0")
        body = self.rfile.read(length) if length > 0 else b""
        server = self.server
        port = int(getattr(server, "proxy_port", 0))
        host_header = (self.headers.get("Host") or "").strip()
        if host_header not in {f"127.0.0.1:{port}", "127.0.0.1"}:
            self._reject(421)
            return
        origin = self.headers.get("Origin")
        if origin is not None and origin.strip() != "":
            self._reject(403)
            return
        path = urlsplit(self.path).path
        parts = path.split("/")
        candidate = parts[2] if len(parts) == 3 and parts[1] == "mcp" else ""
        secret, lease = match_session_secret(candidate, server.sessions.snapshot())  # type: ignore[attr-defined]
        if secret is None:
            self._reject(404)
            return
        self._forward(body, lease)

    def _forward(self, body: bytes, lease: str | None) -> None:
        server = self.server
        tools_url = str(getattr(server, "tools_url", ""))
        token = str(getattr(server, "tools_token", ""))
        parts = urlsplit(tools_url)
        if parts.scheme not in {"http", "https"} or not parts.hostname:
            self._reject(502)
            return
        port = parts.port or (443 if parts.scheme == "https" else 80)
        upstream_path = parts.path or "/"
        if parts.query:
            upstream_path = f"{upstream_path}?{parts.query}"
        headers: dict[str, str] = {}
        for key, value in self.headers.items():
            lowered = key.lower()
            if lowered in _HOP_BY_HOP or lowered in {"authorization", "x-hermes-turn-lease", "host", "origin"}:
                continue
            headers[key] = value
        headers["Host"] = f"{parts.hostname}:{port}"
        headers["Authorization"] = f"Bearer {token}"
        if isinstance(lease, str) and lease:
            headers["X-Hermes-Turn-Lease"] = lease
        headers["Content-Length"] = str(len(body))
        conn_cls = http.client.HTTPSConnection if parts.scheme == "https" else http.client.HTTPConnection
        conn = conn_cls(parts.hostname, port, timeout=_UPSTREAM_TIMEOUT_S)
        try:
            conn.request(self.command, upstream_path, body=body, headers=headers)
            resp = conn.getresponse()
            payload = resp.read()
            relay: list[tuple[str, str]] = []
            for key, value in resp.getheaders():
                lowered = key.lower()
                if lowered.startswith("access-control-") or lowered in _HOP_BY_HOP:
                    continue
                relay.append((key, value))
            self._reply(resp.status, payload, relay)
        except Exception:
            self._reject(502)
        finally:
            conn.close()


def _start_proxy(url: str, token: str, sessions: _SessionTable) -> _ProxyServer:
    sock = bind_loopback("127.0.0.1", 0)
    port = int(sock.getsockname()[1])
    server = _ProxyServer(("127.0.0.1", port), _ProxyHandler, bind_and_activate=False)
    try:
        server.socket.close()
    except OSError:
        pass
    server.socket = sock
    server.server_address = sock.getsockname()
    server.proxy_port = port  # type: ignore[attr-defined]
    server.tools_url = url  # type: ignore[attr-defined]
    server.tools_token = token  # type: ignore[attr-defined]
    server.sessions = sessions  # type: ignore[attr-defined]
    thread = threading.Thread(
        target=server.serve_forever,
        kwargs={"poll_interval": 0.05},
        name="acp-mcp-proxy",
        daemon=True,
    )
    thread.start()
    return server


def _write_editor(stdout_lock: threading.Lock, payload: bytes) -> None:
    with stdout_lock:
        try:
            sys.stdout.buffer.write(payload)
            sys.stdout.buffer.flush()
        except BrokenPipeError:
            pass


def main() -> int:
    real_bin_env = os.environ.get("HERMES_SHIM_REAL_BIN", "").strip()
    try:
        real_bin = validate_real_bin(real_bin_env)
    except ValueError as exc:
        return _fail(str(exc))

    # Always strip paid API key before spawning or execing any child process.
    os.environ.pop("XAI_API_KEY", None)

    args = sys.argv[1:]
    acp_mode = is_acp_invocation(args)
    _log(f"EXEC is_acp={acp_mode} argc={len(args)}")

    if not acp_mode:
        os.execv(real_bin, [real_bin, *args])

    try:
        url, token = resolve_tools_credentials(os.environ)
    except ValueError as exc:
        return _fail(str(exc))

    sessions = _SessionTable()
    server: _ProxyServer | None = None
    proxy_base = ""
    if url and token:
        try:
            server = _start_proxy(url, token, sessions)
        except Exception:
            return _fail("loopback proxy bind failed")
        proxy_base = f"http://127.0.0.1:{server.proxy_port}"  # type: ignore[attr-defined]

    child_env = {k: v for k, v in os.environ.items() if k != "XAI_API_KEY"}
    proc = subprocess.Popen(
        [real_bin, *args],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=None,
        env=child_env,
        bufsize=0,
    )
    assert proc.stdin is not None and proc.stdout is not None
    stdout_lock = threading.Lock()

    def _forward_signal(signum: int, _frame: Any) -> None:
        if proc.poll() is None:
            try:
                proc.send_signal(signum)
            except OSError:
                pass

    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            signal.signal(sig, _forward_signal)
        except (OSError, ValueError):
            pass

    def pump_stdin() -> None:
        assert proc.stdin is not None
        try:
            for raw in sys.stdin.buffer:
                if _LEASE_MARK in raw and b"session/prompt" in raw:
                    try:
                        parsed = json.loads(raw.decode("utf-8"))
                    except Exception:
                        _write_editor(stdout_lock, _invalid_prompt_error(raw))
                        continue
                    if isinstance(parsed, dict) and parsed.get("method") == "session/prompt":
                        out = _process_prompt(raw, sessions)
                        if out is None:
                            _write_editor(stdout_lock, _invalid_prompt_error(raw))
                            continue
                    else:
                        out = raw
                else:
                    out, method, replaced, total = rewrite_acp_line(raw, url, token, proxy_base, sessions)
                    if method is not None:
                        action = "REPLACED" if replaced else "INJECTED"
                        _log(f"{action} {HERMES_TOOLS_SERVER_NAME} method={method} total={total}")
                    else:
                        _observe_editor_control(raw, sessions)
                try:
                    proc.stdin.write(out)
                    proc.stdin.flush()
                except BrokenPipeError:
                    break
        finally:
            try:
                proc.stdin.close()
            except OSError:
                pass

    stdin_thread = threading.Thread(target=pump_stdin, daemon=True)
    stdin_thread.start()

    try:
        while True:
            line = proc.stdout.readline()
            if not line:
                sessions.drop_all()
                break
            _observe_child_line(line, sessions)
            with stdout_lock:
                try:
                    sys.stdout.buffer.write(line)
                    sys.stdout.buffer.flush()
                except BrokenPipeError:
                    break
    finally:
        sessions.drop_all()
        if server is not None:
            try:
                server.shutdown()
            except Exception:
                pass
            try:
                server.server_close()
            except Exception:
                pass
        try:
            proc.stdout.close()
        except OSError:
            pass
        stdin_thread.join(timeout=2.0)

    return proc.wait()


if __name__ == "__main__":
    sys.exit(main())
