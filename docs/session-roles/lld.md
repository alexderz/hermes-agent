# LLD — Session Roles

Detailed implementation contract for `plugins/session-roles/` plus two minimal, generic core patches, verified against `integrate/session-roles` (base `e32fbab1a0`).

- **Related docs:** [hld.md](hld.md) · [ux.md](ux.md) · [comparables.md](comparables.md) · [mockup.md](mockup.md) · [gate/README.md](gate/README.md)

---

## 1. Exact Module & File Map

### Bundled Plugin (`plugins/session-roles/`, opt-in via `plugins.enabled`)

| File | Responsibility |
|---|---|
| `plugins/session-roles/plugin.yaml` | Manifest (`name: session-roles`, `provides_tools: [session_role]`, `provides_hooks: [on_session_reset, on_session_branch, on_session_open, on_session_delete]`) |
| `plugins/session-roles/__init__.py` | `register(ctx)`: wires system-prompt section (`session-roles.role`), `/role` slash command, `hermes role` CLI tree, `session_role` tool (capturing `ctx` for host-safe probes), RPC method `state`, and lifecycle hooks |
| `plugins/session-roles/store.py` | Profile-scoped file I/O: role name validation (`^[a-z0-9][a-z0-9_-]{0,47}$`), 4,000-char rendered-section & marker validation (used on BOTH write and read), `0700` dir creation, atomic markdown writes (`0600`), TOCTOU-safe `O_NOFOLLOW` fd reads, locked `assignments.json` read/write (`fcntl.flock` + `atomic_json_write`), clear tombstones |
| `plugins/session-roles/lineage.py` | Durable lineage helpers over public `persistence_assembly` (`open_persistence`, `profile_scope`) with an off-event-loop worker helper (`#139029`): `lineage_root(session_id)`, `lineage_tip(session_id)`, `session_parent_marker(session_id)` (`_branched_from` / `_reset_from` / `_delegate_from`), `refresh_holders(role_name)` |
| `plugins/session-roles/resolver.py` | Single `resolve_effective_role(session_info, *, project_owner_resolver=None)` seam: fast-path worker/fork exclusion -> explicit assignment (with load-bearing `maybe_materialize_carryover`) -> optional Slice 2 project-owner hook; renders `# Session Role: <name>\n\n<body>` and re-validates on read |
| `plugins/session-roles/commands.py` | In-chat `/role <name>|off|show|list` handler + `hermes role list|show|set|clear|write|create-session` CLI setup/dispatch; formats user-facing paths via `display_hermes_home()` and surfaces `invalid_reason` for broken role files |
| `plugins/session-roles/tool.py` | `session_role` tool schema + handler (`list`, `get`, `write`, `set`, `clear`, `create_session`) with operator-owned interactive session gate (working identically in-process and under `plugins.isolation: host`) |
| `plugins/session-roles/specialist.py` | One-step specialist session creation via `discover_gateway_endpoint` + `connect_gateway` (`session.create` with human-visible default source, never `"tool"`) followed by immediate role assignment |
| `plugins/session-roles/desktop/plugin.js` | Plain ESM desktop plugin (`@hermes/plugin-sdk`, `react`, `react/jsx-runtime`), auto-materialized by `hermes_cli/desktop_plugin_halves.py:294-386`, contributing a compact role badge to `SESSION_ROW_AREAS.trailing` |
| `plugins/session-roles/tests/` | Behavior-contract unit & E2E tests (temp `HERMES_HOME`, real plugin discovery, real SQLite persistence, host-isolation tests) |

### Minimal Upstreamable Core Patches (2 Generic Seams, ~30 Lines Python + Hook Docs)

| File & Exact Line | Change | Why Required (Verified) |
|---|---|---|
| `agent/system_prompt.py:87-100` (`_plugin_session_info`) | Preserve `dict[str, str]` return type; add stringified keys: `"is_delegate": "1" if (getattr(agent, "platform", None) == "subagent" or int(getattr(agent, "_delegate_depth", 0) or 0) > 0 or bool(getattr(agent, "_subagent_id", None))) else ""`, `"is_side_agent": "1" if getattr(agent, "side_agent", False) else ""`, `"fork_origin": str(getattr(agent, "_turn_origin", "") or "")`, `"parent_session_id": str(getattr(agent, "_parent_session_id", None) or "")` | `tools/delegate_tool.py:365` and `agent/background_review.py:1117` set `_inherited_conversation_id = conversation_id(parent_agent)`. `agent/background_review.py:1023-1047, 1067-1117` leaves `side_agent` `False`, keeps the parent's `platform`, sets `_persist_disabled=True` (no SQLite row), and stamps `_turn_origin` (`:1101`) with `write_origin`. Match core's fork detection (`agent/turn_facade.py:167-169`) by reading `_turn_origin` ONLY — `_memory_write_origin` MUST NOT be used as a fallback because `agent/agent_init.py:496` defaults it to `"assistant_tool"` on every normal agent. Routed review forks rebuild their own prompt, and under `plugins.isolation: host` (`hermes_cli/plugin_session.py:59-78, 129-142`) module-level ContextVars are absent. Stringified values preserve `_plugin_session_info`'s `dict[str, str]` contract (`agent/system_prompt.py:87`). |
| `hermes_cli/plugins.py:113` (`VALID_HOOKS`) | Add `"on_session_branch"` to `VALID_HOOKS` | Generic lifecycle hook for session branching; no branch hook exists today. |
| `hermes_cli/plugins_dispatch.py:42-57` | Add `"on_session_branch"` to `_HOOK_TIMEOUT_BOUNDED_HOOKS` (`:42-52`) and `"on_session_branch": ("session_id",)` to `_HOOK_CALL_IDENTITY_FIELDS` (`:55-57`). Leave `"on_session_reset"` intentionally unbounded per `:28`. | Keeps hung branch callbacks from stalling the session loop without breaking reset's flush semantics. |
| `hermes_cli/hooks.py:123-131` (`_DEFAULT_PAYLOADS`) | Add `"on_session_branch": {"session_id": "test-branch", "parent_session_id": "test-session", "platform": "cli", "reason": "branch"}` and include `old_session_id` / `new_session_id` in `"on_session_reset"` sample payload | Keeps `hermes hooks test` / `hooks doctor` sample payloads in parity with runtime dispatch. |
| `gateway/session_mutations.py:302` (`write_mutation`) | Beside `post_compaction`: fire `on_session_branch` when `operation == 'branch' and applied` (`session_id=result['branched_session_id']`, `parent_session_id=ref.session_id`, `reason='branch'`), and fire `on_session_reset` when `operation == 'reset' and applied` (`session_id=result['target_session_id']`, `old_session_id=result['previous_target_session_id']`, `new_session_id=result['target_session_id']`, `logical_session_id=ref.session_id`, `reason='new_session'`) | Canonical v0.23 `session.mutate` commits branch/reset without firing plugin hooks. On canonical branch, `branch_in_transaction` (`persistence/sqlite/authority/_mutation_publish.py:124-127`) passes `system_prompt=None` and copies only `system_prompt_hash`, so the child rebuilds on Turn 1; firing `on_session_branch` paints the sidebar pill immediately and registers the child for future refreshes. |
| `gateway/slash_commands_session.py:1362, 1440-1452` (`_handle_branch_command`) | After `switch_session` (`:1440`) and `if not new_entry` check (`:1447-1448`), fire `on_session_branch` (off-loop, bounded, under owning profile scope) with `session_id=new_session_id`, `parent_session_id=parent_session_id`, `platform=source.platform.value`, `reason='branch'` | Gateway messaging `/branch` copies `parent.system_prompt` (`:1421`) and fires no hook. (`_handle_reset_command` at `:267-270, 351` ALREADY passes `old_session_id` and `new_session_id` to `on_session_reset`.) |
| `hermes_cli/cli_commands_mixin.py:788, 817` (`_handle_branch_command`) | Immediately after `_sync_agent_to_session` (`:817`), fire `on_session_branch` with `session_id=new_session_id`, `parent_session_id=parent_session_id`, `platform='cli'`, `reason='branch'` | Classic CLI `/branch` copies `parent_prompt` (read at `:788`, passed to `create_session` at `:794`) and fires no hook. |
| `hermes_cli/cli_session_mixin.py:500, 658` (`_notify_session_boundary` / `new_session`) | Pass `old_session_id=old_session_id, new_session_id=self.session_id` to `on_session_reset` | Classic CLI `/new` (`:500-503`) currently omits `old_session_id` and writes no `_reset_from` marker (`:632-638`). |
| `website/docs/developer-guide/plugins/index.md` & `website/docs/user-guide/features/hooks.md` | Document `on_session_branch` (and `on_session_reset` `old_session_id`/`new_session_id`) in "Where each hook fires" (required by `hermes_cli/plugins.py:111-112`) and the user hooks reference | Keeps plugin developer/user hook catalogs complete and passes `tests/ci/test_docs_drift.py`. |

**Boundary lint compliance (`scripts/boundary_lint.py` / `hermes_cli/data/plugin_api.json`):**
Every core import used by `plugins/session-roles/` is ALREADY published in `hermes_cli/data/plugin_api.json`:
- `hermes_constants` (`get_hermes_home`, `display_hermes_home`) (`:50`)
- `persistence`, `persistence.conversation.sessions`, `persistence_assembly` (`:101-107`)
- `hermes_cli.plugin_events:broadcast_plugin_event` (`:48`)
- `hermes_cli.plugin_session:in_delegated_child`, `fork_origin`, `turn_origin`, `session_source` (`:226, 233-235`)
- `hermes_cli.gateway_runtime:discover_gateway_endpoint`, `hermes_cli.gateway_client:connect_gateway`, `GatewayClientError`, `GatewayRPCError` (`:241-244`)
- `utils:atomic_json_write` (`:147`)
- **Zero new `plugin_api.json` entries and zero boundary-lint baseline additions needed.**

---

## 2. Data Schemas & Storage Mechanics

### Directory Layout (Profile-Scoped)

Resolved on every call via `get_hermes_home() / "plugin-data" / "session-roles"` (never cached at module import or `register()` time, preserving multi-profile isolation). Both `session-roles/` and `session-roles/roles/` are created with mode **`0700`** (`os.chmod(..., 0o700)` on creation). All user-facing path messages use `display_hermes_home()` (never a hardcoded `~/.hermes` string):

```
<HERMES_HOME>/plugin-data/session-roles/   # mode 0700
├── roles/                                 # mode 0700
│   ├── project-owner.md                   # UTF-8 markdown, mode 0600
│   └── orchestrator.md                    # UTF-8 markdown, mode 0600
├── assignments.json                       # Durable conversation_id -> role record, mode 0600
└── .assignments.json.lock                 # Sibling lock file for fcntl.flock / msvcrt
```

### Role Name Grammar & TOCTOU-Safe Path Handling

```python
ROLE_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,47}$")
RESERVED_ROLE_NAMES = frozenset({"off", "none", "clear", "show", "list", "help"})
```

- Lowercased and stripped before matching; any `/`, `\`, `..`, NUL, uppercase-only mismatch, leading `-`/`_`, or length > 48 is rejected with `ValueError`.
- **TOCTOU-safe reads (no racy `Path.resolve()`):**
  - Open directly with `fd = os.open(target, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))`.
  - Verify `stat.S_ISREG(os.fstat(fd).st_mode)` on the opened descriptor (rejecting directories, FIFOs, devices, or symlinks — `O_NOFOLLOW` raises `ELOOP` on any symlink).
  - Read UTF-8 bytes exclusively through that opened descriptor via `os.fdopen(fd, "rb")`.
- **Atomic writes (`0600`):**
  - Ensure `plugin-data/session-roles/` and `roles/` exist with mode `0o700` (and verify via `os.lstat` that neither directory is a symlink).
  - Write `body + "\n"` to a unique temp file inside `roles_dir` (`mode 0o600`), `flush()`, `os.fsync(fd)`, then `os.replace(tmp_path, target)`.

### Exact 4,000-Character Ceiling Math (`hermes_cli/plugins_dispatch.py:100, 114-118, 714-723`)

Core checks:
1. `text = value.strip()` (`plugins_dispatch.py:714`)
2. If `not text`: returns `None` -> zero bytes injected, no heading (`:715-716`)
3. If `PLUGIN_SECTIONS_START in text or PLUGIN_SECTIONS_END in text`: skipped with `logger.warning` (`:717-719`)
4. If `len(text) > section.max_chars` (where `MAX_SYSTEM_PROMPT_SECTION_CHARS = 4_000`, `:100`): skipped with `logger.warning` (`:720-722`)
5. Core's own `## Plugin Context: session-roles.role\n<!-- hermes-plugin-section-chars:N -->\n\n` framing (`:114-118`) is applied *after* the 4,000-char check and counts toward `MAX_SYSTEM_PROMPT_SECTIONS_TOTAL_CHARS = 8_000` (`:102, 679-687`).

Our section formatter:
```python
def render_role_section(name: str, body: str) -> str:
    body_clean = body.strip()
    if not body_clean:
        return ""
    return f"# Session Role: {name}\n\n{body_clean}"
```

Validation (`validate_role_body(name, content)`) — executed on **EVERY write AND EVERY read**:
1. Normalize `\r\n` -> `\n` and strip leading/trailing whitespace (`body = content.replace("\r\n", "\n").strip()`).
2. Reject empty body (`RoleValidationError("Role body cannot be empty.")`).
3. Reject if `<!-- hermes-plugin-sections:start -->` or `<!-- hermes-plugin-sections:end -->` appears in `body`.
4. Compute `header_len = len(f"# Session Role: {name}\n\n")` (`18 + len(name)` chars: `30` for `orchestrator`, `31` for `project-owner`) and `rendered_len = header_len + len(body)`.
5. If `rendered_len > 4_000`: raise `RoleTooLargeError` naming exact `rendered_len`, `len(body)`, `header_len`, `max_body = 4_000 - header_len`, and `over_by = rendered_len - 4_000`.

### Starter Role Character Counts (Verified with Python `len()`)

| Starter Role | File | Stripped Body Chars | Header (`# Session Role: <name>\n\n`) | Rendered Section Chars | Max Body Chars | Remaining Headroom (under 4,000) |
|---|---|---:|---:|---:|---:|---:|
| `project-owner` | `docs/session-roles/starter-roles/project-owner.md` | **2,614** | 31 | **2,645** | 3,969 | 1,355 |
| `orchestrator` | `docs/session-roles/starter-roles/orchestrator.md` | **2,614** | 30 | **2,644** | 3,970 | 1,356 |

### `assignments.json` Schema (`schema_version: 1`)

```json
{
  "schema_version": 1,
  "assignments": {
    "local-7f3a91c2": {
      "role": "project-owner",
      "source": "explicit",
      "updated_at": 1764300000
    },
    "local-9b14e001": {
      "role": "orchestrator",
      "source": "explicit",
      "updated_at": 1764300120
    },
    "local-2c88fa10": {
      "role": null,
      "source": "cleared",
      "updated_at": 1764300240
    }
  }
}
```

- Keys are **durable conversation lineage root IDs** (matching `agent/prompt_cache_scope.py:conversation_id` and `apps/desktop/src/store/session.ts:sessionPinId`).
- `"role": null, "source": "cleared"` is written ONLY when `/role off` clears a session whose DB row carries `_branched_from` or `_reset_from` (preventing lazy fallback from resurrecting the parent's role); for root sessions `/role off` deletes the key outright.
- Read-modify-write is serialized across threads and processes via a sibling lock file (`.assignments.json.lock`, `threading.RLock` + `fcntl.flock`, matching `hermes_cli/plugins_state.py:105-131`) and persisted via `utils.atomic_json_write(path, data, mode=0o600)`.

---

## 3. Exact Algorithms

### 3.1 Durable Lineage Root, Tip & Off-Loop DB Access (`lineage.py`)

```python
def _run_off_loop(fn: Callable[..., T], *args: Any, **kwargs: Any) -> T:
    """Run synchronous SQLite/persistence reads off a running asyncio event loop
    (parity with agent/prompt_cache_scope.py:55-61 for #139029, without crossing
    into private core internals)."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return fn(*args, **kwargs)
    ctx = contextvars.copy_context()
    with ThreadPoolExecutor(max_workers=1, thread_name_prefix="session-roles-db") as pool:
        return pool.submit(ctx.run, fn, *args, **kwargs).result()

def resolve_lineage_root(session_id: str, persistence) -> str:
    """Parity with agent/prompt_cache_scope.py:26-72 and sessionPinId."""
    if not session_id or persistence is None:
        return session_id
    def _walk() -> str:
        lineage = persistence.lineage.lineage(session_id)
        root = lineage[0] if lineage else session_id
        if root == session_id:
            root = persistence.lineage.tool_rotation_root(session_id) or session_id
        return str(root)
    return _run_off_loop(_walk)

def resolve_lineage_tip(lineage_root: str, persistence) -> str:
    """Parity with hermes_cli/sessions_cmd.py:1393."""
    if not lineage_root or persistence is None:
        return lineage_root
    return _run_off_loop(lambda: str(persistence.lineage.tip(lineage_root) or lineage_root))
```

- Why both root and tip?
  - Assignments live under **root** (`lineage[0]`) because compaction rotation mints a new physical tip while keeping the root identical (`agent/prompt_cache_scope.py:43-72`, `apps/desktop/src/lib/session-row-slots.ts:26-31`).
  - `request_prompt_refresh` MUST target **tip** (`persistence.lineage.tip(root)`) because `agent/prompt_refresh.py:35-39` checks `prompt_refresh_epoch(agent.session_id)` against the active tip segment.
  - **Refresh scope disclosure (`agent/prompt_refresh.py:88-129`):** `rebuild_for_refresh` (`:99-104`) performs a **full** system-prompt rebuild (reloading memory, skills, `SOUL.md`, and context files alongside plugin sections), and `refresh_warm_prompt` (`:125`) runs only on warm sessions with non-empty `conversation_history` (empty sessions have no frozen prompt yet and build fresh on Turn 1 anyway).

### 3.2 Effective Role Resolution, Worker/Fork Exclusion & Read-Time Validation (`resolver.py`)

```python
@dataclass(frozen=True)
class EffectiveRole:
    name: str
    source: Literal["explicit", "project-owner"]

def _is_truthy_flag(value: Any) -> bool:
    return str(value or "").strip().lower() not in ("", "0", "false")

def _is_excluded_worker(session_info: Mapping[str, Any], persistence) -> bool:
    # 1. Fast path (ZERO DB reads): Core Patch 1 stringified flags + platform
    #    Works identically in-process and under plugins.isolation: host.
    if (
        _is_truthy_flag(session_info.get("is_delegate"))
        or _is_truthy_flag(session_info.get("is_side_agent"))
        or bool(str(session_info.get("fork_origin") or "").strip())
        or str(session_info.get("platform") or "").lower() == "subagent"
    ):
        return True
    # 2. In-process ContextVar defense-in-depth (works even on unpatched core)
    if in_delegated_child() or bool(fork_origin()):
        return True
    # 3. Off-loop SQLite fallback ONLY for non-flagged sessions when persistence is available
    sid = str(session_info.get("session_id") or "")
    if sid and persistence is not None:
        rec = _run_off_loop(persistence.sessions.get, sid)
        if rec is not None and (
            rec.source == "subagent"
            or rec.lineage_kind == SessionLineageKind.DELEGATE
            or bool((rec.model_config or {}).get("_delegate_from"))
        ):
            return True
    return False

def resolve_effective_role(
    session_info: Mapping[str, Any],
    *,
    store: RoleAssignmentStore,
    persistence: Any = None,
    project_owner_resolver: Callable[[str], Optional[str]] | None = None,
) -> Optional[EffectiveRole]:
    if _is_excluded_worker(session_info, persistence):
        return None
    cid = str(session_info.get("conversation_id") or "")
    if not cid:
        sid = str(session_info.get("session_id") or "")
        cid = resolve_lineage_root(sid, persistence) if sid else ""
    if not cid:
        return None

    # Step 1: Explicit chat assignment.
    # LOAD-BEARING: on_session_branch and on_session_reset run off-loop (and branch is
    # timeout-bounded), so Turn 1 on a canonical branch or reset may build its system prompt
    # before the hook writes assignments.json. maybe_materialize_carryover reads _branched_from
    # / _reset_from off-loop and materializes the explicit role synchronously for Turn 1 parity.
    entry = store.get_assignment(cid)
    if entry is None and persistence is not None:
        entry = maybe_materialize_carryover(cid, store, persistence)
    if entry is not None:
        if entry.get("role") is None:  # explicit /role off tombstone
            return None
        return EffectiveRole(name=entry["role"], source="explicit")

    # Step 2: Slice 2 Project UI owner resolver seam (no-op in Slice 1)
    if project_owner_resolver is not None:
        owner_role = project_owner_resolver(cid)
        if owner_role:
            return EffectiveRole(name=owner_role, source="project-owner")
    return None
```

**Prompt section callback (`session-roles.role`):**
- Registered via `ctx.register_system_prompt_section("session-roles.role", _render_section, position="after_memory", max_chars=4_000)`.
- Evaluates `eff = resolve_effective_role(session_info, ...)`.
  - Fast path: delegates, side agents, and detached forks (`background_review`, `/btw`) return `""` immediately with **zero DB reads**.
  - Unassigned sessions return `""` -> core injects zero bytes and no `## Plugin Context:` heading (`hermes_cli/plugins_dispatch.py:714-716`).
- Reads `roles/<eff.name>.md` via TOCTOU-safe `os.open(..., O_RDONLY | O_NOFOLLOW)` + `fstat` regular-file check.
- If the file is missing (deleted externally): logs at `ERROR` (`"Assigned role %r is missing at %s; skipping injection"`) and returns `""` (fail-open; surfaced as `invalid_reason` on `/role show`, `/role list`, `hermes role list`, and `plugin.session-roles.state`).
- **Always re-runs `validate_role_body(eff.name, raw_content)` on the loaded markdown:**
  - If an external manual edit broke the 4,000-char ceiling, emptied the file, or injected `<!-- hermes-plugin-sections:start/end -->`: logs loudly at `ERROR` with the exact violation and `display_hermes_home()` path, returns `""` cleanly (preventing core's silent `logger.warning` skip at `hermes_cli/plugins_dispatch.py:717-722`), and surfaces the exact `invalid_reason` visibly across `/role show`, `/role list`, `hermes role list`, and `plugin.session-roles.state` so no UI/CLI surface ever pretends the role is active.
- Otherwise returns `render_role_section(eff.name, body)`.

### 3.3 Central Live Update (Atomic Write + Holder Tip Refresh)

`write_role_and_refresh(name, content)`:
1. Validate `name` (`ROLE_NAME_RE`, not in `RESERVED_ROLE_NAMES`) and `content` (`validate_role_body`: non-empty, no reserved markers, `len(render_role_section(name, content)) <= 4_000`). Raise loudly on any violation before touching disk.
2. Write `roles/<name>.md` atomically inside `0700` `roles/` (`tmp -> fsync -> os.replace`, `0600`).
3. Collect every durable `conversation_id` holding `name`:
   - All keys in `assignments.json` where `entry.get("role") == name`.
   - Plus (in Slice 2) any `owner_session_id` returned by the optional project-owner holder lister when not overridden by an explicit assignment.
4. Open the active profile's `persistence` handle (`open_persistence(profile_scope(home=get_hermes_home()))`):
   - For each `cid`: resolve `tip = resolve_lineage_tip(cid, persistence)`.
   - Call `_run_off_loop(persistence.sessions.request_prompt_refresh, tip)` (same API as `hermes_cli/sessions_cmd.py:1398`).
   - Collect `refreshed_tips` (skipping missing/deleted session rows without failing the update).
5. Emit `broadcast_plugin_event("session-roles", "roles.changed", {"role": name})` so connected `apps/desktop` views refresh metadata (and clear any prior `invalid_reason` warning badge).
6. Return structured summary: `{ok: True, role, body_chars, header_chars, rendered_chars, max_body_chars, max_chars: 4000, refreshed_sessions: len(refreshed_tips)}`.

### 3.4 `/new`, `/branch`, and Delete Lifecycle Hooks

- **`on_session_branch(session_id, parent_session_id, ...)`**:
  1. Resolve `parent_root = resolve_lineage_root(parent_session_id, persistence)` and `child_root = resolve_lineage_root(session_id, persistence)`.
  2. Look up `parent_entry = store.get_assignment(parent_root)`.
  3. **Crucial Slice 2 guard:** ONLY carry over if `parent_entry is not None and parent_entry.get("source") == "explicit" and parent_entry.get("role")`. Slice 2 project-derived ownership is NOT in `assignments.json` with `source == "explicit"`, so it NEVER copies across `/branch`.
  4. Write `assignments[child_root] = {"role": parent_entry["role"], "source": "explicit", "updated_at": now}`.
  5. Broadcast `plugin.session-roles.assignments.changed` so the sidebar pill appears immediately on the branched row.
  - **Prompt parity across all 3 branch paths:**
    - Canonical v0.23 `branch_in_transaction` (`persistence/sqlite/authority/_mutation_publish.py:124-127`) passes `system_prompt=None` and copies only `system_prompt_hash`, so the branched child rebuilds its prompt on Turn 1. Because `on_session_branch` runs off-loop and is timeout-bounded, `maybe_materialize_carryover` inside `resolve_effective_role` is **load-bearing** to ensure Turn 1 injects the role even if Turn 1 runs before the hook finishes.
    - Gateway messaging `/branch` (`gateway/slash_commands_session.py:1421`) and classic CLI `/branch` (`hermes_cli/cli_commands_mixin.py:788-794`) copy `parent.system_prompt` verbatim, so Turn 1 stays cache-warm with the role already present, and registering `child_root` ensures future central role edits refresh the branch too.
- **`on_session_reset(session_id=None, old_session_id=None, new_session_id=None, logical_session_id=None, ...)`**:
  1. Determine `old_sid = old_session_id`, `new_sid = new_session_id or session_id`. If either is empty/None or equal (including viewer-close detach `on_session_reset(session_id=None, old_session_id=target, new_session_id=None)` from `gateway/session_viewer_close.py:376-377`), return immediately (clean no-op).
  2. Resolve `old_root = resolve_lineage_root(old_sid, persistence)` and `new_root = resolve_lineage_root(new_sid, persistence)`.
  3. Look up `parent_entry = store.get_assignment(old_root)`; if absent and `logical_session_id` is provided, fall back to reading `store.get_assignment(logical_session_id)` (read fallback only).
  4. If `parent_entry` holds an explicit role, write **ONLY** `assignments[new_root] = {"role": parent_entry["role"], "source": "explicit", "updated_at": now}` — do **NOT** write a stale extra mapping on `logical_session_id`. Why: `persistence/sqlite/conversation/_store/local.py:147-166` (`exclude_superseded_segments`) drops earlier reset segments from listings so the live sidebar row is the new segment (`target_session_id`), whose `_lineage_root_id` is `new_root` (`sessionPinId = _lineage_root_id ?? id` at `apps/desktop/src/store/session.ts:463-464`).
  5. Broadcast `plugin.session-roles.assignments.changed`.
  - No `request_prompt_refresh` needed on `/new` because the fresh reset row has `system_prompt=None` and builds fresh on Turn 1 (`maybe_materialize_carryover` covers any race before the hook lands).
- **`on_session_open(session_id, ...)`** (defense-in-depth):
  - Calls `maybe_materialize_carryover(lineage_root, store, persistence)` once if `lineage_root` is absent from `assignments.json` and the DB row carries `_branched_from` or `_reset_from` whose parent holds an explicit role.
- **`on_session_delete(session_id=None, deleted_ids=None, reason=None, profile=None, sessions_dir=None, **_kwargs)`** (`session_retention.py:27-57`):
  - If `reason == "archive"`: return without pruning (preserving the role across soft-archive/unarchive).
  - Compute `ids = list(deleted_ids) if deleted_ids else ([session_id] if session_id else [])`.
  - Prune every matching lineage root in `ids` from `assignments.json` and broadcast `assignments.changed` if any key was removed.

### 3.5 Specialist Create-and-Tag (`specialist.py`)

`create_tagged_session(name, title, cwd=None, model=None, provider=None)`:
1. Validate `name` exists on disk (`roles/<name>.md`) and passes `validate_role_body` via TOCTOU-safe read (fail fast before creating any session).
2. Discover the active profile's running gateway owner: `endpoint = discover_gateway_endpoint(get_hermes_home(), timeout=2.0)` (read-only; fails cleanly with actionable error if owner is not running).
3. Connect via `connect_gateway(endpoint)` (running `asyncio.run` on a `contextvars.copy_context().run` worker thread, identical to `plugins/intercom/client.py:25-27`).
4. Build the canonical `session.create` payload matching `CanonicalCreateParams` (`tui_gateway/contracts/canonical_sessions.py:22-58`) and `CREATE_FIELDS` (`gateway/session_policy.py:15-20, 439-459`):
   - `title=title`, `request_id=f"session-role-{uuid4().hex}"`
   - **Omit `source`** so canonical `session.create` defaults to `"cli"` (`gateway/session_policy.py:439` — a human-visible surface in `SURFACES` outside `INTERNAL_LISTING_SOURCES = ("kanban", "tool", "oneshot")` at `persistence/conversation/sessions.py:131`). NEVER pass `source="tool"`, which hides the session from `session.list`, the sidebar, and every picker.
   - Include `cwd=str(Path(cwd).expanduser().resolve())` and `cwd_explicit=True` ONLY when `cwd` is provided; include `model` / `provider` ONLY when non-empty strings (per `build_policy` validation at `gateway/session_policy.py:454-459`).
5. Extract durable `session_id = result["stored_session_id"] or result["session_id"]`.
6. Write `assignments[session_id] = {"role": name, "source": "explicit", "updated_at": now}` atomically and broadcast `plugin.session-roles.assignments.changed`.
7. Return `{"ok": True, "session_id": session_id, "title": title, "role": name}`. Because `session.create` builds the agent lazily on the first prompt (`tui_gateway/contracts/sessions.py:151`), the session is immediately visible in `session.list` and the `apps/desktop` sidebar with its pill, and when the caller sends the kickoff via intercom, Turn 1 builds with `<name>` already injected.

---

## 4. Surface Contracts

### 4.1 In-Chat Slash Command (`/role`)
Registered via `ctx.register_command("role", handle_role_command, description="View or set this session's behavioral role", args_hint="<name|off|show|list>")`.
Receives `(raw_args: str, *, session_id: str = "", session_key: str = "", platform: str = "", source: Any = None)` via `hermes_cli/plugin_command_dispatch.py:11-32` (`gateway/session_commands.py:227, 455-479` for Desktop/Webapp/TUI/CLI, `gateway/run_inbound_hooks.py:276-313` for messaging).

| Command | Behavior |
|---|---|
| `/role` or `/role show` | Displays current effective role (`name`, `source`, exact `body + header = rendered / 4,000 chars`, and full role text) or `No role assigned to this session.` If the assigned file is missing or failed read-time validation, displays `Status: INVALID (not injected) — <invalid_reason>` instead of pretending the role is active. |
| `/role list` | Lists all roles in `roles/` sorted alphabetically with char count, ceiling headroom, active holder count, `← active` marker, and `[INVALID: <reason>]` on any broken file. Empty state prints path using `display_hermes_home()`. |
| `/role <name>` | Validates role exists and passes `validate_role_body`. If `not session_id`, returns actionable uninitialized-chat message. Resolves `lineage_root`, writes explicit assignment, calls `request_prompt_refresh(tip)` (when session has stored history), emits `assignments.changed`, returns confirmation. |
| `/role off` | Clears explicit assignment on `lineage_root` (writing `null` tombstone only if row has `_branched_from`/`_reset_from`), calls `request_prompt_refresh(tip)`, emits `assignments.changed`, returns confirmation. |

### 4.2 CLI (`hermes role ...`)
Registered via `ctx.register_cli_command("role", "Manage named session roles and chat assignments", setup_cli, run_cli)`:
- `hermes role list [--json]` (includes `valid` and `invalid_reason` per role)
- `hermes role show <name> [--json]` (includes `body_chars`, `header_chars`, `rendered_chars`, `max_body_chars`, `valid`, `invalid_reason`)
- `hermes role write <name> (--file <path> | --stdin) [--json]`
- `hermes role set <session> <name> [--json]` (`<session>` resolves by ID prefix or title via `persistence.sessions.resolve_id` / `resolve_by_title`, then maps to `lineage_root`)
- `hermes role clear <session> [--json]`
- `hermes role create-session --role <name> --title <title> [--cwd <dir>] [--model <m>] [--json]`

### 4.3 Agent Tool (`session_role`)
Registered via `ctx.register_tool("session_role", toolset="session-roles", ...)`:
- **Tool schema footprint & `test_prompt_surface.py`:** `session-roles` is an opt-in bundled plugin (not enabled in stock installs), so stock installs and `tests/ci/test_prompt_surface.py` (`tests/fixtures/prompt_surface/`) are completely unaffected. When enabled, it contributes one compact `session_role` tool schema under toolset `"session-roles"`. Per `AGENTS.md` and `tools/registry.py:260-273, 389-407`, `check_fn` answers profile-level reachability/opt-in (30s TTL cache), never per-session surface; per-caller authorization is enforced inside the handler below.
- Single compact tool with `action: Literal["list", "get", "write", "set", "clear", "create_session"]`.
- Handler signature declares `def handle_session_role(args: dict, *, session_id: str | None = None, task_id: str | None = None) -> str` (per `tools/registry.py:1091`).
- Parameters: `action` (required), `name` (role name for `get`/`write`/`set`/`create_session`), `content` (markdown body for `write`), `session_id` (optional target for `set`/`clear`, defaults to calling session), `title` / `cwd` / `model` (for `create_session`).
- **Host-safe operator interactive session gate (`_require_operator_interactive_session`):**
  - Enforced on ALL mutating actions (`write`, `create_session`, `set`, `clear`). Works identically in-process AND under `plugins.isolation: host` by combining BOTH:
    1. **Gateway-proxied `ctx` probes** (`hermes_cli/plugins_context.py:220-223, 421-460`, forwarded to the calling turn's gateway ContextVars via `PluginHost._serve_ctx` / `_context_for_origin` at `hermes_cli/plugin_host.py:404-443` and `hermes_cli/plugin_host_child.py:91-123, 214-217`, with in-process `hermes_cli.plugin_session` fallback in unit tests):
       - Refuse if `ctx.in_delegated_child()` is `True`
       - Refuse if `bool(ctx.fork_origin())` is `True` (`"background_review"`, `"side_question"`, `"plugin_fork:*"`)
       - Refuse if `ctx.current_cron_execution() is not None`
       - Refuse if `ctx.turn_origin() is not None` (`"process_notification"`, `"delegation_result"`, etc.)
       - Refuse if `ctx.session_source() in {"kanban", "tool", "oneshot", "a2a"}`
    2. **Structural SQLite `SessionRecord` check on the calling `session_id`** (survives any isolation boundary even if ContextVars are absent):
       - Open active profile persistence off-loop and fetch `rec = persistence.sessions.get(caller_session_id)`.
       - Refuse if `rec.source in {"subagent", "kanban", "tool", "oneshot", "cron", "a2a", "webhook"}`, `rec.lineage_kind == SessionLineageKind.DELEGATE`, or `bool((rec.model_config or {}).get("_delegate_from"))` (`tools/delegate_tool.py:382`).
       - Refuse if `rec.chat_type` is set to anything other than `None`, `""`, `"dm"`, or `"private"` (matching `gateway/platforms/base.py:3684` so real 1:1 DMs on adapters emitting `"private"` are not falsely refused, while blocking shared group chats, channels, supergroups, and guild threads — allowing ONLY local `cli`/`tui`/`desktop`/`gui`/`acp` sessions or authorized 1:1 DMs).
  - **Self vs. cross-session `set`/`clear`:** `set` and `clear` default target `session_id` to the calling session. Both self and cross-session mutations require passing `_require_operator_interactive_session` (so delegates, forks, group chats, and automation turns can neither self-assign nor retarget other sessions; operator local/1:1 DM sessions retain one-action UX per SRL-Q6).

### 4.4 Gateway Plugin RPC & Live Events
- **RPC (`ctx.register_rpc("state", rpc_state)` -> `plugin.session-roles.state`):**
  - Served by `gateway/session_controls.py:398-399` -> `gateway/session_plugin_rpc.py:37-55` inside `async_owner_scope(self.authority)` (profile-scoped automatically, gated by `session:control`).
  - Returns (including `valid` / `invalid_reason` for external hand-edit surfacing):
    ```json
    {
      "assignments": {
        "local-7f3a91c2": { "role": "project-owner", "source": "explicit", "invalid_reason": null },
        "local-9b14e001": { "role": "orchestrator", "source": "explicit", "invalid_reason": null }
      },
      "roles": [
        { "name": "orchestrator", "chars": 2614, "header_chars": 30, "rendered_chars": 2644, "max_body_chars": 3970, "valid": true, "invalid_reason": null },
        { "name": "project-owner", "chars": 2614, "header_chars": 31, "rendered_chars": 2645, "max_body_chars": 3969, "valid": true, "invalid_reason": null }
      ]
    }
    ```
- **Live event (`broadcast_plugin_event("session-roles", "assignments.changed", {"conversation_id": cid, "role": role})`):**
  - Pushes `plugin.session-roles.assignments.changed` (and `plugin.session-roles.roles.changed` on role edits) over the gateway global event stream (`hermes_cli/plugin_events.py:71-93`).

### 4.5 `apps/desktop` Bundle (`plugins/session-roles/desktop/plugin.js`)
- Auto-discovered and materialized into `<root>/desktop-plugins/session-roles/` with `defaultEnabled: true` whenever `session-roles` is in `plugins.enabled` (`hermes_cli/desktop_plugin_halves.py:294-386`).
- Allowed imports: `@hermes/plugin-sdk` (`SESSION_ROW_AREAS`, `Tip`, `host`, `queryClient`, `useQuery`, `useValue`), `react` (`useEffect`, `useState`), and `react/jsx-runtime` (`jsx`) — matching `plugins/model-routing/desktop/plugin.js:5-9`.
- **Exact contribution contract (`apps/desktop/src/app/chat/sidebar/session-row-slots.tsx:44-52`, `apps/desktop/src/app/chat/sidebar/session-row.tsx:578, 602`):**
  ```js
  ctx.register({
    id: 'session-roles.badge',
    area: SESSION_ROW_AREAS.trailing,
    data: {
      render: ({ sessionId }) => jsx(RoleBadge, { sessionId }),
    },
  })
  ```
- **Responsive narrow-width hook (`<= 420px`):** Uses a `useNarrowViewport()` React hook backed by `window.matchMedia('(max-width: 420px)')` (listening to `'change'` events and updating boolean state) — NOT inline CSS media queries:
  - When `narrow` is `true` (`<= 420px`): displays `owner` / `orch` (or custom slug clamped to `maxWidth: 72px`).
  - When `narrow` is `false` (`> 420px`): displays full role slug (`project-owner`, `orchestrator`, up to `maxWidth: 112px`).
- Subscribes to `ctx.onEvent('plugin.session-roles.assignments.changed', ...)` and `ctx.onEvent('plugin.session-roles.roles.changed', ...)` to invalidate `['session-roles', 'state']` immediately.
- Fetches `host.request('plugin.session-roles.state', {})` via `useQuery` keyed on `['session-roles', 'state', profile]` (`staleTime: 15_000`, `refetchInterval: 60_000` fallback for out-of-process CLI edits).
- Returns `null` for untagged rows, loading state, or errors (fail-open, zero DOM clutter).
- Renders a single non-wrapping (`flexShrink: 0`), jewel-tone pill with `aria-label="Role: <name>"` and `<Tip label="Role: <name>">`; if `assignment.invalid_reason` is non-null, renders a warning pill (`! <short>`) with `<Tip label="Role <name> invalid: <invalid_reason>">` so the sidebar never pretends a broken role is active. On touch devices without hover, `/role show` (and the `/role <name>` confirmation) reveals the full role name and text.

---

## 5. Trust Boundaries (Security Gate)

| Boundary | Policy & Enforcement |
|---|---|
| **Authentication & Authorization (Slash & RPC)** | Local session `/role` commands require `session:control` via `authority.authorize(actor, ref, capability)` (`gateway/session_commands.py:455-458`) plus `authorize_local_source` (`:467`). Inbound messaging `/role` commands are gated by `self._is_user_authorized_for_source(source)` inside `_hm_admit_event` (`gateway/run_inbound.py:228`) before plugin dispatch (`gateway/run_inbound_hooks.py:276-290`). `plugin.session-roles.state` RPC inherits gateway WebSocket auth and `session:control` (`gateway/session_plugin_rpc.py:46-47`). CLI `hermes role` runs as the local OS user owning `HERMES_HOME`. |
| **Model-Callable Tool (`session_role`) Trust Boundary** | In an operator-owned interactive session (local `cli`/`tui`/`desktop`/`acp` or authorized 1:1 DM), `session_role(action="write")` shares the exact same trust boundary as built-in `write_file` / `patch` / `memory` / `skill_manage` (which already have write access under `<HERMES_HOME>/plugin-data/`). To prevent privilege escalation from less-trusted contexts, ALL mutating `session_role` actions (`write`, `create_session`, and both self and cross-session `set`/`clear`) are hard-refused for delegated subagents, detached forks (`background_review`, `/btw`), shared group/channel messaging chats (`chat_type not in (None, "", "dm", "private")`, matching `gateway/platforms/base.py:3684`), and cron/kanban/tool/oneshot/webhook/peer-inbound automation turns — enforced via BOTH gateway-proxied `ctx` probes (`hermes_cli/plugins_context.py:220-223, 421-460`) AND structural SQLite `SessionRecord` checks (`_delegate_from` at `tools/delegate_tool.py:382`, `lineage_kind`, `source`, `chat_type`) so the gate holds identically under `plugins.isolation: host`. |
| **Path Traversal & Symlink TOCTOU** | Role names match `^[a-z0-9][a-z0-9_-]{0,47}$` with reserved words (`off`, `none`, `clear`, `show`, `list`, `help`) rejected. Reads use `os.open(target, os.O_RDONLY \| os.O_NOFOLLOW)` + `stat.S_ISREG(os.fstat(fd).st_mode)` and read exclusively from the opened fd, eliminating symlink TOCTOU races. Writes verify `roles_dir` via `lstat` and atomically replace inside `roles_dir`. |
| **File Permissions & Atomicity** | `plugin-data/session-roles/` and `roles/` are created with mode `0700`. Both `roles/<name>.md` and `assignments.json` are written atomically via temp file + `fsync` + `os.replace` with mode `0600`, under a sibling `fcntl.flock` lock for `assignments.json`. |
| **Cross-Profile Isolation** | `get_hermes_home()` is resolved dynamically per call (never cached in module globals or `register()`). Plugin RPC runs inside `async_owner_scope(authority)`. Core DB writes are limited to calling `persistence.sessions.request_prompt_refresh(tip)` on the active profile's own `state.db`. User-facing paths format via `display_hermes_home()`. No cross-profile reads or writes exist. |
| **External Edit Integrity** | Manually hand-edited role files are re-validated via `validate_role_body` on every read. Invalid files log at `ERROR`, return `""` cleanly, and expose `invalid_reason` across `/role show`, `/role list`, `hermes role list`, and `plugin.session-roles.state` — never silently dropped. |
| **Secrets & Data Classification** | Role files are behavioral instructions (non-secret operational config), never credentials. No `.env` reads or writes. No secret redaction bypass. |
| **Network Egress & Telemetry** | **Zero outbound network calls.** Zero telemetry. `specialist.py` communicates strictly over the local profile's authenticated gateway socket (`discover_gateway_endpoint` + `connect_gateway`). `desktop/plugin.js` imports only `@hermes/plugin-sdk`, `react`, and `react/jsx-runtime` (enforced by `runtime-loader.ts:351-370`). |
| **Prompt-Injection Framing** | Roles live strictly in profile-owned `<HERMES_HOME>/plugin-data/session-roles/roles/` — **never** read from untrusted git repositories or working directories. Role bodies containing `<!-- hermes-plugin-sections:start -->` or `<!-- hermes-plugin-sections:end -->` are rejected on both write and read (`hermes_cli/plugins_dispatch.py:717-719`). Core frames the injected section with length-checked markers (`format_system_prompt_section`, `plugins_dispatch.py:114-118`). |

---

## 6. Verify

All verification runs through `scripts/run_tests.sh` (never bare `pytest`), `python scripts/check`, and `scripts/boundary_lint.py` against a temporary isolated `HERMES_HOME`.

### Journey Verification Matrix (Start-to-Mid & Mid-to-End Midpoints)

| Journey / Story | Start -> Midpoint (Proven State) | Midpoint -> End (Observable Outcome) | Test Module |
|---|---|---|---|
| **SRL-01** Assign & clear (`/role <name>`, `/role off`) | `/role project-owner` writes `assignments.json[lineage_root]` + calls `request_prompt_refresh(tip)` + emits `assignments.changed` | Next turn rebuilds system prompt once with `project-owner.md`; `/role off` clears assignment, bumps refresh epoch, and next turn omits `## Plugin Context: session-roles.role` | `plugins/session-roles/tests/test_slash_and_prompt.py` |
| **SRL-02** Inspect & list (`/role show`, `/role list`, CLI) | `RoleStore` loads markdown files via `O_NOFOLLOW` and counts holders from `assignments.json` | `/role show` prints active role + exact body/header char counts; `/role list` and `hermes role list --json` list all roles accurately and format empty-state path via `display_hermes_home()` | `plugins/session-roles/tests/test_cli_and_show.py` |
| **SRL-03** Phone/desktop sidebar visibility | `plugin.session-roles.state` RPC returns `{assignments, roles}` (with `valid`/`invalid_reason`) under owning profile scope; `assignments.changed` broadcasts | `desktop/plugin.js` registers `{ id, area: SESSION_ROW_AREAS.trailing, data: { render } }`, switches label via `matchMedia('(max-width: 420px)')`, renders compact pill for tagged `sessionPinId`, renders `null` for untagged rows, shows warning pill on `invalid_reason`, invalidates query on event | `plugins/session-roles/tests/test_desktop_plugin.py` + `apps/desktop` vitest unit check |
| **SRL-04** Atomic central live update | `session_role(action="write")` validates ceiling, replaces `<name>.md` atomically, walks each holder's `lineage.tip(root)` | Every holder's `prompt_refresh_epoch` advances in `state.db`; in-flight turn keeps frozen prompt; next turn on each holder (including post-compaction tips) rebuilds once with new text | `plugins/session-roles/tests/test_live_update.py` |
| **SRL-05** Loud 4,000-char, marker & external-edit validation | `validate_role_body` runs on write AND read; external edit breaks ceiling or injects reserved marker | 4,001-char rendered write (or marker injection) raises loud error with exact char math and leaves disk/epochs untouched; externally broken file logs `ERROR`, returns `""`, and surfaces exact `invalid_reason` in `/role show`, `hermes role list`, and `plugin.session-roles.state` | `plugins/session-roles/tests/test_validation_and_security.py` |
| **SRL-06** `/new` and `/branch` carry-over, race, delete & viewer-close | Core Patch 2 fires `on_session_branch` / `on_session_reset`; `on_session_delete` handles both single `session_id` and multi `deleted_ids` (skipping `reason="archive"`) | Branched chat appears in `plugin.session-roles.state`, builds Turn 1 with role even in a **hook-race test** (Turn 1 prompt build before `on_session_branch`/`on_session_reset` completes via load-bearing `maybe_materialize_carryover`), receives future refreshes; reset keys ONLY `new_root` (no stale `logical_session_id`); viewer-close `on_session_reset(session_id=None, old_session_id=target, new_session_id=None)` (`gateway/session_viewer_close.py:376-377`) is a clean no-op; `/role off` on branch records tombstone without affecting parent; Slice 2 project-derived roles do NOT copy on branch | `plugins/session-roles/tests/test_lifecycle_carryover.py` + `tests/plugins/test_session_branch_reset_hooks.py` |
| **SRL-07** Specialist create-and-tag (visible in pickers) | `create_tagged_session(name=...)` validates role first, calls canonical `session.create` omitting `source` (defaults to `"cli"`, never `"tool"`), tags returned durable `session_id` before any prompt | E2E test confirms the created specialist appears in **BOTH `session.list` AND `plugin.session-roles.state`**, and its Turn 1 prompt builds directly with the assigned role (zero cache break); missing role or offline gateway leaves zero orphan sessions | `plugins/session-roles/tests/test_specialist_create.py` |
| **SRL-08** Delegate & fork exclusion (incl. routed `background_review` & `plugins.isolation: host`) | Core Patch 1 stamps stringified `is_delegate`, `is_side_agent`, `fork_origin` (`_turn_origin` only), `parent_session_id` on `_plugin_session_info` (`dict[str, str]`); plugin fast-path avoids DB reads on flagged workers | Positive-path test in `tests/agent/test_plugin_session_info_delegate.py` proves a normal foreground agent (with default `_memory_write_origin == "assistant_tool"` per `agent/agent_init.py:496` and unset `_turn_origin`) produces `session_info["fork_origin"] == ""` and STILL receives its assigned role; failing-on-base test proves routed `background_review` fork (`side_agent=False`, `_turn_origin="background_review"`, `_inherited_conversation_id == parent_cid`) receives `""`; `delegate_task` spawn, `action='continue'`, and post-resume compaction all receive `""`; mutating `session_role` calls are refused for delegates (in-process AND under `plugins.isolation: host`), detached forks, group/channel chats (`chat_type="group"`), and automation/cron/kanban/tool-source turns (including cross-session `set`/`clear`), while authorized 1:1 DMs (`chat_type` in `"dm"`, `"private"`) are allowed | `plugins/session-roles/tests/test_worker_exclusion.py` + `tests/agent/test_plugin_session_info_delegate.py` |
| **Security / Multi-profile / Off-loop** | Path traversal (`../evil`), symlink TOCTOU (`O_NOFOLLOW`), dir `0700` / file `0600`, concurrent writes, running-event-loop prompt callback (`#139029`), two isolated temp `HERMES_HOME` profiles | Traversal/symlink rejected; dirs `0700` and files `0600`; concurrent writes preserve JSON integrity; prompt callback inside an active asyncio loop completes DB lookup off-loop cleanly; profile B never reads/writes profile A's roles or assignments | `plugins/session-roles/tests/test_validation_and_security.py` |

### Exact Verification Commands (During Build & Review)

```bash
scripts/run_tests.sh plugins/session-roles/tests/ \
  tests/agent/test_plugin_session_info_delegate.py \
  tests/plugins/test_session_branch_reset_hooks.py \
  tests/ci/test_prompt_surface.py \
  tests/ci/test_docs_drift.py
python scripts/check
python scripts/boundary_lint.py
```

---

## 7. Land

1. **Core PR / commit first (isolated & upstreamable):** Land Core Patch 1 (`agent/system_prompt.py`) and Core Patch 2 (`hermes_cli/plugins.py`, `hermes_cli/plugins_dispatch.py`, `hermes_cli/hooks.py`, `gateway/session_mutations.py`, `gateway/slash_commands_session.py`, `hermes_cli/cli_commands_mixin.py`, `hermes_cli/cli_session_mixin.py`, plus hook docs in `website/docs/developer-guide/plugins/index.md` and `website/docs/user-guide/features/hooks.md`) with their invariant tests (including the routed `background_review` fork test) proven red on `e32fbab1a0` and green after patch.
2. **Plugin commit second:** Land `plugins/session-roles/` (Python backend + `desktop/plugin.js` + unit/E2E/host-isolation tests) and starter-role seeding/docs. Verify `tests/ci/test_prompt_surface.py` passes (opt-in bundled plugin leaves stock system prompt and `tools[]` unchanged).
3. **Final verification:** Run full targeted `scripts/run_tests.sh`, `python scripts/check`, `python scripts/boundary_lint.py`, and public-repo hygiene scan before merge/rebase onto `main`.
