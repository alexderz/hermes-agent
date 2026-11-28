# LLD — T3 Code as a Delegated-Loop Provider

- Slug: `t3-provider`
- HLD: [hld.md](hld.md)
- Trial proof: [poc/poc.md](poc/poc.md)
- Tickets this LLD covers: Slice 1 items T3P-1 through T3P-5 (tracked in external project tracker)
- Date: `2026-11-28` (Rev 2 — Security Gate hardening applied)

---

## Paths / modules

### 1. Core delegated-loop seam (minimal, upstreamable; zero T3 code)

| File | Change |
| --- | --- |
| `agent/delegated_runtime.py` *(new)* | `DelegatedRuntimeSpec` dataclass + thread-safe registry (`register_delegated_runtime`, `get_delegated_runtime`, `is_delegated_runtime`, `registered_delegated_api_modes`) + built-in registration for `codex_app_server`. |
| `agent/agent_init.py` | `_resolve_api_mode()` accepts `is_delegated_runtime(api_mode)`; `_parse_compression_config()` calls generalized `_refuse_checkpoint_required_on_delegated_runtime(checkpoint_required, api_mode)` via `spec.refuses_checkpoint_required`. |
| `agent/conversation_loop.py` | `_turn_without_loop()` dispatches via `get_delegated_runtime(agent.api_mode)` to `spec.run_turn(...)` and calls `spec.activate_fallback(agent, result)` (generalizing `turn_recovery.activate_codex_app_server_fallback`). |
| `agent/conversation_compression.py`, `agent/conversation_compression_checkpoint.py`, `agent/turn_context_compaction.py`, `agent/background_review.py`, `agent/turn_recovery.py` | Query `get_delegated_runtime(api_mode)` traits (`owns_authoritative_thread`, `supports_hermes_compaction`, `refuses_checkpoint_required`, `background_review_fallback_mode`) and expose generalized `activate_delegated_runtime_fallback(agent, result)` instead of checking `api_mode == "codex_app_server"`. |
| `agent/interrupt_control.py` | Replace hard-coded `_ic_codex_method` (`interrupt_control.py:123`) with a generic `register_interrupt_hook` / active delegated-runtime interrupt/steer forwarding hook so any active delegated runtime receives `interrupt()` and mid-turn steer signals immediately. |
| `hermes_cli/plugins_context.py` | Add `ctx.register_delegated_runtime(spec)` (explicitly distinct from existing `ctx.register_delegation_provider` for subagent dispatchers) with capability gating and unload cleanup. |
| `tests/agent/test_delegated_runtime.py` *(new)* | Unit tests covering registry, `codex_app_server` parity, plugin delegated runtime dispatch, interrupt forwarding, `_refuse_checkpoint_required` trait, and fallback handoff. |

### 2. Bundled opt-in T3 provider plugin (`plugins/t3-provider/`)

| File | Responsibility |
| --- | --- |
| `plugins/t3-provider/plugin.yaml` | Opt-in bundled plugin manifest (disabled by default); declares `providers`, `delegated_runtime`, and `cli` capabilities. |
| `plugins/t3-provider/__init__.py` | `register(ctx)`: registers provider `t3` (`api_mode="t3_delegated"`), registers `DelegatedRuntimeSpec` for `t3_delegated`, registers `hermes t3 pair`, `hermes t3 status`, and `hermes t3 tools-token {create,revoke,list}` CLI commands. |
| `plugins/t3-provider/model_route.py` | Parses and validates `t3/<host>/<provider>/<model>` and 3-part shorthand `t3/<provider>/<model>` (defaulting to configured local host alias); maps `<provider>` to `<provider>-hermes` (or configured `instance_map`). |
| `plugins/t3-provider/config.py` | Typed config loader (`t3_provider` section in `config.yaml`, including explicit `runtime_mode` default `"full-access"` for builders), token-path resolver (`<HERMES_HOME>/plugin-data/t3-provider/tokens/<host>.json`), strict `0600` file / `0700` dir permission check on read/write. |
| `plugins/t3-provider/rpc_client.py` | Async Effect-RPC v2 (`RpcSerialization.layerJson`) WebSocket client: `POST /oauth/token` pairing exchange, `POST /api/auth/websocket-ticket/rpc` ticket mint, `GET /ws?orchestrationProtocol=2`, `Request`/`Chunk`/`Ack`/`Exit`/`Ping`/`Pong`/`Interrupt` state machine, bounded reconnect, `peerLinks.list` + serialized `peerLinks.pairClient` (in-memory-only 3-minute credential, URL-pinned peer token) direct peer WebSocket bootstrap with `peerLinks.subscribeThread` read fallback. Refuses non-loopback/non-tailnet `http://` and never disables TLS verification. |
| `plugins/t3-provider/projector.py` | Stateful projector translating `OrchestrationV2ThreadStreamItem` (`kind: "snapshot" | "event" | "synchronized"`) into Hermes streaming callbacks (`stream_callback`, `tool_progress_callback`, `status_callback`) and OpenAI-shaped transcript rows with deterministic `call_id`s, `sequence > last_sequence` deduplication, and message-alternation guarantees. |
| `plugins/t3-provider/runtime.py` | Implements `run_t3_delegated_turn(...)`: per-session binding lock, resolves host & peer connection, ensures T3 project for `cwd` (idempotent create/reuse on `ProjectConflictError`), launches or resumes bound T3 thread (`t3_binding` in session `model_config`), subscribes after `launchThread` and tags `hermes-managed` via `thread.tag.set` immediately after subscribe, streams events until settled, buffers pre-`active_run_id` interrupts, forwards Hermes interrupt (`thread.stop`) and mid-turn steer (`message.dispatch` with `steer_active`, falling back to `start_immediately` if active run settled before dispatch), persists updated `t3_binding`, and surfaces harness failures cleanly. |
| `plugins/t3-provider/cli.py` | `hermes t3 pair [--url ...] [--label ...]` (reads one-time pairing code via stdin/masked prompt, never CLI argv; saves `0600` token; verifies `/ws?orchestrationProtocol=2`), `hermes t3 status` (checks primary + peer reachability and `*-hermes` instances), and `hermes t3 tools-token {create,revoke,list}` (mints 256-bit random per-host tokens, writes SHA-256 hash + per-token tool allowlist into `hermes-tools-tokens.json`, emits plaintext once on stdout for operator installation into the target host's `0600` T3-user token file, revokes immediately). |
| `plugins/t3-provider/tests/` | Unit + mock-WebSocket contract tests covering model grammar, Effect-RPC v2 framing/Ack/Ping/Interrupt, `ProjectConflictError` reuse, `peerLinks.pairClient` URL pinning & concurrency lock, event projection, `sequence` deduplication, steer-race fallback, alternation invariants, and failure surfacing. |

### 3. Authenticated `hermes-tools` Streamable HTTP endpoint

| File | Responsibility |
| --- | --- |
| `agent/transports/hermes_tools_http.py` *(new)* | ASGI/Starlette/Uvicorn Streamable HTTP server importing and strictly filtering `hermes_tools_mcp_server.EXPOSED_TOOLS` to the frozen Slice 1 read-only/stateless allowlist (5 tools) with dedicated HTTP-specific server instructions (never reusing stdio instructions mentioning delegation/memory). Enforces strict literal-IP bind validation, `TransportSecuritySettings` `Host` allowlist (including `host:port`), constant-time full-scan hashed per-host Bearer auth on every MCP method (`initialize`, `tools/list`, `tools/call`) with mtime/SIGHUP hot reload for immediate revocation, per-token tool allowlist subset, per-token rate/concurrency limits + auth-failure throttling, streamed 1 MiB body cap, response size cap, per-call timeout, per-tool parameter whitelisting (including `vision_analyze` `http(s)://`/`data:`-only URL guard), and redacted audit logging. |
| `gateway/hermes_tools_http_lifecycle.py` *(new)* | Opt-in lifecycle helper started by `hermes-gateway` (disabled unless `hermes_tools_http.enabled: true` and an explicit private interface literal IP + token store path are configured), plus standalone CLI entry point (`python -m agent.transports.hermes_tools_http`) for isolated testing or dedicated-unit deployment. |
| `tests/agent/test_hermes_tools_http.py` *(new)* | Security and functional tests: exact 5-tool allowlist assertion, 401 on missing/wrong/revoked token across `initialize`/`tools/list`/`tools/call`, auth-failure throttling, 421 on invalid `Host` header, literal-IP bind refusal (`0.0.0.0`, `::`, hostnames, IPv4-mapped), streamed >1 MiB body rejection (`413`), `vision_analyze` local-path/`file://` rejection, `web_extract` private/tailnet SSRF refusal, canary-token audit-log redaction test, per-token tool subset enforcement, and `skills_list` round-trip. |

### 4. Host shims & Pi/Oh My Pi extension (distributed in plugin assets)

| File | Responsibility |
| --- | --- |
| `plugins/t3-provider/assets/acp_mcp_shim.py` | Stdio ACP shim for `antigravity-hermes` and `grok-hermes`. Validates `HERMES_SHIM_REAL_BIN` is an absolute path, not pointing to the shim itself (prevents exec recursion), and not world-writable. Unsets `XAI_API_KEY` before both `execv` and `Popen` (enforcing subscription-only Grok). Non-ACP calls `os.execv` the real binary unchanged; ACP calls (`acp` or `agent stdio`) inject/replace (never duplicate) the `hermes-tools` HTTP server in `session/new`, `session/load`, and `session/resume` `params.mcpServers` without adding `--agent`. Preserves malformed JSON lines byte-exact; reads Bearer token from `0600` `HERMES_TOOLS_TOKEN_FILE` at runtime; never logs headers or tokens. |
| `plugins/t3-provider/assets/hermes-mcp-ext.ts` | Zero-dependency Pi / Oh My Pi `--extension` module bridging Streamable HTTP `hermes-tools` into `pi.registerTool(...)` using `const Type = pi.typebox?.Type ?? pi.typebox` and `Type.Unknown()` fallback. Calls `initialize` then `tools/list` on startup; reads `HERMES_TOOLS_URL` and `HERMES_TOOLS_TOKEN` from spawn wrapper env. |
| `plugins/t3-provider/assets/token-wrapper.sh.tmpl` | Minimal spawn wrapper template for `codex-hermes`, `claude-hermes`, `omp-hermes`, and `opencode-hermes`: loads `0600` token file into `HERMES_TOOLS_TOKEN` at spawn time (keeping T3 `settings.json` secret-free) and explicitly unsets paid API keys (`OPENAI_API_KEY` for `codex-hermes`, `ANTHROPIC_API_KEY` for `claude-hermes`, `XAI_API_KEY` for `grok-hermes`) so harnesses never silently fall back from subscriptions to paid APIs. |
| `plugins/t3-provider/tests/test_acp_mcp_shim.py` | Unit tests verifying non-ACP passthrough, `session/new`/`load`/`resume` injection & replace-without-duplicate, no `--agent` mutation, `XAI_API_KEY` unset on both paths, recursion/world-writable guards, byte-exact malformed JSON passthrough, and zero secret leakage in logs. |

---

## Interfaces / types

### 1. Core `DelegatedRuntimeSpec` (`agent/delegated_runtime.py`)

```python
@dataclass(frozen=True)
class DelegatedRuntimeSpec:
    api_mode: str
    run_turn: Callable[..., dict[str, Any]]
    activate_fallback: Callable[[Any, dict[str, Any]], bool] | None = None
    owns_authoritative_thread: bool = True
    supports_hermes_compaction: bool = False
    refuses_checkpoint_required: bool = True
    background_review_fallback_mode: str | None = None
    close_session: Callable[[Any], None] | None = None
```

`run_turn` signature matches `run_codex_app_server_turn` (`agent/codex_runtime.py:794`) verbatim:
`(agent, *, user_message: str, original_user_message: Any, messages: list[dict[str, Any]], effective_task_id: str, should_review_memory: bool = False, turn_id: Any = None) -> dict[str, Any]`.

Return dict contract matches Hermes's existing turn result:
`{"final_response": str, "messages": list[dict[str, Any]], "completed": bool, "interrupted": bool, "api_calls": int, "error": str | None, "exit_reason": str | None}`.

### 2. Model Route Grammar (`plugins/t3-provider/model_route.py`)

```python
@dataclass(frozen=True)
class T3ModelRoute:
    host: str              # e.g. "local", "primary", or peer alias (lowercase [a-z0-9-])
    provider: str          # logical provider (e.g. "antigravity", "omp", "grok", "codex", "claude", "opencode")
    instance_id: str       # T3 providerInstanceId (default f"{provider}-hermes", overridable per host)
    model: str             # provider-native model ID (may contain '/', e.g. "cheaperinference/deepseek-v4.1-flash-1017")
    raw: str
```

Parsing rules:
- Strip leading `t3/` prefix when present.
- Split into segments: if first segment matches a known configured/discovered host alias, `host = seg[0]`, `provider = seg[1]`, `model = "/".join(seg[2:])`.
- Otherwise (3-part shorthand `t3/<provider>/<model>` where `<provider>` is in known providers/`instance_map`), `host = config.local_host_alias`, `provider = seg[0]`, `model = "/".join(seg[1:])`.
- Reject empty host/provider/model or unknown host with a clear configuration error before opening any socket.

### 3. T3 Effect-RPC v2 Wire Contract (`plugins/t3-provider/rpc_client.py`)

Verified in [poc/poc.md](poc/poc.md) against `0.1.14-nightly` and `0.1.13` (`orchestrationProtocol=2`):

- **Pairing exchange:** `POST /oauth/token` (`application/x-www-form-urlencoded`) with `grant_type=urn:ietf:params:oauth:grant-type:token-exchange`, `subject_token=<code>`, `subject_token_type=urn:t3:params:oauth:token-type:environment-bootstrap`, `requested_token_type=urn:ietf:params:oauth:token-type:access_token`, `client_label=<label>`.
  - Returns standard T3 client session token (`expires_in` ~30 days, standard client scopes required for `projects.mutate`, `orchestration.*`, `peerLinks.*`, `server.getSettings`). On `401`/expiry, fail fast with actionable re-pair hint (`hermes t3 pair`).
- **WebSocket upgrade:** Prefer short-lived `wsTicket` (`POST /api/auth/websocket-ticket/rpc` with `Authorization: Bearer <access_token>`) → `GET /ws?orchestrationProtocol=2&wsTicket=<ticket>` so the long-lived Bearer token stays out of WS URLs and logs; fallback to `Authorization: Bearer` header only over loopback/HTTPS.
- **Transport enforcement in plugin (independent of T3):** Refuse `http://` / `ws://` for any host other than loopback (`127.0.0.1` / `::1` / `localhost`) or Tailscale CGNAT/tailnet; require `https://` / `wss://` with full TLS certificate verification enabled (never `verify=False`).
- **Frames:**
  - Outbound: `Request` (`{_tag, id, tag, payload, headers: []}`), `Ack` (`{_tag, requestId}`), `Interrupt` (`{_tag, requestId}`), `Pong` (`{_tag}`).
  - Inbound: `Chunk` (`{_tag, requestId, values}`), `Exit` (`{_tag, requestId, exit}`), `Ping` (`{_tag}`).
- **Methods used:**
  - `server.getSettings` → verify `hiddenThreadTags` contains configured tag (default `"hermes-managed"`).
  - `projects.mutate` (`type: "project.create"`) → idempotent workspace project creation/reuse (`ProjectConflictError` returns existing `projectId`).
  - `orchestration.launchThread` → starts new T3 thread with `modelSelection: {instanceId, model}`, `runtimeMode` (default `"full-access"` for Slice 1 builders — explicit policy choice in config & docs), `interactionMode: "default"`, `workspaceStrategy: {type: "root"}`, `initialMessage`.
  - `orchestration.dispatchCommand`:
    - `type: "thread.tag.set"` (`tag`, `tagged: true`)
    - `type: "thread.stop"` (`reason`)
    - `type: "run.interrupt"` (`runId`, `reason`)
    - `type: "message.dispatch"` (`messageId`, `createdBy: "user"`, `creationSource: "web"`, `dispatchMode: {type: "start_immediately"}` or `{type: "steer_active", targetRunId}`, `text`, `attachments: []`)
  - `orchestration.subscribeThread` (`{threadId}`) — called **after** `launchThread` returns; yields `kind: "snapshot" | "event" | "synchronized"`.
  - `orchestration.getThreadProjection` (`{threadId}`) — authoritative catch-up on reconnect or turn completion.
  - `peerLinks.list` → discover peer `environmentId`, `label`, `urls`, `status`.
  - `peerLinks.pairClient` (`{environmentId}`) → mints 3-minute one-time bootstrap credential (held in memory only, never persisted or logged, serialized by a per-peer async lock).
  - `peerLinks.subscribeThread` (`{environmentId, threadId}`) → verified fallback stream relay.

### 4. Event Projection Mapping (`plugins/t3-provider/projector.py`)

| T3 `OrchestrationV2` event / `turnItem.type` | Hermes projection |
| --- | --- |
| `run.updated` (`preparing` / `starting` / `running`) | Emit Hermes busy/status update; track `active_run_id`. |
| `turn-item.updated` (`type: "assistant_message"`) | Compute incremental text delta against last seen length per `itemId`; invoke `agent.stream_callback(delta)`. |
| `turn-item.updated` (`type: "reasoning"`) | Forward to reasoning/thinking stream callback when enabled. |
| `turn-item.updated` (`type: "command_execution"` / `"file_change"` / `"file_search"` / `"web_search"` / tool items) | Emit Hermes tool-start / tool-complete progress callback with deterministic `call_id = f"t3_{item_id}"` and sanitized preview; append matching assistant `tool_calls` + `tool` transcript rows on turn completion. |
| `turn-item.updated` (`type: "approval_request"` / `"user_input_request"`) | Surface clear diagnostic/actionable error if an unattended builder blocks on interactive approval. |
| `run.updated` (`completed` / `failed` / `interrupted` / `cancelled` / `aborted`) | Reconcile final assistant text + tool items against `orchestration.getThreadProjection`, enforce user/assistant alternation, return turn result. |
| Duplicate `event.sequence <= last_sequence` | Drop silently (idempotent reconnect replay). |
| Unknown `kind` or unknown `event.type` | Ignore gracefully with debug log (forward-compatible with T3 nightly schema additions). |

---

## Data / persistence

- **No `state.db` schema migration.** T3 session bindings are persisted inside Hermes's existing `sessions.model_config` JSON column via `store.sessions.get_model_config_value(session_id, "t3_binding")` and `store.sessions.patch_model_config(session_id, {"t3_binding": ...})`, matching `codex_runtime.py`'s `_CODEX_THREAD_ID_KEY` pattern.
- **Binding payload:**
  ```json
  {
    "host": "primary",
    "environment_id": "<uuid>",
    "project_id": "<t3-project-id>",
    "thread_id": "<t3-thread-id>",
    "instance_id": "antigravity-hermes",
    "model": "gemini-4-neon",
    "last_sequence": 31
  }
  ```
- **Fail-closed resume:** If a stored `thread_id` cannot be found on the target T3 server (deleted, host changed, or project root changed), clear `t3_binding`, emit a one-line status note, and launch a fresh T3 thread cleanly.
- **Credentials (never in `state.db`, `config.yaml`, git, or T3 `settings.json`):**
  - Paired T3 client tokens: `<HERMES_HOME>/plugin-data/t3-provider/tokens/<host>.json` (`0600`, directory `0700`), containing `{access_token, expires_at, environment_id, base_url}`. Peer tokens are pinned to `(environment_id, base_url)`; if `peerLinks.list` reports a changed `base_url` for that `environment_id`, the cached token is rejected and re-paired.
  - `hermes-tools` server token store: `<HERMES_HOME>/plugin-data/t3-provider/hermes-tools-tokens.json` (`0600`), mapping `host_id -> {sha256, allowed_tools, created_at, revoked: false}`. Reloaded automatically on file mtime change or `SIGHUP` so revocation takes immediate effect without restarting `hermes-gateway`.
  - **Provisioning, rotation, and revocation (`hermes t3 tools-token {create,revoke,list}`):**
    1. `hermes t3 tools-token create <host-id> [--force] [--tools ...]` fails if an active entry for `<host-id>` already exists unless `--force` is passed (which atomically replaces the old hash with no overlap window — clean single-token-per-host rotation); writes SHA-256 hex digest and allowed tool subset (defaulting to the 5-tool Slice 1 set; strictly validated as a subset of the global allowlist) into `hermes-tools-tokens.json` (`0600`), emits an audit log entry (`action: "token_create"`, `host_id`, never the token), and prints the plaintext token **once** on stdout for the operator to install into the target host's `0600` T3-user token file (e.g., via stdin to `sudo -u <t3-user> install -m 0600` or `ssh <peer>` — never loosening cross-account home-directory permissions).
    2. `hermes t3 tools-token revoke <host-id>` sets `revoked: true` (preserving audit history) atomically and emits an audit log entry (`action: "token_revoke"`, `host_id`); the HTTP server rejects subsequent requests immediately on mtime reload.
    3. `hermes t3 tools-token list` prints `host_id`, `created_at`, `allowed_tools`, and `revoked` status (never hashes or tokens).

---

## Flows & Concurrency Rules

### Flow 1 — Local or Remote Builder Subsession (`delegate_task` or interactive chat)

1. Parent session (or operator) selects model `t3/<host>/<provider>/<model>` (or shorthand `t3/<provider>/<model>`).
2. `AIAgent` resolves provider `t3` → `api_mode="t3_delegated"` via `_resolve_api_mode()`.
3. On turn entry, `_turn_without_loop()` looks up `t3_delegated` in `agent/delegated_runtime.py` and invokes `run_t3_delegated_turn()`.
4. Acquire a per-Hermes-session async/threading lock so two concurrent callers cannot race on the same `t3_binding`.
5. Resolve `<host>`:
   - **Local host:** connect to primary T3 WS using the local paired client token.
   - **Remote peer host:** query `peerLinks.list` on primary T3, find matching peer by alias/`environmentId`, verify peer URL satisfies HTTPS/tailnet policy, acquire a per-peer pairing lock, check cached direct peer token pinned to `(environment_id, base_url)` (or call `peerLinks.pairClient`, hold 3-minute credential in memory only, exchange at peer's `/oauth/token`, persist `0600` peer token), and open direct peer WS.
6. Ensure a T3 project exists for `cwd` (`projects.mutate` with `ProjectConflictError` reuse).
7. **Ordered launch & tagging:**
   - If no `t3_binding` exists (or host/cwd changed): call `orchestration.launchThread`, immediately subscribe via `orchestration.subscribeThread` (must follow `launchThread`), then dispatch `thread.tag.set` (`"hermes-managed"`) right after subscribe completes. (Note: a brief ~100ms sidebar flash before `thread.tag.set` lands is an accepted stock-T3 tradeoff.)
   - If `t3_binding` exists: subscribe via `orchestration.subscribeThread` and dispatch `message.dispatch` (`createdBy: "user"`, `creationSource: "web"`, `dispatchMode: {type: "start_immediately"}`).
8. Stream live events through `projector.py` (dropping any `event.sequence <= last_sequence`) into Hermes UI callbacks.
9. **Interrupt & steer race handling:**
   - If Hermes receives `interrupt()` before `active_run_id` is observed: record a pending-interrupt flag and dispatch `thread.stop` as soon as `thread_id` is established (or immediately if `thread_id` is already known), settling with `interrupted=True`.
   - If Hermes receives a mid-turn steer while running: dispatch `message.dispatch` with `dispatchMode: {type: "steer_active", targetRunId: active_run_id}`. If T3 rejects `steer_active` because `targetRunId` already settled in the meantime, fall back to `dispatchMode: {type: "start_immediately"}` unless an interrupt was requested (in which case drop the steer).
10. On terminal run status (`completed`/`failed`/`interrupted`/`cancelled`/`aborted`): reconcile final transcript via `orchestration.getThreadProjection`, persist `t3_binding` (including `last_sequence`), and return turn result so Hermes persists transcript rows and wakes any parent session natively.

### Flow 2 — Harness Callback to `hermes-tools` HTTP

1. Remote or local T3 spawns a dedicated `*-hermes` provider instance.
2. Spawn wrapper reads `0600` host token file into `HERMES_TOOLS_TOKEN` (and unsets paid API key env vars) and launches the harness (or ACP shim / Pi extension).
3. Harness calls `POST https://<primary-vpn-host>/mcp` (or `http://<primary-vpn-ip>:<port>/mcp` inside WireGuard) with `Authorization: Bearer <host-token>` and expected `Host` header.
4. `hermes_tools_http.py` enforces: (a) streamed 1 MiB body limit + header size limit, (b) `Host` allowlist + empty `Origin` allowlist (`421`), (c) per-source auth-failure throttle (`429`), (d) constant-time full scan of SHA-256 token hashes on **every** MCP method (`initialize`, `tools/list`, `tools/call`) returning generic `401` on failure, (e) per-token tool allowlist + parameter whitelist + concurrency/rate cap (`429`), (f) per-call timeout + response size cap, and (g) redacted audit log.

---

## Failure modes

| Failure | Behavior |
| --- | --- |
| Primary T3 unreachable or client token expired (`401`) | Fail fast with actionable error naming `hermes t3 pair`; never loop or silently hang. Trigger configured Hermes fallback chain if applicable. |
| Peer link unreachable or plain-HTTP rejected (`PeerLinkError`) | Surface exact T3 reason (including HTTPS/tailnet link requirement); never fall back to SSH silently. |
| Cached peer token URL mismatch vs `peerLinks.list` | Refuse cached token, log security warning, re-pair via `peerLinks.pairClient` only if the new URL passes HTTPS/tailnet validation. |
| WebSocket disconnect mid-turn | Bounded exponential backoff reconnect (max 3 attempts over 15s); re-subscribe and deduplicate by `sequence > last_sequence`, reconciling via `orchestration.getThreadProjection`. |
| Harness silent/empty completion (e.g., Antigravity hourly OAuth expiry `#40369`/`#40386`) | If run ends `completed` with empty assistant output and no tool calls, mark `error` with actionable re-auth hint rather than silently returning an empty message. |
| `t3_binding` thread missing on resume | Clear stale binding, notify status rail once, start fresh thread cleanly. |
| `hermes-tools` server unreachable or tool rejected | Harness receives standard MCP error; T3 turn continues or reports tool error cleanly; Hermes builder run does not crash. |
| Unauthorized `hermes-tools` request, wrong `Host`, oversized body, or rate limit | Reject before touching any tool handler (`401`/`421`/`413`/`429`) and write redacted audit entry without logging presented token or arguments. |

---

## Trust boundaries (Security Gate)

### Boundary 1 — Hermes ↔ Primary T3 Server (loopback WebSocket)
- **Transport:** Loopback (`127.0.0.1`) HTTP/WebSocket on the primary host. Plugin independently refuses non-loopback/non-tailnet `http://` and never disables TLS verification.
- **AuthN/AuthZ:** Paired T3 client session token stored in `<HERMES_HOME>/plugin-data/t3-provider/tokens/<host>.json` (`0600`, dir `0700`). Pairing code accepted via stdin/masked prompt, never CLI argv; `wsTicket` minted per WS handshake so the long-lived Bearer token never appears in WS URLs or logs. Token expires after ~30 days; expiry surfaces a clear re-pair prompt (`hermes t3 pair`).
- **Account isolation:** Hermes runs under its service account and T3 runs under the operator user account. Zero cross-account filesystem sharing of token files or T3 state.

### Boundary 2 — Primary T3 ↔ Remote Peer T3 (private VPN/mesh)
- **Transport:** Enforced by BOTH stock T3 (`PeerLinks.ts:188-192`) and `plugins/t3-provider/rpc_client.py`: peer links MUST use **HTTPS** (internal-CA TLS reverse proxy) or a **Tailscale** address; plain HTTP over non-loopback/non-tailnet IPs is rejected.
- **AuthN/AuthZ:** T3 peer link (`access` chosen by operator when linking; Slice 1 coding builders require `full-access` or `auto` per host policy) + `peerLinks.pairClient` 3-minute one-time bootstrap credential (in memory only, serialized via per-peer lock, never logged or persisted) exchanged for a direct peer WS token pinned to `(environment_id, base_url)` and stored `0600`.
- **Data class:** Builder prompts, workspace paths, diffs, tool outputs, and assistant streams stay strictly inside the private home VPN/mesh; no third-party relay.

### Boundary 3 — Local & Remote Harnesses → Primary `hermes-tools` Streamable HTTP (NEW network boundary)
- **Threat model assumption (explicit):** Slice 1 builders run with `runtimeMode: "full-access"` under the T3 user account, so a prompt-injected harness can read its own `HERMES_TOOLS_TOKEN` env var or `0600` host token file and call `hermes-tools` directly. **Therefore, the HTTP server's allowlist, per-tool parameter guards, per-token scoping, and rate/concurrency limits are the primary security control — never rely on keeping the token secret from the harness.**
- **Network bind validation:** Disabled by default. When enabled, accepts **literal IP addresses only** (rejects hostnames, `0.0.0.0`, `::`, IPv4-mapped forms `::ffff:...`, and any address not in loopback, RFC1918, ULA, or CGNAT), AND verifies the literal IP is assigned to a local network interface on the host. When placed behind a loopback TLS reverse proxy, `source_ip` logs the proxy loopback address (trusted `X-Forwarded-For` is ignored unless explicitly enabled).
- **DNS rebinding defense:** `TransportSecuritySettings(enable_dns_rebinding_protection=True, allowed_hosts=[configured_host, f"{configured_host}:{port}"], allowed_origins=[])` rejects mismatched `Host` headers (`421`) and browser `Origin` headers.
- **AuthN & revocation:** Mandatory `Authorization: Bearer <token>` enforced on **all** MCP methods (`initialize`, `tools/list`, `tools/call`) before routing. Per-host 256-bit random tokens (`secrets.token_urlsafe(32)`) stored only as SHA-256 hashes in `hermes-tools-tokens.json` (`0600`). Constant-time comparison iterates across **all** non-revoked hashes without early exit and returns a generic `401` (zero `host_id` leak). File mtime / `SIGHUP` hot-reload makes `hermes t3 tools-token revoke <host>` effective immediately. Failed auth attempts are rate-limited (`429`, default 20 failures per 60s window, keyed by client IP — or by rightmost untrusted `X-Forwarded-For` IP only when `trusted_proxy_loopback: true` is explicitly enabled behind a loopback TLS reverse proxy; otherwise keyed by socket peer IP).
- **AuthZ — Frozen Slice 1 tool allowlist (5 read-only/stateless tools only):**
  Imported and strictly filtered from `agent/transports/hermes_tools_mcp_server.EXPOSED_TOOLS` (asserted equal in unit tests), further intersected with each token's `allowed_tools` subset:
  1. `skills_list` (whitelisted arg: `category`)
  2. `skill_view` (whitelisted args: `name`, `file_path`)
  3. `web_search` (whitelisted args: `query`, `limit`)
  4. `web_extract` (whitelisted args: `urls`, `char_limit`; relies on `tools/web_tools.py` `async_is_safe_url` private/tailnet SSRF guard, verified by negative test; note DNS TOCTOU inherent to pre-connect check)
  5. `vision_analyze` (HTTP-wrapped: whitelisted args `image_url`, `question`, `region`; parses URL scheme via `urllib.parse.urlsplit` case-insensitively and **accepts only `http`, `https`, or `data`** — blocking `file://`, absolute paths, `~`, and relative paths — AND validates `http`/`https` targets through `async_is_safe_url` with redirect validation so a harness cannot read gateway-host files or SSRF internal/tailnet endpoints, verified by negative test)
  - **Hard-excluded in Slice 1 (never mounted over HTTP):** `terminal`, `execute_code`, `read_file`, `write_file`, `patch`, `search_files`, `memory`, `skill_manage`, `delegate_task`, `cronjob_manage`, `manage_connections`, `browser_exec`, `computer_use`, `text_to_speech` (arbitrary `output_path` write), `image_generate` (disk output / unnecessary for builders), `intercom` (confused-deputy prompt injection into operator sessions without per-spawn parent-only claim), and all 12 `kanban_*` tools (process-env `HERMES_KANBAN_TASK` gating is unset in a shared gateway server; deferred to Slice 2 with signed per-spawn task claims).
- **Resource caps & redacted audit logging:** Streamed request body cap 1 MiB (`413`, enforced on body bytes not just `Content-Length`), HTTP header size cap, Uvicorn `limit_concurrency` + per-token concurrency cap (default 4) + per-token sliding-window rate limit (default 60 req/min, `429`), response size cap (256 KiB), per-call timeout (default 60s), and stateless HTTP mode (no unbounded SSE session accumulation). Audit log records `{timestamp, source_ip, host_id, method, tool_name, arg_bytes, ok, status_code, duration_ms}` and **never** logs `Authorization` headers, token values, or tool argument contents.

### Boundary 4 — Host Provider Shims & Token Files (`*-hermes` instances)
- **Zero secrets in T3 `settings.json`:** Token values live only in per-host `0600` files owned by the T3 user account, provisioned via `hermes t3 tools-token create` and read at spawn time by `token-wrapper.sh` or `acp_mcp_shim.py`. Codex uses `bearer_token_env_var="HERMES_TOOLS_TOKEN"` (never literal token in `launchArgs`).
- **No paid API key fallback:** `acp_mcp_shim.py` unsets `XAI_API_KEY` before both `os.execv` and `Popen`; `token-wrapper.sh.tmpl` unsets `OPENAI_API_KEY` (Codex) and `ANTHROPIC_API_KEY` (Claude) so subscription harnesses never silently bill API keys.
- **Shim hardening:** `acp_mcp_shim.py` validates `HERMES_SHIM_REAL_BIN` is absolute, not resolving to the shim itself, and not world-writable; preserves `argv` verbatim without adding `--agent`; replaces any existing `hermes-tools` entry in `params.mcpServers` instead of duplicating; passes malformed lines byte-exact. Journey 4 verifies T3's logs and SQLite DB do not persist the injected Bearer token.
- **Public-repo hygiene:** Zero private hostnames, private IPs, usernames, emails, secrets, or internal tracker IDs anywhere in `integrate/t3-provider`.

---

## Slice 1 Item Breakdown (for Groom & Build)

1. **Item 1 (`t3p-1-core-seam`):** Generic `agent/delegated_runtime.py` registry + core call-site refactor (`agent_init.py`, `conversation_loop.py`, compression, `conversation_compression_checkpoint.py`, `background_review.py`, `turn_recovery.py`, `interrupt_control.py` replacing `_ic_codex_method`, `plugins_context.py`) + unit tests verifying zero regression on `codex_app_server`.
2. **Item 2 (`t3p-2-hermes-tools-http`):** Authenticated `hermes-tools` Streamable HTTP server (`agent/transports/hermes_tools_http.py`, `gateway/hermes_tools_http_lifecycle.py`) with literal-IP bind guard, `Host` allowlist, full-scan hashed per-host Bearer auth + mtime/SIGHUP revocation reload, `hermes t3 tools-token` store helper, strict 5-tool Slice 1 allowlist + parameter/URL guards, rate/concurrency/body caps, redacted audit log, and security tests.
3. **Item 3 (`t3p-3-host-shims`):** Hardened `acp_mcp_shim.py` (Antigravity 1x quota + Grok with `XAI_API_KEY` unset), `hermes-mcp-ext.ts` (Pi / Oh My Pi extension), `token-wrapper.sh.tmpl` (with paid-key unsets), and unit/smoke tests.
4. **Item 4 (`t3p-4-plugin-rpc-projector`):** `plugins/t3-provider/` model route grammar, Effect-RPC v2 WebSocket client (`rpc_client.py` with HTTPS/tailnet guard, `peerLinks.list` + serialized in-memory `peerLinks.pairClient` + URL-pinned tokens + `peerLinks.subscribeThread`), event projector (`projector.py` with `sequence` dedupe), and mock-WS contract tests.
5. **Item 5 (`t3p-5-runtime-cli-e2e`):** `plugins/t3-provider/runtime.py` (per-session lock, pre-run interrupt buffer, steer-race fallback), `cli.py` (`hermes t3 pair` / `status` / `tools-token {create,revoke,list}`), plugin manifest wiring, user/agent docs (`docs/t3-provider/usage.md`), and end-to-end disposable-server verification across all 4 Slice 1 journeys.

---

## Verify (Journeys & Acceptance)

Every item runs unit + lint + syntax checks in its proof bundle. Final Slice 1 end-to-end verification before Release Gate exercises four concrete journeys against disposable T3 servers:

1. **Journey 1 — Visible local builder subsession (Oh My Pi + Antigravity 1x quota):** A Hermes parent spawns a `delegate_task` child with `t3/omp/<model>` and `t3/antigravity/<model>`. Verify: live streaming deltas + tool cards appear in Hermes callbacks, `agy` runs without `--agent`, both invoke `skills_list` against authenticated `hermes-tools` HTTP, thread receives `hermes-managed` tag, and parent wakes natively with the final reply.
2. **Journey 2 — Multi-turn resume, interrupt, and steer:** Start a long T3-backed Hermes session, trigger Hermes `interrupt()` mid-run (`thread.stop` → `interrupted`), send a follow-up turn (`message.dispatch` on the same bound `t3ThreadId`), verify coherent continuation, `sequence` dedupe, and persisted `t3_binding`.
3. **Journey 3 — Remote peer execution (`0.1.14` ↔ `0.1.13`) + cross-host `hermes-tools` callback:** Route `t3/<peer>/codex/<model>` through primary T3 `peerLinks.list` + `peerLinks.pairClient`, launch on the remote peer, verify remote harness calls primary host's authenticated `hermes-tools` HTTP over private VPN, and verify live streaming + `hermes-managed` tag.
4. **Journey 4 — Security boundary negative checks:** Verify `401` on missing/invalid/revoked Bearer token across `initialize`/`tools/list`/`tools/call`, `429` on auth-failure burst and per-token rate limit, `421` on invalid `Host` header, `413` on streamed >1 MiB body, refusal to bind to `0.0.0.0`/`::`/hostnames, exact 5-tool allowlist (denies `terminal`, `write_file`, `memory`, `text_to_speech`, `image_generate`, `intercom`, `kanban_*`), `vision_analyze` rejection of `file://` and local paths, `web_extract` refusal of private/tailnet URLs, `0600` permissions on token files, canary-token grep proving zero token leakage in Hermes audit logs, T3 logs, T3 SQLite DB, and T3 `settings.json`, and paid API key unset tests (`XAI_API_KEY`, `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`).
