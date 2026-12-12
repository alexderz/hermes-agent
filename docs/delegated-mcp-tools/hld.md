# HLD — Session-scoped Hermes MCP tools for delegated runtimes

- Slug: `delegated-mcp-tools`
- Track / chunk ids: Track 1 (session-scoped delegated MCP tools; precedes Track 2 direct delegated ACP runtime)
- Brief: Confirmed chunk brief (2026-11-30)
- Date: `2026-11-30` (Rev 2 — Security Gate hardening applied)

---

## Problem

Delegated-loop runtimes (`codex_app_server` today, `t3-provider` from the prior T3 provider slice, and a future direct ACP runtime) let the harness keep its own system prompt, prompt cache, compaction, and native file and shell tools. Hermes talks to that harness through `agent/delegated_runtime.py` and `_turn_without_loop` (`agent/conversation_loop.py`). Capabilities that exist only inside Hermes — profile memory, intercom, session questions, session search, delegation, roles, cron, todos, and Hermes identity — have to cross back as MCP tools.

The stdio server (`agent/transports/hermes_tools_mcp_server.py`) already exposes a fixed 19-tool set (`EXPOSED_TOOLS`: web, vision, image, skills, speech, and kanban). Its own comment records why the session tools are missing: `delegate_task`, `memory`, `session_search`, and `todo` need the live `AIAgent`, and the MCP server is a subprocess that only has `handle_function_call`. `_signature_from_schema` rebuilds that call's schema from top-level JSON types, mapping `array` to `list` and `object` to `dict`, so nested `properties`, `items`, `enum`, and `required` never reach `tools/list`.

The Streamable HTTP server (`agent/transports/hermes_tools_http.py`, hosted by `gateway/hermes_tools_http_lifecycle.py`) is stricter on purpose. Remote peers get the five Slice 1 read-only tools (`skills_list`, `skill_view`, `web_search`, `web_extract`, `vision_analyze`) behind a per-host Bearer in `hermes-tools-tokens.json` (`0600`). There is no per-turn identity on that path. Stock T3 Code stays unmodified, so Hermes cannot add a private side channel inside T3. `plugins/t3-provider/runtime.py` (`_run_turn_async`, around line 743) discards `turn_id` before `launchThread` / `dispatch_message`.

`_delegated_runtime_turn` (`agent/conversation_loop.py`, lines 1590–1620) returns `delegated_result` directly. `finalize_turn` and `post_llm_call` run for a pre-LLM block, and they do not run when the delegated turn succeeds. Intercom replies and `delegate_task` completion wakes that ride on `post_llm_call` never fire for these sessions.

A model-supplied `session_id` cannot fill the gap. The harness prompt is the model's, and ACP session setup treats MCP `env` and `headers` as credentials that stay out of that prompt.

## Goals

1. **One turn-scoped capability lease broker** (`agent/delegated_mcp_scope.py`), modeled on `agent/side_question_lease.py`: 256-bit `secrets.token_urlsafe(32)`, `weakref.ref(agent)`, captured `contextvars`, `hermes_home_key()` profile isolation, and bindings for `project` / `cwd`, `caller_kind`, `host_id`, `session_id`, and `turn_id`. Issued at delegated-turn start, revoked in `finally`, purged when that agent begins another turn or the weakref dies. Many `tools/call`s share the lease. The lease stores bindings, not the prompt or the transcript.
2. **The same session tool surface on local stdio and on an explicitly opted-in local HTTP host.** Existing stateless tools stay as they are: the full 19-tool stdio set, and the five Slice 1 read-only tools on HTTP. New tools on both local fronts: `intercom` (`list`, `send`, `ask`, `reply`), `memory`, `session_context`, `session_question_register` / `session_question_resolve` / `session_question_withdraw`, `session_search`, `delegate_task` (`spawn` / `list` / `steer` / `stop` / `continue`), `session_role` (`list` / `get` / `write` / `set` / `clear` / `create_session`), `cronjob_manage`, and `todo_list`.
3. **Server-bound caller identity.** Sender, session, profile, project, cwd, and caller kind come from the lease. A `session_id` in tool arguments is ignored for authorization.
4. **Local stdio callback into the parent process** over an owner-only Unix domain socket, addressed only through the MCP server's environment (the `codex_app_server.py` lines 124–125 `-c mcp_servers.hermes-tools.env.*` channel, or the MCP subprocess environment for a standalone CLI). The harness shell environment and the model prompt do not receive the socket path, the bootstrap secret, or the turn lease. Gateway and standalone CLI (no gateway) use the same in-process parent listener.
5. **Opt-in HTTP session tools on stock T3.** Remote and non-opted-in host tokens stay on the five read-only tools (`allow_session_leases: false`). An opted-in local token (`allow_session_leases: true` plus `session_allowed_tools`, managed by `hermes t3 tools-token`) advertises its session tools on `tools/list` only when the JSON `local` flag and the live `is_local_t3_target` check both say local. Each session-scoped `tools/call` re-checks that live locality and requires that Bearer plus a live turn lease bound to the same `host_id`. `plugins/t3-provider/` carries the lease as one leading prompt marker on `launchThread` and on a turn-starting `dispatch_message`, for lease-aware local instances only (`LEASE_AWARE_INSTANCE_IDS`), and revokes it when the turn ends. `steer_active` does not carry a marker.
6. **Full JSON Schema on the wire.** mcp 2.x `MCPServer` registration passes the Hermes tool schema through (`Tool.parameters` / the SDK schema field Trial confirms). Nested `properties`, `items`, `enum`, and `required` survive `tools/list`. `plugins/t3-provider/assets/hermes-mcp-ext.ts` `jsonSchemaToTypeBox` grows `enum` support; today a string schema becomes `Type.String({ description })` and drops `enum`.
7. **Delegated-turn epilogue.** `_delegated_runtime_turn` keeps skipping full `finalize_turn`, and it gains a narrow hook so `post_llm_call` (intercom replies) and `delegate_task` completion wakes still run. `turn_id` reaches the lease. A nested `finally` always revokes the lease even if the stdio clear notify raises.
8. **Non-regression.** `register_delegated_runtime`, `projects.db` → `trackedFolders`, `T3HostConfig.local`, sibling-folder thread continuity, existing-session history handoff, Slice 1 HTTP hardening, and current `codex_app_server` behavior stay intact.

## Non-goals

- Blocking `clarify`, and inline masked `secret_env` / `secret_file` capture. `session_question_resolve` and `session_question_withdraw` refuse raw secret values.
- Shell and file tools on either MCP front: `terminal`, `read_file`, `write_file`, `patch`, `search_files`. `browser_exec` stays unexposed.
- Widening HTTP beyond the five Slice 1 read-only tools plus the opted-in session set. Kanban, `image_generate`, and `text_to_speech` stay on stdio only.
- Forking T3 Code, or building the Track 2 direct delegated ACP runtime. Track 2 is a later consumer of this broker.
- Injecting a Hermes system prompt, `SOUL.md`, or the turn lease into the harness prompt. `session_context` is on demand.
- A `state.db` schema migration, a durable lease table, or a new Questions / CLI screen.
- A new rate limiter, concurrency quota, or approval product. The 60s HTTP cap and the existing memory write-approval path stay as they are.
- An OAuth authorization server. Host auth remains the per-host Bearer file.

## Users / operators

- **Operator, interactive session.** Runs a Hermes CLI or gateway session whose model loop is `codex_app_server` or `t3-provider`. Expects the harness's own prompt and native edits, plus Hermes memory, mail, questions, search, delegation, roles, cron, and todos when the turn is allowed to use them.
- **Delegated harness model.** Calls `hermes-tools` over MCP. It sees session tools only on local stdio or on an opted-in local HTTP token. It cannot name a different `session_id` and have that stick.
- **Subagent, fork, cron, or oneshot turn** that is itself on a delegated runtime. Receives a lease whose `caller_kind` is that kind, including when a context probe is blocked and the session row is missing. `delegate_task` still honors depth limits and `DELEGATE_BLOCKED_TOOLS`. Role mutations and `cronjob_manage` refuse. `cronjob_manage` also calls `require_operator(lease.session_id)` before any write.
- **Remote T3 peer.** Keeps the five read-only HTTP tools. Session tools stay off that token.
- **Standalone CLI operator.** Same stdio broker and parent listener, with no gateway process. Live question SSE/WS is skipped when no gateway publisher is attached; the existing question store and CLI still record the question.

## UX / stories

`n/a — protocol, transport, and capability-broker backend work with no new UI screens; existing Questions pane and CLI surfaces retain their existing layouts.`

Session questions continue to show up in the gateway Questions pane and the existing CLI because the tools write the existing store and, when a gateway is in-process, emit the existing SSE/WS events. Memory approvals continue through the existing write-approval stage. No new settings page, pane, or widget is part of this chunk. Operators opt a local host in with the existing `hermes t3 tools-token` command.

## Comparables

See [comparables.md](comparables.md).

Synthesis that this HLD locks:

- MCP 2025-11-25: stdio credentials live in the server process environment; HTTP uses a per-request Bearer; a session id is not a login; bind the server-side session to the authenticated principal; keep `Origin` / `Host` checks.
- ACP v2 `session/new` `mcpServers`: `env` and `headers` are credentials and stay out of the model context, logs, and history. The harness keeps its prompt and its native tools. Track 1 stdio uses the Codex per-server env channel for the socket path and a per-child bootstrap secret only. The T3 ACP shim rewrites the child `mcpServers` URL to a per-session secret path and does not put the host Bearer or the turn lease in that entry. The Bearer stays in the shim process. Track 2 remains the direct delegated ACP runtime.
- OWASP MCP cheat sheet: authorize every session `tools/call`, use a cryptographic non-deterministic lease, store the host token `0600`, and design `ask` inside the existing timeout. Do not add a new rate-limit product.
- `side_question_lease` plus `codex_app_server.py` lines 124–125: copy the weakref, `contextvars`, profile key, and purge behavior. Do not copy the one-shot pop, the 24-byte token, the 60s lease TTL, the captured transcript, or the rule that unattended turns get no token. Sixty seconds is the HTTP / `ask` budget. `caller_kind` carries the privilege decision.

## Shape

Five components sit in the Hermes process that owns the live `AIAgent` (gateway or standalone CLI). The stdio MCP server and the T3 harness are outside that process. Stock T3 is not modified.

```text
+-----------------------------------------------------------------------+
| Hermes process (gateway or standalone CLI)                            |
|                                                                       |
|  [1] Delegated turn envelope                                          |
|      _delegated_runtime_turn                                          |
|      issue lease -> spec.run_turn(turn_id, lease) -> finally revoke   |
|      epilogue: post_llm_call + delegate_task completion wake          |
|           |                                      |                    |
|           | active lease                         | active lease       |
|           v                                      v                    |
|  [2] UDS listener                         [3] Streamable HTTP         |
|      0700 dir, 0600 socket                     hermes_tools_http      |
|      SO_PEERCRED + bootstrap secret            Bearer + turn lease    |
|           \                                    /                      |
|            +------> [4] Lease broker <--------+                       |
|                    agent/delegated_mcp_scope                          |
|                    weakref, contextvars, hermes_home_key,             |
|                    caller_kind, host_id, session_id, turn_id          |
|                           |                                           |
|                           v                                           |
|                    existing Hermes tools and stores                   |
|                    (intercom, memory, questions, FTS, delegate,       |
|                     roles, cron, todos, session files)                |
+-----------+-----------------------------------+-----------------------+
            | MCP-server-only env               | HTTPS Bearer
            | socket path + per-child          | held in shim / extension
            | bootstrap (no lease in environ)  | + per-turn lease header
            v                                   v
   hermes_tools_mcp_server              opted-in local harness
   stdio subprocess                     stock T3 (no fork)
            ^                                   |
            | JSON-RPC stdio                    | tools/call
            |                                   |
   Codex app-server                     hermes-mcp-ext.ts / acp_mcp_shim
   (own prompt, own file/shell)         leading marker stripped before
                                        the child prompt; proxy path is
                                        /mcp/<session_path_secret>

   Remote or non-opted-in host token
            -> five Slice 1 read-only tools only
            -> session tools omitted from tools/list and rejected on call
```

### Component 1 — Delegated turn envelope

`_delegated_runtime_turn` is the only choke point for `codex_app_server`, `t3-provider`, and later runtimes. It already receives `turn_id` from `_LoopState` and passes it into `spec.run_turn`.

- Before `run_turn`, the envelope calls the broker `issue` for that agent and turn. The token sits in a turn-scoped slot on the live agent. Runtimes read it from that slot. The envelope does not insert it into the Hermes `messages` list. The T3 runtime may prepend one leading marker on the harness user text; the shim or extension strips that line before the child prompt.
- `finally` clears the agent slot, then a nested `finally` notifies the bound stdio child (`lease_clear`, errors logged) and always calls `revoke_lease`. Revoke runs on success, exception, interrupt, and fallback activation, including when the notify raises. A fallback retry on the generic loop does not inherit the delegated lease; that path still ends in `finalize_turn`. Immediately before any tool body, dispatch re-checks that the lease is still active and `turn_id` has not moved, and drops the call with `lease_revoked` otherwise. The 60s watchdog is a per-call cancelable wait: a timeout does not hold the process-wide bridge thread or `_delegated_mcp_dispatch_lock`.
- On delegated success the envelope does **not** call `finalize_turn`. The harness already owns the assistant transcript. Full finalization would double-persist and fight `DelegatedRuntimeSpec` traits (`owns_authoritative_thread`, compaction, background review).
- The envelope then runs a narrow epilogue: the existing `post_llm_call` hook with this `turn_id` and the delegated result, so intercom reply delivery runs, and a drain of `delegate_task` completions that the live parent has not yet surfaced. Fallback activation skips the epilogue so the generic loop's later `finalize_turn` is the one `post_llm_call`.
- `plugins/t3-provider/runtime.py` stops discarding `turn_id`. It strips any pasted marker from user text on every turn. For hosts in the code set `LEASE_AWARE_INSTANCE_IDS`, and only when the live host is local and the token row is opted in, it then prepends one fresh leading line `<!-- hermes-turn-lease:v1:<43-char token> -->` on `launchThread` and on a turn-starting `dispatch_message` (`start_immediately`) only. `steer_active` is stripped and is not prefixed. The lease is bound to `(host_id, session_id, profile, project/cwd, caller_kind, turn_id)`. Remote routes and instance ids outside that set never receive a marker.

### Component 2 — Lease broker

`agent/delegated_mcp_scope.py`. Process-local memory. One lock. No disk record of the token.

| Field | Source at issue | Use |
| --- | --- | --- |
| token | `secrets.token_urlsafe(32)` | Presented by the MCP front. `hmac.compare_digest` against every active row, then against a fixed 43-character dummy, on hit, miss, and empty table. |
| agent | `weakref.ref` | `delegate_task`, `todo_list`, and any call that needs the live parent. Dead ref fails closed. |
| context | `contextvars.copy_context()` | Tool body runs under `context.copy().run(...)` so profile and secret scope match the turn. |
| home key | `hermes_home_key()` | A lease from another profile is refused and left unspent. |
| session_id | `agent.session_id` | The only caller session. Argument `session_id` is discarded. |
| turn_id | loop `turn_id` | Mismatch with the agent's current turn fails closed, same idea as side-question `turn_moved_on`. |
| project, cwd | turn capture | Tools cannot retarget the workspace. |
| caller_kind | turn-thread `contextvars`, then the session record | Closed set `operator`, `subagent`, `fork`, `cron`, `oneshot`. The derivation is the same closed OR of context and record probes as `plugins/session-roles/tool.py` `require_operator`, including context `session_source()` in `{"kanban", "tool", "oneshot", "a2a"}`. Probes run on the turn thread's `contextvars`, not process-global `_CTX` or `installed_context()`. They do not use fail-open `_call`. Any probe exception is `oneshot`. A missing DB row is not `operator` when any context probe is blocked. The model cannot pass this. |
| host_id | `"stdio"` for stdio; the T3 host id for HTTP | `"stdio"` is reserved. `hermes t3 tools-token` refuses to create or update it. HTTP session calls must match the Bearer token's host. A stdio lease does not satisfy a T3 host whose alias is `local`. |

Lifetime is the turn, not `LEASE_TTL_SECONDS`. A new turn for that agent purges older leases. A dead weakref is purged on the next broker touch. Process exit drops the table. Skipping `finally` still fails the next call once `turn_id` has moved.

Check result is the bindings or a refusal. The token is multi-use until revoke. Logging records tool name, host id, session id, and outcome. A correlation id is a short hash of the token. The token, the Bearer, and rejected secret arguments are not logged.

### Component 3 — Local stdio and the parent socket

**Transport choice: a parent-listened Unix domain socket.** Loopback TCP is the wrong local front for this bridge. It has no peer-credential check, it needs a TCP port and `Host` handling, and it is easy to confuse with the Streamable HTTP server. Linux uses `SO_PEERCRED`. macOS uses `getpeereid`. Both require the peer uid to equal `os.geteuid()`. Where peer credentials are unavailable, session tools are omitted from `tools/list` and the call is refused. This slice does not bind a loopback TCP listener as a substitute.

Layout:

- Directory `<HERMES_HOME>/run/delegated-mcp/` mode `0700`, created only when `os.lstat` says it is absent. Socket inode mode `0600`. Setup uses `os.lstat` exclusively and never follows symlinks. A symlink at the directory or the socket path is refused. Every existing inode this listener touches must have `st_uid == os.geteuid()`. Bind through an `O_NOFOLLOW` directory fd (`os.open(..., O_RDONLY | O_DIRECTORY | O_NOFOLLOW)`, then `dir_fd`) or a verified owned `0700` directory, create the inode with `umask(0o177)`, and `fchmod` it to a verified `0600` socket. A stale socket is unlinked only after `lstat` proves `S_ISSOCK` and `st_uid == os.geteuid()`. A wrong mode, a wrong owner, a symlink, or a non-socket is left untouched and the listener does not start. The path is not under the workspace the harness edits. The inode is unlinked when the process stops or the last listener ref drops, under the same `lstat` rule. Turn `finally` sends `lease_clear`; it does not tear the socket down after every turn.
- Spawn-time MCP-server-only environment, extending `codex_app_server.py` lines 124–125 (`mcp_servers.hermes-tools.env.*`) or, for the standalone CLI, the environment of `python -m agent.transports.hermes_tools_mcp_server` only:
  - socket path
  - a per-child 256-bit bootstrap secret (`secrets.token_urlsafe(32)`), minted at that child's spawn and registered to the spawning agent
- Those two values are how the subprocess finds and authenticates to the parent. They are not set on the Codex/harness process environment, so the harness shell does not inherit them, and they are never written into the prompt. There is no `HERMES_DELEGATED_MCP_LEASE` variable. One-shot and long-lived children both receive the active lease only after `hello` succeeds, on `hello_ok` and later `lease_set`. The turn lease is never placed in process `environ`.
- The Codex MCP server process outlives a single turn, so the turn lease is not placed in spawn env. At each turn start the parent unicasts `lease_set` on that child's already-authenticated connection. The server attaches that in-memory token to session-scoped calls and drops it on a matching `lease_clear`. A late clear of turn 1 does not wipe turn 2.
- Every accepted connection must match the process uid and present that child's bootstrap secret (`hmac.compare_digest` across registered child secrets, no early exit). `hello` binds the connection to the single agent recorded for that secret. `lease_set` and `lease_clear` are unicast to connections bound to the lease's agent. A `tool_call` whose lease belongs to another agent is `session_mismatch` and does not run.
- The demux thread accepts frames and does not run tool bodies. Each agent has a bounded worker. That worker holds `agent._delegated_mcp_dispatch_lock` for the body so `_todo_store` and `_dispatch_delegate_task` are not re-entered for one agent. Immediately after the lock is taken, and before the body, the worker calls `validate_lease` again and returns `lease_revoked` if the row is gone or `turn_id` has moved. The 60s watchdog waits on a cancelable event for that call. On timeout it returns `tool_timeout`, sets the cancellation event, and releases the lock in the worker `finally`. One slow `ask` does not freeze other sessions. The turn coroutine never waits for a session tool. Gateway SSE publishes via the loop's thread-safe schedule.
- Stateless stdio tools (the existing 19, including kanban's existing env gate) keep calling `handle_function_call` in the subprocess when they do not need the live agent. Session tools go over the socket or fail closed. A server started with no parent listener, or on a platform without peer credentials, omits session tools from `tools/list`.

Same-uid `/proc/<pid>/environ` can still read the socket path and that child's bootstrap secret. That is the local-stdio trust boundary MCP already has. The turn lease is not in process `environ`. Durable credentials (HTTP Bearer, gateway tokens) do not go in this env.

### Component 4 — Opted-in Streamable HTTP on stock T3

Slice 1 hardening stays: Bearer compare, `Host` / `Origin` checks, bind on the configured interface, `0600` token store, five read-only tools for every token that is not explicitly opted in.

Token record (`hermes-tools-tokens.json`, still `0600`, directory `0700`), fields this chunk adds:

- `allow_session_leases` — default `false`.
- `session_allowed_tools` — subset of the session tool names. When the flag is true and the list is omitted, the default is the full confirmed session set.
- A local marker written only by `hermes t3 tools-token` when `is_local_t3_target` is true (`T3HostConfig.local` / the existing local-target test). The management command refuses the flag for a remote peer and refuses host id `stdio`. JSON `local` is defense in depth. It is not the sole authority.

Server enforcement, including a hand-edited JSON file:

- On every `tools/list` and every session `tools/call`, the server re-checks `is_local_t3_target` against the live `t3_provider.hosts.<host_id>` config for `record.host_id`. A hand-edited `local: true` is ignored when the live host is non-local, unknown, or the config cannot be loaded. A named remote peer stays remote even when its URL is `127.0.0.1`.
- `tools/list` is the five Slice 1 tools unless JSON `local` is true, the live check is true, and `allow_session_leases` is true.
- `tools/list` for that opted-in local token is those five plus the intersection with `session_allowed_tools`. Listing uses the Bearer only. The lease does not exist yet at MCP session setup.
- A session-scoped `tools/call` is authorized only when all of these hold: valid Bearer, JSON `local` and the live locality check, `allow_session_leases`, tool in `session_allowed_tools`, presented lease checks out, lease `host_id` equals the token's host, and the lease turn is still current. The same lease check runs again under the dispatch lock before the body (`lease_revoked` if it fails). Otherwise the call fails closed. A remote token with the flag forced true is treated as not opted in.
- The HTTP handler that serves session tools runs in the same process as the broker and the agent. The standalone `python -m agent.transports.hermes_tools_http` process keeps the five read-only tools and does not advertise session tools, because it has no live lease table.

Carriage on stock T3 (no fork). One grammar, shared by the runtime, the ACP shim, and `hermes-mcp-ext.ts`: an optional single leading line matching `^<!-- hermes-turn-lease:v1:([A-Za-z0-9_-]{43}) -->$`. Nothing else is on that line. Store only that leading line's token. Strip every other occurrence of the marker pattern and never adopt or store a non-leading match.

1. The plugin registers the lease in the broker first (same process). `runtime.py` strips any pre-existing marker from the user text, then prepends one fresh leading marker on `launchThread` and on a turn-starting `dispatch_message` only, and only for `LEASE_AWARE_INSTANCE_IDS` on an opted-in local host. `steer_active` is stripped and carries no marker. Turns that will not receive a lease still have pasted markers stripped.
2. `hermes-mcp-ext.ts` (Pi / Oh My Pi) and the ACP shim copy that leading token into `X-Hermes-Turn-Lease` on `tools/call` for this turn only. The model is not asked to copy it. Tool arguments are not a credential channel. Both clear the stored lease on turn completion, cancel, error, disconnect, and process exit.
3. The durable host Bearer lives only in the shim proxy process and in the Pi extension process, read from the `0600` token file. It is never placed in the child `mcpServers` `headers` sent to the ACP child. The turn lease is not stored in spawn environment.
4. Turn end revokes the broker entry and the bridge drops the header. A marker that stock T3 retained in a thread record is then a dead token. A header with no registered lease fails.

On each `session/new`, `session/load`, and `session/resume`, the shim mints a 256-bit path secret (`secrets.token_urlsafe(32)`) for that ACP session and rewrites the `hermes-tools` `mcpServers` URL to `http://127.0.0.1:<port>/mcp/<session_path_secret>` with no `headers`, no Authorization, and no lease. Loopback and `Host` alone are not authentication: other local uids can read `/proc/net/tcp`. Before any upstream I/O the proxy constant-time-matches the path against active session secrets and returns `404` on a miss. A non-empty `Origin` is `403` or `421`. CORS headers are stripped. Upstream is the configured `HERMES_TOOLS_URL` only. The stored turn lease is keyed by ACP session and is injected only for requests on that session's secret path. The shim strips the marker before the child prompt sees it. It never logs the path secret, the Bearer, or the turn lease. An owner-only `0600` Unix socket is an acceptable substitute when the child can use one; the HTTP `mcpServers` form uses the secret path.

### Component 5 — Session tool adapters

Adapters are thin. Business rules stay in the existing implementations. The adapter supplies lease identity, drops model-supplied identity fields, and enforces `caller_kind` before the call. Dispatch runs inside the captured context. Identity keys stripped whenever they are not a documented target: `session_id`, `sender`, `caller_kind`, `host_id`, `profile`, `project`, `cwd`. `session_role.cwd` is kept only for `action="create_session"`. `project` is always stripped. `session_search.session_id` is kept only together with `around_message_id`. `session_search.profile` is always stripped.

| Tool | Bound to | Privilege | Wait behavior |
| --- | --- | --- | --- |
| `intercom` `list` / `send` / `ask` / `reply` | Sender is the lease `session_id`. Target checks go through `plugins/intercom/scope.py` and fail closed. | Any valid lease. Scope may still refuse the target. | `ask` may block the MCP request only until a budget that returns before the 60s HTTP cap (same ceiling as `side_question_lease.MAX_TIMEOUT_SECONDS`). The wait does not run on the turn coroutine. On budget expiry the tool returns a pending receipt and leaves the question open. A later reply is delivered by the epilogue's `post_llm_call`, or on the next turn if it arrives after the harness has returned. Stdio uses the same budget. |
| `memory` | Profile from `hermes_home_key()`. `MEMORY.md` / `USER.md` stay `fcntl`-locked inside `tools.memory_tool.memory_tool()` with `load_on_disk_store()`. | Any valid non-subagent lease with the `memory` toolset enabled (`subagent` or disabled `memory` toolset returns `caller_forbidden`). | Runs `memory_tool()` under `approval.write_approval.suppress_inline_prompt()`. Writes directly when `memory.write_approval` is off; when on, stages a canonical pinned write via `stage_write()` and returns the staged receipt immediately. The MCP handler never polls for inline approval. |
| `session_context` | Lease metadata plus the profile's `SOUL.md`, `MEMORY.md`, `USER.md`, and the active session-role instructions. Also returned, optionally, as an MCP resource with the same bytes and the same authz. | Any valid lease. Read-only. | Returns immediately. Does not modify the harness system prompt. Payload excludes the harness prompt, the lease, and the Bearer. |
| `session_question_register` / `resolve` / `withdraw` | Lease `session_id`. | Any valid lease. `resolve` and `withdraw` allow `source` only from `{"chat", "ui", "cli", "tool"}`. Every string parameter, not only extra keys, runs the secret-pattern refusal. A flagged non-empty string is `secret_refused` and is not echoed. | Return immediately. When the gateway is in-process, emit the existing question SSE/WS events. Standalone CLI writes the store and skips the live push. |
| `session_search` | Lease profile. Existing SQLite FTS5 index. | Any valid lease, including `subagent` and `oneshot`. Read-only. | Returns immediately. This is a profile-scoped cross-session read of non-hidden sessions (`around_message_id` and profile search). It does not change caller identity and cannot leave the lease profile. |
| `delegate_task` | Live parent `AIAgent._dispatch_delegate_task` (`run_agent.py`). | Any valid lease. Depth limits, `DELEGATE_BLOCKED_TOOLS` (`tools/delegate_tool_toolsets.py`), and the configured delegation model stay inside that dispatcher. The adapter does not grow a second policy. | `spawn` / `list` / `steer` / `stop` / `continue` return when the dispatcher returns. Completion while the harness is still running uses that runtime's existing steer/dispatch intake. Completion that arrives as the turn returns is applied in the epilogue. |
| `session_role` `list` / `get` | Lease session. | Any valid lease. Read-only. | Returns immediately. |
| `session_role` `write` / `set` / `clear` | Existing `require_operator` (`plugins/session-roles/tool.py`). | `caller_kind` must be `operator`, then `require_operator(lease.session_id)`, before the call. Subagent, fork, cron, and oneshot are refused. | Returns immediately. |
| `session_role` `create_session` | Same tool. | The operator gate above, or `caller_kind` is still `oneshot`, `delegation_result_operator is True`, and a live `require_operator(lease.session_id, allow_delegation_result=True)` that returns None. The flag is set only for a persisted operator row whose `chat_type` is `dm` or `private`; a missing row leaves it false. The live re-check fails closed on a missing row and on any chat type other than `dm` or `private`. The flag does not change `caller_kind`. Other wake origins, non-operator sessions, and probe or database errors stay refused. | Returns immediately. |
| `cronjob_manage` | Existing cronjob tool, persistent jobs. | `caller_kind` operator, then `require_operator(lease.session_id)` before any write, and the front is local stdio or opted-in local HTTP. Refused for subagent, fork, cron, oneshot, and for non-opted-in or remote HTTP peers. A context `session_source()` in `{"kanban", "tool", "oneshot", "a2a"}` with `sessions.get` returning `None` is `oneshot` and `caller_forbidden`. | Returns immediately. |
| `todo_list` | That agent's `_todo_store`. | Any valid lease for that agent. | Returns immediately. |

`session_context` is a tool first, so clients that only implement `tools/list` still work. The optional resource is the same handler.

### Schema pass-through

Both servers today build the MCP input schema from `_signature_from_schema`. This chunk's registration path on mcp 2.x passes the Hermes JSON Schema object through as the tool parameter schema. `required`, nested `properties`, `items`, and `enum` appear in `tools/list` unchanged. The lossy synthesizer is not the path session tools, or the existing tools, use once Trial shows the installed SDK honors the schema object. `hermes-mcp-ext.ts` `jsonSchemaToTypeBox` already recurses into object properties, `required`, and array `items`; it gains an `enum` branch so Pi / Oh My Pi keep enumerated fields. `acp_mcp_shim.py` forwards the listed schema rather than rebuilding it from a flat signature.

The stdio server's instruction string still advertises delegation and memory that `EXPOSED_TOOLS` does not include. Once those tools are actually registered, that string is updated to name the real surface, including the rule that file and shell work stays on the harness's own tools.

### Control flow — stdio

1. Turn starts. Envelope issues a lease (`host_id="stdio"`, this `caller_kind` and `turn_id`). `"stdio"` is not a T3 host id.
2. Parent listener is up. If that child's connection is already bound, the parent unicasts `lease_set`. Otherwise `hello_ok` carries the lease when a turn is active.
3. Harness model calls a tool over stdio. The subprocess handles a stateless tool locally, or forwards a session tool with the in-memory lease.
4. Parent checks peer uid, that child's bootstrap secret, connection binding, and lease. Immediately before the body it re-checks the lease under the dispatch lock. Dispatch runs on that agent's worker inside the captured context.
5. Result returns on the socket, then on stdio. The lease stays valid for further calls on that connection.
6. `run_turn` returns. The nested `finally` unicasts `lease_clear` and always revokes, even if the notify raises. Epilogue runs `post_llm_call` and drains delegate completions. A later call with the old token fails closed.

### Control flow — HTTP

1. Turn starts on a local T3 host whose instance id is in `LEASE_AWARE_INSTANCE_IDS`. Envelope issues a lease bound to that `host_id`. The plugin prepends one leading marker on `launchThread` or on a turn-starting `dispatch_message`. `steer_active` gets no marker.
2. The shim or the Pi extension holds the host Bearer in its own process. The child `mcpServers` entry has no Bearer and no lease header. For this turn the shim or extension adds `X-Hermes-Turn-Lease` on `tools/call` after stripping the marker. The ACP proxy accepts the call only on that ACP session's secret path and injects only that session's lease.
3. `tools/list` was answered from the token's opt-in flag and the live `is_local_t3_target` check. Remote peers never saw the session tools.
4. HTTP process (same process as the broker) checks Bearer, live locality, and lease together for session tools, and re-checks the lease under the dispatch lock. Read-only Slice 1 tools stay Bearer-only, so a remote peer is unchanged.
5. Turn `finally` revokes. The shim and the extension also clear the stored lease on completion, cancel, error, disconnect, and process exit. The next turn-starting `dispatch_message` carries a new marker or none. The old header fails.

### Trust boundaries

1. **Lease broker.** The only place a Hermes `session_id` becomes a caller. Issue is server-side. Check fails closed on unknown, revoked, other-profile, other-host, dead parent, or moved turn. Workers do not accept a client-supplied session as a substitute.
2. **Host auth versus turn lease.** The Bearer identifies the T3 host and is a durable `0600` secret. On the ACP and Pi paths it lives only in the shim proxy or the extension process. It is never placed in the child `mcpServers` `headers` and never placed in the lease marker. The lease identifies one Hermes turn and is useless without the matching Bearer, and the Bearer alone cannot call session tools. Stdio has no host Bearer. The per-child bootstrap secret plus peer uid is the process gate, and the lease on the authenticated socket is the turn gate. Stdio leases use `host_id="stdio"`.
3. **`caller_kind`.** Captured at issue from the turn thread's `contextvars` plus the session record, with probe exceptions classified as `oneshot`. A missing session row does not grant `operator` when a context probe is blocked. `require_operator` tools and `cronjob_manage` refuse anything other than `operator`, and both call `require_operator(lease.session_id)` before a write. HTTP adds the live local opt-in check on top. Depth limits and `DELEGATE_BLOCKED_TOOLS` stay inside `_dispatch_delegate_task`.
4. **Prompt-carried lease on stock T3.** The carriage stock T3 allows without a fork is one leading marker line on `launchThread` and on a turn-starting `dispatch_message`, and only for `LEASE_AWARE_INSTANCE_IDS` on an opted-in local host. `steer_active` carries no marker. The ACP shim strips the marker before the child prompt and proxies through that ACP session's secret path. If a build persists the marker into the thread record, the blast radius is one turn, one `host_id`, one `session_id`, one `caller_kind`, and only while `finally` has not run. It does not include the host Bearer. Operator-only tools still check `caller_kind`. The shim and the extension must not echo the lease in tool results or errors, and they must not log the path secret, the Bearer, or the lease. Hermes does not fork T3 to add a hidden channel.
5. **Remote-peer isolation.** Default `allow_session_leases: false`. Non-local tokens ignore a forced flag. `tools/list` and session `tools/call` re-check live `is_local_t3_target` and ignore a hand-edited `local: true` when the live host is non-local or unknown. `projects.db` and tracked folders stay on the existing local-target rule (`T3HostConfig.local`); this chunk does not start shipping them to remote peers. Session tools are absent from remote `tools/list`.
6. **Secret redaction.** `HERMES_REDACT_SECRETS` stays set on the stdio server. Question resolve/withdraw restrict `source` to `{"chat", "ui", "cli", "tool"}` and refuse secret-pattern strings on every string parameter (capture remains the deferred `clarify` path). Errors return a structured tool error and do not include the lease, the Bearer, the path secret, or environment dumps. Memory approval and intercom `ask` do not block past their contracts above, so a hung human wait cannot pin the turn coroutine.
7. **`session_search` read scope.** Discovery, browse, and scroll (`around_message_id`) are a profile-scoped cross-session read of non-hidden sessions in the lease profile, including when `caller_kind` is `subagent` or `oneshot`. The client `profile` argument is stripped. The client `session_id` is a scroll target only together with `around_message_id`. Neither field changes caller identity. Hidden sessions stay excluded. The tool does not write.

## Persistence

**Ephemeral (dies with the process, the turn, or both):**

- The lease table, including captured `contextvars` and the agent weakref.
- The UDS inode and the MCP subprocess's in-memory copy of the current lease.
- The turn-scoped slot on the agent.
- The per-turn HTTP header and the in-memory marker token in the shim or extension. A copy that stock T3 stored in thread text is not a Hermes credential store; revoke makes it inert. Hermes does not write the lease into `state.db`. The ACP path secret dies with that ACP session.

**Durable, unchanged stores (no new schema in this chunk):**

- `state.db` — session rows and the existing session FTS5 index that `session_search` reads. **Zero `state.db` schema migration.**
- Session-question store — `session_question_*` read and write the existing rows.
- Intercom store — `list` / `send` / `ask` / `reply` use the existing mail records and `scope.py`.
- `MEMORY.md` and `USER.md` — profile files, existing `fcntl` locks, existing staged write approval. `SOUL.md` and session-role instructions are read by `session_context` and written only through the existing role tool under `require_operator`.

**Durable configuration:**

- `hermes-tools-tokens.json`, mode `0600`, parent directory `0700`. Gains `allow_session_leases`, `session_allowed_tools`, and the local marker. Still managed by `hermes t3 tools-token`. Not committed, not logged.

Kanban's existing env-scoped DB path is untouched and stays on the stdio server's current gate.

## Worker rules

- **Who.** After this HLD is accepted, Trial (`poc/`) answers the Open questions. The LLD locks against that evidence. Builders then implement on isolated item branches cut from `integrate/delegated-mcp-tools`, against the accepted LLD, one item at a time.
- **Design Gate before Build.** An operator accepts the LLD at Design Gate before any item branch lands production code. Trial code stays under `poc/` and is not the production patch.
- **Independent review before land.** A reviewer who did not write the item does code review and security review and returns an accept before the item lands. Review covers the lease check, the stdio env channel, HTTP opt-in, secret redaction, and the delegated epilogue.
- **No unrequested caps or gates.** Do not add rate limits, new approval prompts, feature flags, or quotas beyond `allow_session_leases` and `session_allowed_tools`. Do not raise the 60s HTTP cap. Do not wrap session tools in a second human approval besides the memory tool's existing `stage_write`.
- **Public-repo hygiene.** This fork is public. Items, docs, tests, fixtures, and comments contain no private hostnames, no private or mesh addresses (document with `127.0.0.1`, `192.0.2.0/24`, or `YOUR_VPN_IP`), no home paths under a real user (use `<HERMES_HOME>` and `<USER_HOME>`), no internal tracker ids, and no personal email addresses or operator names.

Invariants builders do not bypass:

- Model-supplied `session_id`, `sender`, `caller_kind`, `host_id`, `profile`, `project`, and `cwd` do not authorize, except the documented targets (`intercom.to`, `intercom.profile`, `session_role` `set` / `clear` `session_id`, `session_role` `create_session` `cwd`, and `session_search` `session_id` only with `around_message_id`).
- Session-tool dispatch runs only with a live lease in the issuing process, inside that lease's `contextvars` and `hermes_home_key()`, and the lease is re-checked under the dispatch lock immediately before the body.
- Stdio credentials for this broker are the socket path and the per-child bootstrap secret in the MCP server environment, plus the turn lease over the authenticated socket (`hello_ok` / `lease_set` / `lease_clear`, unicast to the bound agent). There is no `HERMES_DELEGATED_MCP_LEASE` variable. They do not travel in the harness process environment or the prompt.
- HTTP session tools require JSON `local`, a live `is_local_t3_target` pass, opt-in, and a lease bound to that token's `host_id`. Stdio leases use `host_id="stdio"`, which `hermes t3 tools-token` refuses. Remote peers stay on the five read-only tools.
- The ACP child `mcpServers` entry has no Bearer and no lease. The loopback proxy authenticates with the per-session 256-bit path secret, rejects a non-empty `Origin`, and forwards only to `HERMES_TOOLS_URL`.
- `cronjob_manage` and `session_role` `write` / `set` / `clear` require `caller_kind=operator` and `require_operator(lease.session_id)` before the write. `create_session` may also pass when `caller_kind` is `oneshot`, `delegation_result_operator` is true for a persisted `dm` or `private` operator row, and the live re-check passes. A missing row fails closed. `delegate_task` goes through `_dispatch_delegate_task` unchanged.
- `intercom(action="ask")` returns inside the 60s cap. `memory` writes return at `stage_write`. A timed-out stdio call releases the dispatch lock.
- `resolve` / `withdraw` restrict `source` to `chat`, `ui`, `cli`, and `tool`, and refuse secret-pattern strings on every string parameter. Logs and tool errors do not print leases, Bearers, or path secrets.
- `_delegated_runtime_turn` still returns the delegated result without `finalize_turn` on success. Its nested `finally` always revokes the lease, including when the stdio notify raises and when fallback sends the turn back to the generic loop.
- The lease marker is one leading line. Non-leading occurrences are stripped and not stored. `steer_active` is not prefixed.
- No `state.db` migration. `register_delegated_runtime`, `T3HostConfig.local`, `projects.db` → `trackedFolders`, sibling-folder continuity, history handoff, Slice 1 HTTP hardening, and the existing 19 stdio tools keep working.

## Open

These three Trials ran under `poc/` on disposable profiles and loopback (`127.0.0.1`) before the LLD locked (`79/79`). Each one recorded pass/fail evidence. Production code does not import `poc/`. Where this list is shorter than the LLD, the LLD is the product rule.

1. **mcp 2.x nested schema, end to end.** Register a tool whose schema has nested object `properties`, array `items`, string `enum`, and `required`. `tools/list` from the installed mcp 2.x `MCPServer` contains those keywords intact (confirm the actual attribute, `Tool.parameters` or the SDK's schema field). A client driven the way `acp_mcp_shim.py` forwards `mcpServers`, and a live `jsonSchemaToTypeBox` path, accepts the tool and rejects an out-of-enum value. The list the client sees is the pass-through schema, not the `list` / `dict` signature synthesis.
2. **Stdio socket bridge.** Parent creates the `0700` / `0600` socket (symlink refused, owner checked) and spawns the MCP subprocess with the socket path and that child's bootstrap secret only in the MCP server environment. The harness environment does not contain them, and the turn lease is not in either environment. A session tool reaches the live parent agent while `run_turn` is blocked in the harness. A wrong bootstrap secret is rejected. `lease_set` / `lease_clear` are unicast to the bound agent. After `finally` revoke, the same token is rejected and the server has dropped its copy. A session tool that waits on the turn coroutine times out fail-closed and releases the dispatch lock instead of freezing other sessions. The same listener works in a standalone CLI process with no gateway. Platforms without peer credentials omit session tools. There is no loopback TCP substitute.
3. **Stock T3 lease carriage and delegated wakes.** On unmodified T3, `plugins/t3-provider/` sends a distinct lease as one leading marker on `launchThread` and on a later turn-starting `dispatch_message` (not on `steer_active`), and `turn_id` on the lease is the loop's `turn_id` (the `del turn_id` path is gone). The shim strips that marker before the child prompt and proxies through the per-session secret path. The child `mcpServers` entry has no Bearer. Two concurrent Hermes sessions sharing one opted-in local host token cannot use each other's lease: todos, FTS, and questions stay in the issuing session. A remote token's `tools/list` is the five read-only tools, and a session `tools/call` is rejected even if the JSON flag or `local: true` was hand-set against a non-local live host. A delegated turn that uses `intercom(action="ask")` either returns the reply inside the budget or returns pending and then delivers the reply through the epilogue's `post_llm_call`. A `delegate_task` child completion wakes the parent both when it finishes during `run_turn` and when it finishes as the turn returns. After `finally`, the old lease is rejected. The LLD states the stock-T3 blast radius from that evidence: a retained marker is a dead token after revoke and does not contain the host Bearer.

## Risks & Mitigations

- **Stock T3 thread text can retain a marker.** Mitigation: 256-bit token, turn `finally` revoke, host binding, Bearer stays out of the marker and out of the child `mcpServers` entry, operator tools still check `caller_kind` and `require_operator`, shim and extension strip the marker and do not echo the token. No T3 fork.
- **Delegated turns skip `finalize_turn`, so intercom and delegate wakes disappear.** Mitigation: the envelope in `_delegated_runtime_turn` is mandatory for every registered runtime, and the T3 runtime forwards `turn_id` plus the lease marker on the two turn-starting texts. Full `finalize_turn` stays off the success path. The nested `finally` still revokes.
- **Long-lived stdio server cannot rotate spawn env.** Mitigation: spawn env carries the socket path and the per-child bootstrap secret only. There is no `HERMES_DELEGATED_MCP_LEASE` variable. The parent unicasts each turn's lease over the bound socket and revoke clears it.
- **Bridge deadlock against the turn coroutine.** Mitigation: demux thread does not run bodies, per-agent bounded worker, cancelable 60s wait that releases `_delegated_mcp_dispatch_lock`, `ask` budget under 60s off the turn coroutine, `stage_write` returns immediately. Trial 2 is the proof.
- **Hand-edited remote token opts into session tools.** Mitigation: `tools/list` and session `tools/call` re-check live `is_local_t3_target`. A hand-edited `local: true` does not opt in a non-local or unknown host. `hermes t3 tools-token` is the supported writer, refuses the flag for a remote host, and refuses host id `stdio`.
- **Schema fix lands in the server and dies in `jsonSchemaToTypeBox`.** Mitigation: Trial 1 includes the extension's `enum` branch and a live client call, not only a Python `tools/list` dump.
- **Lease table assumed shared across processes.** Mitigation: session HTTP and the UDS listener run in the parent agent process. A standalone HTTP process serves only the five read-only tools. No lease row is written to SQLite to "make multi-worker work."
