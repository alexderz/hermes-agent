# Comparables — T3 Code Delegated-Loop Provider

How others have bridged an orchestrating agent to external coding-agent harnesses and remote execution hosts. Written before locking HLD shape.

- Slug: `t3-provider`
- Brief / options map: confirmed chunk brief (private project vault)
- Date: `2026-11-28`

## Examples

### 1. Hermes `codex_app_server` delegated-loop runtime

- **Who / what:** In-tree Codex App Server runtime in Hermes Agent (`agent/codex_runtime.py`, `agent/transports/codex_app_server_session.py`, `agent/transports/codex_event_projector.py`, `agent/transports/hermes_tools_mcp_server.py`; https://github.com/NousResearch/hermes-agent).
- **What they did:** Instead of forcing a full coding harness through a raw chat-completions loop, `_turn_without_loop` (`agent/conversation_loop.py`) hands the entire turn to the harness subprocess. The harness owns its native tools, prompt caching, and compaction; `CodexEventProjector` projects completed items into OpenAI-shaped transcript messages (enforcing message alternation and deterministic tool-call IDs), streams live deltas and tool previews to Hermes UI callbacks, forwards interrupts, and injects a curated subset of Hermes tools back into the harness via a local stdio MCP server (`hermes-tools`).
- **Steal:**
  - The delegated-loop architecture (`_turn_without_loop` bypassing the generic inference loop while preserving Hermes's transcript persistence, fallback hook, usage accounting, and parent-completion wake-up).
  - `CodexEventProjector`'s strict message-alternation invariant and deterministic `tool_call` IDs so projected sessions remain replay-safe and switchable to direct providers later.
  - The curated `hermes-tools` MCP concept for exposing Hermes-only capabilities (skills, web, vision, intercom, board updates) inside a harness-owned loop.
- **Won't copy:**
  - Hard-coding `agent.api_mode == "codex_app_server"` directly in `agent/conversation_loop.py`, `agent/conversation_compression.py`, and `agent/background_review.py` instead of dispatching through a generic delegated-loop registry.
  - Limiting `hermes-tools` to local stdio with no network authentication (cannot cross host boundaries to remote harnesses).

### 2. `frankjoshua/herdr-acp`

- **Who / what:** Open-source Apache-2.0 Agent Client Protocol bridge for Herdr (`https://github.com/frankjoshua/herdr-acp`, wrapping `https://github.com/herdrdev/herdr`).
- **What they did:** Exposes external CLI coding agents (Claude Code, Codex, Oh My Pi) running inside managed terminal panes as a single uniform ACP stdio agent. Translates incoming prompts into the managed runner, tails harness transcripts to emit structured streaming updates, and relays permission prompts back to the caller.
- **Steal:**
  - Treating a single external harness manager as the normalization boundary so the parent agent integrates once rather than maintaining bespoke headless parsers per CLI.
  - Explicit separation between prompt dispatch, transcript/event projection, and approval/interrupt forwarding.
- **Won't copy:**
  - Terminal-pane scraping and single-host socket assumptions. T3 Code already provides structured `OrchestrationV2` domain events, native harness lifecycle management, and multi-host peer links without scraping terminal output.
  - Wrapping T3 in an extra local ACP hop (`ACP-in-ACP`) when T3 already speaks a typed WebSocket RPC protocol (`orchestrationProtocol=2`) directly.

### 3. T3 Code `OrchestrationV2`, `PeerThreadRelay`, and `PeerClientPairing`

- **Who / what:** T3 Code server orchestration and multi-host linking (`apps/server/src/ws.ts`, `apps/server/src/peer/PeerThreadRelay.ts`, `apps/server/src/peer/PeerClientPairing.ts`, `packages/contracts/src/orchestrationV2.ts`; https://github.com/pingdotgg/t3code).
- **What they did:** Normalizes six distinct coding harnesses (Codex, Claude Code, Grok Build, Antigravity, OpenCode, Pi/Oh My Pi) behind one typed event stream (`OrchestrationV2ThreadStreamItem`: initial snapshot + incremental domain events + history pagination), separates MCP tokens from full WebSocket client sessions, supports named `providerInstances` with isolated per-instance settings/profiles, hides tagged background threads via `hiddenThreadTags`, and lets a paired client either stream remote peer threads through `peerLinks.subscribeThread` or mint a short-lived direct client pairing on a linked peer via `peerLinks.pairClient`.
- **Steal:**
  - Consuming T3's normalized `OrchestrationV2` event stream directly as a paired WebSocket client rather than polling MCP tools.
  - Dedicated named `providerInstances` (e.g., `*-hermes`) and `hiddenThreadTags` so orchestrator-driven threads never collide with interactive user profiles or clutter the interactive sidebar.
  - Leveraging T3's peer-link discovery (`peerLinks.list`) and relay/pairing primitives to reach remote hosts without SSH shell quoting.
- **Won't copy:**
  - Forking T3 Code to add `extraMcpServers` proxying (`pingdotgg/t3code#43917`, closed `not_planned`) or `sidebarHidden` (`#42344`, closed `not_planned`). Stock T3 already covers Slice 1 via `providerInstances`, `launchArgs`/thin stdio shims, and `hiddenThreadTags`.

### 4. Agent Client Protocol (ACP) `session/new` `mcpServers` specification

- **Who / what:** Zed Industries / ACP specification (`https://agentclientprotocol.com`, `https://github.com/zed-industries/agent-client-protocol`) and T3's `AcpSessionRuntime` (`packages/provider-acp/src/server/AcpSessionRuntime.ts`).
- **What they did:** Standardized passing HTTP/SSE and stdio `mcpServers` (including custom `headers` for Bearer auth) inside ACP `session/new`, `session/load`, and `session/resume` requests so the harness blocks on MCP readiness before executing the first prompt—without altering the harness's system prompt identity or custom-agent billing tier.
- **Steal:**
  - Injecting authenticated HTTP `hermes-tools` into ACP harnesses (Antigravity, Grok) via `session/new` / `session/load` / `session/resume` `mcpServers` in a lightweight, basename-preserving stdio shim—avoiding custom `--agent` flags (which incur 4x quota billing in Antigravity per `pingdotgg/t3code#44967`) and avoiding user-profile MCP startup races (`#40284`).
- **Won't copy:**
  - Replacing Hermes's direct API providers (OpenRouter, direct HTTPS endpoints) with ACP/T3 harnesses, or running every interactive session through a coding harness when direct inference is faster and cheaper.
