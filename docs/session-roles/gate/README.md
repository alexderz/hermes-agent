# Design Gate Package — Session Roles

Self-contained visual review package for the single **Session Roles** Design Gate on `integrate/session-roles` (base `e32fbab1a0`).

## Files in This Folder

- [`design-gate.html`](design-gate.html) — Standalone dark-mode HTML review page committed in `docs/session-roles/gate/` (zero external fonts, zero external CDNs, zero network calls). Renders cleanly at both **820px** (full gate view) and **390px** (narrow foldable phone front screen) with zero horizontal overflow.

## What `design-gate.html` Covers

1. **Header & Surfaces:** Names all surfaces covered (`apps/desktop` 0.23 Webapp on 390px phone + desktop, in-chat `/role`, CLI `hermes role`, agent tool `session_role`) and clearly marks all visual panels as design sketches derived from [`../ux.md`](../ux.md) and [`../mockup.md`](../mockup.md).
2. **Before → After (390px Phone Sidebar & Chat View):** Compares the untagged sidebar against Variant A, plus chat transcripts for `/role project-owner`, `/role show`, `/role off`, conversational atomic update + holder refresh, oversized write refusal (> 4,000 chars), and 1-step specialist creation (`hermes role create-session` and `session_role(action="create_session", name="orchestrator", ...)`).
3. **Variant Comparison (A / B / C):** Side-by-side narrow-phone comparison of Variant A (trailing jewel-tone pill, **Recommended**), Variant B (leading short tag), and Variant C (trailing muted label with dot), including long-title truncation, touch-device inspection note, and Empty / Loading / Error states.
4. **Scope Summary:** What gets built in Slice 1 (responsive Scope table that stacks into clean key-value cards at narrow viewports), explicitly dropped items (struck through), and what stays deferred to Project UI Slice 2.
5. **Disclosed Guardrails & Gate Checklist:** All five guardrails (loud 4,000-char ceiling & external-edit validation, next-turn-only prompt refresh, operator-only interactive write gate, role-name grammar, and reserved role names) — each with Why, Cost, and How to change/remove — plus the concrete operator approval checklist.

## Local Preview & Headless Verification

Open `design-gate.html` directly in any browser (`file:///.../docs/session-roles/gate/design-gate.html`). Rendered PNGs are verified via headless Chromium at 820px and 390px during gate inspection and are not committed as binary files inside `gate/`.

## Related Design Docs

- [`../hld.md`](../hld.md) — High-level architecture, Slice 1 vs. Slice 2 seam, minimal core patch proofs
- [`../ux.md`](../ux.md) — Journeys (`SRL-01`–`SRL-08`) and surface UX
- [`../lld.md`](../lld.md) — Exact module map, schemas, algorithms, trust boundaries, verification plan
- [`../mockup.md`](../mockup.md) — Variant breakdown and accessibility/state notes
- [`../comparables.md`](../comparables.md) — Comparable systems analysis
- [`../starter-roles/project-owner.md`](../starter-roles/project-owner.md) & [`../starter-roles/orchestrator.md`](../starter-roles/orchestrator.md) — Draft starter roles
