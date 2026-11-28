# Comparables — Session Roles

How other agent tools attach reusable behavioral roles to sessions, what works well, and what we deliberately reject for Hermes.

---

## 1. Claude Code — Custom Subagents & Output Styles

- **Mechanism:** Claude Code stores named agent definitions as markdown files (`.claude/agents/<name>.md` or `~/.claude/agents/<name>.md`) with YAML frontmatter and a markdown system-prompt body, plus named **output styles** (`~/.claude/output-styles/<name>.md`) that replace or augment the system prompt for an entire session via `/output-style <name>`.
- **Strengths:**
  - **One markdown file per role.** Plain-text, human-readable, diffable, and trivial to edit in chat or a text editor without touching JSON/YAML config.
  - **Clean in-chat switching.** A single short slash command (`/output-style <name>`) binds or clears the role for the current conversation without restarting the client.
  - **System-prompt placement.** Instructions sit in the system prompt rather than being repeated as noisy user-turn wrappers.
- **What we steal:**
  - One markdown file per named role under a profile-scoped directory (`<HERMES_HOME>/plugin-data/session-roles/roles/<name>.md`).
  - Short slash command ergonomics (`/role <name>`, `/role off`, `/role show`, `/role list`).
- **What we won't copy:**
  - **Project-directory role files (`.claude/agents/`)**: Operator requirement settles profile-scoped storage only — no repo-local role files that could silently override operator posture or inject untrusted prompts from cloned repositories.
  - **Frontmatter tool/model overrides**: Roles in Slice 1 are pure behavioral prompt instructions, not toolset or model profiles (keeping tool pins and prefix caching intact).

---

## 2. Cursor — Custom Modes & `.cursor/rules`

- **Mechanism:** Cursor separates **Custom Modes** (per-chat named behavioral modes chosen in the composer dropdown, carrying custom system instructions) from **Project Rules** (`.cursor/rules/*.mdc`, glob- or folder-scoped prompt blocks injected automatically based on open files).
- **Strengths:**
  - **Visible active mode per chat.** The user can always tell at a glance which mode governs a conversation without having to ask the model.
  - **Central edit applies to the named mode.** Updating a mode's instructions updates the single named definition rather than forcing copy-paste across chats.
- **What we steal:**
  - **Glanceable per-session role indicator** directly on each tagged chat in the sidebar (`apps/desktop`'s `SESSION_ROW_AREAS`), paired with `/role show` inside the chat.
  - **Single central definition per role** with live propagation to all sessions holding that role.
- **What we won't copy:**
  - **Folder/glob auto-inheritance (`.cursor/rules`)**: Explicitly forbidden. Two chats in the same repository often have opposite roles (`project-owner` vs. `orchestrator` vs. ad-hoc scratch chat). Folder-based inheritance blurs that boundary and leaks instructions into scratch sessions.
  - **Stacking multiple active rules simultaneously**: A session holds **at most one** role at a time so behavioral posture is unambiguous and prompt size stays bounded.

---

## 3. Zed — Assistant Profiles

- **Mechanism:** Zed's Agent Panel defines named **Profiles** (e.g., `Write`, `Ask`, `Minimal`, plus user-defined profiles) bound per thread. Switching profiles updates the thread's behavioral posture without changing the workspace.
- **Strengths:**
  - **Explicit per-thread binding.** Each conversation thread owns its own profile; opening a new scratch thread does not inherit another thread's specialized role.
  - **Compact inline badge.** Profile identity is shown as a small, non-intrusive label alongside the thread rather than taking over the chrome.
- **What we steal:**
  - **Strict per-conversation binding** (one role per conversation lineage, zero ambient bleed into sibling chats or scratch sessions).
  - **Compact label typography** suited to narrow viewports (390px phone sidebar) without crowding the conversation title.
- **What we won't copy:**
  - **Coupling behavioral roles to tool/permission presets.** Hermes already has toolsets, `/yolo`, and profiles for capability/permission boundaries. Mixing tool permissions into roles would duplicate core machinery and invalidate `tools[]` pins.

---

## 4. Hermes Native — `register_system_prompt_section` & `request_prompt_refresh`

- **Mechanism:** Hermes core already provides `ctx.register_system_prompt_section(id, content, position="after_memory", max_chars=4000)` (`hermes_cli/plugins_context.py:829-855`) and `persistence.sessions.request_prompt_refresh(session_id)` (`agent/prompt_refresh.py:1-129`, `hermes_cli/sessions_cmd.py:1378-1406`).
- **Strengths:**
  - **Prompt-cache-safe by construction.** Core renders plugin sections once per session, freezes them in the stored system prompt, and re-renders only at compaction (`agent/conversation_compression.py:3038`) or explicit prompt refresh (`agent/prompt_refresh.py:99`).
  - **Zero overhead for unassigned sessions.** Returning `""` injects zero bytes and no `## Plugin Context:` heading (`hermes_cli/plugins_dispatch.py:714-716`).
  - **Next-turn-only live refresh.** `request_prompt_refresh` stamps an epoch in `state.db` that rebuilds each target session's prompt once at the start of its next turn — never mutating an in-flight turn.
- **What we steal (build directly on):**
  - The entire injection, freezing, persistence-recovery, and next-turn refresh lifecycle comes straight from core's existing primitives rather than inventing a parallel `pre_llm_call` injector.
- **What we guard against:**
  - Core's `_render_prompt_section_text` **silently skips** sections whose stripped length exceeds `4,000` chars (`hermes_cli/plugins_dispatch.py:720-722`) or that contain `<!-- hermes-plugin-sections:start/end -->` (`:717-719`). Our write path validates both upfront and refuses loudly, and our prompt-section callback re-validates on read so externally hand-edited files fail loudly (ERROR log + visible `invalid_reason` in `/role show`, `/role list`, and `plugin.session-roles.state`) instead of dropping silently.
  - Core's `conversation_id(agent)` stamps `_inherited_conversation_id` onto `delegate_task` children (`tools/delegate_tool.py:365`) and `background_review` forks (`agent/background_review.py:1117`). Our resolver must explicitly exclude delegates and side agents so parent roles never leak into workers.
