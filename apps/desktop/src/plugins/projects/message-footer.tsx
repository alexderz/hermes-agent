/**
 * The `transcript.messageFooter` contributor: when an assistant message
 * anchors a Projects thread, its footer shows the thread's message count and a
 * lock when the thread is settled. Click-only: opens the thread. A parent-chat
 * message carrying a settlement outcome renders the settlement card instead.
 */

import { Codicon, type TranscriptMessageFooterProps, useValue } from '@hermes/plugin-sdk'
import type { ReactNode } from 'react'

import { SettlementCard } from './settlement-card'
import { $projectsThreads, openProjectsThread, threadAtOutcomeMessage, threadsAtAnchor } from './store'

export function messageCountLabel(count: number): string {
  return count === 1 ? '1 message' : `${count} messages`
}

export function ProjectsMessageFooter({ messageId, sessionId }: TranscriptMessageFooterProps): ReactNode {
  const threads = useValue($projectsThreads)
  const outcomeThread = threadAtOutcomeMessage(threads, sessionId, messageId)
  const anchored = threadsAtAnchor(threads, sessionId, messageId)

  if (!outcomeThread && anchored.length === 0) {
    return null
  }

  return (
    <>
      {outcomeThread ? <SettlementCard thread={outcomeThread} /> : null}
      {anchored.map(thread => {
        const count = messageCountLabel(thread.messageCount)
        const settled = thread.state === 'settled'
        const label = settled ? `Open settled thread · ${count} (read-only)` : `Open thread · ${count}`

        return (
          <button
            aria-label={label}
            className="inline-flex h-6 shrink-0 cursor-pointer items-center gap-1 rounded-md px-1.5 text-xs text-muted-foreground transition-colors hover:bg-accent hover:text-foreground"
            data-testid="projects-message-footer"
            key={thread.threadSessionId}
            onClick={() => openProjectsThread(thread)}
            type="button"
          >
            <span className="tabular-nums">{count}</span>
            {settled ? <Codicon aria-hidden name="lock" size="0.75rem" /> : null}
          </button>
        )
      })}
    </>
  )
}
