import { AssistantRuntimeProvider, type ThreadMessage, useExternalStoreRuntime } from '@assistant-ui/react'
import { act, render } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import { PaneLifecycleContext, PaneVisibleContext } from '@/components/pane-shell/pane-visibility'
import { rescopeConnectionScopedStores } from '@/lib/connection-scoped'
import { setActiveProfile } from '@/store/profile'
import { notifyThreadEditClose, notifyThreadEditOpen, saveThreadScrollPosition } from '@/store/thread-scroll'

import { stubThreadEnvironment, stubThreadViewportSize } from '../test-utils'

import { TranscriptWindowProvider, type TranscriptWindowValue } from './transcript-window'

import { Thread } from '.'

const observers = new Set<{
  callback: ResizeObserverCallback
  targets: Set<Element>
}>()

class TargetedResizeObserver {
  readonly targets = new Set<Element>()

  constructor(public readonly callback: ResizeObserverCallback) {
    observers.add(this)
  }

  observe(target: Element) {
    this.targets.add(target)
  }

  unobserve(target: Element) {
    this.targets.delete(target)
  }

  disconnect() {
    this.targets.clear()
    observers.delete(this)
  }
}

stubThreadEnvironment()
vi.stubGlobal('ResizeObserver', TargetedResizeObserver)
stubThreadViewportSize()

const VIEWPORT_SLOT = 'aui_thread-viewport'
const CONTENT_SLOT = 'aui_thread-content'
const CLEARANCE_SLOT = 'aui_composer-clearance'

let viewportScrollHeight = 5000
let viewportClientHeight = 750
let clearanceHeight = 140

Object.defineProperty(HTMLElement.prototype, 'scrollHeight', {
  configurable: true,
  get() {
    return viewportScrollHeight
  }
})
Object.defineProperty(HTMLElement.prototype, 'clientHeight', {
  configurable: true,
  get() {
    if (this.getAttribute?.('data-slot') === CLEARANCE_SLOT) {
      return clearanceHeight
    }

    return viewportClientHeight
  }
})

beforeEach(() => {
  viewportScrollHeight = 5000
  viewportClientHeight = 750
  clearanceHeight = 140
  observers.clear()
  window.localStorage.clear()
  window.getSelection()?.removeAllRanges()
  setActiveProfile('default')
  rescopeConnectionScopedStores(null)
})

function viewportEl(container: HTMLElement): HTMLElement {
  const el = container.querySelector(`[data-slot="${VIEWPORT_SLOT}"]`) as HTMLElement | null
  expect(el).toBeTruthy()

  return el!
}

function deliverResizeForSlots(slots: string[], contentHeight = viewportScrollHeight) {
  const slotSet = new Set(slots)

  for (const observer of [...observers]) {
    const targets = [...observer.targets].filter(el => slotSet.has(el.getAttribute('data-slot') ?? ''))

    if (targets.length > 0) {
      observer.callback(
        targets.map(target => ({
          target,
          contentRect: {
            height: target.getAttribute('data-slot') === VIEWPORT_SLOT ? viewportClientHeight : contentHeight
          }
        })) as ResizeObserverEntry[],
        observer as unknown as ResizeObserver
      )
    }
  }
}

async function settleScroll(ticks = 5) {
  await act(async () => {
    for (let tick = 0; tick < ticks; tick += 1) {
      await new Promise<void>(resolve => window.setTimeout(resolve, 0))
    }
  })
}

async function waitMs(ms = 20) {
  await act(async () => {
    await new Promise<void>(resolve => window.setTimeout(resolve, ms))
  })
}

const createdAt = new Date('2026-08-01T00:00:00.000Z')

function sessionMessages(key: string, turns = 2): ThreadMessage[] {
  return Array.from({ length: turns }, (_, index) => [
    {
      id: `u-${key}-${index}`,
      role: 'user',
      content: [{ type: 'text', text: `message ${index} in ${key}` }],
      attachments: [],
      createdAt,
      metadata: { custom: {} }
    } as ThreadMessage,
    {
      id: `a-${key}-${index}`,
      role: 'assistant',
      content: [{ type: 'text', text: `response ${index} in ${key}` }],
      status: { type: 'complete', reason: 'stop' },
      createdAt,
      metadata: { unstable_state: null, unstable_annotations: [], unstable_data: [], steps: [], custom: {} }
    } as ThreadMessage
  ]).flat()
}

function ScrollHarness({
  isRunning = false,
  messages,
  sessionKey,
  window: transcriptWindow
}: {
  isRunning?: boolean
  messages: ThreadMessage[]
  sessionKey: string | null
  window?: TranscriptWindowValue
}) {
  const runtime = useExternalStoreRuntime<ThreadMessage>({
    isRunning,
    messages,
    onNew: async () => {}
  })

  return (
    <AssistantRuntimeProvider runtime={runtime}>
      <TranscriptWindowProvider value={transcriptWindow ?? { olderAvailable: false, expandWindow: () => {} }}>
        <Thread clampToComposer sessionKey={sessionKey} />
      </TranscriptWindowProvider>
    </AssistantRuntimeProvider>
  )
}

/** Simulate the browser clamping scrollTop when the viewport grows. */
function clampScrollTop(vp: HTMLElement): number {
  const max = Math.max(0, viewportScrollHeight - viewportClientHeight)
  const clamped = Math.min(vp.scrollTop, max)
  vp.scrollTop = clamped

  return clamped
}

describe('ThreadMessageList viewport resize pinning', () => {
  it.each([false, true])(
    'pins synchronously before paint when viewport shrinks while parked at bottom (isRunning=%s)',
    async isRunning => {
      const { container, unmount } = render(
        <ScrollHarness
          isRunning={isRunning}
          messages={sessionMessages(`shrink-${String(isRunning)}`)}
          sessionKey={`shrink-${String(isRunning)}`}
        />
      )

      const vp = viewportEl(container)

      await settleScroll(10)
      act(() => {
        deliverResizeForSlots([VIEWPORT_SLOT, CONTENT_SLOT])
        vp.dispatchEvent(new Event('scroll'))
      })
      await waitMs()
      expect(vp.scrollTop).toBeGreaterThanOrEqual(5000 - 750 - 1)
      expect(vp.dataset.following).toBe('true')

      // Freeze rAF to prove scrollTop updates synchronously in ResizeObserver before paint.
      const raf = vi.spyOn(globalThis, 'requestAnimationFrame').mockImplementation(() => 0)

      try {
        viewportClientHeight = 320
        act(() => deliverResizeForSlots([VIEWPORT_SLOT]))

        expect(vp.scrollTop).toBe(5000 - 320)
        expect(vp.dataset.following).toBe('true')
      } finally {
        raf.mockRestore()
        unmount()
      }
    }
  )

  it('keeps bottom pinned across a multi-step keyboard shrink animation when content is unchanged or slightly shrunk', async () => {
    const { container, unmount } = render(<ScrollHarness messages={sessionMessages('steps')} sessionKey="steps" />)
    const vp = viewportEl(container)

    await settleScroll(10)
    act(() => {
      deliverResizeForSlots([VIEWPORT_SLOT, CONTENT_SLOT])
      vp.dispatchEvent(new Event('scroll'))
    })
    await waitMs()
    expect(vp.scrollTop).toBeGreaterThanOrEqual(5000 - 750 - 1)

    const raf = vi.spyOn(globalThis, 'requestAnimationFrame').mockImplementation(() => 0)

    try {
      // Step 1: keyboard starts opening, content height unchanged.
      viewportClientHeight = 550
      act(() => deliverResizeForSlots([VIEWPORT_SLOT]))
      expect(vp.scrollTop).toBe(5000 - 550)
      expect(vp.dataset.following).toBe('true')

      // Step 2: keyboard crosses short-viewport threshold; clearance shrinks slightly while viewport shrinks further.
      viewportClientHeight = 320
      clearanceHeight = 100
      viewportScrollHeight = 4960
      act(() => deliverResizeForSlots([VIEWPORT_SLOT, CONTENT_SLOT], 4960))
      expect(vp.scrollTop).toBe(4960 - 320)
      expect(vp.dataset.following).toBe('true')
    } finally {
      raf.mockRestore()
      unmount()
    }
  })

  it('pins to new bottom when a short non-overflowing conversation overflows on viewport shrink', async () => {
    // min-h-full matches viewport height initially (scrollTop = 0), then drops to natural content height (500)
    // when viewport shrinks to 320.
    viewportClientHeight = 750
    viewportScrollHeight = 750

    const { container, unmount } = render(<ScrollHarness messages={sessionMessages('short', 1)} sessionKey="short" />)
    const vp = viewportEl(container)

    await settleScroll(10)
    act(() => {
      deliverResizeForSlots([VIEWPORT_SLOT, CONTENT_SLOT], 750)
      vp.dispatchEvent(new Event('scroll'))
    })
    await waitMs()
    expect(vp.scrollTop).toBe(0)
    expect(vp.dataset.following).toBe('true')

    const raf = vi.spyOn(globalThis, 'requestAnimationFrame').mockImplementation(() => 0)

    try {
      viewportClientHeight = 320
      viewportScrollHeight = 500
      act(() => deliverResizeForSlots([VIEWPORT_SLOT, CONTENT_SLOT], 500))

      expect(vp.scrollTop).toBe(500 - 320)
      expect(vp.dataset.following).toBe('true')
    } finally {
      raf.mockRestore()
      unmount()
    }
  })

  it.each(['scroll-before-ro', 'ro-before-scroll'] as const)(
    'keeps stick-to-bottom locked when viewport grows and clamps scrollTop (%s), so streaming growth and keyboard reopen stay pinned',
    async order => {
      // Start parked at bottom with keyboard open.
      viewportClientHeight = 320
      viewportScrollHeight = 5000

      const { container, unmount } = render(
        <ScrollHarness messages={sessionMessages(`grow-${order}`)} sessionKey={`grow-${order}`} />
      )

      const vp = viewportEl(container)

      await settleScroll(10)
      act(() => {
        deliverResizeForSlots([VIEWPORT_SLOT, CONTENT_SLOT], 5000)
        vp.dispatchEvent(new Event('scroll'))
      })
      await waitMs()
      expect(vp.scrollTop).toBeGreaterThanOrEqual(5000 - 320 - 1)
      expect(vp.dataset.following).toBe('true')

      // Keyboard closes: viewport grows 320 -> 750 and browser clamps scrollTop 4680 -> 4250.
      viewportClientHeight = 750
      const clampedTop = clampScrollTop(vp)
      expect(clampedTop).toBe(5000 - 750)

      act(() => {
        if (order === 'scroll-before-ro') {
          vp.dispatchEvent(new Event('scroll'))
          // Include a no-op content RO delivery (height unchanged) like width/scrollbar changes can emit.
          deliverResizeForSlots([CONTENT_SLOT, VIEWPORT_SLOT], 5000)
        } else {
          // Content height & width unchanged: only the viewport RO fires before the clamp scroll event.
          deliverResizeForSlots([VIEWPORT_SLOT], 5000)
          vp.dispatchEvent(new Event('scroll'))
        }
      })

      // Wait past use-stick-to-bottom's 1ms handleScroll timeout.
      await waitMs(30)
      expect(vp.dataset.following).toBe('true')

      // Subsequent idle content growth must STILL be followed by use-stick-to-bottom
      // (proving handleScroll did not silently set escapedFromLock=true / isAtBottom=false).
      viewportScrollHeight = 5300
      act(() => deliverResizeForSlots([CONTENT_SLOT], 5300))
      await settleScroll(10)
      await waitMs(20)
      expect(vp.scrollTop).toBeGreaterThanOrEqual(5300 - 750 - 1)
      expect(vp.dataset.following).toBe('true')

      // Sync scroll event from programmatic follow, then reopen keyboard: must stay pinned.
      act(() => vp.dispatchEvent(new Event('scroll')))
      await waitMs()

      viewportClientHeight = 320
      act(() => deliverResizeForSlots([VIEWPORT_SLOT], 5300))
      expect(vp.scrollTop).toBe(5300 - 320)
      expect(vp.dataset.following).toBe('true')

      // A genuine user scroll-up afterward must still escape lock cleanly.
      act(() => {
        vp.scrollTop = 3000
        vp.dispatchEvent(new Event('scroll'))
      })
      await waitMs(30)
      expect(vp.dataset.following).toBe('false')

      unmount()
    }
  )

  it('does not yank a scrolled-up reader when viewport shrinks or grows', async () => {
    saveThreadScrollPosition('scrolled-up', { fromBottom: 800, kind: 'offset' })

    const { container, unmount } = render(
      <ScrollHarness messages={sessionMessages('scrolled-up')} sessionKey="scrolled-up" />
    )

    const vp = viewportEl(container)

    await settleScroll(10)
    const readingTop = 5000 - 750 - 800
    expect(vp.scrollTop).toBe(readingTop)

    act(() => {
      deliverResizeForSlots([VIEWPORT_SLOT, CONTENT_SLOT], 5000)
      vp.dispatchEvent(new Event('scroll'))
    })
    await waitMs()

    // Keyboard opens: scrolled-up reader must stay put.
    viewportClientHeight = 320
    act(() => deliverResizeForSlots([VIEWPORT_SLOT], 5000))
    expect(vp.scrollTop).toBe(readingTop)

    // Keyboard closes: scrolled-up reader still stays put.
    viewportClientHeight = 750
    act(() => deliverResizeForSlots([VIEWPORT_SLOT], 5000))
    expect(vp.scrollTop).toBe(readingTop)

    unmount()
  })

  it('still pins to bottom when a stale scroll event fires after viewport shrink before ResizeObserver', async () => {
    const { container, unmount } = render(
      <ScrollHarness messages={sessionMessages('stale-scroll')} sessionKey="stale-scroll" />
    )

    const vp = viewportEl(container)

    await settleScroll(10)
    act(() => {
      deliverResizeForSlots([VIEWPORT_SLOT, CONTENT_SLOT], 5000)
      vp.dispatchEvent(new Event('scroll'))
    })
    await waitMs()
    expect(vp.scrollTop).toBeGreaterThanOrEqual(5000 - 750 - 1)

    // Viewport shrinks, and a queued scroll event at the pre-shrink scrollTop fires before ResizeObserver.
    viewportClientHeight = 320
    act(() => {
      vp.dispatchEvent(new Event('scroll'))
      deliverResizeForSlots([VIEWPORT_SLOT], 5000)
    })

    expect(vp.scrollTop).toBe(5000 - 320)
    expect(vp.dataset.following).toBe('true')

    unmount()
  })

  it('does not re-lock an escaped scrolled-up reader when viewport grow clamps scrollTop to the bottom', async () => {
    viewportClientHeight = 320
    viewportScrollHeight = 5000

    const { container, unmount } = render(
      <ScrollHarness messages={sessionMessages('escaped-clamp')} sessionKey="escaped-clamp" />
    )

    const vp = viewportEl(container)

    await settleScroll(10)
    act(() => {
      deliverResizeForSlots([VIEWPORT_SLOT, CONTENT_SLOT], 5000)
      vp.dispatchEvent(new Event('scroll'))
    })
    await waitMs()

    // Reader scrolls up 200px off bottom while keyboard is open.
    act(() => {
      vp.dispatchEvent(new WheelEvent('wheel', { bubbles: true, deltaY: -200 }))
      vp.scrollTop = 5000 - 320 - 200
      vp.dispatchEvent(new Event('scroll'))
    })
    await waitMs(30)
    expect(vp.dataset.following).toBe('false')

    // Keyboard closes: viewport grows to 750, clamping scrollTop 4480 -> 4250.
    viewportClientHeight = 750
    clampScrollTop(vp)
    act(() => {
      vp.dispatchEvent(new Event('scroll'))
      deliverResizeForSlots([VIEWPORT_SLOT], 5000)
    })
    await waitMs(30)

    // Subsequent idle content growth must NOT auto-follow because the reader was escaped before close.
    const beforeGrowth = vp.scrollTop
    viewportScrollHeight = 5400
    act(() => deliverResizeForSlots([CONTENT_SLOT], 5400))
    await settleScroll(10)
    await waitMs(20)
    expect(vp.scrollTop).toBe(beforeGrowth)

    unmount()
  })

  it('does not yank when inline edit is active (data-editing="true")', async () => {
    const { container, unmount } = render(<ScrollHarness messages={sessionMessages('editing')} sessionKey="editing" />)
    const vp = viewportEl(container)

    await settleScroll(10)
    const initialTop = vp.scrollTop
    expect(initialTop).toBe(5000 - 750)

    act(() => notifyThreadEditOpen())
    expect(vp.getAttribute('data-editing')).toBe('true')

    viewportClientHeight = 320
    act(() => deliverResizeForSlots([VIEWPORT_SLOT], 5000))
    expect(vp.scrollTop).toBe(initialTop)

    act(() => notifyThreadEditClose())
    unmount()
  })

  it('does not yank while a non-collapsed text selection exists inside the transcript', async () => {
    const { container, unmount } = render(<ScrollHarness messages={sessionMessages('select')} sessionKey="select" />)
    const vp = viewportEl(container)

    await settleScroll(10)
    const initialTop = vp.scrollTop
    expect(initialTop).toBe(5000 - 750)

    const textHolder = vp.querySelector('[data-slot="aui_thread-content"]')!
    const range = vp.ownerDocument.createRange()
    range.selectNodeContents(textHolder)
    const selection = window.getSelection()!
    selection.removeAllRanges()
    selection.addRange(range)
    expect(selection.isCollapsed).toBe(false)

    viewportClientHeight = 320
    act(() => deliverResizeForSlots([VIEWPORT_SLOT], 5000))
    expect(vp.scrollTop).toBe(initialTop)

    selection.removeAllRanges()
    unmount()
  })

  it('does not disrupt an unsettled offset restore when viewport shrinks', async () => {
    const pendingHistory = { olderAvailable: true, expandWindow: () => new Promise<boolean>(() => {}) }
    saveThreadScrollPosition('unsettled', { fromBottom: 800, kind: 'offset' })
    viewportClientHeight = 750
    viewportScrollHeight = 750

    const { container, rerender, unmount } = render(
      <ScrollHarness messages={[]} sessionKey="unsettled" window={pendingHistory} />
    )

    const vp = viewportEl(container)
    await settleScroll(5)

    // Transcript arrives shorter than clientHeight + fromBottom: restore exits clamped (loadSettled stays false).
    viewportScrollHeight = 1000
    rerender(
      <ScrollHarness messages={sessionMessages('unsettled', 1)} sessionKey="unsettled" window={pendingHistory} />
    )
    await settleScroll(20)
    expect(vp.scrollTop).toBe(0)

    // Even if scrollHeight <= clientHeight so fromBottom === 0, viewport shrink must NOT yank to bottom.
    viewportScrollHeight = 750
    act(() => deliverResizeForSlots([VIEWPORT_SLOT, CONTENT_SLOT], 750))
    viewportClientHeight = 320
    act(() => deliverResizeForSlots([VIEWPORT_SLOT], 750))
    expect(vp.scrollTop).toBe(0)

    // Once taller transcript arrives, the parked offset still restores properly at the current viewport height.
    viewportScrollHeight = 2000
    rerender(
      <ScrollHarness messages={sessionMessages('unsettled', 3)} sessionKey="unsettled" window={pendingHistory} />
    )
    await settleScroll(10)
    expect(vp.scrollTop).toBe(2000 - 320 - 800)

    unmount()
  })

  it('ignores viewport resize while the pane is hidden (!paneVisible)', async () => {
    const messages = sessionMessages('hidden')

    const pane = (visible: boolean) => (
      <PaneVisibleContext.Provider value={visible}>
        <PaneLifecycleContext.Provider value={visible ? 'visible' : 'hot-hidden'}>
          <ScrollHarness messages={messages} sessionKey="hidden" />
        </PaneLifecycleContext.Provider>
      </PaneVisibleContext.Provider>
    )

    const { container, rerender, unmount } = render(pane(true))
    const vp = viewportEl(container)
    await settleScroll(10)
    const initialTop = vp.scrollTop
    expect(initialTop).toBe(5000 - 750)

    rerender(pane(false))
    await settleScroll(5)

    viewportClientHeight = 320
    act(() => deliverResizeForSlots([VIEWPORT_SLOT], 5000))
    expect(vp.scrollTop).toBe(initialTop)

    unmount()
  })

  it('keeps stick-to-bottom locked across rapid multi-step viewport grow within 1ms', async () => {
    viewportClientHeight = 320
    viewportScrollHeight = 5000

    const { container, unmount } = render(
      <ScrollHarness messages={sessionMessages('rapid-grow')} sessionKey="rapid-grow" />
    )

    const vp = viewportEl(container)

    await settleScroll(10)
    act(() => {
      deliverResizeForSlots([VIEWPORT_SLOT, CONTENT_SLOT], 5000)
      vp.dispatchEvent(new Event('scroll'))
    })
    await waitMs()
    expect(vp.scrollTop).toBeGreaterThanOrEqual(5000 - 320 - 1)
    expect(vp.dataset.following).toBe('true')

    // Two rapid keyboard-dismiss grow steps arriving within 1ms (same tick).
    act(() => {
      viewportClientHeight = 520
      clampScrollTop(vp)
      vp.dispatchEvent(new Event('scroll'))

      viewportClientHeight = 750
      clampScrollTop(vp)
      vp.dispatchEvent(new Event('scroll'))
      deliverResizeForSlots([VIEWPORT_SLOT], 5000)
    })

    await waitMs(30)
    expect(vp.dataset.following).toBe('true')

    // Subsequent content growth must still follow the bottom.
    viewportScrollHeight = 5300
    act(() => deliverResizeForSlots([CONTENT_SLOT], 5300))
    await settleScroll(10)
    await waitMs(20)
    expect(vp.scrollTop).toBeGreaterThanOrEqual(5300 - 750 - 1)
    expect(vp.dataset.following).toBe('true')

    unmount()
  })

  it('escapes stick-to-bottom when a user scroll-up coalesces immediately after a forward viewport-shrink pin', async () => {
    const { container, unmount } = render(
      <ScrollHarness messages={sessionMessages('coalesced-up')} sessionKey="coalesced-up" />
    )

    const vp = viewportEl(container)

    await settleScroll(10)
    act(() => {
      deliverResizeForSlots([VIEWPORT_SLOT, CONTENT_SLOT], 5000)
      vp.dispatchEvent(new Event('scroll'))
    })
    await waitMs()
    const preShrinkTop = vp.scrollTop
    expect(preShrinkTop).toBeGreaterThanOrEqual(5000 - 750 - 1)
    expect(vp.dataset.following).toBe('true')

    // Keyboard opens -> forward shrink pin advances scrollTop (4250 -> 4680).
    // Before the programmatic scroll event delivers, the user scrolls up to 4430 (> preShrinkTop, 250px off bottom).
    viewportClientHeight = 320
    act(() => {
      deliverResizeForSlots([VIEWPORT_SLOT], 5000)
      expect(vp.scrollTop).toBe(5000 - 320)

      vp.scrollTop = 5000 - 320 - 250
      vp.dispatchEvent(new Event('scroll'))
    })

    await waitMs(30)
    expect(vp.dataset.following).toBe('false')

    // Subsequent content append must NOT yank the scrolled-up user back to the bottom.
    viewportScrollHeight = 5300
    act(() => deliverResizeForSlots([CONTENT_SLOT], 5300))
    await settleScroll(10)
    await waitMs(20)
    expect(vp.scrollTop).toBe(5000 - 320 - 250)
    expect(vp.dataset.following).toBe('false')

    unmount()
  })

  it('does not let pendingGrowShield suppress a genuine user scroll-up before same-frame no-op content RO', async () => {
    viewportClientHeight = 320
    viewportScrollHeight = 5000

    const { container, unmount } = render(
      <ScrollHarness messages={sessionMessages('grow-then-up')} sessionKey="grow-then-up" />
    )

    const vp = viewportEl(container)

    await settleScroll(10)
    act(() => {
      deliverResizeForSlots([VIEWPORT_SLOT, CONTENT_SLOT], 5000)
      vp.dispatchEvent(new Event('scroll'))
    })
    await waitMs()
    expect(vp.scrollTop).toBeGreaterThanOrEqual(5000 - 320 - 1)
    expect(vp.dataset.following).toBe('true')

    // Keyboard closes (grow clamp scroll fires first), then user immediately scrolls up off bottom
    // before the same-frame no-op content + viewport ResizeObserver fires.
    viewportClientHeight = 750
    const clampedTop = clampScrollTop(vp)
    expect(clampedTop).toBe(5000 - 750)

    const userScrollTop = 5000 - 750 - 650
    act(() => {
      vp.dispatchEvent(new Event('scroll'))

      vp.scrollTop = userScrollTop
      vp.dispatchEvent(new Event('scroll'))

      deliverResizeForSlots([CONTENT_SLOT, VIEWPORT_SLOT], 5000)
    })

    await waitMs(30)
    expect(vp.dataset.following).toBe('false')

    // Subsequent content append must NOT yank the user back to bottom.
    viewportScrollHeight = 5300
    act(() => deliverResizeForSlots([CONTENT_SLOT], 5300))
    await settleScroll(10)
    await waitMs(20)
    expect(vp.scrollTop).toBe(userScrollTop)
    expect(vp.dataset.following).toBe('false')

    unmount()
  })
})
