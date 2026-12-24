import { act, cleanup, fireEvent, render, screen } from '@testing-library/react'
import { useEffect, useState } from 'react'
import { afterEach, beforeAll, describe, expect, it, vi } from 'vitest'

import { ProjectAppearancePicker } from '@/app/chat/sidebar/projects/project-appearance'
import { $widthClass } from '@/app/redesign/breakpoints'
import { PROFILE_SWATCHES } from '@/lib/profile-color'

import {
  ContextMenu,
  ContextMenuCheckboxItem,
  ContextMenuContent,
  ContextMenuItem,
  ContextMenuSub,
  ContextMenuSubContent,
  ContextMenuSubTrigger,
  ContextMenuTrigger
} from './context-menu'
import {
  DropdownMenu,
  DropdownMenuCheckboxItem,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuSub,
  DropdownMenuSubContent,
  DropdownMenuSubTrigger,
  DropdownMenuTrigger
} from './dropdown-menu'

beforeAll(() => {
  Element.prototype.hasPointerCapture ??= () => false
  Element.prototype.releasePointerCapture ??= () => undefined
  Element.prototype.scrollIntoView ??= () => undefined
})

afterEach(() => {
  cleanup()
  $widthClass.set('wide')
})

function openDropdown(label = 'Open') {
  const button = screen.getByRole('button', { name: label })
  fireEvent.pointerDown(button, { button: 0, pointerType: 'mouse' })
  fireEvent.click(button)
}

function drill(name: string) {
  fireEvent.click(screen.getByRole('menuitem', { name: accessibleName => accessibleName === name }))
}

function backButton() {
  return screen.queryByRole('menuitem', { name: /back/i })
}

function ownerDocument() {
  return screen.getAllByRole('menu')[0]!.ownerDocument
}

function subPane() {
  return ownerDocument().querySelector(
    '[data-slot="dropdown-menu-sub-content"], [data-slot="context-menu-sub-content"]'
  )
}

function menuContent(slot = 'dropdown-menu-content') {
  return ownerDocument().querySelector(`[data-slot="${slot}"]`)
}

describe('compact menu drill-down', () => {
  it('drills a dropdown submenu in place on compact and keeps the sideways popper on wide', () => {
    function Menu() {
      return (
        <DropdownMenu>
          <DropdownMenuTrigger>Open</DropdownMenuTrigger>
          <DropdownMenuContent>
            <DropdownMenuItem>Root row</DropdownMenuItem>
            <DropdownMenuSub>
              <DropdownMenuSubTrigger>Appearance</DropdownMenuSubTrigger>
              <DropdownMenuSubContent>
                <DropdownMenuItem>Swatch</DropdownMenuItem>
              </DropdownMenuSubContent>
            </DropdownMenuSub>
          </DropdownMenuContent>
        </DropdownMenu>
      )
    }

    $widthClass.set('wide')
    const view = render(<Menu />)
    openDropdown()
    drill('Appearance')

    const widePane = subPane()
    expect(widePane).not.toBeNull()
    expect(menuContent()?.contains(widePane)).toBe(false)
    expect(backButton()).toBeNull()
    expect(screen.getByRole('menuitem', { name: 'Root row' })).toBeTruthy()

    view.unmount()
    $widthClass.set('compact')
    render(<Menu />)
    openDropdown()
    drill('Appearance')

    const pane = subPane()
    const menu = menuContent()

    expect(pane).not.toBeNull()
    expect(menu?.contains(pane)).toBe(true)
    expect(backButton()).not.toBeNull()
    expect(screen.getByRole('menuitem', { name: 'Swatch' })).toBeTruthy()
    expect(screen.queryByRole('menuitem', { name: 'Root row' })).toBeNull()
    expect(menu?.className).toContain('max-w-[calc(100vw/var(--browser-ui-scale,1)-1rem)]')
  })

  it('drills a context submenu in place on compact and keeps the sideways popper on medium', () => {
    function Menu() {
      return (
        <ContextMenu>
          <ContextMenuTrigger>Row</ContextMenuTrigger>
          <ContextMenuContent>
            <ContextMenuItem>Root row</ContextMenuItem>
            <ContextMenuSub>
              <ContextMenuSubTrigger>Move to</ContextMenuSubTrigger>
              <ContextMenuSubContent>
                <ContextMenuItem>Inbox</ContextMenuItem>
              </ContextMenuSubContent>
            </ContextMenuSub>
          </ContextMenuContent>
        </ContextMenu>
      )
    }

    $widthClass.set('medium')
    const view = render(<Menu />)
    fireEvent.contextMenu(screen.getByText('Row'))

    drill('Move to')
    const widePane = ownerDocument().querySelector('[data-slot="context-menu-sub-content"]')
    expect(widePane).not.toBeNull()
    expect(menuContent('context-menu-content')?.contains(widePane)).toBe(false)
    expect(backButton()).toBeNull()

    view.unmount()
    $widthClass.set('compact')
    render(<Menu />)
    fireEvent.contextMenu(screen.getByText('Row'))
    drill('Move to')

    const pane = ownerDocument().querySelector('[data-slot="context-menu-sub-content"]')
    expect(menuContent('context-menu-content')?.contains(pane)).toBe(true)
    expect(backButton()).not.toBeNull()
    expect(screen.getByRole('menuitem', { name: 'Inbox' })).toBeTruthy()
    expect(screen.queryByRole('menuitem', { name: 'Root row' })).toBeNull()
  })

  it('pops one level with the back row or ArrowLeft, and ignores ArrowLeft inside a text field', () => {
    $widthClass.set('compact')
    render(
      <DropdownMenu open>
        <DropdownMenuContent>
          <DropdownMenuItem>Root row</DropdownMenuItem>
          <DropdownMenuSub>
            <DropdownMenuSubTrigger>Group by</DropdownMenuSubTrigger>
            <DropdownMenuSubContent>
              <DropdownMenuItem>Status</DropdownMenuItem>
              <DropdownMenuSub>
                <DropdownMenuSubTrigger>Nested</DropdownMenuSubTrigger>
                <DropdownMenuSubContent>
                  <DropdownMenuItem>Deep</DropdownMenuItem>
                  <input aria-label="Filter nested" />
                </DropdownMenuSubContent>
              </DropdownMenuSub>
            </DropdownMenuSubContent>
          </DropdownMenuSub>
        </DropdownMenuContent>
      </DropdownMenu>
    )

    drill('Group by')
    expect(screen.getByRole('menuitem', { name: /group by/i })).toBeTruthy()
    drill('Nested')
    expect(screen.getByRole('menuitem', { name: 'Deep' })).toBeTruthy()
    expect(screen.queryByRole('menuitem', { name: 'Status' })).toBeNull()

    const field = screen.getByRole('textbox', { name: 'Filter nested' })
    field.focus()
    fireEvent.keyDown(field, { key: 'ArrowLeft' })
    expect(screen.getByRole('menuitem', { name: 'Deep' })).toBeTruthy()

    fireEvent.keyDown(screen.getByRole('menuitem', { name: 'Deep' }), { key: 'ArrowLeft' })
    expect(screen.getByRole('menuitem', { name: 'Status' })).toBeTruthy()
    expect(screen.queryByRole('menuitem', { name: 'Deep' })).toBeNull()

    fireEvent.click(backButton()!)
    expect(screen.getByRole('menuitem', { name: 'Root row' })).toBeTruthy()
    expect(backButton()).toBeNull()
  })

  it('does not arrow-focus hidden root items, and a regular item closes while preventDefault stays drilled', () => {
    $widthClass.set('compact')
    const onOpenChange = vi.fn()
    const onPick = vi.fn()
    const onToggle = vi.fn((event: Event) => event.preventDefault())

    render(
      <DropdownMenu onOpenChange={onOpenChange} open>
        <DropdownMenuContent>
          <DropdownMenuItem>Root row</DropdownMenuItem>
          <DropdownMenuSub>
            <DropdownMenuSubTrigger>Show</DropdownMenuSubTrigger>
            <DropdownMenuSubContent>
              <DropdownMenuItem onSelect={onPick}>Pick</DropdownMenuItem>
              <DropdownMenuCheckboxItem checked={false} onSelect={onToggle}>
                Keep open
              </DropdownMenuCheckboxItem>
            </DropdownMenuSubContent>
          </DropdownMenuSub>
        </DropdownMenuContent>
      </DropdownMenu>
    )

    drill('Show')
    const pick = screen.getByRole('menuitem', { name: 'Pick' })
    const active = () => pick.ownerDocument.activeElement
    pick.focus()
    fireEvent.keyDown(pick, { key: 'ArrowUp' })
    fireEvent.keyDown(active() ?? pick, { key: 'ArrowDown' })
    fireEvent.keyDown(active() ?? pick, { key: 'Home' })
    fireEvent.keyDown(active() ?? pick, { key: 'End' })
    fireEvent.keyDown(active() ?? pick, { key: 'Tab' })

    const root = menuContent()?.querySelector('[data-drill-root]')
    expect(root?.hasAttribute('hidden')).toBe(true)
    expect(root?.contains(active())).toBe(false)

    fireEvent.click(screen.getByRole('menuitemcheckbox', { name: 'Keep open' }))
    expect(onToggle).toHaveBeenCalledTimes(1)
    expect(backButton()).not.toBeNull()
    expect(onOpenChange).not.toHaveBeenCalledWith(false)

    fireEvent.click(screen.getByRole('menuitem', { name: 'Pick' }))
    expect(onPick).toHaveBeenCalledTimes(1)
    expect(onOpenChange).toHaveBeenCalledWith(false)
  })

  it('resets to the root when the menu closes and fires submenu onOpenChange', () => {
    $widthClass.set('compact')
    const onSubOpenChange = vi.fn()

    function Harness() {
      const [open, setOpen] = useState(true)

      return (
        <>
          <button onClick={() => setOpen(true)} type="button">
            Reopen
          </button>
          <DropdownMenu onOpenChange={setOpen} open={open}>
            <DropdownMenuContent>
              <DropdownMenuItem>Root row</DropdownMenuItem>
              <DropdownMenuSub onOpenChange={onSubOpenChange}>
                <DropdownMenuSubTrigger>Order</DropdownMenuSubTrigger>
                <DropdownMenuSubContent>
                  <DropdownMenuItem>Newest</DropdownMenuItem>
                </DropdownMenuSubContent>
              </DropdownMenuSub>
            </DropdownMenuContent>
          </DropdownMenu>
        </>
      )
    }

    render(<Harness />)
    drill('Order')
    expect(onSubOpenChange).toHaveBeenCalledWith(true)
    fireEvent.click(backButton()!)
    expect(onSubOpenChange).toHaveBeenCalledWith(false)

    drill('Order')
    fireEvent.keyDown(screen.getByRole('menu'), { key: 'Escape' })
    expect(screen.queryByRole('menu')).toBeNull()

    fireEvent.click(screen.getByRole('button', { name: 'Reopen' }))
    expect(screen.getByRole('menuitem', { name: 'Root row' })).toBeTruthy()
    expect(backButton()).toBeNull()
    expect(screen.queryByRole('menuitem', { name: 'Newest' })).toBeNull()
  })

  it('keeps root children mounted and honors submenuBehavior="side"', () => {
    $widthClass.set('compact')
    const mounted = { value: false }

    function Probe() {
      useEffect(() => {
        mounted.value = true

        return () => {
          mounted.value = false
        }
      }, [])

      return <DropdownMenuItem>Root stays</DropdownMenuItem>
    }

    const view = render(
      <DropdownMenu open>
        <DropdownMenuContent>
          <Probe />
          <DropdownMenuSub>
            <DropdownMenuSubTrigger>Appearance</DropdownMenuSubTrigger>
            <DropdownMenuSubContent>
              <DropdownMenuItem>Inside</DropdownMenuItem>
            </DropdownMenuSubContent>
          </DropdownMenuSub>
        </DropdownMenuContent>
      </DropdownMenu>
    )

    drill('Appearance')
    expect(mounted.value).toBe(true)
    expect(menuContent()?.querySelector('[data-drill-root]')?.textContent).toContain('Root stays')
    expect(menuContent()?.querySelector('[data-drill-root]')?.hasAttribute('hidden')).toBe(true)

    view.unmount()
    render(
      <DropdownMenu open>
        <DropdownMenuContent submenuBehavior="side">
          <DropdownMenuItem>Root row</DropdownMenuItem>
          <DropdownMenuSub>
            <DropdownMenuSubTrigger>Appearance</DropdownMenuSubTrigger>
            <DropdownMenuSubContent>
              <DropdownMenuItem>Inside</DropdownMenuItem>
            </DropdownMenuSubContent>
          </DropdownMenuSub>
        </DropdownMenuContent>
      </DropdownMenu>
    )

    drill('Appearance')
    const pane = subPane()
    expect(pane).not.toBeNull()
    expect(menuContent()?.contains(pane)).toBe(false)
    expect(backButton()).toBeNull()
    expect(screen.getByRole('menuitem', { name: 'Root row' })).toBeTruthy()
  })

  it('renders ProjectAppearancePicker inside the drilled pane and keeps swatch clicks open', () => {
    $widthClass.set('compact')
    const onColor = vi.fn()
    const onIcon = vi.fn()

    render(
      <DropdownMenu open>
        <DropdownMenuContent align="end">
          <DropdownMenuItem>New chat</DropdownMenuItem>
          <DropdownMenuSub>
            <DropdownMenuSubTrigger>Appearance</DropdownMenuSubTrigger>
            <DropdownMenuSubContent className="w-48 p-2.5">
              <ProjectAppearancePicker
                color={null}
                icon={null}
                noColorLabel="No color"
                onColor={onColor}
                onIcon={onIcon}
              />
            </DropdownMenuSubContent>
          </DropdownMenuSub>
        </DropdownMenuContent>
      </DropdownMenu>
    )

    drill('Appearance')
    const pane = subPane() as HTMLElement
    const menu = menuContent()

    expect(menu?.contains(pane)).toBe(true)
    expect(pane.className).toContain('w-48')
    expect(pane.className).toContain('p-2.5')
    expect(pane.className).toContain('max-w-[calc(100vw/var(--browser-ui-scale,1)-1rem)]')

    fireEvent.click(screen.getByRole('button', { name: PROFILE_SWATCHES[0] }))
    expect(onColor).toHaveBeenCalledWith(PROFILE_SWATCHES[0])
    expect(backButton()).not.toBeNull()

    fireEvent.click(screen.getByRole('button', { name: 'No color' }))
    expect(onColor).toHaveBeenCalledWith(null)
    expect(backButton()).not.toBeNull()

    fireEvent.click(screen.getByRole('button', { name: 'rocket' }))
    expect(onIcon).toHaveBeenCalledWith('rocket')
    expect(backButton()).not.toBeNull()
    expect(screen.queryByRole('menuitem', { name: 'New chat' })).toBeNull()
  })

  it('keeps a context checkbox drilled when select is cancelled', () => {
    $widthClass.set('compact')
    const onToggle = vi.fn((event: Event) => event.preventDefault())

    render(
      <ContextMenu>
        <ContextMenuTrigger>Row</ContextMenuTrigger>
        <ContextMenuContent>
          <ContextMenuItem>Root row</ContextMenuItem>
          <ContextMenuSub>
            <ContextMenuSubTrigger>Move to</ContextMenuSubTrigger>
            <ContextMenuSubContent>
              <ContextMenuCheckboxItem checked={false} onSelect={onToggle}>
                Pin
              </ContextMenuCheckboxItem>
            </ContextMenuSubContent>
          </ContextMenuSub>
        </ContextMenuContent>
      </ContextMenu>
    )

    fireEvent.contextMenu(screen.getByText('Row'))
    drill('Move to')
    fireEvent.click(screen.getByRole('menuitemcheckbox', { name: 'Pin' }))
    expect(onToggle).toHaveBeenCalledTimes(1)
    expect(backButton()).not.toBeNull()
    expect(screen.getByRole('menuitemcheckbox', { name: 'Pin' })).toBeTruthy()
  })
})

describe('compact drill-down highlight reset', () => {
  it('clears a submenu trigger hover highlight when compact drill-down opens and returns', () => {
    $widthClass.set('compact')
    render(
      <DropdownMenu open>
        <DropdownMenuContent>
          <DropdownMenuItem>Root row</DropdownMenuItem>
          <DropdownMenuSub>
            <DropdownMenuSubTrigger>Group by</DropdownMenuSubTrigger>
            <DropdownMenuSubContent>
              <DropdownMenuItem>Status</DropdownMenuItem>
            </DropdownMenuSubContent>
          </DropdownMenuSub>
        </DropdownMenuContent>
      </DropdownMenu>
    )

    const trigger = screen.getByRole('menuitem', { name: 'Group by' })
    fireEvent.pointerMove(trigger, { pointerType: 'mouse' })
    expect(trigger.hasAttribute('data-highlighted')).toBe(true)

    drill('Group by')
    expect(screen.getByRole('menuitem', { name: 'Status' })).toBeTruthy()
    fireEvent.click(backButton()!)

    const returned = screen.getByRole('menuitem', { name: 'Group by' })
    act(() => (returned as HTMLElement).blur())
    expect(returned.hasAttribute('data-highlighted')).toBe(false)
  })
})
