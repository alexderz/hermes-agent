#!/usr/bin/env python3
"""Stdio ACP shim injecting authenticated Streamable HTTP `hermes-tools` MCP.

For non-ACP invocations, replaces this process via `os.execv` preserving argv
verbatim. In ACP mode (`acp` or `agent` + `stdio` in argv), preserves argv
verbatim without mutating flags (never adds `--agent`), spawns the real binary
on stdio, and injects or replaces (never duplicates) the `hermes-tools` HTTP
MCP server entry in JSON-RPC `session/new`, `session/load`, and `session/resume`
messages using a Bearer token loaded from a `0600` token file at runtime.

Security invariants:
- Validates `HERMES_SHIM_REAL_BIN` is absolute, exists, is a regular executable
  file, does not resolve to this shim (preventing exec recursion), and is not
  world-writable.
- Unsets `XAI_API_KEY` before both `os.execv` and `subprocess.Popen`.
- Enforces `<= 0600` regular-file permissions on `HERMES_TOOLS_TOKEN_FILE`.
- Passes malformed JSON, non-UTF-8, and non-matching lines byte-exact.
- Never logs tokens or Authorization headers.
"""

from __future__ import annotations

import json
import os
import signal
import stat
import subprocess
import sys
import threading
from typing import Any

ACP_INJECT_METHODS = frozenset({"session/new", "session/load", "session/resume"})
HERMES_TOOLS_SERVER_NAME = "hermes-tools"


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


def rewrite_acp_line(raw: bytes, url: str, token: str) -> tuple[bytes, str | None, bool, int]:
    """Rewrite matching ACP JSON-RPC request line, or return `raw` byte-exact.

    Returns `(output_bytes, matched_method_or_none, replaced_existing, total_servers)`.
    """
    if not url or not token:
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

    hermes_entry = {
        "name": HERMES_TOOLS_SERVER_NAME,
        "type": "http",
        "url": url,
        "headers": [{"name": "Authorization", "value": f"Bearer {token}"}],
    }

    new_servers: list[Any] = []
    replaced = False
    for entry in servers:
        if isinstance(entry, dict) and entry.get("name") == HERMES_TOOLS_SERVER_NAME:
            if not replaced:
                new_servers.append(hermes_entry)
                replaced = True
            # Drop any duplicate hermes-tools entries.
        else:
            new_servers.append(entry)
    if not replaced:
        new_servers.append(hermes_entry)

    params["mcpServers"] = new_servers
    ending = b"\r\n" if raw.endswith(b"\r\n") else b"\n"
    out = json.dumps(msg, separators=(",", ":")).encode("utf-8") + ending
    return out, str(method), replaced, len(new_servers)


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
                out, method, replaced, total = rewrite_acp_line(raw, url, token)
                if method is not None:
                    action = "REPLACED" if replaced else "INJECTED"
                    _log(f"{action} {HERMES_TOOLS_SERVER_NAME} method={method} total={total}")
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
            chunk = proc.stdout.read(65536)
            if not chunk:
                break
            try:
                sys.stdout.buffer.write(chunk)
                sys.stdout.buffer.flush()
            except BrokenPipeError:
                break
    finally:
        try:
            proc.stdout.close()
        except OSError:
            pass
        stdin_thread.join(timeout=2.0)

    return proc.wait()


if __name__ == "__main__":
    sys.exit(main())
