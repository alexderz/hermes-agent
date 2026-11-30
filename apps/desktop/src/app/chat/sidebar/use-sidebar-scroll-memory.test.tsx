// @vitest-environment jsdom
import { act, cleanup, fireEvent, render } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { isSharedPreferenceKey } from '@/lib/ui-preferences/keys'

import {
  readStoredSidebarScrollTop,
  SIDEBAR_SCROLL_TOP_STORAGE_KEY,
  useSidebarScrollMemory,
  type UseSidebarScrollMemoryOptions,
  writeStoredSidebarScrollTop
} from './use-sidebar-scroll-memory'

interface MockScroller {
  content: HTMLDivElement
  element: HTMLDivElement
  input: HTMLInputElement
  setClientHeight: (height: number) => void
  setScrollHeight: (height: number) => void
}

function createMockScroller(clientHeight = 400, scrollHeight = 400): MockScroller {
  const element = window.document.createElement('div')
  const content = window.document.createElement('div')
  const input = window.document.createElement('input')
  content.appendChild(input)
  element.appendChild(content)
  window.document.body.appendChild(element)

  let currentClientHeight = clientHeight
  let currentScrollHeight = scrollHeight
  let currentScrollTop = 0

  Object.defineProperty(element, 'clientHeight', {
    configurable: true,
    get: () => currentClientHeight
  })

  Object.defineProperty(element, 'scrollHeight', {
    configurable: true,
    get: () => currentScrollHeight
  })

  Object.defineProperty(element, 'scrollTop', {
    configurable: true,
    get: () => currentScrollTop,
    set: (value: number) => {
      const max = Math.max(0, currentScrollHeight - currentClientHeight)
      const numeric = Number.isFinite(value) ? value : 0
      currentScrollTop = Math.max(0, Math.min(numeric, max))
    }
  })

  return {
    content,
    element,
    input,
    setClientHeight: height => {
      currentClientHeight = height
    },
    setScrollHeight: height => {
      currentScrollHeight = height
    }
  }
}

class ControlledResizeObserver {
  static instances: ControlledResizeObserver[] = []

  private callback: ResizeObserverCallback
  observed = new Set<Element>()

  constructor(callback: ResizeObserverCallback) {
    this.callback = callback
    ControlledResizeObserver.instances.push(this)
  }

  observe(target: Element) {
    this.observed.add(target)
  }

  unobserve(target: Element) {
    this.observed.delete(target)
  }

  disconnect() {
    this.observed.clear()
  }

  static notifyAll() {
    for (const instance of ControlledResizeObserver.instances) {
      if (instance.observed.size > 0) {
        instance.callback([], instance as unknown as ResizeObserver)
      }
    }
  }
}

function Harness(props: UseSidebarScrollMemoryOptions) {
  useSidebarScrollMemory(props)

  return null
}

describe('useSidebarScrollMemory', () => {
  const originalResizeObserver = globalThis.ResizeObserver
  let rafQueue: Array<{ cb: FrameRequestCallback; id: number }> = []
  let nextRafId = 1

  const flushRaf = () => {
    const queued = rafQueue.splice(0)

    for (const entry of queued) {
      entry.cb(performance.now())
    }
  }

  beforeEach(() => {
    window.localStorage.removeItem(SIDEBAR_SCROLL_TOP_STORAGE_KEY)
    ControlledResizeObserver.instances = []
    globalThis.ResizeObserver = ControlledResizeObserver as unknown as typeof ResizeObserver
    rafQueue = []
    nextRafId = 1
    vi.spyOn(window, 'requestAnimationFrame').mockImplementation(cb => {
      const id = nextRafId++
      rafQueue.push({ cb, id })

      return id
    })
    vi.spyOn(window, 'cancelAnimationFrame').mockImplementation(id => {
      rafQueue = rafQueue.filter(entry => entry.id !== id)
    })
  })

  afterEach(() => {
    vi.useRealTimers()
    cleanup()
    window.document.body.innerHTML = ''
    window.localStorage.removeItem(SIDEBAR_SCROLL_TOP_STORAGE_KEY)
    globalThis.ResizeObserver = originalResizeObserver
    vi.restoreAllMocks()
  })

  it('uses a per-browser storage key excluded from shared machine preferences', () => {
    expect(SIDEBAR_SCROLL_TOP_STORAGE_KEY).toBe('hermes.desktop.sidebarScrollTop.v1')
    expect(isSharedPreferenceKey(SIDEBAR_SCROLL_TOP_STORAGE_KEY)).toBe(false)
  })

  it('reads and writes numeric scrollTop values and safely handles localStorage failures', () => {
    writeStoredSidebarScrollTop(245.6)
    expect(readStoredSidebarScrollTop()).toBe(246)
    window.localStorage.setItem(SIDEBAR_SCROLL_TOP_STORAGE_KEY, 'not-a-number')
    expect(readStoredSidebarScrollTop()).toBe(0)
    window.localStorage.setItem(SIDEBAR_SCROLL_TOP_STORAGE_KEY, '-40')
    expect(readStoredSidebarScrollTop()).toBe(0)

    const getSpy = vi.spyOn(window.localStorage, 'getItem').mockImplementation(() => {
      throw new Error('denied')
    })

    const setSpy = vi.spyOn(window.localStorage, 'setItem').mockImplementation(() => {
      throw new Error('quota')
    })

    expect(readStoredSidebarScrollTop()).toBe(0)
    expect(() => writeStoredSidebarScrollTop(240)).not.toThrow()
    getSpy.mockRestore()
    setSpy.mockRestore()
  })

  it('saves scrollTop via rAF throttling and flushes synchronously on pagehide, beforeunload, and unmount', () => {
    const scroller = createMockScroller(400, 1400)
    const setItemSpy = vi.spyOn(window.localStorage, 'setItem')

    const { unmount } = render(
      <Harness
        contentElement={scroller.content}
        contentKey={10}
        inProject={false}
        isLoading={false}
        isSearching={false}
        scrollElement={scroller.element}
      />
    )

    scroller.element.scrollTop = 120
    fireEvent.scroll(scroller.element)
    scroller.element.scrollTop = 340
    fireEvent.scroll(scroller.element)

    // Throttled until animation frame fires.
    expect(window.localStorage.getItem(SIDEBAR_SCROLL_TOP_STORAGE_KEY)).toBeNull()

    act(() => flushRaf())
    expect(window.localStorage.getItem(SIDEBAR_SCROLL_TOP_STORAGE_KEY)).toBe('340')
    expect(setItemSpy).toHaveBeenCalledTimes(1)

    // Flush synchronously on pagehide without waiting for rAF.
    scroller.element.scrollTop = 510
    fireEvent.scroll(scroller.element)
    fireEvent(window, new Event('pagehide'))
    expect(window.localStorage.getItem(SIDEBAR_SCROLL_TOP_STORAGE_KEY)).toBe('510')

    // Flush synchronously on beforeunload without waiting for rAF.
    scroller.element.scrollTop = 620
    fireEvent.scroll(scroller.element)
    fireEvent(window, new Event('beforeunload'))
    expect(window.localStorage.getItem(SIDEBAR_SCROLL_TOP_STORAGE_KEY)).toBe('620')

    // Flush synchronously on unmount without waiting for rAF.
    scroller.element.scrollTop = 730
    fireEvent.scroll(scroller.element)
    unmount()
    expect(window.localStorage.getItem(SIDEBAR_SCROLL_TOP_STORAGE_KEY)).toBe('730')
  })

  it('restores saved scrollTop incrementally across async hydration without clobbering it with 0', () => {
    window.localStorage.setItem(SIDEBAR_SCROLL_TOP_STORAGE_KEY, '480')
    const scroller = createMockScroller(400, 400)

    const { rerender } = render(
      <Harness
        contentElement={scroller.content}
        contentKey={0}
        inProject={false}
        isLoading={true}
        isSearching={false}
        scrollElement={scroller.element}
      />
    )

    // Still loading and short: must keep saved scrollTop intact.
    fireEvent.scroll(scroller.element)
    act(() => flushRaf())
    expect(scroller.element.scrollTop).toBe(0)
    expect(window.localStorage.getItem(SIDEBAR_SCROLL_TOP_STORAGE_KEY)).toBe('480')

    // Partial content arrives (maxScroll = 200 < 480).
    scroller.setScrollHeight(600)
    act(() => ControlledResizeObserver.notifyAll())
    expect(scroller.element.scrollTop).toBe(200)
    expect(window.localStorage.getItem(SIDEBAR_SCROLL_TOP_STORAGE_KEY)).toBe('480')

    // Full content arrives (maxScroll = 1000 >= 480).
    scroller.setScrollHeight(1400)
    rerender(
      <Harness
        contentElement={scroller.content}
        contentKey={25}
        inProject={false}
        isLoading={false}
        isSearching={false}
        scrollElement={scroller.element}
      />
    )
    act(() => ControlledResizeObserver.notifyAll())
    expect(Math.abs(scroller.element.scrollTop - 480)).toBeLessThanOrEqual(2)

    // Once restored, normal user scrolling updates storage.
    scroller.element.scrollTop = 610
    fireEvent.scroll(scroller.element)
    act(() => flushRaf())
    expect(window.localStorage.getItem(SIDEBAR_SCROLL_TOP_STORAGE_KEY)).toBe('610')
  })

  it('clamps and settles when loading finishes with content shorter than saved scrollTop', () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
    window.localStorage.setItem(SIDEBAR_SCROLL_TOP_STORAGE_KEY, '800')
    const scroller = createMockScroller(400, 400)

    const { rerender } = render(
      <Harness
        contentElement={scroller.content}
        contentKey={0}
        inProject={false}
        isLoading={true}
        isSearching={false}
        scrollElement={scroller.element}
      />
    )

    scroller.setScrollHeight(620)
    rerender(
      <Harness
        contentElement={scroller.content}
        contentKey={5}
        inProject={false}
        isLoading={false}
        isSearching={false}
        scrollElement={scroller.element}
      />
    )
    act(() => ControlledResizeObserver.notifyAll())
    expect(scroller.element.scrollTop).toBe(220)

    act(() => {
      vi.advanceTimersByTime(500)
    })

    // Settled: further scrolling saves normally.
    scroller.element.scrollTop = 90
    fireEvent.scroll(scroller.element)
    act(() => flushRaf())
    expect(window.localStorage.getItem(SIDEBAR_SCROLL_TOP_STORAGE_KEY)).toBe('90')
  })

  it.each([
    { eventName: 'wheel', trigger: (el: HTMLElement) => fireEvent.wheel(el) },
    { eventName: 'touchstart', trigger: (el: HTMLElement) => fireEvent.touchStart(el) },
    { eventName: 'pointerdown', trigger: (el: HTMLElement) => fireEvent.pointerDown(el) },
    { eventName: 'keydown PageDown', trigger: (el: HTMLElement) => fireEvent.keyDown(el, { key: 'PageDown' }) }
  ])('cancels pending hydration restoration immediately on user $eventName', ({ trigger }) => {
    window.localStorage.setItem(SIDEBAR_SCROLL_TOP_STORAGE_KEY, '520')
    const scroller = createMockScroller(400, 500)

    const { rerender } = render(
      <Harness
        contentElement={scroller.content}
        contentKey={2}
        inProject={false}
        isLoading={true}
        isSearching={false}
        scrollElement={scroller.element}
      />
    )

    expect(scroller.element.scrollTop).toBe(100)

    // User takes control before hydration completes.
    trigger(scroller.element)
    scroller.element.scrollTop = 30
    fireEvent.scroll(scroller.element)
    act(() => flushRaf())
    expect(window.localStorage.getItem(SIDEBAR_SCROLL_TOP_STORAGE_KEY)).toBe('30')

    // Later content growth must not yank scrollTop back to 520.
    scroller.setScrollHeight(1400)
    rerender(
      <Harness
        contentElement={scroller.content}
        contentKey={30}
        inProject={false}
        isLoading={false}
        isSearching={false}
        scrollElement={scroller.element}
      />
    )
    act(() => ControlledResizeObserver.notifyAll())
    expect(scroller.element.scrollTop).toBe(30)
  })

  it('does not cancel pending restoration for typing keys inside an input', () => {
    window.localStorage.setItem(SIDEBAR_SCROLL_TOP_STORAGE_KEY, '520')
    const scroller = createMockScroller(400, 500)

    render(
      <Harness
        contentElement={scroller.content}
        contentKey={2}
        inProject={false}
        isLoading={true}
        isSearching={false}
        scrollElement={scroller.element}
      />
    )

    fireEvent.keyDown(scroller.input, { key: 'ArrowDown' })
    scroller.setScrollHeight(1400)
    act(() => ControlledResizeObserver.notifyAll())
    expect(scroller.element.scrollTop).toBe(520)
  })

  it('suspends saving during search, reveals search anchor, and restores pre-search scrollTop on clear', () => {
    const scroller = createMockScroller(400, 1400)
    const scrollIntoView = vi.fn()
    scroller.input.scrollIntoView = scrollIntoView

    const { rerender } = render(
      <Harness
        contentElement={scroller.content}
        contentKey={20}
        inProject={false}
        isLoading={false}
        isSearching={false}
        scrollElement={scroller.element}
        searchAnchorElement={scroller.input}
      />
    )

    scroller.element.scrollTop = 410
    fireEvent.scroll(scroller.element)
    act(() => flushRaf())
    expect(window.localStorage.getItem(SIDEBAR_SCROLL_TOP_STORAGE_KEY)).toBe('410')

    // Enter search.
    rerender(
      <Harness
        contentElement={scroller.content}
        contentKey={3}
        inProject={false}
        isLoading={false}
        isSearching={true}
        scrollElement={scroller.element}
        searchAnchorElement={scroller.input}
      />
    )
    expect(scrollIntoView).toHaveBeenCalledWith({ block: 'nearest' })

    // Scrolling during search must not overwrite stored overview scrollTop.
    scroller.element.scrollTop = 60
    fireEvent.scroll(scroller.element)
    act(() => flushRaf())
    expect(window.localStorage.getItem(SIDEBAR_SCROLL_TOP_STORAGE_KEY)).toBe('410')

    // Clear search -> restore pre-search scrollTop.
    rerender(
      <Harness
        contentElement={scroller.content}
        contentKey={20}
        inProject={false}
        isLoading={false}
        isSearching={false}
        scrollElement={scroller.element}
        searchAnchorElement={scroller.input}
      />
    )
    expect(scroller.element.scrollTop).toBe(410)
    expect(window.localStorage.getItem(SIDEBAR_SCROLL_TOP_STORAGE_KEY)).toBe('410')
  })

  it('remembers overview scrollTop and resets to 0 on project entry, then restores on exit', () => {
    const scroller = createMockScroller(400, 1400)

    const { rerender } = render(
      <Harness
        contentElement={scroller.content}
        contentKey={20}
        inProject={false}
        isLoading={false}
        isSearching={false}
        scrollElement={scroller.element}
      />
    )

    scroller.element.scrollTop = 360
    fireEvent.scroll(scroller.element)
    act(() => flushRaf())
    expect(window.localStorage.getItem(SIDEBAR_SCROLL_TOP_STORAGE_KEY)).toBe('360')

    // Enter project -> scroll resets to 0 without overwriting overview scrollTop.
    rerender(
      <Harness
        contentElement={scroller.content}
        contentKey={4}
        inProject={true}
        isLoading={false}
        isSearching={false}
        scrollElement={scroller.element}
      />
    )
    expect(scroller.element.scrollTop).toBe(0)
    expect(window.localStorage.getItem(SIDEBAR_SCROLL_TOP_STORAGE_KEY)).toBe('360')

    // Scrolling inside project must not overwrite overview scrollTop.
    scroller.element.scrollTop = 140
    fireEvent.scroll(scroller.element)
    act(() => flushRaf())
    expect(window.localStorage.getItem(SIDEBAR_SCROLL_TOP_STORAGE_KEY)).toBe('360')

    // Exit project -> restore overview scrollTop.
    rerender(
      <Harness
        contentElement={scroller.content}
        contentKey={20}
        inProject={false}
        isLoading={false}
        isSearching={false}
        scrollElement={scroller.element}
      />
    )
    expect(scroller.element.scrollTop).toBe(360)
  })
})
