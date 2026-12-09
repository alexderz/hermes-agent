# LLD — Session Roles

Detailed implementation contract for `plugins/session-roles/`. The plugin does not modify core. Verified against `integrate/session-roles` (base `e32fbab1a0`).

- **Related docs:** [hld.md](hld.md) · [ux.md](ux.md) · [comparables.md](comparables.md) · [mockup.md](mockup.md) · [gate/README.md](gate/README.md)

---

## 1. Exact Module & File Map

### Bundled Plugin (`plugins/session-roles/`, opt-in via `plugins.enabled`)

| File | Responsibility |
|---|---|
| `plugins/session-roles/plugin.yaml` | Manifest (`name: session-roles`, `provides_tools: [session_role]`, `provides_hooks: [on_session_reset, on_session_open, on_session_end, on_session_delete]`). `on_session_branch` is not registered; it is not in core `VALID_HOOKS`. |
| `plugins/session-roles/__init__.py` | `register(ctx)`: wires system-prompt section (`session-roles.role`, callback closed over `ctx`), `/role` slash command, `hermes role` CLI tree, `session_role` tool, RPC method `state`, and the four lifecycle hooks |
| `plugins/session-roles/store.py` | Profile-scoped file I/O: role name validation (`^[a-z0-9][a-z0-9_-]{0,47}$`), 4,000-char rendered-section and marker validation (used on both write and read), `0700` dir creation (including a symlink check on `plugin-data/`), atomic markdown and JSON writes (`0600`) via `_atomic_text` (`tmp -> fsync -> os.replace`), TOCTOU-safe `O_NOFOLLOW` fd reads, sibling lock files at mode `0600` opened with `O_NOFOLLOW`, `StoreError` when a mutating update would overwrite corrupt JSON, atomic `put_assignment_if_absent`, clear tombstones |
| `plugins/session-roles/icons.py` | `validate_icon_spec`, `role-meta.json` sidecar, built-in crown / dispatch / hexagon specs, and `generate_icon` via `ctx.llm.complete_structured` (`purpose="session-roles.icon-gen"`) |
| `plugins/session-roles/events.py` | `broadcast_plugin_event` wrappers for `assignments.changed` and `roles.changed`. Broadcast failure never fails a write. |
| `plugins/session-roles/lineage.py` | Durable lineage helpers over public `persistence_assembly` (`open_persistence`, `profile_scope`) with an off-event-loop worker: `resolve_lineage_root`, `resolve_lineage_tip` |
| `plugins/session-roles/resolver.py` | `resolve_effective_role(session_info, *, ctx, project_owner_resolver=None)`: fast-path worker/fork exclusion, structural delegate exclusion, explicit assignment, load-bearing `maybe_materialize_carryover`, `sync_branch_carryover_and_refresh` (stale copied `system_prompt`), optional Slice 2 project-owner hook |
| `plugins/session-roles/lifecycle.py` | `on_session_reset` (new root only; viewer close is a no-op), `on_session_open` and bounded `on_session_end` (both call `sync_branch_carryover_and_refresh`), `on_session_delete` (prune, skip archive) |
| `plugins/session-roles/service.py` | `write_role_and_refresh`, `write_role_with_icon`, assign/clear, `seed_starter_roles`, `build_state` |
| `plugins/session-roles/commands.py` | `/role` including `/role icon`, and `hermes role list|show|set|clear|write|icon|seed|create-session`. User-facing paths use `display_hermes_home()`. |
| `plugins/session-roles/tool.py` | `session_role` tool (`list`, `get`, `write`, `set`, `clear`, `create_session`) with the operator-owned interactive session gate, plus optional `icon`, `icon_hint`, and `auto_icon` |
| `plugins/session-roles/specialist.py` | One-step specialist session creation via `discover_gateway_endpoint` + `connect_gateway` (`session.create` omits `source`, never `"tool"`) followed by immediate role assignment |
| `plugins/session-roles/starter_roles/` | Bundled copies of the approved `project-owner.md` and `orchestrator.md` starters. `hermes role seed` installs them. The profile `roles/` directory stays empty until seed or write. |
| `plugins/session-roles/desktop/plugin.js` | Plain ESM desktop plugin (`@hermes/plugin-sdk`, `react`, `react/jsx-runtime`). Auto-materialized by `hermes_cli/desktop_plugin_halves.py` when the plugin is enabled. Variant C badge in `SESSION_ROW_AREAS.trailing`. |
| `plugins/session-roles/tests/` | Behavior tests under a temp `HERMES_HOME`: discovery, slash, CLI, icons, lifecycle, specialist create, worker exclusion, desktop syntax and materialization |

### Zero core patches

No file outside `plugins/session-roles/` and `docs/session-roles/` is part of this change. In particular:

- `agent/system_prompt.py` is not edited. The prompt callback receives the existing `session_info` (`session_id`, `model`, `provider`, `platform`, `profile_name`, `cwd`, `conversation_id`, `client`, `client_version`). Worker exclusion uses `platform == "subagent"` plus `ctx.in_delegated_child()` and `ctx.fork_origin()`, which the host already proxies. It does not read `is_delegate`, `is_side_agent`, or `session_info["fork_origin"]`.
- `on_session_branch` is not added to `VALID_HOOKS` and is not registered. `/branch` carry-over is `sync_branch_carryover_and_refresh`: `on_session_open` runs it before Turn 1 on Webapp, Desktop, and TUI, and `on_session_end` runs it once for CLI, messaging, and API warm branches. `resolve_effective_role` still calls `maybe_materialize_carryover` when a turn renders the section. `/new` carry-over uses `on_session_reset` where core already fires it, and the same synchronous materializer when the new row has a reset parent marker.
- Website hook catalogs are unchanged because no new hook name is introduced.
- Classic CLI `/new` that supplies neither distinct reset ids nor a `_reset_from` marker cannot carry a role. That gap is accepted.

**Boundary lint (`scripts/boundary_lint.py` / `hermes_cli/data/plugin_api.json`):**
Production modules import only names already published in `hermes_cli/data/plugin_api.json`:

- `hermes_constants` (`get_hermes_home`, `display_hermes_home`, and the test-only home override helpers)
- `persistence.conversation.sessions` (`SessionLineageKind`) and `persistence_assembly` (`open_persistence`, `profile_scope`)
- `hermes_cli.plugin_events` (`broadcast_plugin_event`)
- `hermes_cli.plugin_session` (`in_delegated_child`, `fork_origin`, `turn_origin`, `session_source`)
- `hermes_cli.gateway_runtime` (`discover_gateway_endpoint`) and `hermes_cli.gateway_client` (`connect_gateway`)

JSON files are written with the plugin-local `_atomic_text` helper, not `utils.atomic_json_write`. The shared helper resolves a symlink before replace, which would write through a planted link. `os.replace` on the original path replaces the symlink itself. No new `plugin_api.json` entries are required. Icon generation calls `ctx.llm.complete_structured` and passes a plain text-part dict, so production code does not import `agent.plugin_llm`.

---

## 2. Data Schemas & Storage Mechanics

### Directory Layout (Profile-Scoped)

Resolved on every call via `get_hermes_home() / "plugin-data" / "session-roles"` (never cached at module import or `register()` time, preserving multi-profile isolation). `ensure_layout` checks `plugin-data/` for a symlink before creating or descending into `session-roles/`. `plugin-data/`, `session-roles/`, and `session-roles/roles/` are created with mode **`0700`** (`os.chmod(..., 0o700)` after `mkdir`, because `mkdir` mode is masked by umask). All user-facing path messages use `display_hermes_home()` (never a hardcoded `~/.hermes` string):

```
<HERMES_HOME>/plugin-data/                 # mode 0700; symlink rejected before descent
└── session-roles/                         # mode 0700
    ├── roles/                             # mode 0700; empty until seed or write
    │   ├── project-owner.md               # UTF-8 markdown, mode 0600 (after seed)
    │   └── orchestrator.md                # UTF-8 markdown, mode 0600 (after seed)
    ├── assignments.json                   # Durable conversation_id -> role record, mode 0600
    ├── .assignments.json.lock             # Sibling lock, mode 0600, opened with O_NOFOLLOW
    ├── role-meta.json                     # Custom icon specs, mode 0600
    └── .role-meta.json.lock               # Sibling lock, mode 0600, opened with O_NOFOLLOW
```

### Role Name Grammar & TOCTOU-Safe Path Handling

```python
ROLE_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,47}$")
RESERVED_ROLE_NAMES = frozenset({"off", "none", "clear", "show", "list", "help", "icon"})
```

- Lowercased and stripped before matching; any `/`, `\`, `..`, NUL, uppercase-only mismatch, leading `-`/`_`, or length > 48 is rejected with `ValueError`.
- **TOCTOU-safe reads (no racy `Path.resolve()`):**
  - Open directly with `fd = os.open(target, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))`.
  - Verify `stat.S_ISREG(os.fstat(fd).st_mode)` on the opened descriptor (rejecting directories, FIFOs, devices, or symlinks — `O_NOFOLLOW` raises `ELOOP` on any symlink).
  - Read UTF-8 bytes exclusively through that opened descriptor via `os.fdopen(fd, "rb")`.
- **Atomic writes (`0600`):**
  - Refuse a symlink at `plugin-data/`, `plugin-data/session-roles/`, or `roles/` before creating or descending. Create each missing directory at mode `0o700` and `chmod` it to `0o700`.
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
| `project-owner` | `plugins/session-roles/starter_roles/project-owner.md` (byte copy of `docs/session-roles/starter-roles/project-owner.md`) | **3,421** | 31 | **3,452** | 3,969 | 548 |
| `orchestrator` | `plugins/session-roles/starter_roles/orchestrator.md` (byte copy of `docs/session-roles/starter-roles/orchestrator.md`) | **2,591** | 30 | **2,621** | 3,970 | 1,379 |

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
- `"role": null, "source": "cleared"` is written ONLY when `/role off` clears a session whose DB row is a branch or reset (record `branched_from` / `reset_from`, `model_config["_branched_from"]` / `["_reset_from"]`, or `parent_session_id` when `lineage_kind` is `BRANCH` or `RESET`). That tombstone prevents lazy fallback from resurrecting the parent's role. For root sessions `/role off` deletes the key outright.
- Read-modify-write is serialized across threads and processes via a sibling lock file (`.assignments.json.lock` or `.role-meta.json.lock`). The lock is opened with `os.open(..., O_CREAT | O_RDWR | O_NOFOLLOW, 0o600)` and `os.fchmod(fd, 0o600)`, then held with `threading.RLock` + `fcntl.flock` (or `msvcrt` on Windows). A symlink lock is not followed. Mutating updates raise `RoleError`. Reads log the lock name and load the JSON file without that lock. The document is persisted by `_atomic_text`: write a temp file in the same directory at mode `0600`, `flush`, `fsync`, then `os.replace`. `os.replace` replaces a symlink at the destination. The shared `atomic_json_write` helper is not used, because it resolves the symlink first and would overwrite the link target.
- **Corrupt JSON is not overwritten.** Read-only paths (`read_json`, `get_assignment`, `assignment_map`, `build_state`, `render_section`) log `ERROR` and fail open (`{}` / `None`) so an ordinary chat turn does not crash. A mutating `update_json` on an existing regular file that is unreadable, invalid JSON, or not a JSON object raises `StoreError` (a `RoleError`) naming `assignments.json` or `role-meta.json` and stating that the file was not overwritten. Slash, CLI, and `session_role` surfaces that catch `RoleError` show that message. A symlink at the JSON path is still replaced in place.
- **Atomic carry-over.** `put_assignment_if_absent(root, entry)` checks and writes under the same lock. If `root` is already present, including a clear tombstone, it returns the stored entry and `written=False` without calling `os.replace`. `_copy_explicit` emits `assignments.changed` only when `written` is true, so a concurrent `/role off` on the child cannot be overwritten by a parent copy. `assign_role` and `clear_role` still use `put_assignment` and do overwrite.
- `role-meta.json` schema: `{"schema_version": 1, "icons": {"<role>": {"paths": [...], "circles": [...], "color": "sapphire"}}}`. Role markdown stays prompt text only.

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

`is_fast_excluded` returns before any persistence open when any of these is true:

1. `session_info.get("platform") == "subagent"`.
2. `ctx.in_delegated_child()` is true, or `hermes_cli.plugin_session.in_delegated_child()` when `ctx` is `None`.
3. `bool(ctx.fork_origin())` is true, or `hermes_cli.plugin_session.fork_origin()` when `ctx` is `None`.

When `ctx` is installed, the callback uses the `ctx` probes only. It does not also read the context variables, and it does not treat `session_info["fork_origin"]` as a signal. A foreground agent with `fork_origin() == ""` still receives its role. `_memory_write_origin` is ignored.

After the fast path, a loaded session row is excluded when `source == "subagent"`, `lineage_kind == SessionLineageKind.DELEGATE`, or `model_config` contains `_delegate_from`.

Resolution order after those exclusions:

1. Key is `conversation_id` when set, otherwise the lineage root of `session_id`.
2. Read `assignments[key]`. If missing, call `maybe_materialize_carryover(session_id)` synchronously. That copies a parent assignment only when `source == "explicit"` and `role` is truthy.
3. A tombstone (`role` null) returns `None` and blocks the Slice 2 resolver.
4. A truthy role returns `EffectiveRole`.
5. Otherwise call optional `project_owner_resolver(key)` and tag `source="project-owner"`.

**Prompt section callback (`session-roles.role`):**
- `register(ctx)` passes `ctx` into the callback. Core invokes `content(session_info)` only, so the callback closes over `ctx`.
- Registered via `ctx.register_system_prompt_section("session-roles.role", _render_section, position="after_memory", max_chars=4_000)`.
- Evaluates `eff = resolve_effective_role(session_info, ctx=ctx)`.
  - Fast path: `platform == "subagent"`, a delegated child, and a detached fork (`background_review`, `/btw`, any non-empty `fork_origin()`) return `""` immediately with **zero DB reads**.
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

### 3.4 `/new`, `/branch`, and Delete (no `on_session_branch`)

`_parent_marker(record)` recognizes `branched_from`, `reset_from`, `model_config["_branched_from"]`, `model_config["_reset_from"]`, and, when `lineage_kind` is `SessionLineageKind.BRANCH` or `SessionLineageKind.RESET`, `parent_session_id`. Compression children (`parent_session_id` with lineage `NONE`) and delegates (`DELEGATE` / `_delegate_from`) are not branch parents.

`maybe_materialize_carryover(session_id)` copies an explicit parent role onto a child that has no assignment yet:

1. Load the child row. If `_parent_marker` is empty, return.
2. Resolve the child's lineage root. `put_assignment_if_absent` leaves an existing key, including a clear tombstone.
3. Resolve the parent's lineage root and copy only when `source == "explicit"` and `role` is truthy. Slice 2 project-derived roles (`source != "explicit"`) are not copied.
4. Write `assignments[child_root]` and broadcast `assignments.changed` only when the copy is new.

`sync_branch_carryover_and_refresh(session_id)` calls that materializer, then inspects a non-empty copied `system_prompt` on a branch or reset child. The effective rendered section is `""` when there is no role, a clear tombstone, or an invalid file, and `read_role(role).rendered` otherwise. The comparison reads the **last** `<!-- hermes-plugin-sections:start -->` … `<!-- hermes-plugin-sections:end -->` span (the same markers as `hermes_cli/plugins_dispatch.py`; the plugin does not import that module or `agent.system_prompt`). The span is canonical only when every block is the length-framed form core persists and the reconstruction equals the captured bytes:

```text
<!-- hermes-plugin-sections:start -->
## Plugin Context: <section_id>
<!-- hermes-plugin-section-chars:N -->

<exact N characters, N <= 4,000>
<!-- hermes-plugin-sections:end -->
```

The text after the end marker may be the end of the prompt, an immediate `\n\nConversation started:` line, or the live volatile tail that places `Active Hermes profile:` before `Conversation started:`. An earlier marker pair quoted in memory or workspace context is ignored.

- A non-empty effective role is current only when the canonical container's `session-roles.role` sections are exactly `[rendered]`. Other plugins' sections in the same container stay in place and are ignored. A longer body, a shortened body, or a body that continues into a `## ` heading is stale, because the declared character count and the bytes must match.
- An empty effective role is stale when that container still contains a `session-roles.role` section. No container means the empty role is current. A start/end pair that fails the canonical round-trip is stale when the effective role is non-empty or `# Session Role:` appears inside that pair.
- A stale non-empty prompt calls `request_prompt_refresh(session_id)` on the child, so the next turn rebuilds the system prompt and keeps pinned tools. A matching prompt is left cached. An empty or missing `system_prompt` is left alone, because Turn 1 builds it fresh. The function returns `True` after a completed session lookup and `False` when that lookup fails. Opening persistence still raises, and the caller decides whether to retry.

On Webapp, Desktop, and TUI local open, `on_session_open` runs this before Turn 1. A matching parent prompt stays warm. A stale or cleared copy is refreshed so Turn 1 is exact.

CLI, messaging gateway, and API warm branches do not fire `on_session_open` before Turn 1, so Turn 1 replays the parent's copied prompt verbatim (zero core patches). `on_session_end` then runs the same sync, materializing `assignments[child_root]` and scheduling refresh when the copy is stale, so Turn 2+ gets the effective role. An in-memory set of `(plugin data directory, session_id)` pairs, cleared when it reaches 4,096 entries, records a session only after that sync returns success. Empty ids and fast-excluded delegated or fork turns return before they are recorded. A persistence-open error or a failed session lookup leaves the session unrecorded so the next turn retries. Repeat turns after a successful check do no database work.

Turn rendering still calls `maybe_materialize_carryover` inside `resolve_effective_role` when the system prompt is actually rebuilt. A warm replay that skips `render_section` does not, which is why the open and end hooks own the copied-prompt check.

Classic CLI `/new` that writes neither distinct `on_session_reset` ids nor a reset parent marker cannot carry a role. That case is accepted.

- **`on_session_reset(session_id=None, old_session_id=None, new_session_id=None, logical_session_id=None, ...)`**:
  1. Determine `old_sid = old_session_id`, `new_sid = new_session_id or session_id`. If either is empty/None or equal (including viewer-close detach `on_session_reset(session_id=None, old_session_id=target, new_session_id=None)` from `gateway/session_viewer_close.py:376-377`), return immediately (clean no-op).
  2. Resolve `old_root = resolve_lineage_root(old_sid, persistence)` and `new_root = resolve_lineage_root(new_sid, persistence)`.
  3. Look up `parent_entry = store.get_assignment(old_root)`; if absent and `logical_session_id` is provided, fall back to reading `store.get_assignment(logical_session_id)` (read fallback only).
  4. If `parent_entry` holds an explicit role, write **ONLY** `assignments[new_root] = {"role": parent_entry["role"], "source": "explicit", "updated_at": now}` — do **NOT** write a stale extra mapping on `logical_session_id`. Why: `persistence/sqlite/conversation/_store/local.py:147-166` (`exclude_superseded_segments`) drops earlier reset segments from listings so the live sidebar row is the new segment (`target_session_id`), whose `_lineage_root_id` is `new_root` (`sessionPinId = _lineage_root_id ?? id` at `apps/desktop/src/store/session.ts:463-464`).
  5. Broadcast `plugin.session-roles.assignments.changed`.
  - No `request_prompt_refresh` is required on `/new` when the fresh reset row has `system_prompt=None` and builds on Turn 1. `maybe_materialize_carryover` covers a Turn 1 that races the hook when the row has `_reset_from`.
- **`on_session_open(session_id, ...)`** (Webapp, Desktop, and TUI, before Turn 1):
  - Calls `sync_branch_carryover_and_refresh(session_id)`. Existing assignment keys, including clear tombstones, are left alone. A stale copied `system_prompt` requests a prompt refresh; a matching prompt does not.
- **`on_session_end(session_id, ...)`** (one successful check per session):
  - Skips an empty id and any fast-excluded delegated or fork turn before they are recorded.
  - Calls `sync_branch_carryover_and_refresh`. The `(plugin data directory, session_id)` pair is recorded only when that call returns `True`. A later end for a recorded pair returns immediately. The set is cleared at 4,096 entries. A persistence-open exception or a `False` lookup leaves the pair unrecorded so the next turn retries.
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
7. Return `{"ok": True, "session_id": session_id, "title": title, "role": name}`. Because `session.create` builds the agent lazily on the first prompt (`tui_gateway/contracts/sessions.py:151`), the session is immediately visible in `session.list` and the `apps/desktop` sidebar with its badge, and when the caller sends the kickoff via intercom, Turn 1 builds with `<name>` already injected.

---

## 4. Surface Contracts

### 4.1 In-Chat Slash Command (`/role`)
Registered via `ctx.register_command("role", handle_role_command, description="View or set this session's behavioral role", args_hint="<name|off|show|list>")`.
Receives `(raw_args: str, *, session_id: str = "", session_key: str = "", platform: str = "", source: Any = None)` via `hermes_cli/plugin_command_dispatch.py:11-32` (`gateway/session_commands.py:227, 455-479` for Desktop/Webapp/TUI/CLI, `gateway/run_inbound_hooks.py:276-313` for messaging).

| Command | Behavior |
|---|---|
| `/role` or `/role show` | Displays current effective role (`name`, `source`, exact `body + header = rendered / 4,000 chars`, and full role text) or `No role assigned to this session.` If the assigned file is missing or failed read-time validation, displays `Role: <name> (source: <source>) — INVALID (not injected): <invalid_reason>`. |
| `/role list` | Lists all roles in `roles/` sorted alphabetically with char count, ceiling headroom, active holder count, `← active` marker, and the invalid reason on any broken file. Empty state: `No roles defined yet in <display_hermes_home()>/plugin-data/session-roles/roles/.` |
| `/role <name>` | Validates role exists and passes `validate_role_body`. If `not session_id`, returns the uninitialized-chat message. Resolves `lineage_root`, writes explicit assignment, calls `request_prompt_refresh(tip)` only when the session already has turns, emits `assignments.changed`, returns confirmation (`Takes effect on the next turn.` or `active on Turn 1`). Extra tokens are an unknown role, not an assignment. |
| `/role off` | Clears explicit assignment on `lineage_root` (writing a `null` tombstone only if the row is a branch or reset), calls `request_prompt_refresh(tip)`, emits `assignments.changed`, returns confirmation. `none` and `clear` are reserved names, not aliases. |
| `/role icon <name>` | Generates a 16×16 icon from the role name and markdown via `ctx.llm.complete_structured` (`purpose="session-roles.icon-gen"`, `max_tokens=300`, `temperature=0.2`), validates it, and saves `role-meta.json`. |
| `/role icon <name> <hint>` | Same generation, using `<hint>` as the visual motif (for example `magnifying glass`). |
| `/role icon <name> path <d> [| <d> ...]` or `/role icon <name> {json}` | Validates and saves the supplied geometry. No model call. An invalid spec is a loud error and saves nothing. Optional trailing `color <palette-name>` on the path form. |
| `/role icon <name> reset` | Deletes the custom override and broadcasts `roles.changed`. Built-ins return to the crown or dispatch mark. Other roles return to the hexagon. |
| `/role help` | Prints usage, including `icon`. |

### 4.2 CLI (`hermes role ...`)
Registered via `ctx.register_cli_command("role", "Manage named session roles and chat assignments", setup_cli, run_cli)`:
- `hermes role list [--json]` (includes `valid` and `invalid_reason` per role)
- `hermes role show <name> [--json]` (includes `body_chars`, `header_chars`, `rendered_chars`, `max_body_chars`, `valid`, `invalid_reason`)
- `hermes role write <name> (--file <path> | --stdin) [--icon-json <json> | --icon-hint <text> | --no-auto-icon] [--json]`
- `hermes role icon <name> [--hint <text> | --path <d> ... | --color <c> | --reset] [--json]`
- `hermes role seed [--force] [--json]` (copies `starter_roles/project-owner.md` and `starter_roles/orchestrator.md`; does not overwrite unless `--force`)
- `hermes role set <session> <name> [--json]` (`<session>` resolves by ID prefix or title via `persistence.sessions.resolve_id` / `resolve_by_title`, then maps to `lineage_root`; missing session: `No session matches '<token>'.`)
- `hermes role clear <session> [--json]`
- `hermes role create-session --role <name> --title <title> [--cwd <dir>] [--model <m>] [--provider <p>] [--json]`

### 4.3 Agent Tool (`session_role`)
Registered via `ctx.register_tool("session_role", toolset="session-roles", ...)`:
- **Tool schema footprint & `test_prompt_surface.py`:** `session-roles` is an opt-in bundled plugin (not enabled in stock installs), so stock installs and `tests/ci/test_prompt_surface.py` (`tests/fixtures/prompt_surface/`) are completely unaffected. When enabled, it contributes one compact `session_role` tool schema under toolset `"session-roles"`. Per `AGENTS.md` and `tools/registry.py:260-273, 389-407`, `check_fn` answers profile-level reachability/opt-in (30s TTL cache), never per-session surface; per-caller authorization is enforced inside the handler below.
- Single compact tool with `action: Literal["list", "get", "write", "set", "clear", "create_session"]`.
- Handler signature declares `def handle_session_role(args: dict, *, session_id: str | None = None, task_id: str | None = None) -> str` (per `tools/registry.py:1091`).
- Parameters: `action` (required), `name` (role name for `get`/`write`/`set`/`create_session`), `content` (markdown body for `write`), `session_id` (optional target for `set`/`clear`, defaults to calling session), `title` / `cwd` / `model` / `provider` (for `create_session`), and on `write`: optional `icon` (validated dict, refused loudly before `<name>.md` is written), `icon_hint` (string), and `auto_icon` (bool, default true). Auto-generation runs for a non-builtin role that has no saved custom icon yet, and whenever `icon_hint` is set. Built-ins are `project-owner` and `orchestrator`. A generation failure does not fail the role write; the sidebar uses the hexagon. An explicit `icon` wins over `icon_hint`.
- **Host-safe operator interactive session gate (`require_operator`):**
  - Enforced on ALL mutating actions (`write`, `create_session`, `set`, `clear`). As a bundled plugin, `hermes_cli/plugins_loader.py` loads `session-roles` in-process, so `require_operator` reads context variables directly when `ctx` is absent. `validate_plugin_dir` still records the isolation audit as `host_ready`; that verdict does not move this bundled plugin into the plugin host. The same probes are what a host-isolated plugin would call through gateway-proxied `ctx`, combining BOTH:
    1. **Gateway-proxied `ctx` probes** (`hermes_cli/plugins_context.py:220-223, 421-460`, forwarded to the calling turn's gateway ContextVars via `PluginHost._serve_ctx` / `_context_for_origin` at `hermes_cli/plugin_host.py:404-443` and `hermes_cli/plugin_host_child.py:91-123, 214-217`, with in-process `hermes_cli.plugin_session` fallback in unit tests):
       - Refuse if `ctx.in_delegated_child()` is `True`
       - Refuse if `bool(ctx.fork_origin())` is `True` (`"background_review"`, `"side_question"`, `"plugin_fork:*"`)
       - Refuse if `ctx.current_cron_execution() is not None`
       - Refuse if `ctx.turn_origin() is not None`. The only exception is `create_session` when the origin is exactly `"delegation_result"`, every other probe is clean, and a persisted session row has `chat_type` `dm` or `private` and still classifies as operator. A missing row, a blank `chat_type`, or any other chat type fails closed on that path. `write`, `set`, and `clear` stay blocked for that origin. `"process_notification"`, `"kanban_wake"`, and any other label stay blocked for `create_session` too. `require_operator(session_id)` without `allow_delegation_result=True` does not take the exception.
       - Refuse if `ctx.session_source() in {"kanban", "tool", "oneshot", "a2a"}`
    2. **Structural SQLite `SessionRecord` check on the calling `session_id`** (survives any isolation boundary even if ContextVars are absent):
       - Open active profile persistence off-loop and fetch `rec = persistence.sessions.get(caller_session_id)`.
       - Refuse if `rec.source in {"subagent", "kanban", "tool", "oneshot", "cron", "a2a", "webhook"}`, `rec.lineage_kind == SessionLineageKind.DELEGATE`, or `bool((rec.model_config or {}).get("_delegate_from"))` (`tools/delegate_tool.py:382`).
       - Refuse if `rec.chat_type` is set to anything other than `None`, `""`, `"dm"`, or `"private"` (matching `gateway/platforms/base.py:3684` so real 1:1 DMs on adapters emitting `"private"` are not falsely refused, while blocking shared group chats, channels, supergroups, and guild threads — allowing ONLY local `cli`/`tui`/`desktop`/`gui`/`acp` sessions or authorized 1:1 DMs).
  - **Self vs. cross-session `set`/`clear`:** `set` and `clear` default target `session_id` to the calling session. Both self and cross-session mutations require passing the operator gate (so delegates, forks, group chats, and automation turns can neither self-assign nor retarget other sessions). An empty caller `session_id` returns the uninitialized-session message before the probes. A missing database row with clean probes is allowed for a normal interactive caller. The `delegation_result` exception does not inherit that allowance: it requires the row to be present and `chat_type` to be exactly `dm` or `private`. Probe exceptions fail open; a database error on the structural check fails closed with the operator-only sentence. When `ctx` is installed, the tool uses `ctx` probes only. When `ctx` is absent, it falls back to `plugin_session` for delegated, fork, turn origin, and session source, and does not import cron. `source == "cron"` still blocks structurally. Slash commands are not gated. The CLI is not gated (it runs as the local OS user).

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
        {
          "name": "orchestrator",
          "chars": 2591,
          "header_chars": 30,
          "rendered_chars": 2621,
          "max_body_chars": 3970,
          "valid": true,
          "invalid_reason": null,
          "icon": { "paths": ["..."], "circles": [{ "cx": 3, "cy": 8, "r": 1.6 }], "color": "amethyst", "source": "builtin" }
        }
      ],
      "active_segment_to_root": { "segment-id": "lineage-root-id" }
    }
    ```
  - `icon.source` is `custom` (saved spec), `builtin` (crown or dispatch), or `fallback` (hexagon). The desktop badge joins `assignments` to `roles[].icon`. It accepts either the lineage root or the active segment id (`sessionPinId` is `_lineage_root_id ?? id`).
- **Live event (`broadcast_plugin_event("session-roles", "assignments.changed", {"conversation_id": cid, "role": role})`):**
  - Pushes `plugin.session-roles.assignments.changed` (and `plugin.session-roles.roles.changed` on role edits) over the gateway global event stream (`hermes_cli/plugin_events.py:71-93`).

### 4.5 `apps/desktop` Bundle (`plugins/session-roles/desktop/plugin.js`)
- Auto-discovered and materialized into `<root>/desktop-plugins/session-roles/` with `defaultEnabled: true` whenever `session-roles` is in `plugins.enabled` (`hermes_cli/desktop_plugin_halves.py:294-386`).
- Allowed imports: `@hermes/plugin-sdk` (`SESSION_ROW_AREAS`, `Tip`, `host`, `queryClient`, `useQuery`, `useValue`), `react` (`useEffect`, `useState`), and `react/jsx-runtime` (`jsx`, `jsxs`). No relative imports. The runtime loader evaluates the file from a blob.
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
- **Variant C:** borderless trailing row, `display: inline-flex`, `alignItems: center`, `gap: 4px`, `fontSize: 11.5px`, `fontWeight: 500`, `lineHeight: 1`, `flexShrink: 0`, `minWidth: 0`. The SVG is `viewBox="0 0 16 16"`, `width="13"`, `height="13"`, `fill="none"`, `stroke="currentColor"`, round caps and joins.
  - `project-owner` crown, icon `#2dd4bf`, label `#94d2cb`, `strokeWidth="1.6"`, path `M2.2 12.5h11.6l1-7.2-3.3 2.5L8 3.2 4.5 7.8 1.2 5.3l1 7.2z`.
  - `orchestrator` dispatch fan-out, icon `#c084fc`, label `#c9a7eb`, `strokeWidth="1.55"`, filled circle `{cx: 3, cy: 8, r: 1.6}` and the six locked arrow paths.
  - Hexagon fallback, icon `#38bdf8`, label `#9dc5dc`, `strokeWidth="1.55"`, path `M8 2l5.2 3v6L8 14l-5.2-3V5L8 2z`.
  - Palette: `teal`, `amethyst`, `sapphire`, `emerald` (`#34d399` / `#86e0b8`), `amber` (`#f59e0b` / `#f3c97b`), `rose` (`#fb7185` / `#f6a6b2`).
- **Client validator** matches `validate_icon_spec`: 1..8 paths, each 1..256 chars, `^[MmLlHhVvCcSsQqTtAaZz0-9.,+\-\s]+$`; 0..4 circles `{cx, cy, r}` with `0 <= cx, cy <= 16` and `0.2 <= r <= 6`; color in the palette (default `sapphire`). Render with `jsx('path', { d })` and `jsx('circle', { cx, cy, r, fill: 'currentColor', stroke: 'none' })`. Never `dangerouslySetInnerHTML`. Invalid or missing custom geometry falls back to the hexagon. The client trusts its locked builtin constants over any builtin geometry in the RPC payload. A valid `source: "custom"` spec wins over a builtin.
- **Responsive narrow-width hook (`<= 420px`):** `useNarrowViewport()` uses `window.matchMedia('(max-width: 420px)')` and a `change` listener, not CSS media queries.
  - Narrow: `owner`, `orch`, or a custom slug clamped to `maxWidth: 72px`. Builtins have no ellipsis box.
  - Wide: full slug, custom slug clamped to `maxWidth: 112px`.
- Subscribes to `ctx.onEvent('plugin.session-roles.assignments.changed', ...)` and `ctx.onEvent('plugin.session-roles.roles.changed', ...)` to invalidate `['session-roles', 'state']`.
- Fetches `host.request('plugin.session-roles.state', {})` via `useQuery` keyed on `['session-roles', 'state', profile]` (`staleTime: 15_000`, `refetchInterval: 60_000`). Profile comes from `useValue(host.state.profile)`.
- Returns `null` for untagged rows, tombstones, loading, or RPC errors. The badge render is wrapped so a throw also returns `null`.
- A valid badge uses `aria-label="Role: <name>"` and `<Tip label="Role: <name>">`. When `invalid_reason` is set, it renders a rose `!` (`#fb7185`) plus the short label, with `<Tip label="Role <name> invalid: <invalid_reason>">` and the same `aria-label`. Touch devices inspect the full name with `/role show`.

---

## 5. Trust Boundaries (Security Gate)

| Boundary | Policy & Enforcement |
|---|---|
| **Authentication & Authorization (Slash & RPC)** | Local session `/role` commands require `session:control` via `authority.authorize(actor, ref, capability)` (`gateway/session_commands.py:455-458`) plus `authorize_local_source` (`:467`). Inbound messaging `/role` commands are gated by `self._is_user_authorized_for_source(source)` inside `_hm_admit_event` (`gateway/run_inbound.py:228`) before plugin dispatch (`gateway/run_inbound_hooks.py:276-290`). `plugin.session-roles.state` RPC inherits gateway WebSocket auth and `session:control` (`gateway/session_plugin_rpc.py:46-47`). CLI `hermes role` runs as the local OS user owning `HERMES_HOME`. |
| **Model-Callable Tool (`session_role`) Trust Boundary** | In an operator-owned interactive session (local `cli`/`tui`/`desktop`/`acp` or authorized 1:1 DM), `session_role(action="write")` shares the exact same trust boundary as built-in `write_file` / `patch` / `memory` / `skill_manage` (which already have write access under `<HERMES_HOME>/plugin-data/`). To prevent privilege escalation from less-trusted contexts, ALL mutating `session_role` actions (`write`, `create_session`, and both self and cross-session `set`/`clear`) are hard-refused for delegated subagents, detached forks (`background_review`, `/btw`), shared group/channel messaging chats (`chat_type not in (None, "", "dm", "private")`, matching `gateway/platforms/base.py:3684`), and cron/kanban/tool/oneshot/webhook/peer-inbound automation turns — enforced by `require_operator` via BOTH gateway-proxied `ctx` probes (`hermes_cli/plugins_context.py:220-223, 421-460`) AND structural SQLite `SessionRecord` checks (`_delegate_from` at `tools/delegate_tool.py:382`, `lineage_kind`, `source`, `chat_type`). This bundled plugin runs in-process and reads those context variables directly when `ctx` is absent. `validate_plugin_dir` records `host_ready`; that verdict does not move the plugin into the plugin host. |
| **Path Traversal & Symlink TOCTOU** | Role names match `^[a-z0-9][a-z0-9_-]{0,47}$` with reserved words (`off`, `none`, `clear`, `show`, `list`, `help`, `icon`) rejected. Reads use `os.open(target, os.O_RDONLY \| os.O_NOFOLLOW)` + `stat.S_ISREG(os.fstat(fd).st_mode)` and read exclusively from the opened fd, eliminating symlink TOCTOU races. Writes verify `plugin-data/`, `session-roles/`, and `roles/` via `is_symlink()` / `lstat` before create or descent, and atomically replace inside `roles_dir`. JSON replace uses `os.replace` on the path itself so a symlink is replaced rather than followed. Lock files are opened with `O_NOFOLLOW` and rejected when `fstat` is not a regular file. Icon paths are geometry only (no markup, no `e`/`E` exponents, no parentheses). |
| **File Permissions & Atomicity** | `plugin-data/`, `plugin-data/session-roles/`, and `roles/` are created with mode `0700`. `roles/<name>.md`, `assignments.json`, and `role-meta.json` are written atomically via temp file + `fsync` + `os.replace` with mode `0600`. Sibling lock files are created at mode `0600`. A mutating update refuses an existing regular JSON file that is unreadable, invalid, or not an object (`StoreError`) so other sessions' rows are not wiped. Reads fail open. Reads larger than 256 KiB are invalid. Carry-over uses `put_assignment_if_absent` under the same lock. |
| **Cross-Profile Isolation** | `get_hermes_home()` is resolved dynamically per call (never cached in module globals or `register()`). Plugin RPC runs inside `async_owner_scope(authority)`. Core DB writes are limited to calling `persistence.sessions.request_prompt_refresh(tip)` on the active profile's own `state.db`. User-facing paths format via `display_hermes_home()`. No cross-profile reads or writes exist. |
| **External Edit Integrity** | Manually hand-edited role files are re-validated via `validate_role_body` on every read. Invalid files log at `ERROR`, return `""` cleanly, and expose `invalid_reason` across `/role show`, `/role list`, `hermes role list`, and `plugin.session-roles.state` — never silently dropped. |
| **Secrets & Data Classification** | Role files are behavioral instructions (non-secret operational config), never credentials. No `.env` reads or writes. No secret redaction bypass. |
| **Network Egress & Telemetry** | No telemetry. `specialist.py` talks only to the local profile gateway (`discover_gateway_endpoint` + `connect_gateway`, and never `connect_gateway(None)`). Icon generation uses the host plugin LLM facade (`ctx.llm.complete_structured`); a failure returns `None` and does not block the role write. `desktop/plugin.js` imports only `@hermes/plugin-sdk`, `react`, and `react/jsx-runtime`. |
| **Prompt-Injection Framing** | Roles live strictly in profile-owned `<HERMES_HOME>/plugin-data/session-roles/roles/` — **never** read from untrusted git repositories or working directories. Role bodies containing `<!-- hermes-plugin-sections:start -->` or `<!-- hermes-plugin-sections:end -->` are rejected on both write and read (`hermes_cli/plugins_dispatch.py:717-719`). Core frames the injected section with length-checked markers (`format_system_prompt_section`, `plugins_dispatch.py:114-118`). |

---

## 6. Verify

All verification runs through `scripts/run_tests.sh` (never bare `pytest`), `python scripts/check`, and `scripts/boundary_lint.py` against a temporary isolated `HERMES_HOME`.

### Journey Verification Matrix (Start-to-Mid & Mid-to-End Midpoints)

| Journey / Story | Start -> Midpoint (Proven State) | Midpoint -> End (Observable Outcome) | Test Module |
|---|---|---|---|
| **SRL-01** Assign & clear (`/role <name>`, `/role off`) | `/role project-owner` writes `assignments.json[lineage_root]` + calls `request_prompt_refresh(tip)` + emits `assignments.changed` | Next turn rebuilds system prompt once with `project-owner.md`; `/role off` clears assignment, bumps refresh epoch, and next turn omits `## Plugin Context: session-roles.role` | `plugins/session-roles/tests/test_slash_and_prompt.py` |
| **SRL-02** Inspect & list (`/role show`, `/role list`, CLI) | `RoleStore` loads markdown files via `O_NOFOLLOW` and counts holders from `assignments.json` | `/role show` prints active role + exact body/header char counts; `/role list` and `hermes role list --json` list all roles accurately and format empty-state path via `display_hermes_home()` | `plugins/session-roles/tests/test_cli_and_show.py` |
| **SRL-03** Phone/desktop sidebar visibility | `plugin.session-roles.state` returns assignments, roles (with `icon`), and `active_segment_to_root` | `desktop/plugin.js` registers the trailing badge, switches labels at 420px, draws the locked 13px SVG, renders `null` for untagged rows, shows a rose `!` when `invalid_reason` is set, and falls back to the hexagon for a bad custom icon | `plugins/session-roles/tests/test_desktop_plugin.py` and `plugins/session-roles/tests/desktop_plugin.test.mjs` |
| **SRL-04** Atomic central live update | `session_role(action="write")` validates ceiling, replaces `<name>.md` atomically, walks each holder's `lineage.tip(root)` | Every holder's `prompt_refresh_epoch` advances in `state.db`; in-flight turn keeps frozen prompt; next turn on each holder (including post-compaction tips) rebuilds once with new text | `plugins/session-roles/tests/test_live_update.py` |
| **SRL-05** Loud 4,000-char, marker & external-edit validation | `validate_role_body` runs on write AND read; external edit breaks ceiling or injects reserved marker | 4,001-char rendered write (or marker injection) raises loud error with exact char math and leaves disk/epochs untouched; externally broken file logs `ERROR`, returns `""`, and surfaces exact `invalid_reason` in `/role show`, `hermes role list`, and `plugin.session-roles.state` | `plugins/session-roles/tests/test_validation_and_security.py` |
| **SRL-06** `/new` and `/branch` carry-over, race, delete, and viewer-close | `put_assignment_if_absent` copies an explicit role from `branched_from`, `reset_from`, the model-config markers, or `parent_session_id` when `lineage_kind` is `BRANCH` or `RESET`. `on_session_open` refreshes a stale copied `system_prompt` before Turn 1 and leaves a matching prompt cached. `on_session_end` does that once for warm branches that never opened. `on_session_reset` writes only `new_root`. `on_session_delete` prunes `deleted_ids` or `[session_id]` and skips `reason="archive"` | Webapp/Desktop/TUI Turn 1 matches the effective role, including a clear. CLI/messaging/API Turn 1 replays the copied prompt; Turn 2+ follows the scheduled refresh. A concurrent child tombstone is not overwritten. Viewer close (`new_session_id` empty) is a no-op. Slice 2 roles with `source != "explicit"` are not copied. Classic CLI `/new` without a reset payload or reset marker does not carry over | `plugins/session-roles/tests/test_lifecycle_carryover.py` and `plugins/session-roles/tests/test_review_r2.py` |
| **SRL-07** Specialist create-and-tag (visible in pickers) | `create_tagged_session(name=...)` validates role first, calls canonical `session.create` omitting `source` (defaults to `"cli"`, never `"tool"`), tags returned durable `session_id` before any prompt | E2E test confirms the created specialist appears in **BOTH `session.list` AND `plugin.session-roles.state`**, and its Turn 1 prompt builds directly with the assigned role (zero cache break); missing role or offline gateway leaves zero orphan sessions | `plugins/session-roles/tests/test_specialist_create.py` |
| **SRL-08** Delegate and fork exclusion (including routed `background_review` and `plugins.isolation: host`) | Fast path uses `platform == "subagent"`, `ctx.in_delegated_child()`, and non-empty `ctx.fork_origin()` with zero DB reads. Structural exclude covers `DELEGATE`, `_delegate_from`, and `source == "subagent"` | A foreground agent with `fork_origin() == ""` still receives its role. A `session_info["fork_origin"]` string does not exclude when the context probe is empty. Delegates and detached forks receive `""`. Mutating `session_role` calls are refused for delegates, forks, group chats, and cron/kanban/tool/oneshot/a2a/webhook callers. `chat_type` `"dm"` and `"private"` may mutate. `list` is not gated | `plugins/session-roles/tests/test_worker_exclusion.py` |
| **Icons** `/role icon`, explicit path, reset, and auto-generation | `validate_icon_spec` rejects markup and out-of-range geometry. Explicit `icon` is checked before the markdown write. `complete_structured` uses `purpose="session-roles.icon-gen"` | A valid spec lands in `role-meta.json` and `plugin.session-roles.state`. Generation failure saves the role and leaves the hexagon. `reset` clears the override. Built-ins keep their crown or dispatch mark unless an override is saved | `plugins/session-roles/tests/test_icons.py` |
| **Security / Multi-profile / Off-loop** | Path traversal (`../evil`), symlink TOCTOU (`O_NOFOLLOW` on reads and lock files, symlink rejection at `plugin-data/`), dir `0700` / file and lock `0600`, corrupt JSON write refusal, concurrent writes, running-event-loop prompt callback (`#139029`), two isolated temp `HERMES_HOME` profiles | Traversal/symlink rejected; dirs `0700` and files and locks `0600`; a corrupt `assignments.json` or `role-meta.json` is not overwritten; concurrent writes preserve JSON integrity; prompt callback inside an active asyncio loop completes DB lookup off-loop cleanly; profile B never reads/writes profile A's roles or assignments | `plugins/session-roles/tests/test_validation_and_security.py` and `plugins/session-roles/tests/test_review_r2.py` |

### Exact Verification Commands (During Build & Review)

```bash
scripts/run_tests.sh plugins/session-roles/tests/
scripts/run_tests.sh tests/ci/test_prompt_surface.py
scripts/run_tests.sh tests/hermes_cli/test_plugins.py
scripts/run-in-hermes-env python3 scripts/boundary_lint.py --check
scripts/run-in-hermes-env python3 scripts/check
```

Plugin behavior tests stay under `plugins/session-roles/tests/`. Do not add core tests that would require editing `tests/agent/` or `tests/plugins/`.

---

## 7. Land

1. Land only `plugins/session-roles/` and `docs/session-roles/`. No core file, website hook catalog, or `plugin_api.json` entry changes.
2. Confirm `tests/ci/test_prompt_surface.py` still passes. The plugin is opt-in, so a stock install's system prompt and tool list stay unchanged.
3. Confirm `scripts/boundary_lint.py --check` reports no new violations, and that `git diff` against the base contains only the two trees above.
