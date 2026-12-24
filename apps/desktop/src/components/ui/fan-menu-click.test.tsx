import { act, cleanup, fireEvent, render, screen } from '@testing-library/react'
import type { ReactNode } from 'react'
import { afterEach, describe, expect, it, vi } from 'vitest'

import { FanMenu } from './fan-menu'

vi.mock('./tooltip', () => ({
  Tip: ({ children }: { children: ReactNode }) => <span>{children}</span>
}))

afterEach(() => {
  cleanup()
  vi.useRealTimers()
})

function renderFan() {
  const hubSelect = vi.fn()
  const optionSelect = vi.fn()

  render(
    <FanMenu
      hub={{ id: 'hub', icon: 'H', label: 'Hub', onSelect: hubSelect }}
      items={[{ id: 'option', icon: 'O', label: 'Option', onSelect: optionSelect }]}
      label="Fan controls"
    />
  )

  return { hubSelect, optionSelect, toggle: screen.getByRole('button', { name: 'Fan controls' }) }
}

const clusterState = () => globalThis.document.querySelector('[data-slot="fan-menu"]')?.getAttribute('data-state')

describe('FanMenu opens only on an explicit click', () => {
  it('does not open on pointer hover over the hub or the anchor', () => {
    vi.useFakeTimers()
    const { toggle } = renderFan()

    fireEvent.pointerEnter(toggle.parentElement!)
    fireEvent.pointerEnter(screen.getByRole('button', { name: 'Hub' }))
    act(() => {
      vi.advanceTimersByTime(500)
    })

    expect(screen.queryByRole('button', { name: 'Option' })).toBeNull()
    expect(clusterState()).toBeUndefined()
  })

  it('toggles open and closed from its caret, and keeps the hub action separate', () => {
    vi.useFakeTimers()
    const { hubSelect, toggle } = renderFan()

    fireEvent.click(toggle)
    expect(screen.getByRole('button', { name: 'Option' })).toBeTruthy()
    expect(clusterState()).toBe('open')

    fireEvent.click(screen.getByRole('button', { name: 'Hub' }))
    expect(hubSelect).toHaveBeenCalledTimes(1)

    fireEvent.click(toggle)
    expect(clusterState()).toBe('closed')
    act(() => {
      vi.advanceTimersByTime(300)
    })
    expect(screen.queryByRole('button', { name: 'Option' })).toBeNull()
  })

  it('closes after an item is picked', () => {
    vi.useFakeTimers()
    const { optionSelect, toggle } = renderFan()

    fireEvent.click(toggle)
    fireEvent.click(screen.getByRole('button', { name: 'Option' }))

    expect(optionSelect).toHaveBeenCalledTimes(1)
    expect(clusterState()).toBe('closed')
  })

  it('closes on Escape and on an outside press', () => {
    vi.useFakeTimers()
    const { toggle } = renderFan()

    fireEvent.click(toggle)
    expect(clusterState()).toBe('open')
    fireEvent.keyDown(window, { key: 'Escape' })
    expect(clusterState()).toBe('closed')

    act(() => {
      vi.advanceTimersByTime(300)
    })
    fireEvent.click(toggle)
    expect(clusterState()).toBe('open')
    fireEvent.pointerDown(globalThis.document.body)
    expect(clusterState()).toBe('closed')
  })

  it('leaves Escape already claimed by a higher layer alone', () => {
    vi.useFakeTimers()
    const { toggle } = renderFan()

    fireEvent.click(toggle)
    expect(clusterState()).toBe('open')

    const claimed = new KeyboardEvent('keydown', { bubbles: true, cancelable: true, key: 'Escape' })
    claimed.preventDefault()
    act(() => {
      window.dispatchEvent(claimed)
    })
    expect(clusterState()).toBe('open')

    fireEvent.keyDown(window, { key: 'Escape' })
    expect(clusterState()).toBe('closed')
  })

  it('puts menu ARIA on the visible toggle and keeps it visible while open', () => {
    vi.useFakeTimers()
    const { toggle } = renderFan()
    const hub = screen.getByRole('button', { name: 'Hub' })

    expect(toggle.getAttribute('aria-expanded')).toBe('false')
    expect(toggle.getAttribute('aria-controls')).toBeNull()
    expect(toggle.hasAttribute('aria-haspopup')).toBe(false)
    expect(hub.hasAttribute('aria-expanded')).toBe(false)
    expect(hub.hasAttribute('aria-haspopup')).toBe(false)
    expect(hub.compareDocumentPosition(toggle) & Node.DOCUMENT_POSITION_FOLLOWING).not.toBe(0)

    fireEvent.click(toggle)
    const cluster = globalThis.document.querySelector('[data-slot="fan-menu"]') as HTMLElement
    expect(toggle.getAttribute('aria-expanded')).toBe('true')
    expect(toggle.getAttribute('aria-controls')).toBe(cluster.id)
    expect(toggle.querySelector('.codicon')?.className).not.toContain('opacity-0')
  })

  it('keeps the toggle and items reachable when hint is false', () => {
    vi.useFakeTimers()
    render(
      <FanMenu
        hint={false}
        hub={{ id: 'hub', icon: 'H', label: 'Hub', onSelect: vi.fn() }}
        items={[{ id: 'option', icon: 'O', label: 'Option', onSelect: vi.fn() }]}
        label="Fan controls"
      />
    )

    fireEvent.click(screen.getByRole('button', { name: 'Fan controls' }))
    expect(screen.getByRole('button', { name: 'Option' })).toBeTruthy()
  })
  it('measures the square hub, not the wider hub-plus-toggle container', () => {
    vi.useFakeTimers()
    const { toggle } = renderFan()
    const hub = screen.getByRole('button', { name: 'Hub' })
    const anchor = hub.closest('[data-slot="fan-menu-anchor"]') as HTMLElement

    vi.spyOn(hub, 'getBoundingClientRect').mockReturnValue(new DOMRect(100, 100, 24, 24))
    vi.spyOn(anchor, 'getBoundingClientRect').mockReturnValue(new DOMRect(100, 100, 40, 24))

    fireEvent.click(toggle)

    const cluster = globalThis.document.querySelector('[data-slot="fan-menu"]') as HTMLElement
    expect(cluster.style.width).toBe('24px')
    expect(cluster.style.height).toBe('24px')
  })
})
