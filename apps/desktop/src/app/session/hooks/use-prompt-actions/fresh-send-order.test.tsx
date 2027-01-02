import type { GatewayEventName } from '@hermes/shared'
import { QueryClient } from '@tanstack/react-query'
import { act, cleanup, renderHook } from '@testing-library/react'
import { useRef } from 'react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { graftRefreshedTailOntoBackfill } from '@/app/chat/transcript-backfill'
import {
  overlayConcurrentMessageChanges,
  preserveLocalPendingTurnMessages
} from '@/app/session/hooks/use-session-actions/utils'
import { type ChatMessage, chatMessageText } from '@/lib/chat-messages'
import { clearInFlightTurnJournal } from '@/lib/inflight-turn-journal'
import { setActiveSessionId, setMessages } from '@/store/session'
import { $sessionStates } from '@/store/session-states'

import { useMessageStream } from '../use-message-stream'
import { useSessionStateCache } from '../use-session-state-cache'

import { usePromptActions } from './index'

/**
 * A prompt sent from an idle composer stays above the reply that follows it.
 * A new turn must not paint into an older assistant bubble, and a refresh that
 * already stored this send must not leave the optimistic copy below the reply.
 */

const SID = 'fresh-runtime'
const STORED = 'fresh-stored'
const PROMPT = 'tidy the release notes'
const FRESH = 'file the notes tonight'
const NARRATION = 'reading the notes'
const THINKING = 'thinking about the notes'
const TOOL = 'fresh-1'

const noop = async () => undefined

const requestGateway = async <T,>(method: string, params?: Record<string, unknown>): Promise<T> =>
  (method === 'prompt.submit'
    ? { admission_id: params?.submission_id, session_id: SID, status: 'started' }
    : { status: 'started' }) as T

const text = (value: string) => ({ type: 'text' as const, text: value })

function mount() {
  const queryClient = new QueryClient()

  const hook = renderHook(() => {
    const busyRef = useRef(false)

    const cache = useSessionStateCache({
      activeSessionId: SID,
      selectedStoredSessionId: STORED,
      busyRef,
      setAwaitingResponse: () => undefined,
      setBusy: value => {
        busyRef.current = value
      },
      setMessages
    })

    const stream = useMessageStream({
      activeSessionIdRef: cache.activeSessionIdRef,
      sessionStateByRuntimeIdRef: cache.sessionStateByRuntimeIdRef,
      updateSessionState: cache.updateSessionState,
      queryClient,
      hydrateFromStoredSession: noop,
      refreshHermesConfig: noop,
      refreshSessions: noop
    })

    const actions = usePromptActions({
      activeSessionId: SID,
      activeSessionIdRef: cache.activeSessionIdRef,
      branchCurrentSession: async () => true,
      busyRef,
      createBackendSessionForSend: async () => SID,
      getRoutedStoredSessionId: () => STORED,
      getRuntimeIdForStoredSession: () => SID,
      getRouteToken: () => 'fresh-route',
      openPickedSession: noop,
      handleSkinCommand: () => '',
      openMemoryGraph: () => undefined,
      refreshSessions: noop,
      requestGateway,
      resumeStoredSession: noop,
      runtimeIdByStoredSessionIdRef: cache.runtimeIdByStoredSessionIdRef,
      selectedStoredSessionIdRef: cache.selectedStoredSessionIdRef,
      startFreshSessionDraft: () => undefined,
      sttEnabled: false,
      updateSessionState: cache.updateSessionState
    })

    return { actions, cache, stream }
  })

  act(() => hook.result.current.cache.ensureSessionState(SID, STORED))

  return {
    dispose: () => {
      hook.unmount()
      queryClient.clear()
    },
    send: (type: GatewayEventName, payload: Record<string, unknown> = {}) =>
      act(() => {
        hook.result.current.stream.handleGatewayEvent({ type, payload, session_id: SID })
      }),
    state: () => hook.result.current.cache.sessionStateByRuntimeIdRef.current.get(SID)!,
    submit: (body = PROMPT, submissionId = 'sub-fresh') =>
      act(async () => {
        expect(
          await hook.result.current.actions.submitText(body, { attachments: [], submission_id: submissionId })
        ).toBe(true)
      }),
    update: (updater: Parameters<typeof hook.result.current.cache.updateSessionState>[1]) =>
      act(() => {
        hook.result.current.cache.updateSessionState(SID, updater)
      })
  }
}

const flush = () =>
  act(async () => {
    await vi.advanceTimersByTimeAsync(50)
  })

const dump = (messages: ChatMessage[]) =>
  messages
    .map(message => {
      const extras = message.parts
        .filter(part => part.type === 'tool-call' || part.type === 'reasoning')
        .map(part => (part.type === 'tool-call' ? `tool:${part.toolCallId}` : `thinking:${part.text}`))
        .join(',')

      return `${message.role}#${message.id}:${chatMessageText(message)}${extras ? `(${extras})` : ''}`
    })
    .join(' | ')

const promptAt = (messages: ChatMessage[], prompt: string) =>
  messages.findLastIndex(message => message.role === 'user' && chatMessageText(message).includes(prompt))

const partAt = (messages: ChatMessage[], kind: 'narration' | 'thinking' | 'tool') =>
  messages.findIndex(message => {
    if (kind === 'narration') {
      return message.role === 'assistant' && chatMessageText(message).includes(NARRATION)
    }

    if (kind === 'thinking') {
      return message.parts.some(part => part.type === 'reasoning' && part.text.includes(THINKING))
    }

    return message.parts.some(part => part.type === 'tool-call' && part.toolCallId === TOOL)
  })

/** The newest copy of `prompt` stays strictly above this turn's reply. */
const expectPromptAboveReply = (messages: ChatMessage[], prompt: string) => {
  const userAt = promptAt(messages, prompt)
  const narrationAt = partAt(messages, 'narration')
  const thinkingAt = partAt(messages, 'thinking')
  const toolAt = partAt(messages, 'tool')

  expect(userAt, dump(messages)).toBeGreaterThanOrEqual(0)
  expect(narrationAt, dump(messages)).toBeGreaterThan(userAt)
  expect(thinkingAt, dump(messages)).toBeGreaterThan(userAt)
  expect(toolAt, dump(messages)).toBeGreaterThan(userAt)
}

describe('ordinary fresh send', () => {
  beforeEach(() => {
    vi.useFakeTimers()
    localStorage.clear()
    $sessionStates.set({})
    setMessages([])
    setActiveSessionId(SID)
  })

  afterEach(() => {
    cleanup()
    clearInFlightTurnJournal(STORED)
    vi.clearAllTimers()
    vi.useRealTimers()
  })

  it('keeps a just-sent prompt above thinking, tools, and text through a mid-turn refresh', async () => {
    const h = mount()

    await h.submit()
    await h.send('message.start', { turn_id: 'turn-fresh' })
    await h.send('reasoning.delta', { text: THINKING })
    await h.send('tool.start', { name: 'terminal', tool_id: TOOL })
    await h.send('message.delta', { text: NARRATION })
    await flush()
    expectPromptAboveReply(h.state().messages, PROMPT)

    const live = h.state().messages

    const page: ChatMessage[] = [
      {
        id: 'row-2',
        role: 'user',
        rowId: 2,
        submissionId: 'sub-fresh',
        parts: [text(PROMPT)],
        timestamp: 2
      },
      {
        id: 'row-3',
        role: 'assistant',
        rowId: 3,
        parts: [
          { type: 'reasoning', text: THINKING },
          text(NARRATION),
          { type: 'tool-call', toolCallId: TOOL, toolName: 'terminal', argsText: '{}', args: {} }
        ],
        timestamp: 3
      }
    ]

    const refreshed = preserveLocalPendingTurnMessages(graftRefreshedTailOntoBackfill(page, live), live)

    h.update(state => ({ ...state, messages: refreshed }))
    expectPromptAboveReply(h.state().messages, PROMPT)

    await h.send('message.complete', { text: NARRATION })
    expectPromptAboveReply(h.state().messages, PROMPT)
    h.dispose()
  }, 30_000)

  it('a new turn does not paint into the assistant above the fresh prompt', async () => {
    const h = mount()

    await h.submit('earlier question', 'sub-earlier')
    await h.send('message.start', { turn_id: 'turn-earlier' })
    await h.send('message.delta', { text: 'older reply' })
    await flush()

    const streamId = h.state().streamId

    expect(streamId, dump(h.state().messages)).toBeTruthy()

    h.update(state => ({
      ...state,
      messages: [...state.messages, { id: 'user-sub-next', role: 'user', parts: [text(FRESH)], timestamp: 4 }]
    }))
    await h.send('message.start', { turn_id: 'turn-next' })
    await h.send('reasoning.delta', { text: THINKING })
    await h.send('tool.start', { name: 'terminal', tool_id: TOOL })
    await h.send('message.delta', { text: NARRATION })
    await flush()

    expectPromptAboveReply(h.state().messages, FRESH)
    expect(chatMessageText(h.state().messages.find(message => message.id === streamId)!)).not.toContain(NARRATION)
    h.dispose()
  }, 30_000)

  it('does not append a second prompt below a reply the page already stored', async () => {
    const h = mount()

    h.update(state => ({
      ...state,
      busy: false,
      awaitingResponse: false,
      streamId: 'assistant-already',
      messages: [
        { id: 'row-9', role: 'user', submissionId: 'sub-fresh', rowId: 9, parts: [text(PROMPT)], timestamp: 1 },
        {
          id: 'assistant-already',
          role: 'assistant',
          pending: true,
          parts: [
            { type: 'reasoning', text: THINKING },
            text(NARRATION),
            { type: 'tool-call', toolCallId: TOOL, toolName: 'terminal', argsText: '{}', args: {} }
          ],
          timestamp: 2
        }
      ]
    }))

    await h.submit()

    const messages = h.state().messages

    expect(messages.filter(message => message.role === 'user' && chatMessageText(message).includes(PROMPT))).toHaveLength(
      1
    )
    expectPromptAboveReply(messages, PROMPT)
    h.dispose()
  }, 30_000)

  it('finalizes a leftover pending assistant above a prompt the page already stored', async () => {
    // The stored prompt is already on screen. A pending bubble above it is not
    // this send's reply, whether or not it is still the stream target.
    for (const streamId of ['assistant-old', null] as const) {
      $sessionStates.set({})
      setMessages([])
      clearInFlightTurnJournal(STORED)

      const h = mount()

      h.update(state => ({
        ...state,
        busy: false,
        awaitingResponse: false,
        streamId,
        messages: [
          {
            id: 'assistant-old',
            role: 'assistant',
            pending: true,
            parts: [text('older reply')],
            timestamp: 1
          },
          { id: 'row-9', role: 'user', submissionId: 'sub-fresh', rowId: 9, parts: [text(PROMPT)], timestamp: 2 }
        ]
      }))

      await h.submit()

      const seeded = h.state().messages
      const older = seeded.find(message => message.id === 'assistant-old')

      expect(
        seeded.filter(message => message.role === 'user' && chatMessageText(message).includes(PROMPT)),
        dump(seeded)
      ).toHaveLength(1)
      expect(older?.pending, `${String(streamId)} ${dump(seeded)}`).toBe(false)
      expect(h.state().streamId).toBeNull()

      await h.send('message.start', { turn_id: 'turn-fresh' })
      await h.send('reasoning.delta', { text: THINKING })
      await h.send('tool.start', { name: 'terminal', tool_id: TOOL })
      await h.send('message.delta', { text: NARRATION })
      await flush()

      const messages = h.state().messages

      expectPromptAboveReply(messages, PROMPT)
      expect(chatMessageText(messages.find(message => message.id === 'assistant-old')!)).not.toContain(NARRATION)
      expect(messages.find(message => message.id === 'assistant-old')?.pending).toBe(false)
      h.dispose()
    }
  }, 30_000)

  it('keeps the running turn above a queued follow-up that has not started', async () => {
    const h = mount()

    await h.submit()
    await h.send('message.start', { turn_id: 'turn-fresh' })
    await h.send('message.delta', { text: 'older reply' })
    await flush()
    h.update(state => ({
      ...state,
      messages: [
        ...state.messages,
        { id: `user-queued-${SID}`, role: 'user', parts: [text('next question')], timestamp: 5 }
      ]
    }))
    await h.send('message.delta', { text: ' still this turn' })
    await h.send('reasoning.delta', { text: THINKING })
    await h.send('tool.start', { name: 'terminal', tool_id: 'still-1' })
    await flush()

    const messages = h.state().messages
    const queuedAt = messages.findIndex(message => message.id === `user-queued-${SID}`)

    const assistantAt = messages.findIndex(
      message => message.role === 'assistant' && chatMessageText(message).includes('still this turn')
    )

    expect(queuedAt, dump(messages)).toBeGreaterThan(assistantAt)
    expect(messages.at(-1)?.id).toBe(`user-queued-${SID}`)
    h.dispose()
  }, 30_000)

  it('continues a stopped reply when the next turn has no prompt after it', async () => {
    const h = mount()

    h.update(state => ({
      ...state,
      interrupted: false,
      sawAssistantPayload: true,
      streamId: 'assistant-stopped',
      messages: [
        {
          id: 'assistant-stopped',
          role: 'assistant',
          interrupted: true,
          pending: true,
          parts: [text('partial reply')]
        }
      ]
    }))
    await h.send('message.start', { turn_id: 'turn-continue' })
    await h.send('message.delta', { text: ' continues' })
    await flush()

    const messages = h.state().messages
    const assistants = messages.filter(message => message.role === 'assistant')

    expect(assistants, dump(messages)).toHaveLength(1)
    expect(assistants[0]?.id).toBe('assistant-stopped')
    expect(chatMessageText(assistants[0]!)).toContain('continues')
    expect(h.state().streamId).toBe('assistant-stopped')
    h.dispose()
  }, 30_000)
})

describe('overlayConcurrentMessageChanges during a fresh send', () => {
  const row = (message: ChatMessage) => message

  it('does not append the optimistic prompt below a fetched reply that already stored it', () => {
    const baseline = [
      row({ id: 'old-user', role: 'user', parts: [text('earlier')], timestamp: 1 }),
      row({ id: 'old-assistant', role: 'assistant', parts: [text('done')], timestamp: 2 })
    ]

    const storedUser = row({
      id: 'row-9',
      role: 'user',
      rowId: 9,
      submissionId: 'sub-fresh',
      parts: [text(PROMPT)],
      timestamp: 3
    })

    const storedAssistant = row({
      id: 'row-10',
      role: 'assistant',
      rowId: 10,
      parts: [
        { type: 'reasoning', text: THINKING },
        text(NARRATION),
        { type: 'tool-call', toolCallId: TOOL, toolName: 'terminal', argsText: '{}', args: {} }
      ],
      timestamp: 4
    })

    const optimistic = row({ id: 'user-sub-fresh', role: 'user', parts: [text(PROMPT)], timestamp: 3 })

    const live = row({
      id: 'assistant-stream-1',
      role: 'assistant',
      pending: true,
      parts: [text(NARRATION)],
      timestamp: 4
    })

    const overlaid = overlayConcurrentMessageChanges(
      [...baseline, storedUser, storedAssistant],
      baseline,
      [...baseline, optimistic, live]
    )

    expect(overlaid.filter(message => message.role === 'user' && chatMessageText(message).includes(PROMPT))).toHaveLength(
      1
    )
    expect(overlaid.some(message => message.id === 'user-sub-fresh')).toBe(false)
    expectPromptAboveReply(overlaid, PROMPT)
  })
})
