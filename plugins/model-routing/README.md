# model-routing (fork-only bundled plugin)

Limit-aware model routing across subscriptions (Claude Max 20x, ChatGPT Pro Lite, SuperGrok Heavy, and both Antigravity pools: Gemini Models and Claude/GPT models), with Cheaper Inference DeepSeek (falling back to OpenRouter) as the on-demand tier whenever all eligible big subscriptions are at negative pace.

- **Where it lives:** only in the fork `alexderz/hermes-agent`, on branch `alex/model-routing`. That branch is merged into the deployed branch `alex/v0.22.0-mobile-fixes`.
- **Linear:** DER-675.
- **Design:** `decisions/2026-11-08-routing-design-proposal.md` in the vault `alexderz/vault-hermes-improvement`.

## Version 0.1: readers, meter and status (advisory only)

- `hermes model-routing collect` reads usage once. It writes `<HERMES_HOME>/plugin-data/model-routing/state.json` (mode 0600) and adds a line to `history.jsonl`.
  - Every read is a read-only quota GET, so it never spends tokens.
  - Claude, ChatGPT/Codex and OpenRouter use Hermes's `agent.account_usage` fetchers.
  - SuperGrok uses `cli-chat-proxy.grok.com/v1/billing` with Hermes's `xai-oauth` pool login, which Hermes refreshes under its own lock.
- A systemd user timer runs the collector every 15 minutes. house-infra owns that timer (`hosts/<agent-host>/hermes.py`).
- Where to see the readings:
  - **Web dashboard:** a one-line meter under the chat (the `chat:bottom` slot) and in the sidebar footer (`header-right`), plus a full **Usage** tab.
  - **Desktop app:** a status-bar meter with a detail popover (`desktop/plugin.js`).
  - `/routing` in any session, or `hermes model-routing status`.
- The meter shows `Claude 16% P+7`: the percent of the weekly quota used, then the headroom against the weekly pace line. Minus means over pace. The dot colour always comes with this text.
- Antigravity's two model pools (`Gemini Models` -> `agy-gemini` / `gemini-4-neon`, and `Claude and GPT models` -> `agy-3p` / `claude-opus-5-5`) are scored independently with their own weekly pace and 5-hour benching, alongside Codex, SuperGrok, and Claude. Any eligible pool with non-negative pace (`>= 0` pp) is preferred; when all eligible big subscriptions are negative pace (or none are eligible), routing switches immediately to Cheaper Inference DeepSeek until an eligible big subscription recovers back to `>= 0` pp.
- `POST /api/plugins/model-routing/refresh` reads every provider immediately. It runs at most once a minute.
- Nothing changes which model a session uses yet.

## Enable

The plugin is bundled, but Hermes plugins are opt-in, so run `hermes plugins enable model-routing`. On the agent host, house-infra does this.

## Tests

    cd plugins/model-routing && python3 -I -m unittest discover -s tests
