"""Bridge client lifetime: bounded frame history and per-call waiter release.

``StdioBridgeClient`` lives inside the long-running ``hermes-tools`` MCP child,
so anything it accumulates per call or per frame grows for the whole session.
These tests pin the two bounded structures without needing a live parent.
"""

from __future__ import annotations

import json
import socket
import sys
import threading

import pytest

_LINUX_ONLY = pytest.mark.skipif(
    not sys.platform.startswith("linux"),
    reason="Delegated MCP Unix-socket bridge is Linux-only",
)


class _FakeSock:
    def __init__(self, sendall):
        self.sendall = sendall

    def close(self):
        return None


def _capture_send(client, sock, sent, on_payload=None):
    """Hook the post-merge send path. ``socket.sendall`` is read-only, so install a fake sock."""
    del sock

    def sendall(data):
        payload = json.loads(bytes(data).decode().strip())
        sent.append(payload)
        if on_payload is not None:
            on_payload(payload)

    client._sock = _FakeSock(sendall)


@_LINUX_ONLY
def test_stdio_client_frame_history_is_bounded():
    """The frame log keeps only recent diagnostics, not the whole session."""
    import agent.transports.delegated_mcp_uds as uds

    client = uds.StdioBridgeClient()
    limit = uds.CLIENT_FRAME_HISTORY_MAX
    for index in range(limit * 3):
        client._on_frame({"type": "note", "n": index})
    assert isinstance(client.frames, list)
    assert len(client.frames) == limit
    assert client.frames[0] == {"type": "note", "n": limit * 2}
    assert client.frames[-1] == {"type": "note", "n": limit * 3 - 1}


@_LINUX_ONLY
def test_stdio_client_retires_waiter_after_call():
    """A completed call must not leave its waiter behind for the session's life."""
    import agent.transports.delegated_mcp_uds as uds

    client = uds.StdioBridgeClient()
    sent = []

    def _deliver(payload):
        client._on_frame(
            {"type": "tool_result", "id": payload["id"], "ok": True, "text": "ok-1"}
        )

    sock, peer = socket.socketpair()
    _capture_send(client, sock, sent, _deliver)
    try:
        assert client.tool_call("todo_list", {"merge": False}, timeout=1) == "ok-1"
        assert sent and sent[0]["type"] == "tool_call"
        assert client._waiters == {}
    finally:
        client.close()
        peer.close()


@_LINUX_ONLY
def test_stdio_client_retires_waiter_after_timeout():
    """A timed-out call releases its waiter, and a late answer resurrects nothing."""
    import agent.transports.delegated_mcp_uds as uds

    client = uds.StdioBridgeClient()
    sent = []

    sock, peer = socket.socketpair()
    _capture_send(client, sock, sent)
    try:
        result = json.loads(client.tool_call("todo_list", {"merge": False}, timeout=0.05))
        assert result["error"] == "tool_timeout"
        assert client._waiters == {}
        # A frame arriving after we gave up must be recorded, not resurrect state.
        client._on_frame(
            {"type": "tool_result", "id": sent[0]["id"], "ok": True, "text": "late"}
        )
        assert client._waiters == {}
        assert client.frames[-1]["text"] == "late"
    finally:
        client.close()
        peer.close()


@_LINUX_ONLY
def test_stdio_client_close_wakes_inflight_call():
    """Closing the client wakes an in-flight call with unavailable and clears state."""
    import agent.transports.delegated_mcp_uds as uds

    client = uds.StdioBridgeClient()
    wrote = threading.Event()
    box: dict[str, str] = {}

    sock, peer = socket.socketpair()
    _capture_send(client, sock, [], lambda _payload: wrote.set())

    def _run() -> None:
        box["result"] = client.tool_call("todo_list", {"merge": False}, timeout=5)

    worker = threading.Thread(target=_run, daemon=True)
    try:
        worker.start()
        assert wrote.wait(timeout=2)
        client.close()
        worker.join(timeout=2)
        assert not worker.is_alive()
        assert json.loads(box["result"]) == {
            "error": "session_tool_unavailable",
            "tool": "todo_list",
        }
        assert client._waiters == {}
        after = json.loads(client.tool_call("todo_list", {"merge": False}, timeout=1))
        assert after == {"error": "session_tool_unavailable", "tool": "todo_list"}
        assert client._waiters == {}
    finally:
        client.close()
        worker.join(timeout=2)
        peer.close()


@_LINUX_ONLY
def test_stdio_client_retires_waiter_on_write_oserror():
    """An OSError during send returns unavailable and leaves no leaked waiter."""
    import agent.transports.delegated_mcp_uds as uds

    client = uds.StdioBridgeClient()

    sock, peer = socket.socketpair()

    def _fail(_payload):
        raise OSError("broken pipe")

    _capture_send(client, sock, [], _fail)
    try:
        result = json.loads(
            client.tool_call("todo_list", {"merge": False}, timeout=1)
        )
        assert result == {"error": "session_tool_unavailable", "tool": "todo_list"}
        assert client._waiters == {}
    finally:
        client.close()
        peer.close()


@_LINUX_ONLY
def test_stdio_client_retires_waiter_on_write_typeerror():
    """Non-OSError write failures (e.g. unserializable args) still retire the waiter."""
    import agent.transports.delegated_mcp_uds as uds

    client = uds.StdioBridgeClient()
    sock, peer = socket.socketpair()
    client._sock = sock
    try:
        with pytest.raises(TypeError):
            client.tool_call("todo_list", {"bad": object()}, timeout=1)
        assert client._waiters == {}
    finally:
        client.close()
        peer.close()


@_LINUX_ONLY
def test_stdio_client_ignores_unhashable_frame_id():
    """A malformed frame with an unhashable id must not raise and kill the reader."""
    import agent.transports.delegated_mcp_uds as uds

    client = uds.StdioBridgeClient()
    bad_list = {"type": "tool_result", "id": ["bad"], "ok": True, "text": "nope"}
    bad_dict = {"type": "error", "id": {"nested": 1}, "code": "boom"}
    client._on_frame(bad_list)
    client._on_frame(bad_dict)
    assert client.frames[-2:] == [bad_list, bad_dict]
    assert client._waiters == {}


@_LINUX_ONLY
def test_stdio_client_duplicate_frame_does_not_overwrite_delivered_result():
    """A duplicate frame for the same call id cannot overwrite a delivered answer."""
    import agent.transports.delegated_mcp_uds as uds

    client = uds.StdioBridgeClient()

    def _write(payload):
        client._on_frame(
            {"type": "tool_result", "id": payload["id"], "ok": True, "text": "first"}
        )
        client._on_frame(
            {"type": "tool_result", "id": payload["id"], "ok": True, "text": "second"}
        )

    sock, peer = socket.socketpair()
    _capture_send(client, sock, [], _write)
    try:
        assert client.tool_call("todo_list", {"merge": False}, timeout=1) == "first"
        assert client._waiters == {}
        assert client.frames[-1]["text"] == "second"
    finally:
        client.close()
        peer.close()


@_LINUX_ONLY
def test_stdio_client_close_after_delivery_preserves_response():
    """Closing after _on_frame delivered a response must not discard that response."""
    import agent.transports.delegated_mcp_uds as uds

    client = uds.StdioBridgeClient()

    def _write(payload):
        client._on_frame(
            {
                "type": "tool_result",
                "id": payload["id"],
                "ok": True,
                "text": "delivered",
            }
        )
        client.close()

    sock, peer = socket.socketpair()
    _capture_send(client, sock, [], _write)
    try:
        assert client.tool_call("todo_list", {"merge": False}, timeout=1) == "delivered"
        assert client._waiters == {}
    finally:
        client.close()
        peer.close()


@_LINUX_ONLY
def test_hello_tool_timeouts_reach_the_client(monkeypatch):
    """The server's advertised cronjob_manage budget is stored on connect, not guessed."""
    import os
    import tempfile
    import time

    import agent.transports.delegated_mcp_uds as uds

    assert uds._tool_timeouts_from_hello({
        "tool_timeouts": {"cronjob_manage": 900, "bad": True, "zero": 0, "text": "x"},
    }) == {"cronjob_manage": 900.0}

    with tempfile.TemporaryDirectory(prefix="cl-") as home:
        path = os.path.join(home, "bridge.sock")
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        server.bind(path)
        server.listen(1)
        seen = []
        release = threading.Event()

        def _serve():
            conn, _addr = server.accept()
            try:
                conn.settimeout(2)
                buf = b""
                while b"\n" not in buf:
                    buf += conn.recv(4096)
                seen.append(json.loads(buf.split(b"\n", 1)[0].decode()))
                conn.sendall((json.dumps({
                    "type": "hello_ok",
                    "server_id": "s1",
                    "inline_secret_capture": False,
                    "tool_timeouts": {"cronjob_manage": 900.0},
                }) + "\n").encode())
                release.wait(2)
            finally:
                conn.close()

        thread = threading.Thread(target=_serve, daemon=True)
        thread.start()
        monkeypatch.setenv(uds.SOCKET_ENV, path)
        monkeypatch.setenv(uds.BOOTSTRAP_ENV, "secret")
        client = uds.StdioBridgeClient()
        try:
            assert client.connect(2.0) is True
            assert client.tool_timeouts == {"cronjob_manage": 900.0}
        finally:
            client.close()
            release.set()
            server.close()
            thread.join(2)
        assert seen and seen[0]["type"] == "hello"
