#!/usr/bin/env python3
"""Frozen disposable proof: local stdio child <-> parent Unix socket bridge.

NOT product code. Do not import this module from a production path.
Build rebuilds the implementation from the accepted LLD.

Proves HLD open question 2 on a real socket, with a real child process:
  * 0700 directory, 0600 socket inode
  * SO_PEERCRED uid match and a 256-bit bootstrap secret compared in
    constant time
  * socket path and secret exist only in the MCP server process environment
  * a sibling harness shell environment does not have them
  * lease push while the asyncio turn coroutine is blocked in the harness
  * session tool runs on the bridge thread inside the captured context
  * model-supplied session_id is ignored
  * finally revokes the lease and the stale token fails closed
  * the same long-lived child accepts a second turn's lease
  * the listener works with no gateway
"""

from __future__ import annotations

import asyncio
import base64
import contextvars
import hashlib
import hmac
import json
import os
import queue
import secrets
import shutil
import socket
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any

SESSION_VAR: contextvars.ContextVar[str] = contextvars.ContextVar("poc_session_id")
PROJECT_VAR: contextvars.ContextVar[str] = contextvars.ContextVar("poc_project")
CWD_VAR: contextvars.ContextVar[str] = contextvars.ContextVar("poc_cwd")
SENTINEL_VAR: contextvars.ContextVar[str] = contextvars.ContextVar("poc_sentinel")

SOCKET_ENV = "HERMES_DELEGATED_MCP_SOCKET"
SECRET_ENV = "HERMES_DELEGATED_MCP_BOOTSTRAP"
ROLE_ENV = "TRIAL_ROLE"


class Checks:
    def __init__(self) -> None:
        self.total = 0
        self.failed = 0

    def check(self, name: str, ok: bool, detail: str = "") -> None:
        self.total += 1
        if ok:
            print(f"PASS {name}")
            return
        self.failed += 1
        suffix = f" {detail}" if detail else ""
        print(f"FAIL {name}{suffix}")

    def finish(self) -> int:
        passed = self.total - self.failed
        print(f"RESULT pass={passed} fail={self.failed} total={self.total}")
        return 0 if self.failed == 0 else 1


def new_secret() -> str:
    return secrets.token_urlsafe(32)


def is_256_bit_token(text: str) -> bool:
    if not isinstance(text, str) or not text:
        return False
    pad = "=" * (-len(text) % 4)
    try:
        raw = base64.urlsafe_b64decode(text + pad)
    except Exception:
        return False
    return len(raw) == 32


def secrets_equal(presented: object, expected: str) -> bool:
    if not isinstance(presented, str):
        return False
    left = presented.encode("utf-8")
    right = expected.encode("utf-8")
    if len(left) != len(right):
        return False
    return hmac.compare_digest(left, right)


def peer_uid(conn: socket.socket) -> int | None:
    if not hasattr(socket, "SO_PEERCRED"):
        return None
    raw = conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
    _pid, uid, _gid = struct.unpack("3i", raw)
    return uid


def authorize(peer: int | None, presented: object, expected_uid: int, secret: str) -> bool:
    if peer is None or peer != expected_uid:
        return False
    return secrets_equal(presented, secret)


class LineReader:
    def __init__(self, conn: socket.socket):
        self.conn = conn
        self.buf = b""

    def read(self) -> dict[str, Any] | None:
        while b"\n" not in self.buf:
            chunk = self.conn.recv(65536)
            if not chunk:
                return None
            self.buf += chunk
        line, self.buf = self.buf.split(b"\n", 1)
        if not line:
            return self.read()
        return json.loads(line.decode("utf-8"))


def send_json(conn: socket.socket, payload: dict[str, Any], lock: threading.Lock) -> None:
    data = (json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8")
    with lock:
        conn.sendall(data)


def child_main() -> int:
    path = os.environ.get(SOCKET_ENV, "")
    secret = os.environ.get(SECRET_ENV, "")
    if not path or not secret:
        sys.stderr.write("CHILD_FAIL missing-server-env\n")
        return 1
    conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    conn.settimeout(5)
    conn.connect(path)
    lock = threading.Lock()
    send_json(conn, {"op": "auth", "secret": secret, "client": "mcp-server"}, lock)
    reader = LineReader(conn)
    lease = {"token": None}
    lease_lock = threading.Lock()
    results: queue.Queue[dict[str, Any]] = queue.Queue()
    auth_box: dict[str, Any] = {}
    ready = threading.Event()

    def reader_loop() -> None:
        try:
            while True:
                msg = reader.read()
                if msg is None:
                    break
                op = msg.get("op")
                if op == "auth_result":
                    auth_box["msg"] = msg
                    ready.set()
                elif op == "push_lease":
                    with lease_lock:
                        lease["token"] = msg.get("token")
                    send_json(conn, {"op": "ack", "what": "push_lease"}, lock)
                elif op == "clear_lease":
                    with lease_lock:
                        lease["token"] = None
                    send_json(conn, {"op": "ack", "what": "clear_lease"}, lock)
                elif op == "call_result":
                    results.put(msg)
                else:
                    send_json(conn, {"op": "ack", "what": "unknown"}, lock)
        except Exception:
            ready.set()

    threading.Thread(target=reader_loop, name="mcp-child-reader", daemon=True).start()
    if not ready.wait(5) or not auth_box.get("msg", {}).get("ok"):
        sys.stderr.write("CHILD_FAIL auth\n")
        return 1
    sys.stdout.write(
        json.dumps(
            {
                "ready": True,
                "pid": os.getpid(),
                "has_socket": SOCKET_ENV in os.environ,
                "has_bootstrap": SECRET_ENV in os.environ,
            }
        )
        + "\n"
    )
    sys.stdout.flush()
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        req = json.loads(line)
        method = req.get("method")
        req_id = req.get("id")
        if method == "debug/lease-state":
            with lease_lock:
                stored = lease["token"] is not None
            sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": req_id, "result": {"stored": stored}}) + "\n")
            sys.stdout.flush()
            continue
        if method == "debug/pid":
            sys.stdout.write(
                json.dumps({"jsonrpc": "2.0", "id": req_id, "result": {"pid": os.getpid()}}) + "\n"
            )
            sys.stdout.flush()
            continue
        if method != "tools/call":
            sys.stdout.write(
                json.dumps({"jsonrpc": "2.0", "id": req_id, "error": {"message": "unsupported"}}) + "\n"
            )
            sys.stdout.flush()
            continue
        params = req.get("params") or {}
        override = params.get("lease_override", None)
        with lease_lock:
            token = lease["token"] if override is None else override
        send_json(
            conn,
            {
                "op": "call",
                "id": req_id,
                "token": token,
                "name": (params.get("name") or ""),
                "arguments": params.get("arguments") or {},
            },
            lock,
        )
        try:
            reply = results.get(timeout=5)
        except queue.Empty:
            sys.stdout.write(
                json.dumps({"jsonrpc": "2.0", "id": req_id, "error": {"message": "bridge timeout"}}) + "\n"
            )
            sys.stdout.flush()
            continue
        sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": req_id, "result": reply.get("result")}) + "\n")
        sys.stdout.flush()
    return 0


def harness_main() -> int:
    report = {
        "has_socket": SOCKET_ENV in os.environ,
        "has_bootstrap": SECRET_ENV in os.environ,
    }
    sys.stdout.write(json.dumps(report) + "\n")
    return 0


class Bridge:
    def __init__(self) -> None:
        self.jobs: queue.Queue[dict[str, Any] | None] = queue.Queue()
        self.thread = threading.Thread(target=self._run, name="delegated-mcp-bridge", daemon=True)
        self.thread.start()

    def _run(self) -> None:
        while True:
            job = self.jobs.get()
            if job is None:
                return
            try:
                try:
                    SENTINEL_VAR.get()
                    ambient = True
                except LookupError:
                    ambient = False

                def run(ambient: bool = ambient, arguments: dict[str, Any] = job["arguments"]) -> dict[str, Any]:
                    return {
                        "ok": True,
                        "session_id": SESSION_VAR.get(),
                        "project": PROJECT_VAR.get(),
                        "cwd": CWD_VAR.get(),
                        "sentinel": SENTINEL_VAR.get(),
                        "ambient_on_bridge": ambient,
                        "thread": threading.current_thread().name,
                        "argument_session_id": arguments.get("session_id"),
                    }

                result = job["context"].run(run)
            except Exception as exc:
                result = {"ok": False, "error": type(exc).__name__}
            job["done"].put(result)

    def submit(self, context: contextvars.Context, arguments: dict[str, Any]) -> dict[str, Any]:
        done: queue.Queue[dict[str, Any]] = queue.Queue()
        self.jobs.put({"context": context, "arguments": arguments, "done": done})
        return done.get(timeout=5)

    def close(self) -> None:
        self.jobs.put(None)


class Parent:
    def __init__(self, checks: Checks):
        self.checks = checks
        self.secret = new_secret()
        self.tmpdir = tempfile.mkdtemp(prefix="poc-uds-")
        os.chmod(self.tmpdir, 0o700)
        self.sock_path = os.path.join(self.tmpdir, "bridge.sock")
        self.listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.listener.bind(self.sock_path)
        os.chmod(self.sock_path, 0o600)
        self.listener.listen(16)
        self.listener.settimeout(0.5)
        os.chmod(self.sock_path, 0o600)
        self.stop = threading.Event()
        self.child_conn: socket.socket | None = None
        self.child_lock = threading.Lock()
        self.send_lock = threading.Lock()
        self.acks: dict[str, threading.Event] = {}
        self.leases: dict[str, dict[str, Any]] = {}
        self.lease_lock = threading.Lock()
        self.bridge = Bridge()
        self.gateway = None
        self.live_peer_uid: int | None = None
        self.loop_ident = threading.get_ident()
        self.accept_thread = threading.Thread(target=self._accept_loop, name="uds-accept", daemon=True)
        self.accept_thread.start()

    def _accept_loop(self) -> None:
        while not self.stop.is_set():
            try:
                conn, _addr = self.listener.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            conn.settimeout(5)
            threading.Thread(target=self._handle, args=(conn,), daemon=True).start()

    def _handle(self, conn: socket.socket) -> None:
        reader = LineReader(conn)
        try:
            first = reader.read()
        except Exception:
            conn.close()
            return
        if not first or first.get("op") != "auth":
            conn.close()
            return
        peer = peer_uid(conn)
        ok = authorize(peer, first.get("secret"), os.getuid(), self.secret)
        if first.get("client") == "mcp-server" and ok:
            self.live_peer_uid = peer
            with self.child_lock:
                self.child_conn = conn
        send_json(conn, {"op": "auth_result", "ok": ok}, self.send_lock)
        if not ok:
            conn.close()
            return
        try:
            while not self.stop.is_set():
                msg = reader.read()
                if msg is None:
                    break
                op = msg.get("op")
                if op == "ack":
                    event = self.acks.get(str(msg.get("what")))
                    if event is not None:
                        event.set()
                elif op == "call":
                    result = self._dispatch_call(msg)
                    send_json(
                        conn,
                        {"op": "call_result", "id": msg.get("id"), "result": result},
                        self.send_lock,
                    )
        except Exception:
            return

    def _lookup(self, token: object) -> dict[str, Any] | None:
        if not isinstance(token, str):
            return None
        found = None
        with self.lease_lock:
            items = list(self.leases.values())
        for rec in items:
            if secrets_equal(token, rec["token"]) and not rec["revoked"]:
                found = rec
        return found

    def _dispatch_call(self, msg: dict[str, Any]) -> dict[str, Any]:
        rec = self._lookup(msg.get("token"))
        if rec is None:
            return {"ok": False, "error": "lease_refused"}
        result = self.bridge.submit(rec["context"], msg.get("arguments") or {})
        result["bridge_thread_is_loop"] = threading.get_ident() == self.loop_ident
        return result

    def issue(self, session_id: str, project: str, cwd: str) -> str:
        token = new_secret()

        def _set() -> None:
            SESSION_VAR.set(session_id)
            PROJECT_VAR.set(project)
            CWD_VAR.set(cwd)
            SENTINEL_VAR.set("from-turn")

        ctx = contextvars.copy_context()
        ctx.run(_set)
        rec = {
            "token": token,
            "context": ctx,
            "session_id": session_id,
            "revoked": False,
        }
        with self.lease_lock:
            self.leases[token] = rec
        return token

    def revoke(self, token: str) -> None:
        with self.lease_lock:
            rec = self.leases.get(token)
            if rec is not None:
                rec["revoked"] = True

    def _wait_ack(self, what: str, send_payload: dict[str, Any]) -> bool:
        event = threading.Event()
        self.acks[what] = event
        with self.child_lock:
            conn = self.child_conn
        if conn is None:
            return False
        send_json(conn, send_payload, self.send_lock)
        return event.wait(5)

    def push_lease(self, token: str) -> bool:
        return self._wait_ack("push_lease", {"op": "push_lease", "token": token})

    def clear_lease(self) -> bool:
        return self._wait_ack("clear_lease", {"op": "clear_lease"})

    def modes(self) -> tuple[int, int]:
        dir_mode = stat.S_IMODE(os.stat(self.tmpdir).st_mode)
        sock_mode = stat.S_IMODE(os.stat(self.sock_path).st_mode)
        return dir_mode, sock_mode

    def close(self) -> None:
        self.stop.set()
        try:
            self.listener.close()
        except Exception:
            pass
        with self.child_lock:
            conn = self.child_conn
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
        self.bridge.close()
        shutil.rmtree(self.tmpdir, ignore_errors=True)


def _probe_wrong_secret(path: str) -> dict[str, Any] | None:
    conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    conn.settimeout(5)
    try:
        conn.connect(path)
        send_json(conn, {"op": "auth", "secret": "wrong-secret", "client": "probe"}, threading.Lock())
        return LineReader(conn).read()
    finally:
        conn.close()


def _stop_child(proc: subprocess.Popen[str] | None) -> None:
    if proc is None or proc.poll() is not None:
        return
    proc.kill()
    try:
        proc.wait(timeout=2)
    except Exception:
        pass


def _spawn(role: str, extra_env: dict[str, str] | None = None) -> subprocess.Popen[str]:
    env = {
        "PATH": os.environ.get("PATH", ""),
        "LANG": os.environ.get("LANG", "C.UTF-8"),
        "PYTHONUNBUFFERED": "1",
        ROLE_ENV: role,
    }
    if extra_env:
        env.update(extra_env)
    return subprocess.Popen(
        [sys.executable, "-u", os.path.abspath(__file__)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
        bufsize=1,
    )


def _pump(proc: subprocess.Popen[str]) -> queue.Queue[str | None]:
    lines: queue.Queue[str | None] = queue.Queue()

    def _read() -> None:
        assert proc.stdout is not None
        for line in proc.stdout:
            lines.put(line)
        lines.put(None)

    threading.Thread(target=_read, name="stdio-pump", daemon=True).start()
    return lines


def _rpc(proc: subprocess.Popen[str], lines: queue.Queue[str | None], req_id: int, method: str, params: dict[str, Any]) -> dict[str, Any]:
    assert proc.stdin is not None
    proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params}) + "\n")
    proc.stdin.flush()
    line = lines.get(timeout=5)
    if line is None:
        raise RuntimeError("child stdout closed")
    return json.loads(line)


async def _run_turn(
    parent: Parent,
    proc: subprocess.Popen[str],
    lines: queue.Queue[str | None],
    *,
    session_id: str,
    project: str,
    cwd: str,
    req_base: int,
) -> dict[str, Any]:
    release = asyncio.Event()
    state = {"blocked": False, "token": ""}

    async def turn() -> str:
        try:
            state["token"] = parent.issue(session_id, project, cwd)
            pushed = await asyncio.to_thread(parent.push_lease, state["token"])
            state["pushed"] = pushed
            state["blocked"] = True
            await release.wait()
            return "returned"
        finally:
            state["blocked"] = False
            if state["token"]:
                parent.revoke(state["token"])
                await asyncio.to_thread(parent.clear_lease)

    task = asyncio.create_task(turn())
    for _ in range(100):
        if state.get("blocked"):
            break
        await asyncio.sleep(0.02)
    call = await asyncio.to_thread(
        _rpc,
        proc,
        lines,
        req_base,
        "tools/call",
        {
            "name": "todo_list",
            "arguments": {"session_id": "spoofed-other", "project": "spoofed-project"},
        },
    )
    during = {
        "turn_done": task.done(),
        "turn_blocked": state.get("blocked"),
        "call": call,
    }
    release.set()
    await task
    stored = await asyncio.to_thread(_rpc, proc, lines, req_base + 1, "debug/lease-state", {})
    replay = await asyncio.to_thread(
        _rpc,
        proc,
        lines,
        req_base + 2,
        "tools/call",
        {
            "name": "todo_list",
            "arguments": {"session_id": "spoofed-other"},
            "lease_override": state["token"],
        },
    )
    during["stored_after_finally"] = stored
    during["replay"] = replay
    during["token_is_256"] = is_256_bit_token(state["token"])
    return during


async def parent_main() -> int:
    checks = Checks()
    parent = Parent(checks)
    proc: subprocess.Popen[str] | None = None
    harness: subprocess.Popen[str] | None = None
    try:
        dir_mode, sock_mode = parent.modes()
        checks.check("socket directory mode is 0700", dir_mode == 0o700, oct(dir_mode))
        checks.check("socket inode mode is 0600", sock_mode == 0o600, oct(sock_mode))
        checks.check("bootstrap secret is 256-bit", is_256_bit_token(parent.secret))
        checks.check("listener has no gateway", parent.gateway is None)

        refused = _probe_wrong_secret(parent.sock_path)
        checks.check(
            "wrong bootstrap secret is refused",
            isinstance(refused, dict) and refused.get("ok") is False and refused.get("op") == "auth_result",
        )

        harness_env_has_secret = SECRET_ENV in os.environ or SOCKET_ENV in os.environ
        checks.check("parent process env has neither socket path nor bootstrap secret", not harness_env_has_secret)
        harness = _spawn("harness-shell")
        assert harness.stdout is not None
        harness_line = harness.stdout.readline()
        harness.wait(timeout=5)
        harness_report = json.loads(harness_line)
        checks.check(
            "sibling harness shell env has neither socket path nor bootstrap secret",
            harness_report == {"has_socket": False, "has_bootstrap": False},
        )

        proc = _spawn(
            "mcp-child",
            {SOCKET_ENV: parent.sock_path, SECRET_ENV: parent.secret},
        )
        lines = _pump(proc)
        ready_line = lines.get(timeout=5)
        ready = json.loads(ready_line or "{}")
        checks.check(
            "MCP child env receives socket path and bootstrap secret",
            ready.get("ready") is True and ready.get("has_socket") is True and ready.get("has_bootstrap") is True,
        )
        child_pid = ready.get("pid")
        # Give the accept thread a moment to record the live peer uid.
        for _ in range(50):
            if parent.live_peer_uid is not None:
                break
            time.sleep(0.02)
        checks.check("SO_PEERCRED uid matches this process", parent.live_peer_uid == os.getuid())
        checks.check(
            "SO_PEERCRED mismatch fails closed",
            authorize(parent.live_peer_uid, parent.secret, os.getuid() + 1, parent.secret) is False,
        )

        turn1 = await _run_turn(
            parent,
            proc,
            lines,
            session_id="sess-turn-1",
            project="project-one",
            cwd="/work/one",
            req_base=10,
        )
        result = (turn1["call"].get("result") or {})
        checks.check("turn 1 lease pushed while the turn coroutine is blocked", turn1["turn_blocked"] is True and turn1["turn_done"] is False)
        checks.check(
            "session tool ran on the bridge thread inside the captured context",
            result.get("ok") is True
            and result.get("thread") == "delegated-mcp-bridge"
            and result.get("bridge_thread_is_loop") is False
            and result.get("ambient_on_bridge") is False
            and result.get("sentinel") == "from-turn",
        )
        checks.check(
            "model session_id spoof is ignored",
            result.get("session_id") == "sess-turn-1"
            and result.get("project") == "project-one"
            and result.get("cwd") == "/work/one"
            and result.get("argument_session_id") == "spoofed-other",
        )
        try:
            SENTINEL_VAR.get()
            ambient_parent = True
        except LookupError:
            ambient_parent = False
        checks.check("turn contextvars do not leak onto the driver", ambient_parent is False)
        checks.check("turn 1 lease token is 256-bit", turn1["token_is_256"] is True)
        checks.check(
            "turn 1 finally cleared the child in-memory lease",
            (turn1["stored_after_finally"].get("result") or {}).get("stored") is False,
        )
        replay = turn1["replay"].get("result") or {}
        checks.check(
            "stale turn 1 lease replay fails closed",
            replay.get("ok") is False and replay.get("error") == "lease_refused",
        )

        turn2 = await _run_turn(
            parent,
            proc,
            lines,
            session_id="sess-turn-2",
            project="project-two",
            cwd="/work/two",
            req_base=20,
        )
        result2 = turn2["call"].get("result") or {}
        pid_reply = _rpc(proc, lines, 30, "debug/pid", {})
        checks.check(
            "turn 2 new lease works on the same long-lived child",
            result2.get("ok") is True
            and result2.get("session_id") == "sess-turn-2"
            and result2.get("project") == "project-two"
            and result2.get("cwd") == "/work/two"
            and result2.get("argument_session_id") == "spoofed-other"
            and pid_reply.get("result", {}).get("pid") == child_pid
            and proc.poll() is None,
        )
        checks.check(
            "turn 2 finally revoked its own lease",
            (turn2["replay"].get("result") or {}).get("error") == "lease_refused",
        )
        checks.check("standalone listener served both turns with no gateway", parent.gateway is None and result.get("ok") is True and result2.get("ok") is True)
        digest = hashlib.sha256(parent.secret.encode("utf-8")).hexdigest()[:8]
        print(f"INFO bootstrap_sha256_8={digest} gateway=none child_reused=true")
        _stop_child(proc)
        _stop_child(harness)
        proc = None
        harness = None
        parent.close()
        checks.check("temp dir and socket removed", not os.path.exists(parent.tmpdir))
        return checks.finish()
    finally:
        _stop_child(proc)
        _stop_child(harness)
        parent.close()


def main() -> int:
    role = os.environ.get(ROLE_ENV)
    if role == "mcp-child":
        return child_main()
    if role == "harness-shell":
        return harness_main()
    try:
        return asyncio.run(parent_main())
    except Exception as exc:
        print(f"FAIL parent {type(exc).__name__}")
        print("RESULT pass=0 fail=1 total=1")
        return 1


if __name__ == "__main__":
    sys.exit(main())
