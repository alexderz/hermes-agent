// @vitest-environment jsdom
import { act, cleanup, render } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import type * as ChatAgentTab from '@/components/chat-agent-tab'
import { registry } from '@/contrib/registry'
import { createClientSessionState } from '@/lib/chat-runtime'
import { resolveChatVisualIdentity } from '@/lib/chat-visual-identity'
import { SESSION_ROW_AREAS, type SessionRowLeadProps } from '@/lib/session-row-slots'
import { $chatVisualIdentity, setChatVisualIdentityStrength } from '@/store/chat-visual-identity'
import { $sessions, $unreadFinishedSessionIds } from '@/store/session'
import { $sessionColorOverrides, setSessionColorOverride } from '@/store/session-color'
import { clearAllSessionStates, publishSessionState } from '@/store/session-states'
import { setPortalPreferred } from '@/store/shell-variant'
import { makeCwdSession } from '@/test/session-info'
import type { SessionInfo } from '@/types/hermes'

import { SessionTileTabLead } from './session-tile'

const botChat = vi.hoisted(() => ({ canonical: false }))

vi.mock('@/components/chat-agent-tab', async importOriginal => {
  const actual = await importOriginal<typeof ChatAgentTab>()

  return {
    ...actual,
    BotChatTabLead: () => <span data-testid="bot-chat-tab-lead" />,
    useCanonicalBotChatSession: () => botChat.canonical
  }
})

const row = (id: string): SessionInfo =>
  makeCwdSession('/repo', { connection_id: 'studio', id, profile: 'default', title: id })

function renderLead(storedSessionId: string) {
  return render(<SessionTileTabLead storedSessionId={storedSessionId} />)
}

function renderInTab(storedSessionId: string, active = false) {
  return render(
    <div data-active={active} data-tree-tab={`session-tile:${storedSessionId}`} role="tab">
      <SessionTileTabLead storedSessionId={storedSessionId} />
    </div>
  )
}

const initialStrength = $chatVisualIdentity.get()

beforeEach(() => {
  clearAllSessionStates()
  botChat.canonical = false
  setPortalPreferred(true)
  setChatVisualIdentityStrength('bold')
  $sessions.set([])
  $sessionColorOverrides.set({})
  $unreadFinishedSessionIds.set([])
})

afterEach(() => {
  cleanup()
  clearAllSessionStates()
  setPortalPreferred(false)
  setChatVisualIdentityStrength(initialStrength)
  $sessions.set([])
  $sessionColorOverrides.set({})
  $unreadFinishedSessionIds.set([])
})

describe('the session tile tab lead', () => {
  it('keeps its live dot centered and decorative (the tab announces the state)', () => {
    $sessions.set([row('stored-working')])
    publishSessionState('runtime-working', { ...createClientSessionState('stored-working'), busy: true })

    const { container } = renderLead('stored-working')
    const mark = container.querySelector<HTMLElement>('.portal-row-mark')

    expect(mark?.dataset.state).toBe('working')
    expect(mark?.querySelector('[data-glyph="spinner"]')).not.toBeNull()
    // The glyph is decorative; `PortalChatTabStatus` speaks, via the tab.
    expect(mark?.getAttribute('aria-hidden')).toBe('true')
  })

  it('keeps a canonical Bot Chat’s own lead instead of a live mark or motif icon', () => {
    botChat.canonical = true

    const { container, getByTestId } = renderInTab('stored-bot')
    const tab = container.querySelector<HTMLElement>('[role="tab"]')!

    expect(getByTestId('bot-chat-tab-lead')).not.toBeNull()
    expect(container.querySelector('.portal-row-mark')).toBeNull()
    expect(container.querySelector('.chat-tab-motif-icon')).toBeNull()
    expect(tab.getAttribute('data-tab-identity')).toBe('bold')
    expect(tab.style.getPropertyValue('--cvi-tab-hex')).not.toBe('')
  })

  it('keeps Classic’s status dot beside the tab icon', () => {
    setPortalPreferred(false)
    $sessions.set([row('stored-classic')])
    publishSessionState('runtime-classic', { ...createClientSessionState('stored-classic'), busy: true })

    const { container } = renderLead('stored-classic')

    expect(container.querySelector('[role="status"]')).not.toBeNull()
    expect(container.querySelector('.portal-row-mark')).toBeNull()
  })

  it('shows the chat background motif icon and resolved chat color when no session role is assigned', () => {
    const session = row('stored-motif')
    $sessions.set([session])
    setSessionColorOverride('stored-motif', '#3b82f6')

    // Default `useTheme()` outside a ThemeProvider renders in light mode.
    const expected = resolveChatVisualIdentity({
      isCanonicalProjectSession: true,
      mode: 'light',
      projectColor: '#3b82f6',
      session,
      sessionId: 'stored-motif',
      strength: 'bold'
    })!

    const { container } = renderInTab('stored-motif')
    const tab = container.querySelector<HTMLElement>('[role="tab"]')!
    const motifIcon = container.querySelector<HTMLElement>('.chat-tab-motif-icon')!

    expect(tab.getAttribute('data-tab-identity')).toBe('bold')
    expect(tab.style.getPropertyValue('--cvi-tab-hex')).toBe(expected.hex)
    expect(tab.style.getPropertyValue('--cvi-tab-fill-pct')).not.toBe('')
    expect(tab.style.getPropertyValue('--cvi-tab-active-fill-pct')).not.toBe('')
    expect(motifIcon).not.toBeNull()
    expect(motifIcon.getAttribute('aria-hidden')).toBe('true')
    expect(motifIcon.dataset.motif).toBe(expected.motif.id)
    expect(container.querySelector('[data-testid="role-icon"]')).toBeNull()
  })

  it('shows the session role icon instead of the motif icon when a role is assigned (mutually exclusive)', () => {
    let dispose: (() => void) | undefined
    act(() => {
      dispose = registry.register({
        area: SESSION_ROW_AREAS.lead,
        data: {
          render: ({ fallback, projectColor, sessionId }: SessionRowLeadProps) =>
            sessionId === 'stored-owner' ? (
              <span aria-hidden="true" data-color={projectColor ?? ''} data-testid="role-icon" />
            ) : (
              fallback
            )
        },
        id: 'test-session-roles-badge'
      })
    })

    try {
      const ownerSession = row('stored-owner')
      const plainSession = row('stored-plain')
      $sessions.set([ownerSession, plainSession])

      const ownerView = renderInTab('stored-owner', true)
      const ownerRole = ownerView.container.querySelector<HTMLElement>('[data-testid="role-icon"]')!

      expect(ownerRole).not.toBeNull()
      expect(ownerRole.dataset.color).not.toBe('')
      expect(ownerView.container.querySelector('.chat-tab-motif-icon')).toBeNull()
      ownerView.unmount()

      const plainView = renderInTab('stored-plain', false)
      expect(plainView.container.querySelector('[data-testid="role-icon"]')).toBeNull()
      expect(plainView.container.querySelector('.chat-tab-motif-icon')).not.toBeNull()
    } finally {
      act(() => dispose?.())
    }
  })

  it('does not duplicate the role icon in Classic when a session is working', () => {
    setPortalPreferred(false)
    let dispose: (() => void) | undefined
    act(() => {
      dispose = registry.register({
        area: SESSION_ROW_AREAS.lead,
        data: {
          render: ({ sessionId }: SessionRowLeadProps) =>
            sessionId === 'stored-classic-role' ? <span data-testid="role-icon" /> : null
        },
        id: 'test-classic-role-badge'
      })
    })

    try {
      $sessions.set([row('stored-classic-role')])
      publishSessionState('runtime-classic-role', {
        ...createClientSessionState('stored-classic-role'),
        busy: true
      })

      const { container } = renderInTab('stored-classic-role')

      expect(container.querySelectorAll('[data-testid="role-icon"]')).toHaveLength(1)
      expect(container.querySelector('.chat-tab-motif-icon')).toBeNull()
      expect(container.querySelector('[role="status"]')).not.toBeNull()
    } finally {
      act(() => dispose?.())
    }
  })

  it('keeps Classic canonical Bot Chat on its status dot instead of mounting Portal BotChatTabLead', () => {
    setPortalPreferred(false)
    botChat.canonical = true
    $sessions.set([row('stored-classic-bot')])
    publishSessionState('runtime-classic-bot', {
      ...createClientSessionState('stored-classic-bot'),
      busy: true
    })

    const { container, queryByTestId } = renderInTab('stored-classic-bot')
    const tab = container.querySelector<HTMLElement>('[role="tab"]')!

    expect(queryByTestId('bot-chat-tab-lead')).toBeNull()
    expect(container.querySelector('.chat-tab-motif-icon')).not.toBeNull()
    expect(container.querySelector('[role="status"]')).not.toBeNull()
    expect(tab.getAttribute('data-tab-identity')).toBe('bold')
    expect(tab.style.getPropertyValue('--cvi-tab-hex')).not.toBe('')
  })

  it('updates tab identity when switching sessions and clears it when returning to a blank draft', () => {
    const first = row('stored-first')
    const second = row('stored-second')
    $sessions.set([first, second])
    setSessionColorOverride('stored-first', '#3b82f6')
    setSessionColorOverride('stored-second', '#f59e0b')

    const { container, rerender } = render(
      <div data-active="true" data-tree-tab="workspace" role="tab">
        <SessionTileTabLead storedSessionId="stored-first" />
      </div>
    )
    const tab = container.querySelector<HTMLElement>('[role="tab"]')!
    const firstHex = tab.style.getPropertyValue('--cvi-tab-hex')

    expect(tab.getAttribute('data-tab-identity')).toBe('bold')
    expect(firstHex).not.toBe('')

    rerender(
      <div data-active="true" data-tree-tab="workspace" role="tab">
        <SessionTileTabLead storedSessionId="stored-second" />
      </div>
    )
    const secondHex = tab.style.getPropertyValue('--cvi-tab-hex')

    expect(secondHex).not.toBe('')
    expect(secondHex).not.toBe(firstHex)

    // Clearing the tab lead to a blank draft removes all identity attributes and custom properties.
    rerender(<div data-active="true" data-tree-tab="workspace" role="tab" />)

    expect(tab.hasAttribute('data-tab-identity')).toBe(false)
    expect(tab.style.getPropertyValue('--cvi-tab-hex')).toBe('')
    expect(tab.style.getPropertyValue('--cvi-tab-fill-pct')).toBe('')
  })

  it('clears all tab identity attributes, custom properties, and motif icon when CVI is off', () => {
    $sessions.set([row('stored-toggle')])

    const { container } = renderInTab('stored-toggle')
    const tab = container.querySelector<HTMLElement>('[role="tab"]')!

    expect(tab.getAttribute('data-tab-identity')).toBe('bold')
    expect(tab.style.getPropertyValue('--cvi-tab-hex')).not.toBe('')
    expect(container.querySelector('.chat-tab-motif-icon')).not.toBeNull()

    act(() => setChatVisualIdentityStrength('off'))

    expect(tab.hasAttribute('data-tab-identity')).toBe(false)
    expect(tab.style.getPropertyValue('--cvi-tab-hex')).toBe('')
    expect(tab.style.getPropertyValue('--cvi-tab-fill-pct')).toBe('')
    expect(container.querySelector('.chat-tab-motif-icon')).toBeNull()
    expect(container.querySelector('.portal-row-mark')).toBeNull()

    act(() => setChatVisualIdentityStrength('vivid'))

    expect(tab.getAttribute('data-tab-identity')).toBe('vivid')
    expect(tab.style.getPropertyValue('--cvi-tab-hex')).not.toBe('')
    expect(container.querySelector('.chat-tab-motif-icon')).not.toBeNull()
  })
})
