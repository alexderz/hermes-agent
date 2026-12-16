// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import type { ComponentProps, ReactNode } from 'react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import {
  $portalPinnedSectionHeight,
  $portalPinnedSectionOpen,
  $portalPinnedShowDetails
} from '@/store/agent-sidebar-preferences'

import { SimplifiedPinnedSessions } from './simplified-pinned-sessions'

vi.mock('@/components/ui/tooltip', () => ({
  Tip: ({ children, disabled }: { children: ReactNode; disabled?: boolean }) => (
    <div data-disabled={disabled ? 'true' : 'false'}>{children}</div>
  )
}))

vi.mock('./simplified-session-list', () => ({
  FOCUSED_ELSEWHERE: '\u0000focused-elsewhere',
  SimplifiedSessionList: () => (
    <ul data-testid="pinned-rows">
      <li className="portal-session-row">Chat</li>
    </ul>
  )
}))

type Props = ComponentProps<typeof SimplifiedPinnedSessions>

const dummyProps = {
  activeSessionId: null,
  onSelect: vi.fn(),
  sessions: [{ id: 's1', title: 'Chat' }]
} as unknown as Props

describe('SimplifiedPinnedSessions unified scroll contract', () => {
  beforeEach(() => {
    $portalPinnedSectionOpen.set(true)
    $portalPinnedSectionHeight.set(null)
    $portalPinnedShowDetails.set(true)
  })

  afterEach(() => {
    cleanup()
    $portalPinnedSectionOpen.set(true)
    $portalPinnedSectionHeight.set(null)
    $portalPinnedShowDetails.set(true)
  })

  it('omits any resize sash and ignores stale saved pinned height so rows flow in the unified scrollport', () => {
    $portalPinnedSectionHeight.set(240)
    render(<SimplifiedPinnedSessions {...dummyProps} />)

    const region = screen.getByRole('region', { name: 'Pinned' })

    expect(screen.queryByTestId('portal-pinned-resize')).toBeNull()
    expect(region.hasAttribute('data-resized')).toBe(false)
    expect(region.style.maxHeight).toBe('')
  })

  it('keeps the pinned details eye toggle interactive when expanded', () => {
    render(<SimplifiedPinnedSessions {...dummyProps} />)

    const toggle = screen.getByTestId('portal-pinned-details-toggle')

    expect(screen.getByRole('region', { name: 'Pinned' }).hasAttribute('data-details-hidden')).toBe(false)
    fireEvent.click(toggle)
    expect($portalPinnedShowDetails.get()).toBe(false)
    expect(screen.getByRole('region', { name: 'Pinned' }).hasAttribute('data-details-hidden')).toBe(true)
  })
})
