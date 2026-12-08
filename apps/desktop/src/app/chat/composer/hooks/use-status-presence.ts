import { useCallback, useState, useSyncExternalStore } from 'react'

import { STATUS_STACK_AREAS } from '@/app/chat/composer/contrib'
import { statusRowPresent, subscribeStatusRows } from '@/app/chat/composer/status-stack/sections'
import { registry } from '@/contrib/registry'
import { $composerActionsBySession } from '@/store/composer-actions'
import { $statusItemsBySession } from '@/store/composer-status'
import { $durableStatusItemsByStoredSession } from '@/store/composer-status-durable'
import { $previewStatusBySession } from '@/store/preview-status'
import { $sessionControlBySession } from '@/store/session-control'
import { $sessionSubagentSummaryById } from '@/store/session-subagent-summary'
import { $retainedTodosBySession } from '@/store/todos'

/** Structural view of the per-session feeds — they hold different item
 *  types, and all this hook needs from each is "does this key have rows". */
interface PresenceFeed {
  get(): Record<string, undefined | unknown[]>
  listen(listener: () => void): () => void
}

const FEEDS: PresenceFeed[] = [
  $statusItemsBySession,
  $durableStatusItemsByStoredSession,
  $composerActionsBySession,
  $previewStatusBySession
]

// Contributed rows are the one non-store feed: the answer moves when a row
// registers, when one of its subscriptions fires, or (re-registered or not)
// when any area member changes.
const hasContributedRow = (sessionId: null | string) =>
  registry.getArea(STATUS_STACK_AREAS.rows).some(contribution => statusRowPresent(contribution, sessionId))

/** Store notifications render on their own; a row registration or one of its
 *  subscriptions also bumps `edition`, so the snapshot re-reads. */
const subscribe = (onChange: () => void, refresh: () => void) => {
  const offs = [
    ...FEEDS.map(feed => feed.listen(onChange)),
    $sessionControlBySession.listen(onChange),
    $sessionSubagentSummaryById.listen(onChange),
    $retainedTodosBySession.listen(onChange)
  ]

  const offRows = subscribeStatusRows(refresh)

  return () => {
    for (const off of offs) {
      off()
    }

    offRows()
  }
}

/**
 * Whether a session has any status items, micro actions, previews,
 * structured session controls (goal, loop, heartbeat), or a `statusStack.rows`
 * contribution that claims a row, as a coarse *edge*:
 * the boolean only flips when the stack appears/disappears.
 * ChatBar uses it to toggle a styling data-attr — subscribing to the whole
 * `$statusItemsBySession` (a `computed` that rebuilds the entire map) /
 * `$previewStatusBySession` maps re-rendered the ~1.4k ChatBar on every
 * per-item mutation (a subagent tick, a 5s background poll) and on churn in
 * OTHER sessions. The boolean snapshot bails out of all of that, re-rendering
 * only on the actual show/hide transition.
 */
export function useSessionStatusPresence(
  sessionId: string | null,
  busy = false,
  durableSessionId: null | string = null
): boolean {
  // A contributed row can appear between renders, and React may reuse this
  // commit's snapshot cache after the registry notified (it supports several
  // stores now), so each edition reads once more. No-op for the plain toggles.
  const [edition, setEdition] = useState(0)
  const refresh = useCallback(() => setEdition(current => current + 1), [])

  const snapshot = useCallback(() => {
    void edition

    // A contributed row claims the card for the session it names, and nothing
    // for the others: a split tile or a session-less draft adds no chrome.
    if (hasContributedRow(sessionId)) {
      return true
    }

    if (sessionId && FEEDS.some(feed => (feed.get()[sessionId]?.length ?? 0) > 0)) {
      return true
    }

    // The durable stored-id projection paints the tray before the runtime
    // rebinds; presence must agree with it or the styling edge flickers one
    // frame behind the stack.
    if (durableSessionId) {
      if (($durableStatusItemsByStoredSession.get()[durableSessionId]?.length ?? 0) > 0) {
        return true
      }

      if (($sessionSubagentSummaryById.get()[durableSessionId]?.activeCount ?? 0) > 0) {
        return true
      }
    }

    if (!sessionId) {
      return false
    }

    if (!busy && ($retainedTodosBySession.get()[sessionId]?.length ?? 0) > 0) {
      return true
    }

    const control = $sessionControlBySession.get()[sessionId]

    return Boolean(
      control?.error ||
      (control?.snapshot &&
        (control.snapshot.goal !== null || control.snapshot.loop !== null || control.snapshot.heartbeat !== null))
    )
  }, [busy, durableSessionId, edition, sessionId])

  const subscribeStore = useCallback(
    (onChange: () => void) => subscribe(onChange, refresh),
    [refresh]
  )

  return useSyncExternalStore(subscribeStore, snapshot)
}
