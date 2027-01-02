/**
 * This renderer's Projects state. Empty by default — a stock session with no
 * linked threads or supervised work renders zero extra DOM. All reads are pure
 * helpers so tests and surfaces agree on one lookup order. Live state is kept
 * per `(connectionId, profile)` scope so switching profiles never bleeds.
 */

import { atom } from 'nanostores'

import { followUpErrorMessage } from './api'
import { normalizeConnectionName, normalizeProfileName } from './roles'
import type { ProjectsFollowUpInput, ProjectsRolesState, ProjectsThread, ProjectsWorkItem } from './types'

export const $projectsThreads = atom<readonly ProjectsThread[]>([])
export const $projectsWorkItems = atom<readonly ProjectsWorkItem[]>([])
export const $projectsRolesState = atom<null | ProjectsRolesState>(null)
/** Active `(connectionId, profile)` scope key the state atoms mirror. */
export const $projectsScopeKey = atom('')

export interface ProjectsFollowUpRequestState {
  error: null | string
  pending: boolean
}

export const $projectsFollowUpRequests = atom<Record<string, ProjectsFollowUpRequestState>>({})

export interface ProjectsSnapshot {
  rolesState: null | ProjectsRolesState
  threads: readonly ProjectsThread[]
  workItems: readonly ProjectsWorkItem[]
}

const scopedSnapshots = new Map<string, ProjectsSnapshot>()

export function projectsScopeKey(connectionId: unknown, profile: unknown): string {
  return `${normalizeConnectionName(connectionId)}::${normalizeProfileName(profile)}`
}

export function cachedProjectsSnapshot(scopeKey: string): ProjectsSnapshot | undefined {
  return scopedSnapshots.get(scopeKey)
}

export function clearProjectsSnapshots(): void {
  scopedSnapshots.clear()
}

/** Point the live atoms at one scope, restoring that scope's cached snapshot
 *  (or clearing to empty) before a fresh fetch lands. */
export function activateProjectsScope(scopeKey: string): void {
  $projectsScopeKey.set(scopeKey)
  const snapshot = scopedSnapshots.get(scopeKey)
  $projectsThreads.set(snapshot ? snapshot.threads : [])
  $projectsWorkItems.set(snapshot ? snapshot.workItems : [])
  $projectsRolesState.set(snapshot ? snapshot.rolesState : null)
}

/** Store a scope's snapshot in the cache and paint it only when that scope is
 *  still active (stale scope responses never bleed into the current view). */
export function applyProjectsSnapshot(scopeKey: string, snapshot: ProjectsSnapshot): void {
  scopedSnapshots.set(scopeKey, snapshot)

  if ($projectsScopeKey.get() !== scopeKey) {
    return
  }

  $projectsThreads.set(snapshot.threads)
  $projectsWorkItems.set(snapshot.workItems)
  $projectsRolesState.set(snapshot.rolesState)
}

export interface ProjectsActions {
  /** Open a thread's conversation (or reveal its settled read-only transcript). */
  onOpenThread?: (thread: ProjectsThread) => void
  /** A settled thread asked for a follow-up: create the fresh thread on the
   *  backend. Never reopens the settled one. */
  onFollowUpFromSettlement?: (input: ProjectsFollowUpInput) => Promise<unknown> | void
}

let actions: ProjectsActions = {}

export function setProjectsActions(next: ProjectsActions): void {
  actions = next
}

export function resetProjectsState(): void {
  actions = {}
  scopedSnapshots.clear()
  $projectsScopeKey.set('')
  $projectsThreads.set([])
  $projectsWorkItems.set([])
  $projectsRolesState.set(null)
  $projectsFollowUpRequests.set({})
}

export function setProjectsThreads(threads: readonly ProjectsThread[]): void {
  $projectsThreads.set(threads)
}

export function setProjectsWorkItems(items: readonly ProjectsWorkItem[]): void {
  $projectsWorkItems.set(items)
}

export function setProjectsRolesState(state: null | ProjectsRolesState): void {
  $projectsRolesState.set(state)
}

function upsertThreadInList(current: readonly ProjectsThread[], thread: ProjectsThread): ProjectsThread[] {
  const index = current.findIndex(row => row.threadSessionId === thread.threadSessionId)

  if (index === -1) {
    return [...current, thread]
  }

  const next = [...current]
  next[index] = thread
  return next
}

/** Update a scope's cached snapshot in place without touching the live atoms. */
export function cacheProjectsThreadInScope(scopeKey: string, thread: ProjectsThread): void {
  const snapshot = scopedSnapshots.get(scopeKey) ?? { rolesState: null, threads: [], workItems: [] }

  scopedSnapshots.set(scopeKey, {
    ...snapshot,
    threads: upsertThreadInList(snapshot.threads, thread)
  })
}

export function upsertProjectsThread(thread: ProjectsThread): void {
  $projectsThreads.set(upsertThreadInList($projectsThreads.get(), thread))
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

function setFollowUpRequest(threadId: string, state: ProjectsFollowUpRequestState | null): void {
  const current = $projectsFollowUpRequests.get()
  const next = { ...current }

  if (state === null) {
    delete next[threadId]
  } else {
    next[threadId] = state
  }

  $projectsFollowUpRequests.set(next)
}

/**
 * Ask the backend to create a fresh thread anchored on a settled thread's
 * outcome message. No client-only thread is ever minted: the plugin upserts the
 * real backend thread on success. In-flight double-submits are ignored and
 * failures surface an accessible message without touching the settled thread.
 */
export function followUpFromSettlement(threadId: string, request = ''): Promise<boolean> {
  const threads = $projectsThreads.get()
  const source = threads.find(thread => thread.threadSessionId === threadId)

  if (!source || source.state !== 'settled' || !source.settlement) {
    return Promise.resolve(false)
  }

  if ($projectsFollowUpRequests.get()[threadId]?.pending) {
    return Promise.resolve(false)
  }

  const action = actions.onFollowUpFromSettlement

  if (!action) {
    setFollowUpRequest(threadId, { error: 'Follow-up is unavailable.', pending: false })
    return Promise.resolve(false)
  }

  const anchorMessageId = source.settlement.outcomeMessageId ?? source.anchorMessageId
  const input: ProjectsFollowUpInput = {
    anchorMessageId,
    fromThreadId: source.threadSessionId,
    outcome: source.settlement.outcome,
    parentSessionId: source.parentSessionId,
    request
  }

  setFollowUpRequest(threadId, { error: null, pending: true })

  let result: Promise<unknown> | void

  try {
    result = action(input)
  } catch (error) {
    setFollowUpRequest(threadId, { error: followUpErrorMessage(error), pending: false })
    return Promise.resolve(false)
  }

  if (!result || typeof (result as Promise<unknown>).then !== 'function') {
    setFollowUpRequest(threadId, { error: null, pending: false })
    return Promise.resolve(true)
  }

  return Promise.resolve(result).then(
    () => {
      setFollowUpRequest(threadId, { error: null, pending: false })
      return true
    },
    error => {
      setFollowUpRequest(threadId, { error: followUpErrorMessage(error), pending: false })
      return false
    }
  )
}
