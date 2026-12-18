// @vitest-environment jsdom
import { AssistantRuntimeProvider, type ThreadMessage, useExternalStoreRuntime } from '@assistant-ui/react'
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { type ReactNode, type RefObject, useMemo, useRef, useState } from 'react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { $promptJumpBySession } from '@/store/prompt-jump'
import { $hideThreadTimeline } from '@/store/thread-timeline'

import { type PromptJumpHumanRef, usePromptJump } from './use-prompt-jump'

const createdAt = new Date('2026-06-01T00:00:00.000Z')

function textMessage(id: string, role: 'user' | 'assistant', text: string): ThreadMessage {
  const custom = {}

  if (role === 'assistant') {
    return {
      id,
      role,
      content: [{ type: 'text', text }],
      attachments: [],
      createdAt,
      status: { type: 'complete', reason: 'stop' },
      metadata: { unstable_state: null, unstable_annotations: [], unstable_data: [], steps: [], custom }
    } as ThreadMessage
  }

  return {
    id,
    role,
    content: [{ type: 'text', text }],
    attachments: [],
    createdAt,
    metadata: { custom }
  } as ThreadMessage
}

function Runtime({ children, messages }: { children: ReactNode; messages: ThreadMessage[] }) {
  const runtime = useExternalStoreRuntime<ThreadMessage>({ messages, onNew: async () => {} })

  return <AssistantRuntimeProvider runtime={runtime}>{children}</AssistantRuntimeProvider>
}

interface CapturedRefs {
  fingerprintRef: RefObject<string> | null
  humansRef: RefObject<PromptJumpHumanRef[]> | null
}

function GatingProbe({
  captured,
  renders,
  topPillMode
}: {
  captured: CapturedRefs
  renders: { count: number }
  topPillMode: boolean
}) {
  renders.count += 1
  const scrollRef = useRef<HTMLDivElement>(null)
  const humansRef = useRef<PromptJumpHumanRef[]>([])
  const fingerprintRef = useRef('')
  captured.humansRef = humansRef
  captured.fingerprintRef = fingerprintRef

  usePromptJump({
    armLanding: () => {},
    clearLanding: () => {},
    hud: false,
    humansRef,
    messageFingerprintRef: fingerprintRef,
    paneVisible: true,
    requestLanding: () => {},
    revealHidden: () => false,
    scrollRef,
    sessionId: 'session-1',
    sessionKey: 'session-1',
    topPillMode
  })

  return <div data-testid="probe-viewport" ref={scrollRef} />
}

function GatingHarness({
  captured,
  renders,
  topPillMode
}: {
  captured: CapturedRefs
  renders: { count: number }
  topPillMode: boolean
}) {
  const [messages, setMessages] = useState<ThreadMessage[]>(() => [textMessage('u1', 'user', 'First prompt')])
  const child = useMemo(
    () => <GatingProbe captured={captured} renders={renders} topPillMode={topPillMode} />,
    [captured, renders, topPillMode]
  )

  return (
    <>
      <button
        data-testid="bump-messages"
        onClick={() => setMessages(prev => [...prev, textMessage(`u${prev.length + 1}`, 'user', 'Newer prompt')])}
        type="button"
      >
        add
      </button>
      <Runtime messages={messages}>{child}</Runtime>
    </>
  )
}

const passiveEvents = new Set(['scroll', 'wheel', 'touchstart', 'touchmove'])

function recordPassiveListeners() {
  const added: Array<{ target: EventTarget; type: string }> = []
  const original = EventTarget.prototype.addEventListener
  vi.spyOn(EventTarget.prototype, 'addEventListener').mockImplementation(function (
    this: EventTarget,
    type: string,
    listener: EventListenerOrEventListenerObject | null,
    options?: boolean | AddEventListenerOptions
  ) {
    added.push({ target: this, type })

    return original.call(this, type, listener, options)
  })

  return added
}

beforeEach(() => {
  $promptJumpBySession.set({})
  $hideThreadTimeline.set(false)
})

afterEach(() => {
  cleanup()
  $promptJumpBySession.set({})
  $hideThreadTimeline.set(false)
  vi.restoreAllMocks()
})

describe('topPillMode gating', () => {
  it('does no message work, subscriptions, or listener wiring while topPillMode is false', async () => {
    const renders = { count: 0 }
    const captured: CapturedRefs = { fingerprintRef: null, humansRef: null }
    const listeners = recordPassiveListeners()
    render(<GatingHarness captured={captured} renders={renders} topPillMode={false} />)
    const viewport = screen.getByTestId('probe-viewport')
    expect(listeners.filter(entry => entry.target === viewport && passiveEvents.has(entry.type))).toHaveLength(0)
    expect(captured.fingerprintRef?.current).toBe('')
    expect(captured.humansRef?.current).toEqual([])
    const baseline = renders.count

    await act(async () => {
      fireEvent.click(screen.getByTestId('bump-messages'))
      await Promise.resolve()
    })

    expect(renders.count).toBe(baseline)
    expect(captured.fingerprintRef?.current).toBe('')
  })

  it('keeps subscribing and labeling prompts while topPillMode is true', async () => {
    const renders = { count: 0 }
    const captured: CapturedRefs = { fingerprintRef: null, humansRef: null }
    const listeners = recordPassiveListeners()
    render(<GatingHarness captured={captured} renders={renders} topPillMode />)
    const viewport = screen.getByTestId('probe-viewport')
    expect(listeners.some(entry => entry.target === viewport && entry.type === 'scroll')).toBe(true)
    await waitFor(() => expect(captured.fingerprintRef?.current).toBe('u1'))
    const baseline = renders.count

    await act(async () => {
      fireEvent.click(screen.getByTestId('bump-messages'))
      await Promise.resolve()
    })

    await waitFor(() => expect(captured.fingerprintRef?.current).toBe('u1\nu2'))
    expect(renders.count).toBeGreaterThan(baseline)
  })
})
