import type { GatewayEventName } from '@hermes/shared'
import { QueryClient } from '@tanstack/react-query'
import { act, cleanup, renderHook } from '@testing-library/react'
import { useRef } from 'react'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'

import { type ChatMessage, chatMessageText } from '@/lib/chat-messages'
import { clearInFlightTurnJournal } from '@/lib/inflight-turn-journal'
import { setActiveSessionId, setMessages } from '@/store/session'
import { $sessionStates } from '@/store/session-states'

import { useMessageStream } from '../use-message-stream'
import { useSessionStateCache } from '../use-session-state-cache'

import { usePromptActions } from './index'

/**
 * RED on df12d150f4: a comment entered while a turn is running stays at the
 * bottom, and assistant text, tools, and thinking that arrive after it paint
 * into the bubble above it.
 *
 * An accepted interrupt or steer, whether the gateway answers redirected or
 * queued, seals the live bubble. Text, tools, and thinking that arrive after
 * the comment render below it.
 */

const SID = 'order-runtime'
const STORED = 'order-stored'
const COMMENT = 'ship the notes as they stand'
const EARLY = 'reading the notes'
const LATER = 'applying the comment'
const LATER_THINKING = 'weighing the comment'

const noop = async () => undefined

let redirectStatus: 'queued' | 'redirected' = 'queued'

const requestGateway = async <T,>(method: string, params?: Record<string, unknown>): Promise<T> =>
  (method === 'prompt.submit'
    ? { admission_id: params?.submission_id, session_id: SID, status: 'started' }
    : { status: redirectStatus }) as T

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
      getRouteToken: () => 'order-route',
      handleSkinCommand: () => '',
      openMemoryGraph: () => undefined,
      openPickedSession: noop,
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
    redirect: (mode: 'interrupt' | 'steer') =>
      act(async () => {
        expect(await hook.result.current.actions.redirectPrompt(COMMENT, mode)).toBe(true)
      }),
    send: (type: GatewayEventName, payload: Record<string, unknown> = {}) =>
      act(() => {
        hook.result.current.stream.handleGatewayEvent({ type, payload, session_id: SID })
      }),
    state: () => hook.result.current.cache.sessionStateByRuntimeIdRef.current.get(SID)!,
    submit: () =>
      act(async () => {
        expect(await hook.result.current.actions.submitText('tidy the release notes', { attachments: [] })).toBe(true)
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

const indexes = (messages: ChatMessage[]) => ({
  commentAt: messages.findIndex(message => message.role === 'user' && chatMessageText(message).includes(COMMENT)),
  earlyAt: messages.findIndex(message => message.role === 'assistant' && chatMessageText(message).includes(EARLY)),
  laterAt: messages.findIndex(
    message =>
      message.role === 'assistant' &&
      (chatMessageText(message).includes(LATER) ||
        message.parts.some(part => part.type === 'reasoning' && part.text.includes(LATER_THINKING)) ||
        message.parts.some(part => part.type === 'tool-call' && part.toolCallId === 'after-comment'))
  )
})

async function streamThenComment(h: ReturnType<typeof mount>, mode: 'interrupt' | 'steer') {
  await h.submit()
  await h.send('message.start')
  await h.send('message.delta', { text: EARLY })
  await h.send('reasoning.delta', { text: 'thinking about the notes' })
  await h.send('tool.start', { name: 'terminal', tool_id: 'live-1' })
  await flush()
  await h.redirect(mode)
  await h.send('message.delta', { text: LATER })
  await h.send('reasoning.delta', { text: LATER_THINKING })
  await h.send('tool.start', { name: 'terminal', tool_id: 'after-comment' })
  await flush()
}

beforeEach(() => {
  vi.useFakeTimers()
  localStorage.clear()
  $sessionStates.set({})
  setMessages([])
  setActiveSessionId(SID)
  redirectStatus = 'queued'
})

afterEach(() => {
  cleanup()
  clearInFlightTurnJournal(STORED)
  vi.clearAllTimers()
  vi.useRealTimers()
})

it('interrupt accepted as queued paints later text, tools, and thinking below the comment', async () => {
  redirectStatus = 'queued'
  const h = mount()

  await streamThenComment(h, 'interrupt')

  const messages = h.state().messages
  const { commentAt, earlyAt, laterAt } = indexes(messages)

  expect(earlyAt, dump(messages)).toBeGreaterThanOrEqual(0)
  expect(commentAt, dump(messages)).toBeGreaterThan(earlyAt)
  expect(laterAt, dump(messages)).toBeGreaterThanOrEqual(0)
  expect(commentAt, dump(messages)).toBeLessThan(laterAt)
  h.dispose()
}, 30_000)

it('steer accepted as redirected paints later text, tools, and thinking below the comment', async () => {
  redirectStatus = 'redirected'
  const h = mount()

  await streamThenComment(h, 'steer')

  const messages = h.state().messages
  const { commentAt, earlyAt, laterAt } = indexes(messages)

  expect(earlyAt, dump(messages)).toBeGreaterThanOrEqual(0)
  expect(commentAt, dump(messages)).toBeGreaterThan(earlyAt)
  expect(laterAt, dump(messages)).toBeGreaterThanOrEqual(0)
  expect(commentAt, dump(messages)).toBeLessThan(laterAt)
  h.dispose()
}, 30_000)

it('interrupt accepted as redirected paints the later reply below the comment', async () => {
  redirectStatus = 'redirected'
  const h = mount()

  await streamThenComment(h, 'interrupt')

  const messages = h.state().messages
  const { commentAt, earlyAt, laterAt } = indexes(messages)

  expect(commentAt, dump(messages)).toBeGreaterThan(earlyAt)
  expect(laterAt, dump(messages)).toBeGreaterThan(commentAt)
  expect(h.state().streamId).not.toBe(messages[earlyAt]?.id)
  h.dispose()
}, 30_000)

it('steer accepted as queued paints the later reply below the comment', async () => {
  redirectStatus = 'queued'
  const h = mount()

  await streamThenComment(h, 'steer')

  const messages = h.state().messages
  const { commentAt, earlyAt, laterAt } = indexes(messages)

  expect(commentAt, dump(messages)).toBeGreaterThan(earlyAt)
  expect(laterAt, dump(messages)).toBeGreaterThan(commentAt)
  h.dispose()
}, 30_000)
