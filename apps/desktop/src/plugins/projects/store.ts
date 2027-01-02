/**
 * This renderer's Projects state. Empty by default — a stock session with no
 * linked threads or supervised work renders zero extra DOM. All reads are pure
 * helpers so tests and surfaces agree on one lookup order.
 */

import { randomUuid } from '@hermes/plugin-sdk'
import { atom } from 'nanostores'

import type { ProjectsFollowUpInput, ProjectsThread, ProjectsWorkItem } from './types'

export const $projectsThreads = atom<readonly ProjectsThread[]>([])
export const $projectsWorkItems = atom<readonly ProjectsWorkItem[]>([])

export interface ProjectsActions {
  /** Open a thread's conversation (or reveal its settled read-only transcript). */
  onOpenThread?: (thread: ProjectsThread) => void
  /** A settled thread asked for a follow-up: create the fresh thread. Never
   *  reopens the settled one. */
  onFollowUpFromSettlement?: (input: ProjectsFollowUpInput, thread: ProjectsThread) => void
}

let actions: ProjectsActions = {}

export function setProjectsActions(next: ProjectsActions): void {
  actions = next
}

export function resetProjectsState(): void {
  actions = {}
  $projectsThreads.set([])
  $projectsWorkItems.set([])
}

export function setProjectsThreads(threads: readonly ProjectsThread[]): void {
  $projectsThreads.set(threads)
}

export function setProjectsWorkItems(items: readonly ProjectsWorkItem[]): void {
  $projectsWorkItems.set(items)
}

export function upsertProjectsThread(thread: ProjectsThread): void {
  const current = $projectsThreads.get()
  const index = current.findIndex(row => row.threadSessionId === thread.threadSessionId)

  if (index === -1) {
    $projectsThreads.set([...current, thread])
    return
  }

  const next = [...current]
  next[index] = thread
  $projectsThreads.set(next)
}

/** The thread anchored to one message of a parent session (latest wins). */
export function threadAtAnchor(
  threads: readonly ProjectsThread[],
  parentSessionId: null | string,
  anchorMessageId: null | string
): ProjectsThread | undefined {
  return threadsAtAnchor(threads, parentSessionId, anchorMessageId).at(-1)
}

/** All threads anchored to one message of a parent session, in store order. */
export function threadsAtAnchor(
  threads: readonly ProjectsThread[],
  parentSessionId: null | string,
  anchorMessageId: null | string
): ProjectsThread[] {
  if (!parentSessionId || !anchorMessageId) {
    return []
  }

  return threads.filter(
    thread => thread.parentSessionId === parentSessionId && thread.anchorMessageId === anchorMessageId
  )
}

/** The settled thread whose outcome landed on one parent-chat message. */
export function threadAtOutcomeMessage(
  threads: readonly ProjectsThread[],
  parentSessionId: null | string,
  messageId: null | string
): ProjectsThread | undefined {
  if (!parentSessionId || !messageId) {
    return undefined
  }

  return threads.findLast(
    thread =>
      thread.state === 'settled' &&
      thread.parentSessionId === parentSessionId &&
      thread.settlement?.outcomeMessageId === messageId
  )
}

/** The Projects thread a session id belongs to, if any. */
export function threadBySessionId(
  threads: readonly ProjectsThread[],
  sessionId: null | string
): ProjectsThread | undefined {
  if (!sessionId) {
    return undefined
  }

  return threads.find(thread => thread.threadSessionId === sessionId)
}

export function openProjectsThread(thread: ProjectsThread): void {
  actions.onOpenThread?.(thread)
}

/**
 * Start a brand-new thread anchored on a settled thread's outcome message,
 * carrying the outcome and the new request. The settled thread is never
 * reopened or mutated.
 */
export function followUpFromSettlement(threadId: string, request = ''): ProjectsThread | null {
  const threads = $projectsThreads.get()
  const source = threads.find(thread => thread.threadSessionId === threadId)

  if (!source || source.state !== 'settled' || !source.settlement) {
    return null
  }

  const anchorMessageId = source.settlement.outcomeMessageId ?? source.anchorMessageId
  const next: ProjectsThread = {
    anchorMessageId,
    messageCount: 0,
    parentSessionId: source.parentSessionId,
    projectId: source.projectId,
    state: 'open',
    threadSessionId: `projects-followup:${randomUuid()}`
  }

  $projectsThreads.set([...threads, next])
  actions.onFollowUpFromSettlement?.(
    {
      anchorMessageId,
      fromThreadId: source.threadSessionId,
      outcome: source.settlement.outcome,
      parentSessionId: source.parentSessionId,
      request
    },
    next
  )

  return next
}
