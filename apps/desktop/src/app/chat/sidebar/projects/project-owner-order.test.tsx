// @vitest-environment jsdom
import type { GatewayEvent } from '@hermes/shared'
import { QueryClientProvider } from '@tanstack/react-query'
import { act, cleanup, render, waitFor, within } from '@testing-library/react'
import { MemoryRouter } from 'react-router'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { StableNavigateProvider } from '@/app/stable-navigate'
import { SidebarProvider } from '@/components/ui/sidebar'
import { RootTooltipProvider } from '@/components/ui/tooltip'
import { emitGatewayEvent } from '@/contrib/events'
import { createPluginContext } from '@/contrib/plugin'
import { registry } from '@/contrib/registry'
import type { ProfileInfo, ProjectInfo, SessionInfo } from '@/hermes'
import {
  partitionPrioritizedEntries,
  prioritizeProjectSessions,
  PROJECT_SESSION_ORDER_AREA,
  resolveProjectSessionPriority,
  useProjectSessionPriority
} from '@/lib/project-session-order'
import { queryClient } from '@/lib/query-client'
import { flattenSessionsWithBranches } from '@/lib/session-branch-tree'
import projectsPlugin from '@/plugins/projects/plugin'
import { resetProjectsState } from '@/plugins/projects/store'
import {
  $pinnedSessionIds,
  $sidebarShowAllSessions,
  $sidebarWorkspaceNodeOpen,
  setSidebarGrouping,
  setSidebarOrdering
} from '@/store/layout'
import { $portalProjectOrderByAgent } from '@/store/portal-agent-order'
import {
  $portalAgentProjects,
  $portalLocalProjectSessions,
  $portalOptimisticSessionProject,
  $portalProjectBackendSupport,
  $portalProjectExpanded,
  $portalProjectSessions,
  upsertPortalProject
} from '@/store/portal-projects'
import { $activeGatewayProfile, $profiles, selectProfile } from '@/store/profile'
import { $projectScope, ALL_PROJECTS } from '@/store/project-scope'
import { $projects, $projectTree } from '@/store/projects'
import { $gatewayState, $sessions, $sessionsLoading } from '@/store/session'
import { $removedSessionIds } from '@/store/session-removal'
import { $archivedSessions } from '@/store/sidebar-archive'
import { makeSessionInfo } from '@/test/session-info'

import { ChatSidebar } from '../index'
import { capAgentChats } from '../portal/agent-chat-cap'
import { PortalSidebar } from '../portal/portal-sidebar'

import { EnteredProjectContent } from './entered-content'
import { expandedProjectSessions, latestProjectSessions } from './model'
import { ProjectOverviewRow } from './overview-row'
import { SidebarWorkspaceGroup } from './workspace-group'
import {
  NO_PROJECT_ID,
  overlayLivePreviews,
  type SidebarProjectTree,
  type SidebarSessionGroup
} from './workspace-groups'

const refreshProjectTreeMock = vi.hoisted(() => vi.fn(async () => undefined))
const scanAndRecordReposMock = vi.hoisted(() => vi.fn(async () => undefined))
const fetchProjectSessionsMock = vi.hoisted(() => vi.fn(async () => null))
const gatewayRequestMock = vi.hoisted(() =>
  vi.fn<() => Promise<Record<string, unknown>>>(async () => ({
    active_segment_to_root: {},
    assignments: {},
    roles: []
  }))
)

vi.mock('@/store/projects', async importOriginal => {
  const actual = await importOriginal<Record<string, unknown>>()

  return {
    ...actual,
    fetchProjectSessions: fetchProjectSessionsMock,
    refreshProjectTree: refreshProjectTreeMock,
    scanAndRecordRepos: scanAndRecordReposMock
  }
})

vi.mock('@/store/gateway', async importOriginal => {
  const actual = await importOriginal<Record<string, unknown>>()
  const { atom } = await import('nanostores')

  return {
    ...actual,
    $gateway: atom({ request: gatewayRequestMock })
  }
})

vi.mock('@/plugins/hermes-bots/roster-actions', () => ({ openRosterBot: vi.fn(async () => true) }))
vi.mock('@/plugins/hermes-bots/create-dialog', () => ({ CreateGroupChatDialog: () => null }))
vi.mock('@/plugins/hermes-bots/i18n', async original =>
  (await import('@/test/bots-screen-mocks')).botsI18nMock(original)
)

const noop = () => undefined
const noopAsync = async () => undefined

const makeRow = (id: string, last_active: number, overrides: Partial<SessionInfo> = {}): SessionInfo =>
  makeSessionInfo({
    id,
    last_active,
    profile: 'default',
    started_at: last_active,
    title: id,
    ...overrides
  })

const makeProfile = (name: string, is_default: boolean): ProfileInfo => ({
  has_env: false,
  is_default,
  model: null,
  name,
  path: `/profiles/${name}`,
  provider: null,
  skill_count: 0
})

const makeProject = (id: string, name: string, path: string): ProjectInfo => ({
  archived: false,
  board_slug: null,
  color: null,
  created_at: 0,
  description: null,
  folders: [{ added_at: 0, is_primary: true, label: name.toLowerCase(), path }],
  icon: null,
  id,
  name,
  primary_path: path,
  slug: id
})

function resetStores() {
  queryClient.clear()
  $sessions.set([])
  $sessionsLoading.set(false)
  $archivedSessions.set([])
  $removedSessionIds.set(new Set())
  $pinnedSessionIds.set([])
  $activeGatewayProfile.set('default')
  $profiles.set([makeProfile('default', true)])
  selectProfile('default')
  $gatewayState.set('closed')
  setSidebarGrouping('project')
  setSidebarOrdering('updated')
  $sidebarShowAllSessions.set(false)
  $sidebarWorkspaceNodeOpen.set({})
  $projectScope.set(ALL_PROJECTS)
  $projects.set([])
  $projectTree.set([])
  $portalAgentProjects.set({})
  $portalProjectExpanded.set({})
  $portalProjectSessions.set({})
  $portalLocalProjectSessions.set({})
  $portalOptimisticSessionProject.set({})
  $portalProjectBackendSupport.set({})
  $portalProjectOrderByAgent.set({})
  gatewayRequestMock.mockReset()
  resetProjectsState()
  refreshProjectTreeMock.mockClear()
  scanAndRecordReposMock.mockClear()
  fetchProjectSessionsMock.mockReset()
}

function renderPortalSidebar() {
  return render(
    <QueryClientProvider client={queryClient}>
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
                onTriggerCronJob={noopAsync}
              />
            </SidebarProvider>
          </RootTooltipProvider>
        </StableNavigateProvider>
      </MemoryRouter>
    </QueryClientProvider>
  )
}

function renderClassicSidebar() {
  return render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter initialEntries={['/']}>
        <StableNavigateProvider>
          <RootTooltipProvider>
            <SidebarProvider>
              <ChatSidebar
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
                onRetrySessions={noopAsync}
                onTriggerCronJob={noopAsync}
              />
            </SidebarProvider>
          </RootTooltipProvider>
        </StableNavigateProvider>
      </MemoryRouter>
    </QueryClientProvider>
  )
}

function projectSessionTitles(container: HTMLElement, projectName: string): string[] {
  const groups = [...container.querySelectorAll<HTMLElement>('[data-slot="portal-project-group"]')]
  const group = groups.find(el => el.querySelector('.portal-project-name')?.textContent === projectName)

  if (!group) {
    return []
  }

  return [...group.querySelectorAll<HTMLElement>('[data-slot="session-title"]')].map(el => el.textContent ?? '')
}

function looseSessionTitles(container: HTMLElement): string[] {
  const root = container.querySelector<HTMLElement>('.portal-agent-sessions')

  if (!root) {
    return []
  }

  const lists = [...root.children].filter(el => el.classList.contains('portal-session-list'))
  const loose = lists.at(-1)

  if (!loose) {
    return []
  }

  return [...loose.querySelectorAll<HTMLElement>('[data-slot="session-title"]')].map(el => el.textContent ?? '')
}

function pinnedSessionTitles(container: HTMLElement): string[] {
  const section = container.querySelector<HTMLElement>('[data-slot="pinned-section"]')

  if (!section) {
    return []
  }

  return [...section.querySelectorAll<HTMLElement>('[data-slot="session-title"]')].map(el => el.textContent ?? '')
}

describe('project session priority helpers', () => {
  it('promotes older owners stably above newer/working sessions and preserves tie-break order', () => {
    const rows = [
      makeRow('working', 300, { is_active: true }),
      makeRow('owner-newer', 200),
      makeRow('regular', 150),
      makeRow('owner-older', 10)
    ]
    const priority = (row: SessionInfo) => (row.id.startsWith('owner-') ? 1 : 0)

    expect(prioritizeProjectSessions(rows, priority).map(row => row.id)).toEqual([
      'owner-newer',
      'owner-older',
      'working',
      'regular'
    ])
  })

  it('leaves order and array reference unchanged with 0 owners or disabled priority', () => {
    const rows = [makeRow('a', 30), makeRow('b', 20), makeRow('c', 10)]

    expect(prioritizeProjectSessions(rows, undefined)).toBe(rows)
    expect(prioritizeProjectSessions(rows, () => 0)).toBe(rows)
  })

  it('isolates throwing or non-finite priority contributions', () => {
    const priority = resolveProjectSessionPriority([
      {
        area: PROJECT_SESSION_ORDER_AREA,
        id: 'broken',
        data: {
          priority: () => {
            throw new Error('boom')
          }
        }
      },
      { area: PROJECT_SESSION_ORDER_AREA, id: 'nan', data: { priority: () => Number.NaN } },
      {
        area: PROJECT_SESSION_ORDER_AREA,
        id: 'good',
        data: { priority: (row: { id: string }) => (row.id === 'owner' ? 1 : 0) }
      }
    ])
    const rows = [makeRow('worker', 20), makeRow('owner', 1)]

    expect(prioritizeProjectSessions(rows, priority).map(row => row.id)).toEqual(['owner', 'worker'])
  })

  it('keeps an older owner visible above the fold when capped by capAgentChats', () => {
    const rows = [makeRow('w1', 40), makeRow('w2', 30), makeRow('w3', 20), makeRow('owner', 1)]
    const ordered = prioritizeProjectSessions(rows, row => (row.id === 'owner' ? 1 : 0))
    const visible = capAgentChats(ordered, 2, () => false)

    expect(visible.map(row => row.id)).toEqual(['owner', 'w1'])
  })

  it('keeps an older owner above a non-owner worker with a newer branch in branch-flattened lists', () => {
    const owner = makeRow('owner', 10)
    const worker = makeRow('worker', 20)
    const workerBranch = makeRow('worker-branch', 50, { _branched_from: 'worker', parent_session_id: 'worker' })
    const entries = flattenSessionsWithBranches([owner, worker, workerBranch], {
      priority: row => (row.id === 'owner' ? 1 : 0)
    })

    expect(entries.map(entry => entry.session.id)).toEqual(['owner', 'worker', 'worker-branch'])
    const split = partitionPrioritizedEntries(entries, row => (row.id === 'owner' ? 1 : 0))
    expect(split.promoted.map(entry => entry.session.id)).toEqual(['owner'])
    expect(split.regular.map(entry => entry.session.id)).toEqual(['worker', 'worker-branch'])
  })
  it('reconciles a torn read when a contribution snapshot changes between render and effect', () => {
    let promoted = false
    const dispose = registry.register({
      area: PROJECT_SESSION_ORDER_AREA,
      data: {
        getSnapshot: () => promoted,
        priority: (row: { id: string }) => (promoted && row.id === 'owner' ? 1 : 0),
        subscribe: () => () => undefined
      },
      id: 'torn-read-probe'
    })

    const rows = [makeRow('worker', 20), makeRow('owner', 1)]
    let flippedDuringRender = false

    function Probe() {
      const priority = useProjectSessionPriority()
      const ordered = prioritizeProjectSessions(rows, priority)

      if (!flippedDuringRender) {
        flippedDuringRender = true
        // Mutate the backing store after render read its initial snapshot, before useEffect subscribes.
        promoted = true
      }

      return <div data-testid="probe-order">{ordered.map(row => row.id).join(',')}</div>
    }

    try {
      const { getByTestId } = render(<Probe />)
      expect(getByTestId('probe-order').textContent).toBe('owner,worker')
    } finally {
      dispose()
      cleanup()
    }
  })
})

describe('classic project tree helpers before preview caps and on expansion', () => {
  it('promotes older owners before trimming previews and leaves Home untouched', () => {
    const project: SidebarProjectTree = {
      id: 'project-a',
      label: 'Alpha',
      path: '/work/alpha',
      previewSessions: [makeRow('working', 30, { is_active: true }), makeRow('newer', 20), makeRow('release-coord', 1)],
      repos: [],
      sessionCount: 3
    }
    const home: SidebarProjectTree = {
      id: NO_PROJECT_ID,
      isNoProject: true,
      label: 'Home',
      path: null,
      previewSessions: [makeRow('home-new', 30), makeRow('home-owner', 1)],
      repos: [],
      sessionCount: 2
    }
    const priority = (row: SessionInfo) => (row.id === 'release-coord' || row.id === 'home-owner' ? 1 : 0)
    const previews = overlayLivePreviews([project, home], [], [], 2, { priority })

    expect(previews['project-a'].map(row => row.id)).toEqual(['release-coord', 'working'])
    expect(previews[NO_PROJECT_ID].map(row => row.id)).toEqual(['home-new', 'home-owner'])
  })

  it('promotes hydrated owners in latestProjectSessions and expandedProjectSessions', () => {
    const priority = (row: SessionInfo) => (row.id === 'owner' ? 1 : 0)
    const hydrated: SidebarProjectTree = {
      id: 'proj',
      label: 'Proj',
      path: '/work/proj',
      repos: [
        {
          groups: [
            {
              id: 'main',
              isMain: true,
              label: 'main',
              path: '/work/proj',
              sessions: [makeRow('w1', 50), makeRow('w2', 40), makeRow('w3', 30), makeRow('owner', 1)]
            }
          ],
          id: '/work/proj',
          label: 'proj',
          path: '/work/proj',
          sessionCount: 4
        }
      ],
      sessionCount: 4
    }

    expect(latestProjectSessions(hydrated, 2, priority).map(row => row.id)).toEqual(['owner', 'w1'])
    expect(
      expandedProjectSessions([makeRow('w1', 50), makeRow('w2', 40)], hydrated, priority).map(row => row.id)
    ).toEqual(['owner', 'w1', 'w2', 'w3'])
  })
})

describe('PortalSidebar project-owner ordering (with absorbed projects desktop plugin)', () => {
  const disposers: (() => void)[] = []
  let restMock: ReturnType<typeof vi.fn>

  beforeEach(() => {
    resetStores()
  })

  afterEach(() => {
    for (const dispose of disposers.splice(0)) {
      dispose()
    }

    cleanup()
    resetStores()
  })

  function loadProjectsPlugin() {
    const base = createPluginContext('projects', dispose => disposers.push(dispose))
    const ctx = { ...base, rest: restMock as unknown as typeof base.rest }

    projectsPlugin.register(ctx)
  }

  function statePayload(rolesState: Record<string, unknown>) {
    return { rolesState, threads: [], workItems: [] }
  }

  it('orders role=owner first above newer & running workers, reacts to async load and set/clear events, and leaves Pinned/loose/projects untouched', async () => {
    const owner = { connectionId: null, profile: 'default' }
    upsertPortalProject(owner, { createdAt: 1, id: 'proj-alpha', name: 'Alpha', path: '/work/alpha' })
    upsertPortalProject(owner, { createdAt: 2, id: 'proj-beta', name: 'Beta', path: '/work/beta' })
    $portalProjectExpanded.set({ 'proj-alpha': true, 'proj-beta': true })
    $portalProjectOrderByAgent.set({ '[null,"default"]': ['proj-beta', 'proj-alpha'] })

    // Non-substring owner title (Release Coordinator) plus newer & working non-owners.
    const alphaRunning = makeRow('alpha-run', 300, {
      cwd: '/work/alpha',
      is_active: true,
      project_id: 'proj-alpha',
      title: 'Alpha Worker Running'
    })
    const alphaNewer = makeRow('alpha-new', 250, {
      cwd: '/work/alpha',
      project_id: 'proj-alpha',
      title: 'Alpha Worker Newer'
    })
    const alphaOwner = makeRow('alpha-own', 10, {
      cwd: '/work/alpha',
      project_id: 'proj-alpha',
      title: 'Release Coordinator'
    })
    const looseNewer = makeRow('loose-new', 200, { title: 'Loose Newer' })
    const looseOwner = makeRow('loose-own', 5, { title: 'Loose Chief Owner' })
    const pinnedFirst = makeRow('pin-1', 100, { title: 'Pinned First' })
    const pinnedOwner = makeRow('pin-2', 50, { title: 'Pinned Owner' })

    $sessions.set([alphaRunning, alphaNewer, alphaOwner, looseNewer, looseOwner, pinnedFirst, pinnedOwner])
    $pinnedSessionIds.set(['pin-1', 'pin-2'])
    setSidebarOrdering('status')
    $gatewayState.set('open')

    let resolveInitialState!: (value: Record<string, unknown>) => void

    restMock = vi.fn((path: string) => {
      if (path === '/state') {
        return new Promise(resolve => {
          resolveInitialState = resolve
        })
      }

      return Promise.reject(new Error(`unexpected path ${path}`))
    })
    loadProjectsPlugin()

    const { container } = renderPortalSidebar()

    // Before role metadata resolves asynchronously: normal status/recency order applies with zero errors.
    expect(projectSessionTitles(container, 'Alpha')).toEqual([
      'Alpha Worker Running',
      'Alpha Worker Newer',
      'Release Coordinator'
    ])

    // Role metadata loads asynchronously -> owner automatically jumps to top above running/newer workers.
    await act(async () => {
      resolveInitialState(
        statePayload({
          active_segment_to_root: {},
          assignments: {
            'alpha-own': { invalid_reason: null, role: 'owner', source: 'explicit' },
            'alpha-run': { invalid_reason: null, role: 'worker', source: 'explicit' },
            'loose-own': { invalid_reason: null, role: 'owner', source: 'explicit' },
            'pin-2': { invalid_reason: null, role: 'owner', source: 'explicit' }
          },
          profiles: {
            default: {
              active_segment_to_root: {},
              assignments: {
                'alpha-own': { invalid_reason: null, role: 'owner', source: 'explicit' },
                'alpha-run': { invalid_reason: null, role: 'worker', source: 'explicit' },
                'loose-own': { invalid_reason: null, role: 'owner', source: 'explicit' },
                'pin-2': { invalid_reason: null, role: 'owner', source: 'explicit' }
              }
            }
          },
          roles: []
        })
      )
    })

    await waitFor(() => {
      expect(projectSessionTitles(container, 'Alpha')).toEqual([
        'Release Coordinator',
        'Alpha Worker Running',
        'Alpha Worker Newer'
      ])
    })

    // Global Pinned, loose non-project sessions, and project list order are all untouched.
    expect(pinnedSessionTitles(container)).toEqual(['Pinned First', 'Pinned Owner'])
    expect(looseSessionTitles(container)).toEqual(['Loose Newer', 'Loose Chief Owner'])
    expect([...container.querySelectorAll<HTMLElement>('.portal-project-name')].map(el => el.textContent)).toEqual([
      'Beta',
      'Alpha'
    ])

    // Live assignment change: promote a second owner -> both owners above non-owners, tie-broken by comparator.
    restMock.mockResolvedValueOnce(
      statePayload({
        active_segment_to_root: {},
        assignments: {
          'alpha-new': { invalid_reason: null, role: 'owner', source: 'explicit' },
          'alpha-own': { invalid_reason: null, role: 'owner', source: 'explicit' }
        },
        profiles: {
          default: {
            active_segment_to_root: {},
            assignments: {
              'alpha-new': { invalid_reason: null, role: 'owner', source: 'explicit' },
              'alpha-own': { invalid_reason: null, role: 'owner', source: 'explicit' }
            }
          }
        },
        roles: []
      })
    )

    await act(async () => {
      emitGatewayEvent({
        payload: { conversation_id: 'alpha-new', role: 'owner' },
        type: 'plugin.projects.assignments.changed'
      } as unknown as GatewayEvent)
    })

    await waitFor(() => {
      expect(projectSessionTitles(container, 'Alpha')).toEqual([
        'Alpha Worker Newer',
        'Release Coordinator',
        'Alpha Worker Running'
      ])
    })

    // Live clear: clear all owners -> reverts automatically to normal comparator order.
    restMock.mockResolvedValueOnce(
      statePayload({
        active_segment_to_root: {},
        assignments: {},
        profiles: { default: { active_segment_to_root: {}, assignments: {} } },
        roles: []
      })
    )

    await act(async () => {
      emitGatewayEvent({
        payload: { conversation_id: 'alpha-own', role: null },
        type: 'plugin.projects.assignments.changed'
      } as unknown as GatewayEvent)
    })

    await waitFor(() => {
      expect(projectSessionTitles(container, 'Alpha')).toEqual([
        'Alpha Worker Running',
        'Alpha Worker Newer',
        'Release Coordinator'
      ])
    })

    // Unloading the plugin removes the contribution cleanly with zero errors.
    act(() => {
      for (const dispose of disposers.splice(0)) {
        dispose()
      }
    })
    expect(projectSessionTitles(container, 'Alpha')).toEqual([
      'Alpha Worker Running',
      'Alpha Worker Newer',
      'Release Coordinator'
    ])
  })

  it('isolates default and peer profiles with zero cross-profile session-ID collisions', async () => {
    $profiles.set([makeProfile('default', true), makeProfile('peer', false)])
    const defaultOwner = { connectionId: null, profile: 'default' }
    const peerOwner = { connectionId: null, profile: 'peer' }
    upsertPortalProject(defaultOwner, { createdAt: 1, id: 'def-proj', name: 'DefaultProj', path: '/work/def' })
    upsertPortalProject(peerOwner, { createdAt: 1, id: 'peer-proj', name: 'PeerProj', path: '/work/peer' })
    $portalProjectExpanded.set({ 'def-proj': true, 'peer-proj': true })

    // Colliding session ID `shared-id` exists in BOTH default (worker) and peer (owner).
    $sessions.set([
      makeRow('def-newer', 300, {
        cwd: '/work/def',
        profile: 'default',
        project_id: 'def-proj',
        title: 'Default Newer'
      }),
      makeRow('shared-id', 10, {
        cwd: '/work/def',
        profile: 'default',
        project_id: 'def-proj',
        title: 'Default Shared Worker'
      }),
      makeRow('peer-newer', 300, { cwd: '/work/peer', profile: 'peer', project_id: 'peer-proj', title: 'Peer Newer' }),
      makeRow('shared-id', 10, { cwd: '/work/peer', profile: 'peer', project_id: 'peer-proj', title: 'Ops Lead' })
    ])
    $gatewayState.set('open')

    restMock = vi.fn(async () =>
      statePayload({
        active_segment_to_root: {},
        assignments: {
          'shared-id': { invalid_reason: null, role: 'worker', source: 'explicit' }
        },
        profiles: {
          default: {
            active_segment_to_root: {},
            assignments: {
              'shared-id': { invalid_reason: null, role: 'worker', source: 'explicit' }
            }
          },
          peer: {
            active_segment_to_root: {},
            assignments: {
              'shared-id': { invalid_reason: null, role: 'owner', source: 'explicit' }
            }
          }
        },
        roles: []
      })
    )
    loadProjectsPlugin()

    const { container } = renderPortalSidebar()

    await waitFor(() => {
      expect(projectSessionTitles(container, 'PeerProj')).toEqual(['Ops Lead', 'Peer Newer'])
    })

    // Default's colliding `shared-id` stays below `Default Newer`.
    expect(projectSessionTitles(container, 'DefaultProj')).toEqual(['Default Newer', 'Default Shared Worker'])
  })

  it('works cleanly when projects is disabled (zero registrations)', () => {
    const owner = { connectionId: null, profile: 'default' }
    upsertPortalProject(owner, { createdAt: 1, id: 'proj-only', name: 'Solo', path: '/work/solo' })
    $portalProjectExpanded.set({ 'proj-only': true })
    $sessions.set([
      makeRow('new-1', 50, { cwd: '/work/solo', project_id: 'proj-only', title: 'Newer' }),
      makeRow('old-1', 10, { cwd: '/work/solo', project_id: 'proj-only', title: 'Older' })
    ])

    const { container } = renderPortalSidebar()

    expect(projectSessionTitles(container, 'Solo')).toEqual(['Newer', 'Older'])
  })
})

describe('Classic sidebar project overview and drill-in owner ordering', () => {
  const disposers: (() => void)[] = []

  beforeEach(() => {
    resetStores()
  })

  afterEach(() => {
    for (const dispose of disposers.splice(0)) {
      dispose()
    }

    cleanup()
    resetStores()
  })

  it('keeps an older owner at top of capped Classic overview row (before 3-row preview cap) while leaving Home and Pinned untouched', () => {
    disposers.push(
      registry.register({
        area: PROJECT_SESSION_ORDER_AREA,
        data: {
          priority: (row: { id: string }) =>
            row.id === 'proj-owner' || row.id === 'home-owner' || row.id === 'pin-2' ? 1 : 0
        },
        id: 'test-owner-order'
      })
    )

    const projectSessions = [
      makeRow('p-w1', 400, { cwd: '/work/alpha', is_active: true, project_id: 'alpha', title: 'Running Worker' }),
      makeRow('p-w2', 300, { cwd: '/work/alpha', project_id: 'alpha', title: 'Newer Worker' }),
      makeRow('p-w3', 200, { cwd: '/work/alpha', project_id: 'alpha', title: 'Middle Worker' }),
      makeRow('proj-owner', 10, { cwd: '/work/alpha', project_id: 'alpha', title: 'Project Lead' })
    ]
    const homeSessions = [
      makeRow('home-new', 400, { title: 'Home Newer' }),
      makeRow('home-owner', 10, { title: 'Home Owner' })
    ]
    const pinned = [makeRow('pin-1', 100, { title: 'Pinned One' }), makeRow('pin-2', 50, { title: 'Pinned Two' })]

    $sessions.set([...projectSessions, ...homeSessions, ...pinned])
    $pinnedSessionIds.set(['pin-1', 'pin-2'])
    $projects.set([makeProject('alpha', 'Alpha', '/work/alpha')])
    $projectTree.set([
      {
        id: NO_PROJECT_ID,
        isNoProject: true,
        label: 'Home',
        path: null,
        previewSessions: homeSessions,
        repos: [],
        sessionCount: 2
      },
      {
        id: 'alpha',
        label: 'Alpha',
        path: '/work/alpha',
        previewSessions: projectSessions.slice(0, 3),
        repos: [],
        sessionCount: 4
      }
    ])
    setSidebarGrouping('project')
    setSidebarOrdering('updated')

    const { container } = renderClassicSidebar()

    const alphaNode = container.querySelector<HTMLElement>('[data-sessions-project="alpha"]')!
    const alphaLabels = [...alphaNode.querySelectorAll('button')].map(el => el.textContent ?? '').filter(Boolean)
    const ownerIdx = alphaLabels.findIndex(text => text.includes('Project Lead'))
    const runningIdx = alphaLabels.findIndex(text => text.includes('Running Worker'))
    const newerIdx = alphaLabels.findIndex(text => text.includes('Newer Worker'))

    expect(ownerIdx).toBeGreaterThan(-1)
    expect(runningIdx).toBeGreaterThan(ownerIdx)
    expect(newerIdx).toBeGreaterThan(runningIdx)
    // Capped to 3 preview rows: Middle Worker dropped behind Show all, owner stayed visible!
    expect(alphaLabels.some(text => text.includes('Middle Worker'))).toBe(false)

    // Home bucket stays in normal recency order.
    const homeNode = container.querySelector<HTMLElement>(`[data-sessions-project="${NO_PROJECT_ID}"]`)!
    const homeLabels = [...homeNode.querySelectorAll('button')].map(el => el.textContent ?? '').filter(Boolean)
    expect(homeLabels.findIndex(t => t.includes('Home Newer'))).toBeLessThan(
      homeLabels.findIndex(t => t.includes('Home Owner'))
    )
  })

  it('keeps an older owner at index 0 in Classic ProjectOverviewRow direct render before preview cap', () => {
    const project: SidebarProjectTree = {
      id: 'proj-direct',
      label: 'Direct',
      path: '/work/direct',
      repos: [],
      sessionCount: 4
    }
    const rows = [
      makeRow('w1', 400, { title: 'W1' }),
      makeRow('w2', 300, { title: 'W2' }),
      makeRow('w3', 200, { title: 'W3' }),
      makeRow('owner', 1, { title: 'Design Lead' })
    ]
    const rendered: string[] = []

    render(
      <RootTooltipProvider>
        <ProjectOverviewRow
          previewSessions={rows}
          project={project}
          renderRows={items => {
            rendered.push(...items.map(item => item.title ?? item.id))

            return <div>{items.map(item => item.title).join(',')}</div>
          }}
          sessionPriority={row => (row.id === 'owner' ? 1 : 0)}
        />
      </RootTooltipProvider>
    )

    expect(rendered).toEqual(['Design Lead', 'W1', 'W2'])
  })

  it('keeps an older owner at top of EnteredProjectContent lane before the 5-row page cap and never reorders profile groups', () => {
    const laneSessions = [
      makeRow('w1', 700, { is_active: true, title: 'W1' }),
      makeRow('w2', 600, { title: 'W2' }),
      makeRow('w3', 500, { title: 'W3' }),
      makeRow('w4', 400, { title: 'W4' }),
      makeRow('w5', 300, { title: 'W5' }),
      makeRow('w6', 200, { title: 'W6' }),
      makeRow('owner', 1, { title: 'Release Coordinator' })
    ]
    const enteredProject: SidebarProjectTree = {
      id: 'proj-entered',
      label: 'Entered',
      path: '/work/entered',
      repos: [
        {
          groups: [
            {
              id: 'main',
              isHome: true,
              isMain: true,
              label: 'main',
              path: '/work/entered',
              sessions: laneSessions
            }
          ],
          id: '/work/entered',
          label: 'entered',
          path: '/work/entered',
          sessionCount: laneSessions.length
        }
      ],
      sessionCount: laneSessions.length
    }

    const renderedInProject: string[] = []

    render(
      <RootTooltipProvider>
        <EnteredProjectContent
          project={enteredProject}
          renderRows={items => {
            renderedInProject.splice(0, renderedInProject.length, ...items.map(item => item.title ?? item.id))

            return <div>{items.map(item => item.title).join(',')}</div>
          }}
          sessionPriority={row => (row.id === 'owner' ? 1 : 0)}
        />
      </RootTooltipProvider>
    )

    // SIDEBAR_GROUP_PAGE = 5: older owner stays at index 0 above the fold!
    expect(renderedInProject).toEqual(['Release Coordinator', 'W1', 'W2', 'W3', 'W4'])

    cleanup()

    // Profile groups (mode: 'profile') must NOT apply project-owner sorting.
    const profileGroup: SidebarSessionGroup = {
      id: 'default',
      label: 'default',
      mode: 'profile',
      path: null,
      sessions: [makeRow('w1', 200, { title: 'W1' }), makeRow('owner', 1, { title: 'Owner' })]
    }
    const renderedInProfile: string[] = []

    render(
      <RootTooltipProvider>
        <SidebarWorkspaceGroup
          group={profileGroup}
          renderRows={items => {
            renderedInProfile.splice(0, renderedInProfile.length, ...items.map(item => item.title ?? item.id))

            return <div>{items.map(item => item.title).join(',')}</div>
          }}
          sessionPriority={row => (row.id === 'owner' ? 1 : 0)}
        />
      </RootTooltipProvider>
    )

    expect(renderedInProfile).toEqual(['W1', 'Owner'])
  })

  it('keeps classic overview showAllSessions date dividers clean with promoted owner on top', () => {
    disposers.push(
      registry.register({
        area: PROJECT_SESSION_ORDER_AREA,
        data: { priority: (row: { id: string }) => (row.id === 'old-owner' ? 1 : 0) },
        id: 'test-show-all-owner'
      })
    )

    const nowSec = Math.floor(Date.now() / 1000)
    const tenDaysAgo = nowSec - 10 * 86_400
    const rows = [
      makeRow('today-w1', nowSec - 60, { cwd: '/work/alpha', project_id: 'alpha', title: 'Today Worker' }),
      makeRow('old-w2', tenDaysAgo - 60, { cwd: '/work/alpha', project_id: 'alpha', title: 'Old Worker' }),
      makeRow('old-owner', tenDaysAgo - 120, { cwd: '/work/alpha', project_id: 'alpha', title: 'Ancient Owner' })
    ]

    $sessions.set(rows)
    $projects.set([makeProject('alpha', 'Alpha', '/work/alpha')])
    $projectTree.set([
      {
        id: 'alpha',
        label: 'Alpha',
        path: '/work/alpha',
        previewSessions: rows,
        repos: [],
        sessionCount: 3
      }
    ])
    $sidebarShowAllSessions.set(true)
    setSidebarGrouping('project')

    const { container } = renderClassicSidebar()
    const alphaNode = container.querySelector<HTMLElement>('[data-sessions-project="alpha"]')!
    const textButtons = within(alphaNode)
      .getAllByRole('button')
      .map(el => el.textContent ?? '')
    const ownerPos = textButtons.findIndex(t => t.includes('Ancient Owner'))
    const todayPos = textButtons.findIndex(t => t.includes('Today Worker'))
    const oldPos = textButtons.findIndex(t => t.includes('Old Worker'))

    expect(ownerPos).toBeGreaterThan(-1)
    expect(todayPos).toBeGreaterThan(ownerPos)
    expect(oldPos).toBeGreaterThan(todayPos)
  })

  it('keeps classic showAllSessions date dividers intact under status sort (non-empty manualOrderIds)', () => {
    disposers.push(
      registry.register({
        area: PROJECT_SESSION_ORDER_AREA,
        data: { priority: (row: { id: string }) => (row.id === 'old-owner' ? 1 : 0) },
        id: 'test-show-all-status-order'
      })
    )

    const nowSec = Math.floor(Date.now() / 1000)
    const tenDaysAgo = nowSec - 10 * 86_400
    // Old worker is running (`is_active: true`) so `ordering='status'` ranks it ahead of Today's idle worker.
    const rows = [
      makeRow('today-idle', nowSec - 60, { cwd: '/work/alpha', project_id: 'alpha', title: 'Today Idle Worker' }),
      makeRow('old-running', tenDaysAgo - 60, {
        cwd: '/work/alpha',
        is_active: true,
        project_id: 'alpha',
        title: 'Old Running Worker'
      }),
      makeRow('old-owner', tenDaysAgo - 120, { cwd: '/work/alpha', project_id: 'alpha', title: 'Ancient Owner' })
    ]

    $sessions.set(rows)
    $projects.set([makeProject('alpha', 'Alpha', '/work/alpha')])
    $projectTree.set([
      {
        id: 'alpha',
        label: 'Alpha',
        path: '/work/alpha',
        previewSessions: rows,
        repos: [],
        sessionCount: 3
      }
    ])
    $sidebarShowAllSessions.set(true)
    setSidebarGrouping('project')
    setSidebarOrdering('status')

    const { container } = renderClassicSidebar()
    const alphaNode = container.querySelector<HTMLElement>('[data-sessions-project="alpha"]')!
    const textButtons = within(alphaNode)
      .getAllByRole('button')
      .map(el => el.textContent ?? '')

    const ownerPos = textButtons.findIndex(t => t.includes('Ancient Owner'))
    const todayPos = textButtons.findIndex(t => t.includes('Today Idle Worker'))
    const oldPos = textButtons.findIndex(t => t.includes('Old Running Worker'))

    // Owner stays on top, Today's worker stays above the older-bucket divider, and a date divider separates them.
    expect(ownerPos).toBeGreaterThan(-1)
    expect(todayPos).toBeGreaterThan(ownerPos)
    expect(oldPos).toBeGreaterThan(todayPos)
    const dividerBetween = textButtons.slice(todayPos + 1, oldPos).some(text => text.trim().length > 0)
    expect(dividerBetween).toBe(true)
  })
})
