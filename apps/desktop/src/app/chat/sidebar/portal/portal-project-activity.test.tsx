// @vitest-environment jsdom
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { act, cleanup, render, screen } from '@testing-library/react'
import { MemoryRouter } from 'react-router'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { $apiRequestScope } from '@/api/client'
import { StableNavigateProvider } from '@/app/stable-navigate'
import { SidebarProvider } from '@/components/ui/sidebar'
import { RootTooltipProvider } from '@/components/ui/tooltip'
import type { SessionInfo } from '@/hermes'
import { createClientSessionState } from '@/lib/chat-runtime'
import { agentSidebarKey } from '@/store/agent-sidebar-preferences'
import { $fleetRoster } from '@/store/fleet-roster'
import { setInterfaceMode } from '@/store/interface-mode'
import { patchPortalProjectSessionRow, removePortalProjectSessionRow } from '@/store/portal-project-delta'
import {
  $portalAgentProjects,
  $portalLocalProjectSessions,
  $portalOptimisticSessionProject,
  $portalProjectExpanded,
  $portalProjectSessions,
  agentPortalProjectsFor,
  applyBackendProjectTreeCounts,
  mergeBackendPortalProjects,
  mergePortalProjectView,
  type PortalProject,
  portalProjectCacheKey,
  setPortalOptimisticSessionProject,
  setPortalProjectSessionsLoaded
} from '@/store/portal-projects'
import { portalProjectSessionsEntry } from '@/store/portal-projects-local'
import { patchLoadedSessionProjectId } from '@/store/portal-projects-sync'
import { $activeGatewayProfile, $profiles } from '@/store/profile'
import { $connection, $gatewayState, $sessions } from '@/store/session'
import { $removedSessionIds } from '@/store/session-removal'
import { clearAllSessionStates, publishSessionState } from '@/store/session-states'
import { setPortalPreferred } from '@/store/shell-variant'
import { $subagentsBySession } from '@/store/subagents'
import { stubMenuDomApis } from '@/test/jsdom'
import { makeCwdSession, makeSessionInfo } from '@/test/session-info'

import { useMinuteClock } from '../sidebar-row-age'
import type * as BotChatRow from '../simplified-bot-chat-row'
import type { SimplifiedAgent } from '../use-simplified-agents'

import { PortalAgentProjects } from './portal-agent-projects'
import { PortalSidebar } from './portal-sidebar'
import { clearTypeTransitions } from './portal-type-label'

vi.mock('../simplified-bot-chat-row', async original => ({
  ...(await original<typeof BotChatRow>()),
  useBotModeLoaded: () => false
}))

const OWNER = { connectionId: 'studio', profile: 'default' }
const AGENT: SimplifiedAgent = {
  connectionId: 'studio',
  gateway: 'Studio',
  id: JSON.stringify(['studio', 'default']),
  label: 'Hermes',
  profile: 'default'
}

const BASE_NOW_MS = Date.UTC(2026, 11, 13, 18, 0, 0)
const BASE_NOW_SEC = Math.floor(BASE_NOW_MS / 1000)

function mountProjects(opts: {
  allAgentSessions?: readonly SessionInfo[]
  archivedIds?: ReadonlySet<string>
  filtering?: boolean
  filterSession?: (row: SessionInfo) => boolean
  pinnedIds?: ReadonlySet<string>
  projects: readonly PortalProject[]
  removedIds?: ReadonlySet<string>
  searching?: boolean
  sessionsByProject?: ReadonlyMap<string, SessionInfo[]>
}) {
  const entry = agentPortalProjectsFor($portalAgentProjects.get(), OWNER)
  const cache = $portalProjectSessions.get()
  const localCache = $portalLocalProjectSessions.get()
  const optimisticMap = $portalOptimisticSessionProject.get()
  const allAgentSessionsById = new Map((opts.allAgentSessions ?? []).filter(r => !r.provisional).map(r => [r.id, r]))
  const pinnedIds = opts.pinnedIds ?? new Set<string>()
  const sessionsByProject = new Map<string, SessionInfo[]>()
  const projectCounts = new Map<string, number>()
  const projectActivity = new Map()
  const projectHydrated = new Map<string, boolean>()

  for (const project of opts.projects) {
    const loaded = opts.sessionsByProject?.get(project.id) ?? []
    const view = mergePortalProjectView({
      agentProjects: entry,
      allAgentSessionsById,
      archivedIds: opts.archivedIds ?? new Set(),
      backendEntry: portalProjectSessionsEntry(project, OWNER, cache, localCache),
      filtering: opts.filtering,
      filterSession: opts.filterSession,
      isPinned: id => pinnedIds.has(id),
      loadedProjectSessions: loaded,
      optimisticMap,
      owner: OWNER,
      project,
      removedIds: opts.removedIds ?? new Set(),
      searching: Boolean(opts.searching)
    })

    sessionsByProject.set(project.id, view.sessions)
    projectCounts.set(project.id, view.count)
    projectActivity.set(project.id, view.activity)
    projectHydrated.set(project.id, view.hydrated)
  }

  return render(
    <MemoryRouter>
      <StableNavigateProvider>
        <RootTooltipProvider>
          <PortalAgentProjects
            agent={AGENT}
            allAgentSessionIds={[]}
            gatewayOpen
            owner={OWNER}
            projectActivity={projectActivity}
            projectCounts={projectCounts}
            projectHydrated={projectHydrated}
            projects={opts.projects}
            renderChats={() => null}
            searching={Boolean(opts.searching)}
            sessionsByProject={sessionsByProject}
          />
        </RootTooltipProvider>
      </StableNavigateProvider>
    </MemoryRouter>
  )
}

beforeEach(() => {
  vi.useFakeTimers()
  vi.setSystemTime(BASE_NOW_MS)
  stubMenuDomApis()
  clearAllSessionStates()
  clearTypeTransitions()
  setInterfaceMode('simple')
  $apiRequestScope.set({ connectionId: 'studio', profile: 'default' })
  $gatewayState.set('open')
  $connection.set({ connectionId: 'studio' } as never)
  $fleetRoster.set({
    agents: [{ connectionId: 'studio', profile: 'default' }],
    sources: [{ connectionId: 'studio', reachable: true }]
  } as never)
  $portalAgentProjects.set({})
  $portalLocalProjectSessions.set({})
  $portalOptimisticSessionProject.set({})
  $portalProjectExpanded.set({})
  $portalProjectSessions.set({})
  $removedSessionIds.set(new Set())
  $sessions.set([])
  $subagentsBySession.set({})
})

afterEach(() => {
  cleanup()
  clearAllSessionStates()
  clearTypeTransitions()
  setInterfaceMode('simple')
  $portalAgentProjects.set({})
  $portalLocalProjectSessions.set({})
  $portalOptimisticSessionProject.set({})
  $portalProjectExpanded.set({})
  $portalProjectSessions.set({})
  $removedSessionIds.set(new Set())
  $sessions.set([])
  $subagentsBySession.set({})
  $fleetRoster.set(null)
  $connection.set(null)
  $gatewayState.set('idle')
  $apiRequestScope.set({ connectionId: null, profile: null })
  vi.useRealTimers()
})

describe('Portal project row freshest time and live activity signal', () => {
  it('shows the freshest session relative time across multiple sessions and updates as now ticks', () => {
    const project: PortalProject = { createdAt: 1, id: 'p-idle', name: 'Alpha' }
    const older = makeCwdSession('/repo', {
      connection_id: 'studio',
      id: 's-old',
      last_active: BASE_NOW_SEC - 3 * 3600,
      profile: 'default',
      started_at: BASE_NOW_SEC - 4 * 3600
    })
    const fresher = makeCwdSession('/repo', {
      connection_id: 'studio',
      id: 's-fresh',
      last_active: 0,
      profile: 'default',
      started_at: BASE_NOW_SEC - 120
    })

    $portalAgentProjects.set({
      [agentSidebarKey(OWNER)]: {
        projects: [project],
        sessionProject: { 's-fresh': 'p-idle', 's-old': 'p-idle' }
      }
    })
    $portalProjectExpanded.set({ 'p-idle': false })

    const view = mountProjects({
      allAgentSessions: [older, fresher],
      projects: [project],
      sessionsByProject: new Map([['p-idle', [older, fresher]]])
    })

    const btn = view.container.querySelector<HTMLElement>('[data-slot="portal-project-row"]')!
    const time = btn.querySelector<HTMLTimeElement>('[data-slot="portal-project-time"]')!

    expect(time).not.toBeNull()
    expect(time.tagName).toBe('TIME')
    expect(time.textContent).toBe('2m')
    expect(time.getAttribute('datetime')).toBe(new Date((BASE_NOW_SEC - 120) * 1000).toISOString())
    expect(time.getAttribute('title')).toBeTruthy()
    // Idle rows keep aria-label unset so screen readers hear name, semantic <time>, and count.
    expect(btn.getAttribute('aria-label')).toBeNull()
    expect(screen.getByRole('button', { name: /Alpha.*2m.*2/ })).toBe(btn)
    expect(btn.querySelector('[data-slot="collapsed-live-rollup"]')).toBeNull()
    expect(btn.querySelector('[data-slot="portal-project-live"]')).toBeNull()

    act(() => {
      vi.advanceTimersByTime(60_000)
    })

    expect(btn.querySelector('[data-slot="portal-project-time"]')?.textContent).toBe('3m')
    expect(screen.getByRole('button', { name: /Alpha.*3m.*2/ })).toBe(btn)
  })

  it('supersedes timestamp with live signal for working, running, and needs-input on both collapsed and expanded rows', () => {
    const project: PortalProject = { createdAt: 1, id: 'p-live', name: 'Live Ops' }
    const chat = makeCwdSession('/repo', {
      connection_id: 'studio',
      id: 's-live',
      last_active: BASE_NOW_SEC - 180,
      profile: 'default',
      started_at: BASE_NOW_SEC - 180
    })

    $sessions.set([chat])
    $portalAgentProjects.set({
      [agentSidebarKey(OWNER)]: {
        projects: [project],
        sessionProject: { 's-live': 'p-live' }
      }
    })

    const renderState = (open: boolean) => {
      $portalProjectExpanded.set({ 'p-live': open })

      return mountProjects({
        allAgentSessions: [chat],
        projects: [project],
        sessionsByProject: new Map([['p-live', [chat]]])
      })
    }

    // Working (collapsed & expanded)
    publishSessionState('rt-live', { ...createClientSessionState('s-live'), busy: true })

    let view = renderState(false)
    let btn = view.container.querySelector<HTMLElement>('[data-slot="portal-project-row"]')!
    expect(btn.querySelector('[data-slot="portal-project-time"]')).toBeNull()
    expect(btn.querySelector('[data-slot="collapsed-live-rollup"]')?.getAttribute('data-state')).toBe('working')
    view.unmount()

    view = renderState(true)
    btn = view.container.querySelector<HTMLElement>('[data-slot="portal-project-row"]')!
    expect(btn.querySelector('[data-slot="portal-project-time"]')).toBeNull()
    expect(btn.querySelector('[data-slot="collapsed-live-rollup"]')).toBeNull()
    expect(btn.querySelector('[data-slot="portal-project-live"]')?.getAttribute('data-state')).toBe('working')
    view.unmount()

    // Delegating / running (collapsed & expanded)
    clearAllSessionStates()
    clearTypeTransitions()
    publishSessionState('rt-live', { ...createClientSessionState('s-live'), busy: false })
    $subagentsBySession.set({
      'rt-live': [
        {
          filesRead: [],
          filesWritten: [],
          goal: 'Run background audit',
          id: 'sub-1',
          parentId: null,
          startedAt: 1,
          status: 'running',
          stream: [],
          taskCount: 1,
          taskIndex: 0,
          updatedAt: 2
        }
      ]
    })

    view = renderState(false)
    btn = view.container.querySelector<HTMLElement>('[data-slot="portal-project-row"]')!
    expect(btn.querySelector('[data-slot="portal-project-time"]')).toBeNull()
    expect(btn.querySelector('[data-slot="collapsed-live-rollup"]')?.getAttribute('data-state')).toBe('delegating')
    expect(btn.querySelector('[data-slot="collapsed-live-rollup"]')?.textContent).toBe('1 running')
    view.unmount()

    view = renderState(true)
    btn = view.container.querySelector<HTMLElement>('[data-slot="portal-project-row"]')!
    expect(btn.querySelector('[data-slot="portal-project-time"]')).toBeNull()
    expect(btn.querySelector('[data-slot="portal-project-live"]')?.getAttribute('data-state')).toBe('delegating')
    view.unmount()

    // Needs input (collapsed & expanded)
    $subagentsBySession.set({})
    publishSessionState('rt-live', { ...createClientSessionState('s-live'), busy: true, needsInput: true })

    view = renderState(true)
    btn = view.container.querySelector<HTMLElement>('[data-slot="portal-project-row"]')!
    expect(btn.querySelector('[data-slot="portal-project-time"]')).toBeNull()
    expect(btn.querySelector('[data-slot="portal-project-live"]')?.getAttribute('data-state')).toBe('needs-input')

    // Returning to idle immediately reveals the timestamp
    act(() => {
      clearAllSessionStates()
    })
    expect(btn.querySelector('[data-slot="portal-project-live"]')).toBeNull()
    expect(btn.querySelector('[data-slot="portal-project-time"]')?.textContent).toBe('3m')
  })

  it('shows freshest time and live status on an unhydrated collapsed backend project from previewSessions + sessionIds', () => {
    mergeBackendPortalProjects(OWNER, [{ id: 'p-unhydrated', name: 'Backend Unhydrated', primary_path: '/srv/app' }])
    applyBackendProjectTreeCounts(OWNER, [
      {
        id: 'p-unhydrated',
        previewSessions: [
          makeSessionInfo({
            id: 's-prev-1',
            last_active: BASE_NOW_SEC - 240,
            project_id: 'p-unhydrated',
            started_at: BASE_NOW_SEC - 300
          }),
          makeSessionInfo({
            id: 's-prev-2',
            last_active: BASE_NOW_SEC - 7200,
            project_id: 'p-unhydrated',
            started_at: BASE_NOW_SEC - 7200
          })
        ],
        sessionCount: 5,
        sessionIds: ['s-prev-1', 's-prev-2', 's-deep-working', 's-4', 's-5']
      }
    ])

    const cacheKey = portalProjectCacheKey(OWNER, 'p-unhydrated')
    expect($portalProjectSessions.get()[cacheKey]?.sessions).toBeNull()
    expect($portalProjectSessions.get()[cacheKey]?.previewSessions).toHaveLength(2)

    const projects = agentPortalProjectsFor($portalAgentProjects.get(), OWNER).projects
    $portalProjectExpanded.set({ 'p-unhydrated': false })

    const view = mountProjects({ projects })
    const btn = view.container.querySelector<HTMLElement>('[data-slot="portal-project-row"]')!
    expect(btn.querySelector('[data-slot="portal-project-time"]')?.textContent).toBe('4m')
    expect(btn.querySelector('.portal-project-count')?.textContent).toBe('5')

    // A deeper session only listed in sessionIds turns active -> live rollup supersedes timestamp.
    act(() => {
      publishSessionState('rt-deep', { ...createClientSessionState('s-deep-working'), busy: true })
    })
    expect(btn.querySelector('[data-slot="portal-project-time"]')).toBeNull()
    expect(btn.querySelector('[data-slot="collapsed-live-rollup"]')?.textContent).toBe('1 working')

    // Delta patch updates previewSessions timestamp; delta remove evicts stale preview row.
    act(() => {
      clearAllSessionStates()
      patchPortalProjectSessionRow(
        OWNER,
        makeSessionInfo({ id: 's-prev-1', last_active: BASE_NOW_SEC - 30, project_id: 'p-unhydrated' })
      )
    })
    view.unmount()

    const refreshed = mountProjects({ projects })
    expect(refreshed.container.querySelector('[data-slot="portal-project-time"]')?.textContent).toBe('now')
    refreshed.unmount()

    removePortalProjectSessionRow(OWNER, 's-prev-1')
    const afterRemove = mountProjects({ projects })
    expect(afterRemove.container.querySelector('[data-slot="portal-project-time"]')?.textContent).toBe('2h')
  })

  it('includes pinned sessions owned by the project while excluding archived, removed, detached, moved-out, and provisional sessions', () => {
    mergeBackendPortalProjects(OWNER, [
      { id: 'p-one', name: 'Project One', primary_path: '/srv/one' },
      { id: 'p-two', name: 'Project Two', primary_path: '/srv/two' }
    ])
    const projects = agentPortalProjectsFor($portalAgentProjects.get(), OWNER).projects

    const oldUnpinned = makeSessionInfo({
      id: 's-old-unpinned',
      last_active: BASE_NOW_SEC - 5 * 3600,
      project_id: 'p-one',
      started_at: BASE_NOW_SEC - 5 * 3600
    })
    const freshPinned = makeSessionInfo({
      id: 's-fresh-pinned',
      last_active: BASE_NOW_SEC - 60,
      project_id: 'p-one',
      started_at: BASE_NOW_SEC - 60
    })
    const archivedNewer = makeSessionInfo({
      archived: true,
      id: 's-archived',
      last_active: BASE_NOW_SEC - 10,
      project_id: 'p-one',
      started_at: BASE_NOW_SEC - 10
    })
    const removedNewer = makeSessionInfo({
      id: 's-removed',
      last_active: BASE_NOW_SEC - 10,
      project_id: 'p-one',
      started_at: BASE_NOW_SEC - 10
    })
    const detachedNewer = makeSessionInfo({
      id: 's-detached',
      last_active: BASE_NOW_SEC - 10,
      project_id: '',
      started_at: BASE_NOW_SEC - 10
    })
    const movedOutNewer = makeSessionInfo({
      id: 's-moved',
      last_active: BASE_NOW_SEC - 10,
      project_id: 'p-one',
      started_at: BASE_NOW_SEC - 10
    })
    const provisionalDraft = makeSessionInfo({
      id: '__draft__',
      last_active: BASE_NOW_SEC,
      project_id: 'p-one',
      provisional: true,
      started_at: BASE_NOW_SEC
    })

    setPortalOptimisticSessionProject(OWNER, 's-moved', 'p-two')
    applyBackendProjectTreeCounts(OWNER, [
      {
        id: 'p-one',
        previewSessions: [removedNewer, movedOutNewer, oldUnpinned],
        sessionCount: 4,
        sessionIds: ['s-removed', 's-moved', 's-old-unpinned', 's-fresh-pinned']
      },
      {
        id: 'p-two',
        previewSessions: [],
        sessionCount: 0,
        sessionIds: []
      }
    ])

    // Even if excluded sessions have working states, they must NOT leak into p-one.
    publishSessionState('rt-arch', { ...createClientSessionState('s-archived'), busy: true })
    publishSessionState('rt-rem', { ...createClientSessionState('s-removed'), busy: true })
    publishSessionState('rt-det', { ...createClientSessionState('s-detached'), busy: true })
    publishSessionState('rt-mov', { ...createClientSessionState('s-moved'), busy: true })

    const allSessions = [
      oldUnpinned,
      freshPinned,
      archivedNewer,
      removedNewer,
      detachedNewer,
      movedOutNewer,
      provisionalDraft
    ]

    const view = mountProjects({
      allAgentSessions: allSessions,
      archivedIds: new Set(['s-archived']),
      pinnedIds: new Set(['s-fresh-pinned']),
      projects,
      removedIds: new Set(['s-removed']),
      sessionsByProject: new Map([['p-one', [oldUnpinned, provisionalDraft]]])
    })

    const rows = view.container.querySelectorAll<HTMLElement>('[data-slot="portal-project-row"]')
    const rowOne = rows[0]!
    const rowTwo = rows[1]!

    // p-one reflects the pinned session's 1m age (not 5h unpinned, not working from excluded rows).
    expect(rowOne.querySelector('[data-slot="collapsed-live-rollup"]')).toBeNull()
    expect(rowOne.querySelector('[data-slot="portal-project-time"]')?.textContent).toBe('1m')
    // p-two picks up the optimistically moved-in working session.
    expect(rowTwo.querySelector('[data-slot="collapsed-live-rollup"]')?.textContent).toBe('1 working')

    // Now make the pinned session in p-one actively working -> p-one immediately shows live working signal.
    act(() => {
      publishSessionState('rt-pin', { ...createClientSessionState('s-fresh-pinned'), busy: true })
    })
    expect(rowOne.querySelector('[data-slot="portal-project-time"]')).toBeNull()
    expect(rowOne.querySelector('[data-slot="collapsed-live-rollup"]')?.textContent).toBe('1 working')
  })

  it('respects active search/filtering and renders no timestamp on empty projects', () => {
    const emptyProject: PortalProject = { createdAt: 1, id: 'p-empty', name: 'Empty Project' }
    const filteredProject: PortalProject = { createdAt: 2, id: 'p-filter', name: 'Filtered' }
    const matchingOlder = makeSessionInfo({
      id: 's-match',
      last_active: BASE_NOW_SEC - 2 * 3600,
      project_id: 'p-filter',
      source: 'desktop',
      started_at: BASE_NOW_SEC - 2 * 3600
    })
    const hiddenNewerMessaging = makeSessionInfo({
      id: 's-msg',
      last_active: BASE_NOW_SEC - 30,
      project_id: 'p-filter',
      source: 'telegram',
      started_at: BASE_NOW_SEC - 30
    })

    $portalAgentProjects.set({
      [agentSidebarKey(OWNER)]: {
        projects: [emptyProject, filteredProject],
        sessionProject: { 's-match': 'p-filter', 's-msg': 'p-filter' }
      }
    })

    const view = mountProjects({
      allAgentSessions: [matchingOlder, hiddenNewerMessaging],
      filtering: true,
      filterSession: row => row.source !== 'telegram',
      projects: [emptyProject, filteredProject],
      sessionsByProject: new Map([
        ['p-empty', []],
        ['p-filter', [matchingOlder]]
      ])
    })

    const rows = view.container.querySelectorAll<HTMLElement>('[data-slot="portal-project-row"]')
    expect(rows[0]?.querySelector('[data-slot="portal-project-time"]')).toBeNull()
    expect(rows[0]?.querySelector('[data-slot="portal-project-live"]')).toBeNull()
    expect(rows[0]?.querySelector('[data-slot="collapsed-live-rollup"]')).toBeNull()
    expect(rows[0]?.getAttribute('aria-label')).toBeNull()

    // Filtered project ignores the excluded newer telegram row and shows 2h from the matching row.
    expect(rows[1]?.querySelector('[data-slot="portal-project-time"]')?.textContent).toBe('2h')
  })

  it('in search mode only reflects search-matching sessions without phantom timestamps from hidden newer rows', () => {
    const project: PortalProject = { createdAt: 1, id: 'p-search', name: 'Searchable' }
    const matchingOlder = makeSessionInfo({
      id: 's-hit',
      last_active: BASE_NOW_SEC - 4 * 86_400,
      project_id: 'p-search',
      started_at: BASE_NOW_SEC - 4 * 86_400,
      title: 'Deploy checklist'
    })
    const nonMatchingNewer = makeSessionInfo({
      id: 's-miss',
      last_active: BASE_NOW_SEC - 60,
      project_id: 'p-search',
      started_at: BASE_NOW_SEC - 60,
      title: 'Unrelated chat'
    })

    $portalAgentProjects.set({
      [agentSidebarKey(OWNER)]: {
        projects: [project],
        sessionProject: { 's-hit': 'p-search', 's-miss': 'p-search' }
      }
    })
    publishSessionState('rt-miss', { ...createClientSessionState('s-miss'), busy: true })

    const view = mountProjects({
      allAgentSessions: [matchingOlder, nonMatchingNewer],
      projects: [project],
      searching: true,
      sessionsByProject: new Map([['p-search', [matchingOlder]]])
    })

    const btn = view.container.querySelector<HTMLElement>('[data-slot="portal-project-row"]')!
    expect(btn.querySelector('[data-slot="portal-project-live"]')).toBeNull()
    expect(btn.querySelector('[data-slot="portal-project-time"]')?.textContent).toBe('4d')
  })

  it('keeps freshest time and active working signal on PortalSidebar project rows when the project’s only session is pinned', () => {
    const localOwner = { connectionId: null, profile: 'default' }
    setPortalPreferred(true)
    $gatewayState.set('idle')
    $activeGatewayProfile.set('default')
    $profiles.set([{ is_default: true, name: 'default' }] as typeof $profiles.value)
    $connection.set(null)
    $fleetRoster.set(null)
    $apiRequestScope.set({ connectionId: null, profile: 'default' })

    const pinnedOnly = makeSessionInfo({
      cwd: '/work/pinned-proj',
      id: 's-pinned-only',
      last_active: BASE_NOW_SEC - 300,
      pinned: true,
      profile: 'default',
      started_at: BASE_NOW_SEC - 300,
      title: 'Pinned owner chat'
    })

    $sessions.set([pinnedOnly])
    $portalAgentProjects.set({
      [agentSidebarKey(localOwner)]: {
        projects: [
          {
            createdAt: 1,
            folders: ['/work/pinned-proj'],
            id: 'p-pinned',
            name: 'Pinned Only',
            path: '/work/pinned-proj'
          }
        ],
        sessionProject: {}
      }
    })
    $portalProjectExpanded.set({ 'p-pinned': false })

    const noop = () => {}
    const view = render(
      <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
        <MemoryRouter>
          <StableNavigateProvider>
            <RootTooltipProvider>
              <SidebarProvider>
                <PortalSidebar
                  currentView="chat"
                  onArchiveSession={noop}
                  onBranchSession={noop}
                  onDeleteSession={noop}
                  onLoadMoreSessions={noop}
                  onManageCronJob={noop}
                  onNavigate={noop}
                  onNewSessionInWorkspace={noop}
                  onNewSessionSplit={noop}
                  onResumeSession={noop}
                  onRetrySessions={noop}
                  onTriggerCronJob={async () => {}}
                />
              </SidebarProvider>
            </RootTooltipProvider>
          </StableNavigateProvider>
        </MemoryRouter>
      </QueryClientProvider>
    )

    try {
      const btn = view.container.querySelector<HTMLElement>('[data-slot="portal-project-row"]')!
      expect(btn.querySelector('.portal-project-count')?.textContent).toBe('0')
      expect(btn.querySelector('[data-slot="portal-project-time"]')?.textContent).toBe('5m')

      act(() => {
        publishSessionState('rt-pinned', { ...createClientSessionState('s-pinned-only'), busy: true })
      })
      expect(btn.querySelector('[data-slot="portal-project-time"]')).toBeNull()
      expect(btn.querySelector('[data-slot="collapsed-live-rollup"]')?.textContent).toBe('1 working')
    } finally {
      act(() => {
        view.unmount()
      })
      setPortalPreferred(false)
    }
  })

  it('does not leak hideMessaging-rejected sessions back into liveSessionIds when filtering is false', () => {
    mergeBackendPortalProjects(OWNER, [{ id: 'p-msg', name: 'Messaging Guard', primary_path: '/srv/msg' }])
    const desktopIdle = makeSessionInfo({
      id: 's-desk',
      last_active: BASE_NOW_SEC - 2 * 3600,
      project_id: 'p-msg',
      source: 'desktop',
      started_at: BASE_NOW_SEC - 2 * 3600
    })
    const telegramWorking = makeSessionInfo({
      id: 's-tg',
      last_active: BASE_NOW_SEC - 30,
      project_id: 'p-msg',
      source: 'telegram',
      started_at: BASE_NOW_SEC - 30
    })

    applyBackendProjectTreeCounts(OWNER, [
      {
        id: 'p-msg',
        previewSessions: [telegramWorking, desktopIdle],
        sessionCount: 2,
        sessionIds: ['s-tg', 's-desk']
      }
    ])
    publishSessionState('rt-tg', { ...createClientSessionState('s-tg'), busy: true })

    const projects = agentPortalProjectsFor($portalAgentProjects.get(), OWNER).projects
    const view = mountProjects({
      filtering: false,
      filterSession: row => row.source !== 'telegram',
      projects
    })

    const btn = view.container.querySelector<HTMLElement>('[data-slot="portal-project-row"]')!
    expect(btn.querySelector('[data-slot="collapsed-live-rollup"]')).toBeNull()
    expect(btn.querySelector('[data-slot="portal-project-time"]')?.textContent).toBe('2h')
  })

  it('does not leak archived, hidden, or moved-out backend rows back from sessionIds or into fork knownParents', () => {
    mergeBackendPortalProjects(OWNER, [
      { id: 'p-src', name: 'Source', primary_path: '/srv/src' },
      { id: 'p-dst', name: 'Destination', primary_path: '/srv/dst' }
    ])
    const archivedRow = makeSessionInfo({
      archived: true,
      id: 's-arch',
      last_active: BASE_NOW_SEC - 10,
      project_id: 'p-src',
      started_at: BASE_NOW_SEC - 10
    })
    const hiddenRow = makeSessionInfo({
      hidden: true,
      id: 's-hidden',
      last_active: BASE_NOW_SEC - 15,
      project_id: 'p-src',
      started_at: BASE_NOW_SEC - 15
    })
    const movedRow = makeSessionInfo({
      id: 's-moved-backend',
      last_active: BASE_NOW_SEC - 20,
      project_id: 'p-dst',
      started_at: BASE_NOW_SEC - 20
    })
    const goodRow = makeSessionInfo({
      id: 's-good',
      last_active: BASE_NOW_SEC - 3 * 3600,
      project_id: 'p-src',
      started_at: BASE_NOW_SEC - 3 * 3600
    })
    const forkOfMoved = makeSessionInfo({
      id: 's-fork-moved',
      last_active: BASE_NOW_SEC - 5,
      parent_session_id: 's-moved-backend',
      started_at: BASE_NOW_SEC - 5
    })

    setPortalProjectSessionsLoaded(
      OWNER,
      'p-src',
      [archivedRow, hiddenRow, movedRow, goodRow],
      ['s-arch', 's-hidden', 's-moved-backend', 's-good'],
      4
    )
    publishSessionState('rt-arch', { ...createClientSessionState('s-arch'), busy: true })
    publishSessionState('rt-hidden', { ...createClientSessionState('s-hidden'), busy: true })
    publishSessionState('rt-moved', { ...createClientSessionState('s-moved-backend'), busy: true })
    publishSessionState('rt-fork', { ...createClientSessionState('s-fork-moved'), busy: true })

    const entry = agentPortalProjectsFor($portalAgentProjects.get(), OWNER)
    const srcProject = entry.projects.find(p => p.id === 'p-src')!
    const merged = mergePortalProjectView({
      agentProjects: entry,
      allAgentSessionsById: new Map([[forkOfMoved.id, forkOfMoved]]),
      archivedIds: new Set(),
      backendEntry: portalProjectSessionsEntry(srcProject, OWNER, $portalProjectSessions.get(), {}),
      isPinned: () => false,
      loadedProjectSessions: [],
      owner: OWNER,
      project: srcProject,
      removedIds: new Set(),
      searching: false
    })

    expect(merged.activity.liveSessionIds).toEqual(['s-good'])
    expect(merged.activity.freshestAt).toBe(BASE_NOW_SEC - 3 * 3600)
  })

  it('prunes tombstoned and dropped previewSessions when non-paged tree updates omit previewSessions', () => {
    mergeBackendPortalProjects(OWNER, [{ id: 'p-prune', name: 'Prune Test', primary_path: '/srv/prune' }])
    const s1 = makeSessionInfo({ id: 's-1', last_active: BASE_NOW_SEC - 60, project_id: 'p-prune' })
    const s2 = makeSessionInfo({ id: 's-2', last_active: BASE_NOW_SEC - 300, project_id: 'p-prune' })
    const s3 = makeSessionInfo({ id: 's-3', last_active: BASE_NOW_SEC - 600, project_id: 'p-prune' })

    applyBackendProjectTreeCounts(OWNER, [
      { id: 'p-prune', previewSessions: [s1, s2, s3], sessionCount: 3, sessionIds: ['s-1', 's-2', 's-3'] }
    ])
    $removedSessionIds.set(new Set(['s-1']))

    applyBackendProjectTreeCounts(OWNER, [{ id: 'p-prune', sessionCount: 2, sessionIds: ['s-1', 's-2'] }])

    const cached = $portalProjectSessions.get()[portalProjectCacheKey(OWNER, 'p-prune')]
    expect(cached?.previewSessions?.map(r => r.id)).toEqual(['s-2'])
  })

  it('keeps fresher sessions timestamp when an older shelfSessions copy exists for the same off-window id', () => {
    mergeBackendPortalProjects(OWNER, [{ id: 'p-dedupe', name: 'Dedupe Test', primary_path: '/srv/dedupe' }])
    const fresherPage = makeSessionInfo({
      id: 's-shared',
      last_active: BASE_NOW_SEC - 60,
      project_id: 'p-dedupe',
      started_at: BASE_NOW_SEC - 60
    })
    const olderShelf = makeSessionInfo({
      id: 's-shared',
      last_active: BASE_NOW_SEC - 7200,
      project_id: 'p-dedupe',
      started_at: BASE_NOW_SEC - 7200
    })

    setPortalProjectSessionsLoaded(OWNER, 'p-dedupe', [fresherPage], ['s-shared'], 1, {
      hasMore: false,
      nextCursor: null,
      shelfSessions: [olderShelf]
    })

    const entry = agentPortalProjectsFor($portalAgentProjects.get(), OWNER)
    const project = entry.projects[0]!
    const merged = mergePortalProjectView({
      agentProjects: entry,
      allAgentSessionsById: new Map(),
      archivedIds: new Set(),
      backendEntry: portalProjectSessionsEntry(project, OWNER, $portalProjectSessions.get(), {}),
      isPinned: () => false,
      loadedProjectSessions: [],
      owner: OWNER,
      project,
      removedIds: new Set(),
      searching: false
    })

    expect(merged.activity.freshestAt).toBe(BASE_NOW_SEC - 60)
  })

  it('patches shelfSessions project_id on move so a moved deep shelf session leaves the old project activity', () => {
    mergeBackendPortalProjects(OWNER, [
      { id: 'p-old', name: 'Old Project', primary_path: '/srv/old' },
      { id: 'p-new', name: 'New Project', primary_path: '/srv/new' }
    ])
    const deepShelf = makeSessionInfo({
      id: 's-deep-shelf',
      last_active: BASE_NOW_SEC - 60,
      project_id: 'p-old',
      started_at: BASE_NOW_SEC - 60
    })

    setPortalProjectSessionsLoaded(OWNER, 'p-old', [], ['s-deep-shelf'], 1, {
      hasMore: true,
      nextCursor: 'c1',
      shelfSessions: [deepShelf]
    })

    patchLoadedSessionProjectId(OWNER, 's-deep-shelf', 'p-new')

    const cachedOld = $portalProjectSessions.get()[portalProjectCacheKey(OWNER, 'p-old')]
    expect(cachedOld?.shelfSessions?.[0]?.project_id).toBe('p-new')

    const entry = agentPortalProjectsFor($portalAgentProjects.get(), OWNER)
    const oldProject = entry.projects.find(p => p.id === 'p-old')!
    const merged = mergePortalProjectView({
      agentProjects: entry,
      allAgentSessionsById: new Map(),
      archivedIds: new Set(),
      backendEntry: portalProjectSessionsEntry(oldProject, OWNER, $portalProjectSessions.get(), {}),
      isPinned: () => false,
      loadedProjectSessions: [],
      owner: OWNER,
      project: oldProject,
      removedIds: new Set(),
      searching: false
    })

    expect(merged.activity.freshestAt).toBeNull()
    expect(merged.activity.liveSessionIds).toEqual([])
  })

  it('syncs useMinuteClock immediately when enabled transitions from false to true', () => {
    function ClockProbe({ enabled }: { enabled: boolean }) {
      const now = useMinuteClock(enabled)

      return <output data-slot="clock-now">{now}</output>
    }

    const view = render(<ClockProbe enabled={false} />)
    expect(Number(view.container.querySelector('output')?.textContent)).toBe(BASE_NOW_MS)

    act(() => {
      vi.advanceTimersByTime(5 * 60_000)
    })
    expect(Number(view.container.querySelector('output')?.textContent)).toBe(BASE_NOW_MS)

    view.rerender(<ClockProbe enabled />)
    expect(Number(view.container.querySelector('output')?.textContent)).toBe(BASE_NOW_MS + 5 * 60_000)

    act(() => {
      vi.advanceTimersByTime(60_000)
    })
    expect(Number(view.container.querySelector('output')?.textContent)).toBe(BASE_NOW_MS + 6 * 60_000)
  })
})
