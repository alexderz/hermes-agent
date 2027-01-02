import { computed } from 'nanostores'

import { liveSessionProjectId } from '@/app/chat/sidebar/projects/workspace-groups'
import { Codecs, persistentAtom } from '@/lib/persisted'
import { forkParentId } from '@/lib/session-branch-tree'
import { agentSidebarKey, type AgentSidebarOwner } from '@/store/agent-sidebar-preferences'
import { $activeGatewayRoute, $gateway, activeGatewayConnectionId } from '@/store/gateway'
import { $primaryGatewayRoute } from '@/store/gateway-primary-route'
import { backendProjectOwnerMapForAgent } from '@/store/portal-project-owner-map'
import {
  $portalAgentProjects,
  $portalLocalProjectSessions,
  $portalNonExplicitShelfSessions,
  $portalOptimisticSessionProject,
  $portalProjectBackendSupport,
  $portalProjectSessions,
  type AgentPortalProjects,
  agentPortalProjectsFor,
  DETACHED_PORTAL_PROJECT,
  ownerSupportsProjectMembership,
  portalOptimisticKey,
  type PortalProjectBackendSessions,
  resolvePortalProjectForSession
} from '@/store/portal-projects'
import {
  $portalCarriedSessions,
  $portalNoProjectPreviewSessions,
  explicitLocalSessionFiling
} from '@/store/portal-projects-carried'
import { $activeGatewayProfile } from '@/store/profile'
import { $projectOwnerBySessionId, $projects } from '@/store/projects'
import { $cronSessions, $messagingSessions, $sessions, sessionMatchesStoredId, sessionPinId } from '@/store/session'
import { $archivedSessions } from '@/store/sidebar-archive'
import type { ProjectInfo, SessionInfo } from '@/types/hermes'

// Per-session color OVERRIDES — a user-picked color that wins over the inherited
// project color (#66565 layer 2). Desktop-local like pins, keyed by the DURABLE
// lineage id so a color survives auto-compression's session-id rotation. To take
// this to the TUI later, promote this one atom to a backend SessionInfo.color
// field — the resolver below and the picker UI stay exactly as they are.
export const $sessionColorOverrides = persistentAtom<Record<string, string>>(
  'hermes.desktop.sessionColors',
  {},
  Codecs.stringRecord
)

/** Resolved session color along with whether it came from an explicit per-session
 *  override (pinned exact hue) or an inherited colored project (eligible for sibling shade shifts). */
export interface SessionColorResolution {
  readonly color: string
  readonly source: 'override' | 'project'
}

// Set a session's override (null clears it → falls back to the project color).
export function setSessionColorOverride(durableId: string, color: null | string): void {
  const prev = $sessionColorOverrides.get()

  if (color) {
    $sessionColorOverrides.set({ ...prev, [durableId]: color })
  } else if (durableId in prev) {
    const next = { ...prev }
    delete next[durableId]
    $sessionColorOverrides.set(next)
  }
}

function normalizeOwnerConnectionId(connectionId: null | string | undefined): null | string {
  const trimmed = connectionId?.trim()

  return !trimmed || trimmed === 'local' ? null : trimmed
}

function sessionOwnerOf(session: SessionInfo): AgentSidebarOwner {
  return {
    connectionId: normalizeOwnerConnectionId(session.connection_id),
    profile: session.profile?.trim() || 'default'
  }
}

function sameSessionOwner(a: AgentSidebarOwner, b: SessionInfo): boolean {
  return agentSidebarKey(a) === agentSidebarKey(sessionOwnerOf(b))
}

/** True iff `owner` matches the active foreground gateway + profile that Classic `$projects`
 *  and `$projectOwnerBySessionId` currently represent (parity with `portal-projects-sync.ts`). */
function isClassicProjectsOwner(owner: AgentSidebarOwner): boolean {
  const activeConn = normalizeOwnerConnectionId(activeGatewayConnectionId())
  const ownerConn = normalizeOwnerConnectionId(owner.connectionId)
  const activeProfile = ($activeGatewayProfile.get() || 'default').trim().toLowerCase()
  const ownerProfile = (owner.profile || 'default').trim().toLowerCase()

  return ownerConn === activeConn && ownerProfile === activeProfile
}

/** Every cold session store consulted by `findKnownSessionById`. */
export const KNOWN_SESSION_STORES = [
  $sessions,
  $messagingSessions,
  $cronSessions,
  $portalProjectSessions,
  $portalLocalProjectSessions,
  $portalNonExplicitShelfSessions,
  $portalNoProjectPreviewSessions,
  $portalCarriedSessions,
  $archivedSessions
] as const

function findInSessionList(
  rows: readonly SessionInfo[] | null | undefined,
  matches: (row: SessionInfo) => boolean
): SessionInfo | null {
  if (!rows) {
    return null
  }

  for (const row of rows) {
    if (matches(row)) {
      return row
    }
  }

  return null
}

function findInSessionLists(
  lists: Iterable<readonly SessionInfo[] | null | undefined>,
  matches: (row: SessionInfo) => boolean
): SessionInfo | null {
  for (const list of lists) {
    const found = findInSessionList(list, matches)

    if (found) {
      return found
    }
  }

  return null
}

function findInPortalCaches(matches: (row: SessionInfo) => boolean): SessionInfo | null {
  for (const entry of Object.values($portalProjectSessions.get())) {
    const found = findInSessionList(entry.sessions, matches) ?? findInSessionList(entry.shelfSessions, matches)

    if (found) {
      return found
    }
  }

  for (const entry of Object.values($portalLocalProjectSessions.get())) {
    for (const item of entry.rows) {
      if (matches(item.row)) {
        return item.row
      }
    }
  }

  return (
    findInSessionLists(Object.values($portalNonExplicitShelfSessions.get()), matches) ??
    findInSessionLists(Object.values($portalNoProjectPreviewSessions.get()), matches) ??
    findInSessionList(
      Object.values($portalCarriedSessions.get()).map(entry => entry.row),
      matches
    )
  )
}

/** Look up a session across every store the sidebar renders from so open-chat visual identity
 *  and fork-ancestor inheritance see deep shelf, messaging, cron, carried, and archived rows. */
export function findKnownSessionById(sessionId: string, owner?: AgentSidebarOwner): SessionInfo | null {
  const trimmed = sessionId.trim()

  if (!trimmed) {
    return null
  }

  const matches = (row: SessionInfo) => sessionMatchesStoredId(row, trimmed) && (!owner || sameSessionOwner(owner, row))

  return (
    findInSessionLists([$sessions.get(), $messagingSessions.get(), $cronSessions.get()], matches) ??
    findInPortalCaches(matches) ??
    findInSessionList($archivedSessions.get(), matches)
  )
}

type ProjectColorOutcome =
  | { readonly kind: 'authoritative-none' }
  | { readonly kind: 'resolved'; readonly resolution: SessionColorResolution }
  | { readonly kind: 'unresolved' }

function resolvePortalOwnedProjectColor(
  session: SessionInfo,
  portalProjects: Readonly<Record<string, AgentPortalProjects>>,
  portalProjectSessions: Readonly<Record<string, PortalProjectBackendSessions>>,
  optimisticMap: Readonly<Record<string, string | null | undefined>>,
  backendSupport: Readonly<Record<string, boolean>>,
  classicOwners: ReadonlyMap<string, string>,
  ownerMapCache?: Map<string, ReadonlyMap<string, string>>
): ProjectColorOutcome {
  const owner = sessionOwnerOf(session)
  const entry = agentPortalProjectsFor(portalProjects, owner)
  const optKey = portalOptimisticKey(owner, session.id)
  const optimistic = Object.hasOwn(optimisticMap, optKey) ? optimisticMap[optKey] : undefined
  const backendSupportsProjectId = ownerSupportsProjectMembership(owner, [session], backendSupport)

  // Explicit detachment (optimistic, backend `project_id === ""`, or legacy local detach) is
  // authoritative: stop Classic `cwd` fallback and fork-ancestor inheritance so the row stays loose.
  if (optimistic === DETACHED_PORTAL_PROJECT) {
    return { kind: 'authoritative-none' }
  }

  if (
    optimistic === undefined &&
    Object.hasOwn(session, 'project_id') &&
    session.project_id === DETACHED_PORTAL_PROJECT
  ) {
    return { kind: 'authoritative-none' }
  }

  if (
    optimistic === undefined &&
    !backendSupportsProjectId &&
    explicitLocalSessionFiling(entry.sessionProject, session) === DETACHED_PORTAL_PROJECT
  ) {
    return { kind: 'authoritative-none' }
  }

  if (entry.projects.length === 0) {
    return { kind: 'unresolved' }
  }

  const cacheKey = agentSidebarKey(owner)
  let portalBackendOwnerMap = ownerMapCache?.get(cacheKey)

  if (!portalBackendOwnerMap) {
    const validProjectIds = new Set(entry.projects.filter(project => !project.archived).map(project => project.id))
    portalBackendOwnerMap = backendProjectOwnerMapForAgent(portalProjectSessions, owner, validProjectIds)
    ownerMapCache?.set(cacheKey, portalBackendOwnerMap)
  }

  const projectId =
    resolvePortalProjectForSession(entry, session, portalBackendOwnerMap, {
      backendSupportsProjectId,
      optimistic
    }) ??
    (portalBackendOwnerMap.size === 0 && isClassicProjectsOwner(owner)
      ? resolvePortalProjectForSession(entry, session, classicOwners, {
          backendSupportsProjectId,
          optimistic
        })
      : null)

  if (!projectId) {
    return { kind: 'unresolved' }
  }

  const project = entry.projects.find(item => !item.archived && item.id === projectId)

  if (!project) {
    return { kind: 'unresolved' }
  }

  const color = project.color?.trim()

  return color ? { kind: 'resolved', resolution: { color, source: 'project' } } : { kind: 'authoritative-none' }
}

function resolveProjectSessionColor(
  session: SessionInfo,
  projects: ProjectInfo[],
  owners: ReadonlyMap<string, string>,
  portalProjects: Readonly<Record<string, AgentPortalProjects>>,
  portalProjectSessions: Readonly<Record<string, PortalProjectBackendSessions>>,
  optimisticMap: Readonly<Record<string, string | null | undefined>>,
  backendSupport: Readonly<Record<string, boolean>>,
  ownerMapCache?: Map<string, ReadonlyMap<string, string>>
): ProjectColorOutcome {
  const portalOutcome = resolvePortalOwnedProjectColor(
    session,
    portalProjects,
    portalProjectSessions,
    optimisticMap,
    backendSupport,
    owners,
    ownerMapCache
  )

  if (portalOutcome.kind !== 'unresolved') {
    return portalOutcome
  }

  if (!isClassicProjectsOwner(sessionOwnerOf(session))) {
    return { kind: 'unresolved' }
  }

  const classicProjectId = liveSessionProjectId(session, projects, owners)

  if (classicProjectId) {
    const classicProject = projects.find(project => project.id === classicProjectId)

    if (classicProject) {
      const classicColor = classicProject.color?.trim()

      return classicColor
        ? { kind: 'resolved', resolution: { color: classicColor, source: 'project' } }
        : { kind: 'authoritative-none' }
    }
  }

  return { kind: 'unresolved' }
}

// Precedence in one place: an explicit per-session override wins over the
// inherited project color. An explicit detach or an uncolored active project is
// authoritative and stops both Classic cwd fallback and fork-ancestor
// inheritance. When an unresolved branched child carries no project/cwd metadata
// of its own, inherit its fork ancestor's project color so Pinned, Project,
// Branch, and Open Chat stay 1-to-1 consistent.
function resolveSessionColorEntry(
  session: SessionInfo,
  projects: ProjectInfo[],
  overrides: Record<string, string>,
  owners: ReadonlyMap<string, string>,
  portalProjects: Readonly<Record<string, AgentPortalProjects>>,
  portalProjectSessions: Readonly<Record<string, PortalProjectBackendSessions>>,
  optimisticMap: Readonly<Record<string, string | null | undefined>>,
  backendSupport: Readonly<Record<string, boolean>>,
  ownerMapCache?: Map<string, ReadonlyMap<string, string>>
): SessionColorResolution | undefined {
  const override = overrides[sessionPinId(session)]?.trim()

  if (override) {
    return { color: override, source: 'override' }
  }

  const directProject = resolveProjectSessionColor(
    session,
    projects,
    owners,
    portalProjects,
    portalProjectSessions,
    optimisticMap,
    backendSupport,
    ownerMapCache
  )

  if (directProject.kind === 'resolved') {
    return directProject.resolution
  }

  if (directProject.kind === 'authoritative-none') {
    return undefined
  }

  const visited = new Set<string>([session.id])
  let current: SessionInfo = session

  for (let depth = 0; depth < 16; depth += 1) {
    const parentId = forkParentId(current)

    if (!parentId || visited.has(parentId)) {
      break
    }

    const parent = findKnownSessionById(parentId, sessionOwnerOf(current))

    if (!parent || visited.has(parent.id)) {
      break
    }

    visited.add(parentId)
    visited.add(parent.id)

    const parentProject = resolveProjectSessionColor(
      parent,
      projects,
      owners,
      portalProjects,
      portalProjectSessions,
      optimisticMap,
      backendSupport,
      ownerMapCache
    )

    if (parentProject.kind === 'resolved') {
      return parentProject.resolution
    }

    if (parentProject.kind === 'authoritative-none') {
      break
    }

    current = parent
  }

  return undefined
}

// The resolved color for every session, keyed by live session id — the ONE
// source of truth both the sidebar rows and the pane tabs read, so the two
// surfaces can never drift. Recomputed only when the session list, projects, or
// overrides change (all cold atoms; the working/streaming pulse lives in
// $sessionStates, so a busy flip never rebuilds this), and every consumer reads
// it as an O(1) lookup rather than re-deriving membership per render.
export const $sessionColorById = computed(
  [
    $sessions,
    $messagingSessions,
    $cronSessions,
    $portalProjectSessions,
    $portalLocalProjectSessions,
    $portalNonExplicitShelfSessions,
    $portalNoProjectPreviewSessions,
    $portalCarriedSessions,
    $archivedSessions,
    $projects,
    $sessionColorOverrides,
    $projectOwnerBySessionId,
    $portalAgentProjects,
    $portalOptimisticSessionProject,
    $portalProjectBackendSupport,
    $activeGatewayProfile,
    $primaryGatewayRoute,
    $activeGatewayRoute,
    $gateway
  ],
  (
    sessions,
    _messagingSessions,
    _cronSessions,
    portalProjectSessions,
    _portalLocalProjectSessions,
    _portalNonExplicitShelfSessions,
    _portalNoProjectPreviewSessions,
    _portalCarriedSessions,
    _archivedSessions,
    projects,
    overrides,
    owners,
    portalProjects,
    optimisticMap,
    backendSupport
  ) => {
    const map: Record<string, string> = {}
    const ownerMapCache = new Map<string, ReadonlyMap<string, string>>()

    for (const session of sessions) {
      const resolved = resolveSessionColorEntry(
        session,
        projects,
        overrides,
        owners,
        portalProjects,
        portalProjectSessions,
        optimisticMap,
        backendSupport,
        ownerMapCache
      )

      if (resolved) {
        map[session.id] = resolved.color
      }
    }

    return map
  }
)

/** Cold stores that affect `sessionColorResolutionFor` — shared by sidebar rows and open chat. */
export const SESSION_COLOR_SUBSCRIPTION_STORES = [
  $sessionColorById,
  ...KNOWN_SESSION_STORES,
  $projects,
  $projectOwnerBySessionId,
  $sessionColorOverrides,
  $portalAgentProjects,
  $portalOptimisticSessionProject,
  $portalProjectBackendSupport,
  $activeGatewayProfile,
  $primaryGatewayRoute,
  $activeGatewayRoute,
  $gateway
] as const

/** Resolve a session's color together with its origin (`override` vs inherited `project`). */
export function sessionColorResolutionFor(session: null | SessionInfo | undefined): SessionColorResolution | undefined {
  if (!session) {
    return undefined
  }

  return resolveSessionColorEntry(
    session,
    $projects.get(),
    $sessionColorOverrides.get(),
    $projectOwnerBySessionId.get(),
    $portalAgentProjects.get(),
    $portalProjectSessions.get(),
    $portalOptimisticSessionProject.get(),
    $portalProjectBackendSupport.get()
  )
}

// The color for a single session object (the tabs already hold the SessionInfo
// they render, so they resolve through the same map the sidebar reads). A row
// that isn't in `$sessions` — e.g. a project-tree session older than the
// paginated recents page, opened as a tab — misses the map, so fall back to the
// same resolver the map is built from.
export function sessionColorFor(session: null | SessionInfo | undefined): string | undefined {
  if (!session) {
    return undefined
  }

  return $sessionColorById.get()[session.id] ?? sessionColorResolutionFor(session)?.color
}
