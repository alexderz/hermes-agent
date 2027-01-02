import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import {
  $projectsThreads,
  $projectsWorkItems,
  followUpFromSettlement,
  openProjectsThread,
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

  it('follow-up starts a new open thread anchored on the outcome message and never reopens the settled thread', () => {
    const onFollowUpFromSettlement = vi.fn()
    setProjectsActions({ onFollowUpFromSettlement })
    setProjectsThreads([settled])

    const next = followUpFromSettlement('settled-1', 'Check the release notes')

    expect(next).not.toBeNull()
    expect(next?.state).toBe('open')
    expect(next?.parentSessionId).toBe('parent-1')
    expect(next?.projectId).toBe('project-1')
    expect(next?.anchorMessageId).toBe('outcome-1')
    expect(next?.threadSessionId).not.toBe('settled-1')

    const threads = $projectsThreads.get()
    const original = threads.find(row => row.threadSessionId === 'settled-1')

    expect(original).toEqual(settled)
    expect(original?.state).toBe('settled')
    expect(original?.messageCount).toBe(5)
    expect(threads).toHaveLength(2)

    expect(onFollowUpFromSettlement).toHaveBeenCalledWith(
      {
        anchorMessageId: 'outcome-1',
        fromThreadId: 'settled-1',
        outcome: settled.settlement?.outcome,
        parentSessionId: 'parent-1',
        request: 'Check the release notes'
      },
      next
    )
  })

  it('follow-up falls back to the anchor when no outcome message is recorded', () => {
    setProjectsThreads([
      thread({
        settlement: { consequential: false, outcome: 'Informational', settledAt: '2027-01-01T12:00:00Z' },
        state: 'settled'
      })
    ])

    const next = followUpFromSettlement('thread-1')

    expect(next?.anchorMessageId).toBe('anchor-1')
  })

  it('follow-up refuses open threads and unknown ids', () => {
    setProjectsThreads([thread()])

    expect(followUpFromSettlement('thread-1')).toBeNull()
    expect(followUpFromSettlement('missing')).toBeNull()
    expect($projectsThreads.get()).toHaveLength(1)
  })

  it('stores work items', () => {
    setProjectsWorkItems([workItem])

    expect($projectsWorkItems.get()).toEqual([workItem])
  })
})
