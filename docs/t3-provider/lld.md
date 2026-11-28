# LLD — T3 Code as a Delegated-Loop Provider

- Slug: `t3-provider`
- HLD: [hld.md](hld.md)
- Trial proof: [poc/poc.md](poc/poc.md)
- Tickets this LLD covers: Slice 1 items T3P-1 through T3P-5 (tracked in external project tracker)
- Date: `2026-11-28`

---

## Paths / modules

### 1. Core delegated-loop seam (minimal, upstreamable; zero T3 code)

| File | Change |
| --- | --- |
| `agent/delegated_runtime.py` *(new)* | `DelegatedRuntimeSpec` dataclass + thread-safe registry (`register_delegated_runtime`, `get_delegated_runtime`, `is_delegated_runtime`, `registered_delegated_api_modes`) + built-in registration for `codex_app_server`. |
| `agent/agent_init.py` | `_resolve_api_mode()` accepts `is_delegated_runtime(api_mode)`; `_parse_compression_config()` checks `spec.refuses_checkpoint_required` instead of hard-coding `"codex_app_server"`. |
| `agent/conversation_loop.py` | `_turn_without_loop()` dispatches via `get_delegated_runtime(agent.api_mode)` to `spec.run_turn(...)` and runs `spec.activate_fallback(agent, result)` when configured. |
| `agent/conversation_compression.py`, `agent/conversation_compression_checkpoint.py`, `agent/turn_context_compaction.py`, `agent/background_review.py` | Query `get_delegated_runtime(api_mode)` traits (`owns_authoritative_thread`, `supports_hermes_compaction`, `background_review_fallback_mode`) instead of comparing `api_mode == "codex_app_server"`. |
| `agent/interrupt_control.py` | Expose a generic `register_interrupt_hook` / callback forwarding so an active delegated runtime receives `interrupt()` / `steer()` signals immediately (not only at poll boundaries). |
| `hermes_cli/plugins_context.py` | Add `ctx.register_delegated_runtime(spec)` so bundled/user plugins register delegated runtimes cleanly with capability gating and unload cleanup. |
| `tests/agent/test_delegated_runtime.py` *(new)* | Unit tests covering registry, `codex_app_server` parity, plugin delegated runtime dispatch, interrupt forwarding, and fallback handoff. |

### 2. Bundled opt-in T3 provider plugin (`plugins/t3-provider/`)

| File | Responsibility |
| --- | --- |
| `plugins/t3-provider/plugin.yaml` | Opt-in bundled plugin manifest (disabled by default); declares `providers` + `delegated_runtime` + `cli` registration. |
| `plugins/t3-provider/__init__.py` | `register(ctx)`: registers provider `t3` (`api_mode="t3_delegated"`), registers `DelegatedRuntimeSpec` for `t3_delegated`, registers `hermes t3 pair` / `hermes t3 status` CLI commands. |
| `plugins/t3-provider/model_route.py` | Parses and validates `t3/<host>/<provider>/<model>` and 3-part shorthand `t3/<provider>/<model>` (defaulting to configured local host alias); maps `<provider>` to `<provider>-hermes` (or configured `instance_map`). |
| `plugins/t3-provider/config.py` | Typed config loader (`t3_provider` section in `config.yaml`), token-path resolver (`<HERMES_HOME>/plugin-data/t3-provider/tokens/<host>.token`), strict `0600` file permission check on read/write. |
| `plugins/t3-provider/rpc_client.py` | Async Effect-RPC v2 (`RpcSerialization.layerJson`) WebSocket client: `POST /oauth/token` pairing exchange, `POST /api/auth/websocket-ticket/rpc` ticket mint, `GET /ws?orchestrationProtocol=2`, `Request`/`Chunk`/`Ack`/`Exit`/`Ping`/`Pong`/`Interrupt` state machine, bounded reconnect, `peerLinks.list` + `peerLinks.pairClient` direct peer WebSocket bootstrap (with `peerLinks.subscribeThread` read fallback). |
| `plugins/t3-provider/projector.py` | Stateful projector translating `OrchestrationV2ThreadStreamItem` (`kind: "snapshot" | "event" | "synchronized"`) into Hermes streaming callbacks (`stream_callback`, `tool_progress_callback`, `status_callback`) and OpenAI-shaped transcript rows with deterministic `call_id`s and message-alternation guarantees. |
| `plugins/t3-provider/runtime.py` | Implements `run_t3_delegated_turn(...)`: resolves host & peer connection, ensures T3 project for `cwd` (idempotent create/reuse on `ProjectConflictError`), launches or resumes bound T3 thread (`t3_binding` in session `model_config`), tags thread `hermes-managed` via `thread.tag.set`, streams events until settled, forwards Hermes interrupt (`thread.stop`) and mid-turn steer (`message.dispatch` with `steer_active`), persists updated `t3_binding`, and surfaces harness failures (including silent/empty completions and auth drops) cleanly. |
| `plugins/t3-provider/cli.py` | `hermes t3 pair [--url ...] [--label ...]`: exchanges one-time pairing code via stdin/masked prompt (never argv in logs), saves `0600` token, verifies `/ws?orchestrationProtocol=2`. `hermes t3 status`: checks primary + peer reachability and `*-hermes` instances. |
| `plugins/t3-provider/tests/` | Unit + mock-WebSocket contract tests covering model grammar, Effect-RPC v2 framing/Ack/Ping/Interrupt, `ProjectConflictError` reuse, `peerLinks.pairClient` flow, event projection, alternation invariants, and failure surfacing. |

### 3. Authenticated `hermes-tools` Streamable HTTP endpoint

| File | Responsibility |
| --- | --- |
| `agent/transports/hermes_tools_http.py` *(new)* | ASGI/Starlette/Uvicorn Streamable HTTP server wrapping the curated Slice 1 allowlist from `hermes_tools_mcp_server.py` (with full builtin + plugin tool discovery, including `intercom` when enabled). Enforces strict bind-IP validation, `TransportSecuritySettings` `Host` allowlist (DNS-rebinding protection), constant-time per-host Bearer token authentication, request size cap, and structured audit logging (source IP, host ID, tool name, status — never tokens or tool secrets). |
| `gateway/hermes_tools_http_lifecycle.py` *(new)* | Opt-in lifecycle helper started by `hermes-gateway` (disabled unless `hermes_tools_http.enabled: true` and an explicit private interface IP + token store path are configured), plus standalone CLI entry point (`python -m agent.transports.hermes_tools_http`) for isolated testing or dedicated-unit deployment. |
| `tests/agent/test_hermes_tools_http.py` *(new)* | Security and functional tests: 401 on missing/wrong/malformed Bearer token, 421 on invalid `Host` header, strict Slice 1 allowlist enforcement (denies `terminal`, `write_file`, `patch`, `read_file`, `memory`), per-host token isolation, and `skills_list` round-trip. |

### 4. Host shims & Pi/Oh My Pi extension (distributed in plugin assets)

| File | Responsibility |
| --- | --- |
| `plugins/t3-provider/assets/acp_mcp_shim.py` | Stdio ACP shim for `antigravity-hermes` and `grok-hermes`. Non-ACP calls `os.execv` the real binary unchanged; ACP calls (`acp` or `agent stdio`) inject the authenticated `hermes-tools` HTTP server into `session/new`, `session/load`, and `session/resume` `params.mcpServers` without adding `--agent`. Reads Bearer token from `0600` `HERMES_TOOLS_TOKEN_FILE` at runtime; never logs headers or tokens. |
| `plugins/t3-provider/assets/hermes-mcp-ext.ts` | Zero-dependency Pi / Oh My Pi `--extension` module bridging Streamable HTTP `hermes-tools` into `pi.registerTool(...)` using `const Type = pi.typebox?.Type ?? pi.typebox` and `Type.Unknown()` fallback. Reads `HERMES_TOOLS_URL` and `HERMES_TOOLS_TOKEN` from spawn wrapper env. |
| `plugins/t3-provider/assets/token-wrapper.sh.tmpl` | 4-line spawn wrapper template for `codex-hermes`, `claude-hermes`, `omp-hermes`, `opencode-hermes`: loads `0600` token file into env at spawn time so T3 `settings.json` stays secret-free. |
| `plugins/t3-provider/tests/test_acp_mcp_shim.py` | Unit tests verifying non-ACP passthrough, `session/new`/`load`/`resume` injection, no `--agent` mutation, malformed JSON passthrough, and zero secret leakage in logs. |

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

`run_turn` signature matches `run_codex_app_server_turn`:
`(agent, *, user_message: str, original_user_message: Any, messages: list[dict[str, Any]], effective_task_id: str | None, should_review_memory: bool, turn_id: Any) -> dict[str, Any]`.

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
- Otherwise (3-part shorthand `t3/<provider>/<model>` where `<provider>` is in known providers/instance_map), `host = config.local_host_alias`, `provider = seg[0]`, `model = "/".join(seg[1:])`.
- Reject empty host/provider/model or unknown host with a clear configuration error before opening any socket.

### 3. T3 Effect-RPC v2 Wire Contract (`plugins/t3-provider/rpc_client.py`)

Verified in [poc/poc.md](poc/poc.md) against `0.1.14-nightly` and `0.1.13` (`orchestrationProtocol=2`):

- **Pairing exchange:** `POST /oauth/token` (`application/x-www-form-urlencoded`) with `grant_type=urn:ietf:params:oauth:grant-type:token-exchange`, `subject_token=<code>`, `subject_token_type=urn:t3:params:oauth:token-type:environment-bootstrap`, `requested_token_type=urn:t3:params:oauth:token-type:access_token`, `client_label=<label>`.
- **WebSocket upgrade:** `GET /ws?orchestrationProtocol=2&wsTicket=<ticket>` (minted via `POST /api/auth/websocket-ticket/rpc` with `Authorization: Bearer <access_token>`) or direct `Authorization: Bearer <access_token>` header.
- **Frames:**
  - Outbound: `Request` (`{_tag, id, tag, payload, headers: []}`), `Ack` (`{_tag, requestId}`), `Interrupt` (`{_tag, requestId}`), `Pong` (`{_tag}`).
  - Inbound: `Chunk` (`{_tag, requestId, values}`), `Exit` (`{_tag, requestId, exit}`), `Ping` (`{_tag}`).
- **Methods used:**
  - `server.getSettings` → verify `hiddenThreadTags` contains configured tag (default `"hermes-managed"`).
  - `projects.mutate` (`type: "project.create"`) → idempotent workspace project creation/reuse (`ProjectConflictError` returns existing `projectId`).
  - `orchestration.launchThread` → starts new T3 thread with `modelSelection: {instanceId, model}`, `runtimeMode` (default `"full-access"` for builders, configurable), `interactionMode: "default"`, `workspaceStrategy: {type: "root"}` (or configured worktree strategy), `initialMessage`.
  - `orchestration.dispatchCommand`:
    - `type: "thread.tag.set"` (`tag`, `tagged: true`)
    - `type: "thread.stop"` (`reason`)
    - `type: "run.interrupt"` (`runId`, `reason`)
    - `type: "message.dispatch"` (`messageId`, `createdBy: "user"`, `creationSource: "web"`, `dispatchMode: {type: "start_immediately"}` or `{type: "steer_active", targetRunId}`, `text`, `attachments: []`)
  - `orchestration.subscribeThread` (`{threadId}`) — called **after** `launchThread` returns; yields `kind: "snapshot" | "event" | "synchronized"`.
  - `orchestration.getThreadProjection` (`{threadId}`) — authoritative catch-up on reconnect or turn completion.
  - `peerLinks.list` → discover peer `environmentId`, `label`, `urls`, `status`.
  - `peerLinks.pairClient` (`{environmentId}`) → mints short-lived bootstrap credential for direct peer WebSocket.
  - `peerLinks.subscribeThread` (`{environmentId, threadId}`) → verified fallback stream relay.

### 4. Event Projection Mapping (`plugins/t3-provider/projector.py`)

| T3 `OrchestrationV2` event / `turnItem.type` | Hermes projection |
| --- | --- |
| `run.updated` (`preparing` / `starting` / `running`) | Emit Hermes busy/status update; track `active_run_id`. |
| `turn-item.updated` (`type: "assistant_message"`) | Compute incremental text delta against last seen length per `itemId`; invoke `agent.stream_callback(delta)`. |
| `turn-item.updated` (`type: "reasoning"`) | Forward to reasoning/thinking stream callback when enabled. |
| `turn-item.updated` (`type: "command_execution"` / `"file_change"` / `"file_search"` / `"web_search"` / tool items) | Emit Hermes tool-start / tool-complete progress callback with deterministic `call_id = f"t3_{item_id}"` and sanitized preview; append matching assistant `tool_calls` + `tool` transcript rows on turn completion. |
| `turn-item.updated` (`type: "approval_request"` / `"user_input_request"`) | Surface clear diagnostic/actionable error if unattended builder blocks on interactive approval. |
| `run.updated` (`completed` / `failed` / `interrupted` / `cancelled` / `aborted`) | Reconcile final assistant text + tool items against `orchestration.getThreadProjection`, enforce user/assistant alternation, return turn result. |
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
  - Paired T3 client tokens: `<HERMES_HOME>/plugin-data/t3-provider/tokens/<host>.json` (`0600`, directory `0700`), containing `{access_token, expires_at, environment_id, base_url}`.
  - `hermes-tools` server token map: `<HERMES_HOME>/plugin-data/t3-provider/hermes-tools-tokens.json` (`0600`), mapping `host_id -> sha256(token)` (hashed at rest on the server; plaintext `0600` per-host token file lives only on the respective host for its spawn wrapper).

---

## Flows

### Flow 1 — Local or Remote Builder Subsession (`delegate_task` or interactive chat)

1. Parent session (or operator) selects model `t3/<host>/<provider>/<model>` (or shorthand `t3/<provider>/<model>`).
2. `AIAgent` resolves provider `t3` → `api_mode="t3_delegated"` via `_resolve_api_mode()`.
3. On turn entry, `_turn_without_loop()` looks up `t3_delegated` in `agent/delegated_runtime.py` and invokes `run_t3_delegated_turn()`.
4. `runtime.py` resolves `<host>`:
   - **Local host:** connects to primary T3 WS using the local paired client token.
   - **Remote peer host:** queries `peerLinks.list` on primary T3, finds matching peer by alias/`environmentId`, checks cached direct peer token (or calls `peerLinks.pairClient` and exchanges the 3-minute credential at the peer's HTTPS/tailnet URL), and opens direct peer WS.
5. Ensures a T3 project exists for `cwd` (`projects.mutate` with `ProjectConflictError` reuse).
6. If no `t3_binding` exists (or host/cwd changed): calls `orchestration.launchThread`, then immediately subscribes (`orchestration.subscribeThread`) and tags the thread (`thread.tag.set` with `"hermes-managed"`).
7. If `t3_binding` exists: subscribes (`orchestration.subscribeThread`) and sends the new user turn via `orchestration.dispatchCommand` (`type: "message.dispatch"`, `createdBy: "user"`, `creationSource: "web"`, `dispatchMode: {type: "start_immediately"}`).
8. Streams live events through `projector.py` into Hermes UI callbacks (updating sidebar busy state, live assistant deltas, and tool-call cards).
9. If Hermes receives a user interrupt during streaming: interrupt hook dispatches `thread.stop` to T3 and settles cleanly with `interrupted=True`.
10. If Hermes receives a mid-turn steer while running: dispatches `message.dispatch` with `dispatchMode: {type: "steer_active", targetRunId: active_run_id}`.
11. On terminal run status (`completed`/`failed`/`interrupted`): reconciles final transcript via `orchestration.getThreadProjection`, persists `t3_binding`, and returns turn result so Hermes persists transcript rows and wakes any parent session natively.

### Flow 2 — Harness Callback to `hermes-tools` HTTP

1. Remote or local T3 spawns a dedicated `*-hermes` provider instance.
2. Spawn wrapper reads `0600` host token file into env (`HERMES_TOOLS_TOKEN`) and launches the harness (or ACP shim / Pi extension).
3. Harness calls `POST https://<primary-vpn-host>/mcp` (or `http://<primary-vpn-ip>:<port>/mcp` inside WireGuard) with `Authorization: Bearer <host-token>` and expected `Host` header.
4. `hermes_tools_http.py` validates `Host` header (DNS-rebinding guard), hashes the presented Bearer token with SHA-256 and compares in constant time (`hmac.compare_digest`) against `hermes-tools-tokens.json`, logs `{source_ip, host_id, tool_name, status}`, executes only tools in the strict Slice 1 allowlist, and returns the MCP JSON-RPC response.

---

## Failure modes

| Failure | Behavior |
| --- | --- |
| Primary T3 unreachable or client token expired (`401`) | Fail fast with actionable error naming `hermes t3 pair`; do not loop or silently hang. Trigger configured Hermes fallback chain if applicable. |
| Peer link unreachable or plain-HTTP rejected (`PeerLinkError`) | Surface exact T3 reason (including HTTPS/tailnet link requirement); never fall back to SSH silently. |
| WebSocket disconnect mid-turn | Bounded exponential backoff reconnect (max 3 attempts over 15s); re-subscribe and reconcile via `orchestration.getThreadProjection` so a completed turn is never lost. |
| Harness silent/empty completion (e.g., Antigravity hourly OAuth expiry `#40369`/`#40386`) | If run ends `completed` with empty assistant output and no tool calls, mark `error` with actionable re-auth hint rather than silently returning an empty message. |
| `t3_binding` thread missing on resume | Clear stale binding, notify status rail once, start fresh thread cleanly. |
| `hermes-tools` server unreachable from harness | Harness receives standard MCP connection error; T3 turn continues or reports tool error cleanly; Hermes builder run does not crash. |
| Unauthorized `hermes-tools` request or wrong `Host` header | Reject with `401` (bad/missing token) or `421` (bad `Host`) before touching any tool handler; log rejected source IP and reason without logging the presented token. |

---

## Trust boundaries (Security Gate)

### Boundary 1 — Hermes ↔ Primary T3 Server (loopback WebSocket)
- **Transport:** Loopback (`127.0.0.1`) HTTP/WebSocket on the primary host.
- **AuthN/AuthZ:** Paired T3 client session token stored in `<HERMES_HOME>/plugin-data/t3-provider/tokens/<host>.json` (`0600`, dir `0700`), exchanged once via `POST /oauth/token` from an operator-minted pairing code. Never reuses T3's MCP token.
- **Secret handling:** Pairing code accepted via stdin/masked prompt, never CLI flags in shell history or logs; `wsTicket` minted per WS handshake when supported so the long-lived Bearer token does not appear in WebSocket URLs or access logs.
- **Account isolation:** Hermes runs under its service account and T3 runs under the operator user account. Zero cross-account filesystem sharing of token files or T3 state.

### Boundary 2 — Primary T3 ↔ Remote Peer T3 (private VPN/mesh)
- **Transport:** Enforced by stock T3 (`PeerLinks.ts:188-192`): peer link MUST use **HTTPS** (internal-CA TLS reverse proxy) or a **Tailscale** address; plain HTTP over non-loopback/non-tailnet IPs is rejected by T3 itself.
- **AuthN/AuthZ:** T3 peer link (`access` scoped by operator at link time) + `peerLinks.pairClient` 3-minute one-time bootstrap credential exchanged for a direct peer WS token stored `0600` under `<HERMES_HOME>/plugin-data/t3-provider/tokens/<peer>.json`.
- **Data class:** Builder prompts, workspace paths, diffs, tool outputs, and assistant streams stay strictly inside the private home VPN/mesh; no third-party relay.

### Boundary 3 — Local & Remote Harnesses → Primary `hermes-tools` Streamable HTTP (NEW network boundary)
- **Network exposure:** Disabled by default. When enabled, refuses to bind to `0.0.0.0`, `::`, or any non-private/non-loopback/non-VPN address. Recommended production exposure: bind to loopback behind the host's mesh-only TLS reverse proxy, or bind directly to the WireGuard VPN interface IP only (never LAN/WAN).
- **DNS rebinding defense:** `TransportSecuritySettings(enable_dns_rebinding_protection=True, allowed_hosts=[configured_host], allowed_origins=[])` rejects any mismatched `Host` header (`421`) and any browser `Origin`.
- **AuthN:** Mandatory `Authorization: Bearer <token>` on every request; per-host 256-bit random tokens (`secrets.token_urlsafe(32)`). Server stores only SHA-256 hashes (`hermes-tools-tokens.json`, `0600`) and validates via `hmac.compare_digest` — token compromise on one remote host can be revoked independently without rotating other hosts.
- **AuthZ (strict Slice 1 tool allowlist):** Only an explicit frozen allowlist is registered:
  - Read/stateless: `skills_list`, `skill_view`, `web_search`, `web_extract`, `vision_analyze`, `image_generate`, `text_to_speech`.
  - Explicit-ID coordination: `intercom` (send/check by explicit target), `kanban_show`, `kanban_list`, `kanban_comment`, `kanban_heartbeat`, `kanban_complete`, `kanban_block`, `kanban_request_review`, `kanban_request_changes`, `kanban_schedule`, `kanban_create`, `kanban_unblock`, `kanban_link`.
  - **Hard-excluded over network:** `terminal`, `execute_code`, `read_file`, `write_file`, `patch`, `search_files`, `memory` (writes), `skill_manage`, `delegate_task`, `cronjob_manage`, `manage_connections`, `browser_exec`, `computer_use`. Any tool not in the explicit allowlist is never mounted.
- **Request limits & logging:** Max HTTP body 1 MiB; per-call execution timeout enforced; audit log records `{timestamp, source_ip, host_id, method, tool_name, ok, duration_ms}` and never logs `Authorization` headers, token values, or tool secret arguments.

### Boundary 4 — Host Provider Shims & Token Files (`*-hermes` instances)
- **Zero secrets in T3 `settings.json`:** Token values live only in per-host `0600` files owned by the T3 user account, read at spawn time by `token-wrapper.sh` or `acp_mcp_shim.py`.
- **No environment leakage to paid APIs:** `grok-hermes` wrapper explicitly unsets `XAI_API_KEY` so Grok runs strictly through the subscription login.
- **Process/command hygiene:** `acp_mcp_shim.py` executes a configured absolute `HERMES_SHIM_REAL_BIN` (never shell-expanded), preserves `argv` verbatim without adding `--agent`, and only modifies JSON-RPC `session/new`, `session/load`, and `session/resume` `params.mcpServers`.
- **Public-repo hygiene:** Zero hostnames, mesh IPs, usernames, emails, secrets, or internal tracker IDs anywhere in `integrate/t3-provider`.

---

## Slice 1 Item Breakdown (for Groom & Build)

1. **Item 1 (`t3p-1-core-seam`):** Generic `agent/delegated_runtime.py` registry + core call-site refactor (`agent_init.py`, `conversation_loop.py`, compression, `background_review.py`, `interrupt_control.py`, `plugins_context.py`) + unit tests verifying zero regression on `codex_app_server`.
2. **Item 2 (`t3p-2-hermes-tools-http`):** Authenticated `hermes-tools` Streamable HTTP server (`agent/transports/hermes_tools_http.py`, `gateway/hermes_tools_http_lifecycle.py`) with bind-address guard, `Host` allowlist, hashed per-host Bearer auth, strict Slice 1 allowlist, audit logging, and security tests.
3. **Item 3 (`t3p-3-host-shims`):** `acp_mcp_shim.py` (Antigravity 1x quota + Grok), `hermes-mcp-ext.ts` (Pi / Oh My Pi extension), `token-wrapper.sh.tmpl`, and unit/smoke tests.
4. **Item 4 (`t3p-4-plugin-rpc-projector`):** `plugins/t3-provider/` model route grammar, Effect-RPC v2 WebSocket client (`rpc_client.py` including `peerLinks.list` + `peerLinks.pairClient` + `peerLinks.subscribeThread`), event projector (`projector.py`), and mock-WS contract tests.
5. **Item 5 (`t3p-5-runtime-cli-e2e`):** `plugins/t3-provider/runtime.py`, `cli.py` (`hermes t3 pair` / `hermes t3 status`), plugin manifest wiring, user/agent docs (`docs/t3-provider/usage.md`), and end-to-end disposable-server verification across all 4 Slice 1 journeys.

---

## Verify (Journeys & Acceptance)

Every item runs unit + lint + type/syntax checks in its proof bundle. Final Slice 1 end-to-end verification before Release Gate exercises four concrete journeys against disposable T3 servers:

1. **Journey 1 — Visible local builder subsession (Oh My Pi + Antigravity 1x quota):** A Hermes parent spawns a `delegate_task` child with `t3/omp/<model>` and `t3/antigravity/<model>`. Verify: live streaming deltas + tool cards appear in Hermes callbacks, `agy` runs without `--agent`, both invoke `skills_list` against authenticated `hermes-tools` HTTP, thread receives `hermes-managed` tag, and parent wakes natively with the final reply.
2. **Journey 2 — Multi-turn resume, interrupt, and steer:** Start a long T3-backed Hermes session, trigger Hermes `interrupt()` mid-run (`thread.stop` → `interrupted`), then send a follow-up turn (`message.dispatch` on the same bound `t3ThreadId`) and verify coherent continuation and persisted `t3_binding`.
3. **Journey 3 — Remote peer execution (`0.1.14` ↔ `0.1.13`) + cross-host `hermes-tools` callback:** Route `t3/<peer>/codex/<model>` through primary T3 `peerLinks.list` + `peerLinks.pairClient`, launch on the remote peer, verify remote harness calls primary host's authenticated `hermes-tools` HTTP over private VPN, and verify live streaming + `hermes-managed` tag.
4. **Journey 4 — Security boundary negative checks:** Verify `401` on missing/invalid/revoked Bearer token, `421` on invalid `Host` header, refusal to bind to `0.0.0.0`, exclusion of `terminal`/`write_file`/`memory` from `tools/list` and `tools/call`, `0600` file permissions on token files, and zero secret strings in logs or T3 `settings.json`.
