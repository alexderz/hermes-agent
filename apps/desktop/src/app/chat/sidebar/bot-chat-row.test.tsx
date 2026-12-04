import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { atom } from 'nanostores'
import { afterEach, describe, expect, it, vi } from 'vitest'

import type * as HermesModule from '@/hermes'
import type { SessionInfo } from '@/hermes'
import { isBotChatSession, isBotChatTitle } from '@/lib/bot-chat'
import { $sidebarRowMeta } from '@/store/layout'
import { $profileColors } from '@/store/profile'
import type * as SessionStore from '@/store/session'
import type * as SessionStatesStore from '@/store/session-states'

import { SidebarSessionRow } from './session-row'

// Exercises the REAL SidebarSessionRow, REAL ProfileTag/ProfileGlyph, and REAL
// SessionActionsMenu/SessionContextMenu so Bot Chat badges, profile chips, and
// rename protection are verified end-to-end without component stubs.

vi.mock('@/i18n', () => ({
  useI18n: () => ({
    t: {
      assistant: {
        thread: {
          today: (time: string) => `Today at ${time}`,
          yesterday: (time: string) => `Yesterday at ${time}`
        }
      },
      common: { cancel: 'Cancel', close: 'Close', delete: 'Delete', save: 'Save' },
      sidebar: {
        messageCount: (count: number) => `${count} messages`,
        projects: {
          home: 'Home',
          menuAppearance: 'Appearance',
          moveFailed: 'Could not move session',
          moveNoProjects: 'No other projects',
          movedTo: (name: string) => `Moved to ${name}`,
          moveToProject: 'Move to project',
          noColor: 'No color'
        },
        row: {
          ageDay: 'd',
          ageHour: 'h',
          ageMin: 'm',
          ageNow: 'now',
          archive: 'Archive',
          backgroundRunning: 'Running in background',
          branchFrom: 'Branch from here',
          copyId: 'Copy ID',
          copyIdFailed: 'Failed to copy ID',
          deleteDesc: (title: string) => `Delete ${title}?`,
          deleteTitle: 'Delete session?',
          deleted: 'Session deleted',
          deleting: 'Deleting…',
          export: 'Export',
          finishedUnread: 'Finished',
          handoffOrigin: (platform: string) => `Started on ${platform}`,
          hideTabBar: 'Hide tab bar',
          markRead: 'Mark as read',
          markUnread: 'Mark as unread',
          messageCount: (count: number) => `${count} messages`,
          needsInput: 'Needs input',
          ownedByProfile: (name: string) => `Profile: ${name}`,
          pin: 'Pin',
          rename: 'Rename',
          renameDesc: 'Leave empty to clear.',
          renameFailed: 'Rename failed',
          renameTitle: 'Rename session',
          renamed: 'Renamed',
          sessionActions: 'Session actions',
          sessionRunning: 'Running',
          todoProgress: 'Tasks completed',
          unarchive: 'Unarchive',
          unpin: 'Unpin',
          untitledPlaceholder: 'Untitled',
          waitingForAnswer: 'Waiting for answer'
        },
        toolCallCount: (count: number) => `${count} tool calls`
      },
      zones: { closeAll: 'Close all', closeOthers: 'Close others', closeToRight: 'Close to the right' }
    }
  })
}))
vi.mock('@/app/chat/session-drag', () => ({ startSessionDrag: vi.fn() }))
vi.mock('@/hermes', async importOriginal => ({
  ...(await importOriginal<typeof HermesModule>()),
  renameSession: vi.fn(),
  setSessionUnreadRemote: vi.fn(() => Promise.resolve({ ok: true }))
}))
vi.mock('@/lib/haptics', () => ({ triggerHaptic: vi.fn() }))
vi.mock('@/lib/session-export', () => ({ exportSession: vi.fn() }))
vi.mock('@/lib/session-source', () => ({
  handoffOriginSource: () => null,
  sessionSourceLabel: () => ''
}))
vi.mock('@/lib/time', async importOriginal => ({
  ...(await importOriginal<Record<string, unknown>>()),
  coarseElapsed: () => ({ unit: 'minute' as const, value: 5 })
}))
vi.mock('@/store/gateway', async importOriginal => ({
  ...(await importOriginal<Record<string, unknown>>()),
  activeGateway: vi.fn(() => null)
}))
vi.mock('@/store/notifications', () => ({ notify: vi.fn(), notifyError: vi.fn() }))
vi.mock('@/store/projects', async importOriginal => ({
  ...(await importOriginal<Record<string, unknown>>()),
  moveSessionToProject: vi.fn(),
  projectIdForCwd: vi.fn(() => null),
  projectRootCwd: vi.fn(() => ''),
  refreshProjectTree: vi.fn(() => Promise.resolve())
}))
vi.mock('@/store/session', async importOriginal => {
  const actual = await importOriginal<typeof SessionStore>()

  return { ...actual, $unreadFinishedSessionIds: atom<string[]>([]) }
})
vi.mock('@/store/session-states', async importOriginal => {
  const actual = await importOriginal<typeof SessionStatesStore>()

  return { ...actual, openSessionTile: vi.fn() }
})
vi.mock('@/store/windows', async importOriginal => ({
  ...(await importOriginal<Record<string, unknown>>()),
  canOpenSessionInTerminal: () => false,
  canOpenSessionWindow: () => false,
  openSessionInNewWindow: vi.fn()
}))
vi.mock('./use-profile-prewarm', () => ({
  useProfilePrewarm: () => ({ cancelPrewarm: vi.fn(), notePointerMove: vi.fn(), startPrewarm: vi.fn() })
}))

const initialRowMeta = $sidebarRowMeta.get()
const initialProfileColors = $profileColors.get()

afterEach(() => {
  cleanup()
  $sidebarRowMeta.set(initialRowMeta)
  $profileColors.set(initialProfileColors)
})

function makeSession(overrides: Partial<SessionInfo>): SessionInfo {
  return {
    cwd: null,
    ended_at: null,
    handoff_platform: null,
    handoff_state: null,
    hidden: false,
    id: 's1',
    input_tokens: 0,
    is_active: false,
    last_active: 100,
    message_count: 2,
    model: null,
    output_tokens: 0,
    parent_session_id: null,
    preview: null,
    profile: 'default',
    source: 'desktop',
    started_at: 100,
    title: 'Regular chat',
    tool_call_count: 0,
    ...overrides
  }
}

function renderRow(session: SessionInfo, options: { card?: boolean; showProfile?: boolean } = {}) {
  return render(
    <SidebarSessionRow
      card={options.card}
      isPinned={false}
      isSelected={false}
      onArchive={vi.fn()}
      onDelete={vi.fn()}
      onPin={vi.fn()}
      onResume={vi.fn()}
      onToggleUnread={vi.fn()}
      session={session}
      showProfile={options.showProfile}
      unread={false}
    />
  )
}

function openKebabMenu() {
  const trigger = screen.getByRole('button', { name: 'Session actions' })
  fireEvent.pointerDown(trigger, { button: 0, pointerType: 'mouse' })
  fireEvent.pointerUp(trigger, { button: 0, pointerType: 'mouse' })
  fireEvent.click(trigger)
}

describe('canonical Bot Chat predicate', () => {
  it('matches only exact trimmed canonical Bot Chat titles', () => {
    expect(isBotChatTitle('Bot Chat')).toBe(true)
    expect(isBotChatTitle('  Bot Chat  ')).toBe(true)
    expect(isBotChatTitle('bot chat')).toBe(false)
    expect(isBotChatTitle('Bot Chat 2')).toBe(false)
    expect(isBotChatTitle(null)).toBe(false)
    expect(isBotChatTitle(undefined)).toBe(false)

    expect(isBotChatSession({ title: 'Bot Chat' })).toBe(true)
    expect(isBotChatSession({ title: null })).toBe(false)
    expect(isBotChatSession(null)).toBe(false)
  })
})

describe('SidebarSessionRow Bot Chat badges and rename protection', () => {
  it.each([false, true])(
    'renders both Bot badge and ProfileTag on default and named-profile Bot Chat rows even with profile meta off (card=%s)',
    card => {
      $sidebarRowMeta.set([])
      $profileColors.set({ scout: '#1f8a65' })

      const defaultView = renderRow(makeSession({ id: 'bot-default', profile: 'default', title: 'Bot Chat' }), {
        card,
        showProfile: false
      })

      const defaultBadge = defaultView.container.querySelector('[data-slot="bot-chat-badge"]')

      expect(defaultBadge).toBeTruthy()
      expect(defaultBadge?.getAttribute('aria-label')).toBe('Bot Chat')
      expect(defaultBadge?.querySelector('.codicon-agent')).toBeTruthy()
      const defaultProfile = screen.getByRole('img', { name: 'Profile: default' })

      expect(defaultProfile.querySelector('.codicon-home')).toBeTruthy()
      expect(screen.getByText('Bot Chat')).toBeTruthy()
      defaultView.unmount()

      const namedView = renderRow(makeSession({ id: 'bot-scout', profile: 'scout', title: 'Bot Chat' }), {
        card,
        showProfile: false
      })

      const namedBadge = namedView.container.querySelector('[data-slot="bot-chat-badge"]')

      expect(namedBadge).toBeTruthy()
      expect(namedBadge?.getAttribute('aria-label')).toBe('Bot Chat')
      const namedProfile = screen.getByRole('img', { name: 'Profile: scout' })

      expect(namedProfile.textContent).toBe('s')
      expect(namedProfile.className).toContain('uppercase')
      expect(screen.getByText('Bot Chat')).toBeTruthy()
    }
  )

  it.each([false, true])('keeps ordinary default rows free of Bot badge and default ProfileTag (card=%s)', card => {
    $sidebarRowMeta.set(['profile'])

    const { container } = renderRow(makeSession({ id: 'normal-default', profile: 'default', title: 'Ordinary chat' }), {
      card,
      showProfile: true
    })

    expect(container.querySelector('[data-slot="bot-chat-badge"]')).toBeNull()
    expect(screen.queryByRole('img', { name: 'Profile: default' })).toBeNull()
  })

  it('does not misclassify an untitled session whose preview text happens to be Bot Chat', async () => {
    $sidebarRowMeta.set([])

    const { container } = renderRow(
      makeSession({ id: 'preview-only', preview: 'Bot Chat', profile: 'default', title: null }),
      { showProfile: false }
    )

    expect(container.querySelector('[data-slot="bot-chat-badge"]')).toBeNull()
    expect(screen.queryByRole('img', { name: 'Profile: default' })).toBeNull()

    openKebabMenu()
    expect(await screen.findByRole('menuitem', { name: 'Rename' })).toBeTruthy()
  })

  it.each([
    { card: false, hidden: false },
    { card: false, hidden: true },
    { card: true, hidden: false },
    { card: true, hidden: true }
  ])(
    'omits Rename in both actions and context menus on Bot Chat rows (hidden=$hidden, card=$card)',
    async ({ card, hidden }) => {
      renderRow(makeSession({ hidden, id: `bot-${String(hidden)}`, profile: 'scout', title: 'Bot Chat' }), { card })

      openKebabMenu()
      await screen.findByRole('menu')
      expect(screen.queryByRole('menuitem', { name: /rename/i })).toBeNull()
      expect(screen.getByRole('menuitem', { name: 'Pin' })).toBeTruthy()
      expect(screen.getByRole('menuitem', { name: 'Archive' })).toBeTruthy()

      fireEvent.keyDown(screen.getByRole('menu'), { key: 'Escape' })

      fireEvent.contextMenu(screen.getByRole('button', { name: 'Bot Chat' }))
      await screen.findByRole('menu')
      expect(screen.queryByRole('menuitem', { name: /rename/i })).toBeNull()
      expect(screen.getByRole('menuitem', { name: 'Pin' })).toBeTruthy()
    }
  )

  it('keeps Rename available for ordinary rows', async () => {
    renderRow(makeSession({ id: 'regular-1', profile: 'default', title: 'Regular chat' }))

    openKebabMenu()
    expect(await screen.findByRole('menuitem', { name: 'Rename' })).toBeTruthy()
  })
})
