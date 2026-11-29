# HLD — Two-way sync for Hermes-started T3 threads (Slice 1)

- Slug: `t3-two-way-sync`
- Branch: `integrate/t3-two-way-sync` (base `a29717bd5a`)
- Plugin: `plugins/t3-provider/` plus one small generic gateway ingest seam
- Related: [comparables.md](comparables.md)
- Date: `2026-11-29`

---

## Problem

Hermes already drives a T3 Code thread for a session whose model route is `t3/...`. One Hermes turn launches or resumes that thread, subscribes while the turn runs, and projects the harness's assistant output into the Hermes transcript (`plugins/t3-provider/runtime.py:793-940`, `plugins/t3-provider/projector.py:398-415`).

Two things the operator needs are missing.

1. **The thread is hidden in T3.** A new launch applies the tag `hermes-managed` (`plugins/t3-provider/runtime.py:853-868`). Stock T3 hides threads that carry a tag listed in `hiddenThreadTags`. The operator cannot open the same thread in T3's sidebar.
2. **A turn typed in T3 never reaches Hermes.** The projector drops every chat row whose role is not `assistant` (`plugins/t3-provider/projector.py:554-559`) and never handles a `user_message` turn item (`plugins/t3-provider/projector.py:598-670`). The subscription exists only inside a Hermes turn (`plugins/t3-provider/runtime.py:793-940`). With the Hermes session idle there is no subscriber, no transcript write, and no UI event.

The operator wants to open that same thread in T3, type there, and see the prompt and the harness reply as ordinary chat rows in the Hermes session, including while the Webapp is already open.

## Goals

1. New Hermes-started threads are visible in T3's sidebar. An explicit config value restores the old hiding.
2. For a session that already has a `t3_binding`, the operator's T3-typed prompt and the harness's assistant reply are appended once to that Hermes session's transcript.
3. An open Webapp paints those rows without the operator sending another Hermes message.
4. After a gateway restart, a Hermes viewer reconnect, or a gap where T3 was unreachable, the same rows appear once. Nothing already stored is rewritten or reordered.
5. A Hermes turn that starts while a T3 run is active still steers or resumes that thread, and the mirror does not write a second copy of the rows that Hermes turn already stored.

## Non-goals

- Creating a Hermes session for a thread that was started inside T3. That is a later slice.
- Session-scoped `hermes-tools`, or any new tool surface.
- Interactive T3 threads that are not the `*-hermes` instance this binding already names.
- Any change to T3 itself, including `hiddenThreadTags` in T3 settings.
- Routing ordinary chats through T3.
- A new desktop event type, a new transcript table, or a turn-lease protocol for this path.

Tool-progress rows, a run-status row, and a new identity column are in the liaison's slice and are **D4, D5, and D6** below. They are not dropped silently.

## Users

- **The operator**, in the Hermes Webapp and in T3 on the primary host (and, for a binding whose host is a peer, in that peer's T3).
- **A Hermes session that already carries `t3_binding`.** Slice 1 mirrors only those sessions. A thread T3 created on its own stays T3-only.

## Shape

```text
Operator (Hermes Webapp)                         Operator (T3 sidebar)
        |                                                  |
        | existing viewer socket                           | types a prompt
        v                                                  v
+-------------------------------- Hermes gateway process -------------------------+
|                                                                                 |
|  [1] Bundled plugin plugins/t3-provider/                                        |
|      resident subscribeThread while the gateway is up                           |
|      reads messages[] from the snapshot / getThreadProjection                   |
|      decides which rows are T3-originated (watermark + run-id hypothesis)       |
|        |                                                                        |
|        | ctx.ingest_external_turn(session_id, rows)                             |
|        v                                                                        |
|  [2] Generic seam (new, small, no T3 types)                                     |
|      SessionStore.append_to_transcript                                          |
|      if a viewer stream exists: message.start, message.complete                 |
|      with persisted_turn, then session.info running:false                       |
|        |                                                                        |
|        v                                                                        |
|  state.db transcript for that session                                           |
+---------------------------------------------|-----------------------------------+
                                              | existing paired WebSocket
                                              v
                         Stock T3 on the primary host
                         (peer thread: existing peerLinks.pairClient,
                          or peerLinks.subscribeThread as the read fallback)
```

T3 stays the authority for what was said. Hermes's transcript stays append-only. The plugin is the only component that understands T3. The gateway seam is the only new way a plugin asks the gateway to commit rows into a session it did not itself submit.

## Central decision

**Recommendation: a small generic ingest seam (option A).** The mirror loop lives in the bundled plugin. The seam lives in the gateway and is registered as a plugin capability, on the same pattern as `delegated_runtime` (`hermes_cli/plugins_context.py:1010-1058`, `hermes_cli/plugin_capabilities.py:29-58`).

### Why the mirror cannot stay inside today's plugin API

| Seam that exists | What it actually does | Why it cannot mirror |
| --- | --- | --- |
| `ctx.spawn_task` | Schedules an asyncio task; unload cancels it (`hermes_cli/plugins_context.py:245-246`). | A task started from `register()` is the right *loop*, and gateway start runs `register()` again. The task still cannot write another session's transcript. |
| `ctx.register_idle_task` | Floor of one hour, and only after the host has been idle (`hermes_cli/plugins_idle_tasks.py:40`, `hermes_cli/plugins_idle_tasks.py:377-388`). | Cannot show a turn while it happens. |
| `ctx.post_message` | Posts into the calling session only (`hermes_cli/plugins_context.py:500-502`). | The mirror runs with no calling session. |
| `append_messages_batch` | Worker RPC facade. It never opens the gateway's SQLite store (`agent/runtime_session_store.py:1-2`, `agent/runtime_session_store.py:361-370`). | The gateway does not use it. A lease-guarded worker write is the wrong process. |
| Automation admission | Queues a real agent turn (`gateway/session_automation.py:659-675`, `gateway/session_automation.py:696-712`). The drain then runs that turn (`gateway/session_authority.py:1382-1402`). | That spends a model call to answer a reply the harness already wrote. |

`SessionStore.append_to_transcript` is the canonical writer (`gateway/session_transcript.py:160-168`). It follows compression reroutes, retries, and spools. The plugin context does not expose it.

A viewer that did not submit the turn learns of it from `message.start`, then `message.complete` carrying `persisted_turn` (row ids), and `session.info` with `running: false` (`gateway/session_events.py:75-112`, `gateway/session_automation.py:400-410`, `gateway/session_authority.py:527-533`, `gateway/session_settlement_recovery.py:89-108`). The desktop uses `persisted_turn` to drop its live copy of a turn once the stored page holds those row ids (`apps/desktop/src/app/chat/transcript-receipt-turns.ts:14-20`). No new event type is required.

`publish_execution` is the wrong publisher. It drops the frame unless the session's executing generation matches (`gateway/session_authority.py:1110-1122`). The mirror must not start an execution. It calls `SessionEvents.publish` the same way the claim's `message.start` already does (`gateway/session_authority.py:1272-1279`).

### What the seam does

One gateway function, reached only through a new `PluginContext` method (name in the LLD: `ingest_external_turn`):

1. Resolve the session on the gateway's own store. `append_to_transcript` already follows the compression reroute (`gateway/session_transcript.py:160-177`).
2. If that session's executing stamp is set (`gateway/session_authority.py:1276`, cleared at `gateway/session_authority.py:1401-1402`), write nothing and return `deferred`. See lifecycle for why.
3. For each message dict, skip it when `has_platform_message_id` is already true (`gateway/session_transcript.py:506-519`).
4. Append through `append_to_transcript`. Today that call discards the row id `messages.append` returns (`gateway/session_transcript.py:443-454`, `persistence/sqlite/conversation/_store/messages.py:316-348`). The patch returns that id to the caller, or returns no id when the write was queued. Existing callers ignore the return value.
5. When every appended row has an id, and that session has a live event stream, publish `message.start`, then `message.complete` with `text` set to the assistant text and `persisted_turn` naming `row_ids`, `user_row_id`, `user_row_ids`, `final_assistant_row_id`, `complete: true`, and `submission_id` set to the T3 message id. The receipt fields are the ones the desktop already reads (`agent/persisted_turn_receipt.py:42-64`, `apps/desktop/src/app/session/hooks/use-message-stream/receipt-user-rows.ts:10-21`). Then publish `session.info` with `running: false` (`gateway/session_authority.py:527-533`).
6. When the append returns no id, publish nothing. The plugin does not advance its watermark.

The plugin builds the row dicts. The seam does not parse T3.

### Core patch

| File | Change |
| --- | --- |
| `hermes_cli/plugin_capabilities.py` | One capability id whose enforcing surface is the new method. Same shape as `delegated_runtime`, which has an empty legacy path because the method is the gate (`hermes_cli/plugin_capabilities.py:56-58`). |
| `hermes_cli/plugins_context.py` | One method. Bundled plugins are trusted; any other plugin needs the grant. Copy the `delegated_runtime` check (`hermes_cli/plugins_context.py:1010-1040`). |
| `gateway/session_external_turn.py` | New module. Append, and publish when a stream exists. About 200 lines. |
| `gateway/session_transcript.py` | `append_to_transcript` returns the new row id, or no id when the row was queued (`gateway/session_transcript.py:160-168`, `gateway/session_transcript.py:443-454`). About 30 lines. |

**Size:** about 300 lines of core, no schema change, no desktop change.

**Upstreamable:** yes. The seam's arguments are a session id and transcript message dicts. It contains no T3 type, no thread id, and no tag. A fork can carry it if upstream declines.

### What this design leaves alone

- It does not run an agent turn, admit a message, or take the turn lease.
- It does not rewrite, rewind, or reorder stored rows.
- It does not invent an event type, a desktop screen, or a session.
- It does not open T3 sockets, apply tags, or choose which T3 message is Hermes-originated. That stays in the plugin.
- It does not decide that a plugin "owns" a session. See trust boundaries.
- It does not mirror tool-progress rows or a run-status row unless D4 or D5 is pulled back in.

Option B (a T3 client inside the gateway) and option C (automation admission) are rejected below.

## Authority and ordering

T3's thread log is the authority for what was said. Hermes stores an append-only projection.

### Objects the mirror reads

The chat layer is `messages[]` on the thread projection. Each row the study recorded is `{id, role, runId, text, createdAt}` plus the fields the live sample also carried (`createdBy`, `creationSource`, `streaming`, `threadId`). There is **no sequence and no ordinal** on `messages[]`.

The mirror reads that array from:

- the `snapshot` item on `orchestration.subscribeThread`, which takes only `{threadId}` (`plugins/t3-provider/rpc_client.py:1036-1038`) and whose snapshot carries the whole projection (`plugins/t3-provider/projector.py:419-429`);
- `orchestration.getThreadProjection`, which returns the same projection on demand (`plugins/t3-provider/rpc_client.py:1040-1043`).

`turnItems[]` and `visibleTurnItems[]` are the working layer (tool calls, reasoning, checkpoints). Slice 1 does not read them for transcript rows. The one-way projector already uses them during a Hermes turn (`plugins/t3-provider/projector.py:598-670`). D4 says whether a later slice mirrors them for a T3-typed turn.

Stream events carry `sequence`. The one-way projector dedupes with `event.sequence <= last_sequence` (`plugins/t3-provider/projector.py:461-469`). That cursor stays on the binding as `last_sequence` (`plugins/t3-provider/runtime.py:778-791`). It is not the chat watermark. `subscribeThread` has no `since`, so a new subscription cannot resume from `last_sequence`.

### Watermark

The watermark is the id of the last `messages[]` entry the mirror has **considered**, stored as `t3_binding.mirror_through_message_id`.

On each snapshot or `getThreadProjection`:

1. Find that id in `messages[]` and walk the suffix, in array order.
2. If the id is absent, do not invent a cursor. Reconcile every id in the array against `platform_message_id` and the origin ledger, then set the watermark to the last id.

Array order is the order T3 returned. `createdAt` is copied onto the Hermes row (`gateway/session_transcript.py:71-82` keeps a caller timestamp). It is not a sort key, because two rows can share a timestamp and the array is the log the operator sees in T3.

Whether `messages[]` is itself append-only, and whether a later snapshot rewrites `text` on an existing id, is **unverified**. Trial 3 measures it. If the same id grows, the append-only rule means the first write would freeze a partial. The LLD then waits for that id until a later snapshot shows the run's assistant row unchanged, and Trial 3 is what proves the wait is required.

### Duplicate avoidance

Three checks, in order:

1. **Suffix walk.** Ids at or before the watermark are not considered again.
2. **`platform_message_id`.** Each mirrored row is stored with `platform_message_id` `t3:` plus the T3 message id. `has_platform_message_id` is a per-session probe (`persistence/sqlite/conversation/_store/messages.py:1888-1897`). A crash that replays the spool and then catch-up both see the row.
3. **Origin ledger.** Rows this Hermes session already stored through its own turn are considered and not appended. The discriminator is the next subsection.

The desktop can also paint a live bubble and a stored row for the same turn. `persisted_turn.row_ids` is how it drops the live copy (`apps/desktop/src/app/chat/transcript-receipt-turns.ts:14-20`). The seam always sends that receipt when it publishes.

### Run-id discriminator (hypothesis)

`message.dispatch` sends `createdBy="user"` and `creationSource="web"` (`plugins/t3-provider/rpc_client.py:1028-1029`). A live sample of a gateway-dispatched message showed the same pair. Those two fields do not separate a Hermes dispatch from a prompt typed in T3.

The only candidate on the row is `runId`. Today the plugin reads run ids only in memory, to ignore runs that already existed when a Hermes turn started (`plugins/t3-provider/runtime.py:346-357`, `plugins/t3-provider/runtime.py:731-732`). Nothing durable records them. A steer sends `dispatchMode: {type: steer_active, targetRunId}` (`plugins/t3-provider/rpc_client.py:1019-1022`, `plugins/t3-provider/runtime.py:481-484`). Whether that steer stays on the live run is **unverified**. If it does, "skip every message with a run id Hermes has seen" would also skip the operator's earlier T3 prompt on that run, or would copy the assistant text the Hermes turn already stored.

Provisional rule, locked or replaced by Trial 2, not before:

- On launch and on `message.dispatch`, persist the `messageId` this plugin minted (`plugins/t3-provider/rpc_client.py:941`, `plugins/t3-provider/rpc_client.py:1027`) in `t3_binding.origin_message_ids`. A `messages[]` row with that id is never mirrored.
- When a Hermes turn finishes, persist the run ids the projector actually folded into the transcript (`plugins/t3-provider/runtime.py:1007`, `plugins/t3-provider/projector.py:876-933`) in `t3_binding.projected_run_ids`. An assistant `messages[]` row with one of those run ids is never mirrored.
- A `steer_active` does not by itself add the target run to `projected_run_ids`. The end-of-turn walk adds a run id only when this turn's projector stored that run's assistant text. Trial 2 is what shows whether a reused run is in that set.
- Every other `messages[]` row in the suffix is T3-originated and is appended.

Ids already behind the watermark are dropped from `origin_message_ids` so the JSON stays the size of the gap, not the size of the thread's whole life. `projected_run_ids` is pruned the same way once every message with that run id is behind the watermark.

### Order when the two sides overlap

The transcript is append-only. Rows already stored stay where they are. A T3-originated row appended afterwards keeps its T3 `createdAt`. The mirror never rewrites history to match T3's array. In the overlap, the reading order in Hermes can differ from T3. That is accepted.

`load_transcript` applies alternation repair on read (`gateway/session_transcript.py:649-653`). That is existing read behavior. This design does not add a repair pass.

### Row shape

For each accepted `messages[]` row:

| Hermes field | Value |
| --- | --- |
| `role` | `user` or `assistant`, copied from the T3 row |
| `content` | `text` |
| `timestamp` | T3 `createdAt`, when it parses as a time. Otherwise the store's clock (`gateway/session_transcript.py:71-82`) |
| `platform_message_id` | `t3:` + T3 message id |
| `display_metadata` | `{t3_origin: {message_id, thread_id, run_id}}` |

`display_kind` is left unset, so the row is an ordinary chat bubble. `display_metadata` is stripped before a model call (`agent/message_metadata.py:48-56`), so the next Hermes turn sees normal user and assistant text. The Webapp does not render `t3_origin` in Slice 1. The field is there so a later paint can show "typed in T3" without a migration.

A T3 row with empty `text` is considered and not appended. A tool-only turn therefore leaves the user prompt and no assistant bubble. D5 is the decision to add a status row later.

## Lifecycle

The plugin starts the mirror from `register()` via `spawn_task` (`plugins/t3-provider/__init__.py:62-77` is where registration happens today; the task is new). Unload cancels the task (`hermes_cli/plugins_context.py:245-246`). The next gateway start loads the plugin again and the task starts again. Catch-up does not depend on the task surviving the process.

### Discovery

On start, list session ids whose `model_config` contains `t3_binding` (`persistence/sqlite/conversation/_store/model_config.py:35-41`). Keep a binding that has `thread_id`, `host`, and `environment_id` (`plugins/t3-provider/runtime.py:778-791`). Do not create bindings for threads that have none. Slice 1 does not adopt T3-started threads.

One paired client per host, one `subscribeThread` per bound thread. The client already multiplexes subscriptions on one socket (`plugins/t3-provider/rpc_client.py:746-759`). A binding whose host is a peer uses the same `peerLinks.pairClient` path a turn uses (`plugins/t3-provider/rpc_client.py:1063-1081`). `peerLinks.subscribeThread` remains the read-only fallback (`plugins/t3-provider/rpc_client.py:1163-1171`).

### While the gateway is up

The subscription's first snapshot is the catch-up. Later `event` items are the live path. The mirror re-reads with `getThreadProjection` when it needs the authoritative array (the one-way turn already does this at the end of a turn, `plugins/t3-provider/runtime.py:962-971`).

A finished T3-originated turn is appended and, if a viewer stream exists, published as one `message.start` / `message.complete` pair. The open Webapp shows the session busy for that pair and then the stored rows. Token deltas are not forwarded. Sending `message.delta` sets `sawAssistantPayload`, and the desktop then skips the stored-history hydrate that is what brings in the user row (`apps/desktop/src/app/session/hooks/use-message-stream/index.ts:1156-1178`). Whether start-then-complete with no deltas actually paints both rows is **unverified** end to end. Trial 1 is the proof. `bindReceiptUserRows` only stamps ids onto user bubbles that are already on screen (`apps/desktop/src/app/session/hooks/use-message-stream/receipt-user-rows.ts:26-44`). It does not create the prompt.

If no viewer stream exists, the seam still appends. The next open of that session reads the store (`gateway/session_transcript.py:637-653`).

### Gateway restart

Plugin `register()` runs, discovery runs, `getThreadProjection` runs, the suffix is appended. A viewer that reconnects after the append loads the stored transcript. Live events during the downtime are gone with the process; the projection is the catch-up. `spawn_task` does not survive the restart, and it does not need to.

### Hermes viewer reconnect

The viewer asks for frames since its cursor (`gateway/session_events.py:114-124`). If the ring still has the mirror's `message.complete`, the viewer replays it. If the ring was evicted, `snapshot_required` is set and the viewer loads the transcript. The rows are already stored, so the reconnect does not depend on the ring. This is existing viewer behavior. Trial 1 includes a reconnect after the append.

### Offline gap

`subscribeThread` reconnects inside the client's existing budget: `reconnect_max_attempts` (default 3) inside `reconnect_window_s` (default 15 seconds) (`plugins/t3-provider/config.py:54-55`, `plugins/t3-provider/rpc_client.py:644-674`, `plugins/t3-provider/rpc_client.py:808-820`). When that ceiling trips, the stream raises and this subscription ends. The mirror starts a new `subscribeThread` on the next pass of its task. That reuses the budget the turn client already has. It is not a new cap. Removing the re-arm means catch-up happens on gateway start and on the next Hermes turn only, and an idle session misses T3 turns until then.

The new subscription's snapshot is the gap fill. There is no `since` parameter to resume from (`plugins/t3-provider/rpc_client.py:1036-1038`).

### Mid-turn

If the operator sends from Hermes while a T3 run is active, the existing turn still steers with `steer_active` or falls back to `start_immediately` (`plugins/t3-provider/runtime.py:476-508`). That path is unchanged.

The mirror does not write into that turn's memory and does not take the turn lease. An ordinary append with no lease holder is allowed even while a lease is held (`persistence/sqlite/conversation/_store/messages.py:132-179` checks the lease only when a holder is passed or `reject_active_turn_lease` is set; `append_to_transcript` passes neither, `gateway/session_transcript.py:443-454`). Writing anyway would place T3 rows between the live turn's rows and would publish `message.start` into a stream the desktop treats as a new turn (`apps/desktop/src/app/session/hooks/use-message-stream/gateway-event/message-stream.ts:201-241`).

So while `executing` is set for that session, the seam returns `deferred` and the watermark does not move. The plugin flushes when its own Hermes turn returns (it updates `projected_run_ids` first, then ingests) and on the next T3 event. The flushed rows append after whatever the Hermes turn stored, with their T3 timestamps. Reading order can differ from T3. Removing the deferral means deleting that one check, at the cost of interleaving and a second busy state on the open Webapp.

A Hermes turn that is not the T3 runtime (for example an automation wake on the same session) also holds `executing`. The mirror stays deferred until that stamp clears or the next T3 event finds it clear. No timer is added.

### T3 server down

The subscription hits the existing reconnect ceiling and the mirror retries as above. The operator sees the last rows that were successfully mirrored. Typing in T3 is visible in T3 immediately and in Hermes after the next successful snapshot. No dialog is added. The gateway log records the connection error the client already raises (`plugins/t3-provider/rpc_client.py:814-818`).

### Token expired

A stream or RPC that fails auth raises `T3AuthError` (`plugins/t3-provider/rpc_client.py:735-737`). The mirror stops that host's subscriptions and does not loop on the failure. The operator sees no further T3 rows in Hermes. The next Hermes turn on that host still raises the auth error the turn path already refuses to swallow (`plugins/t3-provider/runtime.py:860-861`, `plugins/t3-provider/runtime.py:966-967`). `hermes t3 status` remains the place the token state is reported. No new banner.

### Thread deleted

A not-found error is the one the turn path already classifies (`plugins/t3-provider/runtime.py:304-309`). The mirror stops that thread's subscription and leaves `mirror_through_message_id` where it is. The transcript is kept. The operator sees no new rows. The next Hermes message takes the existing branch: clear the binding, tell the operator the previous thread was not found, and launch a fresh thread (`plugins/t3-provider/runtime.py:735-747`). The mirror does not launch threads.

### Transcript write failure

`append_to_transcript` queues the row and, after three failures, logs at error and spools to disk (`gateway/session_transcript.py:105-108`, `gateway/session_transcript.py:360-369`, `gateway/session_transcript.py:381-383`). The seam sees no row id, publishes nothing, and the plugin leaves the watermark unmoved. The operator's open Webapp does not gain the turn. T3 still has it. The gateway log names the session. When a later append succeeds, catch-up writes the row once; if the spool replay already wrote it, `has_platform_message_id` skips it. A full pending queue spools the oldest row (`gateway/session_transcript.py:179-200`, cap 200) so the order of replay stays the order of the queue.

### Harness error

With D5 accepted, a failed run contributes only the `messages[]` text it actually has. The operator sees the prompt and any assistant text in Hermes, and the failure itself in T3. An empty assistant `text` produces no assistant bubble and no error card in Hermes.

## Visibility and the tag

Today every new launch calls `thread.tag.set` with `hermes-managed` (`plugins/t3-provider/runtime.py:853-868`, default `plugins/t3-provider/config.py:49`). The clear direction already exists: `tag_thread(..., tagged=False)` (`plugins/t3-provider/rpc_client.py:970-980`).

**Default becomes: do not tag new launches.**

**On the next Hermes turn of a bound thread, call `thread.tag.set` with `tagged=False` once**, then store `t3_binding.tag_cleared: true` so later turns do not repeat it. If the call fails, leave the flag unset and try on the next Hermes turn. The turn continues either way, matching today's best-effort tag (`plugins/t3-provider/runtime.py:858-868`).

**Opt-in that restores the old behavior:** `t3_provider.hide_threads: true` (default `false`). When it is true, launch and resume call `thread.tag.set` with `hidden_tag` (default `hermes-managed`) and `tagged=true`, which is today's behavior. Flipping it back to false clears the tag on the next Hermes turn. This is Hermes config. It does not edit T3 settings. `hiddenThreadTags` stays whatever the operator already set; the CLI warning that the tag is missing from that list (`plugins/t3-provider/cli.py:351-353`) runs only when `hide_threads` is true, because with the default the tag is no longer applied.

**A thread whose route is no longer used.** The turn path already drops a binding that does not match host, environment, project, instance, model, or cwd (`plugins/t3-provider/runtime.py:319-343`, `plugins/t3-provider/runtime.py:748-756`). On that path, when `hide_threads` is false, clear the tag best-effort and then drop the binding. If the clear fails, drop the binding anyway. There is no sweeper. A bound thread whose Hermes session never runs another turn keeps the tag it has: hidden if it was tagged and never cleared, visible if it was launched after this change or was already cleared. Slice 1 does not scan T3 for orphan threads.

Removing the plugin's tag does not remove the tag from T3 settings. A thread that still carries `hermes-managed` stays hidden while that tag is in `hiddenThreadTags`. Clearing the tag is what makes an already-hidden thread show up.

## Trust boundaries

This path writes into a session's transcript and publishes events to that session's viewers.

**The boundary is the gateway process.** The gateway can already append to any session it stores and can already publish on any live stream. The seam is that same write, offered as one method.

**Who may call it.** A bundled plugin, which is trusted the same way it may register a delegated runtime (`hermes_cli/plugins_context.py:1010-1016`). Any other plugin only after `gateway.external_turn` is present in `plugins.entries.<id>.granted_capabilities`. The capability registry only mints an id that has an enforcing surface (`hermes_cli/plugin_capabilities.py:29-31`). The new method is that surface. `t3-provider` is bundled (`plugins/t3-provider/plugin.yaml` declares `delegated_runtime`; the wiring tests load it as bundled).

**The real limit.** Bundled plugins run in the gateway process. Under `plugins.isolation: host`, only non-bundled plugins move to the plugin host (`hermes_cli/plugins_loader.py:673-676`). An in-process plugin can import the store and write without the method. The capability stops a caller that only has `PluginContext`, and it stops a plugin that is actually running in the isolated host. It does not stop a bundled plugin that reaches around the method. No session allow-list and no privilege broker is added on top of that. A broker the gateway's own writer does not apply would be theater.

The plugin's own rule, which is a product invariant and not the security boundary: it calls the seam only for a session id returned by the `t3_binding` scan, and only with rows taken from that binding's thread.

Viewers of the target session already receive whatever this gateway publishes. The seam does not publish to any other session.

**Credentials.** The mirror uses the paired client token the plugin already stores at mode `0600`. It does not read a new credential file and it does not loosen home-directory permissions. Peer access uses the existing `peerLinks.pairClient` exchange (`plugins/t3-provider/rpc_client.py:1073-1081`). No new network listener.

## Persistence

No new table and no migration.

All new mirror state lives in the existing `sessions.model_config["t3_binding"]` object (`plugins/t3-provider/runtime.py:77`, `plugins/t3-provider/runtime.py:237-245`, `plugins/t3-provider/runtime.py:778-791`):

| Key | Purpose |
| --- | --- |
| `mirror_through_message_id` | Watermark. Absent until the first successful consideration. |
| `origin_message_ids` | Message ids this plugin minted and has not yet walked past. |
| `projected_run_ids` | Run ids whose assistant text this session's Hermes turn already stored. Hypothesis until Trial 2. |
| `tag_cleared` | The one-shot untag has succeeded. |

`last_sequence` stays the stream cursor. It is not reused as the chat watermark.

Why this JSON and not a new table: the binding is already the 1:1 link between the Hermes session and the T3 thread, it is patched in place (`persistence/sqlite/conversation/_store/model_config.py:11-32`), and discovery by key already exists (`persistence/sqlite/conversation/_store/model_config.py:35-41`). A table would be a migration for data that is per session and small.

Why not plugin-data files: the watermark has to move in the same place as the binding a turn reads. A second file can say the thread was mirrored when the session row no longer points at it.

`platform_message_id` and `display_metadata` on the transcript rows are existing columns (`gateway/session_transcript.py:80-89`). They are how dedupe and provenance ride along. They are not new state.

Growth: `origin_message_ids` holds one id per Hermes turn that catch-up has not passed. After the watermark passes an id, it is removed. A long gap holds a long list. That is accepted for Slice 1. If a profile ever finds `model_config` too large, the move is to prune by the watermark more aggressively, which is a code change, not a migration.

`hide_threads` lives in plugin config next to `hidden_tag` (`plugins/t3-provider/config.py:204-217`, `plugins/t3-provider/plugin.yaml` `config_keys`). Default false.

## Trial plan

Disposable only: one throwaway T3 project and thread, one disposable Hermes home, a separate client token at mode `0600`. No live T3 settings, no live Hermes home, no gateway restart on the primary host. The four probes below are the load-bearing ones. Anything marked unverified in this HLD that is not in this list stays unverified until the LLD names it.

### 1. Idle append paints both rows

**Setup.** Disposable Hermes home, one idle session, one Webapp connected to that session and left open. From the gateway process, append one user row and one assistant row through `SessionStore.append_to_transcript`, then publish `message.start`, `message.complete` with `persisted_turn` naming both row ids, and `session.info` with `running: false`. Do not send `message.delta`.

**Measure.** Both rows visible in the open Webapp without a reload and without a further send. Exactly one copy of each after the hydrate. Reload and a viewer reconnect show the same two rows. `state.db` has those two row ids.

**Kill.** If the user row does not appear, or the assistant row appears twice and stays twice, Slice 1 does not ship on "no desktop change" (D3). The follow-on is a small desktop hydrate when `persisted_turn` names a `user_row_id` that is not on screen. Do not start the LLD on a desktop change until this probe has failed.

### 2. Hermes dispatch versus a T3-typed turn, including a steer

**Setup.** Disposable thread. Dispatch one message through the Hermes turn path. In the T3 web UI, type a second message while Hermes is idle. Then, on a fresh disposable thread, start a run from the T3 web UI and, while it is active, send a Hermes follow-up so the turn takes the steer path (`plugins/t3-provider/runtime.py:476-508`).

**Measure.** For each `messages[]` row, record `id`, `role`, `runId`, `createdBy`, `creationSource`, and the stream events (`message.appended`, `run.*`). Record the `messageId` Hermes minted and the `targetRunId` the steer sent.

**Kill.** If the T3-typed prompt has no `runId`, no message `id`, and no stream event, the mirror cannot be event-driven. The design falls back to polling `getThreadProjection` on the resident task, and that fallback is written into the LLD before build. If the steer reuses the live run and the Hermes transcript already contains that run's assistant text, `projected_run_ids` must include that run or the mirror will double-write. The LLD writes the skip rule to match this probe, not the provisional rule above.

### 3. Gap with no subscriber, then snapshot versus projection

**Setup.** Disposable thread. Stop every Hermes subscriber. Type one prompt in T3 and let the run finish. Then `subscribeThread`, and separately call `getThreadProjection`.

**Measure.** Diff the snapshot's `messages[]` against `getThreadProjection`'s `messages[]` (ids, roles, text, order). Note whether `text` on an id changes between an in-progress snapshot and the finished projection. Note whether the finished user and assistant rows are present even though no subscriber existed during the run.

**Kill.** If the snapshot omits rows that `getThreadProjection` has, catch-up after subscribe is a projection read, not the snapshot alone. If `text` on a stable id changes after the first observation, the LLD waits for a stable text before appending that id (see authority). If neither call returns the T3-typed rows, Slice 1 has no catch-up path and stops.

### 4. Untagged thread is visible, and a tag clears

**Setup.** Disposable T3 server whose `hiddenThreadTags` includes `hermes-managed` (the fixture's own settings, not a live host). Launch one thread with no tag. Launch a second and set `hermes-managed`, then call `thread.tag.set` with `tagged=False` (`plugins/t3-provider/rpc_client.py:970-980`).

**Measure.** The untagged thread appears in the sidebar. The tagged thread does not, until the clear, after which it does. A second clear is a no-op success. Confirm the fixture's `hiddenThreadTags` list is unchanged.

**Kill.** If `tagged=False` leaves the thread hidden, or if visibility requires editing `hiddenThreadTags`, the visibility plan is wrong and the LLD stops for a new ruling. Do not edit live settings to find out.

## Worker rules

- Builders cut item branches from `integrate/t3-two-way-sync`. One item lands at a time.
- Each item gets one independent review by someone who did not build it. The review covers the diff against the item's base.
- **Security gate**, before build: the reviewer checks the seam's capability gate, that the writer is `append_to_transcript`, that no second credential path appears, and that no session allow-list was added.
- **Release gate:** explicit go-ahead before reloading a live gateway or changing live T3 settings. Trial fixtures stay disposable.
- Public fork: no hostnames, mesh addresses, personal names, emails, ticket ids, private paths, or secrets in code, tests, docs, or commit messages.
- The transcript stays append-only. A change that rewrites stored rows to match T3's order does not land.

## Risks

- **Trial 2 overturns the run-id rule.** Cost is an LLD edit of the skip set, not a schema change. The ledger keys are the same.
- **Trial 1 shows the user row does not paint.** D3's fallback is a desktop hydrate. Until then the core seam is still the right write path.
- **`message.start` during a live Hermes turn.** The deferral exists so this does not happen. A bug that publishes anyway resets the open stream (`apps/desktop/src/app/session/hooks/use-message-stream/gateway-event/message-stream.ts:201-241`). The item test publishes only when `executing` is clear.
- **T3 nightly protocol churn.** Unknown snapshot fields are ignored. All T3 parsing stays in `plugins/t3-provider/`.
- **`model_config` growth during a long offline gap.** Pruning ids behind the watermark is part of the same item as the watermark. No migration is waiting if that prune is late.
- **Version skew between the primary T3 server and a peer.** The mirror uses the client the turn path already uses. A peer that cannot `subscribeThread` uses `peerLinks.subscribeThread` (`plugins/t3-provider/rpc_client.py:1163-1171`). If both fail, that binding is logged and skipped until the next pass.

## Alternatives rejected

- **Option B, a T3 mirror inside the gateway.** The gateway would own sockets, snapshots, run ids, and tags. That duplicates `plugins/t3-provider/` and cannot upstream as a generic feature. The plugin is already the T3 client.
- **Option C, automation admission.** `admit_automation` inserts a queued turn that the drain executes (`gateway/session_automation.py:696-712`, `gateway/session_authority.py:1382-1402`). The viewer events are right; the machine behind them runs the model. A mirrored reply is already written.
- **`register_idle_task` as the live loop.** The floor is one hour and the scheduler waits for idle (`hermes_cli/plugins_idle_tasks.py:40`, `hermes_cli/plugins_idle_tasks.py:377-388`).
- **`spawn_task` with no catch-up.** The task dies on unload and on process exit (`hermes_cli/plugins_context.py:245-246`). Restart catch-up is still required.
- **The worker `append_messages_batch` facade.** It does not open the canonical store (`agent/runtime_session_store.py:1-2`).
- **Rewriting the transcript so Hermes's order matches T3.** That fights compression reroute and loses rows that are already stored.
- **A new event type.** `message.start` and `message.complete` with `persisted_turn` are the viewer contract (`gateway/session_automation.py:400-410`).
- **Editing T3 `hiddenThreadTags`.** Visibility is the absence of the tag on the thread. The setting stays.
- **A session allow-list in front of the seam.** The gateway writer has no such list. See trust boundaries.

## Decisions for the operator

Answer by number. Each recommendation is what the build will do if you accept it.

### D1. Where the mirror runs

**Recommendation:** option A. The plugin subscribes and decides which rows are new. A generic gateway seam appends them with `SessionStore.append_to_transcript` and publishes `message.start` / `message.complete` / `session.info`. About 300 lines of core, no migration, upstreamable because it knows nothing about T3.

**Downside:** the fork carries that core patch if upstream declines it. The plugin still contains every T3 detail, so a T3 protocol change is still a plugin change.

### D2. Overlap with a Hermes turn already in progress

**Recommendation:** while that session is executing, write nothing. When the turn has finished, append the T3 rows after the rows already stored, with T3's timestamps. Do not reorder.

**Downside:** in that overlap the Hermes transcript can read in a different order from T3, and the T3 turn shows up in the Webapp only after the Hermes turn settles.

### D3. How the open Webapp paints the rows

**Recommendation:** no desktop change and no token-by-token deltas. One `message.start` and one `message.complete` with `persisted_turn` when the T3 chat rows are ready to store. Trial 1 is the gate.

**Downside:** the operator does not see the reply stream token by token in Hermes; it appears when T3's chat row is finished. If Trial 1 fails, a small desktop change is required before this is actually visible, and that change is a follow-on, not part of the accepted seam.

### D4. Tool-progress rows

**Recommendation:** out of Slice 1. The Hermes transcript gets the prompt and the assistant text from `messages[]`. Command, file, and tool rows stay visible in T3.

**Downside:** a T3-typed turn that did its work in tools shows the prompt and the final text in Hermes, without the tool cards the one-way Hermes turn already shows.

### D5. Run-status row

**Recommendation:** out of Slice 1. No extra row for failed, interrupted, or cancelled.

**Downside:** a harness failure that stored no assistant text shows in Hermes as the operator's prompt and then silence. The failure is visible in T3. A later slice can append one status row without a migration.

### D6. Session identity groundwork

**Recommendation:** keep the existing 1:1 `t3_binding` on the session row. Add the watermark and the origin ledger as more keys in that same JSON. Add no table and no new column.

**Downside:** a later slice that needs a Hermes record for threads T3 started (adoption) still has to design that record. This slice does not reserve one. The binding keys a later slice needs are already there (`thread_id`, `host`, `environment_id`, `project_id`, `instance_id`).

### D7. Visibility default and the opt-in

**Recommendation:** stop tagging new launches. On the next Hermes turn of a thread that is already tagged, clear `hermes-managed` with `thread.tag.set` `tagged=False`. `t3_provider.hide_threads: true` turns tagging back on. Do not edit T3 settings. Threads whose Hermes session never runs again keep the tag they already have.

**Downside:** each already-hidden bound thread flips once, the next time Hermes uses it. A thread you abandon stays hidden until you clear the tag in T3 yourself. Turning the opt-in on later hides a thread again only on its next Hermes turn.
