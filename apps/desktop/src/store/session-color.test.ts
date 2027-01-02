import { afterEach, describe, expect, it } from 'vitest'

import type { ProjectInfo } from '@/types/hermes'

import { makeCwdSession } from '../test/session-info'

import { agentSidebarKey } from './agent-sidebar-preferences'
import { $primaryGatewayRoute } from './gateway-primary-route'
import {
  $portalAgentProjects,
  $portalLocalProjectSessions,
  $portalNonExplicitShelfSessions,
  $portalOptimisticSessionProject,
  $portalProjectBackendSupport,
  $portalProjectSessions,
  DETACHED_PORTAL_PROJECT,
  portalOptimisticKey,
  portalProjectCacheKey
} from './portal-projects'
import { $portalCarriedSessions, $portalNoProjectPreviewSessions } from './portal-projects-carried'
import { $activeGatewayProfile } from './profile'
import { $projects, $projectTree } from './projects'
import { $cronSessions, $messagingSessions, $sessions } from './session'
import {
  $sessionColorById,
  $sessionColorOverrides,
  findKnownSessionById,
  sessionColorFor,
  sessionColorResolutionFor,
  setSessionColorOverride
} from './session-color'
import { $archivedSessions } from './sidebar-archive'

function makeProject(id: string, folders: string[], color: null | string): ProjectInfo {
  return {
    archived: false,
    board_slug: null,
    color,
    created_at: 0,
    description: null,
    folders: folders.map((path, i) => ({ added_at: 0, is_primary: i === 0, label: null, path })),
    icon: null,
    id,
    name: id,
    primary_path: folders[0] ?? null,
    slug: id
  }
}

afterEach(() => {
  $sessions.set([])
  $messagingSessions.set([])
  $cronSessions.set([])
  $archivedSessions.set([])
  $projects.set([])
  $projectTree.set([])
  $sessionColorOverrides.set({})
  $portalAgentProjects.set({})
  $portalProjectSessions.set({})
  $portalLocalProjectSessions.set({})
  $portalNonExplicitShelfSessions.set({})
  $portalNoProjectPreviewSessions.set({})
  $portalCarriedSessions.set({})
  $portalOptimisticSessionProject.set({})
  $portalProjectBackendSupport.set({})
  $activeGatewayProfile.set('default')
  $primaryGatewayRoute.set({ connectionId: null, mode: null })
})

/** A colored project as the owning agent's own `projects.list` reports it. */
function setAgentProject(owner: { connectionId: null | string; profile: string }, color: null | string) {
  $portalAgentProjects.set({
    [agentSidebarKey(owner)]: {
      projects: [{ backend: true, color, createdAt: 0, id: 'p_design', name: 'Design', path: '/srv/design' }],
      sessionProject: {}
    }
  })
}

describe('$sessionColorById', () => {
  it('maps each session under a colored project to that color, keyed by live id', () => {
    const a = makeCwdSession('/www/app/src', { git_repo_root: '/www/app' })
    const b = makeCwdSession('/other/place')

    $projects.set([makeProject('p_app', ['/www/app'], '#4a9eff')])
    $sessions.set([a, b])

    const map = $sessionColorById.get()

    expect(map[a.id]).toBe('#4a9eff')
    // Sessions with no colored project are absent (a sparse map, not null-filled).
    expect(b.id in map).toBe(false)
  })

  it('recomputes when the projects list changes (color applied later)', () => {
    const a = makeCwdSession('/www/app', { git_repo_root: '/www/app' })

    $sessions.set([a])
    $projects.set([makeProject('p_app', ['/www/app'], null)])
    expect($sessionColorById.get()[a.id]).toBeUndefined()

    $projects.set([makeProject('p_app', ['/www/app'], '#7bc86c')])
    expect($sessionColorById.get()[a.id]).toBe('#7bc86c')
  })
})

describe('$sessionColorOverrides', () => {
  it('clearing an override falls back to the project color', () => {
    const a = makeCwdSession('/www/app', { git_repo_root: '/www/app' })

    $projects.set([makeProject('p_app', ['/www/app'], '#4a9eff')])
    $sessions.set([a])

    setSessionColorOverride(a.id, '#ff0000')
    expect($sessionColorById.get()[a.id]).toBe('#ff0000')

    setSessionColorOverride(a.id, null)
    expect($sessionColorById.get()[a.id]).toBe('#4a9eff')
  })

  it('keys on the durable lineage id so a color survives compression', () => {
    // The live id rotates on auto-compression; the override is stored against the
    // lineage root, so the continuation tip still resolves to the same color.
    const root = makeCwdSession('/x', { id: 'root' })
    const tip = makeCwdSession('/x', { id: 'tip', _lineage_root_id: 'root' })

    setSessionColorOverride('root', '#abcdef')

    $sessions.set([tip])
    expect($sessionColorById.get().tip).toBe('#abcdef')
  })
})

describe('a chat on a machine that is not the active gateway', () => {
  // Portal launch and machine switches list every agent's chats while `$projects`
  // only mirrors the ACTIVE profile's rows, so the inherited color must come from
  // the row's own agent (#176223).
  it('inherits the color its own agent’s project carries', () => {
    const remote = makeCwdSession('/srv/design', { connection_id: 'studio' })

    setAgentProject({ connectionId: 'studio', profile: 'default' }, '#ff7a45')
    $sessions.set([remote])

    expect($projects.get()).toEqual([])
    expect($sessionColorById.get()[remote.id]).toBe('#ff7a45')
    expect(sessionColorFor(remote)).toBe('#ff7a45')
  })

  it('follows that agent’s explicit project membership for a chat outside the folder', () => {
    const moved = makeCwdSession('/tmp/scratch', {
      connection_id: 'studio',
      profile: 'work',
      project_id: 'p_design'
    })

    setAgentProject({ connectionId: 'studio', profile: 'work' }, '#ff7a45')
    $sessions.set([moved])

    expect($sessionColorById.get()[moved.id]).toBe('#ff7a45')
  })

  it('keeps the remote agent’s own color when the active gateway has a different color on the same folder', () => {
    const remote = makeCwdSession('/srv/design', { connection_id: 'studio', profile: 'default' })

    $projects.set([makeProject('p_local', ['/srv/design'], '#4a9eff')])
    setAgentProject({ connectionId: 'studio', profile: 'default' }, '#ff7a45')
    $sessions.set([remote])

    expect($sessionColorById.get()[remote.id]).toBe('#ff7a45')
    expect(sessionColorFor(remote)).toBe('#ff7a45')
  })

  it('colors a sibling-worktree chat whose membership comes only from projects.project_sessions', () => {
    const owner = { connectionId: 'studio', profile: 'default' }
    const worktree = makeCwdSession('/srv/worktree-elsewhere', {
      connection_id: 'studio',
      id: 's-wt',
      profile: 'default'
    })

    setAgentProject(owner, '#ff7a45')
    $portalProjectSessions.set({
      [`${agentSidebarKey(owner)}::p_design`]: {
        failed: false,
        hasMore: false,
        loading: false,
        nextCursor: null,
        sessionCount: 1,
        sessionIds: ['s-wt'],
        sessions: [worktree]
      }
    })
    $sessions.set([worktree])

    expect($sessionColorById.get()['s-wt']).toBe('#ff7a45')
    expect(sessionColorFor(worktree)).toBe('#ff7a45')
  })

  it('follows an optimistic project move before the server reply updates project_id', () => {
    const owner = { connectionId: 'studio', profile: 'default' }
    const chat = makeCwdSession('/srv/design', {
      connection_id: 'studio',
      id: 's-move',
      profile: 'default',
      project_id: 'p_design'
    })

    $portalAgentProjects.set({
      [agentSidebarKey(owner)]: {
        projects: [
          { backend: true, color: '#ff7a45', createdAt: 0, id: 'p_design', name: 'Design', path: '/srv/design' },
          { backend: true, color: '#22c55e', createdAt: 0, id: 'p_ship', name: 'Ship', path: '/srv/ship' }
        ],
        sessionProject: {}
      }
    })
    $sessions.set([chat])
    expect($sessionColorById.get()['s-move']).toBe('#ff7a45')

    $portalOptimisticSessionProject.set({ [portalOptimisticKey(owner, 's-move')]: 'p_ship' })
    expect($sessionColorById.get()['s-move']).toBe('#22c55e')
  })
})

describe('sessionColorFor', () => {
  it('reads a single session through the same shared map', () => {
    const a = makeCwdSession('/www/app', { git_repo_root: '/www/app' })

    $projects.set([makeProject('p_app', ['/www/app'], '#5865f2')])
    $sessions.set([a])

    expect(sessionColorFor(a)).toBe('#5865f2')
  })
  it('returns undefined for a null/absent session', () => {
    expect(sessionColorFor(null)).toBeUndefined()
    expect(sessionColorFor(undefined)).toBeUndefined()
  })

  it('distinguishes explicit overrides from inherited project colors and resolves Portal project + branch inheritance', () => {
    const parent = makeCwdSession('/www/atlas', { id: 'atlas-parent', profile: 'default' })
    const branch = makeCwdSession(null, {
      _branched_from: 'atlas-parent',
      id: 'atlas-branch',
      parent_session_id: 'atlas-parent',
      profile: 'default'
    })
    const otherProfileBranch = makeCwdSession(null, {
      _branched_from: 'atlas-parent',
      id: 'other-branch',
      parent_session_id: 'atlas-parent',
      profile: 'ops'
    })

    $projects.set([makeProject('p_atlas', ['/www/atlas'], '#3b82f6')])
    $sessions.set([parent, branch, otherProfileBranch])

    expect(sessionColorResolutionFor(parent)).toEqual({ color: '#3b82f6', source: 'project' })
    expect(sessionColorResolutionFor(branch)).toEqual({ color: '#3b82f6', source: 'project' })
    expect(sessionColorResolutionFor(otherProfileBranch)).toBeUndefined()

    setSessionColorOverride('atlas-parent', '#ec4899')
    expect(sessionColorResolutionFor(parent)).toEqual({ color: '#ec4899', source: 'override' })
    // Branch still inherits the project color, not the parent's per-session override.
    expect(sessionColorResolutionFor(branch)).toEqual({ color: '#3b82f6', source: 'project' })

    // Portal local-only project color resolves immediately for filed sessions.
    const localChat = makeCwdSession(null, { id: 'local-chat', profile: 'default' })
    $sessions.set([parent, branch, localChat])
    $portalAgentProjects.set({
      [agentSidebarKey({ connectionId: null, profile: 'default' })]: {
        projects: [{ color: '#f97316', createdAt: 1, id: 'portal-ember', name: 'Ember' }],
        sessionProject: { 'local-chat': 'portal-ember' }
      }
    })

    expect(sessionColorResolutionFor(localChat)).toEqual({ color: '#f97316', source: 'project' })
    expect($sessionColorById.get()['local-chat']).toBe('#f97316')
  })

  it('finds sessions across shelf, messaging, cron, carried, preview, and archived stores', () => {
    const owner = { connectionId: null, profile: 'default' }
    const shelfParent = makeCwdSession('/www/atlas', { id: 'shelf-parent', profile: 'default' })
    const msgChat = makeCwdSession('/www/atlas', { id: 'msg-1', profile: 'default', source: 'telegram' })
    const cronChat = makeCwdSession('/www/atlas', { id: 'cron-1', profile: 'default', source: 'cron' })
    const nonExplicitShelf = makeCwdSession(null, { id: 'shelf-loose-1', profile: 'default' })
    const previewChat = makeCwdSession(null, { id: 'preview-1', profile: 'default' })
    const carriedChat = makeCwdSession(null, { id: 'carried-1', profile: 'default' })
    const archivedChat = makeCwdSession('/www/atlas', { archived: true, id: 'archived-1', profile: 'default' })
    const branchOfShelf = makeCwdSession(null, {
      _branched_from: 'shelf-parent',
      id: 'branch-of-shelf',
      parent_session_id: 'shelf-parent',
      profile: 'default'
    })

    $projects.set([makeProject('p_atlas', ['/www/atlas'], '#3b82f6')])
    $sessions.set([branchOfShelf])
    $messagingSessions.set([msgChat])
    $cronSessions.set([cronChat])
    $archivedSessions.set([archivedChat])
    $portalNonExplicitShelfSessions.set({ [agentSidebarKey(owner)]: [nonExplicitShelf] })
    $portalNoProjectPreviewSessions.set({ [agentSidebarKey(owner)]: [previewChat] })
    $portalCarriedSessions.set({
      'carried-1': { agent: agentSidebarKey(owner), carriedAt: 1, row: carriedChat, tombstones: new Map() }
    })
    $portalProjectSessions.set({
      [portalProjectCacheKey(owner, 'p_atlas')]: {
        failed: false,
        hasMore: false,
        loading: false,
        loadingMore: false,
        nextCursor: null,
        sessionCount: 1,
        sessionIds: ['shelf-parent'],
        sessions: [],
        shelfSessions: [shelfParent]
      }
    })

    expect(findKnownSessionById('shelf-parent')?.id).toBe('shelf-parent')
    expect(findKnownSessionById('msg-1')?.id).toBe('msg-1')
    expect(findKnownSessionById('cron-1')?.id).toBe('cron-1')
    expect(findKnownSessionById('shelf-loose-1')?.id).toBe('shelf-loose-1')
    expect(findKnownSessionById('preview-1')?.id).toBe('preview-1')
    expect(findKnownSessionById('carried-1')?.id).toBe('carried-1')
    expect(findKnownSessionById('archived-1')?.id).toBe('archived-1')
    expect(sessionColorResolutionFor(branchOfShelf)).toEqual({ color: '#3b82f6', source: 'project' })
    expect($sessionColorById.get()['branch-of-shelf']).toBe('#3b82f6')
  })

  it('reactively updates from $portalProjectSessions via per-owner backendProjectOwnerMapForAgent', () => {
    const defaultOwner = { connectionId: null, profile: 'default' }
    const opsOwner = { connectionId: null, profile: 'ops' }
    const defaultChat = makeCwdSession(null, { id: 'paged-1', profile: 'default' })
    const opsChat = makeCwdSession(null, { id: 'paged-ops-1', profile: 'ops' })

    $sessions.set([defaultChat, opsChat])
    $portalAgentProjects.set({
      [agentSidebarKey(defaultOwner)]: {
        projects: [{ backend: true, color: '#2563eb', createdAt: 1, id: 'p_atlas', name: 'Atlas' }],
        sessionProject: {}
      },
      [agentSidebarKey(opsOwner)]: {
        projects: [{ backend: true, color: '#10b981', createdAt: 1, id: 'p_ops', name: 'Ops' }],
        sessionProject: {}
      }
    })

    // Before async project hydration, neither session has a project color.
    expect($sessionColorById.get()['paged-1']).toBeUndefined()
    expect($sessionColorById.get()['paged-ops-1']).toBeUndefined()

    // Async hydration of $portalProjectSessions updates $sessionColorById per owner.
    $portalProjectSessions.set({
      [portalProjectCacheKey(defaultOwner, 'p_atlas')]: {
        failed: false,
        hasMore: false,
        loading: false,
        loadingMore: false,
        nextCursor: null,
        sessionCount: 1,
        sessionIds: ['paged-1'],
        sessions: [defaultChat],
        shelfSessions: []
      },
      [portalProjectCacheKey(opsOwner, 'p_ops')]: {
        failed: false,
        hasMore: false,
        loading: false,
        loadingMore: false,
        nextCursor: null,
        sessionCount: 1,
        sessionIds: ['paged-ops-1'],
        sessions: [opsChat],
        shelfSessions: []
      }
    })

    expect($sessionColorById.get()['paged-1']).toBe('#2563eb')
    expect($sessionColorById.get()['paged-ops-1']).toBe('#10b981')
  })

  it('stops Classic cwd fallback and fork-ancestor inheritance on detached or uncolored-project sessions', () => {
    const owner = { connectionId: null, profile: 'default' }
    const coloredParent = makeCwdSession('/www/atlas', {
      id: 'parent-colored',
      profile: 'default',
      project_id: 'p_atlas'
    })
    const detachedByBackend = makeCwdSession('/www/atlas', {
      _branched_from: 'parent-colored',
      id: 'branch-detached-backend',
      parent_session_id: 'parent-colored',
      profile: 'default',
      project_id: DETACHED_PORTAL_PROJECT
    })
    const movedToUncolored = makeCwdSession('/www/atlas', {
      _branched_from: 'parent-colored',
      id: 'branch-uncolored-project',
      parent_session_id: 'parent-colored',
      profile: 'default',
      project_id: 'p_plain'
    })
    const detachedOptimistic = makeCwdSession('/www/atlas', {
      _branched_from: 'parent-colored',
      id: 'branch-detached-optimistic',
      parent_session_id: 'parent-colored',
      profile: 'default',
      project_id: 'p_atlas'
    })
    const detachedLegacyLocal = makeCwdSession('/www/atlas', {
      _branched_from: 'parent-colored',
      id: 'branch-detached-local',
      profile: 'ops'
    })

    $projects.set([makeProject('p_atlas', ['/www/atlas'], '#3b82f6')])
    $portalAgentProjects.set({
      [agentSidebarKey(owner)]: {
        projects: [
          { backend: true, color: '#3b82f6', createdAt: 1, id: 'p_atlas', name: 'Atlas', path: '/www/atlas' },
          { backend: true, color: null, createdAt: 2, id: 'p_plain', name: 'Plain' }
        ],
        sessionProject: {}
      },
      [agentSidebarKey({ connectionId: null, profile: 'ops' })]: {
        projects: [{ color: '#3b82f6', createdAt: 1, id: 'p_ops_atlas', name: 'Ops Atlas', path: '/www/atlas' }],
        sessionProject: { 'branch-detached-local': DETACHED_PORTAL_PROJECT }
      }
    })
    $portalProjectBackendSupport.set({
      [agentSidebarKey(owner)]: true,
      [agentSidebarKey({ connectionId: null, profile: 'ops' })]: false
    })
    $portalOptimisticSessionProject.set({
      [portalOptimisticKey(owner, 'branch-detached-optimistic')]: DETACHED_PORTAL_PROJECT
    })
    $sessions.set([coloredParent, detachedByBackend, movedToUncolored, detachedOptimistic, detachedLegacyLocal])

    expect(sessionColorResolutionFor(coloredParent)).toEqual({ color: '#3b82f6', source: 'project' })
    expect(sessionColorResolutionFor(detachedByBackend)).toBeUndefined()
    expect(sessionColorResolutionFor(movedToUncolored)).toBeUndefined()
    expect(sessionColorResolutionFor(detachedOptimistic)).toBeUndefined()
    expect(sessionColorResolutionFor(detachedLegacyLocal)).toBeUndefined()
    expect($sessionColorById.get()['branch-detached-backend']).toBeUndefined()
    expect($sessionColorById.get()['branch-uncolored-project']).toBeUndefined()
    expect($sessionColorById.get()['branch-detached-optimistic']).toBeUndefined()
    expect($sessionColorById.get()['branch-detached-local']).toBeUndefined()
  })

  it('normalizes local connection_id, blocks cross-agent/cross-profile Classic $projects bleed, and follows active gateway/profile switches', () => {
    const localDefault = makeCwdSession('/www/atlas', {
      connection_id: 'local',
      id: 'shared-id',
      profile: 'default'
    })
    const secondaryProfileLoose = makeCwdSession('/www/atlas', {
      connection_id: 'local',
      id: 'ops-loose',
      profile: 'ops'
    })
    const remoteSameIdAndCwd = makeCwdSession('/www/atlas', {
      connection_id: 'gw-remote',
      id: 'shared-id',
      profile: 'default'
    })
    const remoteOps = makeCwdSession('/www/atlas', {
      connection_id: 'gw-remote',
      id: 'remote-ops-chat',
      profile: 'ops'
    })

    $primaryGatewayRoute.set({ connectionId: 'local', mode: 'local' })
    $activeGatewayProfile.set('default')
    $projects.set([makeProject('p_atlas', ['/www/atlas'], '#3b82f6')])
    $projectTree.set([
      {
        color: '#3b82f6',
        id: 'p_atlas',
        label: 'Atlas',
        path: '/www/atlas',
        repos: [],
        sessionCount: 1,
        sessionIds: ['shared-id']
      }
    ])
    $sessions.set([localDefault, secondaryProfileLoose, remoteSameIdAndCwd, remoteOps])

    // (a) Local default session stamped connection_id: 'local' matches Classic $projects and owner lookup.
    expect(sessionColorResolutionFor(localDefault)).toEqual({ color: '#3b82f6', source: 'project' })
    expect($sessionColorById.get()['shared-id']).toBe('#3b82f6')
    // External findKnownSessionById callers get identical 'local'/whitespace owner normalization.
    expect(findKnownSessionById('shared-id', { connectionId: ' local ', profile: ' default ' })?.connection_id).toBe(
      'local'
    )
    expect(findKnownSessionById('shared-id', { connectionId: 'gw-remote', profile: 'default' })?.connection_id).toBe(
      'gw-remote'
    )

    // (b) Secondary profile and remote loose sessions do NOT bleed active profile's Classic $projects or $projectOwnerBySessionId.
    expect(sessionColorResolutionFor(secondaryProfileLoose)).toBeUndefined()
    expect(sessionColorResolutionFor(remoteSameIdAndCwd)).toBeUndefined()
    expect(sessionColorResolutionFor(remoteOps)).toBeUndefined()
    expect($sessionColorById.get()['ops-loose']).toBeUndefined()
    expect($sessionColorById.get()['remote-ops-chat']).toBeUndefined()

    // (c) Switching Classic to a secondary profile or remote gateway reactively scopes $projects to the new active owner.
    $activeGatewayProfile.set('ops')
    expect(sessionColorResolutionFor(secondaryProfileLoose)).toEqual({ color: '#3b82f6', source: 'project' })
    expect(sessionColorResolutionFor(localDefault)).toBeUndefined()
    expect($sessionColorById.get()['ops-loose']).toBe('#3b82f6')

    $primaryGatewayRoute.set({ connectionId: 'gw-remote', mode: 'remote' })
    expect(sessionColorResolutionFor(remoteOps)).toEqual({ color: '#3b82f6', source: 'project' })
    expect(sessionColorResolutionFor(secondaryProfileLoose)).toBeUndefined()
    expect($sessionColorById.get()['remote-ops-chat']).toBe('#3b82f6')
  })

  it('reactively updates $sessionColorById when fork parents hydrate into carried, archived, or messaging stores and guards lineage cycles', () => {
    const owner = { connectionId: null, profile: 'default' }
    const branchOfCarried = makeCwdSession(null, {
      _branched_from: 'carried-parent',
      id: 'branch-carried',
      parent_session_id: 'carried-parent',
      profile: 'default'
    })
    const branchOfArchived = makeCwdSession(null, {
      _branched_from: 'archived-parent',
      id: 'branch-archived',
      parent_session_id: 'archived-parent',
      profile: 'default'
    })
    const branchOfMessaging = makeCwdSession(null, {
      _branched_from: 'msg-parent',
      id: 'branch-msg',
      parent_session_id: 'msg-parent',
      profile: 'default'
    })
    // Lineage-alias cycle: branch points to its own _lineage_root_id which resolves back to itself.
    const selfAliasCycle = makeCwdSession(null, {
      _branched_from: 'cycle-root',
      _lineage_root_id: 'cycle-root',
      id: 'cycle-tip',
      parent_session_id: 'cycle-root',
      profile: 'default'
    })

    $projects.set([makeProject('p_atlas', ['/www/atlas'], '#3b82f6')])
    $sessions.set([branchOfCarried, branchOfArchived, branchOfMessaging, selfAliasCycle])

    expect($sessionColorById.get()['branch-carried']).toBeUndefined()
    expect($sessionColorById.get()['branch-archived']).toBeUndefined()
    expect($sessionColorById.get()['branch-msg']).toBeUndefined()
    expect(sessionColorResolutionFor(selfAliasCycle)).toBeUndefined()

    $portalCarriedSessions.set({
      'carried-parent': {
        agent: agentSidebarKey(owner),
        carriedAt: 1,
        row: makeCwdSession('/www/atlas', { id: 'carried-parent', profile: 'default' }),
        tombstones: new Map()
      }
    })
    expect($sessionColorById.get()['branch-carried']).toBe('#3b82f6')

    $archivedSessions.set([makeCwdSession('/www/atlas', { archived: true, id: 'archived-parent', profile: 'default' })])
    expect($sessionColorById.get()['branch-archived']).toBe('#3b82f6')

    $messagingSessions.set([makeCwdSession('/www/atlas', { id: 'msg-parent', profile: 'default', source: 'telegram' })])
    expect($sessionColorById.get()['branch-msg']).toBe('#3b82f6')
  })
})
