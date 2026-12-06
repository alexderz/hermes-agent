import { AssistantRuntimeProvider, type ThreadMessage, useExternalStoreRuntime } from '@assistant-ui/react'
import { act, render } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'

import { stubThreadEnvironment, stubThreadViewportSize } from '../test-utils'

import { TranscriptWindowProvider } from './transcript-window'

import { Thread } from '.'

stubThreadEnvironment()
stubThreadViewportSize()

const CLIENT_H = 600
const GROUP_H = 400
const scrollHeightNow = () => CLIENT_H + document.querySelectorAll('[data-slot="aui_message-group"]').length * GROUP_H

Object.defineProperty(HTMLElement.prototype, 'scrollHeight', {
  configurable: true,
  get: scrollHeightNow
})
Object.defineProperty(HTMLElement.prototype, 'clientHeight', {
  configurable: true,
  get: () => CLIENT_H
})

afterEach(() => {
  vi.useRealTimers()
})

const heavyText = 'x'.repeat(5000)
const createdAt = new Date('2026-08-01T00:00:00.000Z')

function heavyTranscript(turns: number): ThreadMessage[] {
  return Array.from({ length: turns }, (_, index) => [
    {
      id: `u-${index}`,
      role: 'user',
      content: [{ type: 'text', text: heavyText }],
      attachments: [],
      createdAt,
      metadata: { custom: {} }
    } as ThreadMessage,
    {
      id: `a-${index}`,
      role: 'assistant',
      content: [{ type: 'text', text: heavyText }],
      status: { type: 'complete', reason: 'stop' },
      createdAt,
      metadata: { unstable_state: null, unstable_annotations: [], unstable_data: [], steps: [], custom: {} }
    } as ThreadMessage
  ]).flat()
}

async function settle(ticks = 8) {
  await act(async () => {
    for (let tick = 0; tick < ticks; tick += 1) {
      await new Promise<void>(resolve => window.setTimeout(resolve, 0))
    }
  })
}

const mountedGroups = (container: HTMLElement) => container.querySelectorAll('[data-slot="aui_message-group"]').length

function Harness({
  messages,
  retractWindow,
  isHistorical = false
}: {
  messages: ThreadMessage[]
  retractWindow: () => void
  isHistorical?: boolean
}) {
  const runtime = useExternalStoreRuntime<ThreadMessage>({ isRunning: false, messages, onNew: async () => {} })

  return (
    <AssistantRuntimeProvider runtime={runtime}>
      <TranscriptWindowProvider
        value={{ olderAvailable: true, expandWindow: async () => true, retractWindow, isHistorical }}
      >
        <Thread sessionKey="long" />
      </TranscriptWindowProvider>
    </AssistantRuntimeProvider>
  )
}

async function settledGroupCount(container: HTMLElement): Promise<number> {
  let count = mountedGroups(container)

  for (let round = 0; round < 20; round += 1) {
    await settle(10)
    const next = mountedGroups(container)

    if (next === count) {
      return count
    }

    count = next
  }

  return count
}

async function expandAboveTheTail(container: HTMLElement) {
  const viewport = container.querySelector('[data-slot="aui_thread-viewport"]') as HTMLElement
  const tail = await settledGroupCount(container)

  viewport.scrollTop = scrollHeightNow() - CLIENT_H
  act(() => viewport.dispatchEvent(new Event('scroll')))
  viewport.scrollTop = 0
  act(() => viewport.dispatchEvent(new Event('scroll')))
  await act(async () => {
    await new Promise<void>(resolve => window.setTimeout(resolve, 20))
  })
  act(() => viewport.dispatchEvent(new WheelEvent('wheel', { deltaY: -120 })))
  await settle()

  expect(mountedGroups(container)).toBeGreaterThan(tail)

  return { viewport, tail }
}

describe('bottom retract', () => {
  it('retracts an expanded window after the idle at the bottom and keeps the tail pinned', async () => {
    const retractWindow = vi.fn()
    const { container } = render(<Harness messages={heavyTranscript(40)} retractWindow={retractWindow} />)
    const { viewport, tail } = await expandAboveTheTail(container)
    const expanded = mountedGroups(container)

    vi.useFakeTimers()
    viewport.scrollTop = scrollHeightNow() - CLIENT_H
    act(() => viewport.dispatchEvent(new Event('scroll')))
    await act(async () => {
      vi.advanceTimersByTime(20)
    })
    await act(async () => {
      vi.advanceTimersByTime(5_000)
    })

    expect(retractWindow).toHaveBeenCalled()
    expect(mountedGroups(container)).toBe(tail)
    expect(viewport.scrollTop).toBe(scrollHeightNow() - CLIENT_H)
    expect(container.querySelector('[data-message-id="u-39"]')).toBeTruthy()
    expect(expanded).toBeGreaterThan(tail)

    await act(async () => {
      vi.advanceTimersByTime(20)
    })
    viewport.dispatchEvent(new Event('scroll'))
    await act(async () => {
      vi.advanceTimersByTime(5)
    })

    expect(viewport.getAttribute('data-following')).toBe('true')
    expect(viewport.getAttribute('data-stick-escaped')).toBe('false')
    expect(mountedGroups(container)).toBe(tail)
  })

  it('cancels retraction when the reader leaves the bottom before the idle elapses', async () => {
    const retractWindow = vi.fn()
    const { container } = render(<Harness messages={heavyTranscript(40)} retractWindow={retractWindow} />)

    await settle(30)
    const viewport = (await expandAboveTheTail(container)).viewport
    const expanded = mountedGroups(container)

    vi.useFakeTimers()
    viewport.scrollTop = scrollHeightNow() - CLIENT_H
    act(() => viewport.dispatchEvent(new Event('scroll')))
    await act(async () => {
      vi.advanceTimersByTime(20)
    })
    viewport.scrollTop = 400
    act(() => viewport.dispatchEvent(new Event('scroll')))
    await act(async () => {
      vi.advanceTimersByTime(5_000)
    })

    expect(retractWindow).not.toHaveBeenCalled()
    expect(mountedGroups(container)).toBe(expanded)
  })

  it('does not retract while a message edit or history page is active', async () => {
    const retractWindow = vi.fn()
    const editing = render(<Harness messages={heavyTranscript(40)} retractWindow={retractWindow} />)

    await settle(30)
    const viewport = editing.container.querySelector('[data-slot="aui_thread-viewport"]') as HTMLElement

    vi.useFakeTimers()
    viewport.scrollTop = scrollHeightNow() - CLIENT_H
    act(() => viewport.dispatchEvent(new Event('scroll')))
    viewport.setAttribute('data-editing', 'true')
    await act(async () => {
      vi.advanceTimersByTime(5_020)
    })

    expect(retractWindow).not.toHaveBeenCalled()
    editing.unmount()
    vi.useRealTimers()

    const historical = vi.fn()

    const history = render(
      <Harness isHistorical messages={heavyTranscript(40)} retractWindow={historical} />
    )

    await settle(30)
    const historyViewport = history.container.querySelector('[data-slot="aui_thread-viewport"]') as HTMLElement

    vi.useFakeTimers()
    historyViewport.scrollTop = scrollHeightNow() - CLIENT_H
    act(() => historyViewport.dispatchEvent(new Event('scroll')))
    await act(async () => {
      vi.advanceTimersByTime(5_020)
    })

    expect(historical).not.toHaveBeenCalled()
  })
})
