import type { GatewayEvent } from '@hermes/shared'
import { act, cleanup, render, screen, waitFor } from '@testing-library/react'
import { atom } from 'nanostores'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { COMPOSER_LOCK_AREA, type ComposerLockProvider } from '@/app/chat/composer/contrib'
import { emitGatewayEvent } from '@/contrib/events'
import { createPluginContext } from '@/contrib/plugin'
import { ContribRender } from '@/contrib/react/boundary'
import { registry } from '@/contrib/registry'
import { PROJECT_SESSION_ORDER_AREA } from '@/lib/project-session-order'
import { SESSION_ROW_AREAS, type SessionRowSlotContribution } from '@/lib/session-row-slots'
import {
  TRANSCRIPT_MESSAGE_FOOTER_AREA,
  type TranscriptMessageFooterContribution
} from '@/lib/transcript-message-footer'

import plugin, { registerProjects } from './plugin'
import {
  $projectsFollowUpRequests,
  $projectsRolesState,
  $projectsScopeKey,
  $projectsThreads,
  $projectsWorkItems,
  followUpFromSettlement,
  openProjectsThread,
  resetProjectsState,
  setProjectsThreads,
  setProjectsWorkItems
} from './store'
import type { ProjectsRolesState, ProjectsThread, ProjectsWorkItem } from './types'

const disposers: Array<() => void> = []

const settledThread: ProjectsThread = {
  anchorMessageId: 'anchor-1',
  messageCount: 3,
  parentSessionId: 'parent-1',
  projectId: 'project-1',
  settlement: {
    consequential: true,
    outcome: 'Verified change',
    outcomeMessageId: 'outcome-1',
    settledAt: '2027-01-01T12:00:00Z'
  },
  state: 'settled',
  threadSessionId: 'settled-1'
}

const workItem: ProjectsWorkItem = {
  assignmentId: 'as-1',
  attempt: 1,
  assigneeTitle: 'Builder',
  evidenceRefs: [],
  lastMaterialChange: 'Started',
  linkedQuestionCount: 0,
  needsUser: false,
  nextOrWait: 'Building',
  outcome: 'Ship fix',
  projectId: 'project-1',
  status: 'active',
  supervisorTitle: 'Owner',
  waitKind: null
}

type RestMock = ReturnType<typeof vi.fn>

function setup(
  options: {
    connectionId?: ReturnType<typeof atom<null | string>>
    gateway?: ReturnType<typeof atom<string>>
    openSession?: (storedSessionId: string) => Promise<void> | void
    profile?: ReturnType<typeof atom<string>>
    rest?: RestMock
  } = {}
) {
  const openSession = options.openSession ?? vi.fn(async (_sessionId: string) => undefined)
  const base = createPluginContext('projects', dispose => disposers.push(dispose))
  const ctx = {
    ...base,
    ...(options.rest ? { rest: options.rest } : {})
  }
  const dispose = registerProjects(ctx as Parameters<typeof registerProjects>[0], {
    connectionId: options.connectionId,
    gateway: options.gateway,
    openSession,
    profile: options.profile
  })

  return { dispose, openSession, rest: options.rest }
}

function areaContribution<T>(area: string, id: string): T {
  const found = registry.getArea(area).find(c => c.id === id)

  if (!found) {
    throw new Error(`missing contribution ${id} in ${area}`)
  }

  return found.data as T
}

beforeEach(() => {
  resetProjectsState()
})

afterEach(() => {
  cleanup()
  disposers.splice(0).forEach(dispose => dispose())
  resetProjectsState()
  vi.clearAllMocks()
})

describe('Projects plugin registration', () => {
  it('is a default-enabled bundled plugin', () => {
    expect(plugin.id).toBe('projects')
    expect(plugin.defaultEnabled).toBe(true)
    expect(typeof plugin.register).toBe('function')
  })

  it('registers footer, composer lock, sidebar, role badge and owner-order contributions', () => {
    setup()

    expect(registry.getArea(TRANSCRIPT_MESSAGE_FOOTER_AREA).some(c => c.id === 'projects:message-footer')).toBe(true)
    expect(registry.getArea(COMPOSER_LOCK_AREA).some(c => c.id === 'projects:composer-lock')).toBe(true)
    expect(registry.getArea(SESSION_ROW_AREAS.trailing).some(c => c.id === 'projects:sidebar-thread')).toBe(true)
    expect(registry.getArea(SESSION_ROW_AREAS.lead).some(c => c.id === 'projects:role-badge')).toBe(true)
    expect(registry.getArea(PROJECT_SESSION_ORDER_AREA).some(c => c.id === 'projects:owner-order')).toBe(true)
    expect(registry.getArea(SESSION_ROW_AREAS.leading).some(c => c.source === 'plugin:projects')).toBe(false)
  })

  it('renders no extra DOM while Projects state is empty', () => {
    setup()

    const footer = areaContribution<TranscriptMessageFooterContribution>(
      TRANSCRIPT_MESSAGE_FOOTER_AREA,
      'projects:message-footer'
    )
    const renderFooter = () => footer.render({ messageId: 'anchor-1', rowId: 1, sessionId: 'parent-1' })
    const { container } = render(<ContribRender render={renderFooter} />)

    expect(container.innerHTML).toBe('')

    const lock = areaContribution<ComposerLockProvider>(COMPOSER_LOCK_AREA, 'projects:composer-lock')

    expect(lock.resolve({ sessionId: 'settled-1' })).toBeNull()

    const sidebar = areaContribution<SessionRowSlotContribution>(SESSION_ROW_AREAS.trailing, 'projects:sidebar-thread')
    const renderSidebar = () => sidebar.render({ sessionId: 'settled-1' })
    const row = render(
      <div className="portal-session-row">
        <ContribRender render={renderSidebar} />
      </div>
    )

    expect(row.container.querySelector('[data-testid="projects-session-thread-badge"]')).toBeNull()
    expect(row.container.querySelector('.portal-session-row')!.hasAttribute('data-has-status')).toBe(false)
    row.unmount()

    expect(registry.getArea('panes').some(c => c.id === 'projects:panel')).toBe(false)
    expect(registry.getArea('sidebar.nav').some(c => c.id === 'projects:nav')).toBe(false)
    expect(registry.getArea('routes').some(c => c.id === 'projects:page')).toBe(false)
  })

  it('surfaces a thread in the footer, locks a settled session, and opens threads through the host', () => {
    const { openSession } = setup()

    setProjectsThreads([settledThread])

    const footer = areaContribution<TranscriptMessageFooterContribution>(
      TRANSCRIPT_MESSAGE_FOOTER_AREA,
      'projects:message-footer'
    )

    const renderFooter = () => footer.render({ messageId: 'anchor-1', rowId: 1, sessionId: 'parent-1' })

    render(<ContribRender render={renderFooter} />)

    const button = screen.getByTestId('projects-message-footer')

    expect(button.textContent).toBe('3 messages')

    openProjectsThread(settledThread)

    expect(openSession).toHaveBeenCalledWith('settled-1')

    const lock = areaContribution<ComposerLockProvider>(COMPOSER_LOCK_AREA, 'projects:composer-lock')

    expect(lock.resolve({ sessionId: 'settled-1' })?.readOnly).toBe(true)
    expect(lock.resolve({ sessionId: 'parent-1' })).toBeNull()
  })

  it('re-evaluates the composer lock when the store changes', () => {
    setup()

    const lock = areaContribution<ComposerLockProvider>(COMPOSER_LOCK_AREA, 'projects:composer-lock')
    const onChange = vi.fn()
    const unsubscribe = lock.subscribe?.(onChange) ?? (() => undefined)

    expect(lock.resolve({ sessionId: 'settled-1' })).toBeNull()

    act(() => {
      setProjectsThreads([settledThread])
    })

    expect(onChange).toHaveBeenCalled()
    expect(lock.resolve({ sessionId: 'settled-1' })?.readOnly).toBe(true)

    unsubscribe()
  })

  it('registers the unified projects:panel, page and sidebar nav (order 48) only while data exists', () => {
    setup()

    expect(registry.getArea('panes').some(c => c.id === 'projects:panel')).toBe(false)
    expect(registry.getArea('sidebar.nav').some(c => c.id === 'projects:nav')).toBe(false)

    act(() => {
      setProjectsWorkItems([workItem])
    })

    const pane = registry.getArea('panes').find(c => c.id === 'projects:panel')

    expect(pane).toBeTruthy()
    expect((pane!.data as { placement?: string; toolPanel?: boolean }).placement).toBe('right')
    expect((pane!.data as { placement?: string; toolPanel?: boolean }).toolPanel).toBe(true)
    expect(registry.getArea('sidebar.nav').find(c => c.id === 'projects:nav')?.order).toBe(48)
    expect(registry.getArea('sidebar.nav').find(c => c.id === 'projects:nav')?.data).toMatchObject({
      path: '/projects'
    })
    expect(registry.getArea('routes').some(c => c.id === 'projects:page')).toBe(true)

    const renderPane = () => pane!.render?.() ?? null
    const { container, unmount } = render(<ContribRender render={renderPane} />)

    expect(container.querySelector('[data-testid="projects-panel"]')).not.toBeNull()
    expect(container.textContent).toContain('Ship fix')
    unmount()

    act(() => {
      setProjectsWorkItems([])
    })

    // Threads alone still keep the Projects pane reachable.
    expect(registry.getArea('panes').some(c => c.id === 'projects:panel')).toBe(false)

    act(() => {
      setProjectsThreads([settledThread])
    })

    expect(registry.getArea('panes').some(c => c.id === 'projects:panel')).toBe(true)
    expect(registry.getArea('sidebar.nav').some(c => c.id === 'projects:nav')).toBe(true)
    expect(registry.getArea('routes').some(c => c.id === 'projects:page')).toBe(true)

    act(() => {
      setProjectsThreads([])
    })

    expect(registry.getArea('panes').some(c => c.id === 'projects:panel')).toBe(false)
    expect(registry.getArea('sidebar.nav').some(c => c.id === 'projects:nav')).toBe(false)
    expect(registry.getArea('routes').some(c => c.id === 'projects:page')).toBe(false)
  })

  it('disposes every contribution and stops reacting after disposal', () => {
    const { dispose } = setup()

    setProjectsThreads([settledThread])
    dispose()
    setProjectsWorkItems([workItem])

    expect(registry.getArea(TRANSCRIPT_MESSAGE_FOOTER_AREA).some(c => c.source === 'plugin:projects')).toBe(false)
    expect(registry.getArea(COMPOSER_LOCK_AREA).some(c => c.source === 'plugin:projects')).toBe(false)
    expect(registry.getArea(SESSION_ROW_AREAS.trailing).some(c => c.source === 'plugin:projects')).toBe(false)
    expect(registry.getArea('panes').some(c => c.id === 'projects:panel')).toBe(false)
    expect(registry.getArea('sidebar.nav').some(c => c.id === 'projects:nav')).toBe(false)
    expect($projectsThreads.get()).toHaveLength(1)
  })
})

describe('Projects plugin live hydration and follow-up', () => {
  const rolesState: ProjectsRolesState = {
    active_segment_to_root: {},
    assignments: { 'session-1': { invalid_reason: null, role: 'owner', source: 'explicit' } },
    roles: [{ name: 'owner' }]
  }

  it('hydrates live Projects state from its REST namespace on activation', async () => {
    const rest = vi.fn(async () => ({
      threads: [settledThread],
      workItems: [workItem],
      rolesState
    }))

    setup({ rest })

    expect(rest).toHaveBeenCalledWith('/state', { profile: 'default' })
    await waitFor(() => expect($projectsThreads.get()).toEqual([settledThread]))
    expect($projectsWorkItems.get()).toEqual([workItem])
    expect($projectsRolesState.get()).toEqual(rolesState)
    expect($projectsScopeKey.get()).toBe('local::default')
  })

  it('treats a missing or disabled backend route as an empty state with zero extra DOM', async () => {
    const rest = vi.fn(async () => {
      throw new Error('Error invoking remote method \'hermes:api\': Error: 404: {"ok":false,"error":"not_found"}')
    })

    setup({ rest })

    await waitFor(() => expect(rest).toHaveBeenCalledTimes(1))
    await act(async () => {
      await Promise.resolve()
      await Promise.resolve()
    })

    expect($projectsThreads.get()).toEqual([])
    expect($projectsWorkItems.get()).toEqual([])
    expect($projectsRolesState.get()).toBeNull()
    expect(registry.getArea('panes').some(c => c.id === 'projects:panel')).toBe(false)
  })

  it('keeps live state isolated per (connectionId, profile) scope and ignores stale responses', async () => {
    const profile = atom('default')
    const connectionId = atom<null | string>(null)
    const pending: Array<(value: unknown) => void> = []
    const rest = vi.fn(
      () =>
        new Promise(resolve => {
          pending.push(resolve)
        })
    )

    setup({ connectionId, profile, rest })
    expect($projectsScopeKey.get()).toBe('local::default')
    expect(rest).toHaveBeenCalledTimes(1)

    profile.set('peer')
    expect($projectsScopeKey.get()).toBe('local::peer')
    expect($projectsThreads.get()).toEqual([])
    expect(rest).toHaveBeenCalledTimes(2)

    const peerThread: ProjectsThread = {
      ...settledThread,
      parentSessionId: 'peer-parent',
      projectId: 'peer-project',
      threadSessionId: 'peer-thread'
    }

    await act(async () => {
      pending[1]({ threads: [peerThread], workItems: [], rolesState })
    })
    await waitFor(() => expect($projectsThreads.get()).toEqual([peerThread]))

    // The default-profile response arrives late and must not bleed into peer.
    await act(async () => {
      pending[0]({ threads: [settledThread], workItems: [workItem], rolesState: null })
      await Promise.resolve()
    })
    expect($projectsThreads.get()).toEqual([peerThread])
    expect($projectsWorkItems.get()).toEqual([])

    connectionId.set('remote-1')
    expect($projectsScopeKey.get()).toBe('remote-1::peer')
    expect($projectsThreads.get()).toEqual([])
    expect(rest).toHaveBeenCalledTimes(3)
  })

  it('refetches on gateway open and on every plugin.projects state event', async () => {
    const gateway = atom('closed')
    const rest = vi.fn(async () => ({ threads: [], workItems: [], rolesState: null }))

    setup({ gateway, rest })
    await waitFor(() => expect(rest).toHaveBeenCalledTimes(1))

    gateway.set('open')
    await waitFor(() => expect(rest).toHaveBeenCalledTimes(2))

    for (const event of ['threads', 'work', 'assignments', 'roles']) {
      await act(async () => {
        emitGatewayEvent({
          payload: {},
          type: `plugin.projects.${event}.changed`
        } as unknown as GatewayEvent)
      })
    }

    await waitFor(() => expect(rest).toHaveBeenCalledTimes(6))
  })

  it('creates a real follow-up thread on the backend, upserts it, and opens its real session', async () => {
    const backendThread: ProjectsThread = {
      anchorMessageId: 'outcome-1',
      messageCount: 0,
      parentSessionId: 'parent-1',
      projectId: 'project-1',
      state: 'open',
      threadSessionId: 'session-real-1'
    }
    const rest = vi.fn(async (path: string) => {
      if (path === '/state') {
        return { threads: [settledThread], workItems: [], rolesState: null }
      }

      if (path === '/threads/settled-1/follow-up') {
        return backendThread
      }

      throw new Error(`unexpected path ${path}`)
    })
    const openSession = vi.fn(async () => undefined)

    setup({ openSession, rest })
    await waitFor(() => expect($projectsThreads.get()).toHaveLength(1))

    await act(async () => {
      expect(await followUpFromSettlement('settled-1')).toBe(true)
    })

    expect(rest).toHaveBeenCalledWith('/threads/settled-1/follow-up', { method: 'POST', body: {} })
    expect(openSession).toHaveBeenCalledWith('session-real-1')

    const threads = $projectsThreads.get()
    const settledSource = threads.find(row => row.threadSessionId === 'settled-1')

    expect(settledSource).toEqual(settledThread)
    expect(settledSource?.state).toBe('settled')
    expect(threads.find(row => row.threadSessionId === 'session-real-1')).toEqual(backendThread)
  })

  it('keeps an in-flight follow-up inside its starting scope after a profile switch', async () => {
    const profile = atom('default')
    const backendThread: ProjectsThread = {
      anchorMessageId: 'outcome-1',
      messageCount: 0,
      parentSessionId: 'parent-1',
      projectId: 'project-1',
      state: 'open',
      threadSessionId: 'session-real-1'
    }
    let defaultThreads: ProjectsThread[] = [settledThread]
    let resolveFollowUp!: (value: ProjectsThread) => void
    const rest = vi.fn((path: string, options?: { profile?: string }) => {
      if (path === '/state') {
        return Promise.resolve({
          threads: options?.profile === 'peer' ? [] : defaultThreads,
          workItems: [],
          rolesState: null
        })
      }

      if (path === '/threads/settled-1/follow-up') {
        return new Promise<ProjectsThread>(resolve => {
          resolveFollowUp = resolve
        })
      }

      throw new Error(`unexpected path ${path}`)
    })
    const openSession = vi.fn(async () => undefined)

    setup({ openSession, profile, rest })
    await waitFor(() => expect($projectsThreads.get()).toEqual([settledThread]))
    expect(rest).toHaveBeenCalledWith('/state', { profile: 'default' })

    const pending = followUpFromSettlement('settled-1')
    await waitFor(() => expect(rest).toHaveBeenCalledWith('/threads/settled-1/follow-up', { method: 'POST', body: {} }))
    await waitFor(() => expect(typeof resolveFollowUp).toBe('function'))

    profile.set('peer')
    await waitFor(() => expect($projectsScopeKey.get()).toBe('local::peer'))
    await waitFor(() => expect(rest).toHaveBeenCalledWith('/state', { profile: 'peer' }))

    resolveFollowUp(backendThread)
    await act(async () => {
      expect(await pending).toBe(true)
    })

    expect(openSession).not.toHaveBeenCalled()
    expect($projectsThreads.get()).toEqual([])
    expect($projectsWorkItems.get()).toEqual([])

    defaultThreads = [settledThread, backendThread]
    profile.set('default')
    await waitFor(() => expect($projectsScopeKey.get()).toBe('local::default'))
    expect($projectsThreads.get()).toEqual([settledThread, backendThread])
    expect(openSession).not.toHaveBeenCalled()
  })

  it('surfaces a follow-up refusal without opening a fake session or mutating the settled thread', async () => {
    const rest = vi.fn(async (path: string) => {
      if (path === '/state') {
        return { threads: [settledThread], workItems: [], rolesState: null }
      }

      throw new Error(
        'Error invoking remote method \'hermes:api\': Error: 503: {"ok":false,"error":"gateway_unavailable"}'
      )
    })
    const openSession = vi.fn(async () => undefined)

    setup({ openSession, rest })
    await waitFor(() => expect($projectsThreads.get()).toHaveLength(1))

    await act(async () => {
      expect(await followUpFromSettlement('settled-1')).toBe(false)
    })

    expect(openSession).not.toHaveBeenCalled()
    expect($projectsThreads.get()).toEqual([settledThread])
    expect($projectsFollowUpRequests.get()['settled-1']).toEqual({
      error: 'Follow up is unavailable while the gateway is offline.',
      pending: false
    })
  })
})
