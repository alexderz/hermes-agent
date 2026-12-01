# T3 Code Delegated-Loop Provider — Usage & Operator Guide

The bundled `t3-provider` plugin lets Hermes delegate full coding turns (interactive chats or `delegate_task` builder subsessions) to local or remote [T3 Code](https://github.com/t3dotgg/t3code) servers over Effect-RPC v2 (`orchestrationProtocol=2`), while streaming live output, tool cards, interrupts, and steers back into Hermes.

## 1. Enable the Opt-In Plugin

`t3-provider` is bundled as a `standalone` plugin and is **disabled by default**. Enable it in `~/.hermes/config.yaml`:

```yaml
plugins:
  enabled:
    - t3-provider
```

## 2. Configure `t3_provider` in `config.yaml`

Add a `t3_provider` section to `~/.hermes/config.yaml`:

```yaml
t3_provider:
  primary_url: "http://127.0.0.1:3773"
  local_host_alias: "primary"
  # Builders need full-access so unattended runs do not block on approval prompts.
  runtime_mode: "full-access"
  hidden_tag: "hermes-managed"
  connect_timeout_s: 15
  # Optional wall-clock cap on one delegated turn, in seconds. Unset (the default) means no cap:
  # a long build runs until the harness finishes it or you interrupt it (Ctrl-C still applies the
  # 5s interrupt grace window and stops the T3 thread).
  # turn_timeout_s: 3600
  reconnect_max_attempts: 3
  reconnect_window_s: 15
  # Optional overrides for default `<provider>-hermes` instance IDs:
  instance_map:
    omp: "omp-hermes"
    antigravity: "antigravity-hermes"
    codex: "codex-hermes"
    claude: "claude-hermes"
    grok: "grok-hermes"
    opencode: "opencode-hermes"
  # Optional per-host overrides (remote peers are also discovered via peerLinks.list):
  hosts:
    peer-a:
      url: "https://t3-peer.example.internal"
      runtime_mode: "full-access"
```

### Transport Security Rules

- Plain `http://` / `ws://` is allowed **only** for loopback (`127.0.0.1`, `::1`, `localhost`) or Tailscale addresses (`100.64.0.0/10`, `*.ts.net`).
- All other hosts **must** use `https://` / `wss://` with full TLS certificate verification enabled.

## 3. Configure Authenticated `hermes-tools` HTTP (Optional)

If you want T3-spawned harnesses to call Hermes's read-only Slice 1 tool subset (`skills_list`, `skill_view`, `web_search`, `web_extract`, `vision_analyze`), enable `hermes_tools_http` in `~/.hermes/config.yaml`:

```yaml
hermes_tools_http:
  enabled: true
  # Must be an explicit literal IP assigned to a local loopback or private interface
  # (0.0.0.0, ::, and hostnames are refused).
  host: "YOUR_VPN_IP"
  port: 8765
  path: "/mcp"
  # Profile-aware: $HERMES_HOME (the active profile home) governs where token files actually live;
  # ~/.hermes/... applies to the default profile.
  token_store_path: "~/.hermes/plugin-data/t3-provider/hermes-tools-tokens.json"
  # Strongly recommended for gateway deployments: writes redacted JSONL audit logs.
  audit_log_path: "~/.hermes/logs/hermes-tools-http-audit.jsonl"
```

> **Gateway notes:**
> - **Profile-aware paths:** `$HERMES_HOME` (the active Hermes profile home) governs where token files actually live (both `hermes-tools-tokens.json` and paired client tokens under `$HERMES_HOME/plugin-data/t3-provider/tokens/`).
> - Always configure `audit_log_path` on gateway deployments so every authenticated call and rejected request is recorded in redacted JSONL (tokens, `Authorization` headers, and tool arguments are never logged).
> - **Hot reload / `SIGHUP` behavior:** `hermes-tools-tokens.json` reloads automatically when its file `mtime`/size/inode changes, so `hermes t3 tools-token revoke <host>` takes effect immediately without restarting `hermes-gateway`. Sending `SIGHUP` to the gateway process also forces an immediate token-store reload (chaining with any existing `SIGHUP` handler when installed).
> - The default HTTP surface stays the five Slice 1 tools (`web_search`, `web_extract`, `vision_analyze`, `skill_view`, `skills_list`). File and shell tools and `kanban_*` stay off HTTP. A remote peer still sees those five, including when the JSON flag is hand-edited. Local opt-in is in [Delegated MCP tools](../delegated-mcp-tools/usage.md).

## 4. Pair Hermes with Primary T3 (`hermes t3 pair`)

1. Create a one-time pairing code in your primary T3 server.
2. Run `hermes t3 pair` (the pairing code is read via masked prompt or piped stdin — **never** passed as a CLI argument):

```bash
# Interactive masked prompt:
hermes t3 pair --url http://127.0.0.1:3773 --host primary --label hermes

# Or piped from stdin:
printf '%s\n' "$PAIRING_CODE" | hermes t3 pair --url http://127.0.0.1:3773 --host primary
```

`hermes t3 pair` exchanges the code via `POST /oauth/token`, verifies live `/ws?orchestrationProtocol=2` connectivity, checks `hiddenThreadTags` for `hermes-managed`, and stores the client token at `~/.hermes/plugin-data/t3-provider/tokens/<host>.json` with `0600` permissions (`0700` directory).

Verify primary + peer connectivity anytime:

```bash
hermes t3 status
hermes t3 status --json
```

## 5. Provision, Rotate, and Revoke `hermes-tools` Host Tokens

Mint a 256-bit random per-host Bearer token (plaintext is printed **once** on stdout; only the SHA-256 hash is stored in `hermes-tools-tokens.json`):

```bash
# Provision a token and install it into a 0600 file owned by the T3 service user:
hermes t3 tools-token create primary \
  | sudo -u t3user install -m 0600 /dev/stdin <USER_HOME>/.config/t3/hermes-tools.token

# Optionally restrict a peer host to a subset of the 5 allowed tools:
hermes t3 tools-token create peer-a --tools skills_list,skill_view \
  | ssh peer-a 'install -m 0600 /dev/stdin ~/.config/t3/hermes-tools.token'

# Rotate an existing active token atomically (replaces old hash immediately):
hermes t3 tools-token create primary --force \
  | sudo -u t3user install -m 0600 /dev/stdin <USER_HOME>/.config/t3/hermes-tools.token

# List non-secret token metadata (never prints hashes or tokens):
hermes t3 tools-token list
hermes t3 tools-token list --json

# Revoke a host token immediately (takes effect on next request via mtime reload):
hermes t3 tools-token revoke peer-a
```

## 6. Configure `*-hermes` Instances on T3 Hosts

Bundled helper assets live under `plugins/t3-provider/assets/`:

| Asset | Target Harnesses | Purpose |
| --- | --- | --- |
| `acp_mcp_shim.py` | `antigravity-hermes`, `grok-hermes` | Stdio ACP shim injecting `hermes-tools` HTTP MCP into `session/new`, `session/load`, and `session/resume` without adding `--agent`. Reads token from `0600` `HERMES_TOOLS_TOKEN_FILE` and unsets `XAI_API_KEY`. |
| `hermes-mcp-ext.ts` | `omp-hermes` (Pi / Oh My Pi) | Zero-dependency `--extension` module bridging Streamable HTTP `hermes-tools` into `pi.registerTool(...)`. Reads `HERMES_TOOLS_URL` and `HERMES_TOOLS_TOKEN`. |
| `token-wrapper.sh.tmpl` | `codex-hermes`, `claude-hermes`, `omp-hermes`, `opencode-hermes` | Spawn wrapper that loads the `0600` token file into `HERMES_TOOLS_TOKEN` at spawn time (keeping T3 `settings.json` secret-free) and unsets `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, and `XAI_API_KEY`. |

### Example wrapper setup

1. Copy `plugins/t3-provider/assets/token-wrapper.sh.tmpl` to an executable script (e.g. `/usr/local/bin/t3-codex-hermes`) and replace:
   - `__TOKEN_FILE__`: `<USER_HOME>/.config/t3/hermes-tools.token` (`0600`, owned by T3 user)
   - `__REAL_BIN__`: absolute path to the real harness binary (e.g. `/usr/local/bin/codex`)
   - `__HERMES_TOOLS_URL__`: `http://YOUR_VPN_IP:8765/mcp` (or `https://hermes-tools.example.internal/mcp`)
2. For ACP harnesses (`antigravity-hermes`, `grok-hermes`), wrap `acp_mcp_shim.py` with `HERMES_SHIM_REAL_BIN`, `HERMES_TOOLS_URL`, and `HERMES_TOOLS_TOKEN_FILE` set in the wrapper environment. Keep the wrapper basename matching what T3 expects (e.g. `agy` for Antigravity). Note that T3 isolates Antigravity OAuth profiles per `instanceId`, so sign in once to `antigravity-hermes` in T3 Settings before delegating turns to it. Because the ACP HTTP `mcpServers` schema carries the Bearer header on `session/new`, Antigravity CLI persists that header inside its own `0700` `userdata/providers/antigravity/<hash>/antigravity-acp/conversations/*.db` store (never in T3 `settings.json`, `statev2.sqlite`, or logs); keep that directory `0700` and revoke/rotate tokens with `hermes t3 tools-token revoke` if a host profile is ever exposed.
3. For `omp-hermes`, pass `--extension /path/to/hermes-mcp-ext.ts` in the T3 instance's launch arguments.
4. Add `"hermes-managed"` to `hiddenThreadTags` in T3's server settings so delegated Hermes threads stay hidden from your primary interactive sidebar.

## 7. Model Route Grammar

Select provider `t3` and pass a model route in either 3-part (local shorthand) or 4-part (explicit host) form:

- **Local shorthand:** `t3/<provider>/<model>`
  - Defaults host to `t3_provider.local_host_alias` (e.g. `primary` or `local`).
  - Preserves `/` inside provider-native model IDs.
  - Examples:
    - `t3/omp/gpt-5.4`
    - `t3/antigravity/gemini-4-neon`
    - `t3/omp/openrouter/deepseek-v4.1-flash`
- **Explicit host / remote peer:** `t3/<host>/<provider>/<model>`
  - Routes through primary T3 `peerLinks.list` + URL-pinned `peerLinks.pairClient` to the remote peer's WebSocket.
  - Examples:
    - `t3/primary/codex/gpt-5.4`
    - `t3/peer-a/codex/gpt-5.4`
    - `t3/peer-a/claude/claude-sonnet-4-6`

Each `<provider>` maps to `<provider>-hermes` by default unless overridden in `t3_provider.instance_map` or `t3_provider.hosts.<host>.instance_map`.

## 8. Troubleshooting

- **HTTP 401 / Token expired:** Paired T3 client session tokens expire after ~30 days. Re-pair with `hermes t3 pair` (old peer tokens auto-refresh via `peerLinks.pairClient` as long as the primary token is valid).
- **Silent / empty completion (e.g. Antigravity hourly OAuth expiry):** If a T3 harness completes a run with empty assistant text and zero tool calls, Hermes surfaces an actionable error instead of returning a silent blank reply. Refresh the provider login on the target T3 host (e.g. re-authenticate the Antigravity CLI) and retry.
- **Hermes threads appearing in T3 sidebar:** Run `hermes t3 status` and check `hiddenThreadTags`. Add `hermes-managed` (or your configured `t3_provider.hidden_tag`) to `hiddenThreadTags` in T3 server settings.
- **Permission errors on token files:** Token directories must be `0700` and token files `0600` (non-symlink regular files). Fix with `chmod 700 ~/.hermes/plugin-data/t3-provider/tokens && chmod 600 ~/.hermes/plugin-data/t3-provider/tokens/*.json`.
- **Peer URL mismatch warning:** Peer tokens are pinned to `(environment_id, base_url)`. If a peer's URL changes, Hermes automatically rejects the stale pin and re-pairs via `peerLinks.pairClient` using the newly validated HTTPS/Tailscale URL.
