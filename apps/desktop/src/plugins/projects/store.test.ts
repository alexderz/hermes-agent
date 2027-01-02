import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { ProjectsApiError } from './api'
import {
  $projectsFollowUpRequests,
  $projectsRolesState,
  $projectsScopeKey,
  $projectsThreads,
  $projectsWorkItems,
  activateProjectsScope,
  applyProjectsSnapshot,
  cachedProjectsSnapshot,
  followUpFromSettlement,
  openProjectsThread,
  projectsScopeKey,
  resetProjectsState,
  setProjectsActions,
  setProjectsThreads,
  setProjectsWorkItems,
  threadAtAnchor,
  threadAtOutcomeMessage,
  threadBySessionId,
  threadsAtAnchor,
  upsertProjectsThread
} from './store'
import type { ProjectsThread, ProjectsWorkItem } from './types'

function thread(overrides: Partial<ProjectsThread> = {}): ProjectsThread {
  return {
    anchorMessageId: 'anchor-1',
    messageCount: 3,
    parentSessionId: 'parent-1',
    projectId: 'project-1',
    state: 'open',
    threadSessionId: 'thread-1',
    ...overrides
  }
}

const settled: ProjectsThread = thread({
  anchorMessageId: 'anchor-settled',
  messageCount: 5,
  settlement: {
    consequential: true,
    evidenceRefs: ['build/report.txt'],
    outcome: 'Build verified; no release published.',
    outcomeMessageId: 'outcome-1',
    settledAt: '2027-01-01T12:00:00Z'
  },
  state: 'settled',
  suggestedFolder: 'project/.projects/threads/settled-1/',
  threadSessionId: 'settled-1'
})

const workItem: ProjectsWorkItem = {
  assignmentId: 'a1',
  attempt: 2,
  assigneeTitle: 'Builder',
  evidenceRefs: ['diff.patch'],
  lastMaterialChange: 'Build passed',
  linkedQuestionCount: 1,
  needsUser: true,
  nextOrWait: 'Review queued',
  outcome: 'Ship verified fix',
  projectId: 'project-1',
  status: 'waiting',
  supervisorTitle: 'Manager',
  waitKind: 'quota'
}

beforeEach(() => {
  resetProjectsState()
})

afterEach(() => {
  resetProjectsState()
  vi.clearAllMocks()
})

describe('projects store', () => {
  it('defaults to empty so stock views render no Projects DOM', () => {
    expect($projectsThreads.get()).toEqual([])
    expect($projectsWorkItems.get()).toEqual([])
    expect(threadAtAnchor([], 'parent-1', 'anchor-1')).toBeUndefined()
    expect(threadAtOutcomeMessage([], 'parent-1', 'outcome-1')).toBeUndefined()
    expect(threadBySessionId([], 'thread-1')).toBeUndefined()
  })

  it('queries threads by anchor, outcome message and session', () => {
    const openOnly = thread({
      anchorMessageId: 'anchor-open',
      settlement: undefined,
      state: 'open',
      threadSessionId: 'thread-2'
    })

    setProjectsThreads([
      thread(),
      thread({ anchorMessageId: 'anchor-2', threadSessionId: 'thread-3' }),
      openOnly,
      settled
    ])

    expect(threadAtAnchor($projectsThreads.get(), 'parent-1', 'anchor-1')?.threadSessionId).toBe('thread-1')
    expect(threadsAtAnchor($projectsThreads.get(), 'parent-1', 'anchor-1').map(row => row.threadSessionId)).toEqual([
      'thread-1'
    ])
    expect(threadsAtAnchor($projectsThreads.get(), 'parent-1', 'missing')).toEqual([])
    expect(threadAtAnchor($projectsThreads.get(), 'parent-1', 'missing')).toBeUndefined()
    expect(threadAtAnchor($projectsThreads.get(), null, 'anchor-1')).toBeUndefined()
    expect(threadBySessionId($projectsThreads.get(), 'thread-3')?.anchorMessageId).toBe('anchor-2')
    expect(threadBySessionId($projectsThreads.get(), null)).toBeUndefined()
    expect(threadAtOutcomeMessage($projectsThreads.get(), 'parent-1', 'outcome-1')?.threadSessionId).toBe('settled-1')
    expect(threadAtOutcomeMessage($projectsThreads.get(), 'parent-1', 'anchor-1')).toBeUndefined()
    expect(threadAtOutcomeMessage($projectsThreads.get(), null, 'outcome-1')).toBeUndefined()
  })

  it('upserts threads by threadSessionId', () => {
    upsertProjectsThread(thread())
    upsertProjectsThread(thread({ messageCount: 4, threadSessionId: 'thread-2' }))
    upsertProjectsThread(thread({ messageCount: 6 }))

    expect($projectsThreads.get().map(row => [row.threadSessionId, row.messageCount])).toEqual([
      ['thread-1', 6],
      ['thread-2', 4]
    ])
  })

  it('opens a thread through the bound action', () => {
    const onOpenThread = vi.fn()
    setProjectsActions({ onOpenThread })

    openProjectsThread(settled)

    expect(onOpenThread).toHaveBeenCalledWith(settled)
  })

  it('follow-up asks the bound action for a real thread and never mints a client-only thread', async () => {
    const onFollowUpFromSettlement = vi.fn(async () => undefined)
    setProjectsActions({ onFollowUpFromSettlement })
    setProjectsThreads([settled])

    const ok = await followUpFromSettlement('settled-1', 'Check the release notes')

    expect(ok).toBe(true)
    expect(onFollowUpFromSettlement).toHaveBeenCalledTimes(1)
    expect(onFollowUpFromSettlement).toHaveBeenCalledWith({
      anchorMessageId: 'outcome-1',
      fromThreadId: 'settled-1',
      outcome: settled.settlement?.outcome,
      parentSessionId: 'parent-1',
      request: 'Check the release notes'
    })

    const threads = $projectsThreads.get()
    const original = threads.find(row => row.threadSessionId === 'settled-1')

    expect(original).toEqual(settled)
    expect(original?.state).toBe('settled')
    expect(original?.messageCount).toBe(5)
    expect(threads).toHaveLength(1)
  })

  it('follow-up falls back to the anchor when no outcome message is recorded', async () => {
    const onFollowUpFromSettlement = vi.fn(async (_input: unknown) => undefined)
    setProjectsActions({ onFollowUpFromSettlement })
    setProjectsThreads([
      thread({
        settlement: { consequential: false, outcome: 'Informational', settledAt: '2027-01-01T12:00:00Z' },
        state: 'settled'
      })
    ])

    await followUpFromSettlement('thread-1')

    expect(onFollowUpFromSettlement.mock.calls[0][0]).toMatchObject({
      anchorMessageId: 'anchor-1',
      fromThreadId: 'thread-1'
    })
  })

  it('follow-up refuses open threads and unknown ids', async () => {
    const onFollowUpFromSettlement = vi.fn(async () => undefined)
    setProjectsActions({ onFollowUpFromSettlement })
    setProjectsThreads([thread()])

    expect(await followUpFromSettlement('thread-1')).toBe(false)
    expect(await followUpFromSettlement('missing')).toBe(false)
    expect(onFollowUpFromSettlement).not.toHaveBeenCalled()
    expect($projectsThreads.get()).toHaveLength(1)
  })

  it('follow-up ignores double-submits while a request is in flight', async () => {
    let resolveRequest!: () => void
    const onFollowUpFromSettlement = vi.fn(
      () =>
        new Promise<void>(resolve => {
          resolveRequest = resolve
        })
    )
    setProjectsActions({ onFollowUpFromSettlement })
    setProjectsThreads([settled])

    const first = followUpFromSettlement('settled-1')
    const second = followUpFromSettlement('settled-1')

    expect($projectsFollowUpRequests.get()['settled-1']).toEqual({ error: null, pending: true })
    expect(await second).toBe(false)
    expect(onFollowUpFromSettlement).toHaveBeenCalledTimes(1)

    resolveRequest()

    expect(await first).toBe(true)
    expect($projectsFollowUpRequests.get()['settled-1']).toEqual({ error: null, pending: false })
    expect($projectsThreads.get()).toEqual([settled])
  })

  it('follow-up surfaces a failure without opening or unlocking the settled thread', async () => {
    const onFollowUpFromSettlement = vi.fn(async () => {
      throw new ProjectsApiError(503, 'gateway_unavailable')
    })
    setProjectsActions({ onFollowUpFromSettlement })
    setProjectsThreads([settled])

    const ok = await followUpFromSettlement('settled-1')

    expect(ok).toBe(false)
    expect($projectsFollowUpRequests.get()['settled-1']).toEqual({
      error: 'Follow up is unavailable while the gateway is offline.',
      pending: false
    })
    expect($projectsThreads.get()).toEqual([settled])
    expect($projectsThreads.get()[0].state).toBe('settled')
  })

  it('follow-up reports an unavailable action instead of inventing a thread', async () => {
    setProjectsThreads([settled])

    expect(await followUpFromSettlement('settled-1')).toBe(false)
    expect($projectsFollowUpRequests.get()['settled-1']).toEqual({
      error: 'Follow-up is unavailable.',
      pending: false
    })
    expect($projectsThreads.get()).toEqual([settled])
  })

  it('stores work items', () => {
    setProjectsWorkItems([workItem])

    expect($projectsWorkItems.get()).toEqual([workItem])
  })

  it('isolates cached snapshots per (connectionId, profile) scope', () => {
    const defaultKey = projectsScopeKey(null, 'default')
    const peerKey = projectsScopeKey('remote-1', 'peer')

    expect(defaultKey).toBe('local::default')
    expect(peerKey).toBe('remote-1::peer')

    activateProjectsScope(defaultKey)
    applyProjectsSnapshot(defaultKey, { rolesState: null, threads: [settled], workItems: [workItem] })

    activateProjectsScope(peerKey)
    expect($projectsThreads.get()).toEqual([])
    expect($projectsWorkItems.get()).toEqual([])
    expect($projectsRolesState.get()).toBeNull()
    expect(cachedProjectsSnapshot(defaultKey)?.threads).toEqual([settled])

    // A late response for a scope that is no longer active updates only its cache.
    const peerThread = thread({ threadSessionId: 'peer-thread' })

    applyProjectsSnapshot(peerKey, { rolesState: null, threads: [peerThread], workItems: [] })
    activateProjectsScope(defaultKey)

    expect($projectsScopeKey.get()).toBe(defaultKey)
    expect($projectsThreads.get()).toEqual([settled])
    expect($projectsWorkItems.get()).toEqual([workItem])

    const stalePeerThread = thread({ threadSessionId: 'stale-peer-thread' })

    applyProjectsSnapshot(peerKey, { rolesState: null, threads: [stalePeerThread], workItems: [] })

    expect($projectsThreads.get()).toEqual([settled])
    expect(cachedProjectsSnapshot(peerKey)?.threads).toEqual([stalePeerThread])
  })
})
