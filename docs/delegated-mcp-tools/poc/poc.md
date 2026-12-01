# PoC — Delegated MCP tools: nested schema, stdio bridge, HTTP turn lease

- Date: `2026-11-30`
- HLD: [../hld.md](../hld.md)
- Ticket: `n/a — tracked in external project tracker`

## Question

Before locking the Low-Level Design for delegated MCP tools, three open questions needed a disposable proof:

1. **Nested JSON Schema on mcp 2.x.** Can `session_question_register`, `memory`, and `intercom` keep nested `properties`, `items`, `enum`, and `required` on `tools/list`, accept a valid nested `tools/call`, and reject missing-required and out-of-enum payloads as `ToolError`, with the schema passed through as `Tool.parameters` rather than rebuilt by `Tool.from_function`? Does an updated `jsonSchemaToTypeBox` keep `enum` (and optional integers) when the legacy converter drops `enum`?
2. **Stdio child over a Unix socket.** Can a parent-owned `0700` directory and `0600` socket, a 256-bit bootstrap secret present only in the MCP child environment, and `SO_PEERCRED` identify the child; can a bridge thread install turn `contextvars` while a turn coroutine is blocked; and can `finally` revoke that turn so a stale lease fails closed on the same long-lived child, with no gateway process?
3. **Opt-in HTTP turn leases and an ACP shim.** On real `127.0.0.1` Streamable HTTP, does an opted-in local host token expose Slice 1 plus session tools only when `Authorization` and a host-bound `X-Hermes-Turn-Lease` are both valid, while a remote token stays on the five Slice 1 tools even if `allow_session_leases` is hand-edited true? Can two sessions share one local bearer and stay isolated by distinct turn leases? Can a per-process loopback proxy carry the bearer and the turn lease for an unmodified child after `session/new` is rewritten and the `session/prompt` marker is stripped? Do `memory` `stage_write`, bounded `intercom(action="ask")`, `caller_kind=subagent` refusals, and a delegated epilogue that calls `post_llm_call` match the semantics the LLD has to specify?

## Setup

- Commands, from the repo root, with Hermes Python 3.14 (`mcp` 2.x, `uvicorn`, `starlette`, `jsonschema`). Trial 1 also runs `node` with no npm packages:

```bash
<HERMES_PYTHON> docs/delegated-mcp-tools/poc/trial_1_nested_schema.py
<HERMES_PYTHON> docs/delegated-mcp-tools/poc/trial_2_stdio_uds_bridge.py
<HERMES_PYTHON> docs/delegated-mcp-tools/poc/trial_3_http_lease_and_shim.py
```

- Trial 3 binds Streamable HTTP to `127.0.0.1` on an ephemeral port. The token file is mode `0600` inside a temporary `<HERMES_HOME>` of mode `0700`. The ACP side is an in-process shim and a per-process loopback HTTP proxy. No stock T3 Code process was launched.
- Each script removes its scratch directory, socket, and token file in `finally`. Exit 0 means every assertion passed.
- Observed totals: trial 1 `21/21`, trial 2 `21/21`, trial 3 `37/37` (`79/79`, each `EXIT=0`).

## Evidence

### 1. Nested schema pass-through — 21/21, exit 0

`<HERMES_PYTHON> docs/delegated-mcp-tools/poc/trial_1_nested_schema.py`

```text
INFO mcp_dist=2.3.0
PASS tools/list returns the three fixtures
PASS session_question_register inputSchema equals the Hermes schema object
PASS session_question_register properties items enum required intact
PASS memory inputSchema equals the Hermes schema object
PASS memory properties items enum required intact
PASS intercom inputSchema equals the Hermes schema object
PASS intercom properties items enum required intact
PASS session_question_register accepts a nested payload
PASS memory accepts nested operations
PASS intercom accepts an in-enum action
PASS session_question_register missing questions is ToolError
PASS session_question_register out-of-enum secret_kind is ToolError
PASS session_question_register item missing question is ToolError
PASS memory missing required is ToolError
PASS memory nested out-of-enum action is ToolError
PASS intercom missing action is ToolError
PASS intercom out-of-enum action is ToolError
PASS Tool.from_function flat list signature drops nested keywords
PASS registered tools keep the raw schema object rather than a from_function rebuild
PASS jsonSchemaToTypeBox enum update against tools/list schemas
PASS node jsonSchemaToTypeBox legacy path drops enum
INFO mechanism=Tool.parameters passed through list_tools inputSchema; FuncMetadata.validate_arguments uses the raw JSON Schema; ValidationError maps to ToolError
INFO mcp_module=mcp
RESULT pass=21 fail=0 total=21
```

`mcp` 2.3.0 `tools/list` returned `inputSchema` equal to the Hermes schema object for all three fixtures, including nested `properties`, `items`, `enum`, and `required`. Valid nested calls succeeded. Missing-required and out-of-enum calls raised `ToolError`. A `Tool.from_function` flat list signature dropped the nested keywords; the registered tools kept the raw schema object. The Node harness accepted an `enum`-aware `jsonSchemaToTypeBox` against those `tools/list` schemas. The legacy converter dropped `enum`. Optional `intercom.timeout` stayed an optional integer under the updated converter.

### 2. Stdio Unix-socket bridge — 21/21, exit 0

`<HERMES_PYTHON> docs/delegated-mcp-tools/poc/trial_2_stdio_uds_bridge.py`

```text
PASS socket directory mode is 0700
PASS socket inode mode is 0600
PASS bootstrap secret is 256-bit
PASS listener has no gateway
PASS wrong bootstrap secret is refused
PASS parent process env has neither socket path nor bootstrap secret
PASS sibling harness shell env has neither socket path nor bootstrap secret
PASS MCP child env receives socket path and bootstrap secret
PASS SO_PEERCRED uid matches this process
PASS SO_PEERCRED mismatch fails closed
PASS turn 1 lease pushed while the turn coroutine is blocked
PASS session tool ran on the bridge thread inside the captured context
PASS model session_id spoof is ignored
PASS turn contextvars do not leak onto the driver
PASS turn 1 lease token is 256-bit
PASS turn 1 finally cleared the child in-memory lease
PASS stale turn 1 lease replay fails closed
PASS turn 2 new lease works on the same long-lived child
PASS turn 2 finally revoked its own lease
PASS standalone listener served both turns with no gateway
INFO bootstrap_sha256_8=<8 hex chars> gateway=none child_reused=true
PASS temp dir and socket removed
RESULT pass=21 fail=0 total=21
```

The socket directory was `0700` and the socket inode was `0600`. The bootstrap secret was 256-bit and was present only in the MCP child environment (`HERMES_DELEGATED_MCP_SOCKET` and `HERMES_DELEGATED_MCP_BOOTSTRAP`). The parent and the simulated harness shell had neither. A wrong bootstrap secret was refused. `SO_PEERCRED` matched this process uid, and a mismatched uid failed closed. Turn 1’s lease was pushed while the turn coroutine was blocked. The session tool ran on the bridge thread inside the captured `contextvars` (`session`, project, cwd). A model `session_id` spoof was ignored, and those context vars did not leak onto the driver. Turn 1 `finally` cleared the child copy; replaying that lease failed closed. Turn 2 issued a new 256-bit lease on the same long-lived child and revoked it in `finally`. The listener served both turns with `gateway=none` and `child_reused=true`. The temporary directory and socket were removed. The `bootstrap_sha256_8` prefix is a fresh 8 hex chars on each run; the passing runs printed that INFO shape with `gateway=none child_reused=true`.

### 3. HTTP turn lease and ACP shim — 37/37, exit 0

`<HERMES_PYTHON> docs/delegated-mcp-tools/poc/trial_3_http_lease_and_shim.py`

```text
PASS memory stage_write returns a pending record without blocking
PASS memory tool stages writes through stage_write
PASS adapter ask budget stays under 60s when stock default is 600
PASS adapter ask budget stays under 60s when stock max is 3600
PASS stock intercom ask waits inside replies.ask
PASS real session_role mutation refuses a subagent caller
PASS current delegated turn returns the delegated result and does not call finalize_turn
INFO delegated_turn_calls_post_llm_call=false delegated_turn_calls_finalize_turn=false
PASS delegated epilogue invokes post_llm_call and does not call finalize_turn
PASS finalize_turn spy was not used
PASS token directory mode is 0700
PASS token file mode is 0600
PASS remote token keeps a hand-edited allow_session_leases flag
PASS local and remote bearers are distinct 256-bit tokens
PASS streamable HTTP server is listening on loopback
PASS missing bearer is rejected
PASS unknown bearer is rejected
PASS opted-in local token lists Slice 1 plus session tools
PASS remote token lists only the five Slice 1 tools
PASS Slice 1 call needs the bearer and not a turn lease
PASS session call without a turn lease fails closed
PASS remote session call fails closed even with a forced flag and a lease
PASS shared local bearer gets two distinct 256-bit turn leases
PASS concurrent todo calls overlapped
PASS alpha lease stays on alpha session project cwd and todos
PASS beta lease stays on beta session project cwd and todos
PASS lease bound to another host fails closed
PASS caller_kind subagent is refused for session_role mutation and cronjob_manage
PASS HTTP memory write returns at stage_write for the lease session
PASS HTTP intercom ask returns a pending receipt under a 60s budget
PASS per-process loopback proxy is listening
PASS shim rewrites session/new hermes-tools onto the loopback proxy
PASS shim strips the lease marker before the child prompt
PASS proxy injects bearer and turn lease for the child MCP call
PASS proxy has no lease after session/prompt returns
PASS post-finally replay of revoked leases fails closed
PASS a live sibling lease still resolves only its own session
INFO carriage=session/prompt marker stripped before the child; loopback proxy injects Authorization bearer and X-Hermes-Turn-Lease
INFO protocol=2026-07-28 ask_cap_seconds=59
PASS temp home and token file removed
RESULT pass=37 fail=0 total=37
```

Streamable HTTP listened on `127.0.0.1`. The token directory was `0700` and the token file was `0600`, both removed before exit. Local and remote bearers were distinct 256-bit tokens. A missing bearer and an unknown bearer were rejected. The opted-in local token (`local: true`, `allow_session_leases: true`) listed Slice 1 plus the session tools. The remote token kept a hand-edited `allow_session_leases: true` and still listed only the five Slice 1 tools (`skills_list`, `skill_view`, `web_search`, `web_extract`, `vision_analyze`); a remote session call failed closed. A Slice 1 call needed the bearer and did not need a turn lease. A session call without a turn lease failed closed.

One local bearer issued two distinct 256-bit turn leases for `sess-alpha` and `sess-beta`. Concurrent `todo_list` calls overlapped, and each lease stayed on its own session, project, cwd, and todos. A lease bound to another host failed closed. After `finally` revoked a lease, replay failed closed, and the live sibling lease still resolved only its own session.

`memory` `stage_write` returned a pending record without blocking, and the HTTP memory write returned at `stage_write` for the lease’s session. Stock `intercom` `ask` waits inside `replies.ask` (default 600s, max 3600s). The adapter budget stayed under 60s in both cases and returned a pending receipt; the run recorded `ask_cap_seconds=59` and protocol `2026-07-28`. `caller_kind=subagent` was refused for `session_role` mutation and for `cronjob_manage`, and the real `session_role` mutation path refused a subagent caller.

The current delegated turn returns the delegated result with `delegated_turn_calls_post_llm_call=false` and `delegated_turn_calls_finalize_turn=false`. The trial epilogue invoked `post_llm_call` and did not call `finalize_turn`.

The per-process loopback proxy was listening. The shim rewrote `session/new` so `hermes-tools` pointed at that proxy, stripped the `<!-- hermes-turn-lease:v1:... -->` marker before the child prompt (the child prompt contained no lease string), injected `Authorization: Bearer` and `X-Hermes-Turn-Lease` on the child MCP call, and held no lease after `session/prompt` returned. Carriage recorded by the run: `session/prompt marker stripped before the child; loopback proxy injects Authorization bearer and X-Hermes-Turn-Lease`.

## Conclusion

**PROCEED TO SPEC (LLD).** All three questions are retired at `79/79` assertions, each script `EXIT=0`.

Lock these mechanisms:

- **Schema.** On mcp 2.3.0, pass the Hermes JSON Schema through as `Tool.parameters`. `list_tools` copies that object to `inputSchema`. Validate with `FuncMetadata.validate_arguments` against the raw JSON Schema. `ValidationError` maps to `ToolError`. `Tool.from_function` on a flat signature drops nested keywords, so the three fixtures stay off that builder. `jsonSchemaToTypeBox` handles `enum` before the plain string branch (`Type.Union` of `Type.Literal`, or `Type.String({ enum })`), recurses into object properties and array items, and wraps non-required fields in `Type.Optional` (so optional `timeout` stays an optional integer). The legacy converter drops `enum`.
- **Stdio bridge.** Parent-owned `0700` directory, `0600` socket, 256-bit bootstrap only in the MCP child environment, `SO_PEERCRED` uid check, newline-framed bridge thread named for the delegated MCP bridge, turn `contextvars` installed while the turn coroutine is blocked, model `session_id` ignored, `finally` revokes the in-memory lease, stale replay fails closed, and one long-lived child serves the next turn. No gateway process.
- **HTTP lease.** Session tools appear only for an opted-in local host token. A remote token stays on the five Slice 1 tools even when `allow_session_leases` is forced true, and its session calls fail closed. A session `tools/call` needs both a valid bearer and a live `X-Hermes-Turn-Lease` bound to that host. Concurrent sessions may share one local bearer; isolation is the distinct 256-bit turn lease (session, project, cwd, todos). Revoke in `finally`. A sibling’s live lease remains valid and still names only its own session.
- **ACP carriage.** Simulate stock `session/new` and `session/prompt` in front of the child. Rewrite `hermes-tools` in `session/new` onto a per-process `127.0.0.1` loopback proxy. Put the turn lease in the `session/prompt` marker `<!-- hermes-turn-lease:v1:<token> -->`, extract it in the shim, and strip it so the child prompt contains no lease string. The proxy adds `Authorization: Bearer` and `X-Hermes-Turn-Lease`. Drop the in-memory lease when the `session/prompt` response returns.
- **Turn semantics the LLD adds around current code.** `stage_write` is the non-blocking memory write. The MCP `intercom(action="ask")` adapter caps the budget at 59 seconds and returns a pending receipt; stock `replies.ask` still waits up to its default 600s and max 3600s. `caller_kind=subagent` is refused on `session_role` mutation and `cronjob_manage` before the tool body. The current delegated turn calls neither `post_llm_call` nor `finalize_turn`. The delegated epilogue calls `post_llm_call` and does not call `finalize_turn`.

## What we will not treat as product

- Everything under `docs/delegated-mcp-tools/poc/` is a frozen disposable proof. It is not a library, not a patch, and not something product code imports. Build re-implements the LLD in product paths.
- The Node `jsonSchemaToTypeBox` program ran inside the trial via `node -e`. The product TypeScript extension was not modified.
- The ACP shim handled simulated `session/new` and `session/prompt` messages and a local proxy. Stock T3 Code was not started, and this trial does not prove a live `launchThread` or `dispatch_message` path.
- The delegated epilogue is a prototype inside the trial. `agent/conversation_loop.py` was not edited. The recorded gap is `delegated_turn_calls_post_llm_call=false` and `delegated_turn_calls_finalize_turn=false`.
- The sub-60s `intercom` ask receipt is the trial adapter. Stock `replies.ask` still blocks for the stock timeout. The trial did not call that blocking wait from the MCP tool.
- Bearer tokens and turn leases were checked and then discarded. This note records lengths, modes, booleans, and pass lines only.
