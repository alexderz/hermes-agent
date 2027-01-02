"""Hermes-tools-as-MCP server for the codex_app_server runtime.

Codex owns the loop and tool list there, so a curated subset of Hermes tools is
exposed over stdio MCP; codex registers it via ``~/.codex/config.toml
[mcp_servers.hermes-tools]``. Run: ``python -m agent.transports.hermes_tools_mcp_server``.
"""

from __future__ import annotations

# First, like every entry point: stdio, import-path and environ-lifetime fixes (hermes_bootstrap).
# Only as ``python -m``: codex_runtime & co. import this module for a constant, and the
# bootstrap's scratch/TMPDIR exports must not fire in those library importers.
if __name__ == "__main__":
    try:
        import hermes_bootstrap
    except ModuleNotFoundError:
        pass  # a partial ``hermes update`` can leave the bootstrap unregistered

import base64
import contextlib
import inspect
import json
import logging
import math
import os
import re
import stat
import sys
import asyncio
import threading
import time
from typing import Annotated, Any, Optional

from agent.transports.delegated_image_store import (
    DELEGATED_IMAGE_MAX_BYTES,
    allowed_image_roots,
    read_eligible_image,
    sniff_image_mime,
)

logger = logging.getLogger(__name__)

_SECRET_PROGRESS_INTERVAL_S = 15.0

# The ``[mcp_servers.<name>]`` key under which the runtime migration registers this server. Every
# codex-side reference to it (worker ``-c mcp_servers.<name>.env.*`` overrides, elicitation
# auto-accept, display-name stripping) must use this constant: a drifted name materialises a
# second env-only entry that codex rejects at bootstrap ("invalid transport").
HERMES_TOOLS_MCP_SERVER_NAME = "hermes-tools"

# JSON Schema type -> Python type mapping for signature generation
_JSON_TO_PY = {"string": str, "integer": int, "number": float, "boolean": bool, "array": list, "object": dict}


def _signature_from_schema(schema: dict | None) -> tuple[inspect.Signature, dict[str, type]]:
    """KEYWORD_ONLY signature + annotations from a JSON schema (optional params default to None)."""
    # Here, not at module top: the CLI imports this module for a constant and must not load pydantic.
    from pydantic import Field

    props = (schema or {}).get("properties") or {}
    required = set((schema or {}).get("required") or [])
    params, annots = [], {}
    for pname, pspec in props.items():
        if pname.startswith("_"):
            continue
        py = _JSON_TO_PY.get((pspec or {}).get("type"), Any)
        ann, default = (py, inspect.Parameter.empty) if pname in required else (Optional[py], None)
        # The SDK lists only what the annotation carries. Description, default, enum, limits and
        # item shape ride as schema text, never as a check: the Hermes handler applies its limits.
        advertised = {key: value for key, value in (pspec or {}).items() if key != "type"}
        if advertised:
            ann = Annotated[ann, Field(json_schema_extra=advertised)]
        annots[pname] = ann
        params.append(inspect.Parameter(pname, inspect.Parameter.KEYWORD_ONLY, annotation=ann, default=default))
    return inspect.Signature(params, return_annotation=str), annots


# Each name MUST match a registered Hermes tool ``tools.calls.handle_function_call()`` can dispatch.
# NOT exposed: terminal/file/search/process/clarify (codex built-ins + its own approval UI);
# delegate_task/memory/session_search/todo (need the running AIAgent context); browser_exec (runs
# model-written Python on the Hermes host, outside codex's sandbox and approval UI).
EXPOSED_TOOLS: tuple[str, ...] = (
    "web_search", "web_extract",
    "vision_analyze", "image_generate", "skill_view", "skills_list", "text_to_speech",
    # Kanban handoff tools: stateless (read HERMES_KANBAN_TASK, write kanban.db).
    # Without them a codex-runtime worker can't report completion and hangs.
    "kanban_complete", "kanban_block", "kanban_schedule", "kanban_request_review",
    "kanban_request_changes", "kanban_comment",
    "kanban_heartbeat", "kanban_show", "kanban_list",
    # Orchestrator-only (the kanban tool gates them on HERMES_KANBAN_TASK unset).
    "kanban_create", "kanban_unblock", "kanban_link",
)


_STATELESS_INSTRUCTIONS = (
    "Hermes tools exposed inside a Codex session: web search and extract, "
    "vision, image generation, skills, speech, and kanban handoff."
)
_REVIEW_UNAVAILABLE_INSTRUCTIONS = (
    "Background review tools are unavailable until the authenticated Hermes bridge authorizes them."
)
_REVIEW_REFUSED_INSTRUCTIONS = (
    "Background review session requires --background-review; default and session tools are disabled."
)

_BRIDGE_CLIENT = None


def _ensure_exposed_tools_discovered() -> None:
    """Populate the built-in tool registry when any EXPOSED_TOOLS entry is absent.

    Redirects stdout to stderr while importing tool modules so stray print output
    cannot corrupt the stdio MCP JSON-RPC stream.
    """
    try:
        from tools.registry import discover_builtin_tools, registry

        if not any(registry.get_entry(name) is None for name in EXPOSED_TOOLS):
            return
        with contextlib.redirect_stdout(sys.stderr):
            discover_builtin_tools()
    except Exception:
        logger.debug("built-in tool discovery unavailable", exc_info=True)


def _exposed_spec(name: str) -> tuple[str, dict]:
    """Schema for one stateless tool. Availability probes do not drop the name."""
    description = f"Hermes {name} tool"
    parameters: dict = {"type": "object", "properties": {}}
    try:
        from tools.registry import registry

        defined = registry.definition_for(name)
        function = defined.get("function") if isinstance(defined, dict) else None
        if isinstance(function, dict):
            description = function.get("description") or description
            schema = function.get("parameters")
            if isinstance(schema, dict):
                parameters = schema
                return description, parameters
        raw = registry.get_schema(name)
        if isinstance(raw, dict):
            description = raw.get("description") or description
            schema = raw.get("parameters")
            if isinstance(schema, dict):
                parameters = schema
    except Exception:
        logger.debug("schema for %s unavailable", name, exc_info=True)
    return description, parameters


_HARNESS_METADATA_KEYS = frozenset({"toolSummary"})


def _stateless_handler(
    tool_name: str, declared_params: frozenset[str] = frozenset()
):
    def _dispatch(**kwargs: Any) -> str:
        try:
            clean: dict[str, Any] = {}
            for key, value in kwargs.items():
                if key in _HARNESS_METADATA_KEYS and key not in declared_params:
                    if value is not None and not isinstance(value, str):
                        return json.dumps(
                            {"error": "invalid_arguments", "tool": tool_name, "key": key}
                        )
                    continue
                if value is not None:
                    clean[key] = value
            from tools.calls import handle_function_call

            result = handle_function_call(tool_name, clean)
            if result is None:
                return ""
            return result if isinstance(result, str) else json.dumps(result)
        except Exception as exc:
            logger.exception("tool %s raised", tool_name)
            return json.dumps({"error": str(exc), "tool": tool_name})

    _dispatch.__name__ = tool_name
    return _dispatch


def _session_instructions() -> str:
    from agent.transports.delegated_mcp_tools import SESSION_TOOL_NAMES

    listed = ", ".join(SESSION_TOOL_NAMES)
    return (
        f"Session tools for this Codex session: {listed}. "
        "File and shell work stays on the harness."
    )


def _session_handler(tool_name: str):
    def _dispatch(**arguments: Any) -> str:
        client = _BRIDGE_CLIENT
        if client is None or getattr(client, "_sock", None) is None:
            return json.dumps({"error": "session_tool_unavailable", "tool": tool_name})
        import agent.transports.delegated_mcp_uds as uds

        try:
            return client.tool_call(
                tool_name, dict(arguments), timeout=uds.DEFAULT_CALL_TIMEOUT_S,
            )
        except Exception:
            logger.exception("session tool %s failed", tool_name)
            return json.dumps({"error": "session_tool_unavailable", "tool": tool_name})

    _dispatch.__name__ = tool_name
    return _dispatch


_PROGRESS_INTERVAL_S = 15.0
_SECRET_PROGRESS_INTERVAL_S = 15.0
_SECRET_PROGRESS_MESSAGE = "waiting for masked secret entry"
_APPROVAL_PROGRESS_MESSAGE = "waiting for approval"
_APPROVAL_WAIT_FALLBACK_S = 360.0


def _max_safe_timeout_s() -> float:
    try:
        from agent.deadline import MAX_SAFE_TIMEOUT_S
        return float(MAX_SAFE_TIMEOUT_S)
    except Exception:  # health: allow BLE001 -- only narrows a timeout when the cap is unreadable
        return 1_000_000.0


def _finite_positive(value: Any) -> float:
    if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value > 0:
        return min(_max_safe_timeout_s(), float(value))
    return 0.0


async def _progress_beats(
    ctx, stop: threading.Event, *, interval: float, total: float, message: str,
) -> None:
    """Best-effort progress while a long call is in flight. Never includes a value."""
    started = time.monotonic()
    while not stop.is_set():
        await asyncio.sleep(interval)
        if stop.is_set():
            return
        report = getattr(ctx, "report_progress", None)
        if not callable(report):
            continue
        try:
            await report(
                progress=time.monotonic() - started,
                total=total,
                message=message,
            )
        except Exception:  # health: allow BLE001 -- progress is best-effort and never includes an argument
            logger.debug("session progress heartbeat failed", exc_info=True)


async def _secret_progress_beats(ctx, stop: threading.Event, *, interval: float, total: float) -> None:
    """Best-effort progress while a masked prompt is open. Never includes a value."""
    await _progress_beats(
        ctx, stop, interval=interval, total=total, message=_SECRET_PROGRESS_MESSAGE,
    )


def _live_approval_wait_budget_s() -> float:
    """Approvals.timeout plus margin from this host's live config, or 0 when unreadable."""
    try:
        from approval.human_wait import human_wait_ceiling
        return _finite_positive(human_wait_ceiling())
    except Exception:  # health: allow BLE001 -- the advertised server budget still applies
        logger.debug("approval wait budget read failed", exc_info=True)
        return 0.0


def _session_tool_client_timeout_s(client: Any, tool_name: str) -> float:
    """Client wait for a session tool, honoring hello_ok['tool_timeouts'] and the live budget."""
    advertised = 0.0
    timeouts = getattr(client, "tool_timeouts", None)
    if isinstance(timeouts, dict):
        advertised = _finite_positive(timeouts.get(tool_name))
    if tool_name == "cronjob_manage":
        budget = max(advertised, _live_approval_wait_budget_s())
        if budget <= 0:
            budget = _APPROVAL_WAIT_FALLBACK_S
        return min(_max_safe_timeout_s(), budget + 10.0)
    if tool_name == "browser_exec":
        import agent.transports.delegated_mcp_uds as uds
        base = advertised if advertised > 0 else uds.BROWSER_EXEC_TIMEOUT_S
        return min(_max_safe_timeout_s(), base + 10.0)
    if tool_name in {"browser_vault", "browser_cdp", "browser_dialog", "computer_use"}:
        budget = max(advertised, _live_approval_wait_budget_s())
        if budget <= 0:
            budget = _APPROVAL_WAIT_FALLBACK_S
        return min(_max_safe_timeout_s(), budget + 10.0)
    if tool_name == "remote_machines":
        base = advertised if advertised > 0 else 120.0
        return min(_max_safe_timeout_s(), base + 10.0)
    if tool_name.startswith("remote_"):
        grace = 300.0 if tool_name == "remote_exec" else 60.0
        budget = max(advertised, _live_approval_wait_budget_s() + grace)
        if budget <= 0:
            budget = grace + _APPROVAL_WAIT_FALLBACK_S
        return min(_max_safe_timeout_s(), budget + 10.0)
    if advertised > 0:
        return min(_max_safe_timeout_s(), advertised + 10.0)
    import agent.transports.delegated_mcp_uds as uds
    return uds.DEFAULT_CALL_TIMEOUT_S


def _cronjob_manage_client_timeout_s(client: Any) -> float:
    """Client wait for cronjob_manage: max(server advertised, live local budget) + margin."""
    return _session_tool_client_timeout_s(client, "cronjob_manage")


def _is_timeout_result(text: Any) -> bool:
    if not isinstance(text, str):
        return False
    try:
        parsed = json.loads(text)
    except (TypeError, ValueError):
        return False
    return isinstance(parsed, dict) and parsed.get("error") == "tool_timeout"


def _progress_session_handler(
    tool_name: str,
    *,
    message: str,
    timeout_for,
    total_for=None,
    interval_for=None,
    transform_result=None,
):
    async def _dispatch(ctx=None, **arguments: Any) -> Any:
        client = _BRIDGE_CLIENT
        if client is None or getattr(client, "_sock", None) is None:
            return json.dumps({"error": "session_tool_unavailable", "tool": tool_name})
        timeout = float(timeout_for(client))
        total = float(total_for(client)) if total_for is not None else timeout
        interval = float(interval_for()) if callable(interval_for) else _PROGRESS_INTERVAL_S

        call_state = None
        begin = getattr(client, "begin_tool_call", None)
        if callable(begin):
            try:
                call_state = begin()
            except Exception:  # health: allow BLE001 -- registration must not open a card
                logger.debug("%s call registration failed", tool_name, exc_info=True)
                call_state = None
            if call_state is None:
                return json.dumps({"error": "session_tool_unavailable", "tool": tool_name})

        call_id: dict[str, str | None] = {
            "value": call_state.get("id") if isinstance(call_state, dict) else None,
        }
        stop = threading.Event()

        def _started(cid: str) -> None:
            call_id["value"] = cid

        beats = asyncio.create_task(_progress_beats(
            ctx, stop, interval=interval, total=total, message=message,
        ))

        def _cancel_active() -> None:
            cid = call_id["value"]
            if isinstance(cid, str):
                with contextlib.suppress(Exception):
                    client.cancel_tool_call(cid)

        try:
            kwargs = {
                "timeout": timeout,
                "on_started": _started,
            }
            if call_state is not None:
                kwargs["call_state"] = call_state
            try:
                result = await asyncio.to_thread(
                    client.tool_call,
                    tool_name,
                    dict(arguments),
                    **kwargs,
                )
            except asyncio.CancelledError:
                _cancel_active()
                raise
            except Exception:  # health: allow BLE001 -- mirrors the sync session handler's unavailable reply
                logger.exception("session tool %s failed", tool_name)
                _cancel_active()
                return json.dumps({"error": "session_tool_unavailable", "tool": tool_name})
            if _is_timeout_result(result):
                # A local client timeout must not leave the server-side wait running.
                _cancel_active()
            if callable(transform_result):
                try:
                    result = transform_result(result)
                except Exception:  # health: allow BLE001 -- hydration failure degrades to the raw text result
                    logger.debug("session tool %s result transform failed", tool_name, exc_info=True)
            return result
        finally:
            stop.set()
            beats.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await beats

    _dispatch.__name__ = tool_name
    return _dispatch


_DELEGATED_IMAGE_MAX_BYTES = DELEGATED_IMAGE_MAX_BYTES
_DELEGATED_MIME_RE = re.compile(r"^image/[a-z0-9.+-]{1,64}$")


def _delegated_allowed_image_roots() -> tuple[str, ...]:
    try:
        return allowed_image_roots()
    except Exception:  # health: allow BLE001 -- missing roots degrade to refusing the image
        logger.debug("delegated image roots unavailable", exc_info=True)
        return ()


def _delegated_image_mime(path: str, mime_type: Any) -> str:
    if isinstance(mime_type, str) and _DELEGATED_MIME_RE.match(mime_type.strip().lower()):
        return mime_type.strip().lower()
    lower = path.lower()
    if lower.endswith((".jpg", ".jpeg")):
        return "image/jpeg"
    if lower.endswith(".webp"):
        return "image/webp"
    if lower.endswith(".gif"):
        return "image/gif"
    return "image/png"


def _read_delegated_image(image_path: Any) -> bytes | None:
    return read_eligible_image(image_path, roots=_delegated_allowed_image_roots())


def _hydrate_delegated_result(tool_name: str, raw: Any) -> Any:
    """Turn a compact file-backed multimodal payload into TextContent + ImageContent."""
    if not isinstance(raw, str):
        return raw
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return raw
    if not isinstance(parsed, dict) or parsed.get("_delegated_multimodal") is not True:
        return raw
    from mcp.types import CallToolResult, ImageContent, TextContent

    text = parsed.get("text")
    text = text if isinstance(text, str) else ""
    image_path = parsed.get("image_path")
    declared_mime = _delegated_image_mime(
        image_path if isinstance(image_path, str) else "", parsed.get("mime_type")
    )
    data = _read_delegated_image(image_path)
    if data is None:
        logger.debug("delegated %s image unavailable; returning text only", tool_name)
        return CallToolResult(content=[TextContent(type="text", text=text)])
    # The bytes decide the MIME type; the declared label is only a fallback for
    # unrecognised headers.
    mime_type = sniff_image_mime(data[:32], fallback=declared_mime)
    encoded = base64.b64encode(data).decode("ascii")
    return CallToolResult(content=[
        TextContent(type="text", text=text),
        ImageContent(type="image", data=encoded, mimeType=mime_type),
    ])


def _secret_capture_handler():
    def _timeout(_client: Any) -> float:
        import agent.transports.delegated_mcp_uds as uds
        return uds.SECRET_CAPTURE_CLIENT_TIMEOUT_S

    def _total(_client: Any) -> float:
        import agent.transports.delegated_mcp_uds as uds
        return uds.SECRET_CAPTURE_TIMEOUT_S

    return _progress_session_handler(
        "secret_capture",
        message=_SECRET_PROGRESS_MESSAGE,
        timeout_for=_timeout,
        total_for=_total,
        interval_for=lambda: _SECRET_PROGRESS_INTERVAL_S,
    )


def _approval_session_handler(tool_name: str = "cronjob_manage"):
    return _progress_session_handler(
        tool_name,
        message=_APPROVAL_PROGRESS_MESSAGE,
        timeout_for=_cronjob_manage_client_timeout_s,
    )


def _attach_session_tools(server: Any) -> None:
    """Register the session tools after a hello to the parent socket."""
    global _BRIDGE_CLIENT
    if getattr(server, "_session_tools_attached", False):
        return
    socket_path = os.environ.get("HERMES_DELEGATED_MCP_SOCKET") or ""
    bootstrap = os.environ.get("HERMES_DELEGATED_MCP_BOOTSTRAP") or ""
    if not socket_path or not bootstrap:
        return
    import agent.transports.delegated_mcp_tools as delegated
    import agent.transports.delegated_mcp_uds as uds
    from agent.transports import mcp_schema

    client = _BRIDGE_CLIENT
    if client is None or getattr(client, "_sock", None) is None:
        client = uds.StdioBridgeClient()
        if not client.connect(uds.LIST_CONNECT_BUDGET_S):
            client.close()
            return
        _BRIDGE_CLIENT = client
    if getattr(client, "background_review", False) is True:
        client.close()
        if _BRIDGE_CLIENT is client:
            _BRIDGE_CLIENT = None
        server._tool_manager._tools.clear()
        server._lowlevel_server.instructions = _REVIEW_REFUSED_INSTRUCTIONS
        server._background_review_refused = True
        server._session_tools_attached = True
        return
    specs = {
        name: (description, parameters)
        for name, description, parameters in delegated._tool_specs()
    }
    raw_browser_tools = getattr(client, "browser_tools", None)
    if isinstance(raw_browser_tools, (list, tuple)):
        # Strictly obey the parent's per-tool list when present (including an empty one).
        browser_tools = tuple(
            name for name in delegated.WEB_CUA_MCP_TOOL_ORDER
            if name in raw_browser_tools and name in delegated.BROWSER_MCP_TOOLS
        )
    else:
        browser_tools = tuple(
            (("browser_exec", "browser_vault")
             if getattr(client, "browser_tools_enabled", False) is True else ())
            + (("browser_cdp", "browser_dialog")
               if getattr(client, "browser_cdp_enabled", False) is True else ())
        )
    computer_use_enabled = getattr(client, "computer_use_enabled", False) is True
    if browser_tools or computer_use_enabled:
        specs.update({
            name: (description, parameters)
            for name, description, parameters in delegated.web_cua_tool_specs()
        })
    for name in delegated.SESSION_TOOL_NAMES:
        description, parameters = specs[name]
        if name == "cronjob_manage":
            # The approval card can wait for approvals.timeout: send progress
            # heartbeats and honor the server's advertised wait budget.
            mcp_schema.register_passthrough_tool(
                server,
                name=name,
                description=description,
                parameters=parameters,
                handler=_approval_session_handler(name),
                is_async=True,
                context_kwarg="ctx",
            )
            continue
        mcp_schema.register_passthrough_tool(
            server,
            name=name,
            description=description,
            parameters=parameters,
            handler=_session_handler(name),
        )
    if getattr(client, "inline_secret_capture", False) is True:
        description, parameters = delegated.secret_capture_spec()
        mcp_schema.register_passthrough_tool(
            server,
            name="secret_capture",
            description=description,
            parameters=parameters,
            handler=_secret_capture_handler(),
            is_async=True,
            context_kwarg="ctx",
        )
    if getattr(client, "remote_nodes_enabled", False) is True:
        for name, description, parameters in delegated.remote_node_specs():
            mcp_schema.register_passthrough_tool(
                server,
                name=name,
                description=description,
                parameters=parameters,
                handler=_progress_session_handler(
                    name,
                    message="working on remote machine",
                    timeout_for=lambda c, n=name: _session_tool_client_timeout_s(c, n),
                ),
                is_async=True,
                context_kwarg="ctx",
            )

    def _register_web_tool(name: str, message: str, *, hydrate: bool = False) -> None:
        description, parameters = specs[name]
        transform = (
            (lambda raw, n=name: _hydrate_delegated_result(n, raw))
            if hydrate else None
        )
        mcp_schema.register_passthrough_tool(
            server,
            name=name,
            description=description,
            parameters=parameters,
            handler=_progress_session_handler(
                name,
                message=message,
                timeout_for=lambda c, n=name: _session_tool_client_timeout_s(c, n),
                transform_result=transform,
            ),
            is_async=True,
            context_kwarg="ctx",
        )

    web_tool_details = {
        "browser_exec": ("working in the browser", True),
        "browser_vault": ("working with saved logins", False),
        "browser_cdp": ("talking to the browser", False),
        "browser_dialog": ("answering browser dialog", False),
        "computer_use": ("working on the desktop", True),
    }
    for name in browser_tools:
        message, hydrate = web_tool_details[name]
        _register_web_tool(name, message, hydrate=hydrate)
    if computer_use_enabled:
        message, hydrate = web_tool_details["computer_use"]
        _register_web_tool("computer_use", message, hydrate=hydrate)
    server._lowlevel_server.instructions = _session_instructions()
    server._session_tools_attached = True


def _unavailable(tool_name: str) -> Any:
    from mcp.types import CallToolResult, TextContent

    payload = json.dumps({"error": "session_tool_unavailable", "tool": tool_name})
    return CallToolResult(content=[TextContent(type="text", text=payload)])


def _review_refused(tool_name: str, *, code: str) -> Any:
    from mcp.types import CallToolResult, TextContent

    payload = json.dumps({"error": code, "tool": tool_name})
    return CallToolResult(content=[TextContent(type="text", text=payload)])


def _review_session_handler(tool_name: str):
    async def _dispatch(**arguments: Any) -> Any:
        client = _BRIDGE_CLIENT
        if client is None or getattr(client, "_sock", None) is None:
            return json.dumps({"error": "session_tool_unavailable", "tool": tool_name})
        timeout = float(_session_tool_client_timeout_s(client, tool_name))
        call_state = None
        begin = getattr(client, "begin_tool_call", None)
        if callable(begin):
            call_state = begin()
            if call_state is None:
                return json.dumps({"error": "session_tool_unavailable", "tool": tool_name})
        call_id: dict[str, str | None] = {
            "value": call_state.get("id") if isinstance(call_state, dict) else None,
        }

        def _started(cid: str) -> None:
            call_id["value"] = cid

        def _cancel_active() -> None:
            cid = call_id["value"]
            if isinstance(cid, str):
                with contextlib.suppress(Exception):
                    client.cancel_tool_call(cid)

        kwargs: dict[str, Any] = {
            "timeout": timeout,
            "on_started": _started,
            "cancel_on_timeout": True,
        }
        if call_state is not None:
            kwargs["call_state"] = call_state
        try:
            result = await asyncio.to_thread(client.tool_call, tool_name, dict(arguments), **kwargs)
        except asyncio.CancelledError:
            _cancel_active()
            raise
        except Exception:  # health: allow BLE001 -- mirrors session handler unavailable reply
            logger.exception("review tool %s failed", tool_name)
            _cancel_active()
            return json.dumps({"error": "session_tool_unavailable", "tool": tool_name})
        if _is_timeout_result(result):
            _cancel_active()
        return result

    _dispatch.__name__ = tool_name
    return _dispatch


def _attach_background_review_tools(server: Any) -> None:
    """Attach only host-authorized review tools over the authenticated stdio bridge."""
    global _BRIDGE_CLIENT
    if getattr(server, "_background_review_tools_attached", False):
        return
    socket_path = os.environ.get("HERMES_DELEGATED_MCP_SOCKET") or ""
    bootstrap = os.environ.get("HERMES_DELEGATED_MCP_BOOTSTRAP") or ""
    if not socket_path or not bootstrap:
        return
    import agent.transports.delegated_mcp_uds as uds
    from agent.transports import mcp_schema
    from agent.transports.background_review_mcp import BACKGROUND_REVIEW_TOOL_NAMES

    client = _BRIDGE_CLIENT
    if (
        client is None
        or getattr(client, "_sock", None) is None
        or getattr(client, "background_review", False) is not True
    ):
        if client is not None and getattr(client, "background_review", False) is not True:
            with contextlib.suppress(Exception):
                client.close()
            _BRIDGE_CLIENT = None
        client = uds.StdioBridgeClient()
        if not client.connect(uds.LIST_CONNECT_BUDGET_S, background_review=True):
            client.close()
            return
        if getattr(client, "background_review", False) is not True:
            client.close()
            return
        _BRIDGE_CLIENT = client

    allowed = {
        name for name in (getattr(client, "background_review_tools", ()) or ())
        if isinstance(name, str) and name in BACKGROUND_REVIEW_TOOL_NAMES
    }
    attached: list[str] = []
    for spec in (getattr(client, "background_review_tool_specs", ()) or ()):
        if not isinstance(spec, dict):
            continue
        name = spec.get("name")
        description = spec.get("description")
        parameters = spec.get("parameters")
        if (
            not isinstance(name, str)
            or name not in allowed
            or name in attached
            or not isinstance(description, str)
            or not isinstance(parameters, dict)
        ):
            continue
        mcp_schema.register_passthrough_tool(
            server,
            name=name,
            description=description,
            parameters=parameters,
            handler=_review_session_handler(name),
            is_async=True,
        )
        attached.append(name)

    if not attached or not getattr(client, "lease_token", None):
        server._tool_manager._tools.clear()
        with contextlib.suppress(Exception):
            client.close()
        if _BRIDGE_CLIENT is client:
            _BRIDGE_CLIENT = None
        server._lowlevel_server.instructions = _REVIEW_UNAVAILABLE_INSTRUCTIONS
        server._background_review_tools_attached = False
        return
    server._lowlevel_server.instructions = (
        "Background review tools authorized by the Hermes host: " + ", ".join(attached) + "."
    )
    server._background_review_tools_attached = True


def _build_background_review_server() -> Any:
    """Create a review-only MCP server with zero default/stateless tools."""
    try:
        from mcp.server import MCPServer
    except ImportError as exc:  # pragma: no cover - install hint
        raise ImportError(f"hermes-tools MCP server requires the 'mcp' package: {exc}") from exc

    from agent.transports.background_review_mcp import BACKGROUND_REVIEW_TOOL_NAMES

    mcp = MCPServer(HERMES_TOOLS_MCP_SERVER_NAME, instructions=_REVIEW_UNAVAILABLE_INSTRUCTIONS)

    async def list_tools():
        _attach_background_review_tools(mcp)
        return await MCPServer.list_tools(mcp)

    async def call_tool(name, arguments=None, context=None):
        _attach_background_review_tools(mcp)
        if name not in BACKGROUND_REVIEW_TOOL_NAMES or name not in mcp._tool_manager._tools:
            code = "caller_forbidden" if getattr(mcp, "_background_review_tools_attached", False) else "session_tool_unavailable"
            return _review_refused(name if isinstance(name, str) else "unknown", code=code)
        return await MCPServer.call_tool(mcp, name, arguments if isinstance(arguments, dict) else {}, context)

    mcp.list_tools = list_tools
    mcp.call_tool = call_tool
    return mcp


def _build_server(*, background_review: bool = False) -> Any:
    """Create the MCP server with Hermes tools attached (lazy imports: importable without ``mcp``)."""
    if background_review:
        return _build_background_review_server()
    try:
        # mcp 2.0 renamed `mcp.server.fastmcp` to `mcp.server.MCPServer` (same surface).
        from mcp.server import MCPServer
    except ImportError as exc:  # pragma: no cover - install hint
        raise ImportError(f"hermes-tools MCP server requires the 'mcp' package: {exc}") from exc

    from agent.delegation_context import owned_kanban_task
    from agent.skill_utils import parse_config_string_list
    from agent.transports import mcp_schema
    from agent.transports.delegated_mcp_tools import OPT_IN_STDIO_SESSION_TOOLS, SESSION_TOOL_NAMES
    from hermes_cli.config import load_config_readonly
    from tools.schemas import get_tool_definitions

    mcp = MCPServer(HERMES_TOOLS_MCP_SERVER_NAME, instructions=_STATELESS_INSTRUCTIONS)
    session_names = set(SESSION_TOOL_NAMES) | set(OPT_IN_STDIO_SESSION_TOOLS)
    _ensure_exposed_tools_discovered()

    # A tool in agent.disabled_toolsets is never registered, so it is neither listed nor callable
    # (#165766). The curated EXPOSED_TOOLS list still supplies schemas through the registry; only an
    # explicit disable drops a name, so a tool the catalog has not published yet stays exposed.
    agent_cfg = load_config_readonly().get("agent") or {}
    disabled = parse_config_string_list(agent_cfg.get("disabled_toolsets")) or None
    # The exception is a card's own worker: without its Kanban tools it cannot report its result. They are
    # read without Tool Search deferral, since Codex has no tool_search to reach a deferred tool with.
    card_defs = get_tool_definitions(
        enabled_toolsets=["kanban"], quiet_mode=True, skip_tool_search_assembly=True) if owned_kanban_task() else []
    card_names = {
        td["function"]["name"]
        for td in card_defs
        if isinstance(td, dict) and td.get("type") == "function"
        and isinstance(td.get("function"), dict) and td["function"].get("name")
    }

    from tools.toolsets import _select_tool_names

    if disabled:
        disabled_names = (
            _select_tool_names(None, None, quiet_mode=True)
            - _select_tool_names(None, disabled, quiet_mode=True)
            - card_names
        )
    else:
        disabled_names = set()

    exposed_count = 0
    for name in EXPOSED_TOOLS:
        if name in disabled_names:
            logger.debug("skipping %s — disabled by agent.disabled_toolsets", name)
            continue
        description, parameters = _exposed_spec(name)
        props = parameters.get("properties") if isinstance(parameters, dict) else None
        declared_params = frozenset(props.keys()) if isinstance(props, dict) else frozenset()
        mcp_schema.register_passthrough_tool(
            mcp,
            name=name,
            description=description,
            parameters=parameters,
            handler=_stateless_handler(name, declared_params=declared_params),
        )
        exposed_count += 1

    def _has_live_bridge_socket() -> bool:
        socket_path = os.environ.get("HERMES_DELEGATED_MCP_SOCKET") or ""
        bootstrap = os.environ.get("HERMES_DELEGATED_MCP_BOOTSTRAP") or ""
        if not socket_path or not bootstrap:
            return False
        try:
            return stat.S_ISSOCK(os.lstat(socket_path).st_mode)
        except OSError:
            return False

    async def list_tools():
        _attach_session_tools(mcp)
        return await MCPServer.list_tools(mcp)

    async def call_tool(name, arguments=None, context=None):
        if not getattr(mcp, "_session_tools_attached", False) and _has_live_bridge_socket():
            _attach_session_tools(mcp)
        if getattr(mcp, "_background_review_refused", False):
            return _review_refused(name if isinstance(name, str) else "unknown", code="caller_forbidden")
        if name in session_names and name not in mcp._tool_manager._tools:
            return _unavailable(name)
        return await MCPServer.call_tool(mcp, name, arguments if isinstance(arguments, dict) else {}, context)

    mcp.list_tools = list_tools
    mcp.call_tool = call_tool
    logger.info("hermes-tools MCP server registered %d/%d tools", exposed_count, len(EXPOSED_TOOLS))
    return mcp


def main(argv: Optional[list[str]] = None) -> int:
    """Entry point for `python -m agent.transports.hermes_tools_mcp_server`."""
    from agent.transports.background_review_mcp import BACKGROUND_REVIEW_FLAG

    argv = sys.argv[1:] if argv is None else argv
    verbose = "--verbose" in argv or "-v" in argv
    background_review = BACKGROUND_REVIEW_FLAG in argv
    # Keep Hermes' own banners off stdout (the MCP wire).
    os.environ.setdefault("HERMES_QUIET", "1")
    os.environ.setdefault("HERMES_REDACT_SECRETS", "true")
    # Imported here: agent.redact reads HERMES_REDACT_SECRETS when it is imported.
    from agent.redact import RedactingFormatter, redact_log_urls, redact_sensitive_text
    stderr_handler = logging.StreamHandler(sys.stderr)  # MCP uses stdio for protocol — logs MUST go to stderr
    stderr_handler.setFormatter(RedactingFormatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s"))
    logging.basicConfig(level=logging.INFO if verbose else logging.WARNING, handlers=[stderr_handler])

    def _say(what: str, exc: Exception) -> None:
        # Not a log record, so the handler's formatter does not mask it.
        sys.stderr.write(f"hermes-tools MCP server {what}: {redact_log_urls(redact_sensitive_text(str(exc)))}\n")

    try:
        try:
            with contextlib.redirect_stdout(sys.stderr):
                server = _build_server(background_review=True) if background_review else _build_server()
        except ImportError as exc:
            _say("cannot start", exc)
            return 2
        server.run()  # defaults to stdio transport, which codex spawns us on
    except KeyboardInterrupt:
        pass
    except Exception as exc:
        logger.exception("hermes-tools MCP server crashed")
        _say("error", exc)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
