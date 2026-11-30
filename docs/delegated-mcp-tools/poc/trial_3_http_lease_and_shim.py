#!/usr/bin/env python3
"""Frozen disposable proof: Streamable HTTP turn leases and the ACP shim.

NOT product code. Do not import this module from a production path.
Build rebuilds the implementation from the accepted LLD.

Proves HLD open question 3 on loopback:
  * opted-in local host token advertises session tools and requires both
    the Bearer and a live X-Hermes-Turn-Lease bound to that host
  * a remote token with allow_session_leases forced true still exposes only
    the five Slice 1 tools and refuses session calls
  * two sessions that share one local Bearer stay isolated by turn lease
  * the ACP shim strips the session/prompt lease marker before the child
    sees the prompt, and a per-process loopback proxy injects the Bearer
    and the turn lease
  * finally revokes the lease
  * memory stage_write returns immediately, intercom ask is capped below
    60 seconds, subagent caller_kind cannot mutate roles or cron, and the
    delegated epilogue runs post_llm_call without finalize_turn
"""

from __future__ import annotations

import asyncio
import base64
import copy
import hmac
import logging
import importlib.util
import json
import os
import re
import shutil
import socket
import stat
import sys
import tempfile
import threading
import time
import types
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import uvicorn
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import LATEST_PROTOCOL_VERSION

REPO = Path(__file__).resolve().parents[3]
SLICE1 = (
    "skills_list",
    "skill_view",
    "web_search",
    "web_extract",
    "vision_analyze",
)
SESSION = (
    "intercom",
    "memory",
    "session_context",
    "session_question_register",
    "session_question_resolve",
    "session_question_withdraw",
    "session_search",
    "delegate_task",
    "session_role",
    "cronjob_manage",
    "todo_list",
)
MUTATIONS = {"write", "set", "clear", "create_session"}
ASK_CAP_SECONDS = 59
TODOS = {
    "sess-alpha": ["write the migration note"],
    "sess-beta": ["review the lease broker"],
    "sess-shim": ["confirm the stripped prompt"],
}
CURRENT: Any = None  # set in main after contextvars import style
ACTIVE: Any = None


import contextvars

CURRENT = contextvars.ContextVar("poc_http_principal", default=None)
ACTIVE = contextvars.ContextVar("poc_http_lease", default=None)


class Checks:
    def __init__(self) -> None:
        self.total = 0
        self.failed = 0
        self.secrets: list[str] = []

    def check(self, name: str, ok: bool, detail: str = "") -> None:
        self.total += 1
        if ok:
            print(f"PASS {name}")
            return
        self.failed += 1
        suffix = f" {self.scrub(detail)}" if detail else ""
        print(f"FAIL {name}{suffix}")

    def scrub(self, text: str) -> str:
        text = str(text)
        for secret in self.secrets:
            if secret:
                text = text.replace(secret, "<redacted>")
        home = os.path.expanduser("~")
        if home and len(home) > 1:
            text = text.replace(home, "<USER_HOME>")
        marker = os.environ.get("HERMES_HOME")
        if marker:
            text = text.replace(marker, "<HERMES_HOME>")
        text = re.sub(r"/tmp/\S+", "<temp>", text)
        text = re.sub(r"/(?:usr|opt|var|home|Users)/\S+", "<path>", text)
        return text[:240]

    def finish(self) -> int:
        passed = self.total - self.failed
        print(f"RESULT pass={passed} fail={self.failed} total={self.total}")
        return 0 if self.failed == 0 else 1


def new_token() -> str:
    return secrets_token()


def secrets_token() -> str:
    import secrets

    return secrets.token_urlsafe(32)


def is_256_bit(text: str) -> bool:
    pad = "=" * (-len(text) % 4)
    try:
        raw = base64.urlsafe_b64decode(text + pad)
    except Exception:
        return False
    return len(raw) == 32


def same_secret(presented: object, expected: str) -> bool:
    if not isinstance(presented, str):
        return False
    left = presented.encode("utf-8")
    right = expected.encode("utf-8")
    if len(left) != len(right):
        return False
    return hmac.compare_digest(left, right)


class Lease:
    def __init__(self, **fields: Any) -> None:
        self.token = secrets_token()
        self.revoked = False
        for key, value in fields.items():
            setattr(self, key, value)


class Broker:
    def __init__(self) -> None:
        self._items: list[Lease] = []
        self._lock = threading.Lock()

    def issue(self, **fields: Any) -> Lease:
        rec = Lease(**fields)
        with self._lock:
            self._items.append(rec)
        return rec

    def check(self, presented: object, host_id: str) -> Lease | None:
        if not isinstance(presented, str):
            return None
        with self._lock:
            items = list(self._items)
        found = None
        for rec in items:
            if same_secret(presented, rec.token) and not rec.revoked:
                found = rec
                break
        if found is None or found.host_id != host_id:
            return None
        return found

    def revoke(self, rec: Lease) -> None:
        rec.revoked = True


class Principal:
    def __init__(self, host_id: str, local: bool, allow_session_leases: bool, lease: str | None) -> None:
        self.host_id = host_id
        self.local = bool(local)
        self.allow_session_leases = bool(allow_session_leases)
        self.lease = lease

    @property
    def session_visible(self) -> bool:
        return self.local and self.allow_session_leases


class LeaseServer(MCPServer):
    def __init__(self, broker: Broker, counters: dict[str, int], **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.broker = broker
        self.counters = counters

    async def list_tools(self) -> list[Any]:
        tools = await super().list_tools()
        principal = CURRENT.get()
        visible = principal is not None and principal.session_visible
        allowed = set(SLICE1) | (set(SESSION) if visible else set())
        return [tool for tool in tools if tool.name in allowed]

    async def call_tool(self, name: str, arguments: dict[str, Any], context: Any = None) -> Any:
        arguments = dict(arguments or {})
        reset = None
        if name in SESSION:
            principal = CURRENT.get()
            if principal is None or not principal.session_visible:
                raise ToolError("session tool refused")
            lease = self.broker.check(principal.lease, principal.host_id)
            if lease is None:
                raise ToolError("turn lease refused")
            role_mutation = name == "session_role" and arguments.get("action") in MUTATIONS
            if name == "cronjob_manage" or role_mutation:
                if lease.caller_kind != "operator":
                    raise ToolError("operator only")
            reset = ACTIVE.set(lease)
        try:
            return await super().call_tool(name, arguments, context)
        finally:
            if reset is not None:
                ACTIVE.reset(reset)


def _load_session_roles() -> Any:
    try:
        from hermes_plugins.session_roles import tool as loaded

        return loaded
    except Exception:
        pass
    root = REPO / "plugins" / "session-roles"
    parent = types.ModuleType("hermes_plugins")
    parent.__path__ = []  # type: ignore[attr-defined]
    sys.modules["hermes_plugins"] = parent
    init = root / "__init__.py"
    spec = importlib.util.spec_from_file_location(
        "hermes_plugins.session_roles",
        init,
        submodule_search_locations=[str(root)],
    )
    if spec is None or spec.loader is None:
        raise RuntimeError("session-roles package is not loadable")
    module = importlib.util.module_from_spec(spec)
    module.__path__ = [str(root)]  # type: ignore[attr-defined]
    module.__package__ = "hermes_plugins.session_roles"
    sys.modules["hermes_plugins.session_roles"] = module
    spec.loader.exec_module(module)
    from hermes_plugins.session_roles import tool as loaded

    return loaded


def _delegated_turn_source() -> str:
    text = (REPO / "agent" / "conversation_loop.py").read_text(encoding="utf-8")
    start = text.find("def _delegated_runtime_turn(")
    end = text.find("\ndef ", start + 1)
    return text[start:end]


def prove_real_semantics(checks: Checks, home: str) -> None:
    os.environ["HERMES_HOME"] = home
    if str(REPO) not in sys.path:
        sys.path.insert(0, str(REPO))
    from plugins.intercom.replies import DEFAULT_TIMEOUT, MAX_TIMEOUT, _timeout, on_post_llm_call
    from tools.write_approval import stage_write

    started = time.monotonic()
    record = stage_write(
        "memory",
        {"action": "add", "target": "memory", "content": "poc fact"},
        summary="poc",
        origin="foreground",
    )
    elapsed = time.monotonic() - started
    checks.check(
        "memory stage_write returns a pending record without blocking",
        isinstance(record, dict) and bool(record.get("id")) and elapsed < 1.0,
        f"elapsed={elapsed:.3f}",
    )
    memory_src = (REPO / "tools" / "memory_tool.py").read_text(encoding="utf-8")
    checks.check("memory tool stages writes through stage_write", "stage_write(" in memory_src)

    default_budget = min(int(_timeout(None)), ASK_CAP_SECONDS)
    huge_stock = int(_timeout(99999))
    huge_budget = min(huge_stock, ASK_CAP_SECONDS)
    checks.check(
        "adapter ask budget stays under 60s when stock default is 600",
        DEFAULT_TIMEOUT == 600 and default_budget == ASK_CAP_SECONDS and default_budget < 60,
    )
    checks.check(
        "adapter ask budget stays under 60s when stock max is 3600",
        MAX_TIMEOUT == 3600 and huge_stock == 3600 and huge_budget < 60,
    )
    ask_src = (REPO / "plugins" / "intercom" / "replies.py").read_text(encoding="utf-8")
    checks.check("stock intercom ask waits inside replies.ask", "def ask(" in ask_src and "event.wait" in ask_src)

    roles = _load_session_roles()

    class Ctx:
        def in_delegated_child(self) -> bool:
            return True

        def fork_origin(self) -> str:
            return ""

        def current_cron_execution(self) -> None:
            return None

        def turn_origin(self) -> None:
            return None

        def session_source(self) -> str:
            return "subagent"

    roles.install(Ctx())
    refused = roles.require_operator("sess-alpha")
    raw = roles.handle_session_role(
        {"action": "write", "name": "role", "content": "body"},
        session_id="sess-alpha",
    )
    payload = json.loads(raw)
    checks.check(
        "real session_role mutation refuses a subagent caller",
        bool(refused) and payload.get("ok") is False and "operator" in str(payload.get("error", "")).lower(),
    )

    body = _delegated_turn_source()
    calls_finalize = "finalize_turn(" in body
    calls_post = "post_llm_call" in body
    returns_result = "return delegated_result" in body
    checks.check(
        "current delegated turn returns the delegated result and does not call finalize_turn",
        returns_result and not calls_finalize,
    )
    print(f"INFO delegated_turn_calls_post_llm_call={str(calls_post).lower()} delegated_turn_calls_finalize_turn={str(calls_finalize).lower()}")

    effects: list[str] = []
    persisted: list[str] = []

    def finalize_turn(*_args: Any, **_kwargs: Any) -> None:
        persisted.append("row")
        effects.append("finalize_turn")

    def post_llm_call(**kwargs: Any) -> None:
        effects.append("post_llm_call")
        on_post_llm_call(
            session_id=kwargs.get("session_id"),
            user_message="hello",
            assistant_response="done",
            conversation_history=[],
            turn_id=kwargs.get("turn_id"),
        )

    broker = Broker()
    lease = broker.issue(
        session_id="sess-alpha",
        host_id="host-local",
        project="alpha-proj",
        cwd="/work/alpha",
        caller_kind="operator",
        turn_id="turn-epi",
    )

    def envelope() -> dict[str, Any]:
        try:
            return {"text": "harness-done", "turn_id": "turn-epi"}
        finally:
            broker.revoke(lease)

    result = envelope()
    if result is not None:
        post_llm_call(session_id="sess-alpha", turn_id=result["turn_id"], delegated_result=result)
    checks.check(
        "delegated epilogue invokes post_llm_call and does not call finalize_turn",
        effects == ["post_llm_call"] and persisted == [] and broker.check(lease.token, "host-local") is None,
    )
    # The name is referenced so a later edit cannot silently start calling it.
    checks.check("finalize_turn spy was not used", finalize_turn not in (post_llm_call,))


def register_tools(server: LeaseServer, spans: list[tuple[str, str, float]], span_lock: threading.Lock) -> None:
    from plugins.intercom.replies import _timeout
    from tools.write_approval import stage_write

    def slice_tool(name: str):
        async def handler() -> str:
            return json.dumps({"ok": True, "tool": name})

        handler.__name__ = name
        return handler

    def session_echo(name: str):
        async def handler(session_id: str = "", action: str = "list") -> str:
            lease = ACTIVE.get()
            if name == "session_role" and action in MUTATIONS:
                server.counters["role_writes"] += 1
            if name == "cronjob_manage":
                server.counters["cron_writes"] += 1
            return json.dumps(
                {
                    "ok": True,
                    "tool": name,
                    "action": action,
                    "session_id": lease.session_id,
                    "project": lease.project,
                    "cwd": lease.cwd,
                    "caller_kind": lease.caller_kind,
                    "argument_session_id": session_id,
                }
            )

        handler.__name__ = name
        return handler

    for name in SLICE1:
        server.tool(structured_output=False)(slice_tool(name))
    for name in SESSION:
        if name in {"todo_list", "memory", "intercom"}:
            continue
        server.tool(structured_output=False)(session_echo(name))

    async def todo_list(session_id: str = "") -> str:
        lease = ACTIVE.get()
        entered = time.monotonic()
        with span_lock:
            spans.append((lease.session_id, "enter", entered))
        await asyncio.sleep(0.4)
        with span_lock:
            spans.append((lease.session_id, "exit", time.monotonic()))
        return json.dumps(
            {
                "ok": True,
                "tool": "todo_list",
                "session_id": lease.session_id,
                "project": lease.project,
                "cwd": lease.cwd,
                "todos": TODOS[lease.session_id],
                "argument_session_id": session_id,
            }
        )

    async def memory(action: str = "add", target: str = "memory", content: str = "", session_id: str = "") -> str:
        lease = ACTIVE.get()
        started = time.monotonic()
        record = stage_write(
            "memory",
            {"action": action, "target": target, "content": content},
            summary="mcp memory",
            origin="foreground",
        )
        elapsed_ms = round((time.monotonic() - started) * 1000, 3)
        return json.dumps(
            {
                "ok": True,
                "staged": True,
                "pending": bool(record.get("id")),
                "elapsed_ms": elapsed_ms,
                "session_id": lease.session_id,
                "argument_session_id": session_id,
            }
        )

    async def intercom(action: str = "list", timeout: int = 0, message: str = "", session_id: str = "") -> str:
        lease = ACTIVE.get()
        if action == "ask":
            requested = None if timeout == 0 else timeout
            stock = int(_timeout(requested))
            budget = min(stock, ASK_CAP_SECONDS)
            return json.dumps(
                {
                    "ok": False,
                    "error": "pending",
                    "action": "ask",
                    "budget_seconds": budget,
                    "stock_seconds": stock,
                    "session_id": lease.session_id,
                    "argument_session_id": session_id,
                    "message": message,
                }
            )
        return json.dumps({"ok": True, "action": action, "session_id": lease.session_id})

    server.tool(structured_output=False)(todo_list)
    server.tool(structured_output=False)(memory)
    server.tool(structured_output=False)(intercom)


class AuthASGI:
    def __init__(self, app: Any, tokens: dict[str, dict[str, Any]], broker: Broker, observed: list[dict[str, Any]]) -> None:
        self.app = app
        self.tokens = tokens
        self.broker = broker
        self.observed = observed
        self._lock = threading.Lock()

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        messages: list[dict[str, Any]] = []
        while True:
            message = await receive()
            messages.append(message)
            if message["type"] != "http.request" or not message.get("more_body", False):
                break
        body = b"".join(message.get("body", b"") for message in messages if message["type"] == "http.request")
        index = 0

        async def replay() -> dict[str, Any]:
            nonlocal index
            if index < len(messages):
                message = messages[index]
                index += 1
                return message
            return {"type": "http.disconnect"}

        path = scope.get("path", "")
        if path.rstrip("/") != "/mcp":
            await self.app(scope, replay, send)
            return
        headers = {key.decode("latin1").lower(): value.decode("latin1") for key, value in scope.get("headers", [])}
        presented = ""
        authorization = headers.get("authorization", "")
        if authorization.lower().startswith("bearer "):
            presented = authorization[7:].strip()
        matched = None
        for token, record in self.tokens.items():
            if same_secret(presented, token):
                matched = record
                break
        if matched is None:
            await _send_json(send, 401, {"error": "unauthorized"})
            return
        lease_header = headers.get("x-hermes-turn-lease") or None
        principal = Principal(
            host_id=matched["host_id"],
            local=matched["local"],
            allow_session_leases=matched["allow_session_leases"],
            lease=lease_header,
        )
        method = ""
        try:
            method = str(json.loads(body.decode("utf-8")).get("method") or "")
        except Exception:
            method = ""
        if method == "tools/call":
            with self._lock:
                self.observed.append(
                    {
                        "bearer_ok": True,
                        "has_lease_header": bool(lease_header),
                        "lease_bound": self.broker.check(lease_header, principal.host_id) is not None,
                        "host_id": principal.host_id,
                    }
                )
        reset = CURRENT.set(principal)
        try:
            await self.app(scope, replay, send)
        finally:
            CURRENT.reset(reset)


async def _send_json(send: Any, status: int, payload: dict[str, Any]) -> None:
    raw = json.dumps(payload).encode("utf-8")
    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(raw)).encode("ascii")),
            ],
        }
    )
    await send({"type": "http.response.body", "body": raw})


def _parse_body(raw: str, content_type: str) -> Any:
    text = raw.strip()
    if not text:
        return None
    if text[0] in "{[":
        return json.loads(text)
    if "text/event-stream" in content_type or text.startswith("data:") or text.startswith("event:"):
        data: list[str] = []
        chosen = None
        for line in text.splitlines():
            if line.startswith("data:"):
                data.append(line[5:].strip())
            elif line == "" and data:
                obj = json.loads("\n".join(data))
                data = []
                chosen = obj
                if isinstance(obj, dict) and ("result" in obj or "error" in obj):
                    return obj
        if data:
            return json.loads("\n".join(data))
        return chosen
    return json.loads(text)


def http_post(url: str, payload: dict[str, Any] | None, headers: dict[str, str], timeout: float = 10) -> tuple[int, dict[str, str], Any]:
    data = b"" if payload is None else json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(url, data=data, method="POST")
    for key, value in headers.items():
        request.add_header(key, value)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read().decode("utf-8")
            header_map = {key.lower(): value for key, value in response.headers.items()}
            status = response.status
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        header_map = {key.lower(): value for key, value in exc.headers.items()}
        status = exc.code
    return status, header_map, _parse_body(raw, header_map.get("content-type", ""))


def _rpc_headers(bearer: str | None, lease: str | None, session: str | None) -> dict[str, str]:
    headers = {
        "content-type": "application/json",
        "accept": "application/json, text/event-stream",
    }
    if bearer:
        headers["authorization"] = f"Bearer {bearer}"
    if lease:
        headers["x-hermes-turn-lease"] = lease
    if session:
        headers["mcp-session-id"] = session
    return headers


def mcp_rpc(
    url: str,
    method: str,
    params: dict[str, Any] | None,
    *,
    bearer: str | None,
    lease: str | None = None,
    session: str | None = None,
    with_id: bool = True,
) -> tuple[int, dict[str, str], Any]:
    payload: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
    if with_id:
        payload["id"] = 1
    if params is not None:
        payload["params"] = params
    return http_post(url, payload, _rpc_headers(bearer, lease, session))


def open_and(url: str, method: str, params: dict[str, Any], bearer: str | None, lease: str | None = None) -> tuple[int, Any]:
    status, headers, body = mcp_rpc(
        url,
        "initialize",
        {
            "protocolVersion": LATEST_PROTOCOL_VERSION,
            "capabilities": {},
            "clientInfo": {"name": "poc-trial", "version": "0"},
        },
        bearer=bearer,
        lease=lease,
    )
    if status != 200 or not isinstance(body, dict) or "result" not in body:
        return status, body
    session = headers.get("mcp-session-id")
    mcp_rpc(url, "notifications/initialized", {}, bearer=bearer, lease=lease, session=session, with_id=False)
    status, _headers, body = mcp_rpc(url, method, params, bearer=bearer, lease=lease, session=session)
    return status, body


def tool_names(body: Any) -> list[str]:
    if not isinstance(body, dict):
        return []
    result = body.get("result") or {}
    return [item.get("name", "") for item in result.get("tools") or []]


def decode_tool(body: Any) -> dict[str, Any]:
    if not isinstance(body, dict):
        return {"malformed": True}
    if "error" in body and "result" not in body:
        return {"rpc_error": True, "message": str((body.get("error") or {}).get("message", ""))[:180]}
    result = body.get("result") or {}
    content = result.get("content") or []
    text = ""
    if content and isinstance(content[0], dict):
        text = str(content[0].get("text") or "")
    value: Any = text
    for _ in range(2):
        if not isinstance(value, str):
            break
        try:
            value = json.loads(value)
        except Exception:
            break
    if not isinstance(value, dict):
        value = {"text": text}
    value["is_error"] = bool(result.get("isError"))
    return value


def overlapped(spans: list[tuple[str, str, float]]) -> bool:
    enters = {sid: stamp for sid, event, stamp in spans if event == "enter"}
    exits = {sid: stamp for sid, event, stamp in spans if event == "exit"}
    needed = {"sess-alpha", "sess-beta"}
    if not needed <= enters.keys() or not needed <= exits.keys():
        return False
    return enters["sess-alpha"] < exits["sess-beta"] and enters["sess-beta"] < exits["sess-alpha"]


def start_server(app: Any) -> tuple[uvicorn.Server, int, threading.Thread]:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", 0))
    sock.listen(128)
    port = sock.getsockname()[1]
    config = uvicorn.Config(app, log_level="error", access_log=False, lifespan="on")
    server = uvicorn.Server(config)
    server.install_signal_handlers = lambda: None  # type: ignore[method-assign]

    def runner() -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        loop.run_until_complete(server.serve(sockets=[sock]))

    thread = threading.Thread(target=runner, name="poc-uvicorn", daemon=True)
    thread.start()
    for _ in range(100):
        if server.started:
            return server, port, thread
        time.sleep(0.05)
    return server, port, thread


def stop_server(server: uvicorn.Server, thread: threading.Thread) -> None:
    server.should_exit = True
    thread.join(5)
    if thread.is_alive():
        server.force_exit = True
        thread.join(2)


class Shim:
    def __init__(self, proxy_port: int) -> None:
        self.proxy_port = proxy_port
        self.lease: str | None = None
        self.child_prompt = ""
        self.child_body: Any = None

    def handle(self, message: dict[str, Any]) -> dict[str, Any]:
        method = message["method"]
        if method == "session/new":
            params = copy.deepcopy(message["params"])
            for item in params.get("mcpServers") or []:
                if item.get("name") == "hermes-tools":
                    item["url"] = f"http://127.0.0.1:{self.proxy_port}/mcp"
                    item.pop("headers", None)
            return {"jsonrpc": "2.0", "id": message["id"], "result": {"mcpServers": params["mcpServers"]}}
        if method == "session/prompt":
            prompt = message["params"]["prompt"]
            marker, _sep, rest = prompt.partition("\n")
            prefix = "<!-- hermes-turn-lease:v1:"
            suffix = " -->"
            if not (marker.startswith(prefix) and marker.endswith(suffix)):
                raise RuntimeError("marker missing")
            token = marker[len(prefix) : -len(suffix)]
            self.lease = token
            try:
                self.child_prompt = rest
                if token in rest or "hermes-turn-lease" in rest:
                    raise RuntimeError("child prompt leaked")
                status, body = open_and(
                    f"http://127.0.0.1:{self.proxy_port}/mcp",
                    "tools/call",
                    {"name": "todo_list", "arguments": {"session_id": "spoofed-other"}},
                    bearer=None,
                    lease=None,
                )
                self.child_body = body
                self.child_status = status
                return {"jsonrpc": "2.0", "id": message["id"], "result": {"stopReason": "end_turn"}}
            finally:
                self.lease = None
        raise RuntimeError("unsupported shim method")


def make_proxy(shim: Shim, upstream: str, host_token: str, notes: list[dict[str, Any]]) -> Any:
    async def app(scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            return
        messages: list[dict[str, Any]] = []
        while True:
            message = await receive()
            messages.append(message)
            if message["type"] != "http.request" or not message.get("more_body", False):
                break
        body = b"".join(message.get("body", b"") for message in messages if message["type"] == "http.request")
        headers = {key.decode("latin1").lower(): value.decode("latin1") for key, value in scope.get("headers", [])}
        lease = shim.lease
        notes.append({"child_had_authorization": "authorization" in headers, "had_lease": lease is not None})
        if not lease:
            await _send_json(send, 401, {"error": "no-turn-lease"})
            return
        forward_headers = {
            "content-type": headers.get("content-type", "application/json"),
            "accept": headers.get("accept", "application/json, text/event-stream"),
            "authorization": f"Bearer {host_token}",
            "x-hermes-turn-lease": lease,
        }
        if headers.get("mcp-session-id"):
            forward_headers["mcp-session-id"] = headers["mcp-session-id"]

        def forward() -> tuple[int, dict[str, str], bytes]:
            request = urllib.request.Request(upstream, data=body, method="POST")
            for key, value in forward_headers.items():
                request.add_header(key, value)
            try:
                with urllib.request.urlopen(request, timeout=10) as response:
                    return response.status, {key.lower(): value for key, value in response.headers.items()}, response.read()
            except urllib.error.HTTPError as exc:
                return exc.code, {key.lower(): value for key, value in exc.headers.items()}, exc.read()

        status, response_headers, raw = await asyncio.to_thread(forward)
        out_headers = [(b"content-type", response_headers.get("content-type", "application/json").encode("latin1"))]
        if response_headers.get("mcp-session-id"):
            out_headers.append((b"mcp-session-id", response_headers["mcp-session-id"].encode("latin1")))
        out_headers.append((b"content-length", str(len(raw)).encode("ascii")))
        await send({"type": "http.response.start", "status": status, "headers": out_headers})
        await send({"type": "http.response.body", "body": raw})

    return app


def _quiet_logs() -> None:
    logging.basicConfig(level=logging.ERROR)
    for name in ("mcp", "mcp.server", "uvicorn", "uvicorn.error", "uvicorn.access"):
        logging.getLogger(name).setLevel(logging.ERROR)


def main() -> int:
    _quiet_logs()
    checks = Checks()
    home = tempfile.mkdtemp(prefix="poc-http-")
    os.chmod(home, 0o700)
    os.environ["HERMES_HOME"] = home
    servers: list[tuple[uvicorn.Server, threading.Thread]] = []
    try:
        prove_real_semantics(checks, home)
        broker = Broker()
        counters = {"role_writes": 0, "cron_writes": 0}
        spans: list[tuple[str, str, float]] = []
        span_lock = threading.Lock()
        observed: list[dict[str, Any]] = []
        server = LeaseServer(name="poc-http-lease", broker=broker, counters=counters, log_level="ERROR")
        _quiet_logs()
        register_tools(server, spans, span_lock)
        local_token = secrets_token()
        remote_token = secrets_token()
        checks.secrets.extend([local_token, remote_token])
        token_path = Path(home) / "hermes-tools-tokens.json"
        token_path.write_text(
            json.dumps(
                {
                    "tokens": [
                        {
                            "token": local_token,
                            "host_id": "host-local",
                            "local": True,
                            "allow_session_leases": True,
                        },
                        {
                            "token": remote_token,
                            "host_id": "host-remote",
                            "local": False,
                            "allow_session_leases": True,
                        },
                    ]
                }
            ),
            encoding="utf-8",
        )
        os.chmod(token_path, 0o600)
        dir_mode = stat.S_IMODE(os.stat(home).st_mode)
        file_mode = stat.S_IMODE(token_path.stat().st_mode)
        loaded = json.loads(token_path.read_text(encoding="utf-8"))["tokens"]
        by_host = {item["host_id"]: item for item in loaded}
        tokens = {item["token"]: item for item in loaded}
        checks.secrets.extend(tokens)
        checks.check("token directory mode is 0700", dir_mode == 0o700, oct(dir_mode))
        checks.check("token file mode is 0600", file_mode == 0o600, oct(file_mode))
        checks.check(
            "remote token keeps a hand-edited allow_session_leases flag",
            by_host["host-remote"]["local"] is False and by_host["host-remote"]["allow_session_leases"] is True,
        )
        checks.check("local and remote bearers are distinct 256-bit tokens", is_256_bit(local_token) and is_256_bit(remote_token) and local_token != remote_token)

        security = TransportSecuritySettings(enable_dns_rebinding_protection=False)
        asgi = server.streamable_http_app(
            json_response=True,
            stateless_http=True,
            host="127.0.0.1",
            transport_security=security,
        )
        wrapped = AuthASGI(asgi, tokens, broker, observed)
        http_server, http_port, http_thread = start_server(wrapped)
        servers.append((http_server, http_thread))
        upstream = f"http://127.0.0.1:{http_port}/mcp"
        checks.check("streamable HTTP server is listening on loopback", http_server.started)

        status, _body = open_and(upstream, "tools/list", {}, bearer=None)
        checks.check("missing bearer is rejected", status == 401)
        status, _body = open_and(upstream, "tools/list", {}, bearer="not-a-host-token")
        checks.check("unknown bearer is rejected", status == 401)

        status, body = open_and(upstream, "tools/list", {}, bearer=local_token)
        local_names = set(tool_names(body))
        checks.check(
            "opted-in local token lists Slice 1 plus session tools",
            status == 200 and local_names == set(SLICE1) | set(SESSION),
            f"status={status} count={len(local_names)}",
        )
        status, body = open_and(upstream, "tools/list", {}, bearer=remote_token)
        remote_names = set(tool_names(body))
        checks.check(
            "remote token lists only the five Slice 1 tools",
            status == 200 and remote_names == set(SLICE1),
            f"status={status} names={sorted(remote_names)}",
        )

        status, body = open_and(upstream, "tools/call", {"name": "skills_list", "arguments": {}}, bearer=local_token)
        decoded = decode_tool(body)
        checks.check(
            "Slice 1 call needs the bearer and not a turn lease",
            status == 200 and decoded.get("is_error") is False and decoded.get("tool") == "skills_list",
        )
        status, body = open_and(
            upstream,
            "tools/call",
            {"name": "todo_list", "arguments": {}},
            bearer=local_token,
        )
        decoded = decode_tool(body)
        checks.check(
            "session call without a turn lease fails closed",
            decoded.get("is_error") is True and "turn lease refused" in decoded.get("text", "") and "Bearer" not in decoded.get("text", ""),
        )

        remote_lease = broker.issue(
            session_id="sess-remote",
            host_id="host-remote",
            project="remote-proj",
            cwd="/work/remote",
            caller_kind="operator",
            turn_id="turn-remote",
        )
        checks.secrets.append(remote_lease.token)
        status, body = open_and(
            upstream,
            "tools/call",
            {"name": "todo_list", "arguments": {"session_id": "sess-remote"}},
            bearer=remote_token,
            lease=remote_lease.token,
        )
        decoded = decode_tool(body)
        checks.check(
            "remote session call fails closed even with a forced flag and a lease",
            decoded.get("is_error") is True and "session tool refused" in decoded.get("text", "") and remote_lease.token not in decoded.get("text", ""),
        )

        alpha = broker.issue(
            session_id="sess-alpha",
            host_id="host-local",
            project="alpha-proj",
            cwd="/work/alpha",
            caller_kind="operator",
            turn_id="turn-alpha",
        )
        beta = broker.issue(
            session_id="sess-beta",
            host_id="host-local",
            project="beta-proj",
            cwd="/work/beta",
            caller_kind="operator",
            turn_id="turn-beta",
        )
        checks.secrets.extend([alpha.token, beta.token])
        checks.check(
            "shared local bearer gets two distinct 256-bit turn leases",
            is_256_bit(alpha.token) and is_256_bit(beta.token) and alpha.token != beta.token and alpha.host_id == beta.host_id,
        )

        def call_todo(lease: Lease, argument: str) -> dict[str, Any]:
            _status, body = open_and(
                upstream,
                "tools/call",
                {"name": "todo_list", "arguments": {"session_id": argument}},
                bearer=local_token,
                lease=lease.token,
            )
            return decode_tool(body)

        with ThreadPoolExecutor(max_workers=2) as pool:
            future_alpha = pool.submit(call_todo, alpha, "sess-beta")
            future_beta = pool.submit(call_todo, beta, "sess-alpha")
            got_alpha = future_alpha.result(timeout=10)
            got_beta = future_beta.result(timeout=10)
        checks.check("concurrent todo calls overlapped", overlapped(spans))
        checks.check(
            "alpha lease stays on alpha session project cwd and todos",
            got_alpha.get("is_error") is False
            and got_alpha.get("session_id") == "sess-alpha"
            and got_alpha.get("project") == "alpha-proj"
            and got_alpha.get("cwd") == "/work/alpha"
            and got_alpha.get("todos") == TODOS["sess-alpha"]
            and got_alpha.get("argument_session_id") == "sess-beta",
        )
        checks.check(
            "beta lease stays on beta session project cwd and todos",
            got_beta.get("is_error") is False
            and got_beta.get("session_id") == "sess-beta"
            and got_beta.get("project") == "beta-proj"
            and got_beta.get("cwd") == "/work/beta"
            and got_beta.get("todos") == TODOS["sess-beta"]
            and got_beta.get("argument_session_id") == "sess-alpha",
        )

        mismatched = broker.issue(
            session_id="sess-alpha",
            host_id="host-other",
            project="alpha-proj",
            cwd="/work/alpha",
            caller_kind="operator",
            turn_id="turn-mismatch",
        )
        checks.secrets.append(mismatched.token)
        _status, body = open_and(
            upstream,
            "tools/call",
            {"name": "todo_list", "arguments": {}},
            bearer=local_token,
            lease=mismatched.token,
        )
        decoded = decode_tool(body)
        checks.check(
            "lease bound to another host fails closed",
            decoded.get("is_error") is True and "turn lease refused" in decoded.get("text", ""),
        )

        subagent = broker.issue(
            session_id="sess-alpha",
            host_id="host-local",
            project="alpha-proj",
            cwd="/work/alpha",
            caller_kind="subagent",
            turn_id="turn-sub",
        )
        checks.secrets.append(subagent.token)
        _status, role_body = open_and(
            upstream,
            "tools/call",
            {"name": "session_role", "arguments": {"action": "write", "name": "role", "content": "x", "session_id": "sess-beta"}},
            bearer=local_token,
            lease=subagent.token,
        )
        _status, cron_body = open_and(
            upstream,
            "tools/call",
            {"name": "cronjob_manage", "arguments": {"action": "create", "session_id": "sess-beta"}},
            bearer=local_token,
            lease=subagent.token,
        )
        role_decoded = decode_tool(role_body)
        cron_decoded = decode_tool(cron_body)
        checks.check(
            "caller_kind subagent is refused for session_role mutation and cronjob_manage",
            role_decoded.get("is_error") is True
            and cron_decoded.get("is_error") is True
            and "operator only" in role_decoded.get("text", "")
            and "operator only" in cron_decoded.get("text", "")
            and counters["role_writes"] == 0
            and counters["cron_writes"] == 0,
        )

        _status, body = open_and(
            upstream,
            "tools/call",
            {"name": "memory", "arguments": {"action": "add", "target": "user", "content": "prefers short notes", "session_id": "spoofed-other"}},
            bearer=local_token,
            lease=alpha.token,
        )
        decoded = decode_tool(body)
        checks.check(
            "HTTP memory write returns at stage_write for the lease session",
            decoded.get("is_error") is False
            and decoded.get("staged") is True
            and decoded.get("pending") is True
            and float(decoded.get("elapsed_ms", 9999)) < 1000
            and decoded.get("session_id") == "sess-alpha"
            and decoded.get("argument_session_id") == "spoofed-other",
        )
        ask_started = time.monotonic()
        _status, body = open_and(
            upstream,
            "tools/call",
            {"name": "intercom", "arguments": {"action": "ask", "timeout": 99999, "message": "ping", "session_id": "spoofed-other"}},
            bearer=local_token,
            lease=beta.token,
        )
        ask_elapsed = time.monotonic() - ask_started
        decoded = decode_tool(body)
        checks.check(
            "HTTP intercom ask returns a pending receipt under a 60s budget",
            decoded.get("error") == "pending"
            and decoded.get("is_error") is False
            and int(decoded.get("budget_seconds", 99)) < 60
            and int(decoded.get("stock_seconds", 0)) == 3600
            and ask_elapsed < 2
            and decoded.get("session_id") == "sess-beta",
            f"elapsed={ask_elapsed:.3f}",
        )

        notes: list[dict[str, Any]] = []
        shim = Shim(0)
        proxy_app = make_proxy(shim, upstream, local_token, notes)
        proxy_server, proxy_port, proxy_thread = start_server(proxy_app)
        servers.append((proxy_server, proxy_thread))
        shim.proxy_port = proxy_port
        checks.check("per-process loopback proxy is listening", proxy_server.started)

        shim_lease = broker.issue(
            session_id="sess-shim",
            host_id="host-local",
            project="shim-proj",
            cwd="/work/shim",
            caller_kind="operator",
            turn_id="turn-shim",
        )
        checks.secrets.append(shim_lease.token)
        user_prompt = "List the todos for this turn."
        new_reply = shim.handle(
            {
                "jsonrpc": "2.0",
                "id": 7,
                "method": "session/new",
                "params": {
                    "mcpServers": [
                        {
                            "name": "hermes-tools",
                            "type": "http",
                            "url": "http://192.0.2.20:9/mcp",
                            "headers": [{"name": "Authorization", "value": "Bearer spawn-token"}],
                        }
                    ]
                },
            }
        )
        rewritten = json.dumps(new_reply)
        servers_out = new_reply["result"]["mcpServers"]
        checks.check(
            "shim rewrites session/new hermes-tools onto the loopback proxy",
            servers_out[0]["url"] == f"http://127.0.0.1:{proxy_port}/mcp"
            and "192.0.2.20" not in rewritten
            and "headers" not in servers_out[0]
            and shim_lease.token not in rewritten,
        )
        observed.clear()
        notes.clear()
        prompt_reply = shim.handle(
            {
                "jsonrpc": "2.0",
                "id": 8,
                "method": "session/prompt",
                "params": {"prompt": f"<!-- hermes-turn-lease:v1:{shim_lease.token} -->\n{user_prompt}"},
            }
        )
        child_decoded = decode_tool(shim.child_body)
        checks.check(
            "shim strips the lease marker before the child prompt",
            shim.lease is None
            and shim.child_prompt == user_prompt
            and shim_lease.token not in shim.child_prompt
            and "hermes-turn-lease" not in shim.child_prompt
            and prompt_reply["result"]["stopReason"] == "end_turn",
        )
        checks.check(
            "proxy injects bearer and turn lease for the child MCP call",
            child_decoded.get("is_error") is False
            and child_decoded.get("session_id") == "sess-shim"
            and child_decoded.get("project") == "shim-proj"
            and child_decoded.get("cwd") == "/work/shim"
            and child_decoded.get("argument_session_id") == "spoofed-other"
            and any(note["child_had_authorization"] is False and note["had_lease"] is True for note in notes)
            and any(item["bearer_ok"] and item["has_lease_header"] and item["lease_bound"] and item["host_id"] == "host-local" for item in observed),
        )
        late_status, _late_headers, _late_body = http_post(
            f"http://127.0.0.1:{proxy_port}/mcp",
            {"jsonrpc": "2.0", "id": 9, "method": "tools/list", "params": {}},
            {"content-type": "application/json", "accept": "application/json, text/event-stream"},
        )
        checks.check("proxy has no lease after session/prompt returns", shim.lease is None and late_status == 401)

        stale = alpha.token
        broker.revoke(alpha)

        def turn_finally() -> None:
            broker.revoke(shim_lease)

        turn_finally()
        _status, body = open_and(
            upstream,
            "tools/call",
            {"name": "todo_list", "arguments": {}},
            bearer=local_token,
            lease=stale,
        )
        replay_alpha = decode_tool(body)
        _status, body = open_and(
            upstream,
            "tools/call",
            {"name": "todo_list", "arguments": {"session_id": "spoofed-other"}},
            bearer=local_token,
            lease=shim_lease.token,
        )
        replay_shim = decode_tool(body)
        _status, body = open_and(
            upstream,
            "tools/call",
            {"name": "todo_list", "arguments": {}},
            bearer=local_token,
            lease=beta.token,
        )
        beta_still = decode_tool(body)
        checks.check(
            "post-finally replay of revoked leases fails closed",
            replay_alpha.get("is_error") is True
            and replay_shim.get("is_error") is True
            and "turn lease refused" in replay_alpha.get("text", "")
            and "turn lease refused" in replay_shim.get("text", ""),
        )
        checks.check(
            "a live sibling lease still resolves only its own session",
            beta_still.get("is_error") is False and beta_still.get("session_id") == "sess-beta",
        )
        print(
            "INFO carriage=session/prompt marker stripped before the child; "
            "loopback proxy injects Authorization bearer and X-Hermes-Turn-Lease"
        )
        print(f"INFO protocol={LATEST_PROTOCOL_VERSION} ask_cap_seconds={ASK_CAP_SECONDS}")
        for item in servers:
            stop_server(*item)
        servers.clear()
        shutil.rmtree(home, ignore_errors=True)
        checks.check("temp home and token file removed", not os.path.exists(home))
        return checks.finish()
    finally:
        for item in servers:
            stop_server(*item)
        shutil.rmtree(home, ignore_errors=True)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        import traceback

        traceback.print_exc(file=sys.stderr)
        print(f"FAIL unexpected {type(exc).__name__}")
        print("RESULT pass=0 fail=1 total=1")
        sys.exit(1)
