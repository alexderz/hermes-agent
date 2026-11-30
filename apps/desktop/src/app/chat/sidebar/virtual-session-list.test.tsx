import { act, cleanup, render } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import type { SessionInfo } from '@/hermes'
import type { SidebarListRow } from '@/lib/session-date-groups'
import { $sessionListDensity } from '@/store/session-list-density'

import { SESSION_CARD_ROW_ESTIMATE_PX, sessionRowEstimate } from './session-row-details'
import { VirtualSessionList } from './virtual-session-list'

// The virtualizer is mocked with a STABLE instance (the real hook returns
// one), so the component's measure() effect fires exactly when its deps
// change — which is the behavior under test: `card` must invalidate cached
// measurements, or toggling Inbox style leaves the previous mode's row
// heights in place (#88473).
const measureSpy = vi.fn()
let estimateSize: (index: number) => number = () => 0

let lastOptions: {
  estimateSize: (index: number) => number
  getScrollElement?: () => HTMLElement | null
  scrollMargin?: number
} = { estimateSize: () => 0 }

let mockVirtualItems: Array<{ index: number; start: number }> = []

const stableVirtualizer = {
  measure: (...args: []) => measureSpy(...args),
  getVirtualItems: () => mockVirtualItems,
  getTotalSize: () => 240,
  measureElement: vi.fn(),
  options: { scrollMargin: 0 }
}

vi.mock('@tanstack/react-virtual', () => ({
  useVirtualizer: (options: {
    estimateSize: (index: number) => number
    getScrollElement?: () => HTMLElement | null
    scrollMargin?: number
  }) => {
    estimateSize = options.estimateSize
    lastOptions = options
    stableVirtualizer.options = { scrollMargin: options.scrollMargin ?? 0 }

    return stableVirtualizer
  }
}))

vi.mock('./chrome', () => ({ SidebarDateDivider: () => null }))
vi.mock('./session-row', () => ({ SidebarSessionRow: () => null }))

vi.mock('@/i18n', () => ({
  useI18n: () => ({ t: { sidebar: { dateDivider: {} } } })
}))

const session = (id: string) =>
  ({ archived: false, id, last_active: 0, profile: 'default', started_at: 0 }) as unknown as SessionInfo

const rows: SidebarListRow[] = [
  { key: 'today', kind: 'divider', label: 'Today' },
  { entry: { session: session('s1') }, kind: 'session' },
  { entry: { session: session('s2') }, kind: 'session' }
]

const defaultProps = {
  activeSessionId: null,
  onDeleteSession: () => {},
  onResumeSession: () => {},
  onArchiveSession: () => {},
  onTogglePin: () => {},
  onToggleUnread: () => {},
  pinned: false,
  rows,
  sortable: false
}

function renderList(props: Partial<Parameters<typeof VirtualSessionList>[0]> = {}) {
  return render(<VirtualSessionList {...defaultProps} {...props} />)
}

describe('VirtualSessionList row measurement', () => {
  beforeEach(() => {
    measureSpy.mockClear()
    mockVirtualItems = []
    $sessionListDensity.set('compact')
  })

  afterEach(() => {
    cleanup()
  })

  it('re-measures when the density changes', () => {
    const { rerender } = renderList()

    const afterMount = measureSpy.mock.calls.length

    $sessionListDensity.set('detailed')
    rerender(<VirtualSessionList {...defaultProps} />)

    expect(measureSpy.mock.calls.length).toBeGreaterThan(afterMount)
  })

  it('re-measures when Inbox card mode toggles — stale compact measurements must not survive the switch (#88473)', () => {
    const { rerender } = renderList()

    const afterMount = measureSpy.mock.calls.length

    rerender(<VirtualSessionList {...defaultProps} card />)

    expect(measureSpy.mock.calls.length).toBeGreaterThan(afterMount)
  })

  it('routes the estimate by row kind and mode', () => {
    const { rerender } = renderList()

    // Dividers keep their own fixed estimate in every mode.
    expect(estimateSize(0)).toBe(28)
    expect(estimateSize(1)).toBe(sessionRowEstimate('compact'))

    rerender(<VirtualSessionList {...defaultProps} card />)

    expect(estimateSize(0)).toBe(28)
    expect(estimateSize(1)).toBe(SESSION_CARD_ROW_ESTIMATE_PX)
  })

  it('estimates a card at or above the tallest four-line card stack (#88473)', () => {
    // A full Inbox card renders four text lines (header, title, preview,
    // model/size) where the tallest inline density renders three — plus the
    // card's own padding, and one more title line when the title wraps on a
    // narrow sidebar. The estimate must cover that worst case: undersized
    // estimates paint rows over their neighbours on cold start, before
    // self-measurement can correct them.
    const onePreviewLine = 13.5
    const oneTitleLine = 17.6

    expect(SESSION_CARD_ROW_ESTIMATE_PX).toBeGreaterThanOrEqual(
      sessionRowEstimate('detailed') + onePreviewLine + oneTitleLine
    )
  })

  it('keeps an internal overflow-y-auto scroller when scrollElement is omitted', () => {
    const { container } = renderList()
    const scroller = container.firstElementChild as HTMLElement

    expect(scroller.className).toContain('overflow-y-auto')
    expect(lastOptions.getScrollElement?.()).toBe(scroller)
    expect(lastOptions.scrollMargin ?? 0).toBe(0)
  })

  it('shares an external scrollElement with dynamic scrollMargin and translates rows relative to scrollMargin without a nested scroller', () => {
    const originalResizeObserver = globalThis.ResizeObserver
    const observers: Array<{ callback: ResizeObserverCallback; targets: Set<Element> }> = []

    globalThis.ResizeObserver = class {
      private entry: { callback: ResizeObserverCallback; targets: Set<Element> }

      constructor(callback: ResizeObserverCallback) {
        this.entry = { callback, targets: new Set() }
        observers.push(this.entry)
      }

      observe(target: Element) {
        this.entry.targets.add(target)
      }

      unobserve(target: Element) {
        this.entry.targets.delete(target)
      }

      disconnect() {
        this.entry.targets.clear()
      }
    } as unknown as typeof ResizeObserver

    try {
      const outerScroll = window.document.createElement('div')
      const contentWrap = window.document.createElement('div')
      const siblingAbove = window.document.createElement('div')
      const listHost = window.document.createElement('div')
      contentWrap.appendChild(siblingAbove)
      contentWrap.appendChild(listHost)
      outerScroll.appendChild(contentWrap)
      window.document.body.appendChild(outerScroll)

      let siblingHeight = 280
      let scrollTop = 100
      Object.defineProperty(outerScroll, 'scrollTop', {
        configurable: true,
        get: () => scrollTop
      })
      outerScroll.getBoundingClientRect = () => ({ top: 44 }) as DOMRect

      // Simulate a virtual item whose start includes scrollMargin.
      mockVirtualItems = [
        { index: 0, start: 280 },
        { index: 1, start: 308 }
      ]

      const originalGetBoundingClientRect = HTMLElement.prototype.getBoundingClientRect

      const rectSpy = vi.spyOn(HTMLElement.prototype, 'getBoundingClientRect').mockImplementation(function (
        this: HTMLElement
      ) {
        if (this === outerScroll) {
          return { top: 44 } as DOMRect
        }

        if (this.parentElement === listHost) {
          return { top: 44 + siblingHeight - scrollTop } as DOMRect
        }

        return originalGetBoundingClientRect.call(this)
      })

      try {
        const { container } = render(<VirtualSessionList {...defaultProps} scrollElement={outerScroll} />, {
          container: listHost
        })

        expect(lastOptions.getScrollElement?.()).toBe(outerScroll)
        expect(container.querySelector('.overflow-y-auto')).toBeNull()
        expect((container.firstElementChild as HTMLElement).className).not.toContain('overflow-y-auto')
        expect(lastOptions.scrollMargin).toBe(280)

        const firstRow = container.querySelector<HTMLElement>('[data-index="0"]')!
        const secondRow = container.querySelector<HTMLElement>('[data-index="1"]')!
        expect(firstRow.style.transform).toBe('translateY(0px)')
        expect(secondRow.style.transform).toBe('translateY(28px)')

        // When preceding sibling collapses from 280px to 120px, ResizeObserver updates scrollMargin.
        siblingHeight = 120
        mockVirtualItems = [
          { index: 0, start: 120 },
          { index: 1, start: 148 }
        ]
        act(() => {
          for (const obs of observers) {
            obs.callback([], {} as ResizeObserver)
          }
        })

        expect(lastOptions.scrollMargin).toBe(120)
        expect(container.querySelector<HTMLElement>('[data-index="0"]')!.style.transform).toBe('translateY(0px)')
        expect(container.querySelector<HTMLElement>('[data-index="1"]')!.style.transform).toBe('translateY(28px)')
      } finally {
        rectSpy.mockRestore()
        outerScroll.remove()
      }
    } finally {
      globalThis.ResizeObserver = originalResizeObserver
    }
  })
})
