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
9. **Glanceable visibility on narrow phone & desktop:** Compact trailing role label on tagged sidebar rows in `apps/desktop` (0.23 Webapp) via `SESSION_ROW_AREAS.trailing`, live-updated on role changes, plus `/role show` in chat (including touch devices without hover).
10. **Slice 2 Project UI resolver seam:** Cleanly order role resolution so Slice 2 can derive a project's owner role from `projects.owner_session_id` without schema rework, without copying derived ownership across `/branch`, and without clobbering manual role tags.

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

`session-roles` ships as an opt-in bundled Hermes plugin (`plugins/session-roles/`) with a tiny, generic, upstreamable core patch (2 focused seams totaling ~30 lines of Python plus hook catalog/doc rows, proved necessary below).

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
│  │ resolve_effective_role(session_info)                                 │ │
│  │  0. Fast-path exclude via session_info strings (is_delegate=="1" /   │ │
│  │     is_side_agent=="1" / fork_origin!="" / platform=="subagent") ->  │ │
│  │     zero DB reads on workers/forks; plus ContextVar & off-loop DB    │ │
│  │  1. Explicit chat assignment (load-bearing carryover materialization │ │
│  │     if _branched_from/_reset_from hook has not finished yet)         │ │
│  │  2. Optional project-owner resolver hook (no-op in Slice 1)          │ │
│  └────────────────────────────┬─────────────────────────────────────────┘ │
│                               │                                           │
│  Prompt Section Callback      │ Live Update & Lifecycle Hooks             │
│  • session-roles.role         │ • write role -> tip walk ->               │
│    (after_memory, <=4000)     │   persistence.sessions.request_prompt_    │
│  • "" when unassigned or      │   refresh(tip) for every holder           │
│    invalid (loud ERROR log +  │ • on_session_reset -> key new_root only   │
│    surfaced invalid_reason)   │ • on_session_branch -> carry explicit role│
│                               │ • on_session_delete -> prune deleted_ids  │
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
| Session assignments | `<HERMES_HOME>/plugin-data/session-roles/assignments.json` | `plugins/session-roles/store.py` | Versioned JSON (`schema_version: 1`), `fcntl.flock` sibling lock + `atomic_json_write(..., mode=0o600)` |

- **No cross-profile sharing:** Every read/write resolves `get_hermes_home()` dynamically at call time (never cached at import or `register()` time), matching Hermes's multi-profile invariant (`gateway/AGENTS.md` § Profile scope). User-facing path displays use `display_hermes_home()`.
- **Clear tombstones:** Clearing a role via `/role off` records an explicit `null` tombstone on that conversation lineage (only needed if the session has a `_branched_from`/`_reset_from` parent, otherwise key removal suffices) so fallback lineage checks can never resurrect a cleared parent role.

## Slice 1 vs. Slice 2 Project UI Seam

Today `hermes_cli/projects_db.py:28-40` has **no** `owner_session_id` column on `projects`. A sibling chunk plans adding nullable `projects.owner_session_id` pointing to a durable conversation lineage root.

Slice 1 implements one central resolution function, `resolve_effective_role(session_info, *, project_owner_resolver=None)`:

1. **Worker & fork exclusion gate (always first, zero DB reads on fast path):** If delegate, side agent, or detached fork (`is_delegate=="1"`, `is_side_agent=="1"`, `fork_origin!=""`, `platform=="subagent"`, or ContextVar/off-loop DB check) -> return `None`.
2. **Explicit chat assignment (Slice 1):** Look up `conversation_id` in `assignments.json` (with load-bearing `maybe_materialize_carryover` from `_branched_from`/`_reset_from` if the off-loop lifecycle hook hasn't landed yet). If assigned to `<role>`, return `EffectiveRole(name=<role>, source="explicit")`. If explicitly cleared (`role is None`), return `None` (blocks fallback).
3. **Project-owner resolver seam (Slice 2 hook; no-op in Slice 1):** Call optional `project_owner_resolver(conversation_id)` -> if this exact `conversation_id` is a project's `owner_session_id`, return `EffectiveRole(name=<project_owner_role>, source="project-owner")`.

**Invariants preserved across Slice 1 -> Slice 2:**
- **No schema rework:** Slice 1's `assignments.json` stores explicit chat tags keyed by durable lineage root — the exact same key Slice 2's `projects.owner_session_id` uses.
- **Manual tags never clobbered:** Because explicit assignments take precedence over project-derived ownership (and live in separate storage), changing a project's `owner_session_id` in Slice 2 never overwrites a chat's explicit role tag.
- **No `/branch` leak of derived ownership:** The `/branch` carry-over handler checks `source == "explicit"` — explicit chat roles copy across `/branch` (req 9), while Slice 2 project-derived ownership does **not** copy onto branched chats.
- **No folder-wide inheritance:** `project_owner_resolver` matches ONLY exact `conversation_id == projects.owner_session_id`, never `cwd` or `project_folders`.

## Minimal Core Patches (Proved Necessary)

Two tiny, generic, upstreamable core additions (~30 lines of Python plus hook catalog/doc updates) are strictly required where plugin-only mechanisms have verified gaps:

### Core Patch 1 — Structural Delegate / Side-Agent / Fork Metadata in `_plugin_session_info` (~9 lines)
- **File:** `agent/system_prompt.py:87-100`
- **Proof why plugin-only is insufficient:**
  - `tools/delegate_tool.py:365` sets `child._inherited_conversation_id = conversation_id(parent_agent)` and `agent/background_review.py:1117` sets `review_agent._inherited_conversation_id = conversation_id(agent)`. Therefore `session_info["conversation_id"]` in a delegate child or `background_review` fork IS the parent chat's `conversation_id`.
  - `agent/background_review.py:1023-1047, 1067-1117` (`_fork_init_kwargs` / `build_cache_parity_fork`) leaves `side_agent` `False`, keeps the parent's `platform`, sets `_persist_disabled=True` (no SQLite `_delegate_from` row), and stamps `_turn_origin` (`:1101`) with `write_origin` (default `"background_review"`, or `"side_question"` for `/btw`). A routed review fork (`_routed=True`) rebuilds its own system prompt, so relying only on `side_agent` or `platform == "subagent"` would inject the parent's role into routed `background_review` forks.
  - Under `plugins.isolation: host` (`hermes_cli/plugin_session.py:59-78, 129-142`), module-level ContextVars are absent inside the plugin host process. Stamping stringified flags directly into `_plugin_session_info` avoids any ContextVar dependency or DB read during prompt rendering.
- **Patch (preserving `_plugin_session_info`'s `dict[str, str]` contract):** Add string-valued keys to `_plugin_session_info(agent)` (`agent/system_prompt.py:87-100`):
  - `"is_delegate"`: `"1"` if `(getattr(agent, "platform", None) == "subagent" or int(getattr(agent, "_delegate_depth", 0) or 0) > 0 or bool(getattr(agent, "_subagent_id", None)))` else `""`
  - `"is_side_agent"`: `"1"` if `getattr(agent, "side_agent", False)` else `""`
  - `"fork_origin"`: `str(getattr(agent, "_turn_origin", "") or "")` ONLY (matching core's own fork detection at `agent/turn_facade.py:167-169`; `_memory_write_origin` MUST NOT be used as a fallback because `agent/agent_init.py:496` defaults `_memory_write_origin` to `"assistant_tool"` on every normal foreground agent, which would exclude every ordinary session)
  - `"parent_session_id"`: `str(getattr(agent, "_parent_session_id", None) or "")`
  - Existing plugins ignore additive string keys in `session_info`. Our plugin ALSO keeps defense-in-depth checks (`platform == "subagent"`, `in_delegated_child()`, `fork_origin()`, and off-loop SQLite `_delegate_from` / `SessionLineageKind.DELEGATE`).

### Core Patch 2 — Generic `on_session_branch` Hook & `on_session_reset` Parity (~20 lines + hook docs)
- **Files:** `hermes_cli/plugins.py:113`, `hermes_cli/plugins_dispatch.py:42-57`, `hermes_cli/hooks.py:123-131`, `gateway/session_mutations.py:302`, `gateway/slash_commands_session.py:1362, 1440-1452`, `hermes_cli/cli_commands_mixin.py:788, 817`, `hermes_cli/cli_session_mixin.py:500, 658`, `website/docs/developer-guide/plugins/index.md` (per `hermes_cli/plugins.py:111`), `website/docs/user-guide/features/hooks.md`
- **Proof why plugin-only is insufficient:**
  - **Every `/branch` path fires ZERO plugin hooks today:** canonical v0.23 `session.mutate(operation='branch')` (`gateway/session_mutations.py:297-310`), gateway messaging `_handle_branch_command` (`gateway/slash_commands_session.py:1362-1463`), and classic CLI `_handle_branch_command` (`hermes_cli/cli_commands_mixin.py:759-821`) all write `_branched_from` without notifying plugins.
    - On legacy gateway messaging `/branch` (`gateway/slash_commands_session.py:1421`) and classic CLI `/branch` (`hermes_cli/cli_commands_mixin.py:788-794`), core copies `parent.system_prompt` verbatim, so without a branch hook a plugin misses the branch during a central role update's `request_prompt_refresh` fan-out and cannot render the sidebar pill immediately.
    - On canonical v0.23 `branch_in_transaction` (`persistence/sqlite/authority/_mutation_publish.py:124-127`), core passes `system_prompt=None` and copies only `system_prompt_hash`, so the branched child rebuilds its prompt on Turn 1. Firing `on_session_branch` immediately updates the sidebar pill and assignment store, while `maybe_materialize_carryover` inside `resolve_effective_role` guarantees Turn 1 prompt parity even if Turn 1 races ahead of the off-loop hook.
  - **Two `/new` paths lack reset-source parity:** Gateway messaging `/new` (`gateway/slash_commands_session.py:267-270, 351`) ALREADY fires `on_session_reset(old_session_id=old_sid, new_session_id=new_sid)`. However, classic CLI `new_session` (`hermes_cli/cli_session_mixin.py:500-503, 658`) omits `old_session_id` from `on_session_reset` and writes no `_reset_from` marker, and canonical `session.mutate(operation='reset')` (`gateway/session_mutations.py:297-310`) fires no `on_session_reset` hook at all.
- **Patch:**
  1. Register generic `"on_session_branch"` in `VALID_HOOKS` (`hermes_cli/plugins.py:113`), add it to `_HOOK_TIMEOUT_BOUNDED_HOOKS` (`hermes_cli/plugins_dispatch.py:42-52`) and `_HOOK_CALL_IDENTITY_FIELDS` (`:55-57`, `("session_id",)`), add its sample payload in `hermes_cli/hooks.py:123-131`, and document it in `website/docs/developer-guide/plugins/index.md` and `website/docs/user-guide/features/hooks.md`. Fire it (off-loop, bounded, fail-open, under owning profile scope) with `session_id=new_sid, parent_session_id=parent_sid, platform=..., reason="branch"` at the 3 branch commit sites (`gateway/session_mutations.py:302`, `gateway/slash_commands_session.py:1440-1452` after `switch_session`, `hermes_cli/cli_commands_mixin.py:817` after `_sync_agent_to_session`).
  2. Pass `old_session_id` / `new_session_id` in `hermes_cli/cli_session_mixin.py:500-503, 658`, and fire `on_session_reset` on `operation == 'reset' and applied` in `gateway/session_mutations.py:302` with `session_id=new_target, old_session_id=prev_target, new_session_id=new_target, logical_session_id=ref.session_id, reason="new_session"`. On reset, `session-roles` keys ONLY the new compression root (`new_root`) because superseded reset segments are excluded from listings (`persistence/sqlite/conversation/_store/local.py:147-166`).
  - No plugin-specific logic enters core; both hooks are standard additive lifecycle surfaces usable by any plugin.

## Worker Rules & Write Authorization

- Delegated subagents (`delegate_task` spawn, `action='continue'`, and post-resume compaction) and detached forks/side agents (`/btw`, `background_review` including routed forks, `/refine`, `/background`) NEVER receive the parent session's role.
- **Mutating `session_role` actions (`write`, `create_session`, and cross-session `set`/`clear`) are allowed ONLY from operator-owned interactive sessions** (local `cli`/`tui`/`desktop`/`acp` sessions or authorized 1:1 DMs) — NEVER from delegated subagents, detached forks, group/channel chats, cron, kanban, webhook, or peer-inbound turns.
- **Host-isolation parity (`plugins.isolation: host`):** Because module-level ContextVars are absent in the plugin host process, the `session_role` write gate checks BOTH gateway-proxied `ctx` methods (`ctx.in_delegated_child()`, `ctx.fork_origin()`, `ctx.turn_origin()`, `ctx.current_cron_execution()`, `ctx.session_source()` — forwarded to the calling turn's gateway ContextVars via `PluginHost._serve_ctx`, `hermes_cli/plugins_context.py:220-223, 421-460`) AND a structural SQLite `SessionRecord` check on the caller's `session_id` (`_delegate_from` at `tools/delegate_tool.py:382`, `lineage_kind`, `source`, `chat_type`). See [lld.md](lld.md) § 4.3 & § 5.

## Risks

| Risk | Likelihood | Impact | Mitigation |
|---|---|---|---|
| Aggregate 8,000-char plugin section budget exceeded when other plugins also register prompt sections (`hermes_cli/plugins_dispatch.py:102, 682`) | Medium | Role section skipped if later alphabetically | Keep starter roles concise (measured starters: `project-owner` `3,421` body / `3,452` rendered with `548` chars headroom; `orchestrator` `2,591` body / `2,621` rendered with `1,379` chars headroom); warn in `show`/`write` if total active sections approach 8,000 chars; log clearly if skipped. |
| User hand-edits `roles/<name>.md` externally past 4,000 chars or inserts a reserved persistence marker | Medium | Core `_render_prompt_section_text` would silently skip with a single warning | Prompt-section callback re-runs `validate_role_body` on every read: logs loudly at `ERROR`, returns `""` cleanly, and surfaces `invalid_reason` visibly in `/role show`, `/role list`, `hermes role list`, and `plugin.session-roles.state` so the UI/CLI never pretends the role is active. |
| Turn 1 of a canonical `/branch` or `/new` races ahead of off-loop `on_session_branch`/`on_session_reset`, or legacy `/branch` replays copied `system_prompt` | High (by design) | Missing role on Turn 1 or missed refresh sweep | `maybe_materialize_carryover` inside `resolve_effective_role` is load-bearing for Turn 1 parity before off-loop hooks finish; `on_session_branch` / `on_session_reset` materialize at commit for immediate sidebar pills and future refresh sweeps, with `on_session_open` / `state` RPC fallback. |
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
   - *Cost:* Automation turns, group chats, and subagents have read-only (`list`/`get`) access to `session_role`; because `ctx.turn_origin() is not None` is gated, writes are also refused on an operator session's `process_notification` or `delegation_result` callback turns (a safe default; human-initiated turns in the same operator session work normally). Role edits must be driven from a human-initiated turn in an operator local session (`cli`/`tui`/`desktop`/`acp`), an authorized 1:1 DM, `/role`, or the `hermes role` CLI.
   - *How to change/remove:* Controlled by `_require_operator_interactive_session` in `plugins/session-roles/tool.py`; could be relaxed per-profile via plugin config in a future slice if an operator explicitly opts in.
4. **Role-name grammar (`^[a-z0-9][a-z0-9_-]{0,47}$`):**
   - *Why:* Guarantees safe single-segment filenames (no path traversal, spaces, or shell/slash parsing ambiguity) and keeps the `# Session Role: <name>\n\n` header bounded to at most 66 chars.
   - *Cost:* Role names must be 1–48 lowercase ASCII alphanumeric/hyphen/underscore characters starting with a letter or digit.
   - *How to change/remove:* Single regex constant `ROLE_NAME_RE` in `plugins/session-roles/store.py` (adjusting max length only changes header headroom).
5. **Reserved role names (`off`, `none`, `clear`, `show`, `list`, `help`):**
   - *Why:* Prevents role filenames from colliding with `/role` slash subcommands (`/role off`, `/role show`, `/role list`).
   - *Cost:* Those six words cannot be used as role names.
   - *How to change/remove:* Single frozenset `RESERVED_ROLE_NAMES` in `plugins/session-roles/store.py` (only removable if `/role` subcommands are prefixed, e.g., `--show`).
