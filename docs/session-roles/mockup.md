# Mockup — Session Roles (Sidebar Row Indicator & Chat Surfaces)

Visual design specification and three structurally distinct variants for displaying a session's active role on the narrow phone sidebar (390px) and desktop in `apps/desktop` (0.23 Webapp).

- **Medium:** Standalone dark-mode HTML committed at `docs/session-roles/gate/design-gate.html`, viewable directly in any browser at 820px and 390px with zero external assets, fonts, or network requests. Rendered PNGs are verified via headless Chromium at 820px and 390px during gate inspection (not committed as binary artifacts inside `gate/`).
- **Related docs:** [hld.md](hld.md) · [ux.md](ux.md) · [lld.md](lld.md) · [gate/design-gate.html](gate/design-gate.html) · [gate/README.md](gate/README.md)

---

## Three Structurally Different Sidebar Variants

All three variants plug exclusively into `apps/desktop`'s existing `SESSION_ROW_AREAS` (`apps/desktop/src/lib/session-row-slots.ts:19-40`, `apps/desktop/src/app/chat/sidebar/session-row.tsx:532, 578, 592, 602`) without modifying core row layout, selection, drag handles, or hover menus. Untagged chats (`Scratch Chat`) render `null` in all three variants. The `<= 420px` narrow-label switch is driven by a React `window.matchMedia('(max-width: 420px)')` hook (never inline CSS media queries).

| Variant | Slot Used | Structural Form | Narrow Phone (390px) Rendering | Desktop (>= 820px) Rendering | Long-Title Behavior |
|---|---|---|---|---|---|
| **Variant A — Compact trailing jewel-tone pill** | `SESSION_ROW_AREAS.trailing` | Rounded pill (`border-radius: 999px`) right-aligned after the `flex-1` title, before hover actions (`⋯`). Deep jewel-tone surface tint + crisp high-contrast label text + subtle 1px border. | `owner` (teal pill) · `orch` (amethyst pill) · custom slug clamped to `max-width: 72px` | `project-owner` · `orchestrator` (up to `max-width: 112px`) | Title retains `min-width: 0; flex: 1` and truncates cleanly with `…`; pill uses `flex-shrink: 0`. Rejected: the filled chip is heavier than the row's existing type and fights the dark sidebar. |
| **Variant B — Compact leading short badge** | `SESSION_ROW_AREAS.leading` | Compact square-rounded mono tag (`border-radius: 4px`) placed *before* the chat title, immediately after the status dot. | `[PO]` / `[ORCH]` leading tag before `Payments API — Owner` | `[PO]` / `[ORCH]` leading tag before title | Pushes the start of every tagged chat title rightward, breaking vertical left-edge title alignment between tagged chats (`Payments API — Owner`) and untagged chats (`Scratch Chat`). |
| **Variant C — Borderless trailing 13px icon + muted label** *(Shipped)* | `SESSION_ROW_AREAS.trailing` | Borderless `inline-flex` row: a 13×13 inline SVG (`viewBox="0 0 16 16"`, `fill="none"`, `stroke="currentColor"`, round caps and joins) and a muted 11.5px / 500 label, `gap: 4px`, `lineHeight: 1`, `flexShrink: 0`, `minWidth: 0`. No filled chip and no status-dot duplicate. | `owner` beside the crown · `orch` beside the dispatch mark · custom slug clamped to `maxWidth: 72px` | `project-owner` · `orchestrator` · custom slug clamped to `maxWidth: 112px` | Title retains `min-width: 0; flex: 1` and truncates with `…`. The icon and label do not wrap. |

### Recommendation: **Variant C (borderless 13px icon + muted label)**

Variant A keeps left-edge alignment and avoids the leading status dot, but a filled jewel pill is visually louder than a role needs to be on a 390px row. Variant B indents tagged titles. An earlier Variant C sketch used a 6px colored dot (`● owner`); that dot collides with `SessionStatusDot` and was not shipped.

The shipped Variant C keeps the trailing slot and replaces the dot with a stroke icon:

1. **`project-owner` — classic line crown** (icon `#2dd4bf`, label `#94d2cb`, `strokeWidth="1.6"`). One path: `M2.2 12.5h11.6l1-7.2-3.3 2.5L8 3.2 4.5 7.8 1.2 5.3l1 7.2z`.
2. **`orchestrator` — three-way dispatch fan-out** (icon `#c084fc`, label `#c9a7eb`, `strokeWidth="1.55"`). One filled circle at `(3, 8)` radius `1.6` (`fill="currentColor"`, `stroke="none"`) plus the six arrow paths `M4.6 8h9.2`, `M4.3 7.1L13 3.2`, `M4.3 8.9L13 12.8`, `M11.6 6.2L13.8 8l-2.2 1.8`, `M10.7 2.5l2.5.6-.8 2.4`, `M10.7 13.5l2.5-.6-.8-2.4`.
3. **Every other role — hexagon fallback** (icon `#38bdf8`, label `#9dc5dc`, `strokeWidth="1.55"`) until a valid custom icon exists: `M8 2l5.2 3v6L8 14l-5.2-3V5L8 2z`.

Custom icons are path geometry only (`jsx('path')` and `jsx('circle')`, never `dangerouslySetInnerHTML`). An invalid spec falls back to the hexagon. Palette names are `teal`, `amethyst`, `sapphire`, `emerald`, `amber`, and `rose` (rose icon `#fb7185` / label `#f6a6b2` is also the invalid-role `!`).

1. **Preserves left-edge title scanning:** Every chat title starts on the same vertical axis whether tagged or untagged.
2. **No second status dot:** The mark is a 13px stroke icon in the trailing slot, after the title, not a leading dot.
3. **Fits a 390px row:** Narrow labels are `owner`, `orch`, or a custom slug clamped to 72px. The title wrapper keeps `min-w-0 flex-1`.
4. **Text is always present:** `aria-label="Role: <name>"` and `<Tip label="Role: <name>">`. Touch devices inspect the full name with `/role show`. An invalid file shows `!` plus the short label and `<Tip label="Role <name> invalid: <invalid_reason>">`.

---

## Surfaces Covered

1. **`apps/desktop` 0.23 Webapp — Narrow Phone Sidebar (390px):** Before vs. After comparison showing `Payments API — Owner`, `Payments API — Billing Migration`, `Home Lab — Owner`, a long-title truncation row (`Payments API — Billing Migration & Invoice Reconcile`), and untagged `Scratch Chat`.
2. **`apps/desktop` 0.23 Webapp — Chat Transcript View (390px & 820px):**
   - `/role project-owner` confirmation notice
   - `/role show` structured output (role name, source, exact `3,421 body + 31 header = 3,452 / 4,000 chars`, markdown body)
   - `/role off` clear confirmation
   - Conversational central update ("Update the orchestrator role to …") with atomic write (`2,639 body + 30 header = 2,669 / 4,000 rendered chars`) + holder refresh summary
   - Loud oversized write refusal (`4,186 chars = 4,156 body + 30 header > 4,000 max, +186 chars`) confirming disk state is untouched
3. **CLI & Tool (`hermes role ...` / `session_role`):** `hermes role list`, `hermes role seed`, `hermes role icon reviewer magnifying glass`, `hermes role create-session --role orchestrator --title "Payments API — Billing Migration"`, and `session_role(action="create_session", name="orchestrator", ...)`.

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
| **Validation error (write > 4,000 chars / invalid name / reserved marker / invalid explicit icon)** | Existing badges stay unchanged (nothing mutated). An invalid explicit icon is refused before `<name>.md` is written. | Loud plain-text error showing exact rendered char count, header size, overshoot, and confirming disk state is untouched. |
| **Externally broken role file (hand-edited > 4,000 chars or reserved marker)** | Renders a rose `!` and the short label with `invalid_reason` in `<Tip>` and `aria-label` instead of pretending the role is active. | Logs loudly at `ERROR`, skips prompt injection cleanly, and surfaces `INVALID (not injected): <reason>` in `/role show`, `/role list`, and `hermes role list`. |
| **Missing or invalid custom icon** | Renders the sapphire hexagon and the role label. The role text is still injected when the markdown is valid. | `/role icon <name> reset` clears an override. Generation failure leaves the hexagon and still saves the role. |
