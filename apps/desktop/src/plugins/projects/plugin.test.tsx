import { act, cleanup, render, screen } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { COMPOSER_LOCK_AREA, type ComposerLockProvider } from '@/app/chat/composer/contrib'
import { createPluginContext } from '@/contrib/plugin'
import { ContribRender } from '@/contrib/react/boundary'
import { registry } from '@/contrib/registry'
import { SESSION_ROW_AREAS, type SessionRowSlotContribution } from '@/lib/session-row-slots'
import {
  TRANSCRIPT_MESSAGE_FOOTER_AREA,
  type TranscriptMessageFooterContribution
} from '@/lib/transcript-message-footer'

import plugin, { registerProjects } from './plugin'
import {
  $projectsThreads,
  openProjectsThread,
  resetProjectsState,
  setProjectsThreads,
  setProjectsWorkItems
} from './store'
import type { ProjectsThread, ProjectsWorkItem } from './types'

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

function setup() {
  const openSession = vi.fn()
  const ctx = createPluginContext('projects', dispose => disposers.push(dispose))
  const dispose = registerProjects(ctx, { openSession })

  return { dispose, openSession }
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

  it('registers footer, composer lock and trailing sidebar contributions only', () => {
    setup()

    expect(registry.getArea(TRANSCRIPT_MESSAGE_FOOTER_AREA).some(c => c.id === 'projects:message-footer')).toBe(true)
    expect(registry.getArea(COMPOSER_LOCK_AREA).some(c => c.id === 'projects:composer-lock')).toBe(true)
    expect(registry.getArea(SESSION_ROW_AREAS.trailing).some(c => c.id === 'projects:sidebar-thread')).toBe(true)
    expect(registry.getArea(SESSION_ROW_AREAS.leading).some(c => c.source === 'plugin:projects')).toBe(false)
    expect(registry.getArea(SESSION_ROW_AREAS.lead).some(c => c.source === 'plugin:projects')).toBe(false)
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
