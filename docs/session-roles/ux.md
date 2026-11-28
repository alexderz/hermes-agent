# UX — Session Roles

High-level experience: who does what, how every journey feels across phone Webapp (390px), desktop, and CLI, and what fails loudly.

- **Related docs:** [hld.md](hld.md) · [comparables.md](comparables.md) · [lld.md](lld.md) · [mockup.md](mockup.md) · [gate/design-gate.html](gate/design-gate.html)

---

## People

- **The operator:** Manages several concurrent long-lived Hermes chats (project owners, feature orchestrators, and scratch chats), frequently from a narrow foldable phone front screen (390px) running the `apps/desktop` 0.23 Webapp, as well as desktop and terminal CLI. Needs instant visual clarity on which chat has which role, fast slash-command tagging, conversational role edits without touching an editor, and zero prompt noise on untagged chats.
- **Project Owner / Orchestrator agents:** Run in tagged operator-owned interactive chats, occasionally create and pre-tag specialist sessions before kicking them off via intercom, and apply operator-requested role edits atomically via the `session_role` tool.
- **Delegated subagents (`delegate_task`) & detached forks:** Short-lived focused workers or review forks spawned by a tagged chat. Must receive ONLY their delegated brief — never the parent chat's behavioral role — and can never mutate roles or assignments.

---

## Core Journeys

### Journey 1 — Tag a Chat with a Role (`/role <name>`)
- **Happy path:** The operator opens `Payments API — Owner`, types `/role project-owner`, and hits send.
  - Chat immediately renders an inline system confirmation: `Role set to project-owner (explicit). Takes effect on the next turn.` (Or `Role set to project-owner (explicit; active on Turn 1).` on a brand-new session with 0 turns.)
  - Within ~100ms (via live gateway event), the sidebar row for `Payments API — Owner` displays a borderless trailing crown icon and the muted label `owner` (or `project-owner` on wide screens, with the full role name in a tooltip on pointer devices and via `/role show` on touch devices).
  - On the next user message, the session rebuilds its system prompt once with `project-owner.md` injected after memory. Subsequent turns stay prompt-cache warm.
- **Failure — unknown role:** Typing `/role nonexistent` leaves the current assignment untouched and replies: `Unknown role 'nonexistent'. Available roles: orchestrator, project-owner. Run /role list to inspect.`
- **Failure — uninitialized messaging chat:** If typed in a messaging chat that has no session ID yet, replies clearly: `This chat does not have a session yet. Send a message or run /new first, then run /role <name>.`

### Journey 2 — Scan Tagged Chats on Narrow Phone Sidebar (390px)
- **Happy path:** The operator opens the sidebar drawer on a 390px phone screen.
  - `Payments API — Owner` shows a 13px teal crown and the muted label `owner`, `Payments API — Billing Migration` shows the amethyst dispatch mark and `orch` (`orchestrator` on wider widths), `Home Lab — Owner` shows the crown and `owner`, and `Scratch Chat` shows nothing at all (zero visual clutter for untagged chats).
  - Long titles like `Payments API — Billing Migration & Invoice Reconcile` truncate gracefully with `…` on the title while the trailing icon and label stay legible and never wrap or cause horizontal overflow.
  - **Touch inspection:** Because phones lack hover tooltips, tapping into the chat and running `/role show` (plus the chat confirmation printed when `/role <name>` was set) is how touch users inspect an abbreviated (`owner`, `orch`) or truncated custom role's full name and text.
- **Failure — backend temporarily unreachable:** Sidebar rows render cleanly with no role badges (fail-open; never crashes or blocks clicking any session).

### Journey 3 — Inspect Role in Chat (`/role show`, `/role list`)
- **Happy path (`/role show`):** Shows the active role name, source (`explicit`), exact character count vs. ceiling (e.g., `3,421 body + 31 header = 3,452 / 4,000 chars (max body: 3,969)`), and the role text (or `No role assigned to this session.` when untagged).
- **Happy path (`/role list`):** Lists all defined roles in the active profile with character count, ceiling headroom, holder count, and a `← active` marker on the current chat's role.
- **Failure — externally hand-edited role file broke validation:** If a user manually edited `roles/project-owner.md` outside Hermes so it now exceeds 4,000 rendered chars or contains a reserved marker, the plugin logs at `ERROR`, skips injection cleanly, and surfaces the exact problem visibly instead of pretending the role is active:
  - `/role show` prints: `Role: project-owner (source: explicit) — INVALID (not injected): rendered section is 4,186 chars (body 4,155 + header 31) > 4,000 max (+186 chars). Trim at least 186 chars and run a role write or edit the file.`
  - `/role list`, `hermes role list`, and `plugin.session-roles.state` flag the role with its exact `invalid_reason` (and the sidebar shows a rose `!` plus the short label rather than the normal icon).

### Journey 4 — Centrally Update a Role from Chat (Atomic Write + Next-Turn Refresh)
- **Happy path:** In an operator-owned interactive chat (local CLI/TUI/Desktop or authorized 1:1 DM), the operator says: *"Update the orchestrator role to require a rollback note in every Build handoff."*
  - The agent reads the current `orchestrator` role via `session_role(action="get", name="orchestrator")`, drafts the updated body, and calls `session_role(action="write", name="orchestrator", content="...")`.
  - In one atomic operation, the plugin validates the ceiling, writes `orchestrator.md`, and calls `request_prompt_refresh` on the compression-lineage tip of every session holding `orchestrator` (e.g., 3 sessions).
  - The agent confirms: *"Updated `orchestrator` (2,639 / 3,970 body chars; 2,669 / 4,000 rendered chars including 30-char header). Queued next-turn prompt refresh for 3 active sessions holding this role; in-flight turns are untouched."*
- **Failure — oversized role body (> 4,000 chars total section):**
  - The plugin refuses the write BEFORE touching disk and returns a plain structured error:
    `Role 'orchestrator' is too long: rendered section is 4,186 chars (body 4,156 + header 30), exceeding the 4,000-char ceiling by 186 chars. Trim at least 186 chars and retry; nothing was saved.`
  - The previous `orchestrator.md` remains intact on disk, zero refreshes are queued, and the agent trims and retries cleanly.
- **Failure — reserved persistence markers in body:** Refused loudly with a plain error naming the disallowed `<!-- hermes-plugin-sections:... -->` marker.
- **Failure — called from non-operator context (delegate, fork, group chat, or automation):** Refused with a plain permission error before touching disk (`"Role writes are allowed only from operator-owned interactive sessions."`).

### Journey 5 — Carry Over Across `/new` and `/branch`, Clear with `/role off`
- **Happy path (`/branch`):** The operator branches `Payments API — Billing Migration` (tagged `orchestrator`). The new branch carries the explicit `orchestrator` assignment. Turn 1 materializes that assignment synchronously from the branch parent marker, the sidebar shows the dispatch icon as soon as state is read, and the branch is included in future central role updates. A project-derived role that is not an explicit assignment is not copied.
- **Happy path (`/new`):** The operator runs `/new` inside a tagged chat. The fresh conversation retains the explicit role on Turn 1 without having to re-run `/role <name>`.
- **Happy path (`/role off`):** Typing `/role off` clears the role on this chat only (leaving parent/sibling branches untouched), removes the sidebar badge on the next state read, and queues a next-turn prompt refresh so the role block disappears on the next turn. Running `/role off` on a branched or reset chat records an explicit clear so the parent's role never leaks back. A root chat deletes the assignment key instead.

### Journey 6 — Create and Tag a Specialist Session Before Intercom Kickoff
- **Happy path:** A Project Owner chat (or operator in CLI) needs a new `orchestrator` chat for a feature before sending its kickoff brief:
  - CLI: `hermes role create-session --role orchestrator --title "Payments API — Billing Migration" --cwd ~/code/payments-api`
  - Agent tool: `session_role(action="create_session", name="orchestrator", title="Payments API — Billing Migration", cwd="~/code/payments-api")`
  - Creates a normal user-visible session (omitting `source` so canonical `session.create` defaults to `"cli"`, never hidden `"tool"`), tags the returned durable `session_id` with `orchestrator`, and returns `{"ok": true, "session_id": "...", "title": "...", "role": "orchestrator"}`.
  - The session immediately appears in `session.list` and the `apps/desktop` sidebar with its `orch` badge.
  - The caller immediately sends the kickoff message via intercom; Turn 1 builds with `orchestrator.md` already in the system prompt — zero un-roled first turn, zero wasted cache break.
- **Failure — unknown role or gateway not running:** Fails fast before creating any orphan session (validates role first; if gateway is offline, reports `Gateway owner is not running for this profile; no session was created.`).

### Journey 7 — Delegated Subagent & Detached Fork Do NOT Inherit Parent Role
- **Happy path:** `Payments API — Owner` (tagged `project-owner`) calls `delegate_task` to run a focused code investigation, or a routed `background_review` fork runs on that session.
  - The spawned worker or review fork receives ONLY its delegated/review prompt — zero bytes of `project-owner.md`.
  - If the parent later resumes that worker (`delegate_task(action="continue")`) and the worker compacts mid-run, the rebuilt system prompt STILL contains zero bytes of `project-owner.md`.
  - If a worker or fork attempts `session_role(action="write", ...)` (even under `plugins.isolation: host`), it is refused with a clear permission error.

---

## Stories

| ID | Story | Primary Surface(s) |
|---|---|---|
| **SRL-01** | As an operator, I can assign a named role to the current chat with `/role <name>` and clear it with `/role off`, taking effect cleanly on the next turn without disrupting an in-flight turn. | Chat slash (Webapp, Desktop, CLI, Gateway) |
| **SRL-02** | As an operator, I can inspect the current chat's role (`/role show`) and list all profile roles with holder counts, char budgets, and any validation errors (`/role list`, `hermes role list`). | Chat slash, CLI |
| **SRL-03** | As an operator on a 390px phone screen, I can see a compact, high-contrast role label on each tagged chat in the sidebar (and zero clutter on untagged chats) that updates live when roles change. | `apps/desktop` 0.23 Webapp sidebar (`SESSION_ROW_AREAS.trailing`) |
| **SRL-04** | As an operator, I can tell an operator-owned interactive chat to update a named role and have that single atomic action validate the 4,000-char ceiling, write the file, and queue a next-turn prompt refresh for every session holding that role. | `session_role` tool, `hermes role write` |
| **SRL-05** | As an operator, if a role edit exceeds the 4,000-char section ceiling (including plugin header) or includes reserved markers, the write is refused loudly with exact char counts and disk state is unchanged — and if a file is broken by an external manual edit, the failure is logged and surfaced visibly instead of silently dropped. | `session_role` tool, `hermes role write`, `/role show`, `plugin.session-roles.state` |
| **SRL-06** | As an operator, running `/new` or `/branch` on an explicitly tagged chat carries the role onto the new conversation (and registers it for future live updates), while `/role off` clears it cleanly. | All `/new` and `/branch` surfaces |
| **SRL-07** | As a Project Owner or operator, I can create and tag a visible specialist session in one step (`session_role(action="create_session", name=...)` / `hermes role create-session`) so it appears in the sidebar and its very first intercom kickoff turn already carries the role. | Agent tool, CLI, Gateway `session.create` |
| **SRL-08** | As an operator, delegated subagents (`delegate_task`, `action="continue"`, and post-resume compaction) and detached forks (`background_review`, `/btw`) NEVER inherit the parent chat's role and can never mutate roles or assignments. | Runtime prompt builder + plugin resolver + tool gate |

---

## High-Level UX per Surface

### Narrow Phone Webapp (`apps/desktop`, 390px)
- **Sidebar row (flat & card modes):** Borderless trailing mark in `SESSION_ROW_AREAS.trailing` (Variant C — locked in [mockup.md](mockup.md)).
  - Layout: `display: inline-flex`, `alignItems: center`, `gap: 4px`, `fontSize: 11.5px`, `fontWeight: 500`, `lineHeight: 1`, `flexShrink: 0`, `minWidth: 0`. The icon is a 13×13 inline SVG (`viewBox="0 0 16 16"`).
  - Responsive switch via a `window.matchMedia('(max-width: 420px)')` hook in `desktop/plugin.js`:
    - `project-owner` -> classic line crown, icon `#2dd4bf`, label `#94d2cb`. Narrow label `owner`. Wide label `project-owner`.
    - `orchestrator` -> three-way dispatch fan-out, icon `#c084fc`, label `#c9a7eb`. Narrow label `orch`. Wide label `orchestrator`.
    - Custom roles -> validated freeform paths from `role-meta.json`, or the sapphire hexagon (`#38bdf8` / `#9dc5dc`) when no valid custom icon is stored. Narrow slug clamps to `maxWidth: 72px` with ellipsis. Wide slug clamps to `maxWidth: 112px`.
    - Invalid externally-edited role -> rose `!` (`#fb7185`) plus the short label, with `<Tip label="Role <name> invalid: <invalid_reason>">` and the same `aria-label`.
  - A valid badge uses `<Tip label="Role: <name>">` and `aria-label="Role: <name>"`.
  - Color is never the sole indicator — every badge carries legible text.
  - Touch devices lack hover, so `/role show` (and the `/role <name>` chat confirmation) is how phone users inspect an abbreviated or truncated full role name.
  - Untagged chats, the loading state, and RPC errors render `null` (zero DOM nodes).
- **In-chat `/role` output:** Concise plain system message lines; never dumps walls of raw JSON.
- **`/role icon`:** `/role icon <name>` draws a fresh icon from the role name and markdown. `/role icon <name> <hint>` uses the hint as the motif. `/role icon <name> path <d> [| <d> ...]` and `/role icon <name> {json}` save geometry without calling a model. `/role icon <name> reset` clears the override. Icons never live inside `<name>.md`.

### Desktop Webapp / Electron (`apps/desktop`, >= 820px)
- Same `SESSION_ROW_AREAS.trailing` contribution, showing the full role slug (`project-owner`, `orchestrator`, or a custom slug up to `maxWidth: 112px`) before hover actions (`⋯`).
- Instant live updates via gateway events `plugin.session-roles.assignments.changed` and `plugin.session-roles.roles.changed` (no page reload needed).

### CLI (`hermes role ...`)
- `hermes role list [--json]` — tabular list: `ROLE`, `CHARS`, `SESSIONS`, `STATUS` (`ok` or `INVALID: <reason>`).
- `hermes role show <name> [--json]` — prints metadata header (including exact body + header char count, icon source, and any validation error) + markdown body.
- `hermes role write <name> (--file <path> | --stdin) [--icon-json <json> | --icon-hint <text> | --no-auto-icon] [--json]` — validates the ceiling (and an explicit icon, before the markdown write), writes atomically, refreshes all holders, and prints the refreshed-session count. Omitting an icon on a non-builtin role that has none yet attempts freeform generation. A generation failure still saves the role and leaves the hexagon fallback.
- `hermes role icon <name> [--hint <text> | --path <d> ... | --color <c> | --reset] [--json]` — generates, saves, or clears the sidecar icon and broadcasts `roles.changed`.
- `hermes role seed [--force] [--json]` — copies the bundled `project-owner` and `orchestrator` starters into the profile `roles/` directory. Existing files stay unless `--force` is set. A fresh profile has an empty `roles/` directory until seed or write.
- `hermes role set <session-id-or-title> <role>` — assigns role to a session's durable lineage root and requests next-turn refresh on its tip.
- `hermes role clear <session-id-or-title>` — clears role and requests next-turn refresh on its tip.
- `hermes role create-session --role <name> --title <title> [--cwd <dir>] [--model <m>] [--provider <p>] [--json]` — validates role, calls `session.create` (human-visible default source), tags the new durable lineage root immediately, prints `session_id`.

---

## Comparables Look & Flow Notes

- Borrowed Claude Code's `/output-style` simplicity for `/role <name>` / `/role off` and single-markdown-file storage.
- Borrowed Zed's non-intrusive per-thread badge posture rather than Cursor's multi-rule stacking drawer.
- Kept Hermes's dark jewel-tone ink for the 13px marks (teal, amethyst, sapphire, and the rest of the six-color palette) and `SESSION_ROW_AREAS` slot ownership so core owns row layout, drag handles, hover menus, and selection states. The shipped row is borderless (Variant C), not a filled pill.

---

## Not This

- No modal role editor or rich-text UI in Slice 1 (edits happen conversationally or via markdown files).
- No role picker dropdown in the chat composer (slash command `/role <name>` is fast and uniform across phone, desktop, CLI, and messaging).
- No stacking multiple badges on one sidebar row (one role per session = at most one icon and label).
- No automatic role assignment based on working directory or git repository.
- No Project UI owner-badge wiring yet (deferred cleanly to Slice 2 via the `resolve_effective_role` seam).
