import { host } from '@hermes/plugin-sdk'
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { ProjectsApiError } from './api'
import { messageCountLabel, ProjectsMessageFooter } from './message-footer'
import { ProjectsThreadSidebarBadge } from './plugin'
import { ProjectsPanel, waitLabel, workStatusLabel } from './projects-panel'
import { resolveSettledComposerLock, SettledComposerBar } from './settled-composer-bar'
import { resolveHandoffLink, safeProjectColor, SettlementCard } from './settlement-card'
import {
  $projectsThreads,
  followUpFromSettlement,
  resetProjectsState,
  setProjectsActions,
  setProjectsThreads,
  setProjectsWorkItems,
  upsertProjectsThread
} from './store'
import type { ProjectsThread, ProjectsWorkItem } from './types'

function openThread(overrides: Partial<ProjectsThread> = {}): ProjectsThread {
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

const settledThread: ProjectsThread = openThread({
  messageCount: 5,
  settlement: {
    consequential: false,
    outcome: 'Investigated the cache path; no change needed.',
    outcomeMessageId: 'outcome-1',
    settledAt: '2027-01-01T12:00:00Z'
  },
  state: 'settled',
  suggestedFolder: 'project/.projects/threads/settled-1/',
  threadSessionId: 'settled-1'
})

const consequentialThread: ProjectsThread = openThread({
  messageCount: 4,
  settlement: {
    consequential: true,
    evidenceRefs: ['tests/report.txt', 'build/app.bin'],
    outcome: 'Decided to keep the local gateway path.',
    outcomeMessageId: 'outcome-2',
    settledAt: '2027-01-01T12:00:00Z'
  },
  state: 'settled',
  threadSessionId: 'settled-2'
})

const handoffThread: ProjectsThread = openThread({
  messageCount: 2,
  settlement: {
    consequential: true,
    handoff: {
      destinationChatLink: 'hermes://project/project-2/chat?session=owner-2&color=%23e07a5f',
      targetChatId: 'owner-2',
      targetProjectColor: '#e07a5f',
      targetProjectId: 'project-2',
      targetProjectLabel: 'Garden'
    },
    outcome: 'Handed the outcome to the Garden project.',
    outcomeMessageId: 'outcome-3',
    settledAt: '2027-01-01T12:00:00Z'
  },
  state: 'settled',
  threadSessionId: 'settled-3'
})

const workItem: ProjectsWorkItem = {
  assignmentId: 'as-1',
  attempt: 3,
  assigneeTitle: 'Builder',
  evidenceRefs: ['diff.patch', 'tests/report.txt'],
  lastMaterialChange: 'Build passed',
  linkedQuestionCount: 2,
  needsUser: true,
  nextOrWait: 'Awaiting quota reset',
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
  cleanup()
  resetProjectsState()
  vi.restoreAllMocks()
  vi.clearAllMocks()
})

describe('Projects message footer', () => {
  it('renders nothing when no thread is anchored to the message', () => {
    const { container } = render(<ProjectsMessageFooter messageId="anchor-1" rowId={1} sessionId="parent-1" />)

    expect(container.innerHTML).toBe('')
  })

  it('labels singular and plural message counts', () => {
    expect(messageCountLabel(1)).toBe('1 message')
    expect(messageCountLabel(3)).toBe('3 messages')
  })

  it('shows the count for an open thread and opens it on click', () => {
    const onOpenThread = vi.fn()
    setProjectsActions({ onOpenThread })
    setProjectsThreads([openThread()])

    render(<ProjectsMessageFooter messageId="anchor-1" rowId={1} sessionId="parent-1" />)

    const button = screen.getByTestId('projects-message-footer')

    expect(button.textContent).toBe('3 messages')
    expect(button.getAttribute('aria-label')).toContain('3 messages')
    expect(button.querySelector('.codicon-lock')).toBeNull()

    fireEvent.click(button)

    expect(onOpenThread).toHaveBeenCalledWith(expect.objectContaining({ threadSessionId: 'thread-1' }))
  })

  it('shows singular count and lock icon for a settled thread', () => {
    setProjectsThreads([
      openThread({
        messageCount: 1,
        state: 'settled',
        settlement: { consequential: false, outcome: 'Done', settledAt: '2027-01-01T12:00:00Z' }
      })
    ])

    render(<ProjectsMessageFooter messageId="anchor-1" rowId={1} sessionId="parent-1" />)

    const button = screen.getByTestId('projects-message-footer')

    expect(button.textContent).toBe('1 message')
    expect(button.querySelector('.codicon-lock')).not.toBeNull()
    expect(button.getAttribute('aria-label')).toContain('read-only')
  })

  it('renders the settlement card on a parent-chat outcome message', () => {
    setProjectsThreads([settledThread])

    render(<ProjectsMessageFooter messageId="outcome-1" rowId={2} sessionId="parent-1" />)

    expect(screen.getByTestId('projects-settlement-card').getAttribute('data-consequential')).toBe('false')
    expect(screen.queryByTestId('projects-message-footer')).toBeNull()
  })

  it('renders both the settlement card and a follow-up thread anchored on the outcome message', async () => {
    const onOpenThread = vi.fn()
    const realFollowUp = openThread({ anchorMessageId: 'outcome-2', messageCount: 0, threadSessionId: 'follow-real' })
    const onFollowUpFromSettlement = vi.fn(async () => {
      upsertProjectsThread(realFollowUp)
    })
    setProjectsActions({ onOpenThread, onFollowUpFromSettlement })
    setProjectsThreads([consequentialThread])

    await act(async () => {
      expect(await followUpFromSettlement('settled-2')).toBe(true)
    })

    expect(realFollowUp.anchorMessageId).toBe('outcome-2')

    render(<ProjectsMessageFooter messageId="outcome-2" rowId={3} sessionId="parent-1" />)

    expect(screen.getByTestId('projects-settlement-card')).toBeTruthy()
    const button = screen.getByTestId('projects-message-footer')

    expect(button.textContent).toBe('0 messages')
    fireEvent.click(button)

    expect(onOpenThread).toHaveBeenCalledWith(expect.objectContaining({ threadSessionId: 'follow-real' }))
  })
})

describe('Projects settled composer bar', () => {
  it('claims only a settled thread session, never General', () => {
    setProjectsThreads([openThread(), settledThread])

    expect(resolveSettledComposerLock('thread-1')).toBeNull()
    expect(resolveSettledComposerLock('missing')).toBeNull()
    expect(resolveSettledComposerLock(null)).toBeNull()
    expect(resolveSettledComposerLock('parent-1')).toBeNull()

    const claim = resolveSettledComposerLock('settled-1')

    expect(claim?.readOnly).toBe(true)
  })

  it('never locks a session whose own id matches its parent (General)', () => {
    setProjectsThreads([
      openThread({
        parentSessionId: 'general-1',
        settlement: { consequential: false, outcome: 'Settled topic', settledAt: '2027-01-01T12:00:00Z' },
        state: 'settled',
        threadSessionId: 'general-1'
      })
    ])

    expect(resolveSettledComposerLock('general-1')).toBeNull()
  })

  it('renders the read-only bar with lock, label, folder badge and Follow up', () => {
    render(<SettledComposerBar thread={settledThread} />)

    expect(screen.getByTestId('projects-settled-composer-bar').textContent).toContain('Thread settled · Read-only')
    expect(screen.getByTestId('projects-suggested-folder').textContent).toBe('project/.projects/threads/settled-1/')
    expect(screen.getByRole('button', { name: 'Follow up' })).toBeTruthy()
    expect(screen.getByTestId('projects-settled-composer-bar').querySelector('.codicon-lock')).not.toBeNull()
  })

  it('Follow up requests a real thread without reopening the settled thread', async () => {
    const onFollowUpFromSettlement = vi.fn(async (_input: unknown) => undefined)
    setProjectsActions({ onFollowUpFromSettlement })
    setProjectsThreads([settledThread])

    render(<SettledComposerBar thread={settledThread} />)
    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: 'Follow up' }))
    })

    expect(onFollowUpFromSettlement).toHaveBeenCalledTimes(1)
    expect(onFollowUpFromSettlement.mock.calls[0]).toHaveLength(1)
    expect(onFollowUpFromSettlement.mock.calls[0][0]).toMatchObject({
      anchorMessageId: 'outcome-1',
      fromThreadId: 'settled-1',
      outcome: settledThread.settlement?.outcome
    })

    const threads = $projectsThreads.get()

    expect(threads).toHaveLength(1)
    expect(threads[0].state).toBe('settled')
    expect(threads[0].messageCount).toBe(5)
  })

  it('disables Follow up while in flight and surfaces an accessible failure without touching the settled thread', async () => {
    let rejectRequest!: (error: unknown) => void
    const onFollowUpFromSettlement = vi.fn(
      () =>
        new Promise<void>((_resolve, reject) => {
          rejectRequest = reject
        })
    )
    setProjectsActions({ onFollowUpFromSettlement })
    setProjectsThreads([settledThread])

    render(<SettledComposerBar thread={settledThread} />)

    const button = screen.getByRole('button', { name: 'Follow up' })

    await act(async () => {
      fireEvent.click(button)
      fireEvent.click(button)
    })

    expect(onFollowUpFromSettlement).toHaveBeenCalledTimes(1)
    expect(button.hasAttribute('disabled')).toBe(true)

    await act(async () => {
      rejectRequest(new ProjectsApiError(503, 'gateway_unavailable'))
    })

    await waitFor(() => {
      const alert = screen.getByTestId('projects-follow-up-error')

      expect(alert.getAttribute('role')).toBe('alert')
      expect(alert.textContent).toBe('Follow up is unavailable while the gateway is offline.')
    })
    expect(screen.getByRole('button', { name: 'Follow up' }).hasAttribute('disabled')).toBe(false)
    expect($projectsThreads.get()).toEqual([settledThread])
  })
})

describe('Projects settlement card', () => {
  it('renders nothing without a settlement', () => {
    const { container } = render(<SettlementCard thread={openThread()} />)

    expect(container.innerHTML).toBe('')
  })

  it('keeps an informational settlement collapsed until clicked', () => {
    const onOpenThread = vi.fn()

    render(<SettlementCard onOpenThread={onOpenThread} thread={settledThread} />)

    const toggle = screen.getByTestId('projects-settlement-toggle')

    expect(toggle.textContent).toContain('Thread settled')
    expect(toggle.getAttribute('aria-expanded')).toBe('false')
    expect(screen.queryByText(settledThread.settlement!.outcome)).toBeNull()

    fireEvent.click(toggle)

    expect(toggle.getAttribute('aria-expanded')).toBe('true')
    expect(screen.getByText(settledThread.settlement!.outcome)).toBeTruthy()
    expect(screen.getByTestId('projects-settlement-folder').textContent).toBe(settledThread.suggestedFolder)

    fireEvent.click(screen.getByTestId('projects-settlement-provenance'))

    expect(onOpenThread).toHaveBeenCalledWith(settledThread)
  })

  it('shows a consequential settlement outcome directly with provenance, evidence and Follow up', async () => {
    const realFollowUp = openThread({ anchorMessageId: 'outcome-2', threadSessionId: 'follow-real' })
    const onFollowUpFromSettlement = vi.fn(async () => {
      upsertProjectsThread(realFollowUp)
    })
    setProjectsActions({ onFollowUpFromSettlement })
    setProjectsThreads([consequentialThread])

    render(<SettlementCard thread={consequentialThread} />)

    expect(screen.getByTestId('projects-settlement-outcome').textContent).toBe(consequentialThread.settlement!.outcome)
    expect(screen.getByTestId('projects-settlement-provenance')).toBeTruthy()
    expect(screen.getByTestId('projects-settlement-evidence').textContent).toContain('tests/report.txt')
    expect(screen.getByTestId('projects-settlement-evidence').textContent).toContain('build/app.bin')

    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: 'Follow up' }))
    })

    expect(onFollowUpFromSettlement).toHaveBeenCalledTimes(1)
    expect($projectsThreads.get().find(thread => thread.threadSessionId === 'settled-2')?.state).toBe('settled')
    expect($projectsThreads.get().find(thread => thread.threadSessionId === 'follow-real')?.state).toBe('open')
    expect($projectsThreads.get()).toHaveLength(2)
  })

  it('renders a color-coded direct destination chat link for a cross-project handoff', () => {
    const openSession = vi.spyOn(host, 'openSession').mockImplementation(async () => undefined)
    const onOpenDestination = vi.fn()

    render(<SettlementCard onOpenDestination={onOpenDestination} thread={handoffThread} />)

    const link = screen.getByTestId('projects-handoff-link')

    expect(link.tagName).toBe('A')
    expect(link.getAttribute('data-safe')).toBe('true')
    expect(link.getAttribute('href')).toBe('hermes://project/project-2/chat?session=owner-2&color=%23e07a5f')
    expect(link.textContent).toContain('Open Garden chat')

    const swatch = screen.getByTestId('projects-handoff-swatch')

    expect(swatch.getAttribute('data-color')).toBe('#e07a5f')
    expect(swatch.style.backgroundColor).toBeTruthy()

    fireEvent.click(link)

    expect(openSession).toHaveBeenCalledWith('owner-2')
    expect(onOpenDestination).not.toHaveBeenCalled()
  })

  it('falls back to the validated session query when targetChatId is missing', () => {
    const openSession = vi.spyOn(host, 'openSession').mockImplementation(async () => undefined)
    const handoffWithoutTargetId: ProjectsThread = openThread({
      settlement: {
        consequential: true,
        handoff: {
          destinationChatLink: 'hermes://project/project-2/chat?session=owner-2',
          targetChatId: '',
          targetProjectId: 'project-2',
          targetProjectLabel: 'Garden'
        },
        outcome: 'Handed the outcome over.',
        outcomeMessageId: 'outcome-4',
        settledAt: '2027-01-01T12:00:00Z'
      },
      state: 'settled',
      threadSessionId: 'settled-4'
    })

    render(<SettlementCard thread={handoffWithoutTargetId} />)
    fireEvent.click(screen.getByTestId('projects-handoff-link'))

    expect(openSession).toHaveBeenCalledWith('owner-2')
  })

  it('refuses untrusted colors and untrusted destination links', () => {
    expect(safeProjectColor('#e07a5f')).toBe('#e07a5f')
    expect(safeProjectColor('rgb(10, 20, 30)')).toBe('rgb(10, 20, 30)')
    expect(safeProjectColor('url(https://example.invalid/x.png)')).toBeUndefined()
    expect(safeProjectColor('red; background:url(x)')).toBeUndefined()
    expect(resolveHandoffLink('https://example.invalid/chat')).toBeNull()
    expect(resolveHandoffLink('//evil.example/chat')).toBeNull()
    expect(resolveHandoffLink('/chat/../x')).toBeNull()
    expect(resolveHandoffLink('hermes://project/../chat')).toBeNull()
    expect(resolveHandoffLink('hermes://project/..%2fsettings/chat')).toBeNull()
    expect(resolveHandoffLink('hermes://project/%2e%2e/chat')).toBeNull()
    expect(resolveHandoffLink('hermes://project/p/chat?x=%2e%2e')).toBeNull()
    expect(resolveHandoffLink('hermes://project/p/chat?x=%2f')).toBeNull()
    expect(resolveHandoffLink('hermes://project/p/chat\x7f')).toBeNull()
    expect(resolveHandoffLink('hermes://project/p/chat?x=1')).toEqual({
      href: 'hermes://project/p/chat?x=1',
      path: '/project/p/chat?x=1'
    })

    render(
      <SettlementCard
        thread={openThread({
          settlement: {
            consequential: true,
            handoff: {
              destinationChatLink: 'url(javascript:alert(1))',
              targetChatId: 'owner-2',
              targetProjectColor: 'url(https://example.invalid/x.png)',
              targetProjectId: 'project-2',
              targetProjectLabel: 'Garden'
            },
            outcome: 'Unsafe links stay inert.',
            settledAt: '2027-01-01T12:00:00Z'
          },
          state: 'settled',
          threadSessionId: 'settled-unsafe'
        })}
      />
    )

    const link = screen.getByTestId('projects-handoff-link')

    expect(link.tagName).not.toBe('A')
    expect(link.getAttribute('data-safe')).toBe('false')
    expect(screen.queryByTestId('projects-handoff-swatch')).toBeNull()
    expect(link.textContent).toContain('Garden chat')
  })

  it.each([
    'hermes://project/../chat',
    'hermes://project/..%2fsettings/chat',
    'hermes://project/%2e%2e/chat',
    'hermes://project/p/chat\x7f'
  ])('renders traversal and control-char handoff link %s inert', linkUrl => {
    render(
      <SettlementCard
        thread={openThread({
          settlement: {
            consequential: true,
            handoff: {
              destinationChatLink: linkUrl,
              targetChatId: 'owner-2',
              targetProjectId: 'project-2',
              targetProjectLabel: 'Garden'
            },
            outcome: 'Unsafe links stay inert.',
            settledAt: '2027-01-01T12:00:00Z'
          },
          state: 'settled',
          threadSessionId: `settled-${linkUrl.length}`
        })}
      />
    )

    const link = screen.getByTestId('projects-handoff-link')

    expect(link.tagName).not.toBe('A')
    expect(link.getAttribute('data-safe')).toBe('false')
  })
})

describe('Projects panel', () => {
  it('labels truthful waits and work statuses', () => {
    expect(waitLabel('quota')).toBe('Waiting on quota')
    expect(waitLabel('external')).toBe('Waiting on external')
    expect(waitLabel('question')).toBe('Waiting on answer')
    expect(waitLabel('operator')).toBe('Waiting on operator')
    expect(waitLabel(null)).toBeNull()
    expect(workStatusLabel('active')).toBe('Active')
    expect(workStatusLabel('waiting')).toBe('Waiting')
    expect(workStatusLabel('blocked')).toBe('Blocked')
    expect(workStatusLabel('done')).toBe('Done')
  })

  it('renders nothing while there are no threads or work items', () => {
    const { container } = render(<ProjectsPanel />)

    expect(container.innerHTML).toBe('')
  })

  it('shows active outcomes, waits, evidence, and independent Needs input state', () => {
    const navigate = vi.spyOn(host, 'navigate').mockImplementation(() => undefined)

    setProjectsWorkItems([
      workItem,
      {
        ...workItem,
        assignmentId: 'as-2',
        assigneeTitle: 'Reviewer',
        attempt: 1,
        evidenceRefs: [],
        lastMaterialChange: 'Review queued',
        linkedQuestionCount: 0,
        needsUser: false,
        nextOrWait: 'Review starting',
        outcome: 'Review the patch',
        status: 'active',
        supervisorTitle: 'Owner',
        waitKind: null
      },
      {
        ...workItem,
        assignmentId: 'as-3',
        assigneeTitle: 'Tester',
        attempt: 2,
        lastMaterialChange: 'Operator input needed',
        linkedQuestionCount: 0,
        needsUser: true,
        nextOrWait: 'Needs operator input',
        outcome: 'Active task still needing input',
        status: 'active',
        supervisorTitle: 'Lead',
        waitKind: 'operator'
      }
    ])

    render(<ProjectsPanel />)

    expect(screen.getByTestId('projects-panel').textContent).toContain('Projects')
    expect(screen.getAllByTestId('projects-work-item')).toHaveLength(3)
    expect(screen.getByText('Ship verified fix')).toBeTruthy()
    expect(screen.getByText('Supervisor: Manager')).toBeTruthy()
    expect(screen.getByText('Assignee: Builder')).toBeTruthy()
    expect(screen.getByText('Attempt 3')).toBeTruthy()
    expect(screen.getByText('Last change: Build passed')).toBeTruthy()
    expect(screen.getByText('Waiting on quota')).toBeTruthy()
    expect(screen.getByText('Awaiting quota reset')).toBeTruthy()
    expect(screen.getAllByTestId('projects-work-evidence')[0].textContent).toContain('diff.patch')
    expect(screen.getAllByTestId('projects-work-status').map(el => el.textContent)).toEqual([
      'Waiting',
      'Active',
      'Active'
    ])

    const needsUser = screen.getAllByTestId('projects-needs-user')

    // Needs input is independent of work status: an active item can still need the user.
    expect(needsUser).toHaveLength(2)
    expect(needsUser[0].textContent).toContain('Needs input')
    expect(needsUser[0].textContent).toContain('2')
    expect(needsUser[1].getAttribute('aria-label')).toBe('Needs input')

    fireEvent.click(needsUser[0])

    expect(navigate).toHaveBeenCalledWith('/questions')
  })

  it('falls back to the other tab when the selected tab becomes empty', () => {
    setProjectsThreads([openThread()])

    render(<ProjectsPanel />)

    expect(screen.getByTestId('projects-threads-section')).toBeTruthy()

    act(() => {
      setProjectsThreads([])
      setProjectsWorkItems([workItem])
    })

    expect(screen.getByTestId('projects-work-section')).toBeTruthy()
    expect(screen.getByRole('tab', { name: /Work/ }).getAttribute('aria-selected')).toBe('true')

    act(() => {
      setProjectsWorkItems([])
      setProjectsThreads([openThread()])
    })

    expect(screen.getByTestId('projects-threads-section')).toBeTruthy()
    expect(screen.getByRole('tab', { name: /Threads/ }).getAttribute('aria-selected')).toBe('true')
  })

  it('renders Work and Threads tabs without renaming the pane', () => {
    setProjectsThreads([
      openThread(),
      settledThread,
      { ...settledThread, threadSessionId: 'settled-other', projectId: 'project-2' }
    ])
    setProjectsWorkItems([workItem])

    render(<ProjectsPanel />)

    expect(screen.getByRole('tab', { name: /Work/ }).getAttribute('aria-selected')).toBe('true')
    expect(screen.getByTestId('projects-work-section')).toBeTruthy()
    expect(screen.queryByTestId('projects-threads-section')).toBeNull()

    fireEvent.click(screen.getByTestId('projects-tab-threads'))

    expect(screen.getByTestId('projects-threads-section')).toBeTruthy()
    expect(screen.getAllByTestId('projects-thread-row')).toHaveLength(3)
    expect(screen.getAllByTestId('projects-thread-row').map(el => el.getAttribute('data-state'))).toEqual([
      'open',
      'settled',
      'settled'
    ])
    expect(screen.getAllByTestId('projects-thread-folder').length).toBeGreaterThan(0)
  })

  it('opens a thread and follows up a settled thread from the Threads tab', async () => {
    const onOpenThread = vi.fn()
    const realFollowUp = openThread({ anchorMessageId: 'outcome-1', threadSessionId: 'follow-real' })
    const onFollowUpFromSettlement = vi.fn(async () => {
      upsertProjectsThread(realFollowUp)
    })
    setProjectsActions({ onOpenThread, onFollowUpFromSettlement })
    setProjectsThreads([openThread(), settledThread])

    render(<ProjectsPanel />)
    fireEvent.click(screen.getByTestId('projects-tab-threads'))

    const openButtons = screen.getAllByTestId('projects-thread-open')

    expect(openButtons[0].getAttribute('aria-label')).toBe('Open thread · 3 messages')
    expect(openButtons[1].getAttribute('aria-label')).toBe('Open settled thread · 5 messages')
    expect(screen.getAllByTestId('projects-thread-state').map(el => el.textContent)).toEqual(['Open', 'Settled'])

    fireEvent.click(openButtons[1])

    expect(onOpenThread).toHaveBeenCalledWith(settledThread)

    await act(async () => {
      fireEvent.click(screen.getByTestId('projects-thread-follow-up'))
    })

    expect(onFollowUpFromSettlement).toHaveBeenCalledTimes(1)
    expect($projectsThreads.get().find(thread => thread.threadSessionId === 'settled-1')?.state).toBe('settled')
    expect($projectsThreads.get()).toHaveLength(3)
  })

  it('filters the panel to one project when asked', () => {
    setProjectsThreads([openThread(), { ...settledThread, projectId: 'project-2' }])
    setProjectsWorkItems([
      workItem,
      { ...workItem, assignmentId: 'as-2', outcome: 'Other work', projectId: 'project-2' }
    ])

    render(<ProjectsPanel projectId="project-2" />)

    expect(screen.getAllByTestId('projects-work-item')).toHaveLength(1)
    expect(screen.getByText('Other work')).toBeTruthy()
    expect(screen.queryByText('Ship verified fix')).toBeNull()
  })
})

describe('Projects sidebar thread badge', () => {
  it('renders only for linked project thread sessions and never sets data-has-status', () => {
    setProjectsThreads([openThread(), settledThread])

    const { container, rerender } = render(
      <div className="portal-session-row">
        <ProjectsThreadSidebarBadge sessionId="plain-session" />
      </div>
    )

    expect(container.querySelector('[data-testid="projects-session-thread-badge"]')).toBeNull()

    rerender(
      <div className="portal-session-row">
        <ProjectsThreadSidebarBadge sessionId="thread-1" />
      </div>
    )

    const row = container.querySelector('.portal-session-row')!

    expect(container.querySelector('[data-testid="projects-session-thread-badge"]')).not.toBeNull()
    expect(container.querySelector('.codicon-lock')).toBeNull()
    expect(row.hasAttribute('data-has-status')).toBe(false)

    rerender(
      <div className="portal-session-row">
        <ProjectsThreadSidebarBadge sessionId="settled-1" />
      </div>
    )

    expect(container.querySelector('.codicon-lock')).not.toBeNull()
    expect(container.querySelector('[data-testid="projects-session-thread-badge"]')).not.toBeNull()
    expect(row.hasAttribute('data-has-status')).toBe(false)

    rerender(
      <div className="portal-session-row">
        <ProjectsThreadSidebarBadge sessionId="parent-1" />
      </div>
    )

    expect(container.querySelector('[data-testid="projects-session-thread-badge"]')).toBeNull()
  })
})
