/**
 * The `composer.lock` contributor for a settled Projects thread: claims the
 * chat read-only and swaps the composer for one compact bottom bar. Follow up
 * starts a fresh thread on the settlement outcome; the settled thread never
 * reopens. General (the permanent project owner chat) is never a settled thread
 * session, so it is never locked.
 */

import { Badge, Button, Codicon, type ComposerLockClaim } from '@hermes/plugin-sdk'
import type { ReactNode } from 'react'

import { $projectsThreads, followUpFromSettlement, threadBySessionId } from './store'
import type { ProjectsThread } from './types'

// One stable claim per thread object, so re-resolving on an unrelated render
// hands the host the same `render` callback and never remounts the bar.
const lockClaims = new WeakMap<ProjectsThread, ComposerLockClaim>()

/** A settled thread session, never its parent (General) chat. */
export function settledThreadForSession(sessionId: null | string): ProjectsThread | null {
  const thread = threadBySessionId($projectsThreads.get(), sessionId)

  if (!thread || thread.state !== 'settled' || !thread.settlement) {
    return null
  }

  if (thread.threadSessionId === thread.parentSessionId) {
    return null
  }

  return thread
}

export function resolveSettledComposerLock(sessionId: null | string): ComposerLockClaim | null {
  const thread = settledThreadForSession(sessionId)

  if (!thread) {
    return null
  }

  let claim = lockClaims.get(thread)

  if (!claim) {
    claim = { readOnly: true, render: () => <SettledComposerBar thread={thread} /> }
    lockClaims.set(thread, claim)
  }

  return claim
}

export function SettledComposerBar({ thread }: { thread: ProjectsThread }): ReactNode {
  if (thread.state !== 'settled' || !thread.settlement) {
    return null
  }

  return (
    <div
      className="flex min-h-11 items-center gap-2 border-t border-(--ui-stroke-secondary) bg-(--ui-bg-quaternary)/60 px-3 py-2 text-xs"
      data-testid="projects-settled-composer-bar"
    >
      <Codicon aria-hidden name="lock" size="0.8125rem" />
      <span className="shrink-0 font-medium">Thread settled · Read-only</span>
      {thread.suggestedFolder ? (
        <Badge
          className="min-w-0 truncate"
          data-testid="projects-suggested-folder"
          size="xs"
          title={thread.suggestedFolder}
          variant="muted"
        >
          {thread.suggestedFolder}
        </Badge>
      ) : null}
      <Button
        className="ml-auto"
        onClick={() => followUpFromSettlement(thread.threadSessionId)}
        size="sm"
        type="button"
        variant="default"
      >
        Follow up
      </Button>
    </div>
  )
}
