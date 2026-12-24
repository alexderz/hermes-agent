import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'

import { ActionsContextMenu, ActionsMenu, type MenuKit } from './actions-menu'

afterEach(cleanup)

it.each(['dropdown', 'context'] as const)('defers %s items until opened and reads the latest actions', async kind => {
  const selected = vi.fn()
  const items = vi.fn((kit: MenuKit) => <kit.Item onSelect={selected}>Original action</kit.Item>)
  const nextItems = vi.fn((kit: MenuKit) => <kit.Item onSelect={selected}>Latest action</kit.Item>)
  const Menu = kind === 'dropdown' ? ActionsMenu : ActionsContextMenu

  const view = (renderItems: typeof items) => (
    <Menu items={renderItems}>
      <button type="button">Actions</button>
    </Menu>
  )

  const { rerender } = render(view(items))
  expect(items).not.toHaveBeenCalled()
  rerender(view(nextItems))
  expect(nextItems).not.toHaveBeenCalled()

  const trigger = screen.getByRole('button', { name: 'Actions' })

  if (kind === 'dropdown') {
    fireEvent.pointerDown(trigger, { button: 0, pointerType: 'mouse' })
  } else {
    fireEvent.contextMenu(trigger, { clientX: 20, clientY: 20 })
  }

  fireEvent.click(await screen.findByRole('menuitem', { name: 'Latest action' }))
  expect(selected).toHaveBeenCalledTimes(1)
  await waitFor(() => expect(screen.queryByRole('menu')).toBeNull())
  const callsAfterClose = nextItems.mock.calls.length
  rerender(view(nextItems))
  expect(nextItems).toHaveBeenCalledTimes(callsAfterClose)
})

it.each(['dropdown', 'context'] as const)(
  'keeps %s submenus click-only: hover highlights without opening, click opens',
  async kind => {
    const selected = vi.fn()
    const items = (kit: MenuKit) => (
      <kit.Sub>
        <kit.SubTrigger>More</kit.SubTrigger>
        <kit.SubContent>
          <kit.Item onSelect={selected}>Sub action</kit.Item>
        </kit.SubContent>
      </kit.Sub>
    )
    const Menu = kind === 'dropdown' ? ActionsMenu : ActionsContextMenu

    render(
      <Menu items={items}>
        <button type="button">Actions</button>
      </Menu>
    )

    const trigger = screen.getByRole('button', { name: 'Actions' })

    if (kind === 'dropdown') {
      fireEvent.pointerDown(trigger, { button: 0, pointerType: 'mouse' })
    } else {
      fireEvent.contextMenu(trigger, { clientX: 20, clientY: 20 })
    }

    const subTrigger = await screen.findByRole('menuitem', { name: 'More' })

    fireEvent.pointerMove(subTrigger, { pointerType: 'mouse' })
    await new Promise(resolve => setTimeout(resolve, 250))
    expect(screen.queryByRole('menuitem', { name: 'Sub action' })).toBeNull()

    fireEvent.click(subTrigger)
    const subAction = await screen.findByRole('menuitem', { name: 'Sub action' })
    expect(subAction).toBeTruthy()
    expect(subTrigger.getAttribute('data-state')).toBe('open')

    // A second click on the same trigger closes the submenu; a third opens it again.
    fireEvent.click(subTrigger)
    await waitFor(() => expect(screen.queryByRole('menuitem', { name: 'Sub action' })).toBeNull())
    fireEvent.click(subTrigger)
    const reopened = await screen.findByRole('menuitem', { name: 'Sub action' })
    fireEvent.click(reopened)
    expect(selected).toHaveBeenCalledTimes(1)
  }
)
