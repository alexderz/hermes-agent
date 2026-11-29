# Comparables

Slug: `t3-two-way-sync`
Date: 2026-11-29
Related: [hld.md](hld.md)

Slice 1 mirrors a T3 thread the operator already launched from Hermes into that same Hermes session. Four existing paths were weighed. Each one below says what we steal and what we will not copy. Line numbers are from this checkout. Anything not read here is marked unverified.

## 1. Codex app-server projection inside a Hermes turn

Repo: <https://github.com/NousResearch/hermes-agent>
Checkout: `agent/codex_runtime.py:794-798` (`run_codex_app_server_turn`).

A Hermes turn hands work to the Codex app-server subprocess and projects the subprocess events into the in-memory message list for that turn. The comment at `agent/codex_runtime.py:796-798` is the rule that matters: the user message is already in `messages`, so the projection must not append it again.

**What we steal.** Project an external harness into Hermes rows, and refuse a second copy of a user message this process already stored. The T3 mirror uses the same idea with a durable key: `platform_message_id` of `t3:<T3 message id>`, plus the origin ledger of message ids Hermes minted (`plugins/t3-provider/rpc_client.py:941`, `plugins/t3-provider/rpc_client.py:1027`).

**What we will not copy.** The Codex projection lives only for the duration of the Hermes turn. An idle Hermes session stays blind, which is the gap Slice 1 closes. Tool items folded into that projection stay out of Slice 1 (decision D4). The mirror appends through `SessionStore.append_to_transcript` (`gateway/session_transcript.py:160`), not by pushing onto the in-memory turn list.

## 2. T3 thread subscription, projection read, and peer relay

Repo: <https://github.com/pingdotgg/t3code>
Checkout (client only): `plugins/t3-provider/rpc_client.py`.

`orchestration.subscribeThread` takes only `{threadId}` (`plugins/t3-provider/rpc_client.py:1036-1038`). `orchestration.getThreadProjection` returns the projection on demand (`plugins/t3-provider/rpc_client.py:1040-1043`). Whether the `subscribeThread` snapshot includes `messages[]` is **unverified**: the projector's snapshot handler reads sequence, `thread.tags`, `runs`, and `turnItems` (`plugins/t3-provider/projector.py:419-429`), not `messages[]`. Each `messages[]` row on the projection the study recorded is `{id, role, runId, text, createdAt}` and has no sequence. `message.dispatch` writes `createdBy="user"` and `creationSource="web"` itself (`plugins/t3-provider/rpc_client.py:1028-1029`), so those two fields cannot separate authors. Peer access already exists on the same client: `peerLinks.list` and `peerLinks.pairClient` (`plugins/t3-provider/rpc_client.py:1045-1081`), and `peerLinks.subscribeThread` as a read-only relay (`plugins/t3-provider/rpc_client.py:1163-1171`). The client keeps streams by request id (`plugins/t3-provider/rpc_client.py:746-759`), so one socket holding more than one `subscribeThread` looks capable. Whether the server keeps many of those subscriptions healthy is **unverified**. T3 server files (peer relay, ACP session runtime) are not in this checkout and are unverified.

**What we steal.** Treat a stream item as a wake, and read `messages[]` from `getThreadProjection` for catch-up. Stay on the socket a Hermes turn already opens. If that direct socket is down, fall back to the existing peer link on a peer host. Keep tokens in the existing `0600` store. Do not add a credential path.

**What we will not copy.** No fork of T3, and no edit of T3 `hiddenThreadTags`. The peer relay is a read fallback, not the writer into Hermes, and not the primary path while `pairClient` works. The snapshot is not the catch-up source while its `messages[]` is unverified. `createdBy` and `creationSource` are not an author check. The only durable run id a Hermes turn records today is the single `run_id` `finalize_turn` returns (`plugins/t3-provider/projector.py:929`), copied as `t3_run_id` (`plugins/t3-provider/runtime.py:1007`). Trial 2 defines the skip set. A steer may reuse the live run.

## 3. Hermes as an ACP agent

Protocol: <https://agentclientprotocol.com>
Reference repo: <https://github.com/zed-industries/agent-client-protocol>
Checkout: `acp_adapter/entry.py`, `acp_adapter/server.py` (`hermes acp`, `session/new`).

This adapter exposes Hermes as an Agent Client Protocol agent. A client that did not generate the tokens still renders session updates. The transcript stays in Hermes. That is the opposite direction from Slice 1, where Hermes is the viewer of a thread T3 already owns. Whether T3 launches Hermes through an ACP registry is unverified in this checkout. The adapter files were not re-opened for this revision; the direction above is unverified against a fresh read of those two files.

**What we steal.** A viewer that did not submit the turn can still render the stored result, and the session id stays with the process that owns the transcript. Slice 1 publishes `message.start`, then `message.complete` carrying `persisted_turn`, for an already-bound Hermes session, on the session id the row was written to. It does not mint a new Hermes session per T3 thread.

**What we will not copy.** The mirror does not sit behind an extra ACP hop. Slice 1 does not create Hermes sessions for threads that were started in T3. That adoption is Slice 2.

## 4. Gateway automation admission, as a card, not as the receipt

Checkout: `gateway/session_automation.py:400-410` (`admission_display`, the automation-card precedent), `gateway/session_automation.py:659-719` (`check_local_automation` / `admit_automation`), `gateway/run_turn_runner.py:97-113` (`_persisted_turn`, which builds `message.complete.persisted_turn`), `gateway/session_events.py:75` (`SessionEvents.publish`), `apps/desktop/src/app/chat/transcript-receipt-turns.ts:14-20` (the desktop drops the live copy when the page holds the receipt's row range).

Admission checks a principal, a route, and a `local_automation_v1` descriptor, then the drain runs a real agent turn and spends a model call. `admission_display` (`gateway/session_automation.py:400-410`) builds a `message.start` card for an automation descriptor and returns `{}` for every other payload. Its viewer is a CLI waiting while that admission still runs a turn. The receipt a finished gateway turn attaches to `message.complete` is `_persisted_turn` (`gateway/run_turn_runner.py:97-113`). The desktop treats that receipt as one prompt plus that turn's stored rows (`apps/desktop/src/app/chat/transcript-receipt-turns.ts:14-16`) and drops the live copy once the stored page holds `row_ids` (`apps/desktop/src/app/chat/transcript-receipt-turns.ts:14-20`).

**What we steal.** That receipt shape, and the rule that the stored page replaces the live copy. For an idle bound session the seam publishes `message.start`, then `message.complete` with a `persisted_turn` built from the row ids `append_to_transcript` returns, on the session id the write landed on, and `session.info` with `running: false`. One ingest call is one T3 turn, so the receipt stays one prompt plus its rows. No `message.delta`. Trial 1 measures whether both rows appear in an open Webapp without a reload and without a duplicate.

**What we will not copy.** The mirror does not admit a turn, does not take the execution lease, and does not spend a model call to re-answer a turn T3 already finished. It does not use `admission_display` as the receipt. `publish_execution` (`gateway/session_authority.py:1110-1127`) drops frames unless the executing generation matches, so the seam does not use it.

## Rejected mechanisms (not separate products)

These were weighed because they already exist on `PluginContext`, and none of them can write another session's transcript:

- `ctx.spawn_task` (`hermes_cli/plugins_context.py:245-255`) is cancelled on plugin unload. It can start work at `register()`, and the next gateway start runs `register()` again. It is not the writer, and it is not a substitute for catch-up. It also does not run when `executing` clears.
- `ctx.register_idle_task` has a one-hour floor and runs only when the gateway is idle (`hermes_cli/plugins_idle_tasks.py:40`). A live mirror cannot wait an hour.
- `ctx.post_message` posts only into the calling session (`hermes_cli/plugins_context.py:500-502`).
- `append_messages_batch` on the worker facade (`agent/runtime_session_store.py:361-370`) is not the gateway writer. The seam calls `SessionStore.append_to_transcript` (`gateway/session_transcript.py:160`) so compression reroute, the retry queue, and spooling stay in one place.
