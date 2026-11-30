# Comparables — Session-scoped Hermes tools for delegated runtimes

How others attach per-session MCP tools to a harness that keeps its own prompt, and how Hermes already leases a live turn. Written before locking HLD shape.

- Slug: `delegated-mcp-tools`
- Brief / options map: confirmed chunk brief in private project records
- Date: `2026-11-30`

## Examples

### 1. Model Context Protocol (MCP) 2025-11-25 — Authorization, Transports, and Security Best Practices

- **Who / what:** The Model Context Protocol specification and its security tutorial for revision `2025-11-25` ([Authorization](https://modelcontextprotocol.io/specification/2025-11-25/basic/authorization), [Transports](https://modelcontextprotocol.io/specification/2025-11-25/basic/transports), [Security best practices](https://modelcontextprotocol.io/docs/2025-11-25/tutorials/security/security_best_practices)).
- **What they did:** Split credential carriage by transport. A stdio server is a subprocess the client spawns; its credentials belong in that process's environment, and the protocol stream stays on stdin/stdout (logs on stderr). Streamable HTTP authenticates every request with a Bearer token and treats the MCP session id (`Mcp-Session-Id`) as a transport handle, not as a login. The security guidance says implementations must not authenticate with a session id, must bind a session id to the authenticated principal (the `<principal>:<session_id>` form), and must check `Origin` and `Host` so a browser page cannot use a local or private HTTP listener as a confused deputy.
- **Steal:**
  - Stdio credentials travel only in the MCP server process environment. HTTP credentials travel as a per-request Bearer token.
  - Hermes `session_id`, the MCP session id, and T3's thread id are routing fields. Caller identity is the authenticated host token plus a server-issued turn lease.
  - Keep the existing Streamable HTTP `Origin` / `Host` checks. Bind any new local listener so it is not a network service.
- **Won't copy:**
  - Standing up an OAuth 2.1 authorization server for this chunk. Local and opted-in hosts already use a per-host Bearer in a `0600` token file. Session tools add a second, turn-scoped factor. They do not replace that file with an OAuth dance.
  - Treating "the client sent a session id" as the bind. The server writes the principal into the lease at issue time.

### 2. Agent Client Protocol (ACP) v2 — `session/new` `mcpServers`

- **Who / what:** The Agent Client Protocol v2 session-setup method ([session setup](https://agentclientprotocol.com/protocol/v2/session-setup)). This is the same attachment point the prior T3 provider slice already uses from `plugins/t3-provider/assets/acp_mcp_shim.py`.
- **What they did:** `session/new` (and the load/resume siblings) takes an `mcpServers` list. A stdio entry is `command` / `args` / `env`. An HTTP entry is a URL plus `headers`. The spec treats `env` and `headers` as credentials: clients keep them out of the model context, out of logs, and out of persisted session history. The harness still owns its system prompt and its native tools. MCP servers are extra capabilities attached beside that prompt, not a replacement for it.
- **Steal:**
  - The credential channels this chunk is allowed to use: Codex's per-server `env` overlay today, ACP `mcpServers[].env` / `headers` when Track 2 adds a direct delegated ACP runtime.
  - The ACP boundary: `codex_app_server`, T3's harnesses, and any later ACP runtime keep their own system prompt and their own file/shell tools. Hermes does not inject `SOUL.md` or a Hermes system prompt into the harness. Identity context is available only when the harness calls `session_context`.
- **Won't copy:**
  - Putting the turn lease in `session/new` headers and leaving it there for the life of the ACP session. Those headers are fixed at session setup. This chunk's lease is per turn and dies in `finally`.
  - Building the Track 2 direct ACP runtime here. Track 1 only has to leave a broker and a credential channel that Track 2 can reuse.

### 3. OWASP MCP Security Cheat Sheet

- **Who / what:** OWASP Cheat Sheet Series, [MCP Security Cheat Sheet](https://cheatsheetseries.owasp.org/cheatsheets/MCP_Security_Cheat_Sheet.html).
- **What they did:** Collects deployment rules for MCP servers that hold real authority: authorize every request, bind sessions with cryptographic non-deterministic identifiers, cap per-session rate, concurrency, and timeouts, store credential files with OS permissions (`0600`) rather than in config that gets copied around, and validate `Host` and `Origin` on HTTP listeners.
- **Steal:**
  - Per-request authorization for session tools: opted-in host Bearer and the active turn lease, checked together on every `tools/call`.
  - A 256-bit `secrets.token_urlsafe(32)` lease, generated fresh per turn, never derived from `session_id` or `turn_id`.
  - The existing `hermes-tools-tokens.json` mode `0600` (directory `0700`) and the existing HTTP `Host` / `Origin` checks.
  - The existing 60s HTTP request cap as the timeout control `intercom(action="ask")` has to finish inside.
- **Won't copy:**
  - A new rate limiter, concurrency quota, or approval gate. The operator did not ask for one. Privilege rules in the HLD (lease binding, `caller_kind`, local opt-in) are the authorization model, not an extra product cap.
  - OS keychain integration. The `0600` token file and in-memory leases are the stores this chunk uses.

### 4. Hermes turn lease and MCP-server-only env

- **Who / what:** In-tree patterns: `agent/side_question_lease.py` (`issue_side_question_token`, `_Lease`, `_purge_locked`, `is_unattended_turn`) and `agent/transports/codex_app_server.py` lines 124–125.
- **What they did:** Side questions already lease a live turn without handing the plugin a raw agent pointer. `issue_side_question_token` stores `weakref.ref(agent)`, `contextvars.copy_context()`, and `hermes_home_key()` under `secrets.token_urlsafe(24)`, purges that agent's previous leases when a new turn starts, and refuses redemption when the parent is gone, the profile home does not match, or `_current_turn_id` has moved on. Unattended turns (cron, `_delegate_depth > 0`, persistence-detached forks) get no token. Separately, the Codex app-server spawn passes Kanban worker scope only through `-c mcp_servers.hermes-tools.env.<key>=...`, so the MCP server process receives it and the harness shell environment does not.
- **Steal:**
  - The lease shape: opaque token, weakref to the live `AIAgent`, captured `contextvars`, `hermes_home_key()` profile isolation, purge on the agent's next turn, fail closed when the parent or the turn is gone.
  - Tool dispatch on a worker thread via `context.copy().run(...)`, because a captured `Context` cannot be entered on two threads.
  - The `-c mcp_servers.hermes-tools.env.*` channel (`HERMES_TOOLS_MCP_SERVER_NAME`) as the only Codex-side place a credential may be injected. Standalone CLI spawn sets the same variables on the MCP subprocess environment directly.
- **Won't copy:**
  - One-shot pop (`take_lease` deletes the token on first redeem). A delegated turn makes many `tools/call`s against one lease. Revoke happens in `finally` at turn end.
  - `token_urlsafe(24)` and `LEASE_TTL_SECONDS = 60`. Session leases are `token_urlsafe(32)` (256 bits) and live for the turn, including a long coding turn. Sixty seconds remains the HTTP and `ask` budget, not the lease lifetime.
  - Copying the system prompt, tool list, and transcript into the lease (`SideQuestionCapture`). The MCP lease stores bindings only: agent weakref, context, profile, `project` / `cwd`, `caller_kind`, `host_id`, `session_id`, `turn_id`.
  - `is_unattended_turn` as a reason to issue nothing. Subagents need `delegate_task`, `todo_list`, and `intercom`. The broker records `caller_kind` and the operator-only tools refuse.
