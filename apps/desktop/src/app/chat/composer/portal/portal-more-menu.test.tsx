// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { useState } from 'react'
import { MemoryRouter } from 'react-router'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { $widthClass } from '@/app/redesign/breakpoints'
import { DropdownMenuItem } from '@/components/ui/dropdown-menu'
import { Switch } from '@/components/ui/switch'
import { en } from '@/i18n/en'
import { stubMenuDomApis } from '@/test/jsdom'

import type { ChatBarState } from '../types'

import { PortalMoreMenu } from './portal-more-menu'

const effortCopy = en.shell.modelOptions.effort
const moreOptions = en.composer.moreOptions

function modelState(over: Partial<ChatBarState['model']> = {}): ChatBarState['model'] {
  return {
    canSwitch: true,
    model: 'deepseek/deepseek-v4-flash',
    provider: 'openrouter',
    reasoningMenuContent: <DropdownMenuItem>High effort</DropdownMenuItem>,
    supportsReasoning: true,
    ...over
  }
}

function renderMenu(model: ChatBarState['model'] = modelState()) {
  return render(
    <MemoryRouter>
      <PortalMoreMenu autoSpeak={false} disabled={false} model={model} onToggleAutoSpeak={vi.fn()} />
    </MemoryRouter>
  )
}

function openMenu() {
  fireEvent.pointerDown(screen.getByRole('button', { name: moreOptions }), { button: 0, ctrlKey: false })
}

function effortRow() {
  return screen.getByRole('menuitem', { name: effortCopy })
}

function menuSlot(selector: string) {
  return screen.getAllByRole('menu')[0].ownerDocument.querySelector(selector)
}

beforeEach(() => {
  stubMenuDomApis()
  $widthClass.set('wide')
})

afterEach(() => {
  cleanup()
  $widthClass.set('wide')
})

describe('PortalMoreMenu effort submenu', () => {
  it('drills into Effort inside the same menu on a compact phone', () => {
    $widthClass.set('compact')
    renderMenu()
    openMenu()

    expect(menuSlot('[data-slot="dropdown-menu-sub-trigger"]')).toBeNull()
    expect(menuSlot('[data-slot="dropdown-menu-sub-content"]')).toBeNull()

    fireEvent.click(effortRow())

    const panel = menuSlot('[data-slot="dropdown-menu-content"]')
    const effortItem = screen.getByRole('menuitem', { name: 'High effort' })

    expect(menuSlot('[data-slot="dropdown-menu-sub-content"]')).toBeNull()
    expect(screen.queryByRole('menuitem', { name: en.composer.changeModel })).toBeNull()
    expect(panel?.getAttribute('data-model-picker-surface')).toBe('true')
    expect(panel?.className).toContain('max-w-[calc(100vw-1rem)]')
    expect(effortItem.closest('[data-slot="dropdown-menu-content"]')).toBe(panel)
    expect(screen.getByRole('menuitem', { name: new RegExp(effortCopy) }).textContent).toContain('‹')
  })

  it('returns to the root menu from the compact Effort view and resets after close', () => {
    $widthClass.set('compact')
    renderMenu()
    openMenu()
    fireEvent.click(effortRow())

    fireEvent.click(screen.getByRole('menuitem', { name: new RegExp(`Back.*${effortCopy}|${effortCopy}`) }))

    expect(screen.getByRole('menuitem', { name: en.composer.changeModel })).toBeTruthy()
    expect(screen.queryByRole('menuitem', { name: 'High effort' })).toBeNull()
    expect(menuSlot('[data-slot="dropdown-menu-sub-content"]')).toBeNull()

    fireEvent.click(effortRow())
    expect(screen.getByRole('menuitem', { name: 'High effort' })).toBeTruthy()

    fireEvent.keyDown(screen.getByRole('menu'), { key: 'Escape' })
    expect(screen.queryByRole('menu')).toBeNull()

    openMenu()
    expect(screen.getByRole('menuitem', { name: en.composer.changeModel })).toBeTruthy()
    expect(screen.queryByRole('menuitem', { name: 'High effort' })).toBeNull()
  })

  it('selects an effort item from the compact drill-down and keeps a prevented-close toggle in view', () => {
    $widthClass.set('compact')
    const onSelect = vi.fn()
    const onToggle = vi.fn()

    renderMenu(
      modelState({
        reasoningMenuContent: (
          <>
            <DropdownMenuItem
              onSelect={event => {
                event.preventDefault()
                onToggle()
              }}
            >
              Fast
            </DropdownMenuItem>
            <DropdownMenuItem onSelect={onSelect}>High effort</DropdownMenuItem>
          </>
        )
      })
    )
    openMenu()
    fireEvent.click(effortRow())

    fireEvent.click(screen.getByRole('menuitem', { name: 'Fast' }))
    expect(onToggle).toHaveBeenCalledOnce()
    expect(screen.getByRole('menu')).toBeTruthy()
    expect(screen.getByRole('menuitem', { name: 'Fast' })).toBeTruthy()
    expect(menuSlot('[data-slot="dropdown-menu-sub-content"]')).toBeNull()

    fireEvent.click(screen.getByRole('menuitem', { name: 'High effort' }))
    expect(onSelect).toHaveBeenCalledOnce()
    expect(screen.queryByRole('menu')).toBeNull()
  })

  it('returns to the root menu when ArrowLeft is pressed in the compact Effort view', () => {
    $widthClass.set('compact')
    renderMenu()
    openMenu()
    fireEvent.click(effortRow())

    fireEvent.keyDown(screen.getByRole('menu'), { key: 'ArrowLeft' })

    expect(screen.getByRole('menuitem', { name: en.composer.changeModel })).toBeTruthy()
    expect(screen.queryByRole('menuitem', { name: 'High effort' })).toBeNull()
  })

  it('keeps a Fast switch inside the compact Effort panel', () => {
    $widthClass.set('compact')

    function FastSwitch() {
      const [on, setOn] = useState(false)

      return (
        <DropdownMenuItem onSelect={event => event.preventDefault()}>
          Fast
          <Switch aria-label="Fast" checked={on} onCheckedChange={setOn} size="xs" />
        </DropdownMenuItem>
      )
    }

    renderMenu(modelState({ reasoningMenuContent: <FastSwitch /> }))
    openMenu()
    fireEvent.click(effortRow())

    const toggle = screen.getByRole('switch', { name: 'Fast' })
    expect(toggle.getAttribute('data-state')).toBe('unchecked')
    expect(toggle.closest('[data-slot="dropdown-menu-content"]')).not.toBeNull()
    expect(toggle.closest('[data-slot="dropdown-menu-sub-content"]')).toBeNull()

    fireEvent.click(toggle)
    expect(screen.getByRole('switch', { name: 'Fast' }).getAttribute('data-state')).toBe('checked')
    expect(screen.getByRole('menu')).toBeTruthy()
    expect(menuSlot('[data-slot="dropdown-menu-sub-content"]')).toBeNull()
  })

  it('keeps the sideways Effort submenu on tablet and desktop', () => {
    for (const width of ['medium', 'wide'] as const) {
      $widthClass.set(width)
      const view = renderMenu()
      openMenu()

      expect(menuSlot('[data-slot="dropdown-menu-sub-trigger"]')).not.toBeNull()
      fireEvent.click(effortRow())

      const sub = menuSlot('[data-slot="dropdown-menu-sub-content"]')

      expect(sub).not.toBeNull()
      expect(sub?.getAttribute('data-model-picker-surface')).toBe('true')
      expect(
        screen.getByRole('menuitem', { name: 'High effort' }).closest('[data-slot="dropdown-menu-sub-content"]')
      ).toBe(sub)
      expect(screen.getByRole('menuitem', { name: en.composer.changeModel })).toBeTruthy()
      view.unmount()
    }
  })
})
