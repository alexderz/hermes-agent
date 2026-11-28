# Chunk — T3 Code as a Delegated-Loop Provider

- Slug: `t3-provider`
- Type: Epic (tracked in project tracker; mapping kept in private project vault)
- HLD: `docs/t3-provider/hld.md` (accepted)
- Comparables: `docs/t3-provider/comparables.md`
- Trial: `docs/t3-provider/poc/poc.md` (complete — all 4 risks retired)
- LLD: `docs/t3-provider/lld.md` (awaiting Security Gate + Design Gate)
- Groom: kept in private project vault per public-repo hygiene rules
- project-main: `integrate/t3-provider`
- Land path: merge-and-delete after explicit Review (local, serialized); push item branches and project-main; no internal PRs

## Why this slice, why now

External coding builders (Oh My Pi, Antigravity, Grok Build, Codex, Claude Code, OpenCode) currently run either as blind background shell jobs invisible to Hermes's sidebar and transcript, or through brittle bespoke headless completion plugins (including Antigravity's `--agent` path which burns 4x quota). Wiring stock T3 Code as a delegated-loop provider (modeled on `codex_app_server`) gives Hermes one live-streaming, steerable, multi-host builder integration with authenticated `hermes-tools` callback and zero T3 fork.

## Done

- Trunk: `integrate/t3-provider` merged cleanly into deployed trunk after all Slice 1 items pass independent code + security review and verified integration journeys.
- Verification: local and remote peer `t3/<host>/<provider>/<model>` subsessions stream live tool calls and output into Hermes, accept steering/interrupt, wake parents natively, invoke authenticated `hermes-tools` over private VPN/mesh HTTP, hide Hermes threads via `hiddenThreadTags`, keep Antigravity at 1x quota, and leave direct providers untouched.

## Children

Slice 1 items (tracked in private project tracker; created during Groom after Design Gate):
- `t3p-1-core-seam` — Generic `agent/delegated_runtime.py` registry + core call-site refactor + `codex_app_server` regression tests.
- `t3p-2-hermes-tools-http` — Authenticated `hermes-tools` Streamable HTTP server (bind guard, `Host` allowlist, hashed per-host Bearer auth, Slice 1 allowlist, audit log).
- `t3p-3-host-shims` — `acp_mcp_shim.py` (Antigravity 1x quota + Grok), `hermes-mcp-ext.ts` (Pi/Oh My Pi), `token-wrapper.sh.tmpl`, and tests.
- `t3p-4-plugin-rpc-projector` — `plugins/t3-provider/` model route grammar, Effect-RPC v2 WS client (`peerLinks.pairClient` + `peerLinks.subscribeThread`), event projector, and mock-WS tests.
- `t3p-5-runtime-cli-e2e` — `plugins/t3-provider/runtime.py`, `hermes t3 pair` / `status` CLI, docs, and 4-journey E2E verification.

## Wave view

- Not kept here; manager posts one Epic comment on reshape.

## Blocked by

- Independent Security Gate review + Touchpoint 3 Design Gate.

## Blocks

- Slice 2 Project UI ↔ T3 fleet binding and Workbench multi-host swarm routing.

## Risks

- Peer-link WebSocket streaming across minor T3 version skew between primary and remote hosts (retired in Trial #1).
- Pi/Oh My Pi extension and Antigravity ACP shim MCP injection reliability inside stock T3 (retired in Trial #2).
- Upstream T3 nightly WebSocket schema drift (isolated inside `plugins/t3-provider/`).
