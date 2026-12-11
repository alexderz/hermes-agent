// The live status line ("Reviewing tool output", "Continuing…") used to enter
// and leave normal flow on every quiet-window edge. Stick-to-bottom then
// shifted the whole transcript by that row. While the turn is running the
// slot stays in flow at a constant height; when the turn stops it leaves the
// flow so a finished reply keeps no empty footer.
import { type ThreadMessage } from '@assistant-ui/react'
import { act, cleanup, render, screen } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { __resetElapsedTimerRegistryForTests } from '@/components/chat/activity-timer'
import { $showReasoning } from '@/store/reasoning-disclosure'
import { $activeSessionId, $busy, $messages, $turnStartedAt } from '@/store/session'

import { stubThreadEnvironment, ThreadRuntime, userMessage } from '../test-utils'

import { Thread } from '.'

stubThreadEnvironment()

const createdAt = new Date('2026-05-01T00:00:00.000Z')
const sessionId = 'session-activity-layout'

function assistant(id: string, content: unknown[], running: boolean): ThreadMessage {
  return {
    id,
    role: 'assistant',
    content,
    status: running ? { type: 'running' } : { type: 'complete', reason: 'stop' },
    createdAt,
    metadata: { unstable_state: null, unstable_annotations: [], unstable_data: [], steps: [], custom: {} }
  } as unknown as ThreadMessage
}

const toolCall = (settled: boolean) => ({
  type: 'tool-call',
  toolCallId: 'read-1',
  toolName: 'read_file',
  args: {},
  ...(settled ? { result: 'ok' } : {})
})

const thought = (text: string, status: 'complete' | 'running') => ({
  type: 'reasoning',
  text,
  status: { type: status }
})

const Harness = ({ messages }: { messages: ThreadMessage[] }) => (
  <ThreadRuntime messages={messages}>
    <Thread />
  </ThreadRuntime>
)

const slot = (container: HTMLElement) => container.querySelector<HTMLElement>('[data-slot="aui_turn-activity"]')

describe('running-turn activity slot does not change transcript height', () => {
  beforeEach(() => {
    vi.useFakeTimers()
    vi.setSystemTime(new Date('2026-01-01T00:00:00.000Z'))
    vi.spyOn(globalThis.document, 'hasFocus').mockReturnValue(true)
    __resetElapsedTimerRegistryForTests()
    $showReasoning.set(true)
    $activeSessionId.set(sessionId)
    $messages.set([])
    $turnStartedAt.set(Date.now())
    $busy.set(true)
  })

  afterEach(() => {
    cleanup()
    $activeSessionId.set(null)
    $turnStartedAt.set(null)
    $busy.set(false)
    $showReasoning.set(true)
    __resetElapsedTimerRegistryForTests()
    vi.restoreAllMocks()
    vi.useRealTimers()
  })

  it('keeps one in-flow slot while the status line appears, clears, and returns', async () => {
    const first = [userMessage('u1', 'go'), assistant('a1', [{ type: 'text', text: 'On it.' }], true)]
    const { container, rerender } = render(<Harness messages={first} />)

    const row = slot(container)
    expect(row).not.toBeNull()
    expect(row?.dataset.reserved).toBe('true')
    expect(row?.dataset.state).toBe('idle')
    expect(row?.classList.contains('sr-only')).toBe(false)
    expect(row?.getAttribute('aria-label')).toBeFalsy()

    await act(() => vi.advanceTimersByTimeAsync(3_000))

    expect(slot(container)).toBe(row)
    expect(row?.dataset.state).toBe('active')
    expect(row?.dataset.reserved).toBe('true')
    expect(row?.classList.contains('sr-only')).toBe(false)
    expect(row?.getAttribute('aria-label')).toBe('Continuing…')

    await act(async () => {
      rerender(
        <Harness
          messages={[userMessage('u1', 'go'), assistant('a1', [{ type: 'text', text: 'On it. More.' }], true)]}
        />
      )
      await vi.advanceTimersByTimeAsync(0)
    })

    expect(container.textContent).toContain('More')
    expect(slot(container)).toBe(row)
    expect(row?.dataset.state).toBe('idle')
    expect(row?.dataset.reserved).toBe('true')
    expect(row?.classList.contains('sr-only')).toBe(false)
    expect(row?.hidden).toBe(false)
    expect(row?.classList.contains('hidden')).toBe(false)

    await act(() => vi.advanceTimersByTimeAsync(3_000))

    expect(slot(container)).toBe(row)
    expect(row?.dataset.state).toBe('active')
    expect(row?.classList.contains('sr-only')).toBe(false)
    expect(row?.getAttribute('aria-label')).toBe('Continuing…')
  })

  it('does not flash Reviewing tool output under a live Thinking row', async () => {
    const { container } = render(
      <Harness
        messages={[
          userMessage('u1', 'check it'),
          assistant('a1', [toolCall(true), thought('Realized a missing tracking artifact', 'running')], true)
        ]}
      />
    )

    await act(() => vi.advanceTimersByTimeAsync(4_000))

    const row = slot(container)
    expect(container.querySelector('[data-slot="aui_thinking-disclosure"]')).not.toBeNull()
    expect(row).not.toBeNull()
    expect(row?.dataset.reserved).toBe('true')
    expect(row?.dataset.state).toBe('idle')
    expect(row?.classList.contains('sr-only')).toBe(false)
    expect(screen.queryByRole('status', { name: 'Reviewing tool output' })).toBeNull()
  })

  it('fills the reserved slot in place when the live thought finishes', async () => {
    const running = [
      userMessage('u1', 'check it'),
      assistant('a1', [toolCall(true), thought('Realized a missing tracking artifact', 'running')], true)
    ]
    const finishedThought = [
      userMessage('u1', 'check it'),
      assistant('a1', [toolCall(true), thought('Realized a missing tracking artifact', 'complete')], true)
    ]
    const { container, rerender } = render(<Harness messages={running} />)

    await act(() => vi.advanceTimersByTimeAsync(4_000))
    const row = slot(container)
    expect(row?.dataset.state).toBe('idle')

    await act(async () => {
      rerender(<Harness messages={finishedThought} />)
      await vi.advanceTimersByTimeAsync(0)
    })

    expect(slot(container)).toBe(row)
    expect(row?.classList.contains('sr-only')).toBe(false)
    expect(row?.dataset.reserved).toBe('true')
    expect(row?.dataset.state).toBe('active')
    expect(row?.getAttribute('aria-label')).toBe('Reviewing tool output')
  })

  it('drops the reserved slot out of flow when the turn stops', async () => {
    // Settled tail, session still busy: the same gap the timer already covers.
    // Stopping the session before the quiet window means the slot was reserved
    // but never announced, so it unmounts instead of leaving a blank footer.
    const { container } = render(
      <Harness messages={[userMessage('u1', 'go'), assistant('a1', [{ type: 'text', text: 'On it.' }], false)]} />
    )

    const reserved = slot(container)
    expect(reserved?.dataset.reserved).toBe('true')

    act(() => {
      $busy.set(false)
    })

    // Never announced: nothing to keep for the screen reader, and no blank footer.
    expect(slot(container)).toBeNull()
  })

  it('keeps the announced live region mounted but out of flow after the turn stops', async () => {
    const { container } = render(
      <Harness messages={[userMessage('u1', 'go'), assistant('a1', [{ type: 'text', text: 'On it.' }], false)]} />
    )

    await act(() => vi.advanceTimersByTimeAsync(3_000))
    const row = slot(container)
    expect(row?.dataset.state).toBe('active')

    act(() => {
      $busy.set(false)
    })

    expect(slot(container)).toBe(row)
    expect(row?.dataset.state).toBe('idle')
    expect(row?.dataset.reserved).toBeUndefined()
    expect(row?.classList.contains('sr-only')).toBe(true)
    expect(row?.classList.contains('hidden')).toBe(false)
    expect(row?.hidden).toBe(false)
    expect(row?.getAttribute('aria-live')).toBe('polite')
    expect(row?.textContent).toBe('')
    expect(row?.getAttribute('aria-label')).toBeFalsy()
  })

  it('keeps the reserved slot in flow across a multi-tool turn', async () => {
    // Tool start used to clear `reserve` (the row left flow) and tool settle
    // put it back. Same node, still reserved, not sr-only, through every
    // mid-turn step — that is the 0px contract. Pixel shift under Portal CSS
    // is measured separately; jsdom has no layout.
    const call = (id: string, toolName: string, settled: boolean) => ({
      type: 'tool-call',
      toolCallId: id,
      toolName,
      args: {},
      ...(settled ? { result: 'ok' } : {})
    })
    const exec = (settled: boolean) => call('exec-1', 'terminal', settled)
    const mcp = (settled: boolean) => call('mcp-1', 'mcp_tool', settled)
    const thoughtText = 'Checking the tool result'
    const messages = (content: unknown[], running = true) => [
      userMessage('u1', 'do the work'),
      assistant('a1', content, running)
    ]

    const { container, rerender } = render(<Harness messages={messages([exec(false)])} />)
    const row = slot(container)

    const seated = () =>
      container.querySelector(
        '[data-slot="aui_assistant-message-content"] > :is([data-tool-group], [data-tool-row]) + [data-slot="aui_turn-activity"]'
      )

    const expectReserved = (label: string) => {
      expect(slot(container), label).toBe(row)
      expect(row?.dataset.reserved, label).toBe('true')
      expect(row?.classList.contains('sr-only'), label).toBe(false)
      expect(row?.hidden, label).toBe(false)
      expect(row?.classList.contains('hidden'), label).toBe(false)

      const body = row?.querySelector('[data-slot="aui_turn-activity-body"]')
      const named = screen.queryByRole('status', { name: /Reviewing tool output|Continuing/ })

      if (label === 'quiet' || label === 'thought-done') {
        expect(row?.dataset.state, label).toBe('active')
        expect(row?.getAttribute('aria-label'), label).toBe('Reviewing tool output')
        expect(body?.classList.contains('invisible'), label).toBe(false)
        expect(named, label).toBe(row)
      } else {
        expect(row?.dataset.state, label).toBe('idle')
        expect(row?.getAttribute('aria-label'), label).toBeFalsy()
        expect(body?.classList.contains('invisible'), label).toBe(true)
        expect(row?.querySelector('.dither, .aui-wait-glyph'), label).toBeNull()
        expect(named, label).toBeNull()
      }
    }

    expectReserved('exec-running')
    expect(container.querySelector('.glyph-spinner')).not.toBeNull()
    expect(row?.querySelector('.glyph-spinner')).toBeNull()
    expect(seated()).toBe(row)

    await act(async () => {
      rerender(<Harness messages={messages([exec(true)])} />)
      await vi.advanceTimersByTimeAsync(0)
    })
    expectReserved('exec-settled')
    expect(seated()).toBe(row)

    await act(async () => {
      rerender(<Harness messages={messages([exec(true), mcp(false)])} />)
      await vi.advanceTimersByTimeAsync(0)
    })
    expectReserved('mcp-running')
    expect(container.querySelector('.glyph-spinner')).not.toBeNull()
    expect(row?.querySelector('.glyph-spinner, .dither, .aui-wait-glyph')).toBeNull()

    await act(async () => {
      rerender(<Harness messages={messages([exec(true), mcp(true)])} />)
      await vi.advanceTimersByTimeAsync(0)
    })
    expectReserved('mcp-settled')

    await act(() => vi.advanceTimersByTimeAsync(2_000))
    expectReserved('quiet')
    expect(container.textContent).toContain('Reviewing tool output')

    await act(async () => {
      rerender(<Harness messages={messages([exec(true), mcp(true), thought(thoughtText, 'running')])} />)
      await vi.advanceTimersByTimeAsync(0)
    })
    await act(() => vi.advanceTimersByTimeAsync(2_000))
    expect(container.querySelector('[data-slot="aui_thinking-disclosure"]')).not.toBeNull()
    expectReserved('thinking')

    await act(async () => {
      rerender(<Harness messages={messages([exec(true), mcp(true), thought(thoughtText, 'complete')])} />)
      await vi.advanceTimersByTimeAsync(0)
    })
    expectReserved('thought-done')

    await act(async () => {
      rerender(
        <Harness
          messages={messages([
            exec(true),
            mcp(true),
            thought(thoughtText, 'complete'),
            { type: 'text', text: 'Here is the answer.' }
          ])}
        />
      )
      await vi.advanceTimersByTimeAsync(0)
    })
    expect(container.textContent).toContain('Here is the answer.')
    expectReserved('prose')

    await act(async () => {
      rerender(
        <Harness
          messages={messages(
            [exec(true), mcp(true), thought(thoughtText, 'complete'), { type: 'text', text: 'Here is the answer.' }],
            false
          )}
        />
      )
      $busy.set(false)
      await vi.advanceTimersByTimeAsync(0)
    })

    expect(slot(container)).toBe(row)
    expect(row?.dataset.state).toBe('idle')
    expect(row?.dataset.reserved).toBeUndefined()
    expect(row?.classList.contains('sr-only')).toBe(true)
    expect(row?.classList.contains('hidden')).toBe(false)
    expect(row?.hidden).toBe(false)
    expect(row?.getAttribute('aria-live')).toBe('polite')
    expect(row?.textContent).toBe('')
    expect(row?.getAttribute('aria-label')).toBeFalsy()
    expect(screen.queryByRole('status', { name: /Reviewing tool output|Continuing/ })).toBeNull()
  })
})
