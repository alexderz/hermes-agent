# HLD — Session Roles

- **Branch:** `integrate/session-roles` (base `e32fbab1a0`)
- **Plugin:** `plugins/session-roles/` (opt-in bundled plugin, profile-scoped data under `<HERMES_HOME>/plugin-data/session-roles/`, formatted in user-facing output via `display_hermes_home()`)
- **Related docs:** [ux.md](ux.md) · [comparables.md](comparables.md) · [lld.md](lld.md) · [mockup.md](mockup.md) · [gate/README.md](gate/README.md)

---

## Problem

Long-lived Hermes conversations play sharply different behavioral roles inside the same profile and often the same repository — for example, a **Project Owner** chat that stays interruptible and delegates work vs. a **Workstream Orchestrator** chat that drives a bounded workstream by coordinating workers vs. an untagged scratch chat.

Today, there is no clean per-session behavioral role mechanism:
- Putting conditional prose ("if you are the owner do X; if you are the orchestrator do Y") in `SOUL.md` or workspace `AGENTS.md` wastes prompt budget on every turn, leaks instructions across unrelated chats, and causes role confusion.
- Using separate profiles/bots fragments session lists, memory, and credentials for what is purely a behavioral posture.
- Telling an agent to read a role file via a tool or skill wastes turns, loses instructions on compaction, and still drifts when edited centrally.
- Injecting per-turn user messages via `pre_llm_call` breaks provider prefix caching on every turn and clutters transcripts.

## Goals

1. **Named markdown roles, profile-scoped:** Store each role as one plain markdown file (`<HERMES_HOME>/plugin-data/session-roles/roles/<name>.md`, dir mode `0700`, file mode `0600`) with atomic writes, TOCTOU-safe symlink-free reads, and strict name/size validation.
2. **Zero-waste system-prompt injection & bounded tool footprint:** Inject the assigned role body via a single `register_system_prompt_section` callback (`session-roles.role`). Unassigned sessions return `""` — zero bytes and no section heading in the system prompt. Because `session-roles` is an **opt-in** bundled plugin (not default-enabled), stock installs and `tests/ci/test_prompt_surface.py` are unaffected; when enabled, the plugin registers one compact `session_role` tool schema under toolset `"session-roles"`.
3. **Hard ceiling, never silent drop (on write OR external edit):** Respect core's 4,000-character per-section limit (`hermes_cli/plugins_dispatch.py:100`) by refusing oversized or marker-bearing writes loudly before saving (accounting for the plugin's own `# Session Role: <name>\n\n` header). In addition, re-validate role files on read so an externally hand-edited file that breaks the ceiling or injects reserved markers logs at `ERROR`, returns `""` cleanly, and surfaces its exact `invalid_reason` in `/role show`, `/role list`, `hermes role list`, and `plugin.session-roles.state`.
4. **Durable per-conversation binding:** Key role assignments by durable compression-lineage root (`conversation_id`), surviving compaction rotations and matching `apps/desktop`'s `sessionPinId` (`_lineage_root_id`). At most one role per session.
5. **Atomic live updates from chat:** One tool/CLI action from an operator-owned interactive session updates a role file atomically and calls `request_prompt_refresh` on the compression-lineage tip of every session holding that role — never mutating an in-flight turn, taking effect on each holder's next turn (one cache break each; note `request_prompt_refresh` performs a full system-prompt rebuild per `agent/prompt_refresh.py:99-104`, and `refresh_warm_prompt` at `:125` fires only on warm sessions with non-empty history because empty sessions build fresh on Turn 1).
6. **Strict worker & fork exclusion:** Delegated subagents (`delegate_task`, including `action='continue'` and post-resume compaction) and detached forks/side agents (`/btw`, `background_review` including routed forks, `/refine`, `/background`) NEVER inherit the parent chat's role.
7. **Specialist create-and-tag:** One-step CLI and tool action to create a live, user-visible specialist session (omitting `source` so canonical `session.create` defaults to `"cli"`, never `"tool"`) and tag it with a role *before* its kickoff message is sent via intercom, so Turn 1 builds with the role already present and the session appears in every sidebar/picker.
8. **`/new` and `/branch` carry-over:** Both `/new` and `/branch` preserve an explicit chat role; `/role off` clears it.
9. **Glanceable visibility on narrow phone & desktop:** Borderless trailing 13px inline SVG plus a muted label (Variant C) on tagged sidebar rows in `apps/desktop` (0.23 Webapp) via `SESSION_ROW_AREAS.trailing`, live-updated on role changes, plus `/role show` in chat (including touch devices without hover).
10. **Slice 2 Project UI resolver seam:** Cleanly order role resolution so Slice 2 can derive a project's owner role from `projects.owner_session_id` without schema rework, without copying derived ownership across `/branch`, and without clobbering manual role tags.
11. **Freeform sidebar icons:** Built-in crown and dispatch marks for the starter roles, a hexagon fallback for every other role, and operator-supplied or model-generated 16×16 path icons stored in `role-meta.json` (never inside the role markdown, so the 4,000-char prompt budget stays untouched).

## Non-goals

- Raising core's 4,000-character section ceiling or splitting one role across multiple prompt sections.
- Stacking multiple roles on one session.
- Folder-scoped or repository-scoped role files, or folder-wide role inheritance.
- Separate profiles/bots for roles, or coupling toolsets/model overrides to roles.
- An interactive `/role edit` terminal/web text editor (edits happen via chat tool, CLI, or editing the markdown file directly).
- Implementing `projects.owner_session_id` itself (owned by the sibling Project UI Slice 2 chunk; Slice 1 ships only the clean resolver seam).
- Modifying legacy `web/` UI (the active 0.23 Webapp is `apps/desktop`).

## Users / Operators

- **Operator (phone 390px Webapp, desktop app, CLI):** Assigns and clears roles in chat (`/role <name>`, `/role off`), scans tagged chats in the narrow phone sidebar, updates role instructions conversationally ("update the orchestrator role to ...") from operator-owned local or 1:1 DM sessions, and spawns pre-tagged specialist sessions.
- **Project Owner / Orchestrator sessions:** Read, update, and list roles via the `session_role` agent tool (subject to the operator-owned interactive session boundary), and create pre-tagged specialist sessions before kicking them off via intercom.
- **Delegated workers (`delegate_task`) & detached forks:** Explicitly excluded from inheriting parent roles and blocked from mutating role definitions or assignments, even under `plugins.isolation: host`.

## UX / Stories

See [ux.md](ux.md) for all user journeys and stories (`SRL-01` through `SRL-08`), [mockup.md](mockup.md) for the three sidebar row indicator variants, and [gate/design-gate.html](gate/design-gate.html) for the standalone visual review package.

## Comparables

See [comparables.md](comparables.md) for analysis of Claude Code subagents/output styles, Cursor Custom Modes/Rules, Zed Assistant Profiles, and Hermes's native prompt-section + prompt-refresh primitives.

## Architecture / Shape

`session-roles` ships as an opt-in bundled Hermes plugin (`plugins/session-roles/`). Worker exclusion, branch and reset carry-over, and the sidebar badge all live inside the plugin. No core file is modified.

```
┌────────────────────────────────────────────────────────────────────────────┐
│  Surfaces                                                                  │
│  ┌──────────────┐  ┌──────────────────┐  ┌─────────────┐  ┌─────────────┐ │
│  │ Chat Slash   │  │ Agent Tool       │  │ CLI         │  │ apps/desktop│ │
│  │ /role ...    │  │ session_role     │  │ hermes role │  │ plugin.js   │ │
│  └──────┬───────┘  └────────┬─────────┘  └──────┬──────┘  └──────┬──────┘ │
└─────────┼───────────────────┼───────────────────┼────────────────┼────────┘
          │                   │                   │                │
          │ register_command  │ register_tool     │ register_cli   │ host.request('plugin.session-roles.state')
          │                   │ (operator-gated)  │                │ ctx.onEvent('plugin.session-roles.assignments.changed')
          ▼                   ▼                   ▼                ▼
┌────────────────────────────────────────────────────────────────────────────┐
│  plugins/session-roles/  (Profile-scoped inside gateway / CLI process)     │
│                                                                            │
│  ┌────────────────────┐  ┌──────────────────────────────────────────────┐ │
│  │ RoleStore          │  │ AssignmentStore                              │ │
│  │ roles/<name>.md    │  │ assignments.json (keyed by lineage root id)  │ │
│  │ • name regex (<=48)│  │ • 0700 dir, atomic write + flock (0600)      │ │
│  │ • 4,000-char gate  │  │ • explicit role or explicit clear tombstone  │ │
│  │ • O_NOFOLLOW read  │  └──────────────────────┬───────────────────────┘ │
│  │ • read re-validate │                         │                         │
│  └─────────┬──────────┘                         │                         │
│            └──────────────────┬─────────────────┘                         │
│                               ▼                                           │
│  ┌──────────────────────────────────────────────────────────────────────┐ │
│  │ resolve_effective_role(session_info, *, ctx)                    │ │
│  │  0. Fast-path exclude, zero DB reads: platform=="subagent",         │ │
│  │     ctx.in_delegated_child(), or non-empty ctx.fork_origin()        │ │
│  │     (plugin_session fallback when ctx is absent)                    │ │
│  │  1. Structural exclude: DELEGATE, _delegate_from, source subagent   │ │
│  │  2. Explicit assignment, or synchronous maybe_materialize_carryover │ │
│  │  3. Optional project-owner resolver hook (no-op in Slice 1)         │ │
│  └────────────────────────────┬─────────────────────────────────────────┘ │
│                               │                                           │
│  Prompt Section Callback      │ Live Update & Existing Hooks              │
│  • session-roles.role         │ • write role -> tip walk ->               │
│    (after_memory, <=4000)     │   persistence.sessions.request_prompt_    │
│  • "" when unassigned,        │   refresh(tip) for every holder           │
│    excluded, or invalid       │ • on_session_reset -> key new_root only   │
│    (ERROR log + reason)       │ • on_session_open -> carryover + stale    │
│                               │   copied-prompt refresh before Turn 1     │
│                               │ • on_session_end -> one check for warm    │
│                               │   CLI/messaging/API branches (Turn 2+)    │
│                               │ • on_session_delete -> prune deleted_ids  │
│                               │ • no on_session_branch (not a core hook)  │
│                               │ • broadcast_plugin_event on change        │
└───────────────────────────────┴───────────────────────────────────────────┘
```

### Core Primitive Parity Verified Against `e32fbab1a0`

1. **System prompt section ceiling (`hermes_cli/plugins_dispatch.py:100, 114-118, 714-723`):** Core checks `len(value.strip()) > 4_000` *before* wrapping with `## Plugin Context: session-roles.role\n<!-- hermes-plugin-section-chars:N -->\n\n`, and skips bodies containing `<!-- hermes-plugin-sections:start -->` or `<!-- hermes-plugin-sections:end -->` with only a `logger.warning`. Our plugin prepends `# Session Role: <name>\n\n` (`18 + len(name)` chars, counted inside the 4,000-char limit), validates on every write, AND re-validates on every read so external hand-edits never drop silently.
2. **Tool schema footprint & `check_fn` (`tools/registry.py:260-273, 389-407`, `tests/ci/test_prompt_surface.py`):** Per `AGENTS.md`, `check_fn` answers external reachability/opt-in (cached ~30s per profile), never per-session surface. Because `session-roles` is an opt-in bundled plugin (not enabled in stock config), stock installs and `tests/ci/test_prompt_surface.py` are completely unaffected. When enabled, it adds one compact `session_role` tool schema under toolset `"session-roles"`; unassigned sessions pay **zero system-prompt bytes**.
3. **Durable conversation lineage key parity & refresh scope:**
   - `agent/prompt_cache_scope.py:43-72`: `conversation_id(agent)` returns `persistence.lineage.lineage(sid)[0]` (compression-lineage root), surviving compaction rotation while isolating `/branch` (`_branched_from`), `/new` (`_reset_from`), and delegates (`_delegate_from`). Note `:55-61`: DB reads triggered from callbacks on an event loop must run off the loop (`#139029`).
   - `persistence/sqlite/conversation/_store/local.py:147-166` & `apps/desktop/src/store/session.ts:463-464` & `apps/desktop/src/app/chat/sidebar/session-row.tsx:532, 578, 592, 602`: superseded reset segments are dropped from listings so the live sidebar row is always the head segment, and `SessionRowSlot` passes `sessionId={sessionPinId(session)}` where `sessionPinId(session) = session._lineage_root_id ?? session.id` — the exact compression-lineage root of the active segment.
   - `hermes_cli/sessions_cmd.py:1393-1398` & `agent/prompt_refresh.py:27-39, 88-129`: `request_prompt_refresh(tip)` must target `persistence.lineage.tip(lineage_root)` because `requested_epoch(agent)` queries `agent.session_id` (the active tip segment). Note that `rebuild_for_refresh` (`:99-104`) performs a **full** system-prompt rebuild (reloading memory, skills, `SOUL.md`, and context files alongside plugin sections), and `refresh_warm_prompt` (`:125`) only runs on warm sessions with non-empty `conversation_history` (empty sessions have no frozen prompt and build fresh on Turn 1 anyway).
4. **Webapp (`apps/desktop`) bundled plugin discovery (`hermes_cli/desktop_plugin_halves.py:294-386`):** `_enabled_bundled_packages` ALREADY auto-materializes `plugins/<name>/desktop/plugin.js` into `<root>/desktop-plugins/<name>/` with `defaultEnabled: true` whenever `<name>` is in `plugins.enabled`. **Zero core patch needed for desktop plugin loading or sidebar rendering.**
5. **Plugin RPC + live event push (`hermes_cli/plugin_rpc.py:18-25`, `gateway/session_controls.py:398-399`, `hermes_cli/plugin_events.py:71-93`):** `ctx.register_rpc("state", ...)` exposes `plugin.session-roles.state` over the gateway WebSocket (profile-scoped by `async_owner_scope`, gated by `session:control`), and `broadcast_plugin_event("session-roles", "assignments.changed", ...)` pushes instant updates to `ctx.onEvent(...)` in `apps/desktop`. **Zero FastAPI router or core patch needed.**

## Persistence

All plugin state lives strictly inside the active profile's plugin data directory (`get_hermes_home() / "plugin-data" / "session-roles"`, created with mode `0700` — no writes to `state.db` or `projects.db` except calling core's public `persistence.sessions.request_prompt_refresh(tip)`):

| Artifact | Path | Owner | Format & Atomicity |
|---|---|---|---|
| Role definitions | `<HERMES_HOME>/plugin-data/session-roles/roles/<name>.md` | `plugins/session-roles/store.py` | UTF-8 markdown inside `0700` dir, temp file + `fsync` + `os.replace`, mode `0600`; TOCTOU-safe `os.O_RDONLY \| os.O_NOFOLLOW` + `fstat` regular-file reads |
| Session assignments | `<HERMES_HOME>/plugin-data/session-roles/assignments.json` | `plugins/session-roles/store.py` | Versioned JSON (`schema_version: 1`), `fcntl.flock` sibling lock, atomic `tmp -> fsync -> os.replace` at mode `0600`. `os.replace` replaces a symlink in place; the shared JSON helper is not used because it follows the link. |
| Role icon metadata | `<HERMES_HOME>/plugin-data/session-roles/role-meta.json` | `plugins/session-roles/icons.py` | `{"schema_version": 1, "icons": {<role>: {paths, circles, color}}}`, sibling lock `.role-meta.json.lock`, same no-follow atomic write, mode `0600` |

- **No cross-profile sharing:** Every read/write resolves `get_hermes_home()` dynamically at call time (never cached at import or `register()` time), matching Hermes's multi-profile invariant (`gateway/AGENTS.md` § Profile scope). User-facing path displays use `display_hermes_home()`.
- **Clear tombstones:** Clearing a role via `/role off` records an explicit `null` tombstone on that conversation lineage (only needed if the session has a `_branched_from`/`_reset_from` parent, otherwise key removal suffices) so fallback lineage checks can never resurrect a cleared parent role.

## Slice 1 vs. Slice 2 Project UI Seam

Today `hermes_cli/projects_db.py:28-40` has **no** `owner_session_id` column on `projects`. A sibling chunk plans adding nullable `projects.owner_session_id` pointing to a durable conversation lineage root.

Slice 1 implements one central resolution function, `resolve_effective_role(session_info, *, project_owner_resolver=None)`:

1. **Worker & fork exclusion gate (always first, zero DB reads on the fast path):** Return `None` when `session_info["platform"] == "subagent"`, when `ctx.in_delegated_child()` is true, or when `ctx.fork_origin()` is non-empty. When `ctx` is absent, the same two probes fall back to `hermes_cli.plugin_session`. A later structural check, only after a session row is loaded, also excludes `lineage_kind == DELEGATE`, a `_delegate_from` marker, and `source == "subagent"`. Prompt exclusion does not read `session_info["is_delegate"]`, `is_side_agent`, or `fork_origin` — the unpatched prompt callback does not supply those keys, and a foreground agent's empty fork origin must still receive its role.
2. **Explicit chat assignment (Slice 1):** Look up `conversation_id` in `assignments.json`. If that key is missing, `maybe_materialize_carryover` runs synchronously inside `resolve_effective_role` and copies an explicit parent role from `_branched_from` or `_reset_from` before Turn 1 renders. If assigned to `<role>`, return `EffectiveRole(name=<role>, source="explicit")`. If explicitly cleared (`role is None`), return `None` (blocks fallback).
3. **Project-owner resolver seam (Slice 2 hook; no-op in Slice 1):** Call optional `project_owner_resolver(conversation_id)` -> if this exact `conversation_id` is a project's `owner_session_id`, return `EffectiveRole(name=<project_owner_role>, source="project-owner")`.

**Invariants preserved across Slice 1 -> Slice 2:**
- **No schema rework:** Slice 1's `assignments.json` stores explicit chat tags keyed by durable lineage root — the exact same key Slice 2's `projects.owner_session_id` uses.
- **Manual tags never clobbered:** Because explicit assignments take precedence over project-derived ownership (and live in separate storage), changing a project's `owner_session_id` in Slice 2 never overwrites a chat's explicit role tag.
- **No `/branch` leak of derived ownership:** The `/branch` carry-over handler checks `source == "explicit"` — explicit chat roles copy across `/branch` (req 9), while Slice 2 project-derived ownership does **not** copy onto branched chats.
- **No folder-wide inheritance:** `project_owner_resolver` matches ONLY exact `conversation_id == projects.owner_session_id`, never `cwd` or `project_folders`.

## Zero Core Patches

The plugin registers only hooks that already exist in core `VALID_HOOKS`: `on_session_reset`, `on_session_open`, `on_session_end`, and `on_session_delete`. It does not register `on_session_branch`, and it does not change `agent/system_prompt.py`.

### Workers and detached forks

`register(ctx)` closes the prompt-section callback over `ctx` and calls `resolve_effective_role(session_info, ctx=ctx)`. The fast path returns `""` with zero database reads when any of these is true:

1. `session_info.get("platform") == "subagent"`.
2. `ctx.in_delegated_child()` is true (`hermes_cli.plugin_session.in_delegated_child()` when `ctx` is absent).
3. `ctx.fork_origin()` is non-empty (`hermes_cli.plugin_session.fork_origin()` when `ctx` is absent).

`agent/turn_facade.py` binds `bind_detached_fork_origin` from `_turn_origin` on every turn, so routed and unrouted `background_review` forks and `/btw` forks have a non-empty `fork_origin()` under `plugins.isolation: host`. A normal foreground agent leaves `_turn_origin` unset, so `fork_origin()` is `""` and the role is injected. `_memory_write_origin` is not a fork signal: it defaults to `"assistant_tool"` on ordinary agents. The unpatched `_plugin_session_info` dict is not consulted for `is_delegate`, `is_side_agent`, or `fork_origin`.

When a session row is loaded, the resolver also returns `None` if `lineage_kind == SessionLineageKind.DELEGATE`, `model_config["_delegate_from"]` is set, or `source == "subagent"`. That structural check runs only after the fast path, so workers that never have a row still skip the database.

### `/branch` and `/new` without a branch hook

Carry-over does not wait for a hook that core does not fire. Canonical `/branch` (CLI, TUI/Desktop seed, gateway, and API fork) stores the parent's `system_prompt` on the child. A warm child replays that stored prompt on Turn 1 unless `request_prompt_refresh` has already stamped the session.

- `maybe_materialize_carryover`, called synchronously from `resolve_effective_role` on Turn 1, copies an explicit parent role (`source == "explicit"` and a truthy role) onto the child's lineage root. The parent is `_branched_from`, `_reset_from`, or `parent_session_id` when `lineage_kind` is `BRANCH` or `RESET` (the gateway `/branch` shape). The copy is `put_assignment_if_absent` under the assignments lock, so a concurrent `/role off` tombstone on the child is never overwritten. `assignments.changed` fires only when the key was absent. Slice 2 roles with `source != "explicit"` are not copied.
- `on_session_reset` does the same write when core fires it. Viewer close (`new_session_id` empty, so the new id collapses onto the old id) is a no-op. The write targets only `assignments[new_root]`. `logical_session_id` is a read fallback, never a second write key.
- On Webapp, Desktop, and TUI local open, `on_session_open` calls `sync_branch_carryover_and_refresh` before Turn 1. That materializes the child assignment and compares the copied `system_prompt` with the child's effective role section (empty when there is no role, a clear tombstone, or an invalid file). The comparison uses the last canonical `<!-- hermes-plugin-sections:start -->` … `end` container. The warm prompt stays cached only when its `session-roles.role` section bytes equal the effective rendered section. Other plugins' sections in that container are ignored. When the copy is non-empty and stale, `request_prompt_refresh(session_id)` runs so Turn 1 rebuilds the prompt and keeps pinned tools. An empty stored prompt is left alone, because Turn 1 builds it fresh.
- CLI, messaging gateway, and API warm branches do not fire `on_session_open` before Turn 1, so Turn 1 replays the parent's copied prompt verbatim (zero core patches). `on_session_end` then materializes `assignments[child_root]` and schedules a refresh when that copy is stale, so Turn 2+ gets the effective role. An in-memory set of `(plugin data directory, session_id)` pairs, cleared at 4,096 entries, records a session only after that sync succeeds. Empty ids and fast-excluded delegated or fork turns are skipped. A persistence-open error or a failed session lookup is not recorded, so the next turn retries.
- `on_session_delete` prunes `deleted_ids` when that list is present, otherwise `[session_id]`, and skips `reason == "archive"`.

A classic CLI `/new` that writes neither an `on_session_reset` payload with distinct old and new ids nor a `_reset_from` marker cannot carry a role. Closing that gap would require a core change, so it is accepted. Gateway `/new` that already fires `on_session_reset` with both ids, and any branch or reset row that stores a parent marker, still carry an explicit role.

## Worker Rules & Write Authorization

- Delegated subagents (`delegate_task` spawn, `action='continue'`, and post-resume compaction) and detached forks/side agents (`/btw`, `background_review` including routed forks, `/refine`, `/background`) NEVER receive the parent session's role.
- **Mutating `session_role` actions (`write`, `create_session`, and cross-session `set`/`clear`) are allowed ONLY from operator-owned interactive sessions** (local `cli`/`tui`/`desktop`/`acp` sessions or authorized 1:1 DMs) — NEVER from delegated subagents, detached forks, group/channel chats, cron, kanban, webhook, or peer-inbound turns.
- **Host-isolation parity (`plugins.isolation: host`):** Because module-level ContextVars are absent in the plugin host process, the `session_role` write gate checks BOTH gateway-proxied `ctx` methods (`ctx.in_delegated_child()`, `ctx.fork_origin()`, `ctx.turn_origin()`, `ctx.current_cron_execution()`, `ctx.session_source()` — forwarded to the calling turn's gateway ContextVars via `PluginHost._serve_ctx`, `hermes_cli/plugins_context.py:220-223, 421-460`) AND a structural SQLite `SessionRecord` check on the caller's `session_id` (`_delegate_from` at `tools/delegate_tool.py:382`, `lineage_kind`, `source`, `chat_type`). See [lld.md](lld.md) § 4.3 & § 5. As a bundled plugin, `hermes_cli/plugins_loader.py` loads `session-roles` in-process, so `require_operator` reads those context variables directly when `ctx` is absent. `validate_plugin_dir` still records the isolation audit as `host_ready`; that verdict does not move this bundled plugin into the plugin host.

## Risks

| Risk | Likelihood | Impact | Mitigation |
|---|---|---|---|
| Aggregate 8,000-char plugin section budget exceeded when other plugins also register prompt sections (`hermes_cli/plugins_dispatch.py:102, 682`) | Medium | Role section skipped if later alphabetically | Keep starter roles concise (measured starters: `project-owner` `3,421` body / `3,452` rendered with `548` chars headroom; `orchestrator` `2,591` body / `2,621` rendered with `1,379` chars headroom); warn in `show`/`write` if total active sections approach 8,000 chars; log clearly if skipped. |
| User hand-edits `roles/<name>.md` externally past 4,000 chars or inserts a reserved persistence marker | Medium | Core `_render_prompt_section_text` would silently skip with a single warning | Prompt-section callback re-runs `validate_role_body` on every read: logs loudly at `ERROR`, returns `""` cleanly, and surfaces `invalid_reason` visibly in `/role show`, `/role list`, `hermes role list`, and `plugin.session-roles.state` so the UI/CLI never pretends the role is active. |
| Warm `/branch` replays a copied `system_prompt` | High (by design; zero core patches) | Turn 1 can keep the parent's role text, including after a clear | Webapp/Desktop/TUI `on_session_open` refreshes a stale copy before Turn 1 and leaves a matching prompt cached. CLI/messaging/API Turn 1 replays the copy; `on_session_end` materializes the assignment and schedules refresh for Turn 2+. |
| Stale role assignments accumulate for deleted sessions | Low | Tiny JSON growth + unnecessary no-op `request_prompt_refresh` | Hook `on_session_delete` (reading `deleted_ids` if present else `[session_id]`, skipping soft-archive `reason == "archive"`) to prune deleted lineage roots from `assignments.json`. |
| Uninitialized messaging chat runs `/role <name>` before first turn (`session_id` is `None`) | Low | Confusing failure if unhandled | Detect `session_id is None` in `/role` handler and return a clear actionable message ("Send one message or run `/new` first so this chat has a session ID"). |

## Disclosed Guardrails

All five guardrails are disclosed explicitly with rationale, cost, and how to change or remove each one:

1. **Loud 4,000-character ceiling & reserved-marker refusal (write + external-edit read):**
   - *Why:* Core silently skips any plugin prompt section exceeding 4,000 stripped chars or containing `<!-- hermes-plugin-sections:start/end -->` (`hermes_cli/plugins_dispatch.py:714-723`). Refusing on write and surfacing `invalid_reason` on read prevents silent prompt loss.
   - *Cost:* Individual role bodies are bounded to `4,000 - (18 + len(name))` chars (e.g., 3,969 for `project-owner`, 3,970 for `orchestrator`).
   - *How to change/remove:* Core's `MAX_SYSTEM_PROMPT_SECTION_CHARS` (`hermes_cli/plugins_dispatch.py:100`) governs the ceiling; changing it requires a core PR, while marker rejection is a core security invariant.
2. **Next-turn-only prompt refresh:**
   - *Why:* Preserves Hermes's prompt-cache invariant and avoids mutating an in-flight turn mid-stream.
   - *Cost:* Role edits/reassignments apply on the next turn (one full system-prompt rebuild / cache break per affected warm holder, per `agent/prompt_refresh.py:99-104`).
   - *How to change/remove:* Removing this would violate Hermes's prompt-caching invariant; immediate adoption is only possible by starting a new turn or `/new`.
3. **Operator-owned interactive session write gate on `session_role`:**
   - *Why:* Prevents delegated subagents, detached forks (`background_review`, `/btw`), shared group/channel chats, and cron/kanban/webhook/peer automation turns from rewriting global role definitions or reassigning other sessions.
   - *Cost:* Automation turns, group chats, and subagents have read-only (`list`/`get`) access to `session_role`. `write`, `set`, and `clear` are refused on every non-None `turn_origin`, including an operator session's `process_notification` or `delegation_result` wake. `create_session` may run on an exact `delegation_result` wake only when a persisted session row is an operator direct or private chat (`chat_type` `dm` or `private`) and the caller is not a child, fork, cron, or oneshot. A missing row, a blank `chat_type`, or any other chat type fails closed on that path. A normal interactive turn may still proceed when the row is missing or `chat_type` is unset. Every other origin stays blocked. Role edits must be driven from a human-initiated turn in an operator local session (`cli`/`tui`/`desktop`/`acp`), an authorized 1:1 DM, `/role`, or the `hermes role` CLI.
   - *How to change/remove:* Controlled by `require_operator` in `plugins/session-roles/tool.py`; could be relaxed per-profile via plugin config in a future slice if an operator explicitly opts in.
4. **Role-name grammar (`^[a-z0-9][a-z0-9_-]{0,47}$`):**
   - *Why:* Guarantees safe single-segment filenames (no path traversal, spaces, or shell/slash parsing ambiguity) and keeps the `# Session Role: <name>\n\n` header bounded to at most 66 chars.
   - *Cost:* Role names must be 1–48 lowercase ASCII alphanumeric/hyphen/underscore characters starting with a letter or digit.
   - *How to change/remove:* Single regex constant `ROLE_NAME_RE` in `plugins/session-roles/store.py` (adjusting max length only changes header headroom).
5. **Reserved role names (`off`, `none`, `clear`, `show`, `list`, `help`, `icon`):**
   - *Why:* Prevents role filenames from colliding with `/role` slash subcommands (`/role off`, `/role show`, `/role list`, `/role icon`).
   - *Cost:* Those seven words cannot be used as role names.
   - *How to change/remove:* Single frozenset `RESERVED_ROLE_NAMES` in `plugins/session-roles/store.py` (only removable if `/role` subcommands are prefixed, e.g., `--show`).
