import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'

import { BenchmarkHelpPopover } from '../benchmark-help-popover'
import { modelPickerCopy } from '../copy'

const copy = modelPickerCopy('en')

function renderHelp() {
  const onOuterKeyDown = vi.fn()

  render(
    <div onKeyDown={onOuterKeyDown}>
      <BenchmarkHelpPopover copy={copy} pickerOpenId="picker-1" />
    </div>
  )

  return { onOuterKeyDown, trigger: screen.getByRole('button', { name: 'About task rankings' }) }
}

function rect(width: number, height: number, right: number, bottom: number) {
  return {
    bottom,
    height,
    left: right - width,
    right,
    top: bottom - height,
    width,
    x: right - width,
    y: bottom - height
  } as DOMRect
}

afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
  Object.defineProperty(window, 'innerWidth', { configurable: true, value: 1024 })
  Object.defineProperty(window, 'innerHeight', { configurable: true, value: 768 })
})

describe('the About task rankings help popover', () => {
  it('ignores hover and reveals the full copy on click without stealing focus', () => {
    const { trigger } = renderHelp()

    fireEvent.pointerEnter(trigger)
    expect(screen.queryByRole('dialog', { name: 'About task rankings' })).toBeNull()

    fireEvent.click(trigger)

    const panel = screen.getByRole('dialog', { name: 'About task rankings' })

    expect(screen.getByText('Sorted by benchmark scores. Results may vary by task.')).toBeTruthy()
    expect(trigger.ownerDocument.activeElement).not.toBe(trigger)
    expect(panel.closest('[data-model-picker-portal="true"]')).toBeTruthy()
    expect(panel.getAttribute('aria-modal')).toBe('false')
    expect(trigger.getAttribute('aria-expanded')).toBe('true')
    expect(trigger.getAttribute('aria-controls')).toBe(panel.id)
  })

  it('toggles closed on a second click and stays open while clicking inside the panel', () => {
    const { trigger } = renderHelp()

    fireEvent.click(trigger)
    const panel = screen.getByRole('dialog', { name: 'About task rankings' })

    fireEvent.pointerDown(panel)
    expect(screen.getByRole('dialog', { name: 'About task rankings' })).toBeTruthy()

    fireEvent.click(trigger)
    expect(screen.queryByRole('dialog', { name: 'About task rankings' })).toBeNull()
  })

  it('toggles open on click, Enter, and Space, and closes on Escape or a second click', () => {
    const { trigger } = renderHelp()

    fireEvent.click(trigger)
    expect(screen.getByRole('dialog', { name: 'About task rankings' })).toBeTruthy()
    fireEvent.keyDown(trigger, { key: 'Escape' })
    expect(screen.queryByRole('dialog', { name: 'About task rankings' })).toBeNull()

    fireEvent.keyDown(trigger, { key: 'Enter' })
    expect(screen.getByRole('dialog', { name: 'About task rankings' })).toBeTruthy()
    fireEvent.keyDown(trigger, { key: 'Escape' })

    fireEvent.keyDown(trigger, { key: ' ' })
    expect(screen.getByRole('dialog', { name: 'About task rankings' })).toBeTruthy()
    fireEvent.click(trigger)
    expect(screen.queryByRole('dialog', { name: 'About task rankings' })).toBeNull()
  })

  it('toggles open on a touch activation until dismissed', () => {
    const { trigger } = renderHelp()

    fireEvent.pointerDown(trigger, { pointerType: 'touch' })
    fireEvent.click(trigger)

    expect(screen.getByRole('dialog', { name: 'About task rankings' })).toBeTruthy()

    fireEvent.pointerDown(trigger.ownerDocument.body)
    expect(screen.queryByRole('dialog', { name: 'About task rankings' })).toBeNull()
  })

  it('does not open on keyboard focus alone, but opens on activation and lets Tab reach the link', () => {
    const { trigger } = renderHelp()

    fireEvent.focus(trigger)
    expect(screen.queryByRole('dialog', { name: 'About task rankings' })).toBeNull()

    fireEvent.keyDown(trigger, { key: 'Enter' })
    const link = screen.getByRole('link', { name: 'View Hermes Bench (opens in a new tab)' })

    expect(link.getAttribute('href')).toBe('https://portal.nousresearch.com/bench')
    expect(link.getAttribute('target')).toBe('_blank')
    expect(link.getAttribute('rel')).toBe('noopener noreferrer')
    expect(link.querySelector('svg')).toBeTruthy()

    link.focus()

    expect(trigger.ownerDocument.activeElement).toBe(link)
    expect(screen.getByRole('dialog', { name: 'About task rankings' })).toBeTruthy()
  })

  it('Escape closes ONLY help and restores focus to ⓘ without reopening it', () => {
    const { onOuterKeyDown, trigger } = renderHelp()

    fireEvent.click(trigger)
    expect(screen.getByRole('dialog', { name: 'About task rankings' })).toBeTruthy()

    fireEvent.keyDown(screen.getByRole('link', { name: 'View Hermes Bench (opens in a new tab)' }), { key: 'Escape' })

    expect(screen.queryByRole('dialog', { name: 'About task rankings' })).toBeNull()
    expect(trigger.ownerDocument.activeElement).toBe(trigger)
    expect(onOuterKeyDown).not.toHaveBeenCalled()

    // Focus returning to ⓘ must not reopen help; an explicit activation does.
    fireEvent.focus(trigger)
    expect(screen.queryByRole('dialog', { name: 'About task rankings' })).toBeNull()

    fireEvent.keyDown(trigger, { key: 'Enter' })
    expect(screen.getByRole('dialog', { name: 'About task rankings' })).toBeTruthy()
  })

  it('dismisses on an outside click without mutating anything or trapping focus', () => {
    const { trigger } = renderHelp()

    fireEvent.click(trigger)
    expect(screen.getByRole('dialog', { name: 'About task rankings' })).toBeTruthy()

    fireEvent.pointerDown(trigger.ownerDocument.body)

    expect(screen.queryByRole('dialog', { name: 'About task rankings' })).toBeNull()
    expect(trigger.ownerDocument.activeElement).not.toBe(trigger)
  })

  it('ignores touch pointer enter', () => {
    const { trigger } = renderHelp()

    fireEvent.pointerEnter(trigger, { pointerType: 'touch' })

    expect(screen.queryByRole('dialog', { name: 'About task rankings' })).toBeNull()
  })

  it('flips left and above when the viewport would clip it', async () => {
    Object.defineProperty(window, 'innerWidth', { configurable: true, value: 400 })
    Object.defineProperty(window, 'innerHeight', { configurable: true, value: 300 })
    vi.spyOn(HTMLElement.prototype, 'getBoundingClientRect').mockImplementation(function (this: HTMLElement) {
      return this.classList.contains('mp-help-panel') ? rect(300, 120, 350, 250) : rect(16, 16, 394, 294)
    })

    const { trigger } = renderHelp()

    fireEvent.click(trigger)

    const panel = screen.getByRole('dialog', { name: 'About task rankings' })

    await waitFor(() => expect(panel.getAttribute('data-placement')).toBe('left-above'))
  })
})
