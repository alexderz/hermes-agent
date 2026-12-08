// @vitest-environment jsdom
import { act, cleanup, renderHook } from '@testing-library/react'
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest'

import { $draftModelOverride, draftOwnerKey } from '@/app/chat/draft-profile-state'
import { paneMirror } from '@/app/chat/pane-mirror'
import { frontUntouchedDraftTab } from '@/app/chat/reuse-draft-tab'
import {
  createOpenNewSessionInProfileAction,
  createRetargetTileDraftProfileAction,
  retargetPrimaryDraftProfile
} from '@/app/chat/tile-draft-retarget'
import { $workspaceIsPage } from '@/app/routes'
import { useSessionActions } from '@/app/session/hooks/use-session-actions'
import type { ClientSessionState } from '@/app/types'
import * as model from '@/components/pane-shell/tree/model'
import * as tree from '@/components/pane-shell/tree/store'
import { registry } from '@/contrib/registry'
import { createClientSessionState } from '@/lib/chat-runtime'
import {
  clearSessionDraft,
  freshDraftScope,
  onComposerDraftSyncRequest,
  stashSessionDraft,
  takeSessionDraft
} from '@/store/composer'
import { $queuedPromptsBySession } from '@/store/composer-queue'
import { $activeConnectionId } from '@/store/connections'
import { $defaultProfileRoute } from '@/store/default-profile'
import { requestGatewayForAgent } from '@/store/gateway'
import {
  $activeGatewayProfile,
  $newChatConnectionId,
  $newChatKeepGateway,
  $newChatProfile,
  $newChatRoute,
  $showAllProfiles,
  ensureGatewayAgent,
  ensureGatewayProfile
} from '@/store/profile'
import { $projectScope, ALL_PROJECTS } from '@/store/project-scope'
import * as session from '@/store/session'
import * as states from '@/store/session-states'
import type { SessionInfo } from '@/types/hermes'

vi.mock('@/store/profile', async original => ({
  ...(await original<Record<string, unknown>>()),
  ensureGatewayAgent: vi.fn(async () => undefined),
  ensureGatewayProfile: vi.fn(async () => undefined)
}))

vi.mock('@/store/gateway', async original => ({
  ...(await original<Record<string, unknown>>()),
  activeGatewayConnectionId: () => $activeConnectionId.get(),
  requestGatewayForAgent: vi.fn(),
  requestGatewayForProfile: vi.fn(),
  retainGatewayForAgent: vi.fn(async () => () => undefined)
}))

vi.mock('@/store/notifications', () => ({
  clearNotifications: vi.fn(),
  dismissNotification: vi.fn(),
  notify: vi.fn(),
  notifyError: vi.fn()
}))

beforeAll(() => {
  const disposeWorkspace = registry.register({
    area: 'panes',
    data: { placement: 'main', uncloseable: true },
    id: 'workspace',
    render: () => null,
    title: 'Chat'
  })

  tree.watchContributedPanes()
  paneMirror({
    source: states.$sessionTiles,
    key: tile => tile.storedSessionId,
    prefix: 'session-tile',
    dir: tile => tile.dir,
    anchor: tile => tile.anchor,
    before: tile => tile.before,
    minWidth: '20rem',
    title: id => id,
    render: () => null,
    close: states.closeSessionTile
  })()

  return disposeWorkspace
})

function mountHarness(activeMain: { runtimeId: null | string; storedId: null | string }) {
  const activeSessionIdRef = { current: activeMain.runtimeId }
  const selectedStoredSessionIdRef = { current: activeMain.storedId }
  const requestGateway = vi.fn(async () => ({}) as never)

  const updateSessionState = (id: string, updater: (state: ClientSessionState) => ClientSessionState) => {
    const next = updater(states.$sessionStates.get()[id] ?? createClientSessionState())
    states.$sessionStates.set({ ...states.$sessionStates.get(), [id]: next })

    return next
  }

  const { result } = renderHook(() =>
    useSessionActions({
      activeSessionId: activeMain.runtimeId,
      activeSessionIdRef,
      busyRef: { current: false },
      creatingSessionRef: { current: false },
      ensureSessionState: () => createClientSessionState(),
      getRouteToken: () => 'route',
      getRoutedStoredSessionId: () => activeMain.storedId,
      navigate: vi.fn(),
      requestGateway,
      resetViewSync: vi.fn(),
      routedSessionId: activeMain.storedId,
      runtimeIdByStoredSessionIdRef: { current: new Map() },
      selectedStoredSessionId: activeMain.storedId,
      selectedStoredSessionIdRef,
      sessionStateByRuntimeIdRef: { current: new Map() },
      syncSessionStateToView: vi.fn(),
      updateSessionState
    })
  )

  return {
    actions: result.current,
    openInProfile: createOpenNewSessionInProfileAction({
      activeSessionIdRef,
      openNewSessionTile: result.current.openNewSessionTile,
      startFreshSessionDraft: result.current.startFreshSessionDraft
    }),
    requestGateway,
    retargetTile: createRetargetTileDraftProfileAction({
      openNewSessionTile: result.current.openNewSessionTile,
      requestGateway
    })
  }
}

function openSeedTile(storedId: string, runtimeId: string, profile: string, messages = 0, before?: null | string) {
  const route = { connectionId: 'local', profile }
  states.openSessionTile(storedId, 'center', 'workspace', before, {
    ownerRoute: route,
    workspaceMode: 'sessions'
  })
  states.patchSessionTile(storedId, { runtimeId })
  session.setSessionOwnerHint(storedId, route)
  states.$sessionStates.set({
    ...states.$sessionStates.get(),
    [runtimeId]: {
      ...createClientSessionState(),
      messages: Array.from({ length: messages }, (_, index) => ({
        id: `m-${index}`,
        parts: [{ text: 'hi', type: 'text' }],
        role: 'user'
      }))
    }
  })
}

const mainPanes = () => model.findGroupOfPane(tree.$layoutTree.get()!, 'workspace')?.panes ?? []

function resetAll() {
  states.$sessionTiles.get().forEach(tile => states.discardSessionTile(tile.storedSessionId))
  states.$sessionStates.set({})
  tree.$layoutTree.set(null)
  tree.$activeTreeGroup.set(null)
  session._resetSessionOwnerHintsForTests()
  session.setActiveSessionId(null)
  session.setSelectedStoredSessionId(null)
  session.setSessions([])
  session.setUnlistedSessionOwnerRows([])
  session.clearComposerSelectionOwner()
  session.setCurrentModelSource('')
  session.setConnection({ connectionId: 'local' } as never)
  $activeGatewayProfile.set('default')
  $showAllProfiles.set(false)
  $defaultProfileRoute.set(null)
  $newChatProfile.set(null)
  $newChatRoute.set(null)
  $newChatConnectionId.set(null)
  $newChatKeepGateway.set(false)
  $draftModelOverride.set(null)
  $queuedPromptsBySession.set({})
  $workspaceIsPage.set(false)
  $projectScope.set(ALL_PROJECTS)
  clearSessionDraft(freshDraftScope())
  clearSessionDraft('draft-old')
  clearSessionDraft('draft-new')
  window.localStorage.clear()
}

beforeEach(() => {
  resetAll()
  window.document.documentElement.dataset.hermesDesktopHost = 'browser'
  tree.declareDefaultTree(model.group(['workspace'], { active: 'workspace', id: 'main' }))
  session.setConnection({
    baseUrl: 'http://localhost:9119',
    connectionId: 'local',
    isFullscreen: false,
    logs: [],
    mode: 'remote',
    nativeOverlayWidth: 0,
    token: 'tok',
    windowButtonPosition: null,
    wsUrl: 'ws://localhost:9119/api/ws'
  })
  // Seed a sticky manual model on `default` that must NEVER leak into `work`.
  session.setComposerSelectionOwner('local', 'default')
  session.setCurrentModel('default-only-model')
  session.setCurrentProvider('default-only-provider')
  session.markComposerSelectionManual()
  vi.mocked(requestGatewayForAgent).mockReset()
  vi.mocked(ensureGatewayAgent).mockClear()
  vi.mocked(ensureGatewayProfile).mockClear()
})

afterEach(() => {
  cleanup()
  resetAll()
  delete window.document.documentElement.dataset.hermesDesktopHost
  vi.clearAllMocks()
})

describe('cross-profile primary blank draft send', () => {
  it('creates on target profile without activating gateway, wiping open tabs, or leaking default sticky model', async () => {
    openSeedTile('tab-default', 'rt-default', 'default', 2)
    $showAllProfiles.set(true)

    vi.mocked(requestGatewayForAgent).mockResolvedValueOnce({
      info: { model: 'work-default', provider: 'openai' },
      session_id: 'rt-work-primary',
      stored_session_id: 'stored-work-primary'
    })

    const { actions } = mountHarness({ runtimeId: null, storedId: null })
    retargetPrimaryDraftProfile('work', { connectionId: 'local', profile: 'work' })

    const runtimeId = await act(() => actions.createBackendSessionForSend('hello work'))

    expect(runtimeId).toBe('rt-work-primary')
    expect(ensureGatewayAgent).not.toHaveBeenCalled()
    expect(ensureGatewayProfile).not.toHaveBeenCalled()
    expect($activeGatewayProfile.get()).toBe('default')
    expect($showAllProfiles.get()).toBe(true)
    expect(states.$sessionTiles.get().map(tile => tile.storedSessionId)).toEqual(['tab-default'])

    const createCall = vi.mocked(requestGatewayForAgent).mock.calls.find(call => call[2] === 'session.create')
    expect(createCall?.[0]).toBe('local')
    expect(createCall?.[1]).toBe('work')
    expect(createCall?.[3]).toMatchObject({ profile: 'work' })
    expect(createCall?.[3]).not.toHaveProperty('model')
    expect(createCall?.[3]).not.toHaveProperty('provider')
    expect(createCall?.[3]).not.toHaveProperty('fast')
    expect(session.getSessionOwnerHint('stored-work-primary')).toEqual({ connectionId: 'local', profile: 'work' })
    expect($draftModelOverride.get()).toBeNull()
  })

  it('ships an explicit cross-profile draft model override without touching default sticky selection', async () => {
    vi.mocked(requestGatewayForAgent).mockResolvedValueOnce({
      info: { model: 'work-chosen-model', provider: 'openai' },
      session_id: 'rt-work-2',
      stored_session_id: 'stored-work-2'
    })

    const { actions } = mountHarness({ runtimeId: null, storedId: null })
    retargetPrimaryDraftProfile('work', { connectionId: 'local', profile: 'work' })
    $draftModelOverride.set({
      model: 'work-chosen-model',
      ownerKey: draftOwnerKey('work', 'local'),
      provider: 'openai'
    })

    await act(() => actions.createBackendSessionForSend('hello'))

    const createCall = vi.mocked(requestGatewayForAgent).mock.calls.find(call => call[2] === 'session.create')
    expect(createCall?.[3]).toMatchObject({
      model: 'work-chosen-model',
      profile: 'work',
      provider: 'openai'
    })
    // Default profile's own sticky pick remains intact.
    expect(session.getComposerModelSelection()).toMatchObject({
      model: 'default-only-model',
      provider: 'default-only-provider',
      source: 'manual'
    })
  })
})

describe('tile blank draft profile retargeting', () => {
  it('preserves typed text, tab order, sibling default tabs, closes old runtime, leaves no reopen ghost, and sets ownerRoute', async () => {
    session.setActiveSessionId('main-rt')
    session.setSelectedStoredSessionId('main-stored')
    openSeedTile('tab-default-1', 'rt-d1', 'default', 2)
    openSeedTile('draft-old', 'rt-old', 'default', 0)
    openSeedTile('tab-default-2', 'rt-d2', 'default', 2)
    $showAllProfiles.set(true)

    expect(mainPanes()).toEqual([
      'workspace',
      'session-tile:tab-default-1',
      'session-tile:draft-old',
      'session-tile:tab-default-2'
    ])

    // Simulate live editor text flushed on requestComposerDraftSync.
    const stopFlush = onComposerDraftSyncRequest(({ mode, target }) => {
      if (mode === 'flush' && target === 'tile:draft-old') {
        stashSessionDraft('draft-old', 'draft question for work', [])
      }
    })

    vi.mocked(requestGatewayForAgent).mockImplementation(async (_conn, _profile, method) => {
      if (method === 'session.create') {
        return {
          info: { model: 'work-model', provider: 'openai' },
          session_id: 'rt-new',
          stored_session_id: 'draft-new'
        }
      }

      return {}
    })

    const { retargetTile } = mountHarness({ runtimeId: 'main-rt', storedId: 'main-stored' })

    try {
      const switched = await act(() =>
        retargetTile({
          runtimeId: 'rt-old',
          storedSessionId: 'draft-old',
          targetProfile: 'work',
          targetRoute: { connectionId: 'local', profile: 'work' }
        })
      )

      expect(switched).toBe(true)
    } finally {
      stopFlush()
    }

    // Gateway never swapped; sibling default tabs and $showAllProfiles survived.
    expect(ensureGatewayAgent).not.toHaveBeenCalled()
    expect(ensureGatewayProfile).not.toHaveBeenCalled()
    expect($activeGatewayProfile.get()).toBe('default')
    expect($showAllProfiles.get()).toBe(true)

    // Exact tab strip position preserved.
    expect(mainPanes()).toEqual([
      'workspace',
      'session-tile:tab-default-1',
      'session-tile:draft-new',
      'session-tile:tab-default-2'
    ])

    // Replacement tile has persisted ownerRoute on work and no leaked default model.
    const replacementTile = states.$sessionTiles.get().find(tile => tile.storedSessionId === 'draft-new')
    expect(replacementTile?.ownerRoute).toEqual({ connectionId: 'local', profile: 'work' })
    expect(replacementTile?.runtimeId).toBe('rt-new')

    const createCall = vi.mocked(requestGatewayForAgent).mock.calls.find(call => call[2] === 'session.create')
    expect(createCall?.[0]).toBe('local')
    expect(createCall?.[1]).toBe('work')
    expect(createCall?.[3]).toMatchObject({ profile: 'work' })
    expect(createCall?.[3]).not.toHaveProperty('model')
    expect(createCall?.[3]).not.toHaveProperty('provider')

    // Draft text migrated onto replacement tile; old key cleared.
    expect(takeSessionDraft('draft-new').text).toBe('draft question for work')
    expect(takeSessionDraft('draft-old').text).toBe('')

    // Old runtime closed via old profile's route.
    expect(requestGatewayForAgent).toHaveBeenCalledWith('local', 'default', 'session.close', {
      session_id: 'rt-old'
    })

    // Discarded cleanly: ⌘⇧T reopen must NOT resurrect draft-old.
    states.reopenLastClosedTile()
    expect(states.$sessionTiles.get().some(t => t.storedSessionId === 'draft-old')).toBe(false)

    // Cross-profile blank draft is not hijacked by generic tab-strip "+" on default.
    clearSessionDraft('draft-new')
    expect(frontUntouchedDraftTab()).toBe(false)
  })

  it('guards against concurrent double-click and aborts cleanly if a send starts mid-switch', async () => {
    session.setActiveSessionId('main-rt')
    session.setSelectedStoredSessionId('main-stored')
    openSeedTile('draft-old', 'rt-old', 'default', 0)

    let resolveCreate!: (value: unknown) => void
    vi.mocked(requestGatewayForAgent).mockImplementation((_conn, _profile, method) => {
      if (method === 'session.create') {
        return new Promise(resolve => {
          resolveCreate = resolve
        })
      }

      return Promise.resolve({})
    })

    const { retargetTile } = mountHarness({ runtimeId: 'main-rt', storedId: 'main-stored' })

    const first = retargetTile({
      runtimeId: 'rt-old',
      storedSessionId: 'draft-old',
      targetProfile: 'work',
      targetRoute: { connectionId: 'local', profile: 'work' }
    })

    const second = retargetTile({
      runtimeId: 'rt-old',
      storedSessionId: 'draft-old',
      targetProfile: 'work',
      targetRoute: { connectionId: 'local', profile: 'work' }
    })

    await expect(second).resolves.toBe(false)

    // User hits Send on draft-old before session.create finishes.
    act(() => {
      session.setSessions([{ id: 'draft-old', profile: 'default' } as SessionInfo])
    })

    await act(async () => {
      resolveCreate({
        info: {},
        session_id: 'rt-orphan',
        stored_session_id: 'draft-orphan'
      })
      await expect(first).resolves.toBe(false)
    })

    // Replacement session was closed and draft-old stayed untouched.
    expect(requestGatewayForAgent).toHaveBeenCalledWith('local', 'work', 'session.close', {
      session_id: 'rt-orphan'
    })
    expect(states.$sessionTiles.get().map(tile => tile.storedSessionId)).toEqual(['draft-old'])
  })

  it('keeps the original tile and text intact if replacement session.create fails', async () => {
    session.setActiveSessionId('main-rt')
    session.setSelectedStoredSessionId('main-stored')
    openSeedTile('draft-old', 'rt-old', 'default', 0)
    stashSessionDraft('draft-old', 'preserve on failure', [])
    vi.mocked(requestGatewayForAgent).mockRejectedValueOnce(new Error('backend busy'))

    const { retargetTile } = mountHarness({ runtimeId: 'main-rt', storedId: 'main-stored' })

    const ok = await act(() =>
      retargetTile({
        runtimeId: 'rt-old',
        storedSessionId: 'draft-old',
        targetProfile: 'work',
        targetRoute: { connectionId: 'local', profile: 'work' }
      })
    )

    expect(ok).toBe(false)
    expect(states.$sessionTiles.get().map(tile => tile.storedSessionId)).toEqual(['draft-old'])
    expect(takeSessionDraft('draft-old').text).toBe('preserve on failure')
  })
})

describe('openNewSessionInProfile action', () => {
  it('opens an unlisted cross-profile tile when main chat is occupied without wiping default tabs or $showAllProfiles', async () => {
    session.setActiveSessionId('main-rt')
    session.setSelectedStoredSessionId('main-stored')
    openSeedTile('tab-default', 'rt-default', 'default', 1)
    $showAllProfiles.set(true)

    vi.mocked(requestGatewayForAgent).mockResolvedValueOnce({
      info: { model: 'work-model', provider: 'openai' },
      session_id: 'rt-work-tab',
      stored_session_id: 'work-tab'
    })

    const { openInProfile } = mountHarness({ runtimeId: 'main-rt', storedId: 'main-stored' })

    await act(async () => {
      await openInProfile('work', { connectionId: 'local', profile: 'work' })
    })

    expect(ensureGatewayAgent).not.toHaveBeenCalled()
    expect(ensureGatewayProfile).not.toHaveBeenCalled()
    expect($activeGatewayProfile.get()).toBe('default')
    expect($showAllProfiles.get()).toBe(true)
    expect(states.$sessionTiles.get().map(tile => tile.storedSessionId)).toEqual(['tab-default', 'work-tab'])
    expect(states.$sessionTiles.get().find(tile => tile.storedSessionId === 'work-tab')?.ownerRoute).toEqual({
      connectionId: 'local',
      profile: 'work'
    })
    const createCall = vi.mocked(requestGatewayForAgent).mock.calls.find(call => call[2] === 'session.create')
    expect(createCall?.[3]).not.toHaveProperty('model')
    expect(createCall?.[3]).not.toHaveProperty('provider')
  })

  it('pins the primary blank draft when main chat is unoccupied without clearing $showAllProfiles', () => {
    $showAllProfiles.set(true)
    stashSessionDraft(freshDraftScope(), 'existing draft', [])

    const { openInProfile } = mountHarness({ runtimeId: null, storedId: null })
    act(() => {
      void openInProfile('work', { connectionId: 'local', profile: 'work' })
    })

    expect($newChatProfile.get()).toBe('work')
    expect($newChatRoute.get()).toEqual({ connectionId: 'local', profile: 'work' })
    expect($newChatKeepGateway.get()).toBe(true)
    expect($showAllProfiles.get()).toBe(true)
    expect($activeGatewayProfile.get()).toBe('default')
    expect(takeSessionDraft(freshDraftScope()).text).toBe('existing draft')
  })
})
