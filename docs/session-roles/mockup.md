# Mockup — Session Roles (Sidebar Row Indicator & Chat Surfaces)

Visual design specification and three structurally distinct variants for displaying a session's active role on the narrow phone sidebar (390px) and desktop in `apps/desktop` (0.23 Webapp).

- **Medium:** Standalone dark-mode HTML committed at `docs/session-roles/gate/design-gate.html`, viewable directly in any browser at 820px and 390px with zero external assets, fonts, or network requests. Rendered PNGs are verified via headless Chromium at 820px and 390px during gate inspection (not committed as binary artifacts inside `gate/`).
- **Related docs:** [hld.md](hld.md) · [ux.md](ux.md) · [lld.md](lld.md) · [gate/design-gate.html](gate/design-gate.html) · [gate/README.md](gate/README.md)

---

## Three Structurally Different Sidebar Variants

All three variants plug exclusively into `apps/desktop`'s existing `SESSION_ROW_AREAS` (`apps/desktop/src/lib/session-row-slots.ts:19-40`, `apps/desktop/src/app/chat/sidebar/session-row.tsx:532, 578, 592, 602`) without modifying core row layout, selection, drag handles, or hover menus. Untagged chats (`Scratch Chat`) render `null` in all three variants. The `<= 420px` narrow-label switch is driven by a React `window.matchMedia('(max-width: 420px)')` hook (never inline CSS media queries).

| Variant | Slot Used | Structural Form | Narrow Phone (390px) Rendering | Desktop (>= 820px) Rendering | Long-Title Behavior |
|---|---|---|---|---|---|
| **Variant A — Compact trailing jewel-tone pill** *(Recommended)* | `SESSION_ROW_AREAS.trailing` | Rounded pill (`border-radius: 999px`) right-aligned after the `flex-1` title, before hover actions (`⋯`). Deep jewel-tone surface tint + crisp high-contrast label text + subtle 1px border. | `owner` (teal pill) · `orch` (amethyst pill) · custom slug clamped to `max-width: 72px` | `project-owner` · `orchestrator` (up to `max-width: 112px`) | Title retains `min-width: 0; flex: 1` and truncates cleanly with `…`; pill uses `flex-shrink: 0` so it never squashes or wraps. |
| **Variant B — Compact leading short badge** | `SESSION_ROW_AREAS.leading` | Compact square-rounded mono tag (`border-radius: 4px`) placed *before* the chat title, immediately after the status dot. | `[PO]` / `[ORCH]` leading tag before `Payments API — Owner` | `[PO]` / `[ORCH]` leading tag before title | Pushes the start of every tagged chat title rightward, breaking vertical left-edge title alignment between tagged chats (`Payments API — Owner`) and untagged chats (`Scratch Chat`). |
| **Variant C — Inline trailing muted label with colored dot** | `SESSION_ROW_AREAS.trailing` | Borderless muted text with a 6px jewel-tone indicator dot inline at the right edge of the row. | `● owner` · `● orch` in muted secondary ink | `● project-owner` · `● orchestrator` | Preserves left alignment, but the trailing dot competes visually with the leading live status dot (`SessionStatusDot`) and has lower scan contrast on dark phone screens in bright light. |

### Recommendation: **Variant A (Compact trailing jewel-tone pill)**

1. **Preserves left-edge title scanning:** Every chat title starts on the exact same vertical axis whether tagged or untagged (`Scratch Chat` aligns cleanly beneath `Payments API — Owner`).
2. **Zero collision with core's leading status dot:** `apps/desktop` already places `SessionStatusDot` (green unread / pulsing working dot) at the leading edge (`session-row.tsx:513`). Putting a colored pill on the trailing edge avoids double-dot confusion (unlike Variant C) and avoids indenting titles (unlike Variant B).
3. **Graceful on 390px phone screens:** In `session-row.tsx:534-578`, the title wrapper already has `min-w-0 flex-1` and `SESSION_ROW_AREAS.trailing` sits immediately after it. A 42–56px trailing pill (`owner` / `orch`) leaves ~260px+ for the chat title on a 390px viewport with zero horizontal overflow.
4. **Accessible contrast, non-color cue & touch discoverability:** Every pill pairs a jewel-tone fill/border with explicit text (`owner`, `orch`, or full slug) plus `aria-label="Role: <name>"` and a hover/focus `<Tip label="Role: <name>">` on pointer devices. Because touch devices lack hover, phone users inspect an abbreviated or truncated full role name via `/role show` (and the `/role <name>` chat confirmation).

---

## Surfaces Covered

1. **`apps/desktop` 0.23 Webapp — Narrow Phone Sidebar (390px):** Before vs. After comparison showing `Payments API — Owner`, `Payments API — Billing Migration`, `Home Lab — Owner`, a long-title truncation row (`Payments API — Billing Migration & Invoice Reconcile`), and untagged `Scratch Chat`.
2. **`apps/desktop` 0.23 Webapp — Chat Transcript View (390px & 820px):**
   - `/role project-owner` confirmation notice
   - `/role show` structured output (role name, source, exact `3,421 body + 31 header = 3,452 / 4,000 chars`, markdown body)
   - `/role off` clear confirmation
   - Conversational central update ("Update the orchestrator role to …") with atomic write (`2,639 body + 30 header = 2,669 / 4,000 rendered chars`) + holder refresh summary
   - Loud oversized write refusal (`4,186 chars = 4,156 body + 30 header > 4,000 max, +186 chars`) confirming disk state is untouched
3. **CLI & Tool (`hermes role ...` / `session_role`):** `hermes role list`, `hermes role create-session --role orchestrator --title "Payments API — Billing Migration"`, and `session_role(action="create_session", name="orchestrator", ...)`.

---

## Story Coverage Map

| Story | Where Shown in `gate/design-gate.html` |
|---|---|
| **SRL-01** `/role <name>` & `/role off` | Section 2 (Chat Transcript sketches: assign + clear confirmations) |
| **SRL-02** `/role show` & `/role list` | Section 2 (Chat Transcript `/role show` output) + Section 4 ("What gets built") |
| **SRL-03** Narrow-phone sidebar visibility | Section 2 (Before -> After 390px sidebar) + Section 3 (Variants A/B/C + long-title truncation) |
| **SRL-04** Central chat-driven atomic update | Section 2 (Chat Transcript conversational edit + 3-session next-turn refresh confirmation) |
| **SRL-05** Loud refusal over 4,000-char ceiling & invalid external edits | Section 2 (Chat Transcript oversized write error) + Section 5 (Guardrails) |
| **SRL-06** `/new` & `/branch` carry-over | Section 2 (Branched row in sidebar carrying `orch`) + Section 4 ("What gets built") |
| **SRL-07** Specialist create-and-tag | Section 2 (CLI/tool create-session snippet using `name="orchestrator"`) + Section 4 ("What gets built") |
| **SRL-08** Delegate & fork exclusion | Section 4 ("What gets built") + Section 5 (Disclosed Guardrails) |

---

## Empty, Error & Loading States

| State | Sidebar Behavior (`SESSION_ROW_AREAS.trailing`) | Chat / CLI Behavior |
|---|---|---|
| **Empty (no roles assigned)** | Every row renders `null` — sidebar looks 100% identical to stock Hermes (zero empty placeholders or dashed boxes). | `/role show` -> `No role assigned to this session.` `/role list` -> `No roles defined yet in <display_hermes_home()>/plugin-data/session-roles/roles/.` (formatted via `display_hermes_home()`, never a hardcoded `~/.hermes` string). |
| **Loading (initial RPC fetch)** | Renders `null` until `plugin.session-roles.state` resolves (no skeleton jitter inside narrow 390px rows). | N/A (slash commands resolve synchronously on the owner). |
| **Error (RPC unreachable / plugin disabled)** | Fails open: renders `null` on every row and never breaks session clicking or navigation. | `/role` or `hermes role` returns a plain one-line diagnostic naming the failure; never fails silently. |
| **Validation error (write > 4,000 chars / invalid name / reserved marker)** | Existing pills stay unchanged (nothing mutated). | Loud plain-text error showing exact rendered char count, header size, overshoot, and confirming disk state is untouched. |
| **Externally broken role file (hand-edited > 4,000 chars or reserved marker)** | Renders a warning pill (`! <short>`) with `invalid_reason` in `<Tip>` and `aria-label` instead of pretending the role is active. | Logs loudly at `ERROR`, skips prompt injection cleanly, and surfaces `INVALID (not injected): <reason>` in `/role show`, `/role list`, and `hermes role list`. |
