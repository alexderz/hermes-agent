import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { MemoryRouter } from 'react-router'
import { afterEach, describe, expect, it } from 'vitest'

import { $widthClass } from '@/app/redesign/breakpoints'
import { SIDEBAR_NAV_AREA } from '@/app/routes'
import { closeOpenSheet } from '@/app/shell/shell-sheet'
import { RootTooltipProvider } from '@/components/ui/tooltip'
import { registry } from '@/contrib/registry'
import { en } from '@/i18n/en'
import { $touchPointer } from '@/lib/touch-interaction'
import { stubMenuDomApis } from '@/test/jsdom'

import { PortalSidebarHead, usePortalSidebarSearch } from './portal-sidebar-head'

stubMenuDomApis()

function SearchHost({ width = 'compact' as 'compact' | 'medium' | 'wide', touch = false }) {
  const search = usePortalSidebarSearch(() => undefined)

  $widthClass.set(width)
  $touchPointer.set(touch)

  return (
    <MemoryRouter>
      <RootTooltipProvider>
        <PortalSidebarHead search={search} />
      </RootTooltipProvider>
    </MemoryRouter>
  )
}

afterEach(() => {
  cleanup()
  $widthClass.set('wide')
  $touchPointer.set(false)
  closeOpenSheet()
})

describe('compact phone Chats nav strip', () => {
  it('replaces the wordmark with Chats and a more menu, and keeps Questions off until it is registered', () => {
    const view = render(<SearchHost />)

    expect(screen.getByRole('button', { name: en.simplifiedAgents.chats }).getAttribute('aria-current')).toBe('page')
    expect(screen.getByRole('button', { name: 'More navigation' })).toBeTruthy()
    expect(screen.queryByRole('button', { name: 'Questions' })).toBeNull()
    expect(view.container.querySelector('.portal-sidebar-wordmark')).toBeNull()
  })

  it('shows Questions when that plugin page is registered and keeps other pages in the more menu', () => {
    const dispose = registry.registerMany([
      {
        area: SIDEBAR_NAV_AREA,
        data: { codicon: 'comment', label: 'Questions', path: '/questions' },
        id: 'session-questions:nav'
      },
      {
        area: SIDEBAR_NAV_AREA,
        data: { codicon: 'project', label: 'Board', path: '/board' },
        id: 'board:nav'
      }
    ])

    try {
      render(<SearchHost />)
      expect(screen.getByRole('button', { name: 'Questions' })).toBeTruthy()
      const more = screen.getByRole('button', { name: 'More navigation' })

      fireEvent.pointerDown(more, { button: 0, ctrlKey: false, pointerType: 'mouse' })
      fireEvent.click(more)
      expect(screen.getByRole('menuitem', { name: en.profiles.title })).toBeTruthy()
      expect(screen.getByRole('menuitem', { name: 'Hermes Market' })).toBeTruthy()
      expect(screen.getByRole('menuitem', { name: en.simplifiedAgents.library })).toBeTruthy()
      expect(screen.getByRole('menuitem', { name: en.cron.title })).toBeTruthy()
      expect(screen.getByRole('menuitem', { name: 'Board' })).toBeTruthy()
      expect(screen.getByRole('menuitem', { name: 'Notifications' })).toBeTruthy()
      expect(screen.getByRole('menuitem', { name: en.commandCenter.settings })).toBeTruthy()
      expect(screen.queryByRole('menuitem', { name: 'Questions' })).toBeNull()
    } finally {
      dispose()
    }
  })

  it('keeps the desktop wordmark and does not mount the phone strip', () => {
    const view = render(<SearchHost width="wide" />)

    expect(view.container.querySelector('.portal-sidebar-wordmark')?.textContent).toBe(en.simplifiedAgents.chats)
    expect(screen.queryByRole('button', { name: 'More navigation' })).toBeNull()
  })

  it('uses the phone strip on an unfolded coarse pointer and the wordmark on a fine-pointer tablet', () => {
    const unfolded = render(<SearchHost touch width="medium" />)

    expect(screen.getByRole('button', { name: en.simplifiedAgents.chats })).toBeTruthy()
    expect(screen.getByRole('button', { name: 'More navigation' })).toBeTruthy()
    expect(unfolded.container.querySelector('.portal-sidebar-wordmark')).toBeNull()

    cleanup()
    const tablet = render(<SearchHost width="medium" />)

    expect(tablet.container.querySelector('.portal-sidebar-wordmark')?.textContent).toBe(en.simplifiedAgents.chats)
    expect(screen.queryByRole('button', { name: 'More navigation' })).toBeNull()
  })
})
