// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import {
  eventTargetElement,
  isBrowserOwnedTouch,
  isTouchInteraction,
  resetTouchInteractionState
} from './touch-interaction'

const coarsePointer = (matches: boolean) =>
  vi.fn().mockReturnValue({ addEventListener: vi.fn(), matches, removeEventListener: vi.fn() })

function selectNodeText(node: Node) {
  const range = document.createRange()

  range.selectNodeContents(node)

  const selection = window.getSelection()!

  selection.removeAllRanges()
  selection.addRange(range)
}

function dispatchPointer(target: EventTarget, type: string, pointerType: string, pointerId = 1) {
  const event = new Event(type, { bubbles: true, cancelable: true })

  Object.defineProperty(event, 'pointerType', { value: pointerType })
  Object.defineProperty(event, 'pointerId', { value: pointerId })
  target.dispatchEvent(event)
}

afterEach(() => {
  vi.useRealTimers()
  vi.unstubAllGlobals()
  resetTouchInteractionState()
  window.getSelection()?.removeAllRanges()
  document.body.innerHTML = ''
  delete document.documentElement.dataset.hermesDesktopHost
})

describe('touch input ownership in the browser-hosted Desktop', () => {
  beforeEach(() => {
    document.documentElement.dataset.hermesDesktopHost = 'browser'
  })

  it('uses coarse capability when contextmenu has no conclusive mouse evidence', () => {
    vi.stubGlobal('matchMedia', coarsePointer(true))
    expect(isTouchInteraction(new Event('contextmenu'))).toBe(true)
    expect(isTouchInteraction(Object.assign(new Event('contextmenu'), { pointerType: 'mouse' }))).toBe(false)
    // Chromium Android dispatches long-press and selection-handle contextmenu
    // events with empty pointerType and firesTouchEvents: false.
    expect(
      isTouchInteraction(
        Object.assign(new Event('contextmenu'), {
          pointerType: '',
          sourceCapabilities: { firesTouchEvents: false }
        })
      )
    ).toBe(true)
    // Non-contextmenu mouse events still respect firesTouchEvents: false.
    expect(
      isTouchInteraction(Object.assign(new Event('dblclick'), { sourceCapabilities: { firesTouchEvents: false } }))
    ).toBe(false)
  })

  it('keeps touch ownership for Chromium synthetic contextmenu events after touch or handle drag', () => {
    vi.useFakeTimers()
    vi.stubGlobal('matchMedia', coarsePointer(false))

    const p = document.createElement('p')

    p.textContent = 'selectable assistant reply'
    document.body.appendChild(p)

    dispatchPointer(p, 'pointerdown', 'touch')
    dispatchPointer(p, 'pointercancel', 'touch')

    const syntheticMouseContextMenu = () =>
      Object.assign(new Event('contextmenu'), {
        pointerType: 'mouse',
        sourceCapabilities: { firesTouchEvents: false }
      })

    // Immediately after long-press touch: still owned by touch even if Chromium
    // stamps pointerType: 'mouse' and firesTouchEvents: false.
    expect(isTouchInteraction(syntheticMouseContextMenu())).toBe(true)

    // Dragging Android's native selection handles can last several seconds with
    // no new DOM touchstart; keep touch ownership while the selection is live.
    selectNodeText(p)
    vi.advanceTimersByTime(5000)
    expect(isTouchInteraction(syntheticMouseContextMenu())).toBe(true)

    // An actual mouse press immediately reclaims mouse ownership.
    dispatchPointer(p, 'pointerdown', 'mouse')
    expect(isTouchInteraction(syntheticMouseContextMenu())).toBe(false)
  })

  it('reclaims mouse ownership on a coarse-pointer device when a mouse right-click presses down', () => {
    vi.stubGlobal('matchMedia', coarsePointer(true))

    const target = document.createElement('div')

    document.body.appendChild(target)

    target.dispatchEvent(new Event('touchstart', { bubbles: true }))
    expect(
      isTouchInteraction(
        Object.assign(new Event('contextmenu'), {
          pointerType: 'mouse',
          sourceCapabilities: { firesTouchEvents: false }
        })
      )
    ).toBe(true)

    dispatchPointer(target, 'pointerdown', 'mouse')
    expect(
      isTouchInteraction(
        Object.assign(new Event('contextmenu'), {
          pointerType: 'mouse',
          sourceCapabilities: { firesTouchEvents: false }
        })
      )
    ).toBe(false)
    // WebKit omits pointerType on contextmenu; the preceding mouse pointerdown still wins.
    expect(isTouchInteraction(new Event('contextmenu'))).toBe(false)
  })

  it('recognizes touch and pen on a hybrid device', () => {
    vi.stubGlobal('matchMedia', coarsePointer(false))

    for (const pointerType of ['touch', 'pen']) {
      expect(isTouchInteraction(Object.assign(new Event('contextmenu'), { pointerType }))).toBe(true)
    }

    expect(
      isTouchInteraction(Object.assign(new Event('dblclick'), { sourceCapabilities: { firesTouchEvents: true } }))
    ).toBe(true)
  })

  it('unwraps non-Element targets and recognizes browser-owned touch targets and selections', () => {
    vi.stubGlobal('matchMedia', coarsePointer(true))

    const host = document.createElement('div')

    host.innerHTML =
      '<div data-slot="aui_assistant-message-root"><p>reply <code>/tmp/file.txt</code></p></div><div data-slot="context-menu-trigger"><span>Row</span></div><div class="plain-wrapper"><span>outside</span></div>'
    document.body.appendChild(host)

    const codeText = host.querySelector('code')!.firstChild!
    const textEvent = new Event('contextmenu', { bubbles: true })

    Object.defineProperty(textEvent, 'target', { value: codeText })
    expect(eventTargetElement(codeText)).toBe(host.querySelector('code'))
    expect(isBrowserOwnedTouch(textEvent)).toBe(true)

    // With an active text selection, a touch contextmenu on the surrounding
    // container yields to the browser, while an explicit row menu stays reachable.
    selectNodeText(host.querySelector('p')!)

    const wrapperEvent = new Event('contextmenu', { bubbles: true })

    Object.defineProperty(wrapperEvent, 'target', { value: host })
    expect(isBrowserOwnedTouch(wrapperEvent)).toBe(true)

    const rowEvent = new Event('contextmenu', { bubbles: true })

    Object.defineProperty(rowEvent, 'target', { value: host.querySelector('[data-slot="context-menu-trigger"] span') })
    expect(isBrowserOwnedTouch(rowEvent)).toBe(false)
  })

  it('recognizes touch pointerdown inside a single-Text-node selection but not on its outer container', () => {
    vi.stubGlobal('matchMedia', coarsePointer(true))

    const outer = document.createElement('div')

    outer.innerHTML = '<div class="plain-box"><span>selected phrase here</span></div>'
    document.body.appendChild(outer)

    const span = outer.querySelector('span')!
    const textNode = span.firstChild!
    const range = document.createRange()

    range.setStart(textNode, 0)
    range.setEnd(textNode, 8)

    const selection = window.getSelection()!

    selection.removeAllRanges()
    selection.addRange(range)

    const pointerDownOn = (target: EventTarget) => {
      const event = new Event('pointerdown', { bubbles: true })

      Object.defineProperty(event, 'pointerType', { value: 'touch' })
      Object.defineProperty(event, 'target', { value: target })

      return event
    }

    expect(isBrowserOwnedTouch(pointerDownOn(span))).toBe(true)
    expect(isBrowserOwnedTouch(pointerDownOn(textNode))).toBe(true)
    expect(isBrowserOwnedTouch(pointerDownOn(outer))).toBe(false)
  })

  it('turns the touch layout on for a coarse-pointer tab', async () => {
    vi.stubGlobal('matchMedia', coarsePointer(true))
    vi.resetModules()

    const { $touchPointer } = await import('./touch-interaction')

    expect($touchPointer.get()).toBe(true)
  })
})

// Touch handling belongs to the browser-hosted Desktop. Native Desktop on a touchscreen laptop or
// a tablet (a coarse pointer) keeps the pointer behaviour and layout it has everywhere else.
describe('native Desktop on a coarse-pointer device', () => {
  it('never reads input as touch, with or without input evidence', () => {
    vi.stubGlobal('matchMedia', coarsePointer(true))

    expect(isTouchInteraction()).toBe(false)
    expect(isTouchInteraction(new Event('contextmenu'))).toBe(false)

    for (const pointerType of ['touch', 'pen']) {
      expect(isTouchInteraction(Object.assign(new Event('contextmenu'), { pointerType }))).toBe(false)
    }
  })

  it('keeps the touch layout off', async () => {
    vi.stubGlobal('matchMedia', coarsePointer(true))
    vi.resetModules()

    const { $touchPointer } = await import('./touch-interaction')

    expect($touchPointer.get()).toBe(false)
  })
})
