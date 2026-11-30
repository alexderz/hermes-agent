"""Unit and mock-WebSocket contract tests for T3 Effect-RPC v2 client."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import stat
import sys
import time
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
import websockets

_PLUGIN_DIR = str(Path(__file__).resolve().parents[1])
if _PLUGIN_DIR not in sys.path:
    sys.path.insert(0, _PLUGIN_DIR)

from config import T3ClientTokenStore, T3TokenRecord
from rpc_client import (
    OAUTH_GRANT_TYPE,
    OAUTH_REQUESTED_TOKEN_TYPE,
    OAUTH_SUBJECT_TOKEN_TYPE,
    T3AuthError,
    T3ConnectionError,
    T3RpcCallError,
    T3RpcClient,
    T3RpcError,
    T3TransportSecurityError,
    exchange_pairing_code,
    http_to_ws_url,
    mint_ws_ticket,
    validate_t3_base_url,
)
import rpc_client


# --------------------------------------------------------------------------- #
# Transport security validation tests                                         #
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1:3773",
        "ws://127.0.0.1:3773",
        "http://[::1]:3773",
        "ws://[::1]:3773",
        "http://localhost:3773",
        "ws://localhost:3773",
        "http://100.64.0.1:3773",
        "ws://100.100.100.100:3773",
        "http://100.127.255.254:3773",
        "http://worker.tailnet.ts.net:3773",
        "ws://worker.tailnet.ts.net:3773",
        "https://peer.example.test:8443",
        "wss://peer.example.test:8443",
        "https://192.0.2.10:8443",
        "wss://198.51.100.5:8443",
    ],
)
def test_validate_t3_base_url_accepts_safe_urls(url: str) -> None:
    assert validate_t3_base_url(url) == url


@pytest.mark.parametrize(
    "bad_url",
    [
        "",
        "ftp://127.0.0.1:3773",
        "file:///etc/passwd",
        "http://192.0.2.10:3773",
        "ws://198.51.100.5:3773",
        "http://203.0.113.9:3773",
        "http://10.0.0.5:3773",
        "http://172.16.0.5:3773",
        "http://192.168.1.5:3773",
        "http://peer.example.test:3773",
        "ws://peer.example.test:3773",
        "http://100.128.0.1:3773",  # outside 100.64.0.0/10
        "http://100.63.255.255:3773",  # outside 100.64.0.0/10
        "http://[::ffff:192.0.2.10]:3773",  # IPv4-mapped non-loopback
        "http://fake-ts.net:3773",
        "http://.ts.net:3773",
        "https://user:pass@peer.example.test",
        "https://peer.example.test#frag",
        "https://",
    ],
)
def test_validate_t3_base_url_rejects_unsafe_or_malformed(bad_url: str) -> None:
    with pytest.raises(T3TransportSecurityError):
        validate_t3_base_url(bad_url)


def test_http_to_ws_url_conversion() -> None:
    assert http_to_ws_url("http://127.0.0.1:3773/") == "ws://127.0.0.1:3773"
    assert http_to_ws_url("https://peer.example.test/") == "wss://peer.example.test"
    assert http_to_ws_url("wss://peer.example.test") == "wss://peer.example.test"


# --------------------------------------------------------------------------- #
# OAuth pairing exchange & wsTicket minting tests                             #
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_exchange_pairing_code_form_contract() -> None:
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["method"] = request.method
        seen["url"] = str(request.url)
        seen["content_type"] = request.headers.get("content-type")
        seen["body"] = parse_qs(request.content.decode("utf-8"))
        return httpx.Response(
            200,
            json={
                "access_token": "tok-exchanged-abc",
                "token_type": "Bearer",
                "expires_in": 2592000,
                "scope": "rpc:read rpc:write",
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
        result = await exchange_pairing_code(
            "https://peer.example.test",
            "PAIR12345678",
            "hermes-test",
            http_client=http_client,
        )

    assert seen["method"] == "POST"
    assert seen["url"] == "https://peer.example.test/oauth/token"
    assert "application/x-www-form-urlencoded" in (seen["content_type"] or "")
    assert seen["body"]["grant_type"] == [OAUTH_GRANT_TYPE]
    assert seen["body"]["subject_token"] == ["PAIR12345678"]
    assert seen["body"]["subject_token_type"] == [OAUTH_SUBJECT_TOKEN_TYPE]
    assert seen["body"]["requested_token_type"] == [OAUTH_REQUESTED_TOKEN_TYPE]
    assert seen["body"]["client_label"] == ["hermes-test"]
    assert result["access_token"] == "tok-exchanged-abc"
    assert result["expires_at"] > time.time() + 2500000


@pytest.mark.asyncio
async def test_exchange_pairing_code_401_raises_auth_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"error": "invalid_grant"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
        with pytest.raises(T3AuthError, match="hermes t3 pair"):
            await exchange_pairing_code(
                "http://127.0.0.1:3773",
                "EXPIREDCODE1",
                http_client=http_client,
            )


@pytest.mark.asyncio
async def test_mint_ws_ticket_contract_and_401() -> None:
    seen_headers: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen_headers.update(dict(request.headers))
        if request.headers.get("authorization") == "Bearer expired-tok":
            return httpx.Response(401, json={"error": "expired"})
        assert request.url.path == "/api/auth/websocket-ticket/rpc"
        return httpx.Response(200, json={"ticket": "wst-short-lived-xyz"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
        ticket = await mint_ws_ticket("http://127.0.0.1:3773", "good-tok", http_client=http_client)
        assert ticket == "wst-short-lived-xyz"
        assert seen_headers.get("authorization") == "Bearer good-tok"

        with pytest.raises(T3AuthError, match="hermes t3 pair"):
            await mint_ws_ticket("http://127.0.0.1:3773", "expired-tok", http_client=http_client)


# --------------------------------------------------------------------------- #
# Local mock Effect-RPC v2 WebSocket server fixture                           #
# --------------------------------------------------------------------------- #


class _MockT3WsServer:
    """In-process loopback Effect-RPC v2 WebSocket server for contract testing."""

    def __init__(self) -> None:
        self.connections: list[dict[str, Any]] = []
        self.received_frames: list[dict[str, Any]] = []
        self.pongs_received: int = 0
        self.acks_received: list[str] = []
        self.interrupts_received: list[str] = []
        self.pair_client_calls: int = 0
        self.drop_first_stream_after_chunk: bool = False
        self.always_drop_stream_after_chunk: bool = False
        self.project_conflict_mode: str | None = None  # "metadata" | "regex" | "regex_401" | "list"
        self.reject_upgrade_status: int | None = None
        self.rpc_unauthorized_method: str | None = None
        self.peer_links_payload: Any = []
        self.pair_client_delay_s: float = 0.0
        self.pair_client_credential: str = "BOOT-CRED-SECRET-3MIN"
        self._stream_connects: int = 0

    async def handler(self, ws: Any) -> None:
        req = getattr(ws, "request", None)
        path = getattr(req, "path", "") if req is not None else ""
        headers = dict(getattr(req, "headers", {}) or {}) if req is not None else {}
        self.connections.append({"path": path, "headers": {k.lower(): v for k, v in headers.items()}})

        async for raw in ws:
            frame = json.loads(raw)
            self.received_frames.append(frame)
            tag = frame.get("_tag")
            if tag == "Pong":
                self.pongs_received += 1
                continue
            if tag == "Ack":
                self.acks_received.append(str(frame.get("requestId")))
                continue
            if tag == "Interrupt":
                self.interrupts_received.append(str(frame.get("requestId")))
                continue
            if tag != "Request":
                continue

            rid = frame["id"]
            method = frame["tag"]
            payload = frame.get("payload") or {}

            if method == self.rpc_unauthorized_method:
                await ws.send(json.dumps({
                    "_tag": "Exit",
                    "requestId": rid,
                    "exit": {
                        "_tag": "Failure",
                        "cause": {
                            "_tag": "Fail",
                            "error": {"_tag": "UnauthorizedError", "status": 401, "message": "Token expired"},
                        },
                    },
                }))
                continue

            if method == "server.getSettings":
                await ws.send(json.dumps({"_tag": "Ping"}))
                await ws.send(json.dumps({
                    "_tag": "Exit",
                    "requestId": rid,
                    "exit": {"_tag": "Success", "value": {"hiddenThreadTags": ["hermes-managed"]}},
                }))
            elif method == "projects.mutate":
                if self.project_conflict_mode == "metadata":
                    await ws.send(json.dumps({
                        "_tag": "Exit",
                        "requestId": rid,
                        "exit": {
                            "_tag": "Failure",
                            "cause": {
                                "_tag": "Fail",
                                "error": {
                                    "_tag": "ProjectConflictError",
                                    "message": "Workspace already mapped",
                                    "existingProjectId": "proj-existing-meta",
                                },
                            },
                        },
                    }))
                elif self.project_conflict_mode in {"regex", "regex_401"}:
                    conflict_pid = (
                        "proj-hermes-a401b2c3"
                        if self.project_conflict_mode == "regex_401"
                        else "proj-existing-regex"
                    )
                    await ws.send(json.dumps({
                        "_tag": "Exit",
                        "requestId": rid,
                        "exit": {
                            "_tag": "Failure",
                            "cause": {
                                "_tag": "Fail",
                                "error": {
                                    "_tag": "ProjectConflictError",
                                    "message": f"Workspace already belongs to project {conflict_pid}.",
                                },
                            },
                        },
                    }))
                elif self.project_conflict_mode == "list":
                    await ws.send(json.dumps({
                        "_tag": "Exit",
                        "requestId": rid,
                        "exit": {
                            "_tag": "Failure",
                            "cause": {
                                "_tag": "Fail",
                                "error": {
                                    "_tag": "ProjectConflictError",
                                    "message": "Duplicate workspace root",
                                },
                            },
                        },
                    }))
                else:
                    await ws.send(json.dumps({
                        "_tag": "Exit",
                        "requestId": rid,
                        "exit": {"_tag": "Success", "value": {"projectId": payload["projectId"]}},
                    }))
            elif method == "projects.list":
                await ws.send(json.dumps({
                    "_tag": "Exit",
                    "requestId": rid,
                    "exit": {
                        "_tag": "Success",
                        "value": {
                            "projects": [
                                {"id": "proj-from-list", "workspaceRoot": "/tmp/demo-repo/"},
                            ]
                        },
                    },
                }))
            elif method == "orchestration.launchThread":
                await ws.send(json.dumps({
                    "_tag": "Exit",
                    "requestId": rid,
                    "exit": {"_tag": "Success", "value": {"threadId": payload["threadId"], "sequence": 1}},
                }))
            elif method == "orchestration.dispatchCommand":
                await ws.send(json.dumps({
                    "_tag": "Exit",
                    "requestId": rid,
                    "exit": {"_tag": "Success", "value": {"ok": True, "type": payload["type"]}},
                }))
            elif method == "orchestration.getThreadProjection":
                await ws.send(json.dumps({
                    "_tag": "Exit",
                    "requestId": rid,
                    "exit": {
                        "_tag": "Success",
                        "value": {
                            "thread": {"id": payload["threadId"], "tags": ["hermes-managed"]},
                            "runs": [{"id": "run-1", "status": "completed"}],
                            "messages": [{"id": "m1", "role": "assistant", "text": "Done!"}],
                        },
                    },
                }))
            elif method in {"orchestration.subscribeThread", "peerLinks.subscribeThread"}:
                self._stream_connects += 1
                await ws.send(json.dumps({
                    "_tag": "Chunk",
                    "requestId": rid,
                    "values": [
                        {"kind": "snapshot", "sequence": 1, "projection": {"runs": [{"id": "run-1", "status": "running"}]}},
                        {"kind": "synchronized"},
                    ],
                }))
                if self.always_drop_stream_after_chunk or (
                    self.drop_first_stream_after_chunk and self._stream_connects == 1
                ):
                    await asyncio.sleep(0.01)
                    await ws.close(code=1011, reason="simulated_drop")
                    return
                await ws.send(json.dumps({
                    "_tag": "Chunk",
                    "requestId": rid,
                    "values": [
                        {
                            "kind": "event",
                            "sequence": 2,
                            "event": {
                                "type": "turn-item.updated",
                                "payload": {"type": "assistant_message", "itemId": "a1", "text": "Hello!"},
                            },
                        },
                        {
                            "kind": "event",
                            "sequence": 3,
                            "event": {"type": "run.updated", "payload": {"runId": "run-1", "status": "completed"}},
                        },
                    ],
                }))
                if payload.get("threadId") == "thr-keepopen":
                    # Stay open until client sends Interrupt.
                    continue
                await ws.send(json.dumps({
                    "_tag": "Exit",
                    "requestId": rid,
                    "exit": {"_tag": "Success", "value": None},
                }))
            elif method == "peerLinks.list":
                await ws.send(json.dumps({
                    "_tag": "Exit",
                    "requestId": rid,
                    "exit": {"_tag": "Success", "value": self.peer_links_payload},
                }))
            elif method == "peerLinks.pairClient":
                self.pair_client_calls += 1
                if self.pair_client_delay_s:
                    await asyncio.sleep(self.pair_client_delay_s)
                await ws.send(json.dumps({
                    "_tag": "Exit",
                    "requestId": rid,
                    "exit": {
                        "_tag": "Success",
                        "value": {"status": "paired", "credential": self.pair_client_credential},
                    },
                }))


@contextlib.asynccontextmanager
async def _run_mock_ws_server(server: _MockT3WsServer):
    async def process_request(connection: Any, request: Any):
        if server.reject_upgrade_status is not None:
            return connection.respond(server.reject_upgrade_status, "Unauthorized\n")
        return None

    async with websockets.serve(
        server.handler,
        "127.0.0.1",
        0,
        process_request=process_request,
    ) as ws_srv:
        port = next(iter(ws_srv.sockets)).getsockname()[1]
        yield f"http://127.0.0.1:{port}"


def _ticket_http_client(
    ticket: str = "wst-mock-999",
    status: int = 200,
    *,
    projects_handler: Any = None,
) -> httpx.AsyncClient:
    """Mock HTTP client for ticket minting and optional ``GET /api/projects``."""
    projects_seen = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/auth/websocket-ticket/rpc":
            if status != 200:
                return httpx.Response(status, json={"error": "err"})
            return httpx.Response(200, json={"ticket": ticket})
        if request.url.path == "/api/projects" and projects_handler is not None:
            index = projects_seen["n"]
            projects_seen["n"] += 1
            return projects_handler(request, index)
        return httpx.Response(404)

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


@pytest.mark.asyncio
async def test_ws_ticket_upgrade_ping_pong_and_typed_rpcs() -> None:
    server = _MockT3WsServer()
    async with _run_mock_ws_server(server) as base_url, _ticket_http_client("wst-abc") as http_client:
        async with T3RpcClient(base_url, "long-lived-bearer", http_client=http_client) as client:
            settings = await client.server_get_settings()
            assert settings == {"hiddenThreadTags": ["hermes-managed"]}
            # Wait briefly for Pong to arrive on server.
            await asyncio.sleep(0.05)
            assert server.pongs_received >= 1

            # Verify wsTicket was used and long-lived Bearer stayed out of WS headers/URL.
            assert len(server.connections) == 1
            conn_info = server.connections[0]
            qs = parse_qs(urlsplit(conn_info["path"]).query)
            assert qs["orchestrationProtocol"] == ["2"]
            assert qs["wsTicket"] == ["wst-abc"]
            assert "authorization" not in conn_info["headers"]
            assert "long-lived-bearer" not in conn_info["path"]

            proj_id = await client.ensure_project("/tmp/demo-repo")
            assert proj_id.startswith("proj-hermes-")

            launched = await client.launch_thread(
                project_id=proj_id,
                instance_id="omp-hermes",
                model="openrouter/deepseek-v4.1-flash",
                text="hello",
                thread_id="thr-1",
            )
            assert launched["threadId"] == "thr-1"

            await client.tag_thread("thr-1", "hermes-managed")
            await client.stop_thread("thr-1", reason="user_stop")
            await client.interrupt_run("thr-1", "run-1", reason="user_interrupt")
            await client.dispatch_message("thr-1", "follow up")
            await client.dispatch_message("thr-1", "steer me", target_run_id="run-1")

            proj = await client.get_thread_projection("thr-1")
            assert proj["thread"]["tags"] == ["hermes-managed"]

    dispatch_cmds = [
        f["payload"]
        for f in server.received_frames
        if f.get("_tag") == "Request" and f.get("tag") == "orchestration.dispatchCommand"
    ]
    assert [c["type"] for c in dispatch_cmds] == [
        "thread.tag.set",
        "thread.stop",
        "run.interrupt",
        "message.dispatch",
        "message.dispatch",
    ]
    assert dispatch_cmds[3]["dispatchMode"] == {"type": "start_immediately"}
    assert dispatch_cmds[4]["dispatchMode"] == {"type": "steer_active", "targetRunId": "run-1"}


@pytest.mark.asyncio
async def test_bearer_header_fallback_loopback_allowed_but_tailscale_http_refused() -> None:
    server = _MockT3WsServer()
    async with _run_mock_ws_server(server) as base_url, _ticket_http_client(status=404) as http_client:
        async with T3RpcClient(base_url, "loopback-tok", http_client=http_client) as client:
            await client.server_get_settings()
    assert server.connections[0]["headers"].get("authorization") == "Bearer loopback-tok"

    # Non-loopback plain HTTP (Tailscale CGNAT) MUST refuse Bearer header fallback.
    async with _ticket_http_client(status=404) as http_client:
        client = T3RpcClient("http://100.64.0.5:3773", "tailnet-tok", http_client=http_client)
        with pytest.raises(T3TransportSecurityError):
            await client.connect()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mode,expected_id",
    [
        ("metadata", "proj-existing-meta"),
        ("regex", "proj-existing-regex"),
        ("list", "proj-from-list"),
    ],
)
async def test_ensure_project_reuses_existing_on_conflict(mode: str, expected_id: str) -> None:
    server = _MockT3WsServer()
    server.project_conflict_mode = mode

    def projects_handler(request: httpx.Request, index: int) -> httpx.Response:
        # Discovery misses so project.create still runs; the conflict fallback
        # then resolves "list" mode from the second GET /api/projects.
        if mode != "list" or index == 0:
            return httpx.Response(404 if mode != "list" else 200, json={"projects": []})
        assert request.method == "GET"
        assert request.headers.get("authorization") == "Bearer tok"
        return httpx.Response(
            200,
            json={"projects": [{"id": "proj-from-list", "workspaceRoot": "/tmp/demo-repo/"}]},
        )

    async with _run_mock_ws_server(server) as base_url, _ticket_http_client(
        projects_handler=projects_handler
    ) as http_client:
        async with T3RpcClient(base_url, "tok", http_client=http_client) as client:
            pid = await client.ensure_project("/tmp/demo-repo")
            assert pid == expected_id
    assert not any(frame.get("tag") == "projects.list" for frame in server.received_frames)


@pytest.mark.asyncio
async def test_subscribe_thread_acks_chunks_and_interrupts_on_early_close() -> None:
    server = _MockT3WsServer()
    async with _run_mock_ws_server(server) as base_url, _ticket_http_client() as http_client:
        async with T3RpcClient(base_url, "tok", http_client=http_client) as client:
            items = [it async for it in client.subscribe_thread("thr-normal")]
            assert len(items) == 4
            assert items[0]["kind"] == "snapshot"
            assert items[1]["kind"] == "synchronized"
            assert items[2]["kind"] == "event"
            await asyncio.sleep(0.05)
            assert len(server.acks_received) >= 2

            # Early close on keep-open stream must transmit Interrupt frame.
            sub = client.subscribe_thread("thr-keepopen")
            first = await anext(sub)
            assert first["kind"] == "snapshot"
            await sub.aclose()
            await asyncio.sleep(0.05)
            assert len(server.interrupts_received) == 1

            # Verify peerLinks.subscribeThread read fallback.
            relay_items = [it async for it in client.peer_links_subscribe_thread("env-peer-1", "thr-normal")]
            assert len(relay_items) == 4


@pytest.mark.asyncio
async def test_bounded_reconnect_recovers_stream_and_caps_attempts() -> None:
    server = _MockT3WsServer()
    server.drop_first_stream_after_chunk = True
    async with _run_mock_ws_server(server) as base_url, _ticket_http_client() as http_client:
        async with T3RpcClient(
            base_url,
            "tok",
            http_client=http_client,
            reconnect_max_attempts=3,
            reconnect_window_s=5.0,
            reconnect_base_delay_s=0.02,
        ) as client:
            items = [it async for it in client.subscribe_thread("thr-reconnect")]
    # Reconnect succeeded: 2 items before drop + 4 items after re-subscribe.
    assert len(items) == 6
    assert len(server.connections) == 2

    # Permanent connect failure must stop after reconnect_max_attempts=3.
    attempts = 0

    async def failing_ws_connect(*args: Any, **kwargs: Any) -> Any:
        nonlocal attempts
        attempts += 1
        raise OSError("connection refused")

    async with _ticket_http_client() as http_client:
        client = T3RpcClient(
            "http://127.0.0.1:3773",
            "tok",
            http_client=http_client,
            ws_connect=failing_ws_connect,
            reconnect_max_attempts=3,
            reconnect_window_s=5.0,
            reconnect_base_delay_s=0.01,
        )
        with pytest.raises(T3ConnectionError, match="reconnect exhausted"):
            await client._reconnect_bounded()
    assert attempts == 3


@pytest.mark.asyncio
async def test_401_upgrade_and_rpc_auth_errors_mention_hermes_t3_pair() -> None:
    server = _MockT3WsServer()
    server.reject_upgrade_status = 401
    async with _run_mock_ws_server(server) as base_url, _ticket_http_client() as http_client:
        client = T3RpcClient(base_url, "tok", http_client=http_client)
        with pytest.raises(T3AuthError, match="hermes t3 pair"):
            await client.connect()

    server.reject_upgrade_status = None
    server.rpc_unauthorized_method = "server.getSettings"
    async with _run_mock_ws_server(server) as base_url, _ticket_http_client() as http_client:
        async with T3RpcClient(base_url, "tok", http_client=http_client) as client:
            with pytest.raises(T3AuthError, match="hermes t3 pair"):
                await client.server_get_settings()


@pytest.mark.asyncio
async def test_peer_links_pair_client_serialized_url_pinned_and_no_secret_logs(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    server = _MockT3WsServer()
    server.pair_client_delay_s = 0.05
    server.pair_client_credential = "SUPER-SECRET-BOOTSTRAP-CRED"
    server.peer_links_payload = {
        "links": [
            {
                "environmentId": "env-peer-a",
                "label": "peer-a",
                "urls": ["https://peer-a.example.test:8443"],
                "status": "reachable",
            }
        ]
    }
    exchange_calls = 0

    def http_handler(request: httpx.Request) -> httpx.Response:
        nonlocal exchange_calls
        if request.url.path == "/api/auth/websocket-ticket/rpc":
            return httpx.Response(200, json={"ticket": "wst-1"})
        if request.url.path == "/oauth/token":
            exchange_calls += 1
            body = parse_qs(request.content.decode("utf-8"))
            assert body["subject_token"] == ["SUPER-SECRET-BOOTSTRAP-CRED"]
            return httpx.Response(
                200,
                json={"access_token": f"PEER-ACCESS-TOKEN-{exchange_calls}", "expires_in": 86400},
            )
        return httpx.Response(404)

    store = T3ClientTokenStore(hermes_home=tmp_path)
    async with _run_mock_ws_server(server) as base_url, httpx.AsyncClient(
        transport=httpx.MockTransport(http_handler)
    ) as http_client:
        async with T3RpcClient(
            base_url, "primary-tok", http_client=http_client, token_store=store
        ) as client:
            links = await client.peer_links_list()
            assert len(links) == 1

            # Concurrent pair requests for the same peer MUST serialize and pair only once.
            rec1, rec2 = await asyncio.gather(
                client.peer_links_pair_client("env-peer-a", host_alias="peer-a"),
                client.peer_links_pair_client("env-peer-a", host_alias="peer-a"),
            )
            assert rec1 == rec2
            assert server.pair_client_calls == 1
            assert exchange_calls == 1

            token_file = store.token_path("peer-a")
            assert stat.S_IMODE(token_file.stat().st_mode) == 0o600
            raw_disk = token_file.read_text(encoding="utf-8")
            assert "SUPER-SECRET-BOOTSTRAP-CRED" not in raw_disk
            assert "PEER-ACCESS-TOKEN-1" in raw_disk

            # If peer URL changes for the same environmentId, URL pin mismatches and forces re-pair.
            server.peer_links_payload = {
                "links": [
                    {
                        "environmentId": "env-peer-a",
                        "label": "peer-a",
                        "urls": ["https://peer-a-moved.example.test:8443"],
                        "status": "reachable",
                    }
                ]
            }
            rec3 = await client.peer_links_pair_client("env-peer-a", host_alias="peer-a")
            assert rec3.base_url == "https://peer-a-moved.example.test:8443"
            assert rec3.access_token == "PEER-ACCESS-TOKEN-2"
            assert server.pair_client_calls == 2

            # Insecure peer URL must be rejected BEFORE calling peerLinks.pairClient.
            server.peer_links_payload = {
                "links": [
                    {
                        "environmentId": "env-peer-bad",
                        "label": "peer-bad",
                        "urls": ["http://192.0.2.99:3773"],
                        "status": "reachable",
                    }
                ]
            }
            with pytest.raises(T3TransportSecurityError):
                await client.peer_links_pair_client("env-peer-bad", host_alias="peer-bad")
            assert server.pair_client_calls == 2

    all_logs = "\n".join(rec.getMessage() for rec in caplog.records)
    assert "SUPER-SECRET-BOOTSTRAP-CRED" not in all_logs
    assert "PEER-ACCESS-TOKEN-1" not in all_logs
    assert "PEER-ACCESS-TOKEN-2" not in all_logs
    warning_logs = [rec.getMessage() for rec in caplog.records if rec.levelno == logging.WARNING]
    assert any("pin mismatch" in msg.lower() for msg in warning_logs)


@pytest.mark.asyncio
async def test_ensure_project_conflict_id_containing_401_not_misclassified_as_auth_error() -> None:
    server = _MockT3WsServer()
    server.project_conflict_mode = "regex_401"
    async with _run_mock_ws_server(server) as base_url, _ticket_http_client() as http_client:
        async with T3RpcClient(base_url, "tok", http_client=http_client) as client:
            pid = await client.ensure_project("/tmp/demo-repo")
            assert pid == "proj-hermes-a401b2c3"


@pytest.mark.asyncio
async def test_subscribe_stream_reconnect_ceiling_stops_repeated_connect_then_drop() -> None:
    server = _MockT3WsServer()
    server.always_drop_stream_after_chunk = True
    async with _run_mock_ws_server(server) as base_url, _ticket_http_client() as http_client:
        async with T3RpcClient(
            base_url,
            "tok",
            http_client=http_client,
            reconnect_max_attempts=3,
            reconnect_window_s=10.0,
            reconnect_base_delay_s=0.01,
        ) as client:
            with pytest.raises(T3ConnectionError, match="reconnect ceiling exceeded"):
                _ = [it async for it in client.subscribe_thread("thr-flapping")]
    # Initial connection + 3 reconnects = 4 total connections, then ceiling tripped.
    assert len(server.connections) == 4


@pytest.mark.asyncio
async def test_connect_refused_after_explicit_close() -> None:
    server = _MockT3WsServer()
    async with _run_mock_ws_server(server) as base_url, _ticket_http_client() as http_client:
        client = T3RpcClient(base_url, "tok", http_client=http_client)
        await client.connect()
        await client.close()
        with pytest.raises(T3ConnectionError, match="closed"):
            await client.connect()


# --------------------------------------------------------------------------- #
# HTTP project listing and multi-directory ensure_project                     #
# --------------------------------------------------------------------------- #


class _RecordingHttp:
    """Minimal client stand-in that records GET calls and never touches the network."""

    def __init__(self, response: httpx.Response | None = None, *, error: Exception | None = None) -> None:
        self.response = response if response is not None else httpx.Response(200, json={"projects": []})
        self.error = error
        self.calls: list[dict[str, Any]] = []
        self.closed = 0

    async def get(self, url: str, headers: dict[str, str] | None = None, timeout: float | None = None) -> httpx.Response:
        self.calls.append({"url": url, "headers": dict(headers or {}), "timeout": timeout})
        if self.error is not None:
            raise self.error
        return self.response

    async def aclose(self) -> None:
        self.closed += 1


class _DirectoryClient(T3RpcClient):
    """T3 client whose project list and mutate calls stay in memory."""

    def __init__(self, projects: list[dict[str, Any]] | None = None) -> None:
        super().__init__("http://127.0.0.1:3773", "tok", use_ws_ticket=False)
        self.projects = list(projects or [])
        self._lists: list[Any] = []
        self.list_error: Exception | None = None
        self.list_calls = 0
        self.mutations: list[dict[str, Any]] = []
        self.create_errors: list[Exception] = []
        self.fail_batch = False
        self.reject_paths: set[str] = set()
        self.fail_update_auth = False
        self.auth_on_paths: set[str] = set()

    async def projects_list(self, *, timeout: float | None = None) -> list[dict[str, Any]]:
        del timeout
        self.list_calls += 1
        if self._lists:
            item = self._lists.pop(0)
            if isinstance(item, BaseException):
                raise item
            return [dict(proj) for proj in item]
        if self.list_error is not None:
            raise self.list_error
        return [dict(proj) for proj in self.projects]

    async def request(
        self,
        method: str,
        payload: dict[str, Any] | None = None,
        *,
        timeout: float | None = None,
        allow_reconnect: bool = True,
    ) -> Any:
        del timeout, allow_reconnect
        body = dict(payload or {})
        body["_method"] = method
        self.mutations.append(body)
        kind = body.get("type")
        if kind == "project.create":
            if self.create_errors:
                raise self.create_errors.pop(0)
            return {"projectId": body["projectId"]}
        if kind == "project.update":
            folders = [folder for folder in (body.get("trackFolders") or []) if isinstance(folder, dict)]
            if self.fail_update_auth:
                raise T3AuthError("unauthorized. Re-authenticate with `hermes t3 pair`.")
            if len(folders) == 1 and folders[0].get("path") in self.auth_on_paths:
                raise T3AuthError("unauthorized. Re-authenticate with `hermes t3 pair`.")
            if self.fail_batch and len(folders) > 1:
                raise T3RpcCallError(
                    "projects.mutate",
                    "batch invalid",
                    error_tag="ProjectInvalidError",
                )
            for folder in folders:
                if folder.get("path") in self.reject_paths:
                    raise T3RpcCallError(
                        "projects.mutate",
                        "folder invalid",
                        error_tag="ProjectInvalidError",
                    )
            return {"ok": True}
        raise AssertionError(method)


def _project(
    project_id: str,
    workspace_root: str,
    *,
    tracked: list[dict[str, Any]] | None = None,
    archived_at: str | None = None,
    deleted_at: str | None = None,
) -> dict[str, Any]:
    return {
        "id": project_id,
        "workspaceRoot": workspace_root,
        "trackedFolders": list(tracked or []),
        "archivedAt": archived_at,
        "deletedAt": deleted_at,
    }


def _creates(client: _DirectoryClient) -> list[dict[str, Any]]:
    return [body for body in client.mutations if body.get("type") == "project.create"]


def _updates(client: _DirectoryClient) -> list[dict[str, Any]]:
    return [body for body in client.mutations if body.get("type") == "project.update"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body",
    [
        {"projects": [{"id": "p1", "workspaceRoot": "/work/alpha"}, "skip-me"]},
        [{"id": "p1", "workspaceRoot": "/work/alpha"}, "skip-me", 3],
    ],
)
async def test_projects_list_http_normalizes_snapshot_and_bare_list(body: Any) -> None:
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["method"] = request.method
        seen["path"] = request.url.path
        seen["authorization"] = request.headers.get("authorization")
        seen["accept"] = request.headers.get("accept")
        return httpx.Response(200, json=body)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
        client = T3RpcClient("http://127.0.0.1:3773", "tok", http_client=http_client, use_ws_ticket=False)
        listed = await client.projects_list(timeout=4.0)

    assert listed == [{"id": "p1", "workspaceRoot": "/work/alpha"}]
    assert seen["method"] == "GET"
    assert seen["path"] == "/api/projects"
    assert seen["authorization"] == "Bearer tok"
    assert seen["accept"] == "application/json"


@pytest.mark.asyncio
async def test_projects_list_keeps_injected_client_open_for_reuse() -> None:
    class _Spy:
        def __init__(self) -> None:
            self.closed = 0
            self.calls = 0

        async def get(
            self,
            url: str,
            headers: dict[str, str] | None = None,
            timeout: float | None = None,
        ) -> httpx.Response:
            del url, headers, timeout
            self.calls += 1
            return httpx.Response(200, json={"projects": [{"id": "p1"}]})

        async def aclose(self) -> None:
            self.closed += 1

    http_client = _Spy()
    client = T3RpcClient(
        "https://peer.example.test",
        "tok",
        http_client=http_client,  # type: ignore[arg-type]
        use_ws_ticket=False,
    )
    first = await client.projects_list()
    second = await client.projects_list()
    assert first == second == [{"id": "p1"}]
    assert http_client.calls == 2
    assert http_client.closed == 0


@pytest.mark.asyncio
async def test_projects_list_owned_client_uses_tls_verify(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, Any] = {}

    class _FakeClient:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            del args
            captured["kwargs"] = kwargs

        async def get(self, url: str, headers: dict[str, str] | None = None, timeout: float | None = None) -> httpx.Response:
            captured["url"] = url
            captured["headers"] = dict(headers or {})
            return httpx.Response(200, json=[])

        async def aclose(self) -> None:
            captured["closed"] = True

    monkeypatch.setattr(rpc_client.httpx, "AsyncClient", _FakeClient)
    client = T3RpcClient("https://peer.example.test", "tok", use_ws_ticket=False)
    assert await client.projects_list() == []
    assert captured["kwargs"]["verify"] is True
    assert captured["url"] == "https://peer.example.test/api/projects"
    assert captured["headers"]["Authorization"] == "Bearer tok"
    assert captured["closed"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [401, 403])
async def test_projects_list_auth_status_mentions_pair(status: int) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, json={"error": "denied"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
        client = T3RpcClient("http://127.0.0.1:3773", "tok", http_client=http_client, use_ws_ticket=False)
        with pytest.raises(T3AuthError, match="hermes t3 pair"):
            await client.projects_list()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(404, json={"error": "missing"}),
        httpx.Response(500, content=b"nope"),
        httpx.Response(200, content=b"not-json"),
    ],
)
async def test_projects_list_http_failures_raise_rpc_error(response: httpx.Response) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return response

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
        client = T3RpcClient("http://127.0.0.1:3773", "tok", http_client=http_client, use_ws_ticket=False)
        with pytest.raises(T3RpcError) as exc_info:
            await client.projects_list()
    assert not isinstance(exc_info.value, T3AuthError)


@pytest.mark.asyncio
async def test_projects_list_connect_error_and_missing_token_and_insecure_transport() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
        client = T3RpcClient("http://127.0.0.1:3773", "tok", http_client=http_client, use_ws_ticket=False)
        with pytest.raises(T3ConnectionError):
            await client.projects_list()

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
        client = T3RpcClient("http://127.0.0.1:3773", "  ", http_client=http_client, use_ws_ticket=False)
        with pytest.raises(T3AuthError, match="hermes t3 pair"):
            await client.projects_list()

    recorder = _RecordingHttp()
    insecure = T3RpcClient(
        "http://worker.tailnet.ts.net:3773",
        "secret-token",
        http_client=recorder,  # type: ignore[arg-type]
        use_ws_ticket=False,
    )
    with pytest.raises(T3TransportSecurityError):
        await insecure.projects_list()
    assert recorder.calls == []
    assert "secret-token" not in repr(recorder.calls)


@pytest.mark.asyncio
async def test_projects_list_empty_or_unexpected_payload_is_empty_list() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"items": [{"id": "ignored"}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
        client = T3RpcClient("http://127.0.0.1:3773", "tok", http_client=http_client, use_ws_ticket=False)
        assert await client.projects_list() == []


@pytest.mark.asyncio
async def test_update_project_sends_project_update_payload() -> None:
    client = _DirectoryClient()
    await client.update_project(
        " proj-1 ",
        title="Alpha",
        workspace_root="/work/alpha",
        tracked_folders=[{"path": "/work/a", "name": "a"}],
        track_folders=[{"path": "/work/b", "name": "b"}],
        untrack_folders=[{"path": "/work/c", "name": "c"}],
    )
    body = client.mutations[0]
    assert body["_method"] == "projects.mutate"
    assert body["type"] == "project.update"
    assert body["projectId"] == "proj-1"
    uuid.UUID(body["commandId"])
    assert body["title"] == "Alpha"
    assert body["workspaceRoot"] == "/work/alpha"
    assert body["trackedFolders"] == [{"path": "/work/a", "name": "a"}]
    assert body["trackFolders"] == [{"path": "/work/b", "name": "b"}]
    assert body["untrackFolders"] == [{"path": "/work/c", "name": "c"}]

    bare = _DirectoryClient()
    await bare.update_project("proj-2")
    assert set(bare.mutations[0]) == {"_method", "type", "commandId", "projectId"}


@pytest.mark.asyncio
async def test_ensure_project_prefers_exact_root_then_match_paths_then_explicit_folders() -> None:
    exact = _DirectoryClient(
        [
            _project("arch-root", "/work/alpha", archived_at="2020-01-01T00:00:00Z"),
            _project(
                "active-tracked",
                "/work/other",
                tracked=[{"path": "/work/alpha", "name": "alpha"}],
            ),
        ]
    )
    assert await exact.ensure_project("/work/alpha") == "arch-root"
    assert exact.mutations == []

    ordered = _DirectoryClient(
        [
            _project("second", "/work/second"),
            _project("first", "/work/first"),
        ]
    )
    assert await ordered.ensure_project(
        "/work/cwd",
        match_paths=["/work/missing", "/work/first", "/work/second"],
    ) == "first"

    by_folder = _DirectoryClient(
        [
            _project(
                "umbrella",
                "/work/unrelated",
                tracked=[{"path": "/work/beta", "name": "beta", "discovered": False}],
            )
        ]
    )
    assert await by_folder.ensure_project("/work/cwd", match_paths=["/work/beta"]) == "umbrella"

    discovered = _DirectoryClient(
        [
            _project(
                "umbrella",
                "/work",
                tracked=[{"path": "/work/alpha", "name": "alpha", "discovered": True}],
            )
        ]
    )
    created = await discovered.ensure_project("/work/alpha", title="Alpha")
    assert created != "umbrella"
    assert _creates(discovered)[0]["workspaceRoot"] == "/work/alpha"
    assert _creates(discovered)[0]["title"] == "Alpha"
    assert "trackedFolders" not in _creates(discovered)[0]


@pytest.mark.asyncio
async def test_ensure_project_ignores_deleted_and_reuses_only_archived_match() -> None:
    deleted = _DirectoryClient(
        [
            _project("dead", "/work/alpha", deleted_at="2020-01-01T00:00:00Z"),
            _project("other", "/work/other"),
        ]
    )
    created = await deleted.ensure_project("/work/alpha", project_id="proj-given")
    assert created == "proj-given"
    assert _creates(deleted)[0]["projectId"] == "proj-given"

    archived = _DirectoryClient([_project("arch", "/work/alpha", archived_at="2020-01-01T00:00:00Z")])
    assert await archived.ensure_project("/work/alpha") == "arch"
    assert archived.mutations == []

    active = _DirectoryClient(
        [
            _project("arch", "/work/alpha", archived_at="2020-01-01T00:00:00Z"),
            _project("live", "/work/alpha"),
        ]
    )
    assert await active.ensure_project("/work/alpha") == "live"


@pytest.mark.asyncio
async def test_ensure_project_additive_track_folders_skips_present_and_ancestors() -> None:
    client = _DirectoryClient(
        [
            _project(
                "proj-live",
                "/work/alpha",
                tracked=[
                    {"path": "/work/beta", "name": "beta"},
                    {"path": "/work/seen", "name": "seen", "discovered": True},
                ],
            )
        ]
    )
    project_id = await client.ensure_project(
        "/work/alpha",
        title="Alpha",
        tracked_folders=[
            {"path": "/work", "name": "parent"},
            {"path": "/work/alpha", "name": "root"},
            {"path": "/work/beta/", "name": "beta"},
            {"path": "/work/seen", "name": "seen"},
            {"path": "/work/gamma", "name": " gamma "},
            {"path": "relative/nope", "name": "rel"},
        ],
    )
    assert project_id == "proj-live"
    updates = _updates(client)
    assert len(updates) == 1
    assert updates[0]["projectId"] == "proj-live"
    assert updates[0]["trackFolders"] == [{"path": "/work/gamma", "name": "gamma"}]
    assert "trackedFolders" not in updates[0]


@pytest.mark.asyncio
async def test_ensure_project_tracks_alternate_root_and_caps_folders() -> None:
    client = _DirectoryClient([_project("proj-leaf", "/work/leaf")])
    extras = [{"path": f"/work/f{index:03d}", "name": f"f{index:03d}"} for index in range(130)]
    project_id = await client.ensure_project(
        "/work/primary",
        match_paths=["/work/leaf"],
        tracked_folders=[{"path": "/work", "name": "parent"}, *extras],
    )
    assert project_id == "proj-leaf"
    folders = _updates(client)[0]["trackFolders"]
    assert len(folders) == 128
    assert folders[0] == {"path": "/work/primary", "name": "primary"}
    assert folders[1]["path"] == "/work/f000"
    assert all(folder["path"] != "/work" for folder in folders)
    assert "/work/f128" not in {folder["path"] for folder in folders}


@pytest.mark.asyncio
async def test_ensure_project_per_folder_fallback_on_update_and_auth_abort() -> None:
    client = _DirectoryClient([_project("proj-live", "/work/alpha")])
    client.fail_batch = True
    client.reject_paths = {"/work/bad"}
    project_id = await client.ensure_project(
        "/work/alpha",
        tracked_folders=[
            {"path": "/work/good", "name": "good"},
            {"path": "/work/bad", "name": "bad"},
        ],
    )
    assert project_id == "proj-live"
    batches = [body["trackFolders"] for body in _updates(client)]
    assert batches[0] == [
        {"path": "/work/good", "name": "good"},
        {"path": "/work/bad", "name": "bad"},
    ]
    assert batches[1:] == [
        [{"path": "/work/good", "name": "good"}],
        [{"path": "/work/bad", "name": "bad"}],
    ]

    authed = _DirectoryClient([_project("proj-live", "/work/alpha")])
    authed.fail_update_auth = True
    with pytest.raises(T3AuthError, match="hermes t3 pair"):
        await authed.ensure_project(
            "/work/alpha",
            tracked_folders=[
                {"path": "/work/good", "name": "good"},
                {"path": "/work/other", "name": "other"},
            ],
        )
    assert len(_updates(authed)) == 1

    partial = _DirectoryClient([_project("proj-live", "/work/alpha")])
    partial.fail_batch = True
    partial.auth_on_paths = {"/work/bad"}
    with pytest.raises(T3AuthError, match="hermes t3 pair"):
        await partial.ensure_project(
            "/work/alpha",
            tracked_folders=[
                {"path": "/work/good", "name": "good"},
                {"path": "/work/bad", "name": "bad"},
                {"path": "/work/later", "name": "later"},
            ],
        )
    attempted = [body["trackFolders"] for body in _updates(partial)]
    assert attempted == [
        [
            {"path": "/work/good", "name": "good"},
            {"path": "/work/bad", "name": "bad"},
            {"path": "/work/later", "name": "later"},
        ],
        [{"path": "/work/good", "name": "good"}],
        [{"path": "/work/bad", "name": "bad"}],
    ]


@pytest.mark.asyncio
async def test_ensure_project_create_retries_without_folders_then_adds_one_by_one() -> None:
    client = _DirectoryClient()
    client._lists = [[]]
    client.create_errors = [
        T3RpcCallError("projects.mutate", "invalid folders", error_tag="ProjectInvalidError")
    ]
    client.fail_batch = True
    client.reject_paths = {"/work/bad"}
    project_id = await client.ensure_project(
        "/work/alpha",
        title="Alpha",
        tracked_folders=[
            {"path": "/work", "name": "parent"},
            {"path": "/work/alpha", "name": "root"},
            {"path": "/work/good", "name": "good"},
            {"path": "/work/bad", "name": "bad"},
            {"path": "relative/nope", "name": "rel"},
        ],
    )
    assert project_id.startswith("proj-hermes-")
    creates = _creates(client)
    assert creates[0]["trackedFolders"] == [
        {"path": "/work/good", "name": "good"},
        {"path": "/work/bad", "name": "bad"},
    ]
    assert "trackedFolders" not in creates[1]
    assert creates[1]["projectId"] == creates[0]["projectId"]
    assert [body["trackFolders"] for body in _updates(client)] == [
        [
            {"path": "/work/good", "name": "good"},
            {"path": "/work/bad", "name": "bad"},
        ],
        [{"path": "/work/good", "name": "good"}],
        [{"path": "/work/bad", "name": "bad"}],
    ]


@pytest.mark.asyncio
async def test_ensure_project_conflict_metadata_syncs_and_list_failure_reraises() -> None:
    client = _DirectoryClient()
    client._lists = [
        [],
        [
            _project(
                "proj-existing",
                "/work/alpha",
                tracked=[{"path": "/work/beta", "name": "beta"}],
            )
        ],
    ]
    client.create_errors = [
        T3RpcCallError(
            "projects.mutate",
            "Workspace already mapped",
            error_tag="ProjectConflictError",
            error_data={"existingProjectId": "proj-existing"},
        )
    ]
    project_id = await client.ensure_project(
        "/work/alpha",
        tracked_folders=[
            {"path": "/work/beta", "name": "beta"},
            {"path": "/work/gamma", "name": "gamma"},
        ],
    )
    assert project_id == "proj-existing"
    assert len(_creates(client)) == 1
    assert _updates(client)[0]["trackFolders"] == [{"path": "/work/gamma", "name": "gamma"}]

    unresolved = _DirectoryClient()
    unresolved._lists = [[], T3ConnectionError("list down")]
    unresolved.create_errors = [
        T3RpcCallError(
            "projects.mutate",
            "Duplicate workspace root",
            error_tag="ProjectConflictError",
        )
    ]
    with pytest.raises(T3RpcCallError, match="Duplicate workspace root") as exc_info:
        await unresolved.ensure_project(
            "/work/alpha",
            tracked_folders=[{"path": "/work/gamma", "name": "gamma"}],
        )
    assert exc_info.value.error_tag == "ProjectConflictError"
    assert _updates(unresolved) == []


@pytest.mark.asyncio
async def test_ensure_project_conflict_without_id_uses_second_list() -> None:
    client = _DirectoryClient()
    client._lists = [
        [],
        [_project("proj-from-list", "/work/alpha")],
    ]
    client.create_errors = [
        T3RpcCallError(
            "projects.mutate",
            "Duplicate workspace root",
            error_tag="ProjectConflictError",
        )
    ]
    project_id = await client.ensure_project(
        "/work/alpha/",
        tracked_folders=[{"path": "/work/gamma", "name": "gamma"}],
    )
    assert project_id == "proj-from-list"
    assert _updates(client)[0]["trackFolders"] == [{"path": "/work/gamma", "name": "gamma"}]


@pytest.mark.asyncio
async def test_ensure_project_conflict_on_folderless_retry_still_syncs() -> None:
    client = _DirectoryClient()
    client._lists = [
        [],
        [_project("proj-x", "/work/alpha")],
    ]
    client.create_errors = [
        T3RpcCallError("projects.mutate", "invalid folders", error_tag="ProjectInvalidError"),
        T3RpcCallError(
            "projects.mutate",
            "Workspace already belongs to project proj-x.",
            error_tag="ProjectConflictError",
            error_data={"existingProjectId": "proj-x"},
        ),
    ]
    project_id = await client.ensure_project(
        "/work/alpha",
        tracked_folders=[{"path": "/work/gamma", "name": "gamma"}],
    )
    assert project_id == "proj-x"
    assert [body.get("trackedFolders") for body in _creates(client)] == [
        [{"path": "/work/gamma", "name": "gamma"}],
        None,
    ]
    assert _updates(client)[0]["projectId"] == "proj-x"
    assert _updates(client)[0]["trackFolders"] == [{"path": "/work/gamma", "name": "gamma"}]


@pytest.mark.asyncio
async def test_ensure_project_list_auth_and_transport_do_not_create() -> None:
    authed = _DirectoryClient()
    authed.list_error = T3AuthError("unauthorized. Re-authenticate with `hermes t3 pair`.")
    with pytest.raises(T3AuthError):
        await authed.ensure_project("/work/alpha")
    assert authed.mutations == []

    blocked = _DirectoryClient()
    blocked.list_error = T3TransportSecurityError("insecure")
    with pytest.raises(T3TransportSecurityError):
        await blocked.ensure_project("/work/alpha")
    assert blocked.mutations == []

    flaky = _DirectoryClient()
    flaky.list_error = T3RpcError("T3 project list failed with HTTP 404")
    created = await flaky.ensure_project("/work/alpha", project_id="proj-after-list")
    assert created == "proj-after-list"
    assert _creates(flaky)[0]["type"] == "project.create"

    down = _DirectoryClient()
    down.list_error = T3ConnectionError("socket down")
    assert (await down.ensure_project("/work/alpha")).startswith("proj-hermes-")
    assert len(_creates(down)) == 1


@pytest.mark.asyncio
async def test_http_project_list_reuses_project_and_patches_folders_without_ws_list() -> None:
    server = _MockT3WsServer()

    def projects_handler(request: httpx.Request, index: int) -> httpx.Response:
        del index
        assert request.method == "GET"
        assert request.url.path == "/api/projects"
        assert request.headers.get("authorization") == "Bearer tok"
        assert request.headers.get("accept") == "application/json"
        return httpx.Response(
            200,
            json={
                "projects": [
                    {
                        "id": "proj-http-existing",
                        "workspaceRoot": "/tmp/demo-repo",
                        "trackedFolders": [{"path": "/tmp/demo-kept", "name": "kept"}],
                        "archivedAt": None,
                        "deletedAt": None,
                    }
                ]
            },
        )

    async with _run_mock_ws_server(server) as base_url, _ticket_http_client(
        projects_handler=projects_handler
    ) as http_client:
        async with T3RpcClient(base_url, "tok", http_client=http_client) as client:
            project_id = await client.ensure_project(
                "/tmp/demo-repo",
                title="Demo",
                tracked_folders=[
                    {"path": "/tmp/demo-kept", "name": "kept"},
                    {"path": "/tmp/demo-extra", "name": "extra"},
                ],
            )
    assert project_id == "proj-http-existing"
    mutations = [
        frame["payload"]
        for frame in server.received_frames
        if frame.get("_tag") == "Request" and frame.get("tag") == "projects.mutate"
    ]
    assert len(mutations) == 1
    assert mutations[0]["type"] == "project.update"
    assert mutations[0]["projectId"] == "proj-http-existing"
    assert mutations[0]["trackFolders"] == [{"path": "/tmp/demo-extra", "name": "extra"}]
    assert not any(frame.get("tag") == "projects.list" for frame in server.received_frames)


@pytest.mark.asyncio
async def test_http_project_list_error_falls_through_to_create() -> None:
    server = _MockT3WsServer()

    def projects_handler(request: httpx.Request, index: int) -> httpx.Response:
        del request, index
        return httpx.Response(503, json={"error": "unavailable"})

    async with _run_mock_ws_server(server) as base_url, _ticket_http_client(
        projects_handler=projects_handler
    ) as http_client:
        async with T3RpcClient(base_url, "tok", http_client=http_client) as client:
            project_id = await client.ensure_project("/tmp/demo-repo")
    assert project_id.startswith("proj-hermes-")
    creates = [
        frame["payload"]
        for frame in server.received_frames
        if frame.get("tag") == "projects.mutate" and frame["payload"].get("type") == "project.create"
    ]
    assert len(creates) == 1
    assert creates[0]["workspaceRoot"] == "/tmp/demo-repo"
    assert not any(frame.get("tag") == "projects.list" for frame in server.received_frames)


@pytest.mark.asyncio
async def test_ensure_project_reraises_http_list_auth_and_insecure_url() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"error": "denied"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
        client = T3RpcClient("http://127.0.0.1:3773", "tok", http_client=http_client, use_ws_ticket=False)
        with pytest.raises(T3AuthError, match="hermes t3 pair"):
            await client.ensure_project("/work/alpha")

    recorder = _RecordingHttp()
    insecure = T3RpcClient(
        "http://worker.tailnet.ts.net:3773",
        "secret-token",
        http_client=recorder,  # type: ignore[arg-type]
        use_ws_ticket=False,
    )
    with pytest.raises(T3TransportSecurityError):
        await insecure.ensure_project("/work/alpha")
    assert recorder.calls == []


@pytest.mark.asyncio
async def test_ensure_project_respects_existing_128_folder_capacity() -> None:
    full_existing = [{"path": f"/work/old-{i:03d}", "name": f"old-{i:03d}"} for i in range(128)]
    full_client = _DirectoryClient([_project("proj-full", "/work/root", tracked=full_existing)])
    pid = await full_client.ensure_project(
        "/work/root",
        tracked_folders=[{"path": "/work/new-a", "name": "new-a"}],
    )
    assert pid == "proj-full"
    assert _updates(full_client) == []

    partial_existing = [{"path": f"/work/old-{i:03d}", "name": f"old-{i:03d}"} for i in range(126)]
    partial_client = _DirectoryClient([_project("proj-part", "/work/root", tracked=partial_existing)])
    pid2 = await partial_client.ensure_project(
        "/work/root",
        tracked_folders=[
            {"path": "/work/new-1", "name": "new-1"},
            {"path": "/work/new-2", "name": "new-2"},
            {"path": "/work/new-3", "name": "new-3"},
        ],
    )
    assert pid2 == "proj-part"
    assert len(_updates(partial_client)) == 1
    assert _updates(partial_client)[0]["trackFolders"] == [
        {"path": "/work/new-1", "name": "new-1"},
        {"path": "/work/new-2", "name": "new-2"},
    ]

    conflict_client = _DirectoryClient([])
    conflict_client._lists = [
        T3RpcError("transient"),
        [_project("proj-full", "/work/root", tracked=full_existing)],
    ]
    conflict_client.create_errors = [
        T3RpcCallError(
            "projects.mutate",
            "already belongs to project proj-full",
            error_tag="ProjectConflictError",
            error_data={"existingProjectId": "proj-full"},
        )
    ]
    resolved = await conflict_client.ensure_project(
        "/work/root",
        tracked_folders=[{"path": "/work/new-a", "name": "new-a"}],
    )
    assert resolved == "proj-full"
    assert _updates(conflict_client) == []

    # Conflict metadata + unavailable follow-up snapshot lookup keeps existing ID
    # but defers folder sync because existing occupancy is unknown.
    blind_conflict = _DirectoryClient([])
    blind_conflict._lists = [
        [],
        T3ConnectionError("list unavailable"),
    ]
    blind_conflict.create_errors = [
        T3RpcCallError(
            "projects.mutate",
            "already belongs to project proj-full",
            error_tag="ProjectConflictError",
            error_data={"existingProjectId": "proj-full"},
        )
    ]
    resolved_blind = await blind_conflict.ensure_project(
        "/work/root",
        tracked_folders=[{"path": "/work/new-a", "name": "new-a"}],
    )
    assert resolved_blind == "proj-full"
    assert _updates(blind_conflict) == []


@pytest.mark.asyncio
async def test_ensure_project_matches_symlink_equivalent_local_paths_only(tmp_path: Path) -> None:
    real_root = tmp_path / "real-root"
    real_root.mkdir()
    link_root = tmp_path / "link-root"
    link_root.symlink_to(real_root, target_is_directory=True)

    real_side = tmp_path / "real-side"
    real_side.mkdir()
    link_side = tmp_path / "link-side"
    link_side.symlink_to(real_side, target_is_directory=True)

    # Local loopback client matches symlinked workspaceRoot and explicit trackedFolder.
    by_root = _DirectoryClient([_project("proj-link-root", str(link_root))])
    assert await by_root.ensure_project(str(real_root)) == "proj-link-root"
    assert _creates(by_root) == []

    by_tracked = _DirectoryClient(
        [_project("proj-link-side", str(tmp_path / "other"), tracked=[{"path": str(link_side), "name": "side"}])]
    )
    assert await by_tracked.ensure_project(str(real_side)) == "proj-link-side"
    assert _creates(by_tracked) == []

    # Remote client (or resolve_symlinks=False) does NOT consult local filesystem symlinks.
    remote_client = _DirectoryClient([_project("proj-link-root", str(link_root))])
    remote_client.base_url = "https://peer.example.test"
    created = await remote_client.ensure_project(str(real_root), project_id="proj-remote-new")
    assert created == "proj-remote-new"
    assert len(_creates(remote_client)) == 1

    loopback_remote = _DirectoryClient([_project("proj-link-root", str(link_root))])
    created_explicit = await loopback_remote.ensure_project(
        str(real_root), project_id="proj-tunneled-new", resolve_symlinks=False
    )
    assert created_explicit == "proj-tunneled-new"
    assert len(_creates(loopback_remote)) == 1
