# LLD — Session-scoped Hermes MCP tools for delegated runtimes

- Slug: `delegated-mcp-tools`
- HLD: [hld.md](hld.md)
- Trial proof: [poc/poc.md](poc/poc.md)
- Tickets this LLD covers: Slice items DMT-1 through DMT-6 (tracked in external project tracker)
- Date: `2026-11-30`

Trial proof is frozen at `79/79` (`trial_1` 21/21, `trial_2` 21/21, `trial_3` 37/37, each `EXIT=0`) on mcp `2.3.0`. `docs/delegated-mcp-tools/poc/` is disposable evidence. Product code does not import it.

This LLD locks the broker, the delegated-turn envelope, JSON Schema pass-through, the local stdio Unix-socket bridge, opted-in Streamable HTTP, stock T3 carriage, and the eleven session-tool adapters. Slice 1 HTTP hardening, the existing 19 stdio tools, `register_delegated_runtime`, `T3HostConfig.local`, and `projects.db` → `trackedFolders` stay as they are.

---

## Paths / modules

Item ids map to branch names in [Land](#land). Build one item at a time. Later items may import earlier modules; they do not re-implement them.

### DMT-1 — Lease broker, shared adapter, schema registration

| File | Change |
| --- | --- |
| `agent/delegated_mcp_scope.py` *(new)* | Process-local lease broker. `DelegatedMcpLease`, `issue_lease`, `validate_lease`, `revoke_lease`, `purge_agent_leases`, `derive_caller_kind`. One lock. No disk row. |
| `agent/transports/mcp_schema.py` *(new)* | mcp 2.3.0 pass-through registration. Raw Hermes JSON Schema stored on `Tool.parameters`. `FuncMetadata.validate_arguments` against that schema. `ValidationError` → `ToolError`. |
| `agent/transports/delegated_mcp_tools.py` *(new)* | Canonical session-tool set, per-tool parameter allowlists, identity stripping, `caller_kind` gates, and thin adapters over existing Hermes handlers. Both fronts call this module. |
| `tests/agent/test_delegated_mcp_scope.py` *(new)* | Broker, `caller_kind` matrix, profile isolation, `contextvars` isolation, constant-time refusal, no disk residue. |
| `tests/agent/test_mcp_schema.py` *(new)* | Nested `properties` / `items` / `enum` / `required` round-trip and `ToolError` on missing-required and out-of-enum. Uses product code, not `poc/`. |
| `tests/agent/test_delegated_mcp_tools.py` *(new)* | Allowlists, spoof stripping, operator gates, `stage_write` return, 59s `ask` cap, secret refusal. |

`agent/delegated_runtime.py` does not gain a required field. `DelegatedRuntimeSpec.run_turn` keeps the signature it has today, including `turn_id`. Runtimes read the lease from the agent slot the envelope sets. An optional `lease_host_id: Callable[[Any], str] | None = None` is the only spec addition, and it is `None` for `codex_app_server`.

### DMT-2 — Turn envelope and narrow epilogue

| File | Change |
| --- | --- |
| `agent/conversation_loop.py` | `_delegated_runtime_turn` wraps `spec.run_turn(...)` in `try` / `finally`, issues and revokes the lease, and runs the narrow epilogue. |
| `agent/delegated_runtime.py` | Optional `lease_host_id` only, as above. `t3_delegated` sets it. `codex_app_server` leaves it `None`. |
| `tests/agent/test_delegated_runtime_envelope.py` *(new)* | Success, exception, interrupt, and fallback. Epilogue calls `post_llm_call`, drains delegate completions, and does not call `finalize_turn`. Fallback skips the epilogue and still revokes. |

### DMT-3 — Local stdio UDS bridge and Codex wiring

| File | Change |
| --- | --- |
| `agent/transports/delegated_mcp_uds.py` *(new)* | Parent listener, peer-uid check, bootstrap handshake, JSON-line frames, single bridge thread, per-agent dispatch lock, lease push/clear. |
| `agent/transports/hermes_tools_mcp_server.py` | Register the existing 19 tools through `mcp_schema` (stop using `_signature_from_schema` for `tools/list`). When the parent socket is reachable, also register the session tools. Update the instruction string to the surface actually registered. |
| `agent/transports/codex_app_server.py` | Extend the existing MCP-server-only env channel (`mcp_servers.hermes-tools.env.*`) with `HERMES_DELEGATED_MCP_SOCKET` and `HERMES_DELEGATED_MCP_BOOTSTRAP`. |
| `agent/codex_runtime.py` | Keep the Codex process environment, the harness shell, and the model prompt free of the socket path, the bootstrap secret, and the turn lease. No HTTP lease marker on this runtime. |
| `tests/agent/test_delegated_mcp_uds.py` *(new)* | Modes `0700` / `0600`, wrong secret, uid mismatch, lease rotation on one long-lived child, spoofed `session_id`, parent env hygiene, no gateway, watchdog timeout. |
| `tests/agent/test_hermes_tools_mcp_server.py` | Session tools absent when no parent answers. Existing 19 tools still listed. Nested schema on a session tool. Instruction string matches the registered set. |

### DMT-4 — Opted-in Streamable HTTP

| File | Change |
| --- | --- |
| `agent/transports/hermes_tools_http.py` | Token-record fields `local`, `allow_session_leases`, `session_allowed_tools`. `tools/list` filtering. Two-factor `tools/call`. Extended parameter whitelist. Audit redaction of `X-Hermes-Turn-Lease`. In-process broker hook. Standalone entry stays on the five Slice 1 tools. |
| `gateway/hermes_tools_http_lifecycle.py` | Start the HTTP server inside the gateway process and pass the in-process broker. Do not fork a worker pool that would split the lease table. |
| `tests/agent/test_hermes_tools_http.py` | Extend the Slice 1 suite. New cases live beside the existing 401 / 421 / 413 / allowlist tests and must keep those tests green. |

### DMT-5 — Stock T3 carriage and token CLI

| File | Change |
| --- | --- |
| `plugins/t3-provider/runtime.py` | Stop discarding `turn_id` (`del turn_id` in `_run_turn_async` goes away). Prepend the lease marker only under the fail-closed rule in [Stock T3 carriage](#stock-t3-carriage-fail-closed). |
| `plugins/t3-provider/cli.py` | `hermes t3 tools-token create`, new `update`, and `list`. Refuse `--allow-session-leases` unless the host is local. |
| `plugins/t3-provider/config.py` | No new `config.yaml` key. Export the code constant `LEASE_AWARE_INSTANCE_IDS` (or re-export it from `runtime.py`). CLI calls `is_local_t3_target`. |
| `plugins/t3-provider/assets/acp_mcp_shim.py` | Per-process `127.0.0.1` proxy, `session/new` / `load` / `resume` rewrite, `session/prompt` strip, header injection, lease clear. |
| `plugins/t3-provider/assets/hermes-mcp-ext.ts` | `jsonSchemaToTypeBox` `enum` branch. Input hook strips the marker and sets `X-Hermes-Turn-Lease`. |
| `plugins/t3-provider/tests/test_runtime.py` | Marker injected only for lease-aware local opted-in hosts. `turn_id` survives. Remote and non-shim hosts receive the original text. |
| `plugins/t3-provider/tests/test_cli.py` | Local flag accepted. Remote flag refused. `list` prints no hash and no token. |
| `plugins/t3-provider/tests/test_acp_mcp_shim.py` | Rewrite, strip, inject, clear, Host/peer rejection, upstream pinned to `HERMES_TOOLS_URL`. |
| `plugins/t3-provider/tests/test_hermes_mcp_ext.ts` *(new, run with `node`)* | `enum` union, optional integer `timeout`, marker stripped, header set, token absent from thrown errors. |

### DMT-6 — Operator doc and non-regression notes

| File | Change |
| --- | --- |
| `docs/delegated-mcp-tools/usage.md` *(new)* | How an operator opts in a local host, what a remote peer still sees, and that Codex uses the local socket with no extra flag. |
| `docs/t3-provider/usage.md` | One cross-link to `docs/delegated-mcp-tools/usage.md`. No change to Slice 1 pairing steps. |

Module contracts live in the docstrings of the four new Python modules. Those docstrings name the fail-closed rules (identity source, `caller_kind` set, marker rule). They do not restate this LLD.

---

## Behavior

### Lease broker (`agent/delegated_mcp_scope.py`)

Process-local memory. One `threading.Lock`. No SQLite row, no token file, no log of the token.

```python
CALLER_KINDS = frozenset({"operator", "subagent", "fork", "cron", "oneshot"})

@dataclass
class DelegatedMcpLease:
    token: str                      # secrets.token_urlsafe(32); 256-bit
    agent_ref: weakref.ReferenceType
    context: contextvars.Context    # contextvars.copy_context() at issue, on the turn thread
    home_key: str                   # hermes_home_key() at issue
    session_id: str                 # agent.session_id, possibly empty
    turn_id: str                    # loop turn id; compared to the agent's current turn
    project: str | None
    cwd: str | None
    caller_kind: str                # member of CALLER_KINDS
    host_id: str                    # "stdio" or a T3 host id
    issued_at: float                # time.monotonic(); informational, not a TTL
```

There is no `LEASE_TTL_SECONDS`. A lease is multi-use until `revoke_lease`, until `purge_agent_leases` for that agent, or until the weakref dies and the next broker touch drops it. The lease stores bindings. It does not store the prompt, the transcript, the Bearer, or tool arguments.

```python
def issue_lease(
    agent: Any,
    *,
    turn_id: str,
    host_id: str,
    project: str | None = None,
    cwd: str | None = None,
) -> DelegatedMcpLease: ...

def validate_lease(
    token: str,
    *,
    expected_host_id: str,
    expected_home_key: str | None = None,
) -> DelegatedMcpLease: ...

def revoke_lease(token: str) -> None: ...

def purge_agent_leases(agent: Any) -> None: ...

def derive_caller_kind(agent: Any) -> str: ...
```

`validate_lease` returns the lease or raises `DelegatedMcpLeaseError`. The exception has a stable public `code` (`lease_rejected`) and a public message that contains neither the token nor the internal reason. Internal reasons are logged as `unknown_token`, `other_profile`, `other_host`, `parent_gone`, `turn_moved_on`. The log line carries tool name (when the caller has one), `host_id`, `session_id`, outcome, and a correlation id of the first 8 hex chars of `sha256(token)`. It never carries the token, the Bearer, tool arguments, or a rejected secret value.

`validate_lease` does not pop and does not revoke. A refusal leaves the lease in the table, except `parent_gone`, which drops that row.

Checks, in order, all under the lock for the lookup and then on a snapshot:

1. `token` is a `str`, length ≤ 128, and present in the table. Otherwise `unknown_token`. Compare the stored token to the presented token with `hmac.compare_digest` before accepting the row.
2. `expected_home_key` defaults to `hermes_home_key()` of the validating thread when the argument is `None`. Mismatch → `other_profile`, lease left unspent.
3. `expected_host_id` must equal `lease.host_id`. Mismatch → `other_host`, lease left unspent.
4. `agent_ref()` is `None` → `parent_gone`, drop the row.
5. `getattr(agent, "_current_turn_id", None) != lease.turn_id` → `turn_moved_on`. The row stays until revoke or purge, and every later call fails closed. Skipping `finally` still fails once the agent has moved on.

`issue_lease` runs on the turn thread. It calls `purge_agent_leases(agent)`, drops every row whose weakref is dead, copies the context, derives `caller_kind`, and inserts the row. `host_id` is required. The envelope passes it. Adapters do not.

`revoke_lease` is idempotent. Unknown tokens are a no-op. `purge_agent_leases` drops every row whose `agent_ref()` is that agent object.

**Stdio host id sentinel.** Stdio and `codex_app_server` leases use `host_id="stdio"`. HTTP leases use the T3 host id on the Bearer record. The sentinel is not `"local"`, because a T3 host alias may be `local` and a stdio lease must not satisfy that host's Bearer. `create_host_token` / `update` reject host id `stdio` as reserved.

**Execution rule.** Tool bodies run as `lease.context.copy().run(fn, ...)`. The captured `Context` is never entered directly: a `Context` entered on two threads raises. The copy is what `agent/side_question_lease.py` already does. Profile and secret scope are the turn's. Dispatch does not leak those context vars onto the calling driver thread (Trial 2).

#### `caller_kind`

Closed set: `operator`, `subagent`, `fork`, `cron`, `oneshot`. The model, the MCP client, and turn metadata cannot set it. `derive_caller_kind` reads agent attributes and the same probes `plugins/session-roles/tool.py` `require_operator` uses (`in_delegated_child`, `fork_origin`, `current_cron_execution`, `turn_origin`, `session_source`, and the session record). First match wins, most restricted first:

| Kind | Predicate (any one is enough) |
| --- | --- |
| `subagent` | `int(getattr(agent, "_delegate_depth", 0) or 0) > 0` (this is `side_question_lease.is_unattended_turn`'s depth clause). Context `in_delegated_child()` is true. Session record `source == "subagent"`, or `lineage_kind` is `SessionLineageKind.DELEGATE`, or `model_config["_delegate_from"]` is set. |
| `fork` | `getattr(agent, "_persist_disabled", False)` is true (`is_unattended_turn`). Context `fork_origin()` is truthy. |
| `cron` | `getattr(agent, "platform", None) == "cron"` (`is_unattended_turn`). Context `current_cron_execution()` is not `None`. Session record `source == "cron"`. |
| `oneshot` | `getattr(agent, "_oneshot_session", None) is True`. Context `turn_origin()` is not `None`. Session `source` is one of `oneshot`, `kanban`, `tool`, `a2a`, `webhook` (the rest of `require_operator`'s blocked sources). Session `chat_type` is outside `{None, "", "dm", "private"}`. `session_id` is missing or blank. Any probe raises. |
| `operator` | None of the above, and `session_id` is a non-empty string, and every probe returned cleanly. |

`kanban`, `tool`, `a2a`, and `webhook` are not members of the closed set. They land in `oneshot`, which is refused by every operator gate. An uncertain probe is `oneshot`, matching `require_operator` treating a failed record read as blocked. `derive_caller_kind` never returns a value outside `CALLER_KINDS`.

### Delegated turn envelope (`agent/conversation_loop.py`)

`_delegated_runtime_turn` is the only choke point. Today it calls `spec.run_turn(...)` and returns the dict, and on fallback it writes `s.api_call_count` and returns `None`. `turn_id` is already `s.turn_id`.

```python
def _delegated_runtime_turn(agent, s, spec):
    lease = None
    try:
        host_id = "stdio"
        if spec.lease_host_id is not None:
            host_id = spec.lease_host_id(agent)  # T3 route host, no socket
        lease = issue_lease(
            agent,
            turn_id=str(s.turn_id),
            host_id=host_id,
            project=_turn_project(agent),
            cwd=_turn_cwd(agent),
        )
        agent._delegated_mcp_lease = lease
        _notify_stdio_lease_set(agent, lease)  # no-op when no child is connected
        delegated_result = spec.run_turn(
            agent,
            user_message=s.user_message,
            original_user_message=s.original_user_message,
            messages=s.messages,
            effective_task_id=s.effective_task_id,
            should_review_memory=s._should_review_memory,
            turn_id=s.turn_id,
        )
        activate = spec.activate_fallback
        if activate is not None and activate(agent, delegated_result):
            s.api_call_count = int(delegated_result.get("api_calls") or 0)
            s.active_system_prompt = _sync_failover_system_message(
                agent, None, s.active_system_prompt,
            )
            return None  # generic loop will finalize_turn; epilogue skipped
        _delegated_epilogue(agent, s, delegated_result)
        return delegated_result
    finally:
        agent._delegated_mcp_lease = None
        if lease is not None:
            _notify_stdio_lease_clear(agent, lease)
            revoke_lease(lease.token)
```

`finally` runs on success, on exception, on interrupt (whether `run_turn` raises or returns), and on fallback. Fallback does not inherit the lease. The generic loop's later `finalize_turn` is the one `post_llm_call` for that retry.

`_notify_stdio_lease_set` / `_notify_stdio_lease_clear` enqueue a frame on the UDS writer. They do not wait for a tool call and they do not join the bridge thread. A full queue drops the push and session tools fail closed for that turn; the turn itself continues.

**What counts as the epilogue path.** `run_turn` returned a dict and fallback did not activate. That includes a dict with `interrupted=True`, because that turn will not enter the generic loop and will not reach `finalize_turn`. An exception skips the epilogue. Fallback skips the epilogue.

**Narrow epilogue** (`_delegated_epilogue`):

1. Do not call `finalize_turn`. Do not persist a second assistant transcript. Do not run compression, background review, or `issue_side_question_token`.
2. When `agent._persist_disabled` is false, call the existing `post_llm_call` hook through the same safe wrapper `agent/turn_finalizer.py` uses (`_invoke_hook_safely`). Keyword arguments match `_apply_output_hooks`: `session_id=agent.session_id`, `task_id=s.effective_task_id`, `turn_id=s.turn_id`, `user_message=s.original_user_message`, `assistant_response=delegated_result.get("final_response")`, `conversation_history=list(delegated_result.get("messages") or s.messages)`, `model=agent.model`, `platform=getattr(agent, "platform", None)`, `side_question_token=None`, `review_signals=None`. This is what `plugins/intercom/replies.py` `on_post_llm_call` needs. A detached fork (`_persist_disabled`) skips the hook, matching the finalizer.
3. Drain `delegate_task` completions for this parent that are still undelivered. Extract the drain the generic turn already uses at the end of a turn so both paths share it. The helper is synchronous, takes `agent` and `turn_id`, does not wait on running children, does not start a model call, and is safe when nothing is pending. Completions that the harness already absorbed through its steer/dispatch intake during `run_turn` stay delivered once. Completions that arrive as the turn returns are marked delivered here so the next generic turn does not deliver them twice. They surface through the existing pending-input / notification path, not through `finalize_turn`.
4. Hook and drain errors are logged and swallowed, same as `_invoke_hook_safely`. They must not skip `finally`.

`plugins/t3-provider/runtime.py` keeps `turn_id` on `_run_turn_async`. The parameter is how the runtime checks `agent._delegated_mcp_lease.turn_id` before it writes a marker. The marker carries the token only. Bindings stay in the broker.

The lease token is not inserted into `messages` or into the harness prompt except for the stock-T3 marker rule below, which a stripper removes before the model sees the text.

### Schema pass-through (mcp 2.3.0)

Trial 1 locked this. `Tool.from_function` on a flat signature drops nested keywords. Product registration does not use it, and it does not use `_signature_from_schema`, for the 19 stdio tools or for session tools.

`agent/transports/mcp_schema.py` exposes one function:

```python
def register_passthrough_tool(server, *, name: str, description: str,
                              parameters: dict, handler: Callable[..., str]) -> None:
    """Put `parameters` on Tool.parameters unchanged."""
```

Contract on mcp 2.3.0:

- `Tool.parameters` is the Hermes JSON Schema object (`type`, `properties`, `items`, `enum`, `required`, `additionalProperties`, nested objects). `list_tools` copies that object to `inputSchema`. A deep copy is allowed only if it compares equal.
- The call path validates with `FuncMetadata.validate_arguments` against that raw schema.
- `jsonschema.ValidationError` and the SDK `ValidationError` become `mcp` `ToolError`. The `ToolError` text names the schema path. It does not echo a value that `session_question_resolve` / `withdraw` would treat as a secret, and it does not echo credentials.
- Integers stay integers. `enum` stays `enum`.
- `_signature_from_schema` remains in `hermes_tools_mcp_server.py` only until DMT-3 deletes its call. After DMT-3 nothing on the register path calls it. HTTP registration in `hermes_tools_http.py` switches to the same helper so the five Slice 1 tools and the session tools share one builder.

`acp_mcp_shim.py` forwards the listed schema. It does not rebuild a flat signature.

#### `hermes-mcp-ext.ts` `jsonSchemaToTypeBox`

Handle `enum` before the `string` / `integer` / `number` / `boolean` branches. Recurse into object `properties` and array `items` as the file already does. Non-required properties stay wrapped in `Type.Optional`, so optional `intercom.timeout` stays an optional integer.

```typescript
if (Array.isArray(schema.enum) && schema.enum.length > 0) {
  const primitive = schema.enum.every((v) =>
    v === null || ["string", "number", "boolean"].includes(typeof v));
  if (primitive && typeof Type?.Union === "function" && typeof Type?.Literal === "function") {
    return Type.Union(schema.enum.map((v) => Type.Literal(v)));
  }
  if (typeof Type?.String === "function") {
    return Type.String({ description: schema.description, enum: schema.enum });
  }
}
```

`secret_kind` (`""`, `"secret_env"`, `"secret_file"`) becomes `Type.Union` of `Type.Literal`. The legacy converter that drops `enum` is not the product path. When `Union` or `Literal` is missing, `Type.String({ enum })` still keeps the allowed values.

### Local stdio UDS bridge

Parent-listened Unix socket. Loopback TCP is not this front. Linux uses `SO_PEERCRED`. macOS uses `getpeereid` (`socket.getpeereid`). Both require the peer uid to equal `os.geteuid()` of the Hermes process. A mismatch closes the socket with no dispatch. Platforms without peer credentials are out of scope for session tools: the server omits them from `tools/list` and refuses the call. Do not stand up a `127.0.0.1` substitute in this slice. The Streamable HTTP server is a different process path and is not a fallback for a missing peer credential.

**Filesystem.**

- Directory `<HERMES_HOME>/run/delegated-mcp/`, mode `0700`, created by this listener. If the directory already exists and is group- or world-accessible, do not listen and do not chmod a directory the process did not create. Session tools stay off.
- Socket `<HERMES_HOME>/run/delegated-mcp/bridge.sock`, inode mode `0600`, bound then `chmod`. The path is not under the workspace the harness edits.
- One listener per Hermes process (gateway or standalone CLI). Profile isolation is the lease `home_key`, not a second socket.
- The socket stays up across turns. `finally` sends `lease_clear`. It unlinks the inode only when the process is stopping or the last listener ref drops (no connected child and no in-flight delegated turn). A crash may leave the inode; the next start unlinks a stale socket before bind.

**Environment.** Only the MCP server process receives:

| Variable | Value |
| --- | --- |
| `HERMES_DELEGATED_MCP_SOCKET` | Absolute socket path |
| `HERMES_DELEGATED_MCP_BOOTSTRAP` | Process-scoped `secrets.token_urlsafe(32)` generated once at listen, never written to disk |

`codex_app_server.py` passes those through the existing `-c mcp_servers.hermes-tools.env.*` channel so they exist in the MCP server environment. They are not exported into the Codex/harness process environment and they are not written into the prompt. A one-shot MCP spawn may also receive `HERMES_DELEGATED_MCP_LEASE` in that same MCP-server-only env when a turn is already active. The long-lived Codex child does not. The parent still revokes in `finally`. The HTTP Bearer never goes in this env.

**Handshake and frames.** UTF-8 JSON, one object per line, `\n` delimited. Max frame size 1 MiB. A larger frame closes the connection with `frame_too_large` and no dispatch.

| `type` | Direction | Fields |
| --- | --- | --- |
| `hello` | child → parent | `bootstrap` (secret), `pid` (informational) |
| `hello_ok` | parent → child | `server_id` (short random id, not the secret) |
| `lease_set` | parent → child | `lease` (token) |
| `lease_clear` | parent → child | `lease` (token) |
| `tool_call` | child → parent | `id`, `name`, `arguments` |
| `tool_result` | parent → child | `id`, `ok`, `text` |
| `error` | parent → child | `id` or null, `code`, `message` |

The first frame must be `hello`. The parent compares `bootstrap` with `hmac.compare_digest`. A wrong secret sends `error` / `bootstrap_rejected` and closes. No tool runs before `hello_ok`.

The child keeps one in-memory token. `lease_set` replaces it. `lease_clear` drops it only when the token matches, so a late clear of turn 1 cannot wipe turn 2's `lease_set` (Trial 2: same long-lived child, stale replay fails, the next lease works). Session-scoped `tools/call` attaches that in-memory token. After clear, a session call fails closed.

**Threads.**

- The listener accept loop is not the turn coroutine and is not the gateway asyncio loop.
- One bridge thread, named `delegated-mcp-bridge`, runs every session-tool body for this process's stdio front, one call at a time.
- Each accepted connection has a reader thread and a writer lock. `lease_set` / `lease_clear` from the turn thread are enqueued (queue max 16, non-blocking). The turn thread never reads the socket and never waits for `tool_result`.
- A watchdog returns `tool_result` `ok=false` / `tool_timeout` to the child 60 seconds after the call is accepted (`DEFAULT_CALL_TIMEOUT_S`). The watchdog does not need the tool body to return. That is what stops a tool that waits on the turn coroutine from pinning the MCP client. The turn coroutine never waits for the bridge.
- Gateway question SSE/WS uses the loop's thread-safe schedule (`call_soon_threadsafe` or the existing publisher). The bridge does not call `Future.result()` on a coroutine that is running on the turn.

**Same-agent lock.** `agent._delegated_mcp_dispatch_lock` is a non-reentrant `threading.Lock`. The bridge holds it for the tool body of that agent. HTTP workers hold the same lock, so stdio and HTTP cannot re-enter `_todo_store` or `_dispatch_delegate_task` for one agent. Two different agents may overlap (Trial 3 overlapped `todo_list` on two leases). Adapters must not call another session tool on the same agent while holding the lock. `delegate_task` is invoked through `_dispatch_delegate_task` and must not wait on the parent turn coroutine. Top-level delegation already returns when the dispatcher returns (background for depth 0). The 60s watchdog covers a body that blocks on the parent anyway.

**Stateless tools.** The existing 19 names in `EXPOSED_TOOLS`, including kanban's env gate, still call `handle_function_call` inside the MCP subprocess. They do not need the socket. A server whose socket env is missing, whose `hello` fails, or whose parent is down omits session tools from `tools/list` and returns `session_tool_unavailable` for those names. The 19 tools stay listed and callable. `tools/list` may retry the connect on the next list. It uses a 1 second connect budget and does not block a tool call of a stateless tool.

**Instruction string.** When session tools are registered, the stdio instructions name the real session surface and state that file and shell work stays on the harness. When they are not registered, the instructions must not claim delegation or memory. The current string claims both while `EXPOSED_TOOLS` lacks them; DMT-3 corrects it.

**Identity on the bridge.** The accepted connection is bound to the agent that owns the listener (one Hermes process, lease selects the agent). `validate_lease(..., expected_host_id="stdio")` runs before the adapter. A `session_id` inside `arguments` is not the session.

**Standalone CLI.** The same listener starts inside the CLI process. No gateway process is required (Trial 2, `gateway=none`). Question tools write the store and skip SSE/WS when no gateway publisher is attached.

### Opted-in Streamable HTTP

Slice 1 stays: hashed Bearer full-scan, `Host` / `Origin` checks, literal-IP bind, `0600` store, directory `0700`, 1 MiB body, rate and concurrency caps, redacted audit, five read-only tools for every token that is not explicitly opted in. This slice adds fields and a second factor. It does not add a rate limiter.

#### Token record

`hermes-tools-tokens.json` remains `<HERMES_HOME>/plugin-data/t3-provider/hermes-tools-tokens.json`, mode `0600`. Existing keys `sha256`, `allowed_tools`, `created_at`, `revoked`, `revoked_at` stay. New keys:

| Field | Type | Meaning |
| --- | --- | --- |
| `local` | bool | Written only by `hermes t3 tools-token`. `True` only when `is_local_t3_target` is true for that host. |
| `allow_session_leases` | bool | Default `false`. Honored only when `local is True`. |
| `session_allowed_tools` | list of str | Subset of the eleven session names. When the flag is true and this key is omitted, the server uses the full session set. |

JSON booleans only. The string `"true"` is false. A missing key is false. `session_allowed_tools` that is not a list of strings is treated as empty (no session tools). Unknown names are ignored by the server. The CLI rejects them.

`allowed_tools` stays a subset of the five Slice 1 names (`skills_list`, `skill_view`, `web_search`, `web_extract`, `vision_analyze`). Session tools are not members of `allowed_tools`. Putting `memory` in `allowed_tools` does not expose it.

**Server fail-closed.** `allow_session_leases: true` is ignored when `local` is false or missing. A hand-edited remote record that forces the flag still lists and serves only Slice 1 (Trial 3). There is no `--local` CLI switch. `local` on the record is the result of `is_local_t3_target(host_alias, local_host_alias, base_url, explicit_local=T3HostConfig.local)`. A named remote peer is not local just because its URL is `127.0.0.1` (port forward). An unknown host is not local. Host id `stdio` is reserved and cannot be created.

**CLI** (`plugins/t3-provider/cli.py`):

- `hermes t3 tools-token create <host-id> [--allow-session-leases] [--session-tools a,b,...]`
- `hermes t3 tools-token update <host-id> [--allow-session-leases | --no-allow-session-leases] [--session-tools a,b,...]`
- `hermes t3 tools-token list` prints `host_id`, `created_at`, `revoked`, `allowed_tools`, `local`, `allow_session_leases`, `session_allowed_tools`. It prints neither the hash nor the token.
- `create` still mints `secrets.token_urlsafe(32)`, stores SHA-256, emits plaintext once, and audits `token_create` without the token.
- `update` does not rotate the secret. It requires an active row. `--no-allow-session-leases` always works (rollback). `--allow-session-leases` exits non-zero with `session leases require a local host` and writes nothing when the host is not local.
- When the flag is set true and `--session-tools` is omitted, `session_allowed_tools` is the full eleven. When it is present, it must be a non-empty subset of those eleven.

#### `tools/list`

Bearer only. The lease does not exist yet at MCP setup. No `X-Hermes-Turn-Lease` is required, and a presented one is not logged.

| Caller | Listed tools |
| --- | --- |
| Opted-in local Bearer (`local is True`, `allow_session_leases is True`), broker attached | The token's Slice 1 subset, then the intersection of `session_allowed_tools` with the canonical eleven, in the order below |
| Remote, `local` false or missing, flag false, or flag true with `local` not true | The five Slice 1 tools (intersected with `allowed_tools`), same as today |
| `python -m agent.transports.hermes_tools_http` (no broker argument) | The five Slice 1 tools, even if the file says opted-in |

Canonical session order after the Slice 1 order: `intercom`, `memory`, `session_context`, `session_question_register`, `session_question_resolve`, `session_question_withdraw`, `session_search`, `delegate_task`, `session_role`, `cronjob_manage`, `todo_list`.

`gateway/hermes_tools_http_lifecycle.py` builds the server with the in-process broker. The standalone module entry does not. A second uvicorn worker process is not a supported deploy: the lease table is memory in the agent process. A call that arrives in a process with no broker fails closed as Slice 1 only.

HTTP server instructions for a non-opted-in token stay the current Slice 1 text. For an opted-in token, initialize (already Bearer-authenticated) may append one sentence: session tools are turn-leased, and file and shell work stays on the harness. Instructions never include a token.

#### `tools/call`

| Tool class | Auth |
| --- | --- |
| Slice 1 (`skills_list`, `skill_view`, `web_search`, `web_extract`, `vision_analyze`) | Valid Bearer. Lease header not required. Existing URL and parameter guards unchanged. |
| Session tool | Valid Bearer for an opted-in local token, tool in `session_allowed_tools`, and `validate_lease(header, expected_host_id=record.host_id)` success. |

Header name is exactly `X-Hermes-Turn-Lease`. Reject a header longer than 128 characters as `lease_rejected` without logging the value.

Public tool errors (HTTP 200 with a tool error, or a JSON-RPC error that is not 401):

| Situation | Code |
| --- | --- |
| Session tool, header missing | `lease_required` |
| Session tool, header present, `validate_lease` fails, or token not opted-in, or tool not in `session_allowed_tools` | `lease_rejected` |
| Bearer missing or unknown | Existing generic `401`, before the tool, unchanged |
| Unknown argument key | `invalid_arguments` (name the key, not the value) |
| Operator gate or cron gate | `caller_forbidden` |
| Resolve/withdraw raw value | `secret_refused` |

A session-lease failure with a valid Bearer does not increment the auth-failure throttle. It counts as a normal request against the existing per-token rate limit. 401 behavior for a bad Bearer is unchanged.

The audit record stays `{timestamp, source_ip, host_id, method, tool_name, arg_bytes, ok, status_code, duration_ms}` plus optional `correlation` (8 hex chars). It never contains the Authorization value, the lease header, tool arguments, or rejected secret values. Error strings are scrubbed of those values before they are logged or returned. Tests plant a canary in the header and assert it is absent from the audit file and the response body.

#### Parameter whitelist

Slice 1 map is unchanged:

| Tool | Allowed keys |
| --- | --- |
| `skills_list` | `category` |
| `skill_view` | `name`, `file_path` |
| `web_search` | `query`, `limit` |
| `web_extract` | `urls`, `char_limit` |
| `vision_analyze` | `image_url`, `question`, `region` |

Session tools use the allowlists in the next section. Unknown top-level keys are rejected (`invalid_arguments`), except the identity keys below, which are stripped and ignored so a spoof does not authorize and does not by itself fail the call (Trial 2 and Trial 3 ignore a model `session_id`).

Identity keys, stripped whenever they are not a documented target: `session_id`, `sender`, `caller_kind`, `host_id`, `profile`.

Targets that are kept:

- `intercom.to` is the recipient. `intercom.profile` is the other profile `scope.py` already addresses. Neither is the caller.
- `session_role.session_id` is the target session only for `action` `set` and `clear`. For every other action it is stripped.
- `session_search.session_id` is the scroll target only when `around_message_id` is present. Otherwise it is stripped. `session_search.profile` is always stripped.

Caller session, sender, profile home, project, cwd, `caller_kind`, and `host_id` come from the lease. The adapter overwrites handler `session_id` / `current_session_id` / `parent_agent` from the lease after stripping.

`vision_analyze` still accepts only `http`, `https`, and `data` URLs and still runs `async_is_safe_url`. `web_extract` still refuses private and tailnet targets. `skill_view` path guards are unchanged.

### Stock T3 carriage (fail-closed)

Stock T3 has no private side channel. The only carriage this slice allows is a one-line marker that a lease-aware stripper removes before the model sees the text:

```text
<!-- hermes-turn-lease:v1:<token> -->\n
```

`<token>` is the broker token (`token_urlsafe` alphabet). Nothing else is encoded. The host Bearer is not in the marker.

`plugins/t3-provider/runtime.py` may prepend that line to the `launchThread` text and to a turn-starting `dispatch_message` (`start_immediately`) only when every bullet below is true:

1. `is_local_t3_target` is true for this route (`T3HostConfig.local` or the configured local host alias). A named remote peer is false even when its base URL is loopback.
2. The token-store row for that `host_id` has `local is True` and `allow_session_leases is True`. Missing file, missing keys, or a non-bool → do not prepend.
3. `route.instance_id` is in the code frozenset `LEASE_AWARE_INSTANCE_IDS = frozenset({"antigravity-hermes", "grok-hermes", "omp-hermes"})`.
4. `agent._delegated_mcp_lease` is present and its `turn_id` equals this call's `turn_id` (the parameter `_run_turn_async` must keep).

Otherwise the text is unchanged. There is no `config.yaml` key and no CLI flag that opts a strip-free harness into the marker. Adding an instance id means shipping a stripper in the same change and editing the frozenset. `instance_map` does not inherit awareness: `antigravity` mapped to `some-other-id` does not match.

`steer_active` payloads are not prefixed. The stripper already holds the lease for the open prompt. A steer line must not put a fresh token into transcript text the shim will not see as `session/prompt`.

| Harness | How it is spawned | Marker | How the header is set |
| --- | --- | --- | --- |
| `codex_app_server` | Hermes Codex app-server, local stdio | Never | UDS `lease_set`. No HTTP header. |
| `antigravity-hermes`, `grok-hermes` | `acp_mcp_shim.py` | Prepended, then stripped | Shim's loopback proxy adds `Authorization: Bearer` and `X-Hermes-Turn-Lease` |
| `omp-hermes` | Pi / Oh My Pi with `hermes-mcp-ext.ts` | Prepended, then stripped by the extension input hook | Extension sets `X-Hermes-Turn-Lease` on `tools/call` |
| `codex-hermes`, `claude-hermes`, `opencode-hermes`, any other instance id | `token-wrapper.sh` and no lease-aware stripper | Never prepended | Cannot call session tools. Slice 1 Bearer tools still work. |
| Any instance on a remote or non-opted-in host | Any | Never prepended | Session tools absent from `tools/list` and rejected on call. |

A non-shim harness on an opted-in local host is fail-closed: the runtime does not inject, the model never sees a lease, and a session `tools/call` has no header so the server returns `lease_required` or `lease_rejected`. That is intentional. Silent injection into a prompt nobody strips is forbidden.

#### ACP shim (`plugins/t3-provider/assets/acp_mcp_shim.py`)

Existing invariants stay: absolute non-world-writable `HERMES_SHIM_REAL_BIN`, no exec recursion, `XAI_API_KEY` unset, malformed lines byte-exact, no `--agent`, no token logging, Bearer read from a `0600` `HERMES_TOOLS_TOKEN_FILE`.

Additions:

- On ACP start, bind a proxy to `127.0.0.1` and an ephemeral port. Refuse `0.0.0.0`, `::`, and non-loopback binds.
- Rewrite `session/new`, `session/load`, and `session/resume` `params.mcpServers` entry `hermes-tools` so its URL is `http://127.0.0.1:<port>/mcp`. The rewritten entry carries no Authorization header and no lease. Replace, do not duplicate.
- The proxy accepts a connection only when the peer is `127.0.0.1` and the `Host` header is `127.0.0.1` or `127.0.0.1:<port>`. Anything else is `421` and is not forwarded.
- Upstream is the configured `HERMES_TOOLS_URL` only. The child's URL, Host, and path are not the upstream. Forward only the MCP path (the path of `HERMES_TOOLS_URL`, default `/mcp`). Do not follow redirects to another host. Strip any client `Authorization` and `X-Hermes-Turn-Lease`, then set `Authorization: Bearer <file token>` and, when a lease is stored, `X-Hermes-Turn-Lease`. This proxy is not an open proxy.
- On `session/prompt`, parse the JSON. If the prompt text starts with the marker (first line), store the token in process memory for this ACP session and delete the marker line before forwarding to the child. The child prompt contains no lease string (Trial 3). Strip every occurrence of the marker, not only the first, so a repeated prefix cannot survive.
- If `session/prompt` is not valid JSON and the raw bytes contain `<!-- hermes-turn-lease:v1:`, do not forward those bytes to the child. Return an ACP error for that message. Other malformed lines stay byte-exact, as today.
- Clear the in-memory lease when the `session/prompt` response completes, on cancel, on child disconnect, and on shim exit. A later proxied call has no lease header until the next stripped prompt.
- The shim never writes the token to its log, to tool results, or to stderr.

#### Pi / Oh My Pi extension (`hermes-mcp-ext.ts`)

- `jsonSchemaToTypeBox` gains the `enum` branch above.
- An input hook (the extension's before-prompt / input event) strips the same marker from the user text before the model sees it, stores the token in module memory for this turn, and does not log it.
- Every proxied `tools/call` sends `Authorization: Bearer` from `HERMES_TOOLS_TOKEN` (Slice 1) and, when a token is stored, `X-Hermes-Turn-Lease`.
- Clear the stored token on turn end and on process exit.
- Tool errors and `console` output must not interpolate the token.
- With no marker, calls stay Bearer-only and Slice 1 tools keep working.

Codex app-server does not load this extension and does not load the shim. Its session tools are the UDS path only.

### Per-tool adapters (`agent/transports/delegated_mcp_tools.py`)

Adapters are thin. Business rules stay in the existing handlers. The adapter supplies lease identity, strips non-target identity fields, enforces `caller_kind` before the body, and runs the body inside `lease.context.copy().run(...)`. Handler `session_id` is the lease `session_id`. A client value never replaces it.

Public errors use the codes in the HTTP section. Stdio maps them to the same `ToolError` / JSON `{"error": "<code>", "tool": "<name>"}`. No error includes the lease, the Bearer, the bootstrap secret, an environment dump, or a raw secret value.

`HERMES_REDACT_SECRETS` stays set on the stdio server (`setdefault`, already there). HTTP tool errors pass the same redactor.

Timeouts sit under the 60s front cap. `intercom(action="ask")` uses 59 seconds so the receipt returns before the watchdog.

| Tool | Allowlist (top-level) | Identity | `caller_kind` | Wait | Gateway vs standalone CLI |
| --- | --- | --- | --- | --- | --- |
| `intercom` | `action`, `to`, `message`, `gist`, `delivery`, `key`, `within`, `profile`, `reply`, `include_runs`, `query`, `limit`, `timeout`, `request_id` | Sender is lease `session_id`. `to` and `profile` are targets and go through `plugins/intercom/scope.py`, which may still refuse. Client `session_id` stripped. | Any live lease | `list` / `send` / `reply` return with the handler. `ask` waits at most 59s on the bridge/worker, not on the turn coroutine. Stock `replies.ask` (default 600s, max 3600s) is not what MCP calls. On budget expiry return a pending receipt and leave the question open. | Same 59s budget. Reply delivery is the epilogue `post_llm_call`, or the next turn if the answer arrives after the harness returns. |
| `memory` | `target`, `operations`, plus compat `action`, `content`, `old_text`, `new_text` | Profile is `home_key`. Client `session_id` stripped. | Any live lease | Writes call `tools/write_approval.py` `stage_write()` and return that receipt. The adapter does not poll. | Same. Approval UI is the existing one. |
| `session_context` | `sections`, `max_bytes` | Lease metadata plus existing loaders | Any live lease. Read-only. | Returns immediately | Same bytes. No live push. |
| `session_question_register` | `questions` | Lease `session_id`. Nested item schema unchanged. | Any live lease | Returns immediately | Gateway: existing question SSE/WS. CLI: store only. |
| `session_question_resolve` | `question_id`, `source` | Lease `session_id` | Any live lease | Returns immediately | Same split as register |
| `session_question_withdraw` | `question_id`, `source` | Lease `session_id` | Any live lease | Returns immediately | Same split as register |
| `session_search` | `query`, `limit`, `sort`, `detail`, `after`, `before`, `exclude_session_ids`, `session_id`, `around_message_id`, `window`, `role_filter` | Profile is the lease profile. `profile` stripped. `session_id` kept only with `around_message_id`. | Any live lease. Read-only. | Returns immediately | Same. FTS5 index is the existing one. |
| `delegate_task` | `tasks`, `action`, `subagent_id`, `message`, plus compat `goal`, `context`, `images`, `max_iterations`, `output_schema`, `role` | `parent_agent` is the lease agent. Hidden task fields `acp_command` and `acp_args` are stripped before dispatch. | Any live lease. Depth, `DELEGATE_BLOCKED_TOOLS`, and the delegation model stay inside `_dispatch_delegate_task`. | Returns when the dispatcher returns. | Completion during `run_turn` uses the runtime steer/dispatch intake. Completion at return is the epilogue drain. |
| `session_role` | `action`, `name`, `content`, `session_id`, `title`, `cwd`, `model`, `provider`, `icon`, `icon_hint`, `auto_icon` | Caller checked with `require_operator(lease.session_id)`. Argument `session_id` is the target only for `set` and `clear`. | `list` / `get`: any live lease. `write` / `set` / `clear` / `create_session`: `caller_kind == "operator"` before the body, then `require_operator`. | Returns immediately | Same. |
| `cronjob_manage` | Existing schema keys: `action`, `job_id`, `prompt`, `schedule`, `name`, `repeat`, `deliver`, `failure_deliver`, `skills`, `paused`, `paused_reason`, `pinned`, `catch_up`, `wrap_response`, `script`, `monitor`, `no_agent`, `context_from`, `continuity`, `enabled_toolsets`, `workdir`, `timezone`, `attach_to_session`. Not `model`, `provider`, or `base_url`. | `session_id` keyword to the handler is the lease session. Client `session_id` stripped. | `caller_kind == "operator"` and the front is local stdio or opted-in local HTTP. `subagent`, `fork`, `cron`, `oneshot`, remote, and non-opted-in are `caller_forbidden`. | Returns immediately | Same gate. Jobs are the existing persistent cron jobs. |
| `todo_list` | `todos`, `merge` | That agent's `_todo_store`. Client `session_id` stripped. | Any live lease for that agent | Returns immediately. Serialized per agent. | Same store. |

#### `intercom` ask receipt

Client `timeout` is clamped with `min(requested, 59)` when it is a positive integer. Otherwise the budget is 59. A request of `99999` still returns in under 60 seconds (Trial 3). The receipt is JSON:

```json
{"ok": true, "pending": true, "request_id": "<id>", "timeout_seconds": 59}
```

The question stays open. The adapter does not call the blocking stock wait.

#### `memory`

`target` enum stays `memory` | `user`, narrowed by the existing dynamic schema when a store is disabled. Nested `operations[]` keep `action` enum `add` | `patch` | `remove`, `content`, `old_text`, and `additionalProperties: false`. The MCP call returns at `stage_write`. It does not block on the human approval.

#### `session_context`

New read-only tool. No path argument.

```python
SESSION_CONTEXT_PARAMETERS = {
    "type": "object",
    "properties": {
        "sections": {
            "type": "array",
            "items": {
                "type": "string",
                "enum": ["identity", "soul", "memory", "user", "role", "workspace"],
            },
        },
        "max_bytes": {"type": "integer", "minimum": 256, "maximum": 65536},
    },
    "required": [],
}
```

- Omitted `sections` means all six.
- Default `max_bytes` is 16384. Values above 65536 fail `invalid_arguments`. The cap is UTF-8 bytes after redaction. Overflow sets `truncated: true` and cuts the byte string.
- `identity` returns `session_id`, `caller_kind`, `host_id`, `project`, `cwd`, `turn_id`. It does not return the token, the Bearer, or `HERMES_HOME`.
- `soul`, `memory`, `user`, and `role` come from the existing profile loaders (the same ones that read `SOUL.md`, `MEMORY.md`, `USER.md`, and the active session-role body). A loader failure yields `{"unavailable": true}` for that section and does not fail the others.
- `workspace` returns the lease `project` and `cwd`.
- The payload excludes the harness system prompt, the lease token, and the Bearer.
- Text passes the existing `HERMES_REDACT_SECRETS` redactor before it is returned.
- The tool does not write the harness prompt and does not write those files. Role writes stay on `session_role` under `require_operator`.
- Optional MCP resource `hermes://session/context` returns the same bytes under the same auth. `tools/list` clients can ignore it. HTTP lists the resource only for an opted-in local token with the broker attached. Remote tokens do not see it.

#### Session questions

`session_question_register` uses the existing schema from `plugins/session-questions`: `questions[]` with `question` required, `choices`, `multi_select`, `explanation`, `recommendation`, `choice_explanations`, `secret_kind` enum `"" | secret_env | secret_file`, `secret_facts` as public facts only, `idempotency_key`. Caps stay `clarify_question_base_v1()` `max_questions` and `max_choices`.

`session_question_resolve` and `session_question_withdraw` allow only `question_id` and `source`. Any other key whose value is not `None`, `""`, `[]`, or `{}` is `secret_refused`, matching `_carries_value`. The error does not echo the value. These tools do not accept a raw secret. Capture stays on the deferred clarify path.

#### `session_search`

Discovery and browse run in the lease profile only. A client `profile` cannot open another profile database. A client `session_id` without `around_message_id` does not widen the query. Scroll (`session_id` plus `around_message_id`) is the existing read-inside-one-session shape and still uses the lease profile's database.

#### `delegate_task` and `todo_list`

`delegate_task` calls `AIAgent._dispatch_delegate_task` on the lease's agent. The adapter does not grow a second policy. `todo_list` reads and writes that agent's `_todo_store` only. A lease for session A cannot see session B's todos (Trial 3).

#### `session_role` and `cronjob_manage`

The adapter checks `caller_kind == "operator"` before `handle_session_role` or the cron handler. `require_operator(lease.session_id)` still runs inside the role tool for mutations. Both checks must pass. A `subagent` lease is `caller_forbidden` for role mutations and for every `cronjob_manage` action (Trial 3, and the real `session_role` path).

### Failure modes

| Failure | Behavior |
| --- | --- |
| `run_turn` raises | `finally` revokes and clears the stdio copy. Epilogue does not run. |
| Fallback activates | Revoke. Epilogue does not run. Generic loop finalizes. |
| Interrupted result dict, no fallback | Revoke in `finally`. Epilogue does run, so a landed intercom reply can still deliver. |
| Stdio parent absent | Session tools omitted from `tools/list`. The 19 stateless tools work. |
| Wrong bootstrap or wrong uid | Connection closed. No dispatch. |
| Stale lease after `finally` | `lease_rejected` / stdio tool error. A sibling session's lease still works. |
| Remote token, `allow_session_leases` hand-set true, `local` false | `tools/list` is the five Slice 1 tools. Session `tools/call` is `lease_rejected`. |
| Standalone HTTP process | Five Slice 1 tools only. |
| Non-shim T3 instance, even if the host is opted-in and local | No marker. Slice 1 tools work. Session calls have no header and fail closed. |
| `session/prompt` malformed but contains the marker | Shim does not forward the line to the child. |
| Proxy `Host` or peer is not loopback | `421`. No upstream request. |
| `intercom` ask still open at 59s | Pending receipt. Turn coroutine is not pinned. |
| `memory` write | `stage_write` receipt. No poll. |
| Operator tool from `subagent` / `fork` / `cron` / `oneshot` | `caller_forbidden` before the tool body. |
| Resolve/withdraw with an extra value | `secret_refused`. Value not logged. |

---

## Trust boundaries

The Security Gate can probe each boundary below without a live T3 process, except the two live journeys in [Verify](#verify).

### Authn / authz

**HTTP session `tools/call` is two-factor.**

1. Per-host Bearer, 256-bit, stored as SHA-256 in the `0600` token file. Comparison stays a full scan of non-revoked hashes with a generic `401`. This identifies the host. It is durable and is injected at harness spawn from the `0600` file, as Slice 1 already does.
2. `X-Hermes-Turn-Lease`, 256-bit, in memory only, bound to `host_id`, `session_id`, `turn_id`, `home_key`, and `caller_kind`. `validate_lease` requires `expected_host_id` equal to the Bearer record's `host_id` and the turn still current.

The Bearer alone cannot call a session tool. The lease alone cannot call a session tool: there is no lease check before the Bearer succeeds, and a lease for host A fails on host B's token (Trial 3). Slice 1 tools stay Bearer-only so remote peers do not change.

**Stdio is four checks, all required.**

1. Directory `0700`, socket inode `0600`, path under `<HERMES_HOME>/run/delegated-mcp/`, not under the workspace.
2. Peer uid equals the Hermes process uid (`SO_PEERCRED` or `getpeereid`).
3. First frame presents the process bootstrap secret (`hmac.compare_digest`). The secret lives only in the MCP server environment.
4. Session calls present the in-memory turn lease, checked with `validate_lease(..., expected_host_id="stdio")`.

A missing parent omits session tools. It does not degrade to an unauthenticated allow.

**Opt-in is server-side.** `allow_session_leases` is honored only when the stored `local` boolean is `True`. The CLI will not write that pair for a remote host (`T3HostConfig.local` / `is_local_t3_target`, and a loopback port-forward of a named remote peer stays remote). A hand-edited flag without `local: true` does not opt in.

### Caller identity

The closed set of `caller_kind` is `operator`, `subagent`, `fork`, `cron`, `oneshot`, derived in the broker from agent and session-record signals. Legitimate sources are those predicates, the lease `session_id` taken from `agent.session_id` at issue, `hermes_home_key()` at issue, and the envelope's `host_id` (`stdio` or the T3 route host).

These client or model fields never authorize: `session_id` (except the documented target uses), `sender`, `caller_kind`, `profile` (except `intercom.profile` as a target passed to `scope.py`), `host_id`, prompt text, MCP `env`, and tool arguments. Trial 2 and Trial 3 both ignore a spoofed `session_id`.

`intercom.to` is a target. `session_role` `set` / `clear` `session_id` is a target. `session_search` `session_id` is a scroll target only together with `around_message_id`, inside the lease profile. None of those become the caller.

### Secrets and redaction

| Secret | Where it may exist | Where it must not exist |
| --- | --- | --- |
| Host Bearer | `0600` token file; harness spawn env `HERMES_TOOLS_TOKEN`; shim memory; proxy `Authorization` header | Prompt, lease marker, audit log, tool errors, T3 `settings.json`, git, `state.db`, stdio env |
| Turn lease | Broker memory, agent slot, stdio child memory, shim/extension memory, `X-Hermes-Turn-Lease`, the marker line before the stripper runs | Logs, tool results, tool errors, harness prompt after the stripper, remote `dispatch_message`, steer text, `state.db` |
| Bootstrap secret | Parent memory, MCP server env only | Harness env, prompt, disk, logs |

`HERMES_REDACT_SECRETS` stays on for the stdio server. The audit log never records Bearer, lease, arguments, or rejected secret values. `session_question_resolve` and `session_question_withdraw` refuse raw secrets (`secret_refused`) and do not echo them. `session_context` has no path argument, reads only through existing profile loaders, redacts secrets, and caps bytes. A section name outside the enum fails validation. `..`, absolute paths, and `file://` are not a `session_context` feature.

Correlation ids in logs are 8 hex chars of `sha256(token)`, the same shape Trial 2 used for the bootstrap prefix. The prefix is not the secret.

### Egress and local resources

Slice 1 guards are unchanged: `vision_analyze` is `http` / `https` / `data` plus `async_is_safe_url`; `web_extract` refuses private and tailnet URLs; `skill_view` keeps its path guard. This slice does not mount `terminal`, `read_file`, `write_file`, `patch`, `search_files`, or `browser_exec`.

The ACP loopback proxy binds `127.0.0.1` only. It checks the peer and the `Host` header. It forwards only to the configured `HERMES_TOOLS_URL`. The child does not choose the upstream. Redirects off that origin are not followed. That is the SSRF boundary for the new proxy.

Session tools do not gain a new network client. `cronjob_manage` can still store a `monitor` URL or a script path; that is the existing cron tool, and it is reachable only with `caller_kind=operator` on a local front.

### Data classification

No `state.db` migration. The lease table is not a credential store. Revoke makes a token that stock T3 saved in a thread record inert.

| Tool | Reads | Writes | Who |
| --- | --- | --- | --- |
| Slice 1 five | Skills, web, remote image | Nothing on the Hermes host except the existing tool's own cache behavior | Any valid Bearer, including remote |
| `intercom` | Mail the scope allows | Mail the scope allows, as the lease session | Any live lease; scope may refuse the target |
| `memory` | Profile memory | Staged write only (`stage_write`) | Any live lease, lease profile |
| `session_context` | Soul, memory, user, role, lease metadata | Nothing | Any live lease |
| `session_question_*` | This session's question rows | This session's question rows | Any live lease. Resolve/withdraw refuse secret values |
| `session_search` | Lease profile FTS index | Nothing | Any live lease. No cross-profile `profile` argument |
| `delegate_task` | Parent agent delegation state | Child runs through `_dispatch_delegate_task` | Any live lease. Depth and `DELEGATE_BLOCKED_TOOLS` unchanged |
| `session_role` `list` / `get` | Role store | Nothing | Any live lease |
| `session_role` mutations | Role store | Role store and new sessions | `caller_kind=operator` and `require_operator(lease.session_id)` |
| `cronjob_manage` | Cron store | Persistent jobs | `caller_kind=operator` and local stdio or opted-in local HTTP |
| `todo_list` | That agent's `_todo_store` | That store | Any live lease for that agent |

Remote peers stay on the five read-only tools even if the JSON flag is forced. `projects.db` and tracked folders stay on the existing `T3HostConfig.local` rule. This chunk does not start shipping them to remote peers.

Two sessions may share one local Bearer. Isolation is the distinct 256-bit lease (session, project, cwd, todos). Trial 3 showed a sibling lease still resolves only its own session after the other lease is revoked.

### Residual risk

**Same-uid `/proc/<pid>/environ`.** A process with the same uid can read the MCP server environment and learn the socket path and the bootstrap secret. That is the local stdio trust boundary MCP already has. The HTTP Bearer is not in that environment. A turn lease observed there dies at `finally` and only authorizes this session at this `caller_kind`. Operator tools still check `caller_kind`.

**Stock T3 thread history.** `launchThread` / `message.dispatch` text can be stored by T3 before the shim or the extension strips the marker, and a crash can leave that text in the thread record. Mitigation, and the only one this slice claims: `finally` revokes immediately, so the stored string is a dead token; the marker never contains the host Bearer; remote hosts, non-local hosts, and non-shim instance ids never receive a marker. Trial 3 showed the shim strip leaves the child prompt with no lease string on the success path. Operator-only tools still check `caller_kind`. Hermes does not fork T3 to add a hidden channel.

**Hand-edited `local: true`.** An operator who can write the `0600` file can mark a host local. The server treats a real boolean `true` as the classification the CLI would have written. It does not treat a forced `allow_session_leases` without that boolean as opt-in. There is no second channel that re-checks `T3HostConfig` inside the HTTP process. Rollback is `hermes t3 tools-token update <host> --no-allow-session-leases`, which a hand-edit can also undo; file permissions are the control.

**Schema loss on old clients.** Pi / Oh My Pi without the updated `enum` branch would drop `enum`. The product extension includes the branch. A client that ignores `inputSchema` can still send a bad value; the server rejects it with `ToolError`.

---

## Mockups

`n/a`

No new screens. The Questions pane and the existing CLI layouts stay as they are. Session questions show up there because the tools write the existing store and, when a gateway publisher is in-process, emit the existing events. Memory approvals stay on the existing staged-write path. Operators opt a local host in with `hermes t3 tools-token create` / `update`. The operator accepted `DMT-Q1` and `DMT-Q5`: this chunk does not add a settings page, a pane, or a widget.

---

## Verify

Offline tests use `<HERMES_PYTHON>` and `node` with no npm packages. They do not start stock T3, do not start `hermes-gateway`, and do not import `docs/delegated-mcp-tools/poc/`. Live journeys are the only ones that start a harness.

### Offline automated

**V1 — Broker.** `tests/agent/test_delegated_mcp_scope.py`.

- Midpoint: `issue_lease` returns a token that `secrets` sized at 256 bits; the row is absent from any file under the temp `HERMES_HOME`.
- `validate_lease` succeeds for the matching `expected_host_id` and `expected_home_key`.
- A second profile's `expected_home_key` raises `lease_rejected` and a later check with the right profile still succeeds (unspent).
- `host_id="stdio"` fails validation against a T3 host id and the reverse.
- After `revoke_lease`, the same token fails. `purge_agent_leases` drops an older token when a new turn issues.
- A dead weakref fails closed on the next validate.
- Moving `_current_turn_id` fails closed without `revoke_lease`.
- `derive_caller_kind` matrix: depth > 0 → `subagent`; `_persist_disabled` → `fork`; `platform=="cron"` → `cron`; oneshot / kanban / tool / a2a / webhook / blank session / raising probe → `oneshot`; a clean interactive session → `operator`. A client-supplied dict is not an input to this function.
- A tool body run via `context.copy().run` sees the turn's context var and the driver thread does not.

**V2 — Schema.** `tests/agent/test_mcp_schema.py` plus the Node test for `jsonSchemaToTypeBox`.

- Midpoint: `tools/list` `inputSchema` for `session_question_register`, `memory`, and `intercom` equals the Hermes schema, including nested `properties`, `items`, `enum`, and `required`.
- A valid nested call succeeds. Missing `questions`, missing `question`, out-of-enum `secret_kind`, memory out-of-enum `action`, and intercom out-of-enum `action` raise `ToolError`.
- `Tool.from_function` is not the registered object.
- Node: `secret_kind` is a union of literals; legacy path still drops `enum` in the test's copy of the old function; optional `timeout` stays an optional integer.

**V3 — UDS.** `tests/agent/test_delegated_mcp_uds.py` and `tests/agent/test_hermes_tools_mcp_server.py`.

- Midpoint: directory mode is `0700`, socket mode is `0600`, bootstrap is 256 bits, and the parent env used to simulate the harness shell does not contain `HERMES_DELEGATED_MCP_SOCKET` or `HERMES_DELEGATED_MCP_BOOTSTRAP`.
- Wrong secret and wrong uid fail closed.
- `lease_set` while the turn thread is blocked runs `todo_list` on the bridge thread inside the captured context. A spoofed `session_id` does not change the store.
- `lease_clear` of turn 1 does not drop a later `lease_set` of turn 2. Replay of turn 1 fails.
- No gateway process.
- With no listener, `tools/list` contains the 19 stateless names and none of the eleven session names. `web_search` registration still works.
- Watchdog: a handler that waits on the turn thread's event returns `tool_timeout` and the turn thread is then able to finish.

**V4 — HTTP.** `tests/agent/test_hermes_tools_http.py` on `127.0.0.1`.

- Midpoint: opted-in local token lists Slice 1 plus session tools; remote token with hand-edited `allow_session_leases: true` and `local: false` lists only the five.
- Missing and unknown Bearer still `401` on `initialize`, `tools/list`, and `tools/call`.
- Slice 1 `tools/call` succeeds with Bearer and no lease header.
- Session `tools/call` without the header is `lease_required`. A bad header is `lease_rejected`. A lease for another `host_id` is `lease_rejected`.
- Two leases on one Bearer keep separate todos.
- After revoke, replay fails and the sibling lease still sees only its session.
- `memory` returns at `stage_write`. `intercom` `ask` with `timeout` 99999 returns a pending receipt with `timeout_seconds` 59.
- `caller_kind=subagent` is `caller_forbidden` for `session_role` `write` and for `cronjob_manage`.
- Canary in `X-Hermes-Turn-Lease` is absent from the audit log and the error body.
- Unknown argument key is `invalid_arguments`. Spoofed `session_id` is ignored.
- String `"true"` for `local` does not opt in.
- Standalone `python -m agent.transports.hermes_tools_http` lists only the five even when the file is opted-in.
- Existing Slice 1 cases stay green: `421`, `413`, `vision_analyze` `file://` rejection, `web_extract` private-URL rejection, bind refusal.

**V5 — Carriage unit tests.** No stock T3 process.

- Runtime: local opted-in `antigravity-hermes` / `grok-hermes` / `omp-hermes` text gains the marker prefix; `turn_id` is the loop id; `codex-hermes`, `claude-hermes`, `opencode-hermes`, a custom instance id, a remote host, and a non-opted-in local host receive equal text with no marker. `steer_active` text has no marker.
- CLI: `--allow-session-leases` on a non-local host exits non-zero and does not write. `--no-allow-session-leases` clears the flag. `list` output has no `sha256` and no plaintext token.
- Shim: `session/new` URL is `http://127.0.0.1:<port>/mcp` with no bearer in the child entry. `session/prompt` forwarded to the fake child has no lease substring. The proxy's upstream request carries Bearer and `X-Hermes-Turn-Lease`. After the prompt returns, the next proxied call has no lease header. A non-loopback `Host` is `421` and the fake upstream sees no request. A child URL that points at `http://192.0.2.1/` is not fetched. A malformed `session/prompt` line that contains the marker is not written to the child.
- Extension: input hook strips the marker; `tools/call` sets the header; errors do not contain the token.

**V6 — Epilogue.** `tests/agent/test_delegated_runtime_envelope.py`.

- Midpoint: on a returned delegated result, `post_llm_call` runs once with that `turn_id` and `finalize_turn` is not called.
- Fallback: `post_llm_call` inside the envelope is not called, `finalize_turn` is left to the generic loop, and the lease is already revoked.
- Exception: lease revoked, epilogue not called.
- Interrupt dict: epilogue runs, lease revoked.
- A pending delegate completion is marked delivered by the drain and is not delivered twice.

**V7 — Public-repo hygiene.** From the repo root, the chunk's product diff (this LLD, the item branches once they exist, and `docs/delegated-mcp-tools/usage.md`) matches the public-fork denylist: no private hostnames, no internal tracker ids, no personal emails, and no home-directory paths. IP literals in the new docs and tests are `127.0.0.1`, `192.0.2.x`, or the placeholder `YOUR_VPN_IP`. Paths use `<HERMES_HOME>`, `<USER_HOME>`, and `<HERMES_PYTHON>`.

**V8 — Non-regression.** Existing suites stay green:

- `tests/agent/test_hermes_tools_http.py` Slice 1 assertions (five-tool default, 401, audit redaction).
- `tests/agent/test_delegated_runtime.py` (registry, `codex_app_server` parity).
- `plugins/t3-provider/tests/test_runtime.py`, `test_cli.py`, `test_acp_mcp_shim.py` existing cases.
- Stdio server still exposes the 19 names in `EXPOSED_TOOLS` when session tools are off.
- `antigravity-subscription-directsdk` enablement is untouched.

### Live E2E

These need an operator and a disposable local T3 or a disposable Codex app-server. They are not the CI unit gate.

**L1 — Opted-in local ACP or Pi host.**

- Midpoint 1: `hermes t3 tools-token update <local-host> --allow-session-leases` and `tools/list` with that Bearer shows the five plus the session set.
- Midpoint 2: a Hermes turn on `t3/<local>/<antigravity|omp>/<model>` runs a session tool (`todo_list` or `memory`). The child prompt / Pi input contains no `hermes-turn-lease` substring. The upstream HTTP call has both headers.
- Midpoint 3: after the turn returns, the same lease header is `lease_rejected`.
- Observable: `post_llm_call` delivered an intercom reply that completed inside the turn, or a pending `ask` receipt appeared and the reply showed up on the next turn.

**L2 — Remote peer.**

- Midpoint: `tools/list` with the remote Bearer is the five Slice 1 names even if the JSON flag was hand-edited. A session `tools/call` fails. The dispatched T3 text contains no marker.

**L3 — Codex local stdio.**

- Midpoint 1: the Codex process environment does not contain the socket or the bootstrap; the MCP server process does.
- Midpoint 2: `todo_list` updates the parent agent's store while `run_turn` is inside the app-server.
- Midpoint 3: after the turn, the stale lease fails and the 19 stateless tools still answer.
- No gateway is required for the standalone CLI variant of this journey.

**L4 — Two sessions, one local Bearer.**

- Midpoint: overlapping `todo_list` calls stay on their own session, project, and cwd. Revoking one does not revoke the other.

---

## Land

Project main for this chunk is `integrate/delegated-mcp-tools`. Item branches cut from that branch. Names stay on the slice keys. They do not use internal tracker ids.

| Item | Branch | Lands | Depends on |
| --- | --- | --- | --- |
| DMT-1 | `dmt-1-lease-broker` | Broker, `mcp_schema`, shared adapters, unit tests | — |
| DMT-2 | `dmt-2-turn-envelope` | `try` / `finally` envelope, narrow epilogue, `lease_host_id` | DMT-1 |
| DMT-3 | `dmt-3-stdio-uds` | UDS bridge, stdio registration, Codex env channel | DMT-1, DMT-2 |
| DMT-4 | `dmt-4-http-session-lease` | Token fields, list/call enforcement, gateway in-process broker | DMT-1 |
| DMT-5 | `dmt-5-t3-carriage` | `turn_id`, marker rule, CLI `create` / `update` / `list`, ACP proxy, Pi `enum` and strip hook | DMT-2, DMT-4 |
| DMT-6 | `dmt-6-docs-and-nonregression` | `docs/delegated-mcp-tools/usage.md`, cross-link, hygiene notes | DMT-3, DMT-5 |

DMT-3 and DMT-4 can proceed in parallel after their dependencies. Design Gate accepts this LLD before an item branch lands production code. Trial files under `poc/` stay disposable and are not the patch.

**Rollout.** Session leases default off (`allow_session_leases` false, and the HTTP server ignores the flag unless `local` is true). Stdio session tools appear only when the parent listener is up; until DMT-3 the stdio surface is the existing 19 tools. An operator enables one local host with `hermes t3 tools-token update <host-id> --allow-session-leases`. Remote hosts are unchanged.

**Rollback.** `hermes t3 tools-token update <host-id> --no-allow-session-leases` drops session tools from that host's `tools/list` on the next mtime reload without rotating the Bearer. A bad item reverts with git on `integrate/delegated-mcp-tools`. New token-file keys are ignored by an older binary. Missing keys are treated as false by the new binary, so the file does not need a migration. No `state.db` migration.

`antigravity-subscription-directsdk` stays enabled. This chunk does not flip plugin enablement for that package or for any unrelated plugin.

**Invariants the merger checks.**

- Model-supplied `session_id`, `sender`, `caller_kind`, `host_id`, and caller `profile` do not authorize.
- Session dispatch runs only with a live lease, inside `context.copy().run`, under that lease's `home_key`.
- Stdio secrets travel only in the MCP server environment or on the authenticated socket.
- HTTP session tools require local opt-in plus a lease bound to that token's `host_id`.
- The lease marker is prepended only for `LEASE_AWARE_INSTANCE_IDS` on an opted-in local host, and the stripper removes it before the model prompt.
- `cronjob_manage` and `session_role` mutations require `caller_kind=operator`.
- `intercom(action="ask")` returns inside 59 seconds. `memory` returns at `stage_write`.
- `_delegated_runtime_turn` does not call `finalize_turn` on the delegated success path, and `finally` always revokes.
- No `state.db` migration. Slice 1 HTTP behavior and the 19 stdio tools keep working.
