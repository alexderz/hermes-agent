import { act, cleanup, render } from '@testing-library/react'
import { useRef, useState } from 'react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { TIMELINE_REVEAL_EVENT } from './timeline-data'
import { TranscriptWindowProvider } from './transcript-window'
import { useTimelineReveal } from './use-timeline-reveal'

vi.mock('@/app/chat/session-view', () => ({ useSessionView: () => view }))
const view = { $messages: { get: () => [] } }

beforeEach(() => vi.stubGlobal('CSS', { escape: (id: string) => id }))
afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
})

function Harness({ fetchPage, signal }: { fetchPage: () => Promise<string | null>; signal: AbortSignal }) {
  const [id, setId] = useState('latest')

  return (
    <TranscriptWindowProvider
      value={{
        olderAvailable: true,
        expandWindow: vi.fn(),
        revealRow: async () => {
          const next = await fetchPage()

          if (next && !signal.aborted) {
            setId(next)
          }

          return next
        }
      }}
    >
      <List id={id} />
    </TranscriptWindowProvider>
  )
}

function List({ id }: { id: string }) {
  const viewport = useRef<HTMLDivElement>(null)
  useTimelineReveal({
    viewport,
    groups: [{ id, weight: 1 }],
    hiddenCount: 0,
    renderBudget: 600,
    paneBudget: 600,
    olderAvailable: true,
    revealBudget: vi.fn(),
    expandWindow: vi.fn(),
    prepare: vi.fn(),
    sessionKey: 'session'
  })

  return (
    <div data-testid="viewport" ref={viewport}>
      <div data-message-id={id}>{id}</div>
    </div>
  )
}

describe('timeline direct reveal', () => {
  it('waits for a single bounded around-page commit and resolves the mounted id', async () => {
    const controller = new AbortController()
    const fetchPage = vi.fn(async () => 'old-target')
    const complete = vi.fn()
    const ui = render(<Harness fetchPage={fetchPage} signal={controller.signal} />)
    await act(async () => {
      ui.getByTestId('viewport').dispatchEvent(
        new CustomEvent(TIMELINE_REVEAL_EVENT, {
          detail: { id: 'history:42', rowId: 42, signal: controller.signal, complete }
        })
      )
    })
    expect(fetchPage).toHaveBeenCalledOnce()
    expect(complete).toHaveBeenCalledWith('old-target')
  })

  it('leaves existing content when a direct read fails', async () => {
    const controller = new AbortController()
    const complete = vi.fn()
    const ui = render(<Harness fetchPage={async () => null} signal={controller.signal} />)
    await act(async () => {
      ui.getByTestId('viewport').dispatchEvent(
        new CustomEvent(TIMELINE_REVEAL_EVENT, { detail: { id: 'history:42', signal: controller.signal, complete } })
      )
    })
    expect(complete).toHaveBeenCalledWith(false)
    expect(ui.getByText('latest')).toBeTruthy()
  })

  it('mounts an in-memory rail target that is farther than one pane instead of stalling', async () => {
    const complete = vi.fn()
    let seen: AbortSignal | undefined

    function FarHarness() {
      const [landed, setLanded] = useState(false)

      const revealRow = async (_rowId: number, signal: AbortSignal) => {
        seen = signal

        if (signal.aborted) {
          return null
        }

        setLanded(true)

        return 'far'
      }

      return (
        <TranscriptWindowProvider value={{ expandWindow: vi.fn(), olderAvailable: true, revealRow }}>
          <FarList landed={landed} />
        </TranscriptWindowProvider>
      )
    }

    function FarList({ landed }: { landed: boolean }) {
      const viewport = useRef<HTMLDivElement>(null)

      const groups = Array.from({ length: 30 }, (_, index) => ({
        id: index === 0 ? 'far' : `tail-${index}`,
        weight: 80
      }))

      useTimelineReveal({
        expandWindow: vi.fn(),
        groups,
        hiddenCount: 24,
        olderAvailable: true,
        paneBudget: 600,
        prepare: vi.fn(),
        renderBudget: 600,
        revealBudget: vi.fn(),
        sessionKey: 'session',
        viewport
      })

      return (
        <div data-testid="viewport" ref={viewport}>
          {landed ? <div data-message-id="far">far</div> : <div data-message-id="tail-29">tail</div>}
        </div>
      )
    }

    const ui = render(<FarHarness />)

    await act(async () => {
      ui.getByTestId('viewport').dispatchEvent(
        new CustomEvent(TIMELINE_REVEAL_EVENT, {
          detail: { complete, id: 'far', rowId: 7, signal: new AbortController().signal }
        })
      )
    })

    expect(seen).toBeInstanceOf(AbortSignal)
    expect(seen?.aborted).toBe(false)
    expect(complete).toHaveBeenCalledWith('far')
  })

  it('mounts a heavy history page in place and does not fetch another around-page', async () => {
    const revealBudget = vi.fn()
    const revealRow = vi.fn(async () => 'far')
    const complete = vi.fn()

    function HeavyPage() {
      const viewport = useRef<HTMLDivElement>(null)
      const [shown, setShown] = useState(false)

      const groups = Array.from({ length: 20 }, (_, index) => ({
        id: index === 1 ? 'far' : `row-${index}`,
        weight: 90
      }))

      useTimelineReveal({
        expandWindow: vi.fn(),
        groups,
        hiddenCount: 18,
        olderAvailable: true,
        paneBudget: 600,
        prepare: vi.fn(),
        renderBudget: 600,
        revealBudget: budget => {
          revealBudget(budget)
          setShown(true)
        },
        sessionKey: 'session',
        viewport
      })

      return (
        <div data-testid="viewport" ref={viewport}>
          {shown ? <div data-message-id="far">far</div> : <div data-message-id="row-19">tail</div>}
        </div>
      )
    }

    const ui = render(
      <TranscriptWindowProvider value={{ expandWindow: vi.fn(), isHistorical: true, olderAvailable: true, revealRow }}>
        <HeavyPage />
      </TranscriptWindowProvider>
    )

    await act(async () => {
      ui.getByTestId('viewport').dispatchEvent(
        new CustomEvent(TIMELINE_REVEAL_EVENT, {
          detail: { complete, id: 'far', rowId: 9, signal: new AbortController().signal }
        })
      )
    })

    expect(revealRow).not.toHaveBeenCalled()
    expect(revealBudget).toHaveBeenCalled()
    expect(complete).toHaveBeenCalledWith('far')
  })
})
