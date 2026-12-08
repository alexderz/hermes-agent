// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react'
import { atom } from 'nanostores'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { setOpenNewSessionInProfileHandler } from '@/app/chat/draft-profile-state'
import type { DesktopAgentRoster } from '@/global'

import { ProfileSwitcher } from './profile-dropdown-switcher'
import { ProfileRail } from './profile-switcher'

vi.hoisted(() => {
  window.document.documentElement.dataset.hermesDesktopHost = 'browser'
})

const selectProfile = vi.fn()
const setShowAllProfiles = vi.fn()

vi.mock('react-router', () => ({ useNavigate: () => vi.fn() }))

vi.mock('@/i18n', () => ({
  useI18n: () => ({
    locale: 'en',
    t: {
      common: { cancel: 'Cancel', delete: 'Delete' },
      profiles: {
        actions: 'Actions',
        allProfiles: 'All profiles',
        color: 'Color…',
        colorFor: 'Color',
        connectGateway: 'Manage gateways…',
        editSoul: 'Edit SOUL.md…',
        exportMenu: 'Export profile…',
        fleet: { onGateway: (name: string, gateway: string) => `${name} · ${gateway}` },
        importProfile: 'Import profile…',
        manageProfiles: 'Manage profiles…',
        newProfile: 'New profile',
        newSessionIn: (name: string) => `New session in ${name}`,
        notServedHere: 'Not served here',
        openInNewWindow: 'Open in new window',
        remoteOverride: { badge: (host: string) => `Runs on ${host}`, menuItem: 'Connect to a remote host…' },
        renameMenu: 'Rename…',
        setAsDefault: 'Set as default',
        showAllProfiles: 'Show all profiles',
        status: {
          needsInput: (count: number) => `${count} needs input`,
          unread: (count: number) => `${count} unread`,
          working: (count: number) => `${count} working`
        },
        switchConnectionFailed: (name: string) => `Could not connect to ${name}`,
        switchToProfile: (name: string) => `Switch to ${name}`,
        title: 'Profiles'
      }
    }
  })
}))

vi.mock('@/store/profile', () => ({
  $activeGatewayProfile: atom('default'),
  $profileColors: atom({}),
  $profileCreateRequest: atom(0),
  $profileOrder: atom([]),
  $profiles: atom([
    { is_default: true, name: 'default' },
    { is_default: false, name: 'work' },
    { is_default: false, name: 'unserved-bot' }
  ]),
  $profileScope: atom('default'),
  $showAllProfiles: atom(true),
  ALL_PROFILES: '__all__',
  normalizeProfileKey: (name: string) => name,
  prewarmProfilePick: vi.fn(),
  profileLabel: (profile: { name: string }) => profile.name,
  refreshActiveProfile: vi.fn().mockResolvedValue(undefined),
  selectProfile: (name: string) => selectProfile(name),
  setProfileColor: vi.fn(),
  setProfileOrder: vi.fn(),
  setShowAllProfiles: (value: boolean) => setShowAllProfiles(value),
  sortByProfileOrder: (profiles: unknown[]) => profiles
}))

vi.mock('@/store/connections', () => ({
  $activeConnectionId: atom<null | string>('local'),
  $connectionsRegistry: atom(null),
  $hasMultipleConnections: atom(false),
  selectConnection: vi.fn()
}))

vi.mock('@/store/profile-share', () => ({ runExportProfileFlow: vi.fn(), runImportProfileFlow: vi.fn() }))
vi.mock('./use-profile-prewarm', () => ({
  useProfilePrewarm: () => ({ cancelPrewarm: vi.fn(), notePointerMove: vi.fn(), startPrewarm: vi.fn() })
}))
vi.mock('@/hermes', () => ({ getProfileSoul: vi.fn().mockResolvedValue({ content: '' }), updateProfileSoul: vi.fn() }))
vi.mock('@/components/chat/code-editor', () => ({ CodeEditor: () => null }))
vi.mock('../../profiles/create-profile-dialog', () => ({ CreateProfileDialog: () => null }))
vi.mock('../../profiles/delete-profile-dialog', () => ({ DeleteProfileDialog: () => null }))
vi.mock('../../profiles/rename-profile-dialog', () => ({ RenameProfileDialog: () => null }))

function rosterWithUnserved(): DesktopAgentRoster {
  const agent = (profile: string, served: boolean) => ({
    connectionId: 'local',
    connectionKind: 'local' as const,
    connectionLabel: 'localhost:9119',
    handle: profile === 'default' ? 'hermes' : profile,
    profile,
    targetProfile: profile,
    ...(served ? {} : { reachable: false })
  })

  return {
    agents: [agent('default', true), agent('work', true), agent('unserved-bot', false)],
    primaryConnectionId: 'local',
    sources: [{ connectionId: 'local', kind: 'local', label: 'localhost:9119', reachable: true }]
  }
}

async function openMenu(trigger: HTMLElement) {
  await act(async () => {
    fireEvent.pointerDown(trigger, { button: 0, ctrlKey: false, pointerType: 'mouse' })
    await Promise.resolve()
  })
}

const openNewSessionSpy = vi.fn()

beforeEach(() => {
  window.document.documentElement.dataset.hermesDesktopHost = 'browser'
  openNewSessionSpy.mockReset()
  setOpenNewSessionInProfileHandler(openNewSessionSpy)
  Object.assign(window, {
    hermesDesktop: {
      getAgentRoster: vi.fn(async () => rosterWithUnserved())
    }
  })
})

afterEach(() => {
  cleanup()
  setOpenNewSessionInProfileHandler(null)
  vi.clearAllMocks()
  Reflect.deleteProperty(window, 'hermesDesktop')
  window.document.documentElement.dataset.hermesDesktopHost = 'browser'
})

describe('per-profile "+" button in Profiles dropdowns', () => {
  it('renders "+" only on served rows in statusbar ProfileSwitcher, never nested inside menuitemradio, and opens a session without switching profile', async () => {
    render(<ProfileSwitcher compact />)
    await openMenu(screen.getByRole('button', { name: 'Profiles: All profiles' }))

    const defaultPlus = await screen.findByRole('button', { name: 'New session in default' })
    const workPlus = await screen.findByRole('button', { name: 'New session in work' })
    expect(screen.queryByRole('button', { name: 'New session in unserved-bot' })).toBeNull()

    // No nested button inside Radix menuitemradio.
    expect(defaultPlus.closest('[role="menuitemradio"]')).toBeNull()
    expect(workPlus.closest('[role="menuitemradio"]')).toBeNull()

    await act(async () => {
      fireEvent.click(workPlus)
      await Promise.resolve()
    })

    expect(openNewSessionSpy).toHaveBeenCalledWith('work', { connectionId: 'local', profile: 'work' })
    expect(selectProfile).not.toHaveBeenCalled()
    expect(setShowAllProfiles).not.toHaveBeenCalled()
    // Menu closes immediately after clicking "+".
    expect(screen.queryByRole('menuitemradio', { name: 'work' })).toBeNull()

    // Reopen and click the profile label itself -> keeps existing selectProfile behavior.
    await openMenu(screen.getByRole('button', { name: 'Profiles: All profiles' }))
    const workItem = await screen.findByRole('menuitemradio', { name: 'work' })
    await act(async () => {
      fireEvent.click(workItem)
      await Promise.resolve()
    })
    expect(selectProfile).toHaveBeenCalledWith('work')
  })

  it('renders "+" only on served rows in sidebar ProfileDropdown, closes menu, and starts a session without switching profile', async () => {
    render(<ProfileRail />)
    await openMenu(screen.getByRole('button', { name: 'Profiles' }))

    const workPlus = await screen.findByRole('button', { name: 'New session in work' })
    expect(screen.queryByRole('button', { name: 'New session in unserved-bot' })).toBeNull()
    expect(workPlus.closest('[role="menuitemradio"]')).toBeNull()

    await act(async () => {
      fireEvent.click(workPlus)
      await Promise.resolve()
    })

    expect(openNewSessionSpy).toHaveBeenCalledWith('work', { connectionId: 'local', profile: 'work' })
    expect(selectProfile).not.toHaveBeenCalled()
    expect(setShowAllProfiles).not.toHaveBeenCalled()
    expect(screen.queryByRole('menuitemradio', { name: 'work' })).toBeNull()

    // Clicking the profile label itself still calls selectProfile.
    await openMenu(screen.getByRole('button', { name: 'Profiles' }))
    const workItem = await screen.findByRole('menuitemradio', { name: 'work' })
    await act(async () => {
      fireEvent.click(workItem)
      await Promise.resolve()
    })
    expect(selectProfile).toHaveBeenCalledWith('work')
  })
})
