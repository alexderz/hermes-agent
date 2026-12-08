// @vitest-environment jsdom
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { act, cleanup, renderHook } from '@testing-library/react'
import type { ReactNode } from 'react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { $draftModelOverride, draftOwnerKey } from '@/app/chat/draft-profile-state'
import {
  applyPrimaryModelScopeToMenuProps,
  routeModelRequestForOwner,
  usePrimaryDraftModelScope
} from '@/app/chat/primary-draft-model-scope'
import { frontUntouchedDraftTab } from '@/app/chat/reuse-draft-tab'
import { listTileSessionRow } from '@/app/chat/session-tile-actions'
import { PRIMARY_SESSION_VIEW, SessionViewProvider } from '@/app/chat/session-view'
import {
  createOpenNewSessionInProfileAction,
  createRetargetTileDraftProfileAction,
  retargetPrimaryDraftProfile
} from '@/app/chat/tile-draft-retarget'
import { $workspaceIsPage } from '@/app/routes'
import { useModelControls } from '@/app/session/hooks/use-model-controls'
import {
  captureSubmissionDestination,
  destinationAfterCreate
} from '@/app/session/hooks/use-prompt-actions/submission-destination'
import { useSessionActions } from '@/app/session/hooks/use-session-actions'
import { useModelMenuController } from '@/app/shell/use-model-menu-controller'
import type { ClientSessionState } from '@/app/types'
import * as tree from '@/components/pane-shell/tree/store'
import { createClientSessionState } from '@/lib/chat-runtime'
import { modelOptionsQueryKey } from '@/lib/model-options'
import { $queuedPromptsBySession } from '@/store/composer-queue'
import { $activeConnectionId } from '@/store/connections'
import { $defaultProfileRoute } from '@/store/default-profile'
import { requestGatewayForAgent, requestGatewayForProfile } from '@/store/gateway'
import {
  $activeGatewayProfile,
  $newChatConnectionId,
  $newChatKeepGateway,
  $newChatProfile,
  $newChatRoute,
  $profiles,
  $showAllProfiles,
  ensureGatewayAgent,
  ensureGatewayProfile,
  resetNewChatTarget
} from '@/store/profile'
import { $projectScope, ALL_PROJECTS } from '@/store/project-scope'
import * as session from '@/store/session'
import * as states from '@/store/session-states'
import type { ProfileInfo, SessionInfo } from '@/types/hermes'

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
  retainGatewayForAgent: vi.fn(async () => () => undefined),
  retainGatewayForSessionTurn: vi.fn(async () => () => undefined)
}))

vi.mock('@/store/notifications', () => ({
  clearNotifications: vi.fn(),
  dismissNotification: vi.fn(),
  notify: vi.fn(),
  notifyError: vi.fn()
}))

vi.mock('@/store/session-sync', () => ({
  broadcastSessionsChanged: vi.fn()
}))

function createQueryWrapper(queryClient: QueryClient) {
  return function Wrapper({ children }: { children: ReactNode }) {
    return (
      <QueryClientProvider client={queryClient}>
        <SessionViewProvider value={PRIMARY_SESSION_VIEW}>{children}</SessionViewProvider>
      </QueryClientProvider>
    )
  }
}

function mountActions(opts?: { getRouteToken?: () => string; runtimeId?: null | string; storedId?: null | string }) {
  const activeSessionIdRef = { current: opts?.runtimeId ?? null }
  const selectedStoredSessionIdRef = { current: opts?.storedId ?? null }
  const busyRef = { current: false }
  const creatingSessionRef = { current: false }
  const runtimeIdByStoredSessionIdRef = { current: new Map<string, string>() }
  const sessionStateByRuntimeIdRef = { current: new Map<string, ClientSessionState>() }

  const ensureSessionState = (runtimeId: string, storedSessionId?: null | string) => {
    const existing = states.$sessionStates.get()[runtimeId]

    if (existing) {
      return existing
    }

    const next = { ...createClientSessionState(), storedSessionId: storedSessionId ?? null }
    states.publishSessionState(runtimeId, next)
    sessionStateByRuntimeIdRef.current.set(runtimeId, next)

    if (storedSessionId) {
      runtimeIdByStoredSessionIdRef.current.set(storedSessionId, runtimeId)
    }

    return next
  }

  const updateSessionState = (
    runtimeId: string,
    updater: (state: ClientSessionState) => ClientSessionState,
    storedSessionId?: null | string
  ) => {
    const base = ensureSessionState(runtimeId, storedSessionId)
    const next = updater(base)
    states.publishSessionState(runtimeId, next)
    sessionStateByRuntimeIdRef.current.set(runtimeId, next)

    if (storedSessionId) {
      runtimeIdByStoredSessionIdRef.current.set(storedSessionId, runtimeId)
    }

    return next
  }

  const requestGateway = vi.fn(async () => ({}) as never)
  const navigate = vi.fn()

  const { result } = renderHook(() =>
    useSessionActions({
      activeSessionId: opts?.runtimeId ?? null,
      activeSessionIdRef,
      busyRef,
      creatingSessionRef,
      ensureSessionState,
      getRoutedStoredSessionId: () => null,
      getRouteToken: opts?.getRouteToken ?? (() => 'route-1'),
      navigate,
      onFreshDraftRouteIntent: vi.fn(),
      requestGateway: requestGateway as never,
      resetViewSync: vi.fn(),
      routedSessionId: null,
      runtimeIdByStoredSessionIdRef,
      selectedStoredSessionId: opts?.storedId ?? null,
      selectedStoredSessionIdRef,
      sessionStateByRuntimeIdRef,
      syncSessionStateToView: vi.fn(),
      updateSessionState
    })
  )

  return {
    actions: result.current,
    activeSessionIdRef,
    openInProfile: createOpenNewSessionInProfileAction({
      activeSessionIdRef,
      openNewSessionTile: result.current.openNewSessionTile,
      startFreshSessionDraft: result.current.startFreshSessionDraft
    }),
    requestGateway,
    retargetTile: createRetargetTileDraftProfileAction({
      openNewSessionTile: result.current.openNewSessionTile,
      requestGateway: requestGateway as never
    }),
    selectedStoredSessionIdRef,
    updateSessionState
  }
}

beforeEach(() => {
  window.localStorage.clear()
  states.$sessionTiles.get().forEach(tile => states.discardSessionTile(tile.storedSessionId))
  states.$sessionStates.set({})
  states.setSessionTileDelegate(null as never)
  tree.$layoutTree.set(null)
  tree.$activeTreeGroup.set(null)
  session._resetSessionOwnerHintsForTests()
  session.setActiveSessionId(null)
  session.setSelectedStoredSessionId(null)
  session.setSessions([])
  session.setUnlistedSessionOwnerRows([])
  session.clearComposerSelectionOwner()
  session.setCurrentModelSource('')
  session.setCurrentModel('')
  session.setCurrentProvider('')
  session.setCurrentReasoningEffort('')
  session.setCurrentFastMode(false)
  session.setCurrentServiceTier('')
  session.setYoloActive(false)
  session.setConnection({ baseUrl: '', connectionId: 'local', mode: 'local' } as never)
  $activeGatewayProfile.set('default')
  $profiles.set([
    { is_default: true, name: 'default' } as ProfileInfo,
    { is_default: false, name: 'work' } as ProfileInfo
  ])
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
  vi.mocked(requestGatewayForAgent).mockReset()
  vi.mocked(requestGatewayForProfile).mockReset()
  vi.mocked(ensureGatewayAgent).mockClear()
  vi.mocked(ensureGatewayProfile).mockClear()
})

afterEach(() => {
  cleanup()
  states.setSessionTileDelegate(null as never)
})

describe('Blocking Finding 1: stale primary draft target lifecycle isolation', () => {
  it('clears all keep-gateway draft atoms on send commit without leaking default sticky globals', async () => {
    session.setComposerSelectionOwner('local', 'default')
    session.setCurrentModel('default-sticky')
    session.setCurrentProvider('default-provider')
    session.setCurrentReasoningEffort('high')
    session.setCurrentFastMode(true)
    session.setCurrentServiceTier('ultrafast')
    session.markComposerSelectionManual()

    vi.mocked(requestGatewayForAgent).mockResolvedValueOnce({
      info: { fast: false, model: 'work-default', provider: 'openai', reasoning_effort: 'low', service_tier: 'normal' },
      session_id: 'rt-work-1',
      stored_session_id: 'stored-work-1'
    })

    const { actions } = mountActions()
    retargetPrimaryDraftProfile('work', { connectionId: 'local', profile: 'work' })

    await act(async () => {
      await actions.createBackendSessionForSend('hello work')
    })

    expect($newChatKeepGateway.get()).toBe(false)
    expect($newChatProfile.get()).toBeNull()
    expect($newChatRoute.get()).toBeNull()
    expect($newChatConnectionId.get()).toBeNull()
    expect($draftModelOverride.get()).toBeNull()

    // Default profile's sticky composer globals were NOT clobbered by work's runtimeInfo.
    expect(session.getComposerModelSelection()).toMatchObject({
      model: 'default-sticky',
      provider: 'default-provider',
      source: 'manual'
    })
    expect(session.$currentReasoningEffort.get()).toBe('high')
    expect(session.$currentFastMode.get()).toBe(true)
    expect(session.$currentServiceTier.get()).toBe('ultrafast')
  })

  it('clears retargeted draft state on resetNewChatTarget (New session / ⌘N) and on selecting an existing session', () => {
    retargetPrimaryDraftProfile('work', { connectionId: 'local', profile: 'work' })
    $draftModelOverride.set({ model: 'work-m1', ownerKey: draftOwnerKey('work', 'local'), provider: 'openai' })

    resetNewChatTarget()
    expect($newChatKeepGateway.get()).toBe(false)
    expect($newChatProfile.get()).toBeNull()
    expect($newChatRoute.get()).toBeNull()
    expect($newChatConnectionId.get()).toBeNull()
    expect($draftModelOverride.get()).toBeNull()

    // Re-retarget and abandon by opening an existing stored session.
    retargetPrimaryDraftProfile('work', { connectionId: 'local', profile: 'work' })
    $draftModelOverride.set({ model: 'work-m2', ownerKey: draftOwnerKey('work', 'local'), provider: 'openai' })

    session.setSelectedStoredSessionId('existing-session')

    expect($newChatKeepGateway.get()).toBe(false)
    expect($newChatProfile.get()).toBeNull()
    expect($newChatRoute.get()).toBeNull()
    expect($newChatConnectionId.get()).toBeNull()
    expect($draftModelOverride.get()).toBeNull()
  })

  it('prevents generic "+" / ⌘T from hijacking a retargeted blank primary draft or swapping gateway to work', async () => {
    retargetPrimaryDraftProfile('work', { connectionId: 'local', profile: 'work' })

    // Generic "+" must not front the work primary draft as default's draft.
    expect(frontUntouchedDraftTab()).toBe(false)

    vi.mocked(requestGatewayForAgent).mockResolvedValueOnce({
      info: { model: 'default-model', provider: 'openai' },
      session_id: 'rt-default-tab',
      stored_session_id: 'stored-default-tab'
    })

    const { actions } = mountActions()

    await act(async () => {
      await actions.openNewSessionTile('center', { listed: false })
    })

    // Created on default (active gateway), never swapped to work.
    expect(ensureGatewayAgent).toHaveBeenCalledWith('local', 'default')
    expect(ensureGatewayAgent).not.toHaveBeenCalledWith('local', 'work')
    expect(requestGatewayForAgent).toHaveBeenCalledWith(
      'local',
      'default',
      'session.create',
      expect.objectContaining({ profile: 'default' }),
      undefined,
      undefined,
      { spawnPriority: 'foreground' }
    )
  })
})

describe('Blocking Finding 2 & Polish 1: live & draft cross-profile primary model/reasoning isolation', () => {
  it('isolates live cross-profile primary selectModel with truthy cacheOwnerConnectionId', async () => {
    session.setComposerSelectionOwner('local', 'default')
    session.setCurrentModel('default-sticky')
    session.setCurrentProvider('default-provider')
    session.markComposerSelectionManual()

    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    const defaultKey = modelOptionsQueryKey('default', 'rt-work-live', 'local')
    const workKey = modelOptionsQueryKey('work', 'rt-work-live', 'local')
    queryClient.setQueryData(defaultKey, { model: 'default-sticky', provider: 'default-provider', providers: [] })
    queryClient.setQueryData(workKey, { model: 'work-v1', provider: 'openai', providers: [] })

    session.setActiveSessionId('rt-work-live')
    session.setSelectedStoredSessionId('stored-work-live')
    session.setSessionOwnerHint('stored-work-live', { connectionId: 'local', profile: 'work' })
    states.publishSessionState('rt-work-live', {
      ...createClientSessionState(),
      model: 'work-v1',
      provider: 'openai',
      storedSessionId: 'stored-work-live'
    })

    const updateSpy = vi.fn((runtimeId: string, updater: (state: ClientSessionState) => ClientSessionState) => {
      const current = states.$sessionStates.get()[runtimeId] ?? createClientSessionState()
      const next = updater(current)
      states.publishSessionState(runtimeId, next)

      return next
    })

    states.setSessionTileDelegate({ updateSession: updateSpy } as never)

    const ambientRequest = vi.fn(async () => ({}))
    vi.mocked(requestGatewayForAgent).mockResolvedValueOnce({ model: 'work-v2', provider: 'openai' })

    const { result } = renderHook(
      () =>
        useModelControls({
          cacheOwnerConnectionId: 'local',
          cacheProfile: 'default',
          queryClient,
          requestGateway: ambientRequest as never
        }),
      { wrapper: createQueryWrapper(queryClient) }
    )

    await act(async () => {
      await expect(
        result.current.selectModel({ model: 'work-v2', provider: 'openai', sessionId: 'rt-work-live' })
      ).resolves.toBe(true)
    })

    // Routed to work with --session, NEVER ambient default.
    expect(ambientRequest).not.toHaveBeenCalled()
    expect(requestGatewayForAgent).toHaveBeenCalledWith('local', 'work', 'config.set', {
      key: 'model',
      session_id: 'rt-work-live',
      value: 'work-v2 --provider openai --session'
    })

    // Target session slice updated, default sticky globals completely untouched.
    expect(states.$sessionStates.get()['rt-work-live']).toMatchObject({ model: 'work-v2', provider: 'openai' })
    expect(session.getComposerModelSelection()).toMatchObject({
      model: 'default-sticky',
      provider: 'default-provider',
      source: 'manual'
    })

    // Default cache untouched; work cache updated.
    expect(queryClient.getQueryData(defaultKey)).toMatchObject({ model: 'default-sticky' })
    expect(queryClient.getQueryData(workKey)).toMatchObject({ model: 'work-v2', provider: 'openai' })
  })

  it('isolates reasoning/fast edits on both live cross-profile primary sessions and blank cross-profile drafts', async () => {
    session.setComposerSelectionOwner('local', 'default')
    session.setCurrentModel('default-sticky')
    session.setCurrentProvider('default-provider')
    session.setCurrentReasoningEffort('high')
    session.setCurrentFastMode(true)
    session.setCurrentServiceTier('ultrafast')

    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    const ambientRequest = vi.fn(async () => ({}))

    // Part A: isolated cross-profile blank draft hides default's fast/effort and ships its own draft overrides.
    retargetPrimaryDraftProfile('work', { connectionId: 'local', profile: 'work' })
    queryClient.setQueryData(modelOptionsQueryKey('work', null, 'local'), {
      model: 'work-default',
      provider: 'openai',
      providers: [{ models: ['work-default'], name: 'OpenAI', slug: 'openai' }]
    })

    const draftHook = renderHook(
      () => {
        const scope = usePrimaryDraftModelScope(PRIMARY_SESSION_VIEW)

        const routed = scope
          ? (routeModelRequestForOwner(scope.ownerScope, ambientRequest as never) ?? (ambientRequest as never))
          : (ambientRequest as never)

        const hostProps = applyPrimaryModelScopeToMenuProps(
          {
            onSelectModel: vi.fn(),
            ownerConnectionId: 'local',
            profile: 'default',
            requestGateway: ambientRequest as never
          },
          scope,
          routed
        )

        return useModelMenuController(hostProps)
      },
      { wrapper: createQueryWrapper(queryClient) }
    )

    expect(draftHook.result.current.controller.current.effort).toBe('')
    expect(draftHook.result.current.controller.current.fast).toBe(false)
    expect(draftHook.result.current.controller.current.serviceTier).toBe('')

    act(() => {
      draftHook.result.current.controller.setOptions(
        { effort: 'low', fast: false, serviceTier: 'normal' },
        { isActive: true, model: 'work-default', provider: 'openai' }
      )
    })

    // Default globals unchanged; draft override captures low/normal.
    expect(session.$currentReasoningEffort.get()).toBe('high')
    expect(session.$currentFastMode.get()).toBe(true)
    expect(session.$currentServiceTier.get()).toBe('ultrafast')
    expect($draftModelOverride.get()).toMatchObject({ effort: 'low', fast: false, serviceTier: 'normal' })

    // Sending ships the draft override on session.create.
    vi.mocked(requestGatewayForAgent).mockResolvedValueOnce({
      info: { model: 'work-default', provider: 'openai' },
      session_id: 'rt-work-from-draft',
      stored_session_id: 'stored-work-from-draft'
    })
    const { actions } = mountActions()

    await act(async () => {
      await actions.createBackendSessionForSend('send with draft effort')
    })

    const createCall = vi.mocked(requestGatewayForAgent).mock.calls.find(call => call[2] === 'session.create')
    expect(createCall?.[3]).toMatchObject({ fast: false, profile: 'work', reasoning_effort: 'low' })
    expect(createCall?.[3]).not.toHaveProperty('model')
    draftHook.unmount()

    // Part B: live cross-profile primary session edits effort without mutating default globals.
    states.setSessionTileDelegate({
      updateSession: (runtimeId: string, updater: (state: ClientSessionState) => ClientSessionState) => {
        const current = states.$sessionStates.get()[runtimeId] ?? createClientSessionState()
        const next = updater(current)
        states.publishSessionState(runtimeId, next)

        return next
      }
    } as never)
    vi.mocked(requestGatewayForAgent).mockResolvedValue({})

    const liveHook = renderHook(
      () => {
        const scope = usePrimaryDraftModelScope(PRIMARY_SESSION_VIEW)

        const routed = scope
          ? (routeModelRequestForOwner(scope.ownerScope, ambientRequest as never) ?? (ambientRequest as never))
          : (ambientRequest as never)

        const hostProps = applyPrimaryModelScopeToMenuProps(
          {
            onSelectModel: vi.fn(),
            ownerConnectionId: 'local',
            profile: 'default',
            requestGateway: ambientRequest as never
          },
          scope,
          routed
        )

        return useModelMenuController(hostProps)
      },
      { wrapper: createQueryWrapper(queryClient) }
    )

    await act(async () => {
      liveHook.result.current.controller.setOptions(
        { effort: 'medium' },
        { isActive: true, model: 'work-default', provider: 'openai' }
      )
      await Promise.resolve()
    })

    expect(states.$sessionStates.get()['rt-work-from-draft']?.reasoningEffort).toBe('medium')
    expect(session.$currentReasoningEffort.get()).toBe('high')
    expect(requestGatewayForAgent).toHaveBeenCalledWith('local', 'work', 'config.set', {
      key: 'reasoning',
      session_id: 'rt-work-from-draft',
      value: 'medium'
    })
  })
})

describe('Blocking Finding 3 & Polishes 2–3: legacy route === null (profileFallback) end-to-end', () => {
  it('supports profileFallback on primary create, foreground hold, prompt.submit routing, live model scope, and drift close', async () => {
    session.setConnection(null)
    vi.mocked(requestGatewayForProfile).mockResolvedValueOnce({
      info: { model: 'work-legacy-model', provider: 'openai' },
      session_id: 'rt-legacy-work',
      stored_session_id: 'stored-legacy-work'
    })

    const { actions } = mountActions()
    retargetPrimaryDraftProfile('work', null)

    const draftAmbient = vi.fn(async () => ({ status: 'started' }))
    const initialDest = captureSubmissionDestination(null, draftAmbient as never)

    await act(async () => {
      await actions.createBackendSessionForSend('hello legacy work')
    })

    expect(ensureGatewayAgent).not.toHaveBeenCalled()
    expect(ensureGatewayProfile).not.toHaveBeenCalled()
    expect(requestGatewayForProfile).toHaveBeenCalledWith(
      'work',
      'session.create',
      expect.objectContaining({ profile: 'work' }),
      undefined,
      undefined,
      { spawnPriority: 'foreground' }
    )

    // Optimistic row stamped with profile 'work' and socket held in foregroundSessionScopes().
    expect(session.$sessions.get().find(row => row.id === 'stored-legacy-work')?.profile).toBe('work')
    expect(states.foregroundSessionScopes().has('work')).toBe(true)

    // destinationAfterCreate routes prompt.submit through requestGatewayForProfile('work', ...).
    vi.mocked(requestGatewayForProfile).mockResolvedValueOnce({ status: 'started' })
    const afterCreateDest = destinationAfterCreate(initialDest, 'rt-legacy-work', draftAmbient as never)
    await afterCreateDest.requestGateway('prompt.submit', { session_id: 'rt-legacy-work', text: 'hello' })

    expect(draftAmbient).not.toHaveBeenCalled()
    expect(requestGatewayForProfile).toHaveBeenCalledWith(
      'work',
      'prompt.submit',
      { session_id: 'rt-legacy-work', text: 'hello' },
      undefined,
      undefined
    )

    // Live primary model scope recognizes bare-string cross-profile owner.
    const scopeHook = renderHook(() => usePrimaryDraftModelScope(PRIMARY_SESSION_VIEW))
    expect(scopeHook.result.current).toMatchObject({
      connectionId: undefined,
      kind: 'live',
      ownerScope: 'work',
      profile: 'work'
    })

    // Drift abort closes via profileFallback, not ambient.
    let routeToken = 'route-a'
    const driftHarness = mountActions({ getRouteToken: () => routeToken })
    act(() => {
      session.setActiveSessionId(null)
      session.setSelectedStoredSessionId(null)
      retargetPrimaryDraftProfile('work', null)
    })

    vi.mocked(requestGatewayForProfile).mockImplementation(async (_profile, method) => {
      if (method === 'session.create') {
        routeToken = '/sessions/other-session'
        driftHarness.selectedStoredSessionIdRef.current = 'other-session'

        return { info: {}, session_id: 'rt-drift-work', stored_session_id: 'stored-drift-work' }
      }

      return {}
    })

    await act(async () => {
      await expect(driftHarness.actions.createBackendSessionForSend('drift')).resolves.toBeNull()
    })

    expect(requestGatewayForProfile).toHaveBeenCalledWith('work', 'session.close', {
      session_id: 'rt-drift-work'
    })
  })

  it('supports profileFallback on tile creation, listing, retarget close (Polish 3), and aborted-retarget hint cleanup (Polish 2)', async () => {
    session.setConnection(null)
    session.setActiveSessionId('main-rt')
    session.setSelectedStoredSessionId('main-stored')

    vi.mocked(requestGatewayForProfile).mockResolvedValueOnce({
      info: { model: 'work-tile-model', provider: 'openai' },
      session_id: 'rt-tile-work',
      stored_session_id: 'stored-tile-work'
    })

    const { openInProfile, retargetTile } = mountActions({ runtimeId: 'main-rt', storedId: 'main-stored' })

    await act(async () => {
      await openInProfile('work', null)
    })

    const tile = states.$sessionTiles.get().find(candidate => candidate.storedSessionId === 'stored-tile-work')
    expect(tile?.ownerProfile).toBe('work')
    expect(tile?.ownerRoute).toBeUndefined()
    expect(session.$unlistedSessionOwnerRows.get().find(row => row.id === 'stored-tile-work')?.profile).toBe('work')
    expect(states.foregroundSessionScopes().has('work')).toBe(true)

    // Retargeting this legacy ownerProfile tile closes rt-tile-work on profileFallback 'work' (Polish 3).
    vi.mocked(requestGatewayForAgent).mockResolvedValueOnce({
      info: { model: 'default-model', provider: 'openai' },
      session_id: 'rt-tile-default',
      stored_session_id: 'stored-tile-default'
    })
    vi.mocked(requestGatewayForProfile).mockResolvedValueOnce({})

    await act(async () => {
      const switched = await retargetTile({
        runtimeId: 'rt-tile-work',
        storedSessionId: 'stored-tile-work',
        targetProfile: 'default',
        targetRoute: { connectionId: 'local', profile: 'default' }
      })

      expect(switched).toBe(true)
    })

    expect(requestGatewayForProfile).toHaveBeenCalledWith(
      'work',
      'session.close',
      { session_id: 'rt-tile-work' },
      undefined,
      undefined
    )

    // Listing a legacy ownerProfile tile stamps profile 'work' on its optimistic row.
    act(() => {
      states.openSessionTile('stored-list-work', 'center', undefined, undefined, {
        ownerProfile: 'work',
        workspaceMode: 'sessions'
      })
      listTileSessionRow({
        preview: 'first message on work',
        runtimeId: 'rt-list-work',
        sessions: [],
        storedSessionId: 'stored-list-work',
        workspaceMode: 'sessions'
      })
    })
    expect(session.$sessions.get().find(row => row.id === 'stored-list-work')?.profile).toBe('work')

    // Polish 2: aborted tile retarget cleans up session owner hint for the discarded replacement.
    let resolveCreate: ((value: unknown) => void) | undefined
    vi.mocked(requestGatewayForAgent).mockImplementation((_conn, _profile, method) => {
      if (method === 'session.create') {
        return new Promise(resolve => {
          resolveCreate = resolve
        })
      }

      return Promise.resolve({})
    })

    const abortPromise = retargetTile({
      runtimeId: 'rt-tile-default',
      storedSessionId: 'stored-tile-default',
      targetProfile: 'work',
      targetRoute: { connectionId: 'local', profile: 'work' }
    })

    await act(async () => {
      for (let i = 0; i < 5 && !resolveCreate; i += 1) {
        await Promise.resolve()
      }

      session.setSessions([{ id: 'stored-tile-default', profile: 'default' } as SessionInfo])
    })

    expect(resolveCreate).toBeTypeOf('function')

    await act(async () => {
      resolveCreate!({ info: {}, session_id: 'rt-aborted', stored_session_id: 'stored-aborted' })
      await expect(abortPromise).resolves.toBe(false)
    })

    expect(session.getSessionOwnerHint('stored-aborted')).toBeUndefined()
  })
})
