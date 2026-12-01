# Delegated MCP tools — operator usage

Slice 1 pairing stays in the [T3 provider guide](../t3-provider/usage.md).

## Session leases default off

Session leases default off. A missing `allow_session_leases` is off. The JSON string `"true"` does not opt in. Only the JSON boolean `true` is on. A missing key is false.

## Opt in one local host

Opt in one host that is already local. Local means the host id is `t3_provider.local_host_alias`, or `t3_provider.hosts.<host-id>.local: true`. There is no `--local` switch and no new `config.yaml` key. The CLI writes JSON `local` from `is_local_t3_target` (`plugins/t3-provider/project_sync.py`). `T3HostConfig.local` defaults to false. The server checks live `is_local_t3_target` again on `tools/list` and on a session `tools/call`.

```bash
hermes t3 tools-token update <host-id> --allow-session-leases
```

`update` requires an active row and does not rotate the Bearer. A non-local host exits non-zero, prints `session leases require a local host`, and writes nothing. Host id `stdio` is reserved. `create` accepts the same `--allow-session-leases` flag and prints a new Bearer once. Omit `--session-tools` to store the full session set.

Session tools require all three of JSON `local` true, live `is_local_t3_target` for that host id, and `allow_session_leases` true. The opted-in local set is `intercom`, `memory`, `session_context`, `session_question_register`, `session_question_resolve`, `session_question_withdraw`, `session_search`, `delegate_task`, `session_role`, `cronjob_manage`, `todo_list`.

`allowed_tools` stays a subset of the five Slice 1 tools. Putting `memory` in `allowed_tools` does not expose it.

The Hermes process that serves `hermes_tools_http` attaches the in-process broker, and session tools are listed there only when the three checks pass. Standalone `<HERMES_PYTHON> -m agent.transports.hermes_tools_http` stays on the five Slice 1 tools even when the token file is opted in.

## Roll back without rotating the Bearer

Rollback does not rotate the Bearer:

```bash
hermes t3 tools-token update <host-id> --no-allow-session-leases
```

`--no-allow-session-leases` clears the flag. Session tools drop on the next mtime reload. `HostTokenStore.maybe_reload` (`agent/transports/hermes_tools_http.py:1024`) reloads when `(st_mtime_ns, st_size, st_ino)` changes (`agent/transports/hermes_tools_http.py:957`). The stored Bearer hash is unchanged.

## What a remote peer still sees

A remote peer still sees only the five Slice 1 tools, including when the JSON flag is hand-edited. The five are `web_search`, `web_extract`, `vision_analyze`, `skill_view`, and `skills_list` (`HTTP_EXPOSED_TOOLS` / `HTTP_EXPOSED_TOOLS_ORDERED`, `agent/transports/hermes_tools_http.py:69-82`).

Both of these hand-edits stay on those five:

- `allow_session_leases: true` with `local` false or missing.
- `local: true` when live `is_local_t3_target` is false, unknown, or the config will not load.

A named remote peer stays remote when its URL is `127.0.0.1` (a port forward). An example remote address is `192.0.2.10`. Bind the HTTP listener to a literal address such as `YOUR_VPN_IP`.

## Codex uses the local socket

Hermes `codex_app_server` uses the local socket with no extra flag and no HTTP lease marker. Hermes injects `HERMES_DELEGATED_MCP_SOCKET` and `HERMES_DELEGATED_MCP_BOOTSTRAP` only on `mcp_servers.hermes-tools.env.*` (`HERMES_TOOLS_MCP_SERVER_NAME` is `hermes-tools`, `agent/transports/hermes_tools_mcp_server.py:32`). The operator does not export them. On this runtime there is no `HERMES_DELEGATED_MCP_LEASE`, no `X-Hermes-Turn-Lease`, and no `<!-- hermes-turn-lease:v1:... -->` line.

The socket path is `<HERMES_HOME>/run/delegated-mcp/bridge.sock`. The runtime already spawns `<HERMES_PYTHON> -m agent.transports.hermes_tools_mcp_server`. When the parent socket does not answer, that stdio server exposes the 19 names in `EXPOSED_TOOLS` and does not expose the session set. `kanban_*` is part of that stdio surface.

The T3 instance id `codex-hermes` stays on the five Slice 1 Bearer tools. `claude-hermes` and `opencode-hermes` stay on those five Bearer tools. Lease-aware T3 instance ids are `antigravity-hermes`, `grok-hermes`, and `omp-hermes`.

## File and shell work stays on the harness

File and shell work stays on the harness. `terminal`, `read_file`, `write_file`, `patch`, and `search_files` are not these MCP tools. `kanban_*` stays on stdio only.

## Token file

The token file is `<HERMES_HOME>/plugin-data/t3-provider/hermes-tools-tokens.json` (`default_tools_token_store_path`, `plugins/t3-provider/cli.py:112`, mode `0600`). The T3 user's Bearer file stays under `<USER_HOME>`. Install steps stay in the T3 guide.

New token keys are ignored by an older binary. Missing keys are false. There is no `state.db` migration.
