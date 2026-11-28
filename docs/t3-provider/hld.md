# HLD — T3 Code as a Delegated-Loop Provider

- Slug: `t3-provider`
- Branch: `integrate/t3-provider` (base `e034117b11`)
- Plugin: `plugins/t3-provider/` (opt-in bundled plugin) + minimal generic core delegated-loop seam
- Related docs: [comparables.md](comparables.md) · [chunk.md](chunk.md)
- Date: `2026-11-28`

---

## Problem

Hermes routinely delegates coding and build work to external CLI harnesses (Oh My Pi, Antigravity, Grok Build, Codex, Claude Code, OpenCode), both on the primary host and across linked machines. Today those builders run in one of two broken ways:

1. **Blind background shell or systemd jobs:** Parent sessions lose live visibility once a builder starts. The sidebar shows the parent as idle, tool calls and streaming output stay trapped in log files, and checking progress or steering requires manual shell inspection.
2. **Bespoke headless completion plugins:** Forcing full agent harnesses (such as Antigravity) into raw chat-completions proxies requires stripping native tools, chunking prompts, parsing emulated tool calls out of text, guessing compaction, and passing `--agent` flags that incur 4x quota billing (`pingdotgg/t3code#44967`).

At the same time, driving remote machines over ad-hoc SSH commands is fragile due to shell escaping and environment drift, while Hermes's `codex_app_server` runtime has already proven a cleaner architecture: let a coding harness own its tool loop, native edits, prompt caching, and compaction, while Hermes projects live events into its own session tree and exposes Hermes-specific tools back over MCP.

## Goals

1. **Generic delegated-loop seam in Hermes core:** Extract a small, plugin-extensible delegated-loop runtime registry from `agent/conversation_loop.py` and `agent/codex_runtime.py` so `codex_app_server` and plugin-supplied runtimes (starting with `t3_delegated`) share the same turn dispatch, fallback, compaction-accounting, interrupt/steering, and child-completion lifecycle without T3-specific code in core.
2. **Visible, live-streaming, steerable builder sessions and subsessions:** Routing any Hermes chat or `delegate_task` child to `t3/<host>/<provider>/<model>` (with 3-part shorthand `t3/<provider>/<model>` aliasing the local host) runs a T3 Code thread and projects its live `OrchestrationV2` WebSocket events—assistant deltas, reasoning, file edits, command executions, tool calls, errors, and completion—directly into Hermes's session transcript and UI.
3. **Stock, unmodified T3 Code across local and peer-linked remote hosts:** Connect Hermes as a paired T3 WebSocket client (`orchestrationProtocol=2`) on the primary T3 server. Discover local and peer-linked remote environments, tag Hermes-owned threads for sidebar hiding via stock `hiddenThreadTags`, and execute remote builds directly on the peer host's filesystem with zero SSH shell commands.
4. **Authenticated `hermes-tools` callback over private VPN/mesh HTTP:** Serve a curated, stateless/read-mostly Slice 1 allowlist of Hermes tools over Streamable HTTP bound exclusively to the primary host's private VPN/mesh interface, protected by strict `Host` validation and per-host `0600` Bearer tokens.
5. **Isolated Hermes provider instances on stock T3:** Leave the operator's interactive T3 provider instances untouched by attaching `hermes-tools` only to dedicated `*-hermes` `providerInstances` (`launchArgs` for Codex/Claude, `--extension` for Pi/Oh My Pi, and basename-preserving stdio ACP shims for Antigravity/Grok that inject `mcpServers` in `session/new` without `--agent`, keeping Antigravity at 1x quota and avoiding profile MCP load races).
6. **Direct providers preserved:** OpenRouter, direct HTTPS API providers, and local `codex_app_server` remain untouched; only explicitly routed `t3/...` sessions use the T3 runtime, and explicit model pins always win.

## Non-goals

- Using T3 Code as a daily-driver UI/front end for Hermes sessions.
- Forking T3 Code in Slice 1 (no `#43917` proxy patch, no `#42344` `sidebarHidden` patch).
- Replacing Hermes's direct API providers or routing ordinary household chats through T3.
- Building a standalone non-agent remote shell/file node daemon or a Herdr ACP bridge.
- Project UI fleet bindings (`projects.db` ↔ T3 project) or Workbench multi-box swarm routing (deferred to Slice 2 once Project UI lands).
- Per-thread implicit identity headers on `hermes-tools` (deferred to a future T3 fork only if explicit-ID tool arguments prove insufficient).

## Users / operators

- **Operator (interactive user):** Launches or monitors coding builders from Hermes Desktop/Webapp (desktop and narrow mobile screens), inspects live child tool calls and streaming replies, steers or interrupts stuck builders from Hermes, and pairs Hermes once as a T3 WebSocket client.
- **Orchestrating Hermes sessions (parents / SDLC managers):** Spawn visible child sessions or `delegate_task` builders targeting `t3/<host>/<provider>/<model>` instead of blind background shell commands, receiving native completion notifications and transcripts.

## UX / stories

`n/a` for new screens in Slice 1.

Slice 1 introduces no new UI screens, tabs, panels, or custom widgets. T3-backed sessions and subsessions reuse Hermes Desktop/Webapp's existing surfaces unchanged:
- Model selection via existing `/model` / subagent model override (`t3/<host>/<provider>/<model>` or `t3/<provider>/<model>`).
- Live sidebar active/busy indicators, child-session tree entries, streaming assistant text, collapsible tool-call cards (`commandExecution`, `fileChange`, `mcpToolCall`, `webSearch`), and native stop/steer controls—identical to `codex_app_server` and standard delegated subagents.
- One-time WebSocket pairing via a guided CLI/operator step (no new Settings page required in Slice 1; Project UI fleet binding is Slice 2).

## Comparables

See [comparables.md](comparables.md) — covers Hermes `codex_app_server`, `frankjoshua/herdr-acp`, T3 Code `OrchestrationV2` / `PeerThreadRelay` / `PeerClientPairing`, and ACP `session/new` `mcpServers`.

## Shape

```text
+--------------------------------------------------------------------------+
| Primary Host (Hermes Gateway + Primary T3 Server)                        |
|                                                                          |
|  Hermes Chat / Subsession (t3/<host>/<provider>/<model>)                 |
|        |                                                                 |
|        v                                                                 |
|  [1] Core Seam: agent/delegated_runtime.py                               |
|      (_turn_without_loop -> registered delegated runtime)                |
|        |                                                                 |
|        v                                                                 |
|  [2] Bundled Plugin: plugins/t3-provider/                                |
|      - Model grammar + catalog resolver (local & peer environments)      |
|      - Paired T3 WebSocket client (orchestrationProtocol=2)              |
|      - Event projector (OrchestrationV2ThreadStreamItem -> Hermes)       |
|      - Interrupt / steer / reconnect + hiddenThreadTags tagger           |
|        |                                    ^                            |
|        | WS (loopback)                      | Streamable HTTP            |
|        v                                    | (private VPN/mesh + Bearer)|
|  Stock T3 Server (local)             [3] hermes-tools HTTP Server        |
|   - local *-hermes instances              (stateless/read-mostly allowlist)
|   - peer link to remote T3                  ^                            |
+--------|------------------------------------|----------------------------+
         | T3 Peer Link (or peerLinks.pairClient direct WS)
         v                                    |
+---------------------------------------------|----------------------------+
| Remote Peer Host (Stock T3 Server)          |                            |
|   [4] Dedicated *-hermes providerInstances  |                            |
|       - Codex/Claude: launchArgs + token wrapper                         |
|       - Pi/Oh My Pi:  --extension + token wrapper                        |
|       - Agy/Grok:     basename-preserving stdio ACP shim                 |
|   -> Harness runs natively on remote filesystem, calls hermes-tools -----+
+--------------------------------------------------------------------------+
```

### Component 1 — Generic delegated-loop core seam (`agent/delegated_runtime.py`)

- Small, upstreamable registry in Hermes core: `register_delegated_runtime(spec: DelegatedRuntimeSpec)` and `get_delegated_runtime(api_mode)`.
- `_turn_without_loop` (`agent/conversation_loop.py`) dispatches any `agent.api_mode` registered as a delegated runtime (including built-in `codex_app_server` and plugin-registered `t3_delegated`) rather than hard-coding Codex.
- Compaction (`agent/conversation_compression.py`), background review (`agent/background_review.py`), and fallback (`agent/turn_recovery.py`) query `DelegatedRuntimeSpec` capability traits (`owns_authoritative_thread`, `supports_hermes_compaction`, `refuses_checkpoint_required`, `background_review_fallback_mode`, `activate_fallback`) instead of checking `api_mode == "codex_app_server"` directly.
- Preserves full backwards compatibility for `codex_app_server` and all direct API transports.

### Component 2 — Opt-in bundled plugin (`plugins/t3-provider/`)

- **Provider & model grammar:** Registers provider `t3` (`api_mode="t3_delegated"`). Accepts canonical `t3/<host>/<provider>/<model>` and 3-part shorthand `t3/<provider>/<model>` (resolved to the configured local host alias). Resolves `<provider>` to the configured `*-hermes` `providerInstanceId` on `<host>` (e.g., `antigravity` → `antigravity-hermes`, `omp` → `omp-hermes`).
- **Transport & remote routing:** Connects to the primary T3 server over WebSocket (`GET /ws?orchestrationProtocol=2`) using a paired client session token (`0600`).
  - Local host turns use `orchestration.launchThread`, `orchestration.dispatchCommand` (`message.dispatch`, `thread.stop`, `run.interrupt`, `thread.tag.set`), and `orchestration.subscribeThread`.
  - Remote peer-linked host turns discover peers via `peerLinks.list` and use a per-peer WebSocket session bootstrapped via `peerLinks.pairClient` (giving identical launch/dispatch/tag/subscribe semantics on the peer), with `peerLinks.subscribeThread` relay as a verified read fallback.
- **Event projection & transcript continuity:** Projects `OrchestrationV2ThreadStreamItem` (`snapshot` + incremental `OrchestrationV2DomainEvent`) into Hermes's live UI callbacks (streaming deltas, tool-call previews, busy state) and finalized OpenAI-shaped transcript rows (enforcing Hermes's message-alternation invariant and deterministic tool-call IDs). Maps Hermes interrupts to `thread.turn.interrupt` and mid-turn steers to T3's follow-up turn intake.
- **Workspace & sidebar hygiene:** Maps the Hermes session's `cwd` to a matching T3 project root (creating or reusing a T3 project cleanly when needed) and applies a configured tag (e.g., `hermes-managed`) via `thread.tag.set` so stock `hiddenThreadTags` keeps Hermes threads out of the interactive T3 sidebar.
- **Actionable error surfacing:** Detects harness-level failures (including known Antigravity token-refresh drops `#40369`/`#40386` and peer disconnects) and surfaces clear error notices rather than silently idling.

### Component 3 — Authenticated `hermes-tools` Streamable HTTP endpoint

- Wraps Hermes's curated `hermes-tools` MCP registry behind Streamable HTTP (ASGI/Starlette/Uvicorn) bound strictly to the primary host's private VPN/mesh interface (or behind the host's mesh-only TLS reverse proxy).
- **Trust boundary & auth:**
  - Strictly rejects missing or invalid `Authorization: Bearer <token>` (`401`, constant-time comparison) against per-host tokens stored in `0600` files.
  - Enforces DNS-rebinding / `Host` header allowlisting for the configured VPN/mesh address only.
  - **Slice 1 tool allowlist (default):** Strict 5-tool read-only/stateless set (`skills_list`, `skill_view`, `web_search`, `web_extract`, and URL-restricted `vision_analyze` accepting only `http(s)://` and `data:`). Excludes `memory` writes, shell/file tools, `text_to_speech`, `image_generate`, `intercom`, and `kanban_*` over the network boundary until per-spawn scoped claims are designed in Slice 2.
- **Hosting mode (settled in Spec):** Opt-in in-process ASGI server inside `hermes-gateway` (`gateway/hermes_tools_http_lifecycle.py`, disabled by default), with a standalone CLI entry point (`python -m agent.transports.hermes_tools_http`) for isolated testing or dedicated-unit deployment.

### Component 4 — Stock T3 `*-hermes` provider instances & host shims

- Leaves interactive personal T3 instances untouched; adds dedicated `*-hermes` instances in T3 `providerInstances`:
  - **Codex (`codex-hermes`) & Claude (`claude-hermes`):** Configured via stock `launchArgs` + a tiny wrapper that reads the host's `0600` Bearer token file into the child environment at spawn time so no secret is ever written to T3 `settings.json`.
  - **Pi / Oh My Pi (`omp-hermes`):** Configured via stock `launchArgs` (`--extension <hermes-mcp-extension>`) plus the spawn-time token wrapper (using Pi's native extension hook, mirroring T3's own `PI_T3_MCP_EXTENSION_SOURCE`).
  - **Antigravity (`antigravity-hermes`) & Grok (`grok-hermes`):** Configured via `binaryPath` pointing to a lightweight, basename-preserving stdio ACP shim (`agy` / `grok` filename preserved to pass T3's `isAntigravityCli` validation). Non-ACP invocations (`--version`, model probes, login) `execv` the real binary unchanged; ACP invocations inject the authenticated `hermes-tools` HTTP server into `session/new`, `session/load`, and `session/resume` `params.mcpServers` without adding `--agent`.
  - **OpenCode (`opencode-hermes`):** Configured via instance environment (`OPENCODE_CONFIG_DIR` or isolated config) + spawn-time token wrapper.

### Trust boundaries (HLD grain)

1. **Hermes ↔ Primary T3 Server (loopback WebSocket):** Authenticated with a paired T3 client token (`0600`, standard client scopes). Carries prompts, workspace paths, streaming events, and thread tags. Never reuses T3's MCP token.
2. **Primary T3 ↔ Remote Peer T3 (private VPN/mesh):** Authenticated via T3's built-in fenced peer link (and optional short-lived `peerLinks.pairClient` credential for direct peer WebSocket). Carries remote thread launch, commands, and `OrchestrationV2` event streams.
3. **Remote / Local Harness → Primary `hermes-tools` HTTP (private VPN/mesh):** New network trust boundary. Encrypted at transport layer by WireGuard (and/or mesh-only TLS), authenticated per host via `0600` Bearer token read only at harness spawn, restricted to the stateless/read-mostly Slice 1 tool allowlist, and protected against DNS rebinding via strict `Host` validation.
4. **Host account boundary:** Hermes runs under its dedicated service account while T3 runs under the operator's user account. Cross-account communication occurs strictly over authenticated loopback/mesh network APIs—never by loosening home-directory permissions or sharing secret files across accounts.

## Persistence

- **Hermes session transcripts & thread bindings:** Stored in Hermes's existing SQLite session store (`state.db`). Each T3-backed Hermes session persists its T3 binding metadata (`host`, `environmentId`, `t3ThreadId`, `providerInstanceId`, `model`, `lastEventSequence`) so multi-turn chats, restarts, and reconnect catch-up (`threadHistory` + stream resume) bind back to the same T3 thread.
- **Plugin configuration:** Stored in Hermes profile config (`config.yaml` / `<HERMES_HOME>/plugin-data/t3-provider/`) with non-secret host aliases, endpoints, and instance mappings.
- **Credentials (never in git, vault, or `settings.json`):**
  - Paired T3 client session tokens: `<HERMES_HOME>/plugin-data/t3-provider/tokens/<host>.json` (`0600`, dir `0700`).
  - `hermes-tools` per-host Bearer tokens: `0600` token store on the primary host and one `0600` token file per remote host read only by the spawn wrapper.
- **Design & code records:** Architecture/design docs and code in git (`integrate/t3-provider`); operational topology, asks, rulings, and review artifacts in the private project vault; work state in Linear.

## Worker rules

- **Implementation:** Builders work on isolated item branches cut from `integrate/t3-provider`, one item merged at a time after independent review.
- **Mandatory gates:**
  - **HLD Gate (Touchpoint 2):** Operator accepts this HLD before Spec/LLD begins.
  - **Security Gate (Spec):** Independent security review of the LLD and any Trial `poc/` covering the new network trust boundary (Bearer auth, WireGuard/TLS binding, Host validation, tool allowlist, token file isolation, peer-link scoping) before Groom or Build.
  - **Independent Code + Security Review (Review):** Fresh reviewer (never the builder) must return ACCEPT before landing each item.
  - **Release Gate:** Pause for explicit operator go-ahead before modifying live T3 `settings.json`, configuring live peer links, deploying host services, or reloading the live Hermes gateway.
- **Public-repo hygiene:** Zero private hostnames, private mesh IPs, tracker ticket IDs, personal emails, or secrets in any commit, code comment, test fixture, or doc on `integrate/t3-provider`.
- **No bypassed protections:** Never weaken host memory caps, never disable Bearer auth or Host validation, never fall back from subscription logins to paid API keys (e.g., always run Grok with `XAI_API_KEY` unset).

## Open / Trial (PoC) questions

Pre-authorized disposable trials (throwaway `--base-dir`, scratch ports, cleaned up after) to retire the riskiest assumptions before locking the LLD:

1. **Paired WebSocket + peer-link streaming & version skew:** On disposable T3 servers (including a peer link between a `0.1.14` primary and a `0.1.13` remote peer), verify WebSocket client pairing, `orchestration.launchThread`, `thread.tag.set` + `hiddenThreadTags`, `orchestration.subscribeThread`, `peerLinks.pairClient` vs `peerLinks.subscribeThread`, and `thread.turn.interrupt`.
2. **`omp-hermes` and `antigravity-hermes` live MCP injection:** Verify Pi/Oh My Pi `--extension` MCP injection and Antigravity stdio ACP shim injection inside a disposable T3 server—confirming both invoke an authenticated `hermes-tools` call and Antigravity runs without `--agent`.
3. **Delegated-loop core seam fidelity:** Confirm the minimal set of touch points in `agent/conversation_loop.py`, `agent/codex_runtime.py`, `agent/conversation_compression.py`, and `tools/delegate_tool.py` needed so `delegate_task` children project live tool events and wake parents natively without regressing `codex_app_server`.
4. **Gateway-hosted vs standalone `hermes-tools` HTTP:** Confirm whether mounting `hermes-tools` inside `hermes-gateway` or running a dedicated service initializes the full Slice 1 allowlist cleanly with lowest restart blast radius.

## Alternatives rejected

- **Forking T3 Code for `#43917` (`extraMcpServers` proxy) + `#42344` (`sidebarHidden`):** Upstream auto-closed both `not_planned` and ships nightly releases; carrying a T3 fork adds ongoing rebase tax when stock `providerInstances`, thin shims, and `hiddenThreadTags` meet Slice 1 needs.
- **MCP-only polling over T3's existing MCP server:** Rejected by operator decision; lacks real-time streaming, live tool-call visibility, instant steering, and `hiddenThreadTags` tagging.
- **Continuing bespoke headless DirectSDK completion plugins per CLI:** High ongoing harness-maintenance churn, loses native compaction/tools, and incurs 4x quota burn on Antigravity `--agent`.

## Risks

- **T3 nightly WebSocket protocol churn:** Mitigated by pinning `orchestrationProtocol=2` handshake checks, ignoring unknown stream event variants gracefully, and keeping all T3 wire logic isolated inside `plugins/t3-provider/`.
- **Antigravity upstream instability (`#40369`/`#40386` hourly OAuth drop, `#43012` concurrent cancel):** Mitigated by isolating `antigravity-hermes` into its own T3 `providerInstance` profile and translating stalled/empty completions into actionable Hermes errors.
- **Version skew across primary and peer T3 servers:** Explicitly tested in Trial #1 before locking the LLD.
