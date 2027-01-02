/**
 * Composer contribution surface — every seam of the composer is hook-into-able
 * through the SAME registry schema as every other surface (statusbar, titlebar,
 * panes, layouts):
 *
 *   render areas (`render`):  composer.top       — banner strip above the input
 *                             composer.bottom    — row below the input grid
 *                             composer.underside — floating strip BELOW the
 *                                                  whole composer (no chrome)
 *                             composer.leading   — inline after the "+" menu
 *                             composer.actions   — the tool lane, beside Send
 *
 * A control in `leading` or `actions` still takes the card's two-row layout while it is registered:
 * the field keeps a row of its own and `+`/the tool lane take the next one, so a plugin's icons
 * never squeeze the input or truncate the model name into one row. Unregistering the last one
 * restores the single-row pill.
 *
 *   data kinds (`data`):      composer.middleware    (ComposerMiddleware)
 *                             composer.attachments   (ComposerAttachmentProvider)
 *                             composer.microActions  (ComposerMicroActionProvider)
 *                             composer.contextMenu   (ComposerContextMenuProvider)
 *
 * Core keeps ownership of the transcript, input, and submit engine — these
 * seams AUGMENT the composer, they never replace it. Middleware runs as an
 * ordered async chain around the app's onSubmit: each handler may rewrite the
 * draft, pass it through, or cancel the send by returning null.
 */

import { type ReactNode, useEffect, useMemo, useRef, useState } from 'react'

import { useContributions } from '@/contrib/react/use-contributions'
import { registry } from '@/contrib/registry'
import type { Contribution } from '@/contrib/types'
import type { TodoItem } from '@/lib/todos'
import type { ComposerAttachment } from '@/store/composer'
import type { ComposerAction } from '@/store/composer-actions'

/** The composer lock seam: a provider claims a chat read-only and swaps the
 *  composer for its own bottom bar (checked after the free-tier hard stops). */
export const COMPOSER_LOCK_AREA = 'composer.lock'

export const COMPOSER_AREAS = {
  top: 'composer.top',
  bottom: 'composer.bottom',
  underside: 'composer.underside',
  leading: 'composer.leading',
  actions: 'composer.actions',
  lock: COMPOSER_LOCK_AREA,
  middleware: 'composer.middleware',
  attachments: 'composer.attachments',
  microActions: 'composer.microActions',
  atCompletions: 'composer.atCompletions',
  modelPill: 'composer.modelPill',
  /** Render-only inline label beside the model name inside the composer model pill.
   *  Reads the pill's session through `useComposerSession()`. Non-compact pill only;
   *  return `null` to add nothing. Must be non-interactive (it sits inside the pill
   *  button) and must not widen past a short compact label. */
  modelPillTrail: 'composer.modelPillTrail',
  contextMenu: 'composer.contextMenu'
} as const

/** What a `composer.lock` provider is given: the chat the composer belongs to
 *  (stored id when known, else the runtime id; null for a draft). */
export interface ComposerLockContext {
  sessionId: null | string
}

/** What a `composer.lock` provider returns to claim a chat read-only. `render`
 *  returns the contributor's read-only bottom bar (hook-free: return an element).
 *  The host feeds `readOnly` into the transcript access gates and swaps the
 *  composer for that bar. */
export interface ComposerLockClaim {
  readOnly: true
  render: () => ReactNode
}

/** Payload of a `composer.lock` data contribution. `resolve` runs per session
 *  during render; return a claim or null. A throwing provider declines.
 *  `subscribe` fires `onChange` when resolve()'s answer can have changed. */
export interface ComposerLockProvider {
  resolve: (ctx: ComposerLockContext) => ComposerLockClaim | null
  subscribe?: (onChange: () => void) => () => void
}

/** The first provider claiming this session read-only, or null. A claim only
 *  counts when it says `readOnly: true` and brings a render. Free-tier hard
 *  stops still outrank it at the host (`composerLockReadOnly`). */
export function resolveComposerLock(
  contributions: readonly Contribution[],
  sessionId: null | string,
  // Re-evaluation counter from `useComposerLock`; keeps memoized callers fresh.
  _revision = 0
): ComposerLockClaim | null {
  if (!sessionId) {
    return null
  }

  for (const contribution of contributions) {
    const provider = contribution.data as ComposerLockProvider | undefined

    if (typeof provider?.resolve !== 'function') {
      continue
    }

    try {
      const claim = provider.resolve({ sessionId })

      if (claim?.readOnly === true && typeof claim.render === 'function') {
        return claim
      }
    } catch {
      // Decline on throw: the next provider, then the stock composer, wins.
    }
  }

  return null
}

/** Free-tier hard stops win over a plugin composer lock. */
export function composerLockReadOnly(claim: ComposerLockClaim | null, freeTierReadOnly: boolean): boolean {
  return freeTierReadOnly || claim?.readOnly === true
}

/** The `composer.lock` claim for this session, re-evaluated whenever a provider's
 *  `subscribe` says its answer moved. Null renders the exact stock composer. */
export function useComposerLock(sessionId: null | string): ComposerLockClaim | null {
  const contributions = useContributions(COMPOSER_AREAS.lock)
  const [revision, bumpRevision] = useState(0)
  const claim = useMemo(
    () => resolveComposerLock(contributions, sessionId, revision),
    [contributions, sessionId, revision]
  )
  const claimRef = useRef(claim)

  claimRef.current = claim

  useEffect(() => {
    const disposers: Array<() => void> = []

    for (const contribution of contributions) {
      const provider = contribution.data as ComposerLockProvider | undefined

      if (typeof provider?.subscribe !== 'function') {
        continue
      }

      try {
        const dispose = provider.subscribe(() => bumpRevision(value => value + 1))

        if (typeof dispose === 'function') {
          disposers.push(dispose)
        }
      } catch {
        // A provider that cannot subscribe simply won't re-trigger evaluation.
      }
    }

    // Close the render-to-subscribe gap: a provider update between the render
    // snapshot and subscription installation would otherwise wait for the next event.
    const latest = resolveComposerLock(contributions, sessionId)

    if (latest !== claimRef.current) {
      bumpRevision(value => value + 1)
    }

    return () => disposers.forEach(dispose => dispose())
  }, [contributions, sessionId])

  return claim
}

/** Rows inside the status card above the composer. Unlike `COMPOSER_AREAS`
 *  this area's host is the status stack, not the composer surface itself. */
export const STATUS_STACK_AREAS = {
  rows: 'statusStack.rows'
} as const

/** What a `statusStack.rows` row is given: the composer session it sits in
 *  (null for a draft with no runtime session yet). */
export interface StatusStackRowProps {
  sessionId: null | string
}

/** Payload of a `statusStack.rows` data contribution: one row above the
 *  queue inside the status card, for ONE composer session. `present()` runs
 *  during render and inside the composer's presence check (so it must be
 *  hook-free); when it answers false the host adds no section, so an empty
 *  contribution collapses the card exactly as if it had never registered. A
 *  throwing `present()` counts as false; a throwing `render()` is contained by
 *  the host's boundary. `subscribe` is for a claim that moves without a new
 *  registration. */
export interface StatusStackRowContribution {
  present: (sessionId: null | string) => boolean
  render: (props: StatusStackRowProps) => ReactNode
  /** Fires `onChange` when `present(sessionId)` can have changed. */
  subscribe?: (onChange: () => void) => () => void
}

/** What a `composer.contextMenu` provider sees when the user right-clicks the
 *  composer: the word under the caret and the selection INSIDE the composer,
 *  nothing else — no element, no range, no other field's text. Every field
 *  is a standing compatibility promise to the plugins reading it. */
export interface ComposerContextMenuContext {
  /** Selected composer text at the click ('' when the caret is collapsed). */
  readonly selection: string
  /** The word under the caret (or at the selection's start), or null. */
  readonly word: null | string
}

/** Handed to an item's `onSelect` after the menu has closed and the composer
 *  has the caret back. */
export interface ComposerContextMenuAction extends ComposerContextMenuContext {
  /** Replace the right-clicked `word` with `text` (one line). Works once, and
   *  only while the composer still holds that word where it was — false
   *  otherwise, never an edit somewhere else. */
  replaceWord: (text: string) => boolean
}

/** One row the app renders for a plugin in the composer's context menu. */
export interface ComposerContextMenuItem {
  /** Plain text; control characters are stripped and it is clamped. */
  label: string
  disabled?: boolean
  onSelect: (action: ComposerContextMenuAction) => void
}

/** Payload of a `composer.contextMenu` data contribution. `items` runs once
 *  per right-click on the composer; return `[]` for "nothing from me". The
 *  app renders each plugin's rows as its own section (plugins ordered by id,
 *  at most six rows each) between its own spell-check rows and the edit verbs. */
export interface ComposerContextMenuProvider {
  items: (context: ComposerContextMenuContext) => ComposerContextMenuItem[]
}

export interface ComposerDraft {
  /** What the agent receives. */
  text: string
  attachments?: ComposerAttachment[]
  /** What the user typed, when a middleware gave `text` context meant for the agent only: the
   *  chat shows and stores this, and the agent still receives `text`. */
  userText?: string
}

/**
 * The context a middleware added for the agent only: what follows the user's own words
 * (`userText`) in the agent's copy (`text`), or '' when the chain rewrote those words.
 */
export function agentOnlyNote(draft: ComposerDraft): string {
  const typed = draft.userText

  return typed !== undefined && draft.text.length > typed.length && draft.text.startsWith(typed)
    ? draft.text.slice(typed.length)
    : ''
}

/** Payload of a `composer.middleware` data contribution. */
export interface ComposerMiddleware {
  /** Rewrite (return a draft), pass through (same draft), or cancel (null). */
  handler: (draft: ComposerDraft) => ComposerDraft | null | Promise<ComposerDraft | null>
}

/** One row a `composer.atCompletions` source offers for the current query. */
export interface ComposerAtCompletionItem {
  /** Text inserted into the draft when picked (e.g. `@researcher`). */
  insert: string
  /** Row label; defaults to `insert`. */
  display?: string
  /** Secondary line (e.g. "Bot · Homelab"). */
  meta?: string
  /** Icon slug understood by the completion popover; defaults to 'simple'. */
  icon?: string
  /** Other `@handle` texts that resolve to the SAME target as `insert` —
   *  e.g. a bot's raw profile name alongside the title slug it is listed
   *  under. The `@` popover drops a gateway row whose handle is claimed
   *  here, so one routable identity is never offered twice under two
   *  labels. Only claim handles this row really owns. */
  handles?: string[]
}

/** Payload of a `composer.atCompletions` data contribution — an extra source
 *  merged into the composer's `@` popover ABOVE the path/reference results.
 *  `query` is the text typed after `@` (no leading `@`). Sources must be
 *  fast and synchronous-ish (called per keystroke after the debounce); slow
 *  lookups belong behind the source's own cache. */
export interface ComposerAtCompletionSource {
  provide: (query: string) => ComposerAtCompletionItem[]
}

export interface ComposerAttachmentContext {
  insertText: (text: string) => void
}

/** Payload of a `composer.attachments` data contribution — an entry in the
 *  composer's "+" attach menu. */
export interface ComposerAttachmentProvider {
  label: string
  /** Codicon name for the menu row. Defaults to `plug`. */
  icon?: string
  run: (ctx: ComposerAttachmentContext) => void | Promise<void>
}

/**
 * Run the ordered middleware chain over a draft. Contributions execute in
 * registry order (`order`, then registration order); the first `null` wins
 * and cancels the send. A throwing handler is treated as pass-through so a
 * broken plugin can't eat messages.
 */
export async function runComposerMiddleware(draft: ComposerDraft): Promise<ComposerDraft | null> {
  let current = draft

  for (const contribution of registry.getArea(COMPOSER_AREAS.middleware)) {
    const middleware = contribution.data as ComposerMiddleware | undefined

    if (!middleware?.handler) {
      continue
    }

    try {
      const next = await middleware.handler(current)

      if (next === null) {
        return null
      }

      current = next
    } catch {
      // Pass-through: a faulty middleware must never swallow the message.
    }
  }

  return current
}

/** The agent-only note the middleware chain gives a message the user already sent, for a resend
 *  (regenerate, restore, edit) that does not pass through the composer. */
export async function agentOnlyNoteFor(text: string): Promise<string> {
  const draft = await runComposerMiddleware({ text })

  return draft?.userText === text ? agentOnlyNote(draft) : ''
}

/** Attach-menu entries contributed by plugins/core, with stable render keys. */
export function useComposerAttachmentProviders(): Array<ComposerAttachmentProvider & { key: string }> {
  return useContributions(COMPOSER_AREAS.attachments)
    .map(c => ({ key: `${c.source ?? 'core'}:${c.id}`, ...(c.data as ComposerAttachmentProvider) }))
    .filter(p => Boolean(p.label && p.run))
}

/**
 * Payload of a `composer.microActions` data contribution — the pill strip at
 * the top of the composer's overlay lane.
 *
 * `resolve` is called with the live session context and returns the badges to
 * show right now, or `[]` for "nothing from me". Returning a list rather than
 * a static badge is what lets a provider be conditional ("only while idle",
 * "only with unfinished tasks") without a reactive `when()`, which the
 * registry deliberately doesn't offer.
 */
export interface ComposerMicroActionProvider {
  resolve: (ctx: ComposerMicroActionContext) => ComposerAction[]
}

/** What a micro-action provider gets to branch on. Deliberately small: every
 *  field here is a standing compatibility promise to the plugins using it. */
export interface ComposerMicroActionContext {
  /** A turn is currently running in this session. */
  busy: boolean
  sessionId: string
  /** Live todo list for the session (empty when there is none). */
  todos: readonly TodoItem[]
}

/** Micro-action providers, memoised against the registry's own stable
 *  snapshot — the strip re-resolves on every composer render, so a fresh array
 *  here would defeat that. */
export function useComposerMicroActionProviders(): ComposerMicroActionProvider[] {
  const contributions = useContributions(COMPOSER_AREAS.microActions)

  return useMemo(
    () => contributions.map(c => c.data as ComposerMicroActionProvider).filter(p => typeof p?.resolve === 'function'),
    [contributions]
  )
}

/** What a model-pill label provider gets to branch on. Deliberately small:
 *  every field here is a standing compatibility promise to the plugins using it. */
export interface ComposerModelPillContext {
  /** The model slug the pill would show. */
  model: string
  /** The session's live reasoning effort ('' when the model has none). */
  reasoningEffort: string
  /** Compact mode skips label providers; normal-height touch shows the core model name. */
  compact: boolean
}

/** Payload of a `composer.modelPill` data contribution — the pill's label text.
 *  Return the label to show, or `null` to let the next provider (then the core
 *  label) win. The pill keeps its chrome and menu; only the label changes. */
export interface ComposerModelPillProvider {
  label: (ctx: ComposerModelPillContext) => null | string
}

/** The first provider-supplied pill label, or `null` for the core label. A
 *  throwing provider is treated as declining — a broken plugin can't blank the
 *  pill. */
export function useComposerModelPillLabel({
  compact,
  model,
  reasoningEffort
}: ComposerModelPillContext): null | string {
  const contributions = useContributions(COMPOSER_AREAS.modelPill)

  // Memoised on the primitive fields (the caller builds a fresh ctx object
  // every render) so providers run only when the registry or the pill's
  // inputs actually change — a plugin's label() must not run per keystroke.
  return useMemo(() => {
    if (compact) {
      return null
    }

    const ctx: ComposerModelPillContext = { compact, model, reasoningEffort }

    for (const contribution of contributions) {
      const provider = contribution.data as ComposerModelPillProvider | undefined

      try {
        const label = provider?.label?.(ctx)

        // Only a non-empty string is a label. ModelPill renders the value
        // straight into JSX with no error boundary, so an object/array/number
        // from a plugin would throw and blank the composer — treat it as declining.
        if (typeof label === 'string' && label.trim() !== '') {
          return label
        }
      } catch {
        // Decline on throw: the next provider, then the core label, wins.
      }
    }

    return null
  }, [contributions, compact, model, reasoningEffort])
}
