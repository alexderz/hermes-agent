"""Security and functional tests for the authenticated hermes-tools Streamable HTTP server."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import inspect
import ipaddress
import json
import logging
import os
import signal
import socket
import stat
import time
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from agent.transports import hermes_tools_http as hth
from agent.transports.hermes_tools_mcp_server import EXPOSED_TOOLS
from gateway import hermes_tools_http_lifecycle as lifecycle

MCP_HEADERS = {
    "Accept": "application/json, text/event-stream",
    "Content-Type": "application/json",
}


def _rpc(method: str, params: dict[str, Any] | None = None, req_id: int = 1) -> dict[str, Any]:
    payload: dict[str, Any] = {"jsonrpc": "2.0", "id": req_id, "method": method}
    if params is not None:
        payload["params"] = params
    return payload


def _init_payload() -> dict[str, Any]:
    return _rpc(
        "initialize",
        {
            "protocolVersion": "2025-03-26",
            "capabilities": {},
            "clientInfo": {"name": "pytest-client", "version": "1.0"},
        },
    )


def _make_audit_capture(name: str) -> tuple[logging.Logger, list[str]]:
    records: list[str] = []

    class _ListHandler(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record.getMessage())

    audit_log = logging.getLogger(f"test.hermes_tools_http.audit.{name}")
    audit_log.handlers.clear()
    audit_log.setLevel(logging.INFO)
    audit_log.propagate = False
    audit_log.addHandler(_ListHandler())
    return audit_log, records


def _synthetic_tool_defs() -> dict[str, dict[str, Any]]:
    return {
        "skills_list": {
            "name": "skills_list",
            "description": "List available skills.",
            "parameters": {
                "type": "object",
                "properties": {
                    "category": {"type": "string"},
                    "secret_extra": {"type": "string"},
                },
            },
        },
        "skill_view": {
            "name": "skill_view",
            "description": "View a skill document.",
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "file_path": {"type": "string"},
                },
                "required": ["name"],
            },
        },
        "web_search": {
            "name": "web_search",
            "description": "Search the web.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string"},
                    "limit": {"type": "integer"},
                },
                "required": ["query"],
            },
        },
        "web_extract": {
            "name": "web_extract",
            "description": "Extract web page contents.",
            "parameters": {
                "type": "object",
                "properties": {
                    "urls": {"type": "array"},
                    "char_limit": {"type": "integer"},
                    "format": {"type": "string"},
                },
                "required": ["urls"],
            },
        },
        "vision_analyze": {
            "name": "vision_analyze",
            "description": "Analyze an image.",
            "parameters": {
                "type": "object",
                "properties": {
                    "image_url": {"type": "string"},
                    "question": {"type": "string"},
                    "region": {"type": "array"},
                },
                "required": ["image_url", "question"],
            },
        },
    }


@asynccontextmanager
async def _open_asgi_client(asgi_app: hth.HermesToolsHTTPASGI, *, client_ip: str = "127.0.0.1"):
    inner = asgi_app.app
    async with inner.router.lifespan_context(inner):
        transport = httpx.ASGITransport(app=asgi_app, client=(client_ip, 54321))
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8765") as client:
            yield client


def _free_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


# ---------------------------------------------------------------------------
# 1. Frozen 5-tool allowlist & HTTP-specific instructions
# ---------------------------------------------------------------------------


class TestAllowlistAndInstructions:
    def test_exact_frozen_five_tool_allowlist(self):
        expected = frozenset({"skills_list", "skill_view", "web_search", "web_extract", "vision_analyze"})
        assert hth.HTTP_EXPOSED_TOOLS == expected
        assert hth.HTTP_EXPOSED_TOOLS.issubset(set(EXPOSED_TOOLS))
        assert frozenset(hth.HTTP_EXPOSED_TOOLS_ORDERED) == expected
        assert set(hth.HTTP_TOOL_ALLOWED_PARAMS.keys()) == expected

    def test_excluded_tools_never_in_allowlist(self):
        excluded = {
            "terminal",
            "execute_code",
            "read_file",
            "write_file",
            "patch",
            "search_files",
            "memory",
            "skill_manage",
            "delegate_task",
            "cronjob_manage",
            "manage_connections",
            "browser_exec",
            "computer_use",
            "text_to_speech",
            "image_generate",
            "intercom",
            "kanban_complete",
            "kanban_create",
            "kanban_list",
        }
        assert not (excluded & hth.HTTP_EXPOSED_TOOLS)

    def test_http_server_instructions_do_not_mention_stdio_capabilities(self):
        lowered = hth.HTTP_SERVER_INSTRUCTIONS.lower()
        for forbidden in ("delegat", "memory", "codex", "cross-session"):
            assert forbidden not in lowered


# ---------------------------------------------------------------------------
# 2. Strict literal-IP bind validation & DNS rebinding protection
# ---------------------------------------------------------------------------


class TestBindValidation:
    @pytest.mark.parametrize(
        "host",
        [
            "127.0.0.1",
            "::1",
            "10.0.0.1",
            "172.16.0.1",
            "192.168.1.1",
            "100.64.0.1",
            "fd00::1",
        ],
    )
    def test_accepts_private_and_loopback_literal_ips(self, host):
        assert hth.validate_bind_host(host, check_local_interface=False) == str(
            ipaddress.ip_address(host)
        )

    def test_accepts_loopback_with_local_interface_check(self):
        assert hth.validate_bind_host("127.0.0.1", check_local_interface=True) == "127.0.0.1"

    @pytest.mark.parametrize(
        "bad_host",
        [
            "",
            " 127.0.0.1",
            "localhost",
            "example.com",
            "0.0.0.0",
            "::",
            "::ffff:127.0.0.1",
            "::ffff:10.0.0.1",
            "::ffff:0:127.0.0.1",
            "192.0.2.1",  # RFC5737 TEST-NET-1
            "198.51.100.1",  # RFC5737 TEST-NET-2
            "203.0.113.1",  # RFC5737 TEST-NET-3
            "8.8.8.8",
            "169.254.169.254",
            "fe80::1",
            "fe80::1%lo",
            "2001:db8::1",
            "[::1]",
        ],
    )
    def test_rejects_disallowed_bind_hosts(self, bad_host):
        with pytest.raises(ValueError):
            hth.validate_bind_host(bad_host, check_local_interface=False)

    def test_rejects_private_ip_not_assigned_to_local_interface(self, monkeypatch):
        monkeypatch.setattr(
            hth,
            "_get_local_interface_ips",
            lambda: frozenset({ipaddress.ip_address("127.0.0.1")}),
        )
        with pytest.raises(ValueError, match="local network interface"):
            hth.validate_bind_host("10.255.255.254", check_local_interface=True)


# ---------------------------------------------------------------------------
# 3. Token store: create, force rotate, revoke, list, perms, mtime & SIGHUP
# ---------------------------------------------------------------------------


class TestHostTokenStore:
    def test_create_permissions_hash_only_and_audit(self, tmp_path):
        store_dir = tmp_path / "tokens_dir"
        store_path = store_dir / "hermes-tools-tokens.json"
        audit_log, audit_lines = _make_audit_capture("store_create")

        created = hth.create_host_token(
            store_path,
            "peer-alpha",
            allowed_tools=["skills_list", "web_search"],
            audit_logger=audit_log,
        )
        token = created["token"]
        assert len(token) >= 40  # 256-bit urlsafe base64
        assert created["host_id"] == "peer-alpha"
        assert created["allowed_tools"] == ["skills_list", "web_search"]
        assert created["replaced"] is False

        if os.name == "posix":
            assert stat.S_IMODE(store_dir.stat().st_mode) == 0o700
            assert stat.S_IMODE(store_path.stat().st_mode) == 0o600

        raw_text = store_path.read_text(encoding="utf-8")
        assert token not in raw_text
        expected_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
        stored = json.loads(raw_text)
        assert stored["peer-alpha"]["sha256"] == expected_hash
        assert stored["peer-alpha"]["revoked"] is False

        # Audit entry emitted without token or hash.
        assert len(audit_lines) == 1
        event = json.loads(audit_lines[0])
        assert event["action"] == "token_create"
        assert event["host_id"] == "peer-alpha"
        assert token not in audit_lines[0]
        assert expected_hash not in audit_lines[0]

    def test_create_rejects_disallowed_tools(self, tmp_path):
        store_path = tmp_path / "hermes-tools-tokens.json"
        with pytest.raises(ValueError, match="Disallowed"):
            hth.create_host_token(store_path, "peer-bad", allowed_tools=["skills_list", "terminal"])
        with pytest.raises(ValueError):
            hth.create_host_token(store_path, "peer-empty", allowed_tools=[])

    def test_force_false_fails_and_force_true_replaces_atomically(self, tmp_path):
        store_path = tmp_path / "hermes-tools-tokens.json"
        first = hth.create_host_token(store_path, "peer-rot")
        store = hth.HostTokenStore(store_path)
        assert store.verify(first["token"]) is not None

        with pytest.raises(hth.HostTokenExistsError):
            hth.create_host_token(store_path, "peer-rot", force=False)

        second = hth.create_host_token(store_path, "peer-rot", force=True)
        assert second["replaced"] is True
        assert second["token"] != first["token"]
        # Zero overlap window: old token fails immediately, new token succeeds.
        assert store.verify(first["token"]) is None
        rec = store.verify(second["token"])
        assert rec is not None and rec.host_id == "peer-rot"

    def test_revoke_preserves_history_and_list_hides_hashes(self, tmp_path):
        store_path = tmp_path / "hermes-tools-tokens.json"
        audit_log, audit_lines = _make_audit_capture("store_revoke")
        created = hth.create_host_token(store_path, "peer-rev", audit_logger=audit_log)
        store = hth.HostTokenStore(store_path)
        assert store.verify(created["token"]) is not None

        revoked = hth.revoke_host_token(store_path, "peer-rev", audit_logger=audit_log)
        assert revoked["revoked"] is True
        assert revoked["revoked_at"]

        # Immediate rejection via mtime/stat reload.
        assert store.verify(created["token"]) is None

        # Raw file still holds entry with revoked=true and original sha256 history.
        raw = json.loads(store_path.read_text(encoding="utf-8"))
        assert raw["peer-rev"]["revoked"] is True
        assert raw["peer-rev"]["sha256"] == hashlib.sha256(created["token"].encode()).hexdigest()

        # list_host_tokens omits hashes and tokens.
        listed = hth.list_host_tokens(store_path)
        assert len(listed) == 1
        assert listed[0]["host_id"] == "peer-rev"
        assert listed[0]["revoked"] is True
        assert "sha256" not in listed[0]
        assert "token" not in listed[0]

        # Audit log recorded token_revoke without leaking token.
        assert any(json.loads(line).get("action") == "token_revoke" for line in audit_lines)
        for line in audit_lines:
            assert created["token"] not in line

    def test_constant_time_full_scan_without_early_exit(self, tmp_path, monkeypatch):
        store_path = tmp_path / "hermes-tools-tokens.json"
        t1 = hth.create_host_token(store_path, "host-a")["token"]
        hth.create_host_token(store_path, "host-b")
        hth.create_host_token(store_path, "host-c")
        store = hth.HostTokenStore(store_path)

        calls = 0
        real_compare = hmac.compare_digest

        def _counting_compare(a, b):
            nonlocal calls
            calls += 1
            return real_compare(a, b)

        monkeypatch.setattr(hth.hmac, "compare_digest", _counting_compare)
        matched = store.verify(t1)
        assert matched is not None and matched.host_id == "host-a"
        assert calls == 3  # scanned all 3 active hashes without early exit

    @pytest.mark.skipif(not hasattr(signal, "SIGHUP"), reason="POSIX SIGHUP required")
    def test_sighup_forces_reload_even_without_stat_change(self, tmp_path):
        store_path = tmp_path / "hermes-tools-tokens.json"
        first = hth.create_host_token(store_path, "peer-hup")["token"]
        store = hth.HostTokenStore(store_path)
        assert store.verify(first) is not None
        before_reloads = store.reload_count

        assert store.install_sighup_handler() is True
        try:
            # Mutate file content in place (same inode) and restore exact mtime.
            orig_stat = store_path.stat()
            data = json.loads(store_path.read_text(encoding="utf-8"))
            new_token = "s" * len(first)
            data["peer-hup"]["sha256"] = hashlib.sha256(new_token.encode()).hexdigest()
            serialized = json.dumps(data, indent=2)
            with open(store_path, "w", encoding="utf-8") as f:
                f.write(serialized)
            os.utime(store_path, ns=(orig_stat.st_atime_ns, orig_stat.st_mtime_ns))

            os.kill(os.getpid(), signal.SIGHUP)
            assert store.sighup_count >= 1
            assert store.verify(first) is None
            assert store.verify(new_token) is not None
            assert store.reload_count > before_reloads
        finally:
            store.uninstall_sighup_handler()


# ---------------------------------------------------------------------------
# 4. Auth middleware, Host/Origin 421, throttling, XFF trust, caps, audit
# ---------------------------------------------------------------------------


class TestHTTPMiddlewareAndSecurity:
    @pytest.mark.asyncio
    async def test_host_and_origin_headers_return_421(self, tmp_path):
        store_path = tmp_path / "tokens.json"
        token = hth.create_host_token(store_path, "peer-1")["token"]
        app, _mcp, _store = hth.create_hermes_tools_http_app(
            host="127.0.0.1",
            port=8765,
            token_store=store_path,
            tool_defs=_synthetic_tool_defs(),
            tool_dispatcher=lambda n, a: "ok",
        )
        async with _open_asgi_client(app) as client:
            auth = {**MCP_HEADERS, "Authorization": f"Bearer {token}"}
            # Invalid Host -> 421
            r_bad_host = await client.post(
                "/mcp", headers={**auth, "Host": "evil.example:8765"}, json=_init_payload()
            )
            assert r_bad_host.status_code == 421
            # Browser Origin header -> 421
            r_origin = await client.post(
                "/mcp",
                headers={**auth, "Host": "127.0.0.1:8765", "Origin": "https://evil.example"},
                json=_init_payload(),
            )
            assert r_origin.status_code == 421
            # Valid Host without port (host) AND with port (host:port) both succeed.
            r_host_only = await client.post(
                "/mcp", headers={**auth, "Host": "127.0.0.1"}, json=_init_payload()
            )
            assert r_host_only.status_code == 200
            r_host_port = await client.post(
                "/mcp", headers={**auth, "Host": "127.0.0.1:8765"}, json=_init_payload()
            )
            assert r_host_port.status_code == 200

        # Verify inner MCP TransportSecuritySettings is also configured strictly.
        assert hth.build_allowed_hosts("127.0.0.1", 8765) == ["127.0.0.1", "127.0.0.1:8765"]
        assert hth.build_allowed_hosts("::1", 8765) == ["[::1]", "[::1]:8765"]

    @pytest.mark.asyncio
    async def test_401_on_missing_wrong_revoked_across_all_mcp_methods(self, tmp_path):
        store_path = tmp_path / "tokens.json"
        token = hth.create_host_token(store_path, "peer-1")["token"]
        app, _mcp, _store = hth.create_hermes_tools_http_app(
            host="127.0.0.1",
            port=8765,
            token_store=store_path,
            auth_failure_max=100,
            tool_defs=_synthetic_tool_defs(),
            tool_dispatcher=lambda n, a: "ok",
        )
        methods = [
            _init_payload(),
            _rpc("tools/list"),
            _rpc("tools/call", {"name": "skills_list", "arguments": {}}),
        ]
        async with _open_asgi_client(app) as client:
            for payload in methods:
                r_missing = await client.post("/mcp", headers=MCP_HEADERS, json=payload)
                assert r_missing.status_code == 401
                assert r_missing.json() == {"error": "unauthorized"}

                r_wrong = await client.post(
                    "/mcp",
                    headers={**MCP_HEADERS, "Authorization": "Bearer wrong-token-value"},
                    json=payload,
                )
                assert r_wrong.status_code == 401
                assert r_wrong.json() == {"error": "unauthorized"}

            hth.revoke_host_token(store_path, "peer-1")
            for payload in methods:
                r_rev = await client.post(
                    "/mcp",
                    headers={**MCP_HEADERS, "Authorization": f"Bearer {token}"},
                    json=payload,
                )
                assert r_rev.status_code == 401
                assert r_rev.json() == {"error": "unauthorized"}
                assert "peer-1" not in r_rev.text

    @pytest.mark.asyncio
    async def test_auth_failure_throttle_and_trusted_proxy_xff(self, tmp_path):
        store_path = tmp_path / "tokens.json"
        token = hth.create_host_token(store_path, "peer-1")["token"]

        # Case A: trusted_proxy_loopback=False ignores X-Forwarded-For.
        app_direct, _, _ = hth.create_hermes_tools_http_app(
            host="127.0.0.1",
            port=8765,
            token_store=store_path,
            auth_failure_max=2,
            trusted_proxy_loopback=False,
            tool_defs=_synthetic_tool_defs(),
            tool_dispatcher=lambda n, a: "ok",
        )
        async with _open_asgi_client(app_direct, client_ip="127.0.0.1") as client:
            r1 = await client.post(
                "/mcp",
                headers={**MCP_HEADERS, "X-Forwarded-For": "198.51.100.1", "Authorization": "Bearer bad"},
                json=_init_payload(),
            )
            r2 = await client.post(
                "/mcp",
                headers={**MCP_HEADERS, "X-Forwarded-For": "198.51.100.2", "Authorization": "Bearer bad"},
                json=_init_payload(),
            )
            # 3rd attempt from same socket peer is throttled even with a different XFF.
            r3 = await client.post(
                "/mcp",
                headers={**MCP_HEADERS, "X-Forwarded-For": "198.51.100.3", "Authorization": f"Bearer {token}"},
                json=_init_payload(),
            )
            assert (r1.status_code, r2.status_code, r3.status_code) == (401, 401, 429)
            assert "Retry-After" in r3.headers

        # Case B: trusted_proxy_loopback=True keys by rightmost untrusted XFF IP.
        app_proxy, _, _ = hth.create_hermes_tools_http_app(
            host="127.0.0.1",
            port=8765,
            token_store=store_path,
            auth_failure_max=2,
            trusted_proxy_loopback=True,
            tool_defs=_synthetic_tool_defs(),
            tool_dispatcher=lambda n, a: "ok",
        )
        async with _open_asgi_client(app_proxy, client_ip="127.0.0.1") as client:
            for _ in range(2):
                r = await client.post(
                    "/mcp",
                    headers={
                        **MCP_HEADERS,
                        "X-Forwarded-For": "203.0.113.10, 198.51.100.20, 127.0.0.1",
                        "Authorization": "Bearer bad",
                    },
                    json=_init_payload(),
                )
                assert r.status_code == 401
            # Same rightmost untrusted IP (198.51.100.20) is throttled.
            r_blocked = await client.post(
                "/mcp",
                headers={
                    **MCP_HEADERS,
                    "X-Forwarded-For": "192.0.2.99, 198.51.100.20",
                    "Authorization": f"Bearer {token}",
                },
                json=_init_payload(),
            )
            assert r_blocked.status_code == 429
            # Different rightmost untrusted IP (198.51.100.21) is NOT throttled.
            r_other = await client.post(
                "/mcp",
                headers={
                    **MCP_HEADERS,
                    "X-Forwarded-For": "198.51.100.21",
                    "Authorization": f"Bearer {token}",
                },
                json=_init_payload(),
            )
            assert r_other.status_code == 200

    @pytest.mark.asyncio
    async def test_header_size_cap_returns_431(self, tmp_path):
        store_path = tmp_path / "tokens.json"
        token = hth.create_host_token(store_path, "peer-hdr")["token"]
        app, _, _ = hth.create_hermes_tools_http_app(
            host="127.0.0.1",
            port=8765,
            token_store=store_path,
            max_header_bytes=512,
            tool_defs=_synthetic_tool_defs(),
            tool_dispatcher=lambda n, a: "ok",
        )
        async with _open_asgi_client(app) as client:
            resp = await client.post(
                "/mcp",
                headers={
                    **MCP_HEADERS,
                    "Authorization": f"Bearer {token}",
                    "X-Oversized": "x" * 600,
                },
                json=_init_payload(),
            )
            assert resp.status_code == 431

    @pytest.mark.asyncio
    async def test_streamed_body_cap_returns_413_even_without_content_length(self, tmp_path):
        store_path = tmp_path / "tokens.json"
        token = hth.create_host_token(store_path, "peer-body")["token"]
        app, _, _ = hth.create_hermes_tools_http_app(
            host="127.0.0.1",
            port=8765,
            token_store=store_path,
            max_body_bytes=1024,
            tool_defs=_synthetic_tool_defs(),
            tool_dispatcher=lambda n, a: "ok",
        )

        # Directly drive ASGI with streamed chunks and a lying small Content-Length.
        chunks = [
            {"type": "http.request", "body": b"a" * 600, "more_body": True},
            {"type": "http.request", "body": b"b" * 600, "more_body": False},
        ]
        chunk_iter = iter(chunks)
        sent: list[dict[str, Any]] = []

        async def _receive():
            return next(chunk_iter)

        async def _send(msg):
            sent.append(msg)

        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": "/mcp",
            "raw_path": b"/mcp",
            "query_string": b"",
            "client": ("127.0.0.1", 55555),
            "server": ("127.0.0.1", 8765),
            "headers": [
                (b"host", b"127.0.0.1:8765"),
                (b"authorization", f"Bearer {token}".encode("latin-1")),
                (b"content-type", b"application/json"),
                (b"content-length", b"10"),  # intentionally lying header
            ],
        }
        await app(scope, _receive, _send)
        start_msg = next(m for m in sent if m["type"] == "http.response.start")
        assert start_msg["status"] == 413

    @pytest.mark.asyncio
    async def test_per_token_rate_limit_returns_429(self, tmp_path):
        store_path = tmp_path / "tokens.json"
        tok_a = hth.create_host_token(store_path, "peer-a")["token"]
        tok_b = hth.create_host_token(store_path, "peer-b")["token"]
        app, _, _ = hth.create_hermes_tools_http_app(
            host="127.0.0.1",
            port=8765,
            token_store=store_path,
            rate_limit_max=2,
            rate_limit_window_s=60.0,
            tool_defs=_synthetic_tool_defs(),
            tool_dispatcher=lambda n, a: "ok",
        )
        async with _open_asgi_client(app) as client:
            for _ in range(2):
                r = await client.post(
                    "/mcp", headers={**MCP_HEADERS, "Authorization": f"Bearer {tok_a}"}, json=_init_payload()
                )
                assert r.status_code == 200
            r_limited = await client.post(
                "/mcp", headers={**MCP_HEADERS, "Authorization": f"Bearer {tok_a}"}, json=_init_payload()
            )
            assert r_limited.status_code == 429
            # Separate host token still succeeds.
            r_other = await client.post(
                "/mcp", headers={**MCP_HEADERS, "Authorization": f"Bearer {tok_b}"}, json=_init_payload()
            )
            assert r_other.status_code == 200

    @pytest.mark.asyncio
    async def test_per_token_concurrency_cap_returns_429(self, tmp_path):
        store_path = tmp_path / "tokens.json"
        tok_a = hth.create_host_token(store_path, "peer-a")["token"]
        tok_b = hth.create_host_token(store_path, "peer-b")["token"]
        entered = asyncio.Event()
        release = asyncio.Event()
        in_flight = 0

        async def _slow_dispatch(name: str, args: dict[str, Any]) -> str:
            nonlocal in_flight
            in_flight += 1
            if in_flight >= 2:
                entered.set()
            if args.get("category") == "slow":
                await release.wait()
            return json.dumps({"ok": True})

        app, _, _ = hth.create_hermes_tools_http_app(
            host="127.0.0.1",
            port=8765,
            token_store=store_path,
            max_concurrency_per_token=2,
            tool_defs=_synthetic_tool_defs(),
            tool_dispatcher=_slow_dispatch,
        )
        async with _open_asgi_client(app) as client:
            call_slow = _rpc("tools/call", {"name": "skills_list", "arguments": {"category": "slow"}})
            hdr_a = {**MCP_HEADERS, "Authorization": f"Bearer {tok_a}"}
            hdr_b = {**MCP_HEADERS, "Authorization": f"Bearer {tok_b}"}
            t1 = asyncio.create_task(client.post("/mcp", headers=hdr_a, json=call_slow))
            t2 = asyncio.create_task(client.post("/mcp", headers=hdr_a, json=call_slow))
            await asyncio.wait_for(entered.wait(), timeout=5.0)

            # 3rd concurrent call for peer-a hits per-token concurrency cap -> 429.
            r3 = await client.post(
                "/mcp", headers=hdr_a, json=_rpc("tools/call", {"name": "skills_list", "arguments": {}})
            )
            assert r3.status_code == 429

            # peer-b has its own concurrency budget and succeeds immediately.
            r_b = await client.post(
                "/mcp", headers=hdr_b, json=_rpc("tools/call", {"name": "skills_list", "arguments": {}})
            )
            assert r_b.status_code == 200

            release.set()
            res1, res2 = await asyncio.gather(t1, t2)
            assert res1.status_code == 200 and res2.status_code == 200

            # After in-flight calls drain, peer-a succeeds again.
            r_after = await client.post(
                "/mcp", headers=hdr_a, json=_rpc("tools/call", {"name": "skills_list", "arguments": {}})
            )
            assert r_after.status_code == 200

    @pytest.mark.asyncio
    async def test_response_size_cap_and_call_timeout(self, tmp_path):
        store_path = tmp_path / "tokens.json"
        token = hth.create_host_token(store_path, "peer-caps")["token"]

        async def _dispatch(name: str, args: dict[str, Any]) -> str:
            if args.get("category") == "huge":
                return "X" * 4096
            if args.get("category") == "hang":
                await asyncio.sleep(5.0)
                return "late"
            return "ok"

        app, _, _ = hth.create_hermes_tools_http_app(
            host="127.0.0.1",
            port=8765,
            token_store=store_path,
            max_response_bytes=512,
            call_timeout_s=0.1,
            tool_defs=_synthetic_tool_defs(),
            tool_dispatcher=_dispatch,
        )
        async with _open_asgi_client(app) as client:
            hdr = {**MCP_HEADERS, "Authorization": f"Bearer {token}"}
            r_huge = await client.post(
                "/mcp",
                headers=hdr,
                json=_rpc("tools/call", {"name": "skills_list", "arguments": {"category": "huge"}}),
            )
            assert len(r_huge.content) <= 512
            body_huge = r_huge.json()
            assert body_huge["result"]["isError"] is True
            assert "limit" in body_huge["result"]["content"][0]["text"].lower()

            r_timeout = await client.post(
                "/mcp",
                headers=hdr,
                json=_rpc("tools/call", {"name": "skills_list", "arguments": {"category": "hang"}}),
            )
            assert r_timeout.status_code == 200
            body_to = r_timeout.json()
            assert body_to["result"]["isError"] is True
            assert "timed out" in body_to["result"]["content"][0]["text"].lower()

        # Wire-level ASGI response cap also returns 502 if inner app overflows max_response_bytes.
        async def _giant_inner_app(scope, receive, send):
            await send({"type": "http.response.start", "status": 200, "headers": [(b"content-type", b"application/json")]})
            await send({"type": "http.response.body", "body": b"Z" * 1024, "more_body": False})

        wrapped = hth.HermesToolsHTTPASGI(
            _giant_inner_app,
            token_store=hth.HostTokenStore(store_path),
            allowed_hosts=["127.0.0.1", "127.0.0.1:8765"],
            max_response_bytes=128,
        )
        transport = httpx.ASGITransport(app=wrapped, client=("127.0.0.1", 54321))
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8765") as raw_client:
            r_wire = await raw_client.post(
                "/mcp",
                headers={**MCP_HEADERS, "Authorization": f"Bearer {token}"},
                json=_init_payload(),
            )
            assert r_wire.status_code == 502
            assert r_wire.json() == {"error": "response_too_large"}

    @pytest.mark.asyncio
    async def test_canary_token_and_arguments_redacted_in_audit_log(self, tmp_path, caplog):
        store_path = tmp_path / "tokens.json"
        audit_log, audit_lines = _make_audit_capture("canary_redact")
        created = hth.create_host_token(store_path, "peer-audit", audit_logger=audit_log)
        canary_token = created["token"]
        canary_hash = hashlib.sha256(canary_token.encode()).hexdigest()
        canary_arg = "CANARY_SECRET_QUERY_VALUE_987654321"

        app, _, _ = hth.create_hermes_tools_http_app(
            host="127.0.0.1",
            port=8765,
            token_store=store_path,
            audit_logger=audit_log,
            tool_defs=_synthetic_tool_defs(),
            tool_dispatcher=lambda n, a: json.dumps({"status": "ok"}),
        )
        with caplog.at_level(logging.DEBUG):
            async with _open_asgi_client(app) as client:
                r = await client.post(
                    "/mcp",
                    headers={**MCP_HEADERS, "Authorization": f"Bearer {canary_token}"},
                    json=_rpc(
                        "tools/call",
                        {"name": "web_search", "arguments": {"query": canary_arg, "limit": 3}},
                    ),
                )
                assert r.status_code == 200

        http_events = [
            json.loads(line) for line in audit_lines if "status_code" in json.loads(line)
        ]
        assert len(http_events) == 1
        ev = http_events[0]
        required_keys = {
            "timestamp",
            "source_ip",
            "host_id",
            "method",
            "tool_name",
            "arg_bytes",
            "ok",
            "status_code",
            "duration_ms",
        }
        assert required_keys.issubset(ev.keys())
        assert ev["host_id"] == "peer-audit"
        assert ev["method"] == "tools/call"
        assert ev["tool_name"] == "web_search"
        assert ev["arg_bytes"] > 0
        assert ev["ok"] is True
        assert ev["status_code"] == 200
        assert ev["source_ip"] == "127.0.0.1"

        all_log_text = "\n".join(audit_lines + [r.getMessage() for r in caplog.records])
        assert canary_token not in all_log_text
        assert canary_hash not in all_log_text
        assert canary_arg not in all_log_text


# ---------------------------------------------------------------------------
# 5. Per-token tool subset, param whitelisting, vision/web_extract SSRF guards
# ---------------------------------------------------------------------------


class TestAuthzAndToolGuards:
    @pytest.mark.asyncio
    async def test_per_token_tool_subset_enforced_on_list_and_call(self, tmp_path):
        store_path = tmp_path / "tokens.json"
        tok_subset = hth.create_host_token(
            store_path, "peer-subset", allowed_tools=["skills_list"]
        )["token"]
        tok_full = hth.create_host_token(store_path, "peer-full")["token"]

        app, _, _ = hth.create_hermes_tools_http_app(
            host="127.0.0.1",
            port=8765,
            token_store=store_path,
            tool_defs=_synthetic_tool_defs(),
            tool_dispatcher=lambda n, a: json.dumps({"tool": n}),
        )
        async with _open_asgi_client(app) as client:
            # Subset token sees only skills_list.
            r_list_sub = await client.post(
                "/mcp",
                headers={**MCP_HEADERS, "Authorization": f"Bearer {tok_subset}"},
                json=_rpc("tools/list"),
            )
            assert r_list_sub.status_code == 200
            names_sub = {t["name"] for t in r_list_sub.json()["result"]["tools"]}
            assert names_sub == {"skills_list"}

            # Calling a non-allowed tool fails cleanly.
            r_call_denied = await client.post(
                "/mcp",
                headers={**MCP_HEADERS, "Authorization": f"Bearer {tok_subset}"},
                json=_rpc("tools/call", {"name": "web_search", "arguments": {"query": "hi"}}),
            )
            assert r_call_denied.status_code == 200
            assert r_call_denied.json()["result"]["isError"] is True

            # Calling an excluded core tool fails cleanly.
            r_call_excluded = await client.post(
                "/mcp",
                headers={**MCP_HEADERS, "Authorization": f"Bearer {tok_full}"},
                json=_rpc("tools/call", {"name": "terminal", "arguments": {"command": "id"}}),
            )
            assert r_call_excluded.status_code == 200
            assert r_call_excluded.json()["result"]["isError"] is True

            # Full token sees the exact 5-tool allowlist.
            r_list_full = await client.post(
                "/mcp",
                headers={**MCP_HEADERS, "Authorization": f"Bearer {tok_full}"},
                json=_rpc("tools/list"),
            )
            names_full = {t["name"] for t in r_list_full.json()["result"]["tools"]}
            assert names_full == hth.HTTP_EXPOSED_TOOLS

    @pytest.mark.asyncio
    async def test_parameter_whitelisting_rejects_extra_args(self, tmp_path):
        store_path = tmp_path / "tokens.json"
        token = hth.create_host_token(store_path, "peer-params")["token"]
        dispatched: list[tuple[str, dict[str, Any]]] = []
        app, _, _ = hth.create_hermes_tools_http_app(
            host="127.0.0.1",
            port=8765,
            token_store=store_path,
            tool_defs=_synthetic_tool_defs(),
            tool_dispatcher=lambda n, a: (dispatched.append((n, a)) or "ok"),
        )
        async with _open_asgi_client(app) as client:
            hdr = {**MCP_HEADERS, "Authorization": f"Bearer {token}"}
            # web_extract only allows urls + char_limit (NOT format or extra keys).
            r = await client.post(
                "/mcp",
                headers=hdr,
                json=_rpc(
                    "tools/call",
                    {"name": "web_extract", "arguments": {"urls": ["https://example.com"], "format": "html"}},
                ),
            )
            assert r.status_code == 200
            assert r.json()["result"]["isError"] is True
            assert not dispatched

            # skills_list rejects secret_extra.
            r2 = await client.post(
                "/mcp",
                headers=hdr,
                json=_rpc(
                    "tools/call",
                    {"name": "skills_list", "arguments": {"secret_extra": "boom"}},
                ),
            )
            assert r2.status_code == 200
            assert r2.json()["result"]["isError"] is True
            assert not dispatched

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "bad_url",
        [
            "file:///etc/passwd",
            "FILE:///etc/passwd",
            "/etc/passwd",
            "~/.ssh/id_rsa",
            "relative/image.png",
            "../secret.png",
            "ftp://example.com/a.png",
            "http://127.0.0.1/img.png",
            "http://10.0.0.1/img.png",
            "http://100.64.0.1/img.png",
            "http://169.254.169.254/latest/meta-data",
            "HTTP://127.0.0.1/img.png",
            "http:///etc/passwd",
        ],
    )
    async def test_vision_analyze_blocks_local_paths_file_and_ssrf(self, tmp_path, bad_url):
        store_path = tmp_path / "tokens.json"
        token = hth.create_host_token(store_path, "peer-vis")["token"]
        called = False

        def _dispatch(name, args):
            nonlocal called
            called = True
            return "should not run"

        app, _, _ = hth.create_hermes_tools_http_app(
            host="127.0.0.1",
            port=8765,
            token_store=store_path,
            tool_defs=_synthetic_tool_defs(),
            tool_dispatcher=_dispatch,
        )
        async with _open_asgi_client(app) as client:
            r = await client.post(
                "/mcp",
                headers={**MCP_HEADERS, "Authorization": f"Bearer {token}"},
                json=_rpc(
                    "tools/call",
                    {"name": "vision_analyze", "arguments": {"image_url": bad_url, "question": "what?"}},
                ),
            )
            assert r.status_code == 200
            assert r.json()["result"]["isError"] is True
            assert called is False

    @pytest.mark.asyncio
    async def test_vision_analyze_allows_data_url_and_blocks_ssrf_redirects(self, tmp_path):
        store_path = tmp_path / "tokens.json"
        token = hth.create_host_token(store_path, "peer-vis-ok")["token"]
        seen: list[dict[str, Any]] = []

        app, _, _ = hth.create_hermes_tools_http_app(
            host="127.0.0.1",
            port=8765,
            token_store=store_path,
            tool_defs=_synthetic_tool_defs(),
            tool_dispatcher=lambda n, a: (seen.append(a) or json.dumps({"ok": True})),
        )
        async with _open_asgi_client(app) as client:
            r = await client.post(
                "/mcp",
                headers={**MCP_HEADERS, "Authorization": f"Bearer {token}"},
                json=_rpc(
                    "tools/call",
                    {
                        "name": "vision_analyze",
                        "arguments": {
                            "image_url": "DATA:image/png;base64,iVBORw0KGgo=",
                            "question": "describe",
                        },
                    },
                ),
            )
            assert r.status_code == 200
            assert r.json()["result"].get("isError", False) is False
            assert seen and seen[0]["image_url"].startswith("data:")

        # Verify vision_tools._ssrf_redirect_guard blocks private/tailnet/metadata redirect hops.
        from tools.vision_tools import _ssrf_redirect_guard

        for target in (
            "http://127.0.0.1/secret.png",
            "http://100.64.0.1/internal.png",
            "http://169.254.169.254/latest/meta-data",
        ):
            fake_resp = httpx.Response(
                302,
                headers={"Location": target},
                request=httpx.Request("GET", "https://example.com/start.png"),
            )
            with pytest.raises(ValueError, match="Blocked redirect"):
                await _ssrf_redirect_guard(fake_resp)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "ssrf_url",
        [
            "http://127.0.0.1/admin",
            "http://10.0.0.1/status",
            "http://100.64.0.1/private",
            "http://169.254.169.254/latest/meta-data",
        ],
    )
    async def test_web_extract_blocks_private_and_tailnet_ssrf(self, tmp_path, ssrf_url):
        store_path = tmp_path / "tokens.json"
        token = hth.create_host_token(store_path, "peer-ssrf")["token"]
        called = False

        def _dispatch(name, args):
            nonlocal called
            called = True
            return "should not run"

        app, _, _ = hth.create_hermes_tools_http_app(
            host="127.0.0.1",
            port=8765,
            token_store=store_path,
            tool_defs=_synthetic_tool_defs(),
            tool_dispatcher=_dispatch,
        )
        async with _open_asgi_client(app) as client:
            r = await client.post(
                "/mcp",
                headers={**MCP_HEADERS, "Authorization": f"Bearer {token}"},
                json=_rpc("tools/call", {"name": "web_extract", "arguments": {"urls": [ssrf_url]}}),
            )
            assert r.status_code == 200
            assert r.json()["result"]["isError"] is True
            assert called is False

        # Also verify tools.web_tools.web_extract_tool itself blocks private/tailnet URLs.
        from tools.web_tools import web_extract_tool

        raw = json.loads(await web_extract_tool([ssrf_url]))
        assert raw["results"][0]["error"] and "Blocked" in raw["results"][0]["error"]


# ---------------------------------------------------------------------------
# 6. End-to-end skills_list round-trip, lifecycle hook, and standalone CLI
# ---------------------------------------------------------------------------


class TestRoundTripLifecycleAndCLI:
    @pytest.mark.asyncio
    async def test_skills_list_real_round_trip(self, tmp_path):
        store_path = tmp_path / "tokens.json"
        token = hth.create_host_token(store_path, "peer-e2e")["token"]
        app, _, _ = hth.create_hermes_tools_http_app(
            host="127.0.0.1",
            port=8765,
            token_store=store_path,
        )
        async with _open_asgi_client(app) as client:
            hdr = {**MCP_HEADERS, "Authorization": f"Bearer {token}"}
            r_init = await client.post("/mcp", headers=hdr, json=_init_payload())
            assert r_init.status_code == 200
            init_data = r_init.json()
            assert init_data["result"]["serverInfo"]["name"] == "hermes-tools"

            r_list = await client.post("/mcp", headers=hdr, json=_rpc("tools/list"))
            assert r_list.status_code == 200
            tool_names = {t["name"] for t in r_list.json()["result"]["tools"]}
            assert tool_names == hth.HTTP_EXPOSED_TOOLS

            r_call = await client.post(
                "/mcp",
                headers=hdr,
                json=_rpc("tools/call", {"name": "skills_list", "arguments": {}}),
            )
            assert r_call.status_code == 200
            call_res = r_call.json()["result"]
            assert call_res.get("isError", False) is False
            payload = json.loads(call_res["content"][0]["text"])
            assert isinstance(payload, dict)
            assert "skills" in payload

    @pytest.mark.asyncio
    async def test_lifecycle_disabled_by_default_and_rejects_incomplete_opt_in(self):
        assert lifecycle.load_hermes_tools_http_config({}) is None
        assert lifecycle.load_hermes_tools_http_config({"hermes_tools_http": {"enabled": False}}) is None
        assert await lifecycle.start_hermes_tools_http_if_enabled({}) is None

        with pytest.raises(ValueError, match="host"):
            lifecycle.load_hermes_tools_http_config(
                {"hermes_tools_http": {"enabled": True, "token_store_path": "/tmp/t.json"}}
            )
        with pytest.raises(ValueError, match="token_store_path"):
            lifecycle.load_hermes_tools_http_config(
                {"hermes_tools_http": {"enabled": True, "host": "127.0.0.1"}}
            )
        with pytest.raises(ValueError):
            lifecycle.load_hermes_tools_http_config(
                {
                    "hermes_tools_http": {
                        "enabled": True,
                        "host": "0.0.0.0",
                        "token_store_path": "/tmp/t.json",
                    }
                }
            )

    @pytest.mark.asyncio
    async def test_lifecycle_enabled_live_uvicorn_start_serve_and_stop(self, tmp_path):
        store_path = tmp_path / "hermes-tools-tokens.json"
        token = hth.create_host_token(store_path, "peer-live")["token"]
        port = _free_loopback_port()
        cfg = {
            "hermes_tools_http": {
                "enabled": True,
                "host": "127.0.0.1",
                "port": port,
                "token_store_path": str(store_path),
                "limit_concurrency": 16,
            }
        }
        handle = await lifecycle.start_hermes_tools_http_if_enabled(
            cfg,
            tool_defs=_synthetic_tool_defs(),
            tool_dispatcher=lambda n, a: json.dumps({"skills": []}),
        )
        assert handle is not None and handle.is_running is True
        try:
            async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", timeout=5.0) as client:
                # Unauthenticated -> 401.
                r_unauth = await client.post("/mcp", headers=MCP_HEADERS, json=_init_payload())
                assert r_unauth.status_code == 401
                # Invalid Host -> 421.
                r_host = await client.post(
                    "/mcp",
                    headers={**MCP_HEADERS, "Host": "evil.example", "Authorization": f"Bearer {token}"},
                    json=_init_payload(),
                )
                assert r_host.status_code == 421
                # Authenticated tools/call -> 200.
                r_ok = await client.post(
                    "/mcp",
                    headers={**MCP_HEADERS, "Authorization": f"Bearer {token}"},
                    json=_rpc("tools/call", {"name": "skills_list", "arguments": {}}),
                )
                assert r_ok.status_code == 200
                assert json.loads(r_ok.json()["result"]["content"][0]["text"]) == {"skills": []}
        finally:
            await lifecycle.stop_hermes_tools_http(handle)
        assert handle.is_running is False

    def test_uvicorn_config_hardening_and_cli_rejects_wildcard_bind(self, tmp_path):
        store_path = tmp_path / "tokens.json"
        hth.create_host_token(store_path, "peer-cli")
        uv_cfg = hth.build_uvicorn_config(lambda s, r, w: None, host="127.0.0.1", port=8765, limit_concurrency=24)
        assert uv_cfg.limit_concurrency == 24
        assert uv_cfg.proxy_headers is False
        assert uv_cfg.access_log is False
        assert uv_cfg.server_header is False
        assert uv_cfg.h11_max_incomplete_event_size == hth.DEFAULT_MAX_HEADER_BYTES

        rc = hth.main(["--host", "0.0.0.0", "--port", "8765", "--token-store", str(store_path)])
        assert rc == 2

    def test_gateway_bootstrap_preloads_and_wires_lifecycle_module(self):
        from gateway import run_bootstrap

        assert "gateway.hermes_tools_http_lifecycle" in run_bootstrap.STOP_PATH_MODULES

    def test_default_audit_logger_emits_under_root_warning_and_standalone_main_without_verbose(
        self, tmp_path, monkeypatch, capsys
    ):
        import uvicorn

        audit_logger = logging.getLogger(hth.DEFAULT_AUDIT_LOGGER_NAME)
        saved_handlers = list(audit_logger.handlers)
        saved_level = audit_logger.level
        saved_propagate = audit_logger.propagate
        root_logger = logging.getLogger()
        saved_root_level = root_logger.level
        try:
            audit_logger.handlers.clear()
            audit_logger.setLevel(logging.NOTSET)
            audit_logger.propagate = True
            root_logger.setLevel(logging.WARNING)

            # 1. Default stderr fallback emits token_create/token_revoke under root WARNING.
            store_path = tmp_path / "tokens" / "hermes-tools-tokens.json"
            tok = hth.create_host_token(store_path, "peer-audit-default")["token"]
            hth.revoke_host_token(store_path, "peer-audit-default")
            stderr_lines = [ln for ln in capsys.readouterr().err.splitlines() if ln.strip()]
            actions = [json.loads(ln).get("action") for ln in stderr_lines]
            assert "token_create" in actions
            assert "token_revoke" in actions
            assert tok not in "\n".join(stderr_lines)

            # 2. Standalone main() WITHOUT -v emits 401 and tools/call to 0600 audit file.
            audit_logger.handlers.clear()
            audit_logger.setLevel(logging.NOTSET)
            active_tok = hth.create_host_token(store_path, "peer-cli-audit")["token"]
            audit_file = tmp_path / "audit" / "http-audit.log"

            class _ProbeUvicornServer:
                def __init__(self, config: Any) -> None:
                    self.config = config

                def run(self) -> None:
                    async def _exercise() -> None:
                        async with _open_asgi_client(self.config.app) as client:
                            r_401 = await client.post(
                                "/mcp", headers=MCP_HEADERS, json=_init_payload()
                            )
                            assert r_401.status_code == 401
                            r_421 = await client.post(
                                "/mcp",
                                headers={
                                    **MCP_HEADERS,
                                    "Host": "evil.example",
                                    "Authorization": f"Bearer {active_tok}",
                                },
                                json=_init_payload(),
                            )
                            assert r_421.status_code == 421
                            r_ok = await client.post(
                                "/mcp",
                                headers={**MCP_HEADERS, "Authorization": f"Bearer {active_tok}"},
                                json=_rpc("tools/call", {"name": "skills_list", "arguments": {}}),
                            )
                            assert r_ok.status_code == 200

                    asyncio.run(_exercise())

            monkeypatch.setattr(uvicorn, "Server", _ProbeUvicornServer)
            rc = hth.main(
                [
                    "--host",
                    "127.0.0.1",
                    "--port",
                    "8765",
                    "--token-store",
                    str(store_path),
                    "--audit-log",
                    str(audit_file),
                ]
            )
            assert rc == 0
            assert audit_file.exists()
            if os.name == "posix":
                assert stat.S_IMODE(audit_file.stat().st_mode) == 0o600
            events = [json.loads(ln) for ln in audit_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
            statuses = [ev["status_code"] for ev in events if "status_code" in ev]
            assert 401 in statuses
            assert 421 in statuses
            assert 200 in statuses
            assert any(ev.get("tool_name") == "skills_list" for ev in events)
            assert active_tok not in audit_file.read_text(encoding="utf-8")

            # 3. Standalone main() WITHOUT -v and WITHOUT --audit-log emits to stderr.
            for h in list(audit_logger.handlers):
                h.close()
                audit_logger.removeHandler(h)
            audit_logger.setLevel(logging.NOTSET)
            audit_logger.propagate = True
            capsys.readouterr()  # drain
            rc_stderr = hth.main(
                [
                    "--host",
                    "127.0.0.1",
                    "--port",
                    "8765",
                    "--token-store",
                    str(store_path),
                ]
            )
            assert rc_stderr == 0
            err_text = capsys.readouterr().err
            err_events = []
            for ln in err_text.splitlines():
                ln = ln.strip()
                if ln.startswith("{"):
                    err_events.append(json.loads(ln))
            err_statuses = [ev["status_code"] for ev in err_events if "status_code" in ev]
            assert 401 in err_statuses and 421 in err_statuses and 200 in err_statuses
            assert active_tok not in err_text
        finally:
            for h in list(audit_logger.handlers):
                if h not in saved_handlers:
                    h.close()
                    audit_logger.removeHandler(h)
            audit_logger.handlers[:] = saved_handlers
            audit_logger.setLevel(saved_level)
            audit_logger.propagate = saved_propagate
            root_logger.setLevel(saved_root_level)

    def test_concurrent_token_store_mutations_no_lost_updates(self, tmp_path):
        import concurrent.futures

        store_path = tmp_path / "concurrent" / "hermes-tools-tokens.json"
        host_ids = [f"peer-{i}" for i in range(8)]

        def _create(hid: str) -> str:
            return hth.create_host_token(store_path, hid)["token"]

        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            tokens = list(pool.map(_create, host_ids))

        listed = {item["host_id"] for item in hth.list_host_tokens(store_path)}
        assert listed == set(host_ids)
        store = hth.HostTokenStore(store_path)
        for hid, tok in zip(host_ids, tokens):
            rec = store.verify(tok)
            assert rec is not None and rec.host_id == hid

    def test_ensure_secure_store_dir_does_not_chmod_preexisting_directory(self, tmp_path):
        preexisting = tmp_path / "shared_existing"
        preexisting.mkdir(mode=0o755)
        if os.name == "posix":
            os.chmod(preexisting, 0o755)
        store_path = preexisting / "hermes-tools-tokens.json"
        hth.create_host_token(store_path, "peer-pre")
        if os.name == "posix":
            assert stat.S_IMODE(preexisting.stat().st_mode) == 0o755
            assert stat.S_IMODE(store_path.stat().st_mode) == 0o600

    def test_token_store_rejects_sha256_and_host_id_with_trailing_newline(self, tmp_path):
        store_path = tmp_path / "newline" / "hermes-tools-tokens.json"
        with pytest.raises(ValueError):
            hth.create_host_token(store_path, "peer-nl\n")

        tok = "canary-trailing-newline-token"
        digest_nl = hashlib.sha256(tok.encode("utf-8")).hexdigest() + "\n"
        store_path.parent.mkdir(parents=True, exist_ok=True)
        store_path.write_text(
            json.dumps({"peer-bad": {"sha256": digest_nl, "allowed_tools": ["skills_list"], "revoked": False}}),
            encoding="utf-8",
        )
        store = hth.HostTokenStore(store_path)
        assert store.verify(tok) is None

    @pytest.mark.asyncio
    async def test_audit_log_truncates_oversized_tool_name_to_64_chars(self, tmp_path):
        store_path = tmp_path / "tokens.json"
        audit_log, audit_lines = _make_audit_capture("tool_name_trunc")
        token = hth.create_host_token(store_path, "peer-trunc", audit_logger=audit_log)["token"]
        app, _, _ = hth.create_hermes_tools_http_app(
            host="127.0.0.1",
            port=8765,
            token_store=store_path,
            audit_logger=audit_log,
            tool_defs=_synthetic_tool_defs(),
            tool_dispatcher=lambda n, a: "ok",
        )
        long_tool_name = "A" * 5000
        async with _open_asgi_client(app) as client:
            r = await client.post(
                "/mcp",
                headers={**MCP_HEADERS, "Authorization": f"Bearer {token}"},
                json=_rpc("tools/call", {"name": long_tool_name, "arguments": {}}),
            )
            assert r.status_code == 200
        http_events = [json.loads(ln) for ln in audit_lines if "status_code" in json.loads(ln)]
        assert len(http_events) == 1
        assert http_events[0]["tool_name"] == "A" * hth.MAX_AUDIT_TOOL_NAME_LEN
        assert len(http_events[0]["tool_name"]) == 64

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "bad_path",
        [
            "../../etc/passwd",
            "../outside.txt",
            "/etc/passwd",
            "~/.ssh/id_rsa",
            "references/../../etc/passwd",
        ],
    )
    async def test_skill_view_blocks_file_path_traversal_over_http(self, tmp_path, bad_path):
        store_path = tmp_path / "tokens.json"
        token = hth.create_host_token(store_path, "peer-trav")["token"]
        dispatched = False

        def _dispatch(name, args):
            nonlocal dispatched
            dispatched = True
            return "should not run"

        app, _, _ = hth.create_hermes_tools_http_app(
            host="127.0.0.1",
            port=8765,
            token_store=store_path,
            tool_defs=_synthetic_tool_defs(),
            tool_dispatcher=_dispatch,
        )
        async with _open_asgi_client(app) as client:
            r = await client.post(
                "/mcp",
                headers={**MCP_HEADERS, "Authorization": f"Bearer {token}"},
                json=_rpc(
                    "tools/call",
                    {"name": "skill_view", "arguments": {"name": "demo-skill", "file_path": bad_path}},
                ),
            )
            assert r.status_code == 200
            body = r.json()["result"]
            assert body["isError"] is True
            assert dispatched is False

    @pytest.mark.asyncio
    @pytest.mark.skipif(not hasattr(signal, "SIGHUP"), reason="POSIX SIGHUP required")
    async def test_midflight_revocation_blocks_next_request_after_sighup_and_restores_handler(
        self, tmp_path
    ):
        store_path = tmp_path / "midflight" / "hermes-tools-tokens.json"
        token = hth.create_host_token(store_path, "peer-mid")["token"]
        port = _free_loopback_port()
        in_flight_started = asyncio.Event()
        release_in_flight = asyncio.Event()

        async def _slow_once(name: str, args: dict[str, Any]) -> str:
            if args.get("category") == "hold":
                in_flight_started.set()
                await release_in_flight.wait()
            return json.dumps({"ok": True})

        prev_calls: list[int] = []

        def _prev_sighup(signum: int, frame: Any) -> None:
            prev_calls.append(signum)

        orig_handler = signal.getsignal(signal.SIGHUP)
        signal.signal(signal.SIGHUP, _prev_sighup)
        try:
            cfg = {
                "hermes_tools_http": {
                    "enabled": True,
                    "host": "127.0.0.1",
                    "port": port,
                    "token_store_path": str(store_path),
                }
            }
            handle = await lifecycle.start_hermes_tools_http_if_enabled(
                cfg,
                tool_defs=_synthetic_tool_defs(),
                tool_dispatcher=_slow_once,
            )
            assert handle is not None
            try:
                async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", timeout=5.0) as client:
                    hdr = {**MCP_HEADERS, "Authorization": f"Bearer {token}"}
                    # Start an in-flight request.
                    inflight_task = asyncio.create_task(
                        client.post(
                            "/mcp",
                            headers=hdr,
                            json=_rpc("tools/call", {"name": "skills_list", "arguments": {"category": "hold"}}),
                        )
                    )
                    await asyncio.wait_for(in_flight_started.wait(), timeout=5.0)

                    # Revoke mid-flight (keeping same mtime/inode so SIGHUP drives the reload).
                    orig_stat = store_path.stat()
                    data = json.loads(store_path.read_text(encoding="utf-8"))
                    data["peer-mid"]["revoked"] = True
                    store_path.write_text(json.dumps(data, indent=2), encoding="utf-8")
                    os.utime(store_path, ns=(orig_stat.st_atime_ns, orig_stat.st_mtime_ns))

                    os.kill(os.getpid(), signal.SIGHUP)
                    assert prev_calls == [signal.SIGHUP]

                    # Very next request is blocked immediately with 401.
                    r_next = await client.post(
                        "/mcp",
                        headers=hdr,
                        json=_rpc("tools/call", {"name": "skills_list", "arguments": {}}),
                    )
                    assert r_next.status_code == 401

                    # In-flight request drains cleanly.
                    release_in_flight.set()
                    r_inflight = await inflight_task
                    assert r_inflight.status_code == 200
            finally:
                await lifecycle.stop_hermes_tools_http(handle)
            # Previous SIGHUP handler is cleanly restored on stop().
            assert signal.getsignal(signal.SIGHUP) is _prev_sighup
        finally:
            signal.signal(signal.SIGHUP, orig_handler)


# ---------------------------------------------------------------------------
# Opt-in local session leases on Streamable HTTP
# ---------------------------------------------------------------------------

_SESSION_SENTENCE = (
    "Session tools are turn-leased, and file and shell work stays on the harness."
)
_SESSION_CONTEXT_URI = "hermes://session/context"
_CANONICAL_SESSION_TOOLS = (
    "intercom",
    "memory",
    "session_context",
    "session_question_register",
    "session_question_resolve",
    "session_question_withdraw",
    "session_search",
    "delegate_task",
    "session_role", "model_policy",
    "cronjob_manage",
    "todo_list",
)


def _auth(token: str, **extra: str) -> dict[str, str]:
    headers = {**MCP_HEADERS, "Authorization": f"Bearer {token}"}
    headers.update(extra)
    return headers


def _lease_headers(token: str, lease: str) -> dict[str, str]:
    return _auth(token, **{"X-Hermes-Turn-Lease": lease})


def _t3_config(
    alias: str, hosts: dict[str, Any], urls: dict[str, str]
) -> SimpleNamespace:
    copied = dict(urls)

    def _url_for_host(host_id: str, urls: dict[str, str] = copied) -> str:
        return urls.get(host_id, "")

    return SimpleNamespace(
        local_host_alias=alias, hosts=hosts, url_for_host=_url_for_host
    )


def _patch_live(monkeypatch: pytest.MonkeyPatch, config: Any) -> dict[str, Any]:
    box = {"cfg": config}
    monkeypatch.setattr(hth, "_live_t3_config", lambda: box["cfg"])
    return box


def _local_host_config() -> SimpleNamespace:
    return _t3_config(
        "local",
        {
            "local": SimpleNamespace(local=True),
            "peer": SimpleNamespace(local=False),
        },
        {
            "local": "http://127.0.0.1:8642",
            "peer": "http://127.0.0.1:9",
        },
    )


def _rewrite_store(path: Path, mutate: Any) -> None:
    data = json.loads(path.read_text(encoding="utf-8"))
    mutate(data)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    os.utime(path, None)


def _app(
    store_path: Path,
    *,
    broker: Any = None,
    audit_logger: logging.Logger | None = None,
    dispatcher: Any = None,
    **extra: Any,
) -> hth.HermesToolsHTTPASGI:
    if dispatcher is None:
        dispatcher = lambda name, args: json.dumps({"tool": name, "ok": True})
    kwargs: dict[str, Any] = {
        "host": "127.0.0.1",
        "port": 8765,
        "token_store": store_path,
        "tool_defs": _synthetic_tool_defs(),
        "tool_dispatcher": dispatcher,
        "audit_logger": audit_logger,
    }
    kwargs.update(extra)
    if broker is not None:
        kwargs["broker"] = broker
    asgi_app, _mcp, _store = hth.create_hermes_tools_http_app(**kwargs)
    return asgi_app


class _LeaseAgent:
    """Stand-in turn agent. A normal instance can be weakly referenced."""

    def __init__(self, session_id: str, *, depth: int = 0) -> None:
        from tools.todo_tool import TodoStore

        self.session_id = session_id
        self._current_turn_id = "turn-1"
        self._todo_store = TodoStore()
        self._delegate_depth = depth
        self._persist_disabled = False
        self.platform = "cli"
        self._oneshot_session = False


def _agent(session_id: str, *, depth: int = 0) -> _LeaseAgent:
    return _LeaseAgent(session_id, depth=depth)


def _issue(agent: _LeaseAgent, host_id: str) -> Any:
    import agent.delegated_mcp_scope as scope

    return scope.issue_lease(agent, turn_id=agent._current_turn_id, host_id=host_id)


def _result(response: httpx.Response) -> dict[str, Any]:
    assert response.status_code == 200, response.text
    return response.json()["result"]


def _tool_text(response: httpx.Response) -> str:
    return _result(response)["content"][0]["text"]


def _error_body(response: httpx.Response) -> dict[str, Any]:
    result = _result(response)
    assert result["isError"] is True
    return json.loads(_tool_text(response))


def _tool_names(response: httpx.Response) -> list[str]:
    return [item["name"] for item in _result(response)["tools"]]


def _resource_uris(response: httpx.Response) -> list[str]:
    resources = _result(response).get("resources") or []
    return [str(item.get("uri")) for item in resources]


def _install_session_roles(monkeypatch: pytest.MonkeyPatch) -> Any:
    import importlib.util
    import sys
    import types

    from hermes_cli.plugins import LoadedPlugin, get_plugin_manager
    from hermes_cli.plugins_manifest import PluginManifest

    import agent.transports.delegated_mcp_tools as session_tools

    plugin_dir = (
        Path(session_tools.__file__).resolve().parents[2] / "plugins" / "session-roles"
    )
    module_name = "hermes_plugins.session_roles_http_lease"
    if "hermes_plugins" not in sys.modules:
        namespace = types.ModuleType("hermes_plugins")
        namespace.__path__ = []
        namespace.__package__ = "hermes_plugins"
        monkeypatch.setitem(sys.modules, "hermes_plugins", namespace)
    spec = importlib.util.spec_from_file_location(
        module_name,
        plugin_dir / "__init__.py",
        submodule_search_locations=[str(plugin_dir)],
    )
    if spec is None or spec.loader is None:
        raise RuntimeError("session-roles plugin could not be loaded")
    module = importlib.util.module_from_spec(spec)
    module.__package__ = module_name
    module.__path__ = [str(plugin_dir)]
    monkeypatch.setitem(sys.modules, module_name, module)
    spec.loader.exec_module(module)
    manager = get_plugin_manager()
    plugins = dict(manager._plugins)
    plugins["session-roles"] = LoadedPlugin(
        manifest=PluginManifest(name="session-roles"),
        module=module,
        enabled=True,
    )
    monkeypatch.setattr(manager, "_plugins", plugins)
    return module


class TestDmt4HttpSessionLease:
    """Session tools are listed and called only for an opted-in local token."""

    @pytest.fixture(autouse=True)
    def _lease_env(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
        home = tmp_path / "home"
        home.mkdir()
        monkeypatch.setenv("HERMES_HOME", str(home))
        from hermes_constants import (
            reset_hermes_home_key_cache,
            reset_hermes_home_override,
            set_hermes_home_override,
        )

        import agent.delegated_mcp_scope as scope

        reset_hermes_home_key_cache()
        token = set_hermes_home_override(str(home))
        monkeypatch.setattr(scope, "_lookup_session", lambda session_id: None)
        with scope._LOCK:
            saved = list(scope._ROWS)
            scope._ROWS.clear()
        try:
            yield home
        finally:
            with scope._LOCK:
                scope._ROWS[:] = saved
            reset_hermes_home_override(token)
            reset_hermes_home_key_cache()

    def test_store_stdio_rejected(self, tmp_path: Path) -> None:
        store_path = tmp_path / "hermes-tools-tokens.json"
        store_path.write_text("{}\n", encoding="utf-8")
        before = store_path.read_bytes()
        with pytest.raises(ValueError, match="stdio") as created:
            hth.create_host_token(store_path, "stdio")
        assert "reserved" in str(created.value)
        assert store_path.read_bytes() == before
        with pytest.raises(ValueError, match="stdio") as updated:
            hth.update_host_token(store_path, "stdio", allow_session_leases=False)
        assert "reserved" in str(updated.value)
        assert store_path.read_bytes() == before

    def test_create_and_update_round_trip(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        params = inspect.signature(hth.create_host_token).parameters
        assert "local" not in params
        assert "allow_session_leases" in params
        assert callable(hth.update_host_token)
        _patch_live(monkeypatch, _local_host_config())
        store_path = tmp_path / "tokens" / "hermes-tools-tokens.json"

        with pytest.raises(ValueError, match="session leases require a local host"):
            hth.create_host_token(store_path, "peer", allow_session_leases=True)
        assert not store_path.exists()

        remote = hth.create_host_token(store_path, "peer", allow_session_leases=False)
        assert "token" in remote
        stored = json.loads(store_path.read_text(encoding="utf-8"))
        assert stored["peer"]["local"] is False
        assert stored["peer"]["allow_session_leases"] is False
        peer_hash = stored["peer"]["sha256"]
        peer_created = stored["peer"]["created_at"]
        before_update = store_path.read_bytes()
        with pytest.raises(ValueError, match="session leases require a local host"):
            hth.update_host_token(store_path, "peer", allow_session_leases=True)
        assert store_path.read_bytes() == before_update
        peer_row = json.loads(store_path.read_text(encoding="utf-8"))["peer"]
        assert peer_row["sha256"] == peer_hash

        created = hth.create_host_token(store_path, "local", allow_session_leases=True)
        assert created["local"] is True
        assert created["allow_session_leases"] is True
        assert created["session_allowed_tools"] == list(hth.SESSION_TOOL_ORDER)
        assert stat.S_IMODE(store_path.stat().st_mode) == 0o600
        raw = json.loads(store_path.read_text(encoding="utf-8"))
        assert raw["local"]["local"] is True
        assert raw["local"]["allow_session_leases"] is True
        assert raw["local"]["session_allowed_tools"] == list(_CANONICAL_SESSION_TOOLS)
        digest = hashlib.sha256(created["token"].encode()).hexdigest()
        assert raw["local"]["sha256"] == digest
        created_at = raw["local"]["created_at"]

        updated = hth.update_host_token(
            store_path,
            "local",
            session_allowed_tools=["todo_list", "memory"],
        )
        assert "token" not in updated
        assert updated["session_allowed_tools"] == ["memory", "todo_list"]
        raw = json.loads(store_path.read_text(encoding="utf-8"))
        assert raw["local"]["sha256"] == digest
        assert raw["local"]["created_at"] == created_at
        assert raw["local"]["allowed_tools"] == created["allowed_tools"]
        assert raw["local"]["session_allowed_tools"] == ["memory", "todo_list"]
        assert hth.HostTokenStore(store_path).verify(created["token"]) is not None

        with pytest.raises(KeyError, match="No token entry found"):
            hth.update_host_token(store_path, "missing-host")
        hth.revoke_host_token(store_path, "peer")
        revoked_bytes = store_path.read_bytes()
        with pytest.raises(ValueError, match="revoked"):
            hth.update_host_token(store_path, "peer", allow_session_leases=False)
        assert store_path.read_bytes() == revoked_bytes
        peer_row = json.loads(store_path.read_text(encoding="utf-8"))["peer"]
        assert peer_row["sha256"] == peer_hash
        assert peer_row["created_at"] == peer_created

        listed = hth.list_host_tokens(store_path)
        assert {item["host_id"] for item in listed} == {"local", "peer"}
        for item in listed:
            assert "local" in item
            assert "allow_session_leases" in item
            assert "session_allowed_tools" in item
            assert "sha256" not in item
            assert "token" not in item

        fresh = tmp_path / "fresh.json"
        with pytest.raises(ValueError):
            hth.create_host_token(
                fresh,
                "local",
                allow_session_leases=True,
                session_allowed_tools=["not_a_session_tool"],
            )
        assert not fresh.exists()
        with pytest.raises(ValueError):
            hth.create_host_token(
                fresh,
                "local",
                allow_session_leases=True,
                session_allowed_tools=[],
            )
        assert not fresh.exists()
        with pytest.raises(ValueError, match="Disallowed"):
            hth.create_host_token(fresh, "local", allowed_tools=["memory"])

    def test_reader_bool_and_list_rules(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _patch_live(monkeypatch, _local_host_config())
        assert hth.session_leases_enabled(
            "local", {"local": "true", "allow_session_leases": True}
        ) is False
        assert (
            hth.session_leases_enabled("local", {"allow_session_leases": True}) is False
        )
        assert hth.session_leases_enabled(
            "local", {"local": 1, "allow_session_leases": True}
        ) is False
        assert hth.session_leases_enabled(
            "local", {"local": True, "allow_session_leases": "true"}
        ) is False

        store_path = tmp_path / "hermes-tools-tokens.json"
        created = hth.create_host_token(store_path, "local", allow_session_leases=False)
        token = created["token"]

        def _edit(**fields: Any) -> Any:
            def _mutate(data: dict[str, Any]) -> None:
                data["local"].update(fields)

            _rewrite_store(store_path, _mutate)
            return hth.HostTokenStore(store_path).verify(token)

        record = _edit(local="true", allow_session_leases="true")
        assert hth.session_leases_enabled(record.host_id, record) is False
        assert hth.effective_session_tools(record) == ()

        record = _edit(
            local=True,
            allow_session_leases=True,
            session_allowed_tools="todo_list",
        )
        assert record.session_allowed_tools == ()
        assert hth.effective_session_tools(record) == ()

        record = _edit(session_allowed_tools={"todo_list": True})
        assert record.session_allowed_tools == ()
        assert hth.effective_session_tools(record) == ()

        record = _edit(
            session_allowed_tools=["todo_list", "not_a_session_tool", "memory"]
        )
        assert hth.session_leases_enabled(record.host_id, record) is True
        assert hth.effective_session_tools(record) == ("memory", "todo_list")

        def _drop_keys(data: dict[str, Any]) -> None:
            data["local"].pop("local", None)
            data["local"].pop("allow_session_leases", None)
            data["local"].pop("session_allowed_tools", None)

        _rewrite_store(store_path, _drop_keys)
        record = hth.HostTokenStore(store_path).verify(token)
        assert record is not None
        assert hth.session_leases_enabled(record.host_id, record) is False
        assert record.session_allowed_tools is None
        assert hth.effective_session_tools(record) == ()
        with pytest.raises(ValueError, match="Disallowed"):
            hth.create_host_token(
                tmp_path / "bad.json", "local", allowed_tools=["memory"]
            )

    @pytest.mark.asyncio
    async def test_list_opted_in_order(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import agent.delegated_mcp_scope as scope

        assert hth.SESSION_TOOL_ORDER == _CANONICAL_SESSION_TOOLS
        _patch_live(monkeypatch, _local_host_config())
        store_path = tmp_path / "hermes-tools-tokens.json"
        created = hth.create_host_token(
            store_path,
            "local",
            allowed_tools=["skills_list", "web_search"],
            allow_session_leases=True,
        )
        app = _app(store_path, broker=scope)
        async with _open_asgi_client(app) as client:
            listed = await client.post(
                "/mcp",
                headers=_auth(created["token"]),
                json=_rpc("tools/list"),
            )
            expected = [
                name
                for name in hth.HTTP_EXPOSED_TOOLS_ORDERED
                if name in {"skills_list", "web_search"}
            ]
            expected.extend(_CANONICAL_SESSION_TOOLS)
            assert _tool_names(listed) == expected

            def _omit(data: dict[str, Any]) -> None:
                data["local"].pop("session_allowed_tools", None)

            _rewrite_store(store_path, _omit)
            omitted = await client.post(
                "/mcp",
                headers=_auth(created["token"]),
                json=_rpc("tools/list"),
            )
            assert _tool_names(omitted) == expected

        hth.update_host_token(
            store_path,
            "local",
            session_allowed_tools=["todo_list", "intercom"],
        )
        # The streamable session manager accepts a single lifespan per app.
        async with _open_asgi_client(_app(store_path, broker=scope)) as client:
            subset = await client.post(
                "/mcp",
                headers=_auth(created["token"]),
                json=_rpc("tools/list"),
            )
            assert _tool_names(subset) == [
                name
                for name in hth.HTTP_EXPOSED_TOOLS_ORDERED
                if name in {"skills_list", "web_search"}
            ] + ["intercom", "todo_list"]

    @pytest.mark.asyncio
    async def test_list_fail_closed(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import agent.delegated_mcp_scope as scope

        box = _patch_live(monkeypatch, _local_host_config())
        store_path = tmp_path / "hermes-tools-tokens.json"
        peer = hth.create_host_token(store_path, "peer", allow_session_leases=False)
        local = hth.create_host_token(store_path, "local", allow_session_leases=True)
        five = list(hth.HTTP_EXPOSED_TOOLS_ORDERED)

        async def _names(token: str) -> list[str]:
            # Each lifespan needs its own session manager instance.
            fresh = _app(store_path, broker=scope)
            async with _open_asgi_client(fresh) as client:
                response = await client.post(
                    "/mcp", headers=_auth(token), json=_rpc("tools/list")
                )
            return _tool_names(response)

        def _set_peer(**fields: Any) -> None:
            def _mutate(data: dict[str, Any]) -> None:
                data["peer"].update(fields)

            _rewrite_store(store_path, _mutate)

        _set_peer(local=False, allow_session_leases=True)
        assert await _names(peer["token"]) == five

        _set_peer(local=True, allow_session_leases=True)
        box["cfg"] = _t3_config(
            "local",
            {"peer": SimpleNamespace(local=False)},
            {"peer": "http://127.0.0.1:9"},
        )
        assert await _names(peer["token"]) == five

        box["cfg"] = _t3_config("local", {}, {})
        assert await _names(peer["token"]) == five

        box["cfg"] = None
        assert await _names(peer["token"]) == five

        box["cfg"] = _t3_config(
            "peer",
            {"peer": SimpleNamespace(local=True)},
            {"peer": "http://127.0.0.1:9"},
        )
        _set_peer(local="true", allow_session_leases="true")
        assert await _names(peer["token"]) == five

        async with _open_asgi_client(_app(store_path, broker=scope)) as client:
            rejected = await client.post(
                "/mcp",
                headers=_auth(peer["token"]),
                json=_rpc("tools/call", {"name": "todo_list", "arguments": {}}),
            )
        assert _error_body(rejected)["error"] == "lease_rejected"

        box["cfg"] = _local_host_config()
        assert await _names(local["token"]) == five + list(_CANONICAL_SESSION_TOOLS)

    @pytest.mark.asyncio
    async def test_list_no_broker(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import uvicorn

        store_path = tmp_path / "hermes-tools-tokens.json"
        created = hth.create_host_token(store_path, "local")
        _rewrite_store(
            store_path,
            lambda data: data["local"].update(
                {
                    "local": True,
                    "allow_session_leases": True,
                    "session_allowed_tools": list(_CANONICAL_SESSION_TOOLS),
                }
            ),
        )
        app = _app(store_path)
        async with _open_asgi_client(app) as client:
            listed = await client.post(
                "/mcp", headers=_auth(created["token"]), json=_rpc("tools/list")
            )
            assert _tool_names(listed) == list(hth.HTTP_EXPOSED_TOOLS_ORDERED)
            resources = await client.post(
                "/mcp", headers=_auth(created["token"]), json=_rpc("resources/list")
            )
            assert _SESSION_CONTEXT_URI not in _resource_uris(resources)

        class _ProbeServer:
            def __init__(self, config: Any) -> None:
                self.config = config

            def run(self) -> None:
                async def _exercise() -> None:
                    async with _open_asgi_client(self.config.app) as client:
                        response = await client.post(
                            "/mcp",
                            headers=_auth(created["token"]),
                            json=_rpc("tools/list"),
                        )
                        names = _tool_names(response)
                        assert names == list(hth.HTTP_EXPOSED_TOOLS_ORDERED)

                # main() may already be inside a running loop in this module.
                import threading

                box: dict[str, Exception] = {}

                def _target() -> None:
                    try:
                        asyncio.run(_exercise())
                    except Exception as exc:
                        box["error"] = exc

                worker = threading.Thread(target=_target)
                worker.start()
                worker.join()
                if "error" in box:
                    raise box["error"]

        monkeypatch.setattr(uvicorn, "Server", _ProbeServer)
        assert hth.main(
            ["--host", "127.0.0.1", "--port", "8765", "--token-store", str(store_path)]
        ) == 0

    @pytest.mark.asyncio
    async def test_bearer_401_unchanged(self, tmp_path: Path) -> None:
        store_path = tmp_path / "tokens.json"
        hth.create_host_token(store_path, "peer")
        app = _app(store_path)
        calls = (
            ("initialize", _init_payload()["params"]),
            ("tools/list", None),
            ("tools/call", {"name": "skills_list", "arguments": {}}),
            ("tools/call", {"name": "todo_list", "arguments": {}}),
        )
        headers_list = (
            dict(MCP_HEADERS),
            {**MCP_HEADERS, "Authorization": "Bearer not-a-real-token"},
        )
        async with _open_asgi_client(app) as client:
            for headers in headers_list:
                for method, params in calls:
                    response = await client.post(
                        "/mcp", headers=headers, json=_rpc(method, params)
                    )
                    assert response.status_code == 401
                    assert response.json() == {"error": "unauthorized"}
                    assert "lease_" not in response.text

    @pytest.mark.asyncio
    async def test_slice1_call_without_lease(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import agent.delegated_mcp_scope as scope

        _patch_live(monkeypatch, _local_host_config())
        store_path = tmp_path / "tokens.json"
        created = hth.create_host_token(store_path, "local", allow_session_leases=True)
        app = _app(store_path, broker=scope)
        async with _open_asgi_client(app) as client:
            response = await client.post(
                "/mcp",
                headers=_auth(created["token"]),
                json=_rpc("tools/call", {"name": "skills_list", "arguments": {}}),
            )
        assert _result(response)["isError"] is False
        assert json.loads(_tool_text(response))["tool"] == "skills_list"

    @pytest.mark.asyncio
    async def test_session_header_codes(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import agent.delegated_mcp_scope as scope

        _patch_live(monkeypatch, _local_host_config())
        store_path = tmp_path / "tokens.json"
        audit_log, audit_lines = _make_audit_capture("session-headers")
        created = hth.create_host_token(store_path, "local", allow_session_leases=True)
        app = _app(store_path, broker=scope, audit_logger=audit_log)
        agent = _agent("sess-headers")
        async with _open_asgi_client(app) as client:
            missing = await client.post(
                "/mcp",
                headers=_auth(created["token"]),
                json=_rpc("tools/call", {"name": "todo_list", "arguments": {}}),
            )
            assert _error_body(missing)["error"] == "lease_required"

            bad = await client.post(
                "/mcp",
                headers=_lease_headers(created["token"], "not-a-lease"),
                json=_rpc("tools/call", {"name": "todo_list", "arguments": {}}),
            )
            assert _error_body(bad)["error"] == "lease_rejected"

            oversized = "L" * 129
            audit_lines.clear()
            long = await client.post(
                "/mcp",
                headers=_lease_headers(created["token"], oversized),
                json=_rpc("tools/call", {"name": "todo_list", "arguments": {}}),
            )
            assert _error_body(long)["error"] == "lease_rejected"
            assert oversized not in long.text
            assert oversized not in "\n".join(audit_lines)

            other = _issue(agent, "other-host")
            foreign = await client.post(
                "/mcp",
                headers=_lease_headers(created["token"], other.token),
                json=_rpc("tools/call", {"name": "todo_list", "arguments": {}}),
            )
            assert _error_body(foreign)["error"] == "lease_rejected"

            matched = _issue(agent, "local")
            ok = await client.post(
                "/mcp",
                headers=_lease_headers(created["token"], matched.token),
                json=_rpc("tools/call", {"name": "todo_list", "arguments": {}}),
            )
        assert _result(ok)["isError"] is False

    @pytest.mark.asyncio
    async def test_two_leases_todos_and_revoke(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import agent.delegated_mcp_scope as scope

        _patch_live(monkeypatch, _local_host_config())
        store_path = tmp_path / "tokens.json"
        created = hth.create_host_token(store_path, "local", allow_session_leases=True)
        app = _app(store_path, broker=scope)
        agent_a = _agent("sess-a")
        agent_b = _agent("sess-b")
        lease_a = _issue(agent_a, "local")
        lease_b = _issue(agent_b, "local")

        def _todo(content: str, item_id: str, **extra: str) -> dict[str, Any]:
            arguments: dict[str, Any] = {
                "todos": [{"id": item_id, "content": content, "status": "pending"}],
                "merge": False,
            }
            arguments.update(extra)
            return {"name": "todo_list", "arguments": arguments}

        async with _open_asgi_client(app) as client:
            await client.post(
                "/mcp",
                headers=_lease_headers(created["token"], lease_a.token),
                json=_rpc("tools/call", _todo("alpha", "a")),
            )
            await client.post(
                "/mcp",
                headers=_lease_headers(created["token"], lease_b.token),
                json=_rpc("tools/call", _todo("beta", "b")),
            )
            read_a = await client.post(
                "/mcp",
                headers=_lease_headers(created["token"], lease_a.token),
                json=_rpc("tools/call", {"name": "todo_list", "arguments": {}}),
            )
            read_b = await client.post(
                "/mcp",
                headers=_lease_headers(created["token"], lease_b.token),
                json=_rpc("tools/call", {"name": "todo_list", "arguments": {}}),
            )
            alpha = [
                item["content"] for item in json.loads(_tool_text(read_a))["todos"]
            ]
            beta = [
                item["content"] for item in json.loads(_tool_text(read_b))["todos"]
            ]
            assert alpha == ["alpha"]
            assert beta == ["beta"]
            spoofed = await client.post(
                "/mcp",
                headers=_lease_headers(created["token"], lease_a.token),
                json=_rpc(
                    "tools/call",
                    _todo("spoof", "s", session_id=agent_b.session_id),
                ),
            )
            assert _result(spoofed)["isError"] is False
            assert [item["content"] for item in agent_a._todo_store.read()] == ["spoof"]
            assert [item["content"] for item in agent_b._todo_store.read()] == ["beta"]

            scope.revoke_lease(lease_a.token)
            before = agent_a._todo_store.read()
            replay = await client.post(
                "/mcp",
                headers=_lease_headers(created["token"], lease_a.token),
                json=_rpc("tools/call", _todo("gamma", "g")),
            )
            assert _error_body(replay)["error"] in {"lease_rejected", "lease_revoked"}
            assert agent_a._todo_store.read() == before
            sibling = await client.post(
                "/mcp",
                headers=_lease_headers(created["token"], lease_b.token),
                json=_rpc("tools/call", {"name": "todo_list", "arguments": {}}),
            )
        sibling_items = json.loads(_tool_text(sibling))["todos"]
        assert [item["content"] for item in sibling_items] == ["beta"]

    @pytest.mark.asyncio
    async def test_revoke_under_lock(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import agent.delegated_mcp_scope as scope
        import agent.transports.delegated_mcp_tools as session_tools

        _patch_live(monkeypatch, _local_host_config())
        store_path = tmp_path / "tokens.json"
        created = hth.create_host_token(store_path, "local", allow_session_leases=True)
        app = _app(store_path, broker=scope)
        agent = _agent("sess-lock")
        lease = _issue(agent, "local")
        state = {"n": 0}
        real = scope.validate_lease

        def _wrapped(token: str, **kwargs: Any) -> Any:
            state["n"] += 1
            if state["n"] == 1:
                return real(token, **kwargs)
            raise scope.DelegatedMcpLeaseError()

        monkeypatch.setattr(scope, "validate_lease", _wrapped)
        calls: list[str] = []

        def _spy(name: str, arguments: Any, lease_obj: Any) -> str:
            calls.append(name)
            return "{}"

        monkeypatch.setattr(session_tools, "invoke_session_tool", _spy)
        async with _open_asgi_client(app) as client:
            response = await client.post(
                "/mcp",
                headers=_lease_headers(created["token"], lease.token),
                json=_rpc("tools/call", {"name": "todo_list", "arguments": {}}),
            )
        assert _error_body(response)["error"] == "lease_revoked"
        assert calls == []
        assert agent._delegated_mcp_dispatch_lock.acquire(timeout=0.5)
        agent._delegated_mcp_dispatch_lock.release()

    @pytest.mark.asyncio
    async def test_memory_stage_write(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import agent.delegated_mcp_scope as scope
        import hermes_cli.config as cfg
        from approval import write_approval as wa
        from tools.memory_tool import load_on_disk_store

        _patch_live(monkeypatch, _local_host_config())
        store_path = tmp_path / "tokens.json"
        created = hth.create_host_token(store_path, "local", allow_session_leases=True)
        app = _app(store_path, broker=scope)
        agent = _agent("sess-memory")
        lease = _issue(agent, "local")
        async with _open_asgi_client(app) as client:
            # Default write_approval=false writes directly via memory_tool().
            direct = await client.post(
                "/mcp",
                headers=_lease_headers(created["token"], lease.token),
                json=_rpc(
                    "tools/call",
                    {
                        "name": "memory",
                        "arguments": {
                            "target": "memory",
                            "operations": [{"action": "add", "content": "note"}],
                        },
                    },
                ),
            )
            assert _result(direct)["isError"] is False
            direct_body = json.loads(_tool_text(direct))
            assert direct_body["success"] is True
            assert direct_body.get("staged") is None
            assert load_on_disk_store().memory_entries == ["note"]
            assert wa.pending_count(wa.MEMORY) == 0

            # With write_approval=true, stages a canonical pinned batch without polling.
            config = cfg.load_config()
            config.setdefault("memory", {})["write_approval"] = True
            cfg.save_config(config)

            staged = await client.post(
                "/mcp",
                headers=_lease_headers(created["token"], lease.token),
                json=_rpc(
                    "tools/call",
                    {
                        "name": "memory",
                        "arguments": {
                            "target": "memory",
                            "operations": [
                                {"action": "patch", "old_text": "note", "content": "updated note"},
                            ],
                        },
                    },
                ),
            )
            assert _result(staged)["isError"] is False
            staged_body = json.loads(_tool_text(staged))
            assert staged_body["success"] is True
            assert staged_body["staged"] is True
            rec = wa.get_pending(wa.MEMORY, staged_body["pending_id"])
            assert rec is not None
            assert rec["payload"]["action"] == "batch"
            assert rec["payload"]["operations"][0]["matched_entry"] == "note"

    @pytest.mark.asyncio
    async def test_intercom_ask_clamps_99999(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import agent.delegated_mcp_scope as scope
        import agent.transports.delegated_mcp_tools as session_tools

        _patch_live(monkeypatch, _local_host_config())
        store_path = tmp_path / "tokens.json"
        created = hth.create_host_token(store_path, "local", allow_session_leases=True)
        app = _app(store_path, broker=scope)
        agent = _agent("sess-ask")
        lease = _issue(agent, "local")
        budgets: list[int] = []
        real_budget = session_tools._ask_budget

        def _budget(timeout: Any) -> int:
            value = real_budget(timeout)
            budgets.append(value)
            return value

        monkeypatch.setattr(session_tools, "_ask_budget", _budget)
        monkeypatch.setattr(
            "plugins.intercom.route.send",
            lambda *args, **kwargs: {"ok": True, "message_id": "m-ask"},
        )
        started = time.monotonic()
        async with _open_asgi_client(app) as client:
            response = await asyncio.wait_for(
                client.post(
                    "/mcp",
                    headers=_lease_headers(created["token"], lease.token),
                    json=_rpc(
                        "tools/call",
                        {
                            "name": "intercom",
                            "arguments": {
                                "action": "ask",
                                "to": "peer",
                                "message": "ping",
                                "timeout": 99999,
                            },
                        },
                    ),
                ),
                timeout=5,
            )
        assert time.monotonic() - started < 5
        body = json.loads(_tool_text(response))
        assert body["pending"] is True
        assert body["timeout_seconds"] == 59
        assert budgets == [59]

    @pytest.mark.asyncio
    async def test_subagent_forbidden(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import agent.delegated_mcp_scope as scope

        _patch_live(monkeypatch, _local_host_config())
        store_path = tmp_path / "tokens.json"
        created = hth.create_host_token(store_path, "local", allow_session_leases=True)
        app = _app(store_path, broker=scope)
        agent = _agent("sess-sub", depth=1)
        lease = _issue(agent, "local")
        assert lease.caller_kind == "subagent"
        cron_calls: list[str] = []

        def _cron(*args: Any, **kwargs: Any) -> str:
            cron_calls.append("cron")
            return "{}"

        monkeypatch.setattr("tools.cronjob_tools.cronjob", _cron)
        async with _open_asgi_client(app) as client:
            role = await client.post(
                "/mcp",
                headers=_lease_headers(created["token"], lease.token),
                json=_rpc(
                    "tools/call",
                    {
                        "name": "session_role",
                        "arguments": {"action": "write", "name": "r", "content": "c"},
                    },
                ),
            )
            cron = await client.post(
                "/mcp",
                headers=_lease_headers(created["token"], lease.token),
                json=_rpc(
                    "tools/call",
                    {"name": "cronjob_manage", "arguments": {"action": "list"}},
                ),
            )
        assert _error_body(role) == {
            "error": "caller_forbidden",
            "tool": "session_role",
        }
        assert _error_body(cron) == {
            "error": "caller_forbidden",
            "tool": "cronjob_manage",
        }
        assert cron_calls == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize("source", ["kanban", "tool", "oneshot", "a2a"])
    async def test_cron_blocked_session_source(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        source: str,
    ) -> None:
        import agent.delegated_mcp_scope as scope
        from gateway.session_policy import _ACTIVE_POLICY

        _patch_live(monkeypatch, _local_host_config())
        store_path = tmp_path / "tokens.json"
        created = hth.create_host_token(store_path, "local", allow_session_leases=True)
        app = _app(store_path, broker=scope)
        policy = _ACTIVE_POLICY.set(SimpleNamespace(source=source, platform="cli"))
        try:
            agent = _agent(f"sess-{source}")
            lease = _issue(agent, "local")
        finally:
            _ACTIVE_POLICY.reset(policy)
        assert lease.caller_kind == "oneshot"
        cron_calls: list[str] = []
        monkeypatch.setattr(
            "tools.cronjob_tools.cronjob",
            lambda *args, **kwargs: cron_calls.append("cron") or "{}",
        )
        async with _open_asgi_client(app) as client:
            response = await client.post(
                "/mcp",
                headers=_lease_headers(created["token"], lease.token),
                json=_rpc(
                    "tools/call",
                    {"name": "cronjob_manage", "arguments": {"action": "list"}},
                ),
            )
        assert _error_body(response)["error"] == "caller_forbidden"
        assert cron_calls == []

    @pytest.mark.asyncio
    async def test_cron_require_operator_before_write(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import agent.delegated_mcp_scope as scope

        _patch_live(monkeypatch, _local_host_config())
        store_path = tmp_path / "tokens.json"
        created = hth.create_host_token(store_path, "local", allow_session_leases=True)
        app = _app(store_path, broker=scope)
        agent = _agent("sess-operator")
        lease = _issue(agent, "local")
        assert lease.caller_kind == "operator"
        installed = _install_session_roles(monkeypatch)
        order: list[tuple[str, str]] = []

        def _require(session_id: str | None) -> None:
            order.append(("require", str(session_id)))

        installed.tool.require_operator = _require

        def _cron(*args: Any, **kwargs: Any) -> str:
            order.append(("cron", str(kwargs.get("session_id"))))
            return "{}"

        monkeypatch.setattr("tools.cronjob_tools.cronjob", _cron)
        async with _open_asgi_client(app) as client:
            response = await client.post(
                "/mcp",
                headers=_lease_headers(created["token"], lease.token),
                json=_rpc(
                    "tools/call",
                    {"name": "cronjob_manage", "arguments": {"action": "list"}},
                ),
            )
        assert _result(response)["isError"] is False
        assert order[0] == ("require", lease.session_id)
        assert order[1][0] == "cron"
        assert order[1][1] == lease.session_id

    @pytest.mark.asyncio
    async def test_unknown_argument(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import agent.delegated_mcp_scope as scope
        import agent.transports.delegated_mcp_tools as session_tools

        _patch_live(monkeypatch, _local_host_config())
        store_path = tmp_path / "tokens.json"
        created = hth.create_host_token(store_path, "local", allow_session_leases=True)
        app = _app(store_path, broker=scope)
        agent = _agent("sess-args")
        lease = _issue(agent, "local")
        calls: list[Any] = []
        monkeypatch.setattr(
            session_tools,
            "_todo_tool",
            lambda **kwargs: calls.append(kwargs) or "{}",
        )
        secret = "SECRET_VALUE_SHOULD_NOT_LEAK"
        async with _open_asgi_client(app) as client:
            response = await client.post(
                "/mcp",
                headers=_lease_headers(created["token"], lease.token),
                json=_rpc(
                    "tools/call",
                    {
                        "name": "todo_list",
                        "arguments": {"todos": [], "injected": secret},
                    },
                ),
            )
        body = _error_body(response)
        assert body["error"] == "invalid_arguments"
        assert body["key"] == "injected"
        assert secret not in response.text
        assert calls == []

    @pytest.mark.asyncio
    async def test_canary_absent(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        import agent.delegated_mcp_scope as scope

        _patch_live(monkeypatch, _local_host_config())
        store_path = tmp_path / "tokens.json"
        audit_log, audit_lines = _make_audit_capture("canary-lease")
        created = hth.create_host_token(store_path, "local", allow_session_leases=True)
        app = _app(store_path, broker=scope, audit_logger=audit_log)
        canary = "CANARY_LEASE_HEADER_VALUE_123456789"
        token_hash = hashlib.sha256(created["token"].encode("utf-8")).hexdigest()
        caplog.set_level(logging.DEBUG)
        async with _open_asgi_client(app) as client:
            rejected = await client.post(
                "/mcp",
                headers=_lease_headers(created["token"], canary),
                json=_rpc("tools/call", {"name": "todo_list", "arguments": {}}),
            )
            listed = await client.post(
                "/mcp",
                headers=_lease_headers(created["token"], canary),
                json=_rpc("tools/list"),
            )
        assert _error_body(rejected)["error"] == "lease_rejected"
        assert _result(listed)["tools"]
        blob = "\n".join(audit_lines) + "\n" + rejected.text + "\n" + caplog.text
        assert canary not in blob
        assert created["token"] not in "\n".join(audit_lines)
        assert token_hash not in "\n".join(audit_lines)

    @pytest.mark.asyncio
    async def test_lease_failure_throttle_and_rate(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import agent.delegated_mcp_scope as scope

        _patch_live(monkeypatch, _local_host_config())
        store_path = tmp_path / "tokens.json"
        created = hth.create_host_token(store_path, "local", allow_session_leases=True)
        auth_app = _app(store_path, broker=scope, auth_failure_max=2)
        async with _open_asgi_client(auth_app) as client:
            for _ in range(2):
                response = await client.post(
                    "/mcp",
                    headers=_auth(created["token"]),
                    json=_rpc("tools/call", {"name": "todo_list", "arguments": {}}),
                )
                assert response.status_code == 200
                assert _error_body(response)["error"] == "lease_required"
            initialized = await client.post(
                "/mcp", headers=_auth(created["token"]), json=_init_payload()
            )
            assert initialized.status_code == 200
            for _ in range(2):
                denied = await client.post(
                    "/mcp",
                    headers={**MCP_HEADERS, "Authorization": "Bearer wrong-token"},
                    json=_init_payload(),
                )
                assert denied.status_code == 401
            limited = await client.post(
                "/mcp",
                headers={**MCP_HEADERS, "Authorization": "Bearer wrong-token"},
                json=_init_payload(),
            )
            assert limited.status_code == 429

        rate_app = _app(store_path, broker=scope, rate_limit_max=2)
        async with _open_asgi_client(rate_app) as client:
            for _ in range(2):
                response = await client.post(
                    "/mcp",
                    headers=_auth(created["token"]),
                    json=_rpc("tools/call", {"name": "todo_list", "arguments": {}}),
                )
                assert response.status_code == 200
            blocked = await client.post(
                "/mcp",
                headers=_auth(created["token"]),
                json=_rpc("tools/call", {"name": "todo_list", "arguments": {}}),
            )
        assert blocked.status_code == 429
        assert blocked.json()["error"] == "rate_limit_exceeded"

    @pytest.mark.asyncio
    async def test_instructions_and_resource(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import agent.delegated_mcp_scope as scope
        import agent.transports.delegated_mcp_tools as session_tools

        _patch_live(monkeypatch, _local_host_config())
        monkeypatch.setattr(session_tools, "_load_soul_text", lambda: "soul")
        monkeypatch.setattr(session_tools, "_load_memory_text", lambda: "mem")
        monkeypatch.setattr(session_tools, "_load_user_text", lambda: "user")
        monkeypatch.setattr(session_tools, "_load_role_text", lambda session_id: "role")
        store_path = tmp_path / "tokens.json"
        remote = hth.create_host_token(store_path, "peer", allow_session_leases=False)
        local = hth.create_host_token(store_path, "local", allow_session_leases=True)
        app = _app(store_path, broker=scope)
        agent = _agent("sess-context")
        lease = _issue(agent, "local")
        async with _open_asgi_client(app) as client:
            plain = await client.post(
                "/mcp", headers=_auth(remote["token"]), json=_init_payload()
            )
            assert _result(plain)["instructions"] == hth.HTTP_SERVER_INSTRUCTIONS
            opted = await client.post(
                "/mcp", headers=_auth(local["token"]), json=_init_payload()
            )
            instructions = _result(opted)["instructions"]
            assert instructions.startswith(hth.HTTP_SERVER_INSTRUCTIONS)
            assert instructions == f"{hth.HTTP_SERVER_INSTRUCTIONS} {_SESSION_SENTENCE}"
            assert local["token"] not in instructions
            remote_resources = await client.post(
                "/mcp", headers=_auth(remote["token"]), json=_rpc("resources/list")
            )
            assert _SESSION_CONTEXT_URI not in _resource_uris(remote_resources)
            local_resources = await client.post(
                "/mcp", headers=_auth(local["token"]), json=_rpc("resources/list")
            )
            assert _SESSION_CONTEXT_URI in _resource_uris(local_resources)
            tool_response = await client.post(
                "/mcp",
                headers=_lease_headers(local["token"], lease.token),
                json=_rpc("tools/call", {"name": "session_context", "arguments": {}}),
            )
            resource_response = await client.post(
                "/mcp",
                headers=_lease_headers(local["token"], lease.token),
                json=_rpc("resources/read", {"uri": _SESSION_CONTEXT_URI}),
            )
        tool_text = _tool_text(tool_response)
        resource_text = _result(resource_response)["contents"][0]["text"]
        assert _result(tool_response)["isError"] is False
        assert resource_text == tool_text
        assert local["token"] not in tool_text
        assert lease.token not in tool_text

    @pytest.mark.asyncio
    async def test_gateway_passes_broker_in_process(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import uvicorn

        import agent.delegated_mcp_scope as scope

        monkeypatch.delenv("WEB_CONCURRENCY", raising=False)
        store_path = tmp_path / "tokens.json"
        hth.create_host_token(store_path, "peer-gw")
        seen: dict[str, Any] = {}
        real = hth.create_hermes_tools_http_app

        def _spy(**kwargs: Any) -> Any:
            seen["broker"] = kwargs.get("broker")
            accepted = inspect.signature(real).parameters
            filtered = {key: value for key, value in kwargs.items() if key in accepted}
            return real(**filtered)

        monkeypatch.setattr(hth, "create_hermes_tools_http_app", _spy)

        class _IdleServer:
            def __init__(self, config: Any) -> None:
                self.config = config
                self.started = False
                self.should_exit = False

            async def serve(self, sockets: Any = None) -> None:
                self.started = True

            def install_signal_handlers(self) -> None:
                return None

        monkeypatch.setattr(uvicorn, "Server", _IdleServer)
        port = _free_loopback_port()
        handle = await lifecycle.start_hermes_tools_http_if_enabled(
            {
                "hermes_tools_http": {
                    "enabled": True,
                    "host": "127.0.0.1",
                    "port": port,
                    "token_store_path": str(store_path),
                }
            },
            tool_defs=_synthetic_tool_defs(),
        )
        try:
            assert handle is not None
            assert seen["broker"] is scope
            workers = getattr(handle.server.config, "workers", 1)
            assert not isinstance(workers, int) or workers <= 1
            signature = inspect.signature(lifecycle.start_hermes_tools_http_if_enabled)
            assert "broker" in signature.parameters
        finally:
            if handle is not None:
                await lifecycle.stop_hermes_tools_http(handle)
