# Chunk — T3 Code as a Delegated-Loop Provider

- Slug: `t3-provider`
- Type: Epic (tracked in project tracker; mapping kept in private project vault)
- HLD: `docs/t3-provider/hld.md`
- Comparables: `docs/t3-provider/comparables.md`
- LLD: `n/a` until Spec (after HLD gate)
- Groom: kept in private project vault per public-repo hygiene rules
- project-main: `integrate/t3-provider`
- Land path: merge-and-delete after explicit Review (local, serialized); push item branches and project-main; no internal PRs

## Why this slice, why now

External coding builders (Oh My Pi, Antigravity, Grok Build, Codex, Claude Code, OpenCode) currently run either as blind background shell jobs invisible to Hermes's sidebar and transcript, or through brittle bespoke headless completion plugins (including Antigravity's `--agent` path which burns 4x quota). Wiring stock T3 Code as a delegated-loop provider (modeled on `codex_app_server`) gives Hermes one live-streaming, steerable, multi-host builder integration with authenticated `hermes-tools` callback and zero T3 fork.

## Done

- Trunk: `integrate/t3-provider` merged cleanly into deployed trunk after all Slice 1 items pass independent code + security review and verified integration journeys.
- Verification: local and remote peer `t3/<host>/<provider>/<model>` subsessions stream live tool calls and output into Hermes, accept steering/interrupt, wake parents natively, invoke authenticated `hermes-tools` over private VPN/mesh HTTP, hide Hermes threads via `hiddenThreadTags`, keep Antigravity at 1x quota, and leave direct providers untouched.

## Children

- Pending Spec and Groom (created after Design Gate).

## Wave view

- Not kept here; manager posts one Epic comment on reshape.

## Blocked by

- `none` (HLD gate open for Touchpoint 2).

## Blocks

- Slice 2 Project UI ↔ T3 fleet binding and Workbench multi-host swarm routing.

## Risks

- Peer-link WebSocket streaming across minor T3 version skew between primary and remote hosts (retired in Trial #1).
- Pi/Oh My Pi extension and Antigravity ACP shim MCP injection reliability inside stock T3 (retired in Trial #2).
- Upstream T3 nightly WebSocket schema drift (isolated inside `plugins/t3-provider/`).
