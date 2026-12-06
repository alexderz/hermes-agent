import { AssistantRuntimeProvider, type ThreadMessage, useAuiState, useExternalStoreRuntime } from '@assistant-ui/react'
import { act, render } from '@testing-library/react'
import { useMemo } from 'react'
import { describe, expect, it } from 'vitest'

import { stubThreadEnvironment, stubThreadViewportSize } from '../test-utils'

import { ThreadMessageList } from './list'
import { TranscriptWindowProvider } from './transcript-window'

stubThreadEnvironment()
stubThreadViewportSize()

const createdAt = new Date('2026-08-01T00:00:00.000Z')
const renders = new Map<string, number>()

function message(id: string, role: 'user' | 'assistant', text: string): ThreadMessage {
  return {
    id,
    role,
    content: [{ type: 'text', text }],
    createdAt,
    ...(role === 'user'
      ? { attachments: [] }
      : { status: { type: 'complete', reason: 'stop' }, metadata: { custom: {} } }),
    metadata: { custom: {} }
  } as ThreadMessage
}

function turns(count: number): ThreadMessage[] {
  return Array.from({ length: count }, (_, index) => [
    message(`u-${index}`, 'user', `prompt ${index}`),
    message(`a-${index}`, 'assistant', `reply ${index}`)
  ]).flat()
}

function CountingUser() {
  const id = useAuiState(s => s.message.id)
  renders.set(id, (renders.get(id) ?? 0) + 1)

  return <span data-user-id={id}>{id}</span>
}

function Harness({ messages, sessionKey }: { messages: ThreadMessage[]; sessionKey: string }) {
  const runtime = useExternalStoreRuntime<ThreadMessage>({ isRunning: false, messages, onNew: async () => {} })

  const components = useMemo(
    () => ({
      UserMessage: CountingUser,
      AssistantMessage: () => null
    }),
    []
  )

  return (
    <AssistantRuntimeProvider runtime={runtime}>
      <TranscriptWindowProvider value={{ olderAvailable: false, expandWindow: () => {} }}>
        <ThreadMessageList clampToComposer={false} components={components} sessionId={sessionKey} sessionKey={sessionKey} />
      </TranscriptWindowProvider>
    </AssistantRuntimeProvider>
  )
}

const rows = (container: HTMLElement) => [...container.querySelectorAll<HTMLElement>('[data-slot="aui_message-group"]')]

describe('TurnRow reset key', () => {
  it('does not reset or re-render earlier turns when a bubble is appended', async () => {
    renders.clear()
    const { container, rerender } = render(<Harness messages={turns(2)} sessionKey="session-a" />)

    await act(async () => {
      await new Promise<void>(resolve => window.setTimeout(resolve, 0))
    })

    const before = rows(container)
    expect(before.length).toBeGreaterThan(0)
    const firstKey = before[0]?.getAttribute('data-reset-key')
    const firstRenders = renders.get('u-0')

    expect(firstKey).toBeTruthy()
    expect(firstRenders).toBeGreaterThan(0)

    rerender(<Harness messages={[...turns(2), message('u-extra', 'user', 'later')]} sessionKey="session-a" />)

    await act(async () => {
      await new Promise<void>(resolve => window.setTimeout(resolve, 0))
    })

    const after = rows(container)
    expect(after[0]?.getAttribute('data-reset-key')).toBe(firstKey)
    expect(renders.get('u-0')).toBe(firstRenders)
  })

  it('resets a row when its session or role changes', async () => {
    const { container, rerender } = render(<Harness messages={turns(1)} sessionKey="session-a" />)

    await act(async () => {
      await new Promise<void>(resolve => window.setTimeout(resolve, 0))
    })

    const firstKey = rows(container)[0]?.getAttribute('data-reset-key')
    expect(firstKey).toContain('session-a')
    expect(firstKey).toContain('u-0')

    rerender(<Harness messages={turns(1)} sessionKey="session-b" />)

    await act(async () => {
      await new Promise<void>(resolve => window.setTimeout(resolve, 0))
    })

    const switched = rows(container)[0]?.getAttribute('data-reset-key')
    expect(switched).not.toBe(firstKey)
    expect(switched).toContain('session-b')

    rerender(
      <Harness
        messages={[message('u-0', 'assistant', 'same id, different role')]}
        sessionKey="session-b"
      />
    )

    await act(async () => {
      await new Promise<void>(resolve => window.setTimeout(resolve, 0))
    })

    expect(rows(container)[0]?.getAttribute('data-reset-key')).not.toBe(switched)
  })

  it('keeps the role when the message id contains a colon', async () => {
    const { container } = render(
      <Harness messages={[message('a:extra', 'assistant', 'colon id')]} sessionKey="session-a" />
    )

    await act(async () => {
      await new Promise<void>(resolve => window.setTimeout(resolve, 0))
    })

    expect(rows(container)[0]?.getAttribute('data-reset-key')).toBe('session-a:a:extra:assistant')
  })
})
