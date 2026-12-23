// @vitest-environment jsdom
import { act, renderHook } from '@testing-library/react'
import { describe, expect, it, vi } from 'vitest'

import { requestThreadPageScroll } from '@/store/thread-scroll'

import { useNewerPagePin, useTranscriptEdgePaging } from './use-transcript-edge-paging'

interface PinProps {
  budgetCut: number
  groupKeys: string[]
  groups: { weight: number }[]
}

const pinWindow = (count: number, newestWeight = 10): PinProps => {
  const groups = Array.from({ length: count }, (_, index) => ({ weight: index === count - 1 ? newestWeight : 10 }))

  return { budgetCut: 2, groupKeys: groups.map((_, index) => `g${index}`), groups }
}

describe('useNewerPagePin', () => {
  it('grows a Show earlier page from the held rows, leaving out the newest group as a full-page cut does', () => {
    const grown = (newestWeight: number) => {
      const { rerender, result } = renderHook(
        (props: PinProps) => useNewerPagePin({ ...props, holding: true, sessionKey: 's' }),
        { initialProps: pinWindow(6) }
      )

      // A newer page is requested with g2 first mounted, then lands heavy enough to move the budget's cut to g7.
      act(() => result.current.pinFirstMountedRow())
      rerender({ ...pinWindow(10, newestWeight), budgetCut: 7 })
      expect(result.current.hiddenCount).toBe(2)

      return result.current.growBudget(50, 100)
    }

    // g2..g8 hold 70 units; one page adds 100 to that, whatever the newest group weighs.
    expect(grown(10)).toBe(170)
    expect(grown(1000)).toBe(170)
  })

  it('grows a Show earlier page past mounted weight on live chats when MIN_VISIBLE_GROUPS outweighs renderBudget (HADESK-883)', () => {
    // 12 heavy turns of 400 weight each: MIN_VISIBLE_GROUPS=8 leaves budgetCut=4 (4 hidden, 7 budgeted mounted = 2800).
    const groups = Array.from({ length: 12 }, () => ({ weight: 400 }))
    const groupKeys = groups.map((_, index) => `g${index}`)
    const { result } = renderHook(() =>
      useNewerPagePin({ budgetCut: 4, groupKeys, groups, holding: false, sessionKey: 'live' })
    )

    expect(result.current.hiddenCount).toBe(4)
    // Growing from budget=600 by one 600-unit page must clear the 2800 mounted weight so at least one hidden turn reveals.
    expect(result.current.growBudget(600, 600)).toBe(3400)
  })

  it('grows a Show earlier page past mounted weight even when hiddenCount is 0 so window/REST prepends paint immediately (HADESK-883)', () => {
    // 8 heavy turns of 250 weight each: hiddenCount=0, 7 budgeted mounted = 1750 > 600 + 600.
    const groups = Array.from({ length: 8 }, () => ({ weight: 250 }))
    const groupKeys = groups.map((_, index) => `g${index}`)
    const { result } = renderHook(() =>
      useNewerPagePin({ budgetCut: 0, groupKeys, groups, holding: false, sessionKey: 'live-window' })
    )

    expect(result.current.hiddenCount).toBe(0)
    // Growing for a 'window' expand must clear the 1750 mounted weight so newly prepended turns paint immediately.
    expect(result.current.growBudget(600, 600)).toBe(2350)
  })

  it('does not allocate or re-render when pinning the row that is already pinned', () => {
    let renders = 0
    const { result } = renderHook(
      (props: PinProps) => {
        renders += 1

        return useNewerPagePin({ ...props, holding: true, sessionKey: 's' })
      },
      { initialProps: pinWindow(6) }
    )

    act(() => result.current.pinFirstMountedRow())
    const afterPin = renders
    act(() => result.current.pinFirstMountedRow())

    expect(renders).toBe(afterPin)
  })

  it('clears a pin when the window stops holding so a later hold does not restore it', () => {
    const base = pinWindow(6)
    const { rerender, result } = renderHook(
      ({ budgetCut, holding }: { budgetCut: number; holding: boolean }) =>
        useNewerPagePin({ ...base, budgetCut, holding, sessionKey: 's' }),
      { initialProps: { budgetCut: 2, holding: true } }
    )

    act(() => result.current.pinFirstMountedRow())
    rerender({ budgetCut: 2, holding: false })
    rerender({ budgetCut: 5, holding: true })

    expect(result.current.hiddenCount).toBe(5)
  })
})

describe('useTranscriptEdgePaging', () => {
  it('PageDown and wheel resume only detached readers at the device-pixel end', () => {
    const el = document.createElement('div')
    Object.defineProperties(el, { scrollHeight: { value: 1000 }, clientHeight: { value: 500 } })
    const requestToLatest = vi.fn()
    const stopScroll = vi.fn()
    const { rerender, unmount } = renderHook(
      (isAtBottom: boolean) => useTranscriptEdgePaging({
        cancelRestoreRef: { current: null },
        expandNewerWindow: vi.fn(),
        hiddenCount: 0,
        isAtBottom,
        isHistorical: false,
        loadSettledRef: { current: true },
        newerAvailable: false,
        olderAvailable: false,
        onNewerRequested: vi.fn(),
        paneVisible: true,
        restoreFromBottomRef: { current: null },
        requestToLatest,
        scrollRef: { current: el },
        sessionKey: 'scaled',
        showEarlier: vi.fn(),
        stopScroll
      }),
      { initialProps: false }
    )
    try {
      for (const [scale, gap] of [[1, 1], [2, 1], [1.25, 1.5], [0.8, 2]] as const) {
        vi.stubGlobal('devicePixelRatio', scale)
        rerender(false)
        el.scrollTop = 500 - gap
        requestToLatest.mockClear()
        requestThreadPageScroll(1, 'scaled')
        el.dispatchEvent(new WheelEvent('wheel', { deltaY: 100 }))
        expect(requestToLatest).toHaveBeenCalledTimes(2)
        rerender(true)
        requestThreadPageScroll(1, 'scaled')
        expect(requestToLatest).toHaveBeenCalledTimes(2)
        expect(el.scrollTop).toBe(500 - gap)
        expect(stopScroll).not.toHaveBeenCalled()
      }
    } finally {
      unmount()
      vi.unstubAllGlobals()
    }
  })

  it('pages newer when the first scroll after an effect re-run reaches the historical bottom', () => {
    const rafSpy = vi.spyOn(window, 'requestAnimationFrame').mockReturnValue(1)

    try {
      const el = globalThis.document.createElement('div')
      el.scrollTop = 200
      Object.defineProperty(el, 'scrollHeight', { value: 1000, configurable: true })
      Object.defineProperty(el, 'clientHeight', { value: 500, configurable: true })
      const expandNewerWindow = vi.fn().mockResolvedValue(true)
      const scrollRef = { current: el }
      const loadSettledRef = { current: true }
      const restoreFromBottomRef = { current: null as number | null }
      const cancelRestoreRef = { current: null as (() => void) | null }
      const { rerender } = renderHook(
        ({ hiddenCount }: { hiddenCount: number }) =>
          useTranscriptEdgePaging({
            cancelRestoreRef,
            expandNewerWindow,
            hiddenCount,
            isAtBottom: false,
            isHistorical: true,
            loadSettledRef,
            newerAvailable: true,
            olderAvailable: true,
            onNewerRequested: vi.fn(),
            paneVisible: true,
            restoreFromBottomRef,
            requestToLatest: vi.fn(),
            scrollRef,
            sessionKey: 's',
            showEarlier: vi.fn(),
            stopScroll: vi.fn()
          }),
        { initialProps: { hiddenCount: 5 } }
      )

      rerender({ hiddenCount: 4 })
      el.scrollTop = 500
      act(() => {
        el.dispatchEvent(new Event('scroll'))
      })
      expect(expandNewerWindow).toHaveBeenCalledTimes(1)
    } finally {
      rafSpy.mockRestore()
    }
  })

  it('still pages earlier on a jump to the top right after an effect re-run drops the baseline', () => {
    const rafs: FrameRequestCallback[] = []
    const rafSpy = vi.spyOn(window, 'requestAnimationFrame').mockImplementation(cb => {
      rafs.push(cb)

      return rafs.length
    })

    try {
      const el = document.createElement('div')
      let top = 500
      Object.defineProperty(el, 'scrollTop', {
        get: () => top,
        set: v => {
          top = v
        },
        configurable: true
      })
      Object.defineProperty(el, 'scrollHeight', { value: 1000, configurable: true })
      Object.defineProperty(el, 'clientHeight', { value: 500, configurable: true })

      const showEarlier = vi.fn()
      const scrollRef = { current: el }
      const loadSettledRef = { current: true }
      const restoreFromBottomRef = { current: null as number | null }
      const cancelRestoreRef = { current: null as (() => void) | null }

      const { rerender } = renderHook(
        ({ isAtBottom }: { isAtBottom: boolean }) =>
          useTranscriptEdgePaging({
            cancelRestoreRef,
            expandNewerWindow: vi.fn(),
            hiddenCount: 5,
            isAtBottom,
            isHistorical: false,
            loadSettledRef,
            newerAvailable: false,
            olderAvailable: true,
            onNewerRequested: vi.fn(),
            paneVisible: true,
            restoreFromBottomRef,
            requestToLatest: vi.fn(),
            scrollRef,
            sessionKey: 's',
            showEarlier,
            stopScroll: vi.fn()
          }),
        { initialProps: { isAtBottom: true } }
      )

      act(() => {
        while (rafs.length > 0) {
          rafs.shift()!(16)
        }
      })

      rerender({ isAtBottom: false })

      top = 0
      act(() => {
        el.dispatchEvent(new Event('scroll'))
      })

      expect(showEarlier).toHaveBeenCalledTimes(1)
    } finally {
      rafSpy.mockRestore()
    }
  })

  it('does not read scrollHeight or clientHeight for passive downward scrolls in a live chat', () => {
    const rafSpy = vi.spyOn(window, 'requestAnimationFrame').mockReturnValue(1)

    try {
      const el = document.createElement('div')
      let top = 100
      Object.defineProperty(el, 'scrollTop', {
        configurable: true,
        get: () => top,
        set: value => {
          top = value
        }
      })
      let geometryReads = 0
      Object.defineProperty(el, 'scrollHeight', {
        configurable: true,
        get: () => {
          geometryReads += 1

          return 1000
        }
      })
      Object.defineProperty(el, 'clientHeight', {
        configurable: true,
        get: () => {
          geometryReads += 1

          return 500
        }
      })
      const scrollRef = { current: el }

      renderHook(() =>
        useTranscriptEdgePaging({
          cancelRestoreRef: { current: null },
          expandNewerWindow: vi.fn(),
          hiddenCount: 0,
          isAtBottom: false,
          isHistorical: false,
          loadSettledRef: { current: true },
          newerAvailable: false,
          olderAvailable: true,
          onNewerRequested: vi.fn(),
          paneVisible: true,
          requestToLatest: vi.fn(),
          restoreFromBottomRef: { current: null },
          scrollRef,
          sessionKey: 's',
          showEarlier: vi.fn(),
          stopScroll: vi.fn()
        })
      )

      // First scroll seeds the baseline; the next downward scroll is a plain
      // passive tick that has no newer page to read geometry for.
      el.dispatchEvent(new Event('scroll'))
      geometryReads = 0
      top = 200
      act(() => {
        el.dispatchEvent(new Event('scroll'))
      })

      expect(geometryReads).toBe(0)
    } finally {
      rafSpy.mockRestore()
    }
  })

  it('still resumes follow on a deliberate downward wheel at the live end', () => {
    const el = document.createElement('div')
    let top = 500
    Object.defineProperty(el, 'scrollTop', {
      configurable: true,
      get: () => top,
      set: value => {
        top = value
      }
    })
    Object.defineProperty(el, 'scrollHeight', { configurable: true, get: () => 1000 })
    Object.defineProperty(el, 'clientHeight', { configurable: true, get: () => 500 })
    const requestToLatest = vi.fn()

    renderHook(() =>
      useTranscriptEdgePaging({
        cancelRestoreRef: { current: null },
        expandNewerWindow: vi.fn(),
        hiddenCount: 0,
        isAtBottom: false,
        isHistorical: false,
        loadSettledRef: { current: true },
        newerAvailable: false,
        olderAvailable: true,
        onNewerRequested: vi.fn(),
        paneVisible: true,
        requestToLatest,
        restoreFromBottomRef: { current: null },
        scrollRef: { current: el },
        sessionKey: 's',
        showEarlier: vi.fn(),
        stopScroll: vi.fn()
      })
    )

    act(() => {
      el.dispatchEvent(new WheelEvent('wheel', { deltaY: 12 }))
    })

    expect(requestToLatest).toHaveBeenCalledTimes(1)
  })
})
