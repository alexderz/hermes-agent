# PoC — T3 Code Delegated-Loop WebSocket, MCP Injection, and Peer-Link Skew

- Date: `2026-11-28`
- HLD: [../hld.md](../hld.md)
- Ticket: `n/a` (tracked in external project tracker)

## Question

Before locking the Low-Level Design for `t3-provider`, retire four concrete architectural risks against stock, unmodified T3 Code servers using isolated disposable `--base-dir` instances:

1. **WebSocket client pairing, Effect-RPC v2 streaming, tagging, interrupt, and follow-up:** Can a Python client exchange a one-time T3 pairing code (`POST /oauth/token`), connect to `/ws?orchestrationProtocol=2`, launch a thread, tag it (`thread.tag.set` + `hiddenThreadTags`), stream live `OrchestrationV2ThreadStreamItem` events, interrupt an active run (`thread.stop`), and resume the same thread (`message.dispatch`)?
2. **Pi / Oh My Pi (`omp-hermes`) and Antigravity (`antigravity-hermes`) authenticated HTTP MCP injection:** Can stock T3 Code inject a WireGuard/VPN-bound Streamable HTTP `hermes-tools` server with Bearer auth into (a) Oh My Pi via `launchArgs: "--extension ..."` and (b) Antigravity via a basename-preserving stdio ACP shim (`agy`) without passing `--agent` (preserving 1x quota)?
3. **Primary-to-peer version skew (`0.1.14-nightly` ↔ `0.1.13`) and remote MCP callback:** Do `peerLinks.link`, `peerLinks.list`, `peerLinks.pairClient`, direct peer WebSocket, `peerLinks.subscribeThread`, and remote harness → primary `hermes-tools` HTTP calls work across a one-minor-version skew?
4. **`hermes-tools` standalone vs gateway tool registration:** What causes standalone `hermes_tools_mcp_server.py` to register only 5 of 19 curated tools, and how many tools register when plugin discovery runs?

## Setup

- Disposable T3 servers on isolated temporary directories (`--base-dir`) and scratch ports; zero live T3 config or live Hermes config touched.
- Primary T3 server: `0.1.14-nightly.20261128.5372` (`orchestrationProtocolVersion=2`).
- Remote peer T3 server: `0.1.13` (`orchestrationProtocolVersion=2`).
- Temporary `hermes-tools` Streamable HTTP server bound solely to the primary host's private VPN interface with `0600` Bearer token validation and strict `Host` header enforcement (`TransportSecuritySettings`).
- All temporary servers, tunnels, throwaway directories, and tokens were stopped and deleted immediately after verification.

## Findings

### 1. Pairing, Effect-RPC v2 framing, streaming, tagging, interrupt, and follow-up — PROVEN

- **Token exchange:** `POST /oauth/token` with `grant_type=urn:ietf:params:oauth:grant-type:token-exchange`, `subject_token=<12-char pairing code>`, `subject_token_type=urn:t3:params:oauth:token-type:environment-bootstrap`, `requested_token_type=urn:t3:params:oauth:token-type:access_token` returned a 30-day Bearer access token (`expires_in=2591999`, 16 scopes).
- **WebSocket upgrade:** Both `Authorization: Bearer <token>` header on `GET /ws?orchestrationProtocol=2` and short-lived `wsTicket` from `POST /api/auth/websocket-ticket/rpc` succeeded.
- **Effect-RPC wire framing (`RpcSerialization.layerJson`):**
  - Outbound request: `{"_tag": "Request", "id": "<str>", "tag": "<method>", "payload": {...}, "headers": []}`
  - Stream flow control: server emits `{"_tag": "Chunk", "requestId": "<id>", "values": [...]}`; client replies `{"_tag": "Ack", "requestId": "<id>"}` per chunk and `{"_tag": "Interrupt", "requestId": "<id>"}` to unsubscribe. Heartbeat: `{"_tag": "Ping"}` → `{"_tag": "Pong"}`.
- **Stream subscription ordering (key discovery):** `orchestration.subscribeThread` must be called **after** `orchestration.launchThread` returns; subscribing to a not-yet-created `threadId` immediately exits with `Exit`.
- **Stream item discriminator (key discovery):** `OrchestrationV2ThreadStreamItem` discriminates on `kind` (`"snapshot" | "event" | "synchronized"`), not `type`. `snapshot` carries `projection` (`thread`, `runs`, `messages`, `turnItems`, `visibleTurnItems`); `event` carries `sequence` and `event: {type, payload}`.
- **Idempotent project creation (key discovery):** `projects.mutate` (`project.create`) fails with `ProjectConflictError` if a project already owns `workspaceRoot`; the client must resolve existing projects or parse/reuse the existing `projectId`.
- **Sidebar hiding:** `server.getSettings` returned `hiddenThreadTags: ["hermes-managed"]`; `orchestration.dispatchCommand` with `type: "thread.tag.set"` persisted `projection.thread.tags = ["hermes-managed"]` on both primary and remote peer servers.
- **Interrupt & follow-up on the same thread:**
  - `orchestration.dispatchCommand` with `type: "thread.stop"` cleanly transitioned an active run (`preparing → starting → interrupted`, 12 stream items).
  - `orchestration.dispatchCommand` with `type: "message.dispatch"` required `createdBy: "user"`, `creationSource: "web"`, and `dispatchMode: {"type": "start_immediately"}` (or `{"type": "steer_active", "targetRunId": ...}` for mid-turn steering). Sending a follow-up on the interrupted thread launched run 2 (`26` stream items, `starting → running → completed`) and returned the expected answer.

### 2. `omp-hermes` and `antigravity-hermes` live MCP injection — PROVEN

- **`omp-hermes` (`driver: "pi"`, `launchArgs: "--extension ..."`):**
  - Zero-dependency TypeScript extension calling the authenticated Streamable HTTP `hermes-tools` server dynamically discovered and registered all 19 tools on startup.
  - **Key discovery:** In Oh My Pi's extension API, `pi.typebox` exports `{ Type, ... }` (not `Type` directly) and TypeBox v1 uses `Type.Unknown()` rather than `Type.Any()`. Using `const Type = pi.typebox?.Type ?? pi.typebox` with `Type.Unknown()` loaded cleanly.
  - End-to-end T3 turn streamed 29 live items (`preparing → starting → running → completed`), emitted tool-activity events for `hermes_skills_list`, authenticated to the VPN HTTP endpoint (`AUTH_OK`), and returned the exact live skill list from the primary host.
- **`antigravity-hermes` (`driver: "antigravity"`, basename-preserving stdio ACP shim `agy`):**
  - Stock T3 accepted the wrapper binary untouched (`isAntigravityCli` validates basename `agy`).
  - Shim log confirmed stock invocation args: `['acp', '--gemini-dir', '<profile-dir>', '--app-data-dir', 'antigravity-acp']` — **no `--agent` flag**, preserving 1x quota billing.
  - Shim injected the authenticated `hermes-tools` HTTP entry into `session/new` (`params.mcpServers`, total=2 alongside T3's server).
  - End-to-end T3 turn streamed 30 live items (`turn-item.updated` showing `Run mcp_hermes-tools_skills_list`), authenticated to the VPN HTTP endpoint (`AUTH_OK`), and returned the exact live skill list.

### 3. Version skew (`0.1.14-nightly` ↔ `0.1.13`) and remote callback — PROVEN WITH TRANSPORT CONSTRAINT

- **Critical transport discovery (`PeerLinks.ts:188-192`):** Stock T3's `peerLinks.link` refuses plain `http://` URLs unless the hostname is loopback (`127.0.0.1` / `localhost`) or a Tailscale CGNAT/tailnet host. Plain `http://<private-vpn-ip>:<port>` fails with `PeerLinkError(reason="unreachable")`.
  - **Consequence for LLD & deployment:** Linking a remote peer over a custom WireGuard mesh requires either an **HTTPS reverse proxy** (e.g., internal-CA TLS via Caddy) or a **Tailscale address** on the peer.
- **Protocol skew (`0.1.14-nightly` ↔ `0.1.13`):** Over an allowed transport (verified via loopback tunnel to the live `0.1.13` remote peer):
  - `peerLinks.link` (`access: "full-access"`) succeeded (`status: "reachable"`).
  - `peerLinks.pairClient` returned a 3-minute bootstrap credential (`type: "credential"`), which exchanged cleanly at the remote `0.1.13` server's `/oauth/token` for a direct peer WebSocket token.
  - Launching `codex-hermes` directly on the `0.1.13` peer with `launchArgs` (`-c mcp_servers.hermes-tools.url=... -c mcp_servers.hermes-tools.bearer_token_env_var=...`) authenticated over the private VPN to the primary host's `hermes-tools` server (4 `AUTH_OK` requests from the peer's VPN IP), streamed 31 items over direct peer WS, AND simultaneously streamed 35 items via the primary `0.1.14` server's `peerLinks.subscribeThread` relay.
  - **Architecture decision locked:** Use **`peerLinks.pairClient` → direct peer WebSocket** as the primary remote execution path (gives full `launchThread`, `dispatchCommand`, `thread.tag.set`, `projects.mutate`, and `subscribeThread` parity on the peer), with `peerLinks.subscribeThread` as a verified read/stream fallback.

### 4. `hermes-tools` tool registration gap — EXPLAINED & SOLVED

- Standalone `_build_server()` only registered 5 of 19 tools because `tools.model_tools.discover_builtin_tools()` and plugin discovery (`hermes_cli.plugins.PluginManager.discover_and_load()`) had not been run.
- Running builtin tool discovery + plugin discovery initialized **19 of 20** allowlisted tools (`skills_list`, `skill_view`, `web_search`, `web_extract`, `vision_analyze`, `image_generate`, `text_to_speech`, and all 12 `kanban_*` tools). The remaining tool (`intercom`) requires `plugins/intercom` registration with an active plugin context (`toolset="intercom"`).
- **Architecture decision locked:** Host the `hermes-tools` HTTP endpoint inside `hermes-gateway` (behind an opt-in config block bound strictly to the configured private VPN IP) OR in a dedicated service using the same full plugin/tool registry loader — hosting inside `hermes-gateway` on its own isolated Uvicorn/ASGI server task gives full `intercom` + tool registry parity with zero duplicate plugin initialization, while failing closed (disabled by default) if unconfigured.

## Decision

**PROCEED TO SPEC (LLD).** All four HLD risks are retired with concrete wire schemas, working injection patterns for Pi/Oh My Pi, Antigravity (1x quota), and Codex, verified `0.1.14` ↔ `0.1.13` peer compatibility, and the exact HTTPS/Tailscale peer-link transport constraint captured for LLD and deployment.
