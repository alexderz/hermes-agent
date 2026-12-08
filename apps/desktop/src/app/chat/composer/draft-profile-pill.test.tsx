// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react'
import { atom } from 'nanostores'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { $draftModelOverride, setRetargetTileDraftProfileHandler } from '@/app/chat/draft-profile-state'
import { usePrimaryDraftModelScope } from '@/app/chat/primary-draft-model-scope'
import { type SessionView, SessionViewProvider } from '@/app/chat/session-view'
import type { DesktopAgentRoster } from '@/global'
import type { ChatMessage } from '@/lib/chat-messages'
import {
  $freshDraftKey,
  clearSessionDraft,
  freshDraftScope,
  stashSessionDraft,
  takeSessionDraft
} from '@/store/composer'
import { $queuedPromptsBySession } from '@/store/composer-queue'
import { $activeConnectionId } from '@/store/connections'
import {
  $activeGatewayProfile,
  $gatewaySwapTarget,
  $newChatConnectionId,
  $newChatKeepGateway,
  $newChatProfile,
  $newChatRoute,
  $profileColors,
  $profileOrder,
  $profiles,
  $showAllProfiles
} from '@/store/profile'
import { $profileSwitchPending } from '@/store/profile-switch-state'
import { setConnection, setSessions } from '@/store/session'
import { $sessionTiles } from '@/store/session-states'
import type { ProfileInfo, SessionInfo } from '@/types/hermes'

import { DraftProfilePill } from './draft-profile-pill'

const onboardingActive = vi.hoisted(() => ({ current: false }))

vi.mock('@/components/onboarding/first-run/assembly', () => ({
  useOnboardingChatActive: () => onboardingActive.current
}))

vi.mock('@/store/gateway', async original => ({
  ...(await original<Record<string, unknown>>()),
  activeGatewayConnectionId: () => $activeConnectionId.get()
}))

function createMockView(
  kind: 'primary' | 'tile',
  overrides?: {
    awaitingResponse?: boolean
    busy?: boolean
    messages?: ChatMessage[]
    runtimeId?: null | string
    storedId?: null | string
  }
) {
  const $messages = atom<ChatMessage[]>(overrides?.messages ?? [])
  const $messagesEmpty = atom($messages.get().length === 0)
  const $busy = atom(overrides?.busy ?? false)
  const $awaitingResponse = atom(overrides?.awaitingResponse ?? false)
  const $runtimeId = atom<null | string>(overrides?.runtimeId ?? null)
  const $storedId = atom<null | string>(overrides?.storedId ?? null)

  const view: SessionView = {
    $awaitingResponse,
    $busy,
    $cwd: atom(''),
    $fast: atom(false),
    $lastVisibleIsUser: atom(false),
    $messages,
    $messagesEmpty,
    $model: atom('default-model'),
    $provider: atom('default-provider'),
    $reasoningEffort: atom(''),
    $reasoningEffortPending: atom(false),
    $reasoningEffortWire: atom(''),
    $runtimeId,
    $serviceTier: atom(''),
    $storedId,
    $turnStartedAt: atom(null),
    kind
  }

  return {
    $awaitingResponse,
    $busy,
    $messages,
    $messagesEmpty,
    $runtimeId,
    $storedId,
    view
  }
}

const PROFILES: ProfileInfo[] = [
  { is_default: true, name: 'default' } as ProfileInfo,
  { is_default: false, name: 'work' } as ProfileInfo,
  { is_default: false, name: 'research' } as ProfileInfo
]

function makeRoster(servedNames: readonly string[]): DesktopAgentRoster {
  const served = new Set(servedNames)

  return {
    agents: PROFILES.map(profile => ({
      connectionId: 'local',
      connectionKind: 'local' as const,
      connectionLabel: 'localhost',
      handle: profile.name === 'default' ? 'hermes' : profile.name,
      profile: profile.name,
      targetProfile: profile.name,
      ...(served.has(profile.name) ? {} : { reachable: false })
    })),
    primaryConnectionId: 'local',
    sources: [{ connectionId: 'local', kind: 'local', label: 'localhost', reachable: true }]
  }
}

async function openMenu(trigger: HTMLElement) {
  await act(async () => {
    fireEvent.pointerDown(trigger, { button: 0, ctrlKey: false, pointerType: 'mouse' })
    await Promise.resolve()
  })
}

function ScopeProbe({ view }: { view: SessionView }) {
  const scope = usePrimaryDraftModelScope(view)

  return (
    <div data-testid="model-scope">
      {scope ? `${scope.kind}:${scope.profile}:${scope.connectionId ?? ''}` : 'ambient'}
    </div>
  )
}

beforeEach(() => {
  onboardingActive.current = false
  window.document.documentElement.dataset.hermesDesktopHost = 'browser'
  setConnection({ connectionId: 'local' } as never)
  $activeGatewayProfile.set('default')
  $showAllProfiles.set(false)
  $profiles.set(PROFILES)
  $profileOrder.set([])
  $profileColors.set({})
  $newChatProfile.set(null)
  $newChatRoute.set(null)
  $newChatConnectionId.set(null)
  $newChatKeepGateway.set(false)
  $draftModelOverride.set(null)
  $gatewaySwapTarget.set(null)
  $profileSwitchPending.set(null)
  $queuedPromptsBySession.set({})
  $sessionTiles.set([])
  setSessions([])
  clearSessionDraft(freshDraftScope())
  setRetargetTileDraftProfileHandler(null)
  Object.assign(window, {
    hermesDesktop: {
      getAgentRoster: vi.fn(async () => makeRoster(['default', 'work']))
    }
  })
})

afterEach(() => {
  cleanup()
  setRetargetTileDraftProfileHandler(null)
  Reflect.deleteProperty(window, 'hermesDesktop')
  delete window.document.documentElement.dataset.hermesDesktopHost
  vi.clearAllMocks()
})

describe('DraftProfilePill visibility and strict locking', () => {
  it('hides on single-profile setups and when only one profile is served', async () => {
    $profiles.set([PROFILES[0]])
    const primary = createMockView('primary')

    const { rerender } = render(
      <SessionViewProvider value={primary.view}>
        <DraftProfilePill />
      </SessionViewProvider>
    )

    expect(screen.queryByRole('button', { name: /Session profile/ })).toBeNull()

    Object.assign(window, {
      hermesDesktop: {
        getAgentRoster: vi.fn(async () => makeRoster(['default']))
      }
    })
    act(() => $profiles.set([...PROFILES]))
    rerender(
      <SessionViewProvider value={primary.view}>
        <DraftProfilePill />
      </SessionViewProvider>
    )

    await act(async () => {
      await Promise.resolve()
      await Promise.resolve()
    })

    expect(screen.queryByRole('button', { name: /Session profile/ })).toBeNull()
  })

  it('hides during onboarding and while SendTargetHint is active', async () => {
    const primary = createMockView('primary')
    onboardingActive.current = true

    const { rerender } = render(
      <SessionViewProvider value={primary.view}>
        <DraftProfilePill />
      </SessionViewProvider>
    )

    await act(async () => {
      await Promise.resolve()
    })

    expect(screen.queryByRole('button', { name: /Session profile/ })).toBeNull()

    onboardingActive.current = false
    rerender(
      <SessionViewProvider value={primary.view}>
        <DraftProfilePill />
      </SessionViewProvider>
    )
    expect(screen.getByRole('button', { name: 'Session profile: default' })).toBeTruthy()

    act(() => $gatewaySwapTarget.set('work'))
    expect(screen.queryByRole('button', { name: /Session profile/ })).toBeNull()
  })

  it('locks and hides immediately on primary draft once a message, busy, storedId, or queue appears', async () => {
    const primary = createMockView('primary')

    render(
      <SessionViewProvider value={primary.view}>
        <DraftProfilePill />
      </SessionViewProvider>
    )

    await act(async () => {
      await Promise.resolve()
    })

    expect(screen.getByRole('button', { name: 'Session profile: default' })).toBeTruthy()

    act(() => primary.$messagesEmpty.set(false))
    expect(screen.queryByRole('button', { name: /Session profile/ })).toBeNull()

    act(() => {
      primary.$messagesEmpty.set(true)
      primary.$busy.set(true)
    })
    expect(screen.queryByRole('button', { name: /Session profile/ })).toBeNull()

    act(() => {
      primary.$busy.set(false)
      primary.$awaitingResponse.set(true)
    })
    expect(screen.queryByRole('button', { name: /Session profile/ })).toBeNull()

    act(() => {
      primary.$awaitingResponse.set(false)
      primary.$storedId.set('stored-1')
    })
    expect(screen.queryByRole('button', { name: /Session profile/ })).toBeNull()

    act(() => {
      primary.$storedId.set(null)
      $queuedPromptsBySession.set({ [freshDraftScope()]: [{ id: 'q1', text: 'queued' } as never] })
    })
    expect(screen.queryByRole('button', { name: /Session profile/ })).toBeNull()
  })

  it('shows on untouched unlisted tile drafts and locks once listed, busy, messaged, queued, or bot-mode', async () => {
    $sessionTiles.set([
      {
        dir: 'center',
        ownerRoute: { connectionId: 'local', profile: 'default' },
        runtimeId: 'rt-tile',
        storedSessionId: 'tile-1',
        workspaceMode: 'sessions'
      }
    ])

    const tile = createMockView('tile', { runtimeId: 'rt-tile', storedId: 'tile-1' })

    render(
      <SessionViewProvider value={tile.view}>
        <DraftProfilePill />
      </SessionViewProvider>
    )

    await act(async () => {
      await Promise.resolve()
    })

    expect(screen.getByRole('button', { name: 'Session profile: default' })).toBeTruthy()

    // First send optimistically lists the tile in $sessions -> locks immediately.
    act(() => setSessions([{ id: 'tile-1', profile: 'default' } as SessionInfo]))
    expect(screen.queryByRole('button', { name: /Session profile/ })).toBeNull()

    // Restore unlisted, then test messages, busy, queue, and bot mode.
    act(() => {
      setSessions([])
      tile.$messagesEmpty.set(false)
    })
    expect(screen.queryByRole('button', { name: /Session profile/ })).toBeNull()

    act(() => {
      tile.$messagesEmpty.set(true)
      $queuedPromptsBySession.set({ 'tile-1': [{ id: 'q1', text: 'hello' } as never] })
    })
    expect(screen.queryByRole('button', { name: /Session profile/ })).toBeNull()

    act(() => {
      $queuedPromptsBySession.set({})
      $sessionTiles.set([
        {
          dir: 'center',
          ownerRoute: { connectionId: 'local', profile: 'default' },
          runtimeId: 'rt-tile',
          storedSessionId: 'tile-1',
          workspaceMode: 'bots'
        }
      ])
    })
    expect(screen.queryByRole('button', { name: /Session profile/ })).toBeNull()
  })
})

describe('DraftProfilePill switching', () => {
  it('switches a primary blank draft to another served profile while preserving typed text, $showAllProfiles, and model scope', async () => {
    $showAllProfiles.set(true)
    const initialDraftKey = $freshDraftKey.get()
    stashSessionDraft(freshDraftScope(), 'keep my typed prompt', [])
    const primary = createMockView('primary')

    render(
      <SessionViewProvider value={primary.view}>
        <DraftProfilePill />
        <ScopeProbe view={primary.view} />
      </SessionViewProvider>
    )

    await act(async () => {
      await Promise.resolve()
      await Promise.resolve()
    })

    expect(screen.getByTestId('model-scope').textContent).toBe('ambient')

    await openMenu(screen.getByRole('button', { name: 'Session profile: default' }))

    // Only served profiles appear (research is marked reachable: false in the roster).
    expect(screen.getByRole('menuitemradio', { name: 'default' })).toBeTruthy()
    expect(screen.getByRole('menuitemradio', { name: 'work' })).toBeTruthy()
    expect(screen.queryByRole('menuitemradio', { name: 'research' })).toBeNull()

    await act(async () => {
      fireEvent.click(screen.getByRole('menuitemradio', { name: 'work' }))
      await Promise.resolve()
    })

    expect($newChatProfile.get()).toBe('work')
    expect($newChatRoute.get()).toEqual({ connectionId: 'local', profile: 'work' })
    expect($newChatKeepGateway.get()).toBe(true)
    expect($activeGatewayProfile.get()).toBe('default')
    expect($showAllProfiles.get()).toBe(true)
    expect($freshDraftKey.get()).toBe(initialDraftKey)
    expect(takeSessionDraft(freshDraftScope()).text).toBe('keep my typed prompt')
    expect(screen.getByTestId('model-scope').textContent).toBe('draft:work:local')
    expect(screen.getByRole('button', { name: 'Session profile: work' })).toBeTruthy()
  })

  it('disables the trigger while retargeting a tile draft and recovers cleanly on failure', async () => {
    let resolveSwitch!: (ok: boolean) => void

    const retarget = vi.fn(
      () =>
        new Promise<boolean>(resolve => {
          resolveSwitch = resolve
        })
    )

    setRetargetTileDraftProfileHandler(retarget)

    $sessionTiles.set([
      {
        dir: 'center',
        ownerRoute: { connectionId: 'local', profile: 'default' },
        runtimeId: 'rt-tile',
        storedSessionId: 'tile-1',
        workspaceMode: 'sessions'
      }
    ])

    const tile = createMockView('tile', { runtimeId: 'rt-tile', storedId: 'tile-1' })

    render(
      <SessionViewProvider value={tile.view}>
        <DraftProfilePill />
      </SessionViewProvider>
    )

    await act(async () => {
      await Promise.resolve()
      await Promise.resolve()
    })

    const trigger = screen.getByRole('button', { name: 'Session profile: default' }) as HTMLButtonElement
    await openMenu(trigger)

    await act(async () => {
      fireEvent.click(screen.getByRole('menuitemradio', { name: 'work' }))
      await Promise.resolve()
    })

    expect(retarget).toHaveBeenCalledTimes(1)
    expect(retarget).toHaveBeenCalledWith({
      runtimeId: 'rt-tile',
      storedSessionId: 'tile-1',
      targetProfile: 'work',
      targetRoute: { connectionId: 'local', profile: 'work' }
    })
    expect(trigger.disabled).toBe(true)
    expect(trigger.getAttribute('aria-busy')).toBe('true')

    await act(async () => {
      resolveSwitch(false)
      await Promise.resolve()
    })

    expect(trigger.disabled).toBe(false)
    expect(trigger.getAttribute('aria-busy')).toBeNull()
  })
})
