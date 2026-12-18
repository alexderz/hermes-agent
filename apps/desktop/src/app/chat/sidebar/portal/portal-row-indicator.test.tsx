// @vitest-environment jsdom
import { act, cleanup, render } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'

import { useTitleRevealMask } from './portal-row-indicator'

afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
})

let latest: ReturnType<typeof useTitleRevealMask> | null = null

function TitleRow({ label }: { label: string }) {
  const mask = useTitleRevealMask()
  latest = mask

  return (
    <span data-slot="session-title" data-testid="title" ref={mask.titleRef}>
      {label}
    </span>
  )
}

function SwappingTitleRow({ label, swapped }: { label: string; swapped: boolean }) {
  const mask = useTitleRevealMask()
  latest = mask

  return (
    <span data-slot="session-title" data-testid="title" key={swapped ? 'second' : 'first'} ref={mask.titleRef}>
      {label}
    </span>
  )
}

it('does not read clientWidth again on re-renders whose width did not change', () => {
  const reads: Element[] = []
  vi.spyOn(Element.prototype, 'clientWidth', 'get').mockImplementation(function (this: Element) {
    reads.push(this)

    return 120
  })
  const view = render(<TitleRow label="A chat title" />)
  const title = view.getByTestId('title')
  expect(reads.filter(element => element === title)).toHaveLength(1)

  reads.length = 0
  view.rerender(<TitleRow label="A renamed chat title" />)
  view.rerender(<TitleRow label="A renamed chat title" />)

  expect(reads.filter(element => element === title)).toHaveLength(0)
})

it('moves the width observer to a replacement title element', () => {
  type MockObserver = { observed: Set<Element>; trigger(): void }
  const observers: MockObserver[] = []

  class MockResizeObserver {
    readonly observed = new Set<Element>()
    private readonly callback: ResizeObserverCallback

    constructor(callback: ResizeObserverCallback) {
      this.callback = callback
      observers.push(this)
    }

    disconnect() {
      this.observed.clear()
    }

    observe(target: Element) {
      this.observed.add(target)
    }

    trigger() {
      this.callback([], this as unknown as ResizeObserver)
    }

    unobserve(target: Element) {
      this.observed.delete(target)
    }
  }

  vi.stubGlobal('ResizeObserver', MockResizeObserver)
  const widths = new Map<Element, number>()
  const reads: Element[] = []
  vi.spyOn(Element.prototype, 'clientWidth', 'get').mockImplementation(function (this: Element) {
    reads.push(this)

    return widths.get(this) ?? 120
  })

  const view = render(<SwappingTitleRow label="A chat title" swapped={false} />)
  const first = view.getByTestId('title')
  expect(observers).toHaveLength(1)
  expect(observers[0]!.observed).toEqual(new Set([first]))

  reads.length = 0
  view.rerender(<SwappingTitleRow label="A chat title" swapped />)
  const replacement = view.getByTestId('title')
  // React attaches a fresh element; the ref callback must seed its width and observe it.
  expect(replacement).not.toBe(first)
  expect(observers).toHaveLength(2)
  expect(observers[0]!.observed.size).toBe(0)
  expect(observers[1]!.observed).toEqual(new Set([replacement]))
  expect(reads.filter(element => element === replacement)).toHaveLength(1)

  reads.length = 0
  view.rerender(<SwappingTitleRow label="A renamed chat title" swapped />)
  expect(reads.filter(element => element === replacement)).toHaveLength(0)

  widths.set(replacement, 160)
  observers[1]!.trigger()
  expect(reads.filter(element => element === replacement)).toHaveLength(1)
})

it('still reveals the widened title from its previous width', () => {
  let width = 100
  const isTitle = function (this: Element) {
    return this.getAttribute('data-testid') === 'title'
  }

  vi.spyOn(Element.prototype, 'clientWidth', 'get').mockImplementation(function (this: Element) {
    return isTitle.call(this) ? width : 0
  })
  vi.spyOn(Element.prototype, 'scrollWidth', 'get').mockImplementation(function (this: Element) {
    return isTitle.call(this) ? 1000 : 0
  })
  window.matchMedia = vi.fn().mockImplementation((query: string) => ({
    matches: false,
    media: query,
    addEventListener() {},
    removeEventListener() {},
    addListener() {},
    removeListener() {},
    dispatchEvent() {
      return false
    },
    onchange: null
  })) as unknown as typeof window.matchMedia

  render(<TitleRow label="A long chat title the status label used to cover" />)
  expect(latest?.revealing).toBe(false)

  act(() => {
    width = 160
    latest?.onTransitionStart(50)
  })

  expect(latest?.revealing).toBe(true)
  const style = latest?.titleStyle as Record<string, string> | undefined
  expect(style?.['--rv-from']).toBe('132px')
  expect(style?.['--rv-to']).toBe('160px')
  expect(style?.animationDelay).toBe('50ms')
})
