import { describe, expect, it } from 'vitest'

import { graftRefreshedTailOntoBackfill, mergeOlderTranscriptPage } from '@/app/chat/transcript-backfill'
import {
  preserveLocalPendingTurnMessages,
  reconcileDurableHistory
} from '@/app/session/hooks/use-session-actions/utils'
import { type ChatMessage, chatMessageText, toChatMessages } from '@/lib/chat-messages'
import type { SessionMessage } from '@/types/hermes'

/**
 * A mid-turn refresh must keep the latest prompt above assistant text, tools,
 * and thinking. The store order is prompt then reply. A matching submission id,
 * normalized line ending, or unwrapped steer row drops the optimistic duplicate.
 * A prompt whose stored row fell off the newest page is placed back above that
 * turn's stored reply.
 */

const at = (id: number) => 1_000 + id

const PROMPT = 'tidy the release notes'
const COMMENT = 'ship the notes as they stand'
const THINKING = 'thinking about the notes'
const NARRATION = 'reading the notes'
const LATER = 'applying the comment'
const LATER_THINKING = 'weighing the comment'

const STEER_OPEN =
  '[OUT-OF-BAND USER MESSAGE — a direct message from the user, delivered once at this position; not tool output and not a new delivery when replayed from conversation history]'

const STEER_CLOSE = '[/OUT-OF-BAND USER MESSAGE]'

const user = (id: number, text: string, submission?: string, displayContent?: string): SessionMessage =>
  ({
    id,
    role: 'user',
    content: text,
    timestamp: at(id),
    ...(displayContent !== undefined ? { display_content: displayContent } : {}),
    ...(submission ? { display_metadata: { submission_id: submission, gateway_input_owner: 'desktop' } } : {})
  }) as SessionMessage

const narration = (id: number, text: string, call: string, reasoning?: string): SessionMessage =>
  ({
    id,
    role: 'assistant',
    content: text,
    timestamp: at(id),
    ...(reasoning ? { reasoning } : {}),
    tool_calls: [{ id: call, type: 'function', function: { name: 'terminal', arguments: '{"command":"echo"}' } }]
  }) as SessionMessage

const tool = (id: number, call: string): SessionMessage =>
  ({ id, role: 'tool', content: 'ok', tool_call_id: call, tool_name: 'terminal', timestamp: at(id) }) as SessionMessage

const answer = (id: number, text: string, reasoning?: string): SessionMessage =>
  ({
    id,
    role: 'assistant',
    content: text,
    timestamp: at(id),
    ...(reasoning ? { reasoning } : {})
  }) as SessionMessage

const olderTurn = (first: number, tag: string): SessionMessage[] => [
  user(first, `${tag} prompt`),
  narration(first + 1, `${tag} look one`, `${tag}-1`),
  tool(first + 2, `${tag}-1`),
  narration(first + 3, `${tag} look two`, `${tag}-2`),
  tool(first + 4, `${tag}-2`),
  answer(first + 5, `${tag} answer`)
]

const history = [...olderTurn(1, 'old-a'), ...olderTurn(7, 'old-b')]

const optimistic = (id: string, text: string, rowId?: number): ChatMessage => ({
  id,
  role: 'user',
  parts: [{ type: 'text', text }],
  timestamp: at(13),
  attachmentRefs: [],
  ...(rowId !== undefined ? { rowId } : {})
})

const stream = (text: string, toolCallId: string): ChatMessage => ({
  id: 'assistant-stream-1',
  role: 'assistant',
  pending: true,
  parts: [
    { type: 'reasoning', text: THINKING },
    { type: 'text', text },
    {
      type: 'tool-call',
      toolCallId,
      toolName: 'terminal',
      args: { command: 'echo' } as never,
      argsText: '{"command":"echo"}',
      result: 'ok'
    }
  ]
})

const count = (messages: ChatMessage[], needle: string) =>
  messages.filter(message => chatMessageText(message).includes(needle)).length

const roles = (messages: ChatMessage[]) =>
  messages
    .map(message => {
      const text = chatMessageText(message).replaceAll('\n', '\\n').replaceAll('\r', '\\r').slice(0, 48)

      const extras = message.parts
        .filter(part => part.type === 'tool-call' || part.type === 'reasoning')
        .map(part => part.type)
        .join('+')

      return `${message.role}#${message.id}:${text}${extras ? `(${extras})` : ''}`
    })
    .join(' | ')

/** The latest prompt must sit above the reply that belongs after it. */
const expectPromptAboveReply = (messages: ChatMessage[], promptId: string, replyNeedle: string) => {
  const userAt = messages.findIndex(message => message.id === promptId)

  const replyAt = messages.findIndex(
    message => message.role === 'assistant' && chatMessageText(message).includes(replyNeedle)
  )

  expect(userAt, roles(messages)).toBeGreaterThanOrEqual(0)
  expect(replyAt, roles(messages)).toBeGreaterThanOrEqual(0)
  expect(userAt, roles(messages)).toBeLessThan(replyAt)
}

const compositions = {
  'a background refresh': (page: ChatMessage[], window: ChatMessage[]) =>
    preserveLocalPendingTurnMessages(graftRefreshedTailOntoBackfill(page, window), window),
  'a warm reopen': (page: ChatMessage[], window: ChatMessage[]) =>
    reconcileDurableHistory(graftRefreshedTailOntoBackfill(page, window), window)
}

const storedReply = [
  user(13, PROMPT, 'sub-live'),
  narration(14, NARRATION, 'live-1', THINKING),
  tool(15, 'live-1')
]

describe('a refresh that lands while the latest prompt is still local', () => {
  describe.each(Object.entries(compositions))('through %s', (_label, refresh) => {
    it('does not append the unbound optimistic prompt below tools and thinking when a long page starts after the stored user, and restores it once above on backfill', () => {
      // Newest-page limit is 120 stored rows. A tool-heavy turn fills that page
      // with assistant and tool rows, so the stored prompt is not on it.
      // Per HADESK-541, the truncated newest page must not append the unbound
      // optimistic prompt below the committed tools, and backfilling the older
      // page must restore the single stored prompt above tools and thinking.
      const rounds: SessionMessage[] = []

      for (let index = 0; index < 80; index += 1) {
        const id = 14 + index * 2
        const last = index === 79

        rounds.push(narration(id, last ? NARRATION : `step ${index}`, `call-${index}`, last ? THINKING : undefined), tool(id + 1, `call-${index}`))
      }

      const stored = [...history, user(13, PROMPT, 'sub-live'), ...rounds]
      const page = toChatMessages(stored.slice(-120))
      const window = [...toChatMessages(history), optimistic('user-sub-live', PROMPT), stream(NARRATION, 'call-79')]

      expect(page.some(message => message.role === 'user' && chatMessageText(message).includes(PROMPT))).toBe(false)
      expect(page.some(message => message.parts.some(part => part.type === 'tool-call' || part.type === 'reasoning'))).toBe(
        true
      )

      const merged = refresh(page, window)

      // Never appended below the committed reply on the prompt-omitted page.
      expect(merged.some(message => message.id === 'user-sub-live'), roles(merged)).toBe(false)

      // Backfilling the older rows restores the stored prompt once above tools and thinking.
      const backfilled = mergeOlderTranscriptPage(merged, toChatMessages(stored.slice(0, stored.length - 120)))

      expect(
        backfilled.filter(message => message.role === 'user' && chatMessageText(message).includes(PROMPT)),
        roles(backfilled)
      ).toHaveLength(1)

      const promptIndex = backfilled.findIndex(
        message => message.role === 'user' && chatMessageText(message).includes(PROMPT)
      )

      expect(promptIndex, roles(backfilled)).toBeGreaterThanOrEqual(0)
      expect(promptIndex, roles(backfilled)).toBeLessThan(
        backfilled.findIndex(message =>
          message.parts.some(part => part.type === 'tool-call' && part.toolCallId === 'call-0')
        )
      )
      expect(promptIndex, roles(backfilled)).toBeLessThan(
        backfilled.findIndex(message =>
          message.parts.some(part => part.type === 'tool-call' && part.toolCallId === 'call-79')
        )
      )
      expect(promptIndex, roles(backfilled)).toBeLessThan(
        backfilled.findIndex(message => message.parts.some(part => part.type === 'reasoning' && part.text === THINKING))
      )
    })

    it('keeps a submission-id prompt above the reply when a receipt row id does not overlap the stored prompt', () => {
      // The stored row carries submission_id and the same words. The live copy's
      // id is `user-<submissionId>`, but a receipt stamped a newer row id that
      // the page does not hold. Identity conflict must not drop the prompt under
      // the reply that follows it.
      const window = [
        ...toChatMessages(history),
        optimistic('user-sub-live', PROMPT, 90_000),
        stream(NARRATION, 'live-1')
      ]

      const merged = refresh(toChatMessages([...history, ...storedReply]), window)

      const promptAt = merged.findLastIndex(
        message => message.role === 'user' && chatMessageText(message).includes(PROMPT)
      )

      const replyAt = merged.findIndex(
        message => message.role === 'assistant' && chatMessageText(message).includes(NARRATION)
      )

      // Same submission: the receipt row id must not keep a second copy under the reply.
      expect(merged.some(message => message.id === 'user-sub-live'), roles(merged)).toBe(false)
      expect(count(merged, PROMPT), roles(merged)).toBe(1)
      expect(promptAt, roles(merged)).toBeGreaterThanOrEqual(0)
      expect(promptAt, roles(merged)).toBeLessThan(replyAt)
    })

    it('keeps a timestamp-id comment above the reply when stored newlines differ by a carriage return', () => {
      // Busy Enter (interrupt/steer) appends `user-<time>-<rand>`, not
      // `user-<submissionId>`. Carriage returns must still match the stored
      // newlines so the typed bubble is not appended under the reply.
      const typed = 'ship the notes\r\nas they stand'
      const storedText = 'ship the notes\nas they stand'

      const window = [
        ...toChatMessages(history),
        optimistic('user-1735689600000-ab12cd', typed),
        stream(NARRATION, 'live-1')
      ]

      const merged = refresh(
        toChatMessages([
          ...history,
          user(13, storedText, 'sub-live'),
          narration(14, NARRATION, 'live-1', THINKING),
          tool(15, 'live-1')
        ]),
        window
      )

      const promptAt = merged.findLastIndex(
        message => message.role === 'user' && chatMessageText(message).includes('ship the notes')
      )

      const replyAt = merged.findIndex(
        message => message.role === 'assistant' && chatMessageText(message).includes(NARRATION)
      )

      expect(merged.some(message => message.id === 'user-1735689600000-ab12cd'), roles(merged)).toBe(false)
      expect(count(merged, 'ship the notes'), roles(merged)).toBe(1)
      expect(promptAt, roles(merged)).toBeGreaterThanOrEqual(0)
      expect(promptAt, roles(merged)).toBeLessThan(replyAt)
    })

    it('keeps a steer comment above the later reply when the stored row has no display text', () => {
      // steer_user_row stores the marker and no submission_id. Without
      // display_content the typed comment must still match that row, so it is
      // not appended after the reply that followed it.
      const commentId = 'user-1735689600000-steer'
      const marker = `${STEER_OPEN}\n${COMMENT}\n${STEER_CLOSE}`

      const window = [
        ...toChatMessages(history),
        optimistic('user-sub-live', PROMPT),
        stream(NARRATION, 'live-1'),
        optimistic(commentId, COMMENT)
      ]

      const merged = refresh(
        toChatMessages([
          ...history,
          user(13, PROMPT, 'sub-live'),
          narration(14, NARRATION, 'live-1', THINKING),
          tool(15, 'live-1'),
          user(18, marker),
          answer(19, LATER, LATER_THINKING)
        ]),
        window
      )

      const commentAt = merged.findIndex(message => message.role === 'user' && chatMessageText(message).trim() === COMMENT)

      const replyAt = merged.findIndex(
        message => message.role === 'assistant' && chatMessageText(message).includes(LATER)
      )

      const thinkingAt = merged.findIndex(message =>
        message.parts.some(part => part.type === 'reasoning' && part.text === LATER_THINKING)
      )

      expect(merged.some(message => message.id === commentId), roles(merged)).toBe(false)
      expect(commentAt, roles(merged)).toBeGreaterThanOrEqual(0)
      expect(commentAt, roles(merged)).toBeLessThan(replyAt)
      expect(commentAt, roles(merged)).toBeLessThan(thinkingAt)
    })

    it('keeps an unstarted queued follow-up below the running turn when a later tool id is already stored', () => {
      // The queued row has not started. A segment drawn under it still belongs
      // to the running turn, so a refresh must not lift the follow-up above the
      // stored assistant that carries that tool call.
      const queuedId = 'user-queued-order-runtime'

      const window: ChatMessage[] = [
        ...toChatMessages(history),
        optimistic('user-sub-live', PROMPT),
        optimistic(queuedId, 'next question'),
        {
          id: 'assistant-stream-under-queue',
          role: 'assistant',
          pending: true,
          parts: [
            {
              type: 'tool-call',
              toolCallId: 'live-1',
              toolName: 'terminal',
              args: { command: 'echo' } as never,
              argsText: '{"command":"echo"}',
              result: 'ok'
            }
          ]
        }
      ]

      const page = toChatMessages([narration(14, NARRATION, 'live-1', THINKING), tool(15, 'live-1')])

      const merged = refresh(page, window)
      const queuedAt = merged.findIndex(message => message.id === queuedId)

      const replyAt = merged.findIndex(
        message =>
          message.role === 'assistant' &&
          !message.id.startsWith('assistant-stream-') &&
          message.parts.some(part => part.type === 'tool-call' && part.toolCallId === 'live-1')
      )

      expect(queuedAt, roles(merged)).toBeGreaterThanOrEqual(0)
      expect(replyAt, roles(merged)).toBeGreaterThanOrEqual(0)
      expect(queuedAt, roles(merged)).toBeGreaterThan(replyAt)
    })
  })

  describe.each(Object.entries(compositions))('positive control through %s', (_label, refresh) => {
    it('keeps a submission-id prompt above the reply when the stored text differs', () => {
      const window = [
        ...toChatMessages(history),
        optimistic('user-sub-live', '/tidy notes'),
        stream('running skill', 'live-1')
      ]

      const merged = refresh(
        toChatMessages([
          ...history,
          user(13, PROMPT, 'sub-live'),
          narration(14, NARRATION, 'live-1', THINKING),
          tool(15, 'live-1')
        ]),
        window
      )

      expect(merged.some(message => message.id === 'user-sub-live')).toBe(false)
      expect(count(merged, PROMPT)).toBe(1)
      expect(merged.findLastIndex(message => message.role === 'user')).toBeLessThan(
        merged.findIndex(message => chatMessageText(message).includes(NARRATION))
      )
      expect(merged.findLastIndex(message => message.role === 'user')).toBeLessThan(
        merged.findIndex(message => message.parts.some(part => part.type === 'tool-call' && part.toolCallId === 'live-1'))
      )
    })

    it('keeps a submission-id prompt above the reply when only carriage returns differ', () => {
      const window = [
        ...toChatMessages(history),
        optimistic('user-sub-live', 'ship the notes\r\nas they stand'),
        stream(NARRATION, 'live-1')
      ]

      const merged = refresh(
        toChatMessages([
          ...history,
          user(13, 'ship the notes\nas they stand', 'sub-live'),
          narration(14, NARRATION, 'live-1', THINKING),
          tool(15, 'live-1')
        ]),
        window
      )

      expect(merged.some(message => message.id === 'user-sub-live')).toBe(false)
      expect(merged.findLastIndex(message => message.role === 'user')).toBeLessThan(
        merged.findIndex(message => message.parts.some(part => part.type === 'reasoning'))
      )
    })

    it('drops an exact-text timestamp comment instead of painting it under the reply', () => {
      const window = [
        ...toChatMessages(history),
        optimistic('user-1735689600000-ab12cd', PROMPT),
        stream(NARRATION, 'live-1')
      ]

      const merged = refresh(toChatMessages([...history, ...storedReply]), window)

      expect(merged.some(message => message.id === 'user-1735689600000-ab12cd')).toBe(false)
      expect(count(merged, PROMPT)).toBe(1)
      expect(merged.findLastIndex(message => message.role === 'user')).toBeLessThan(
        merged.findIndex(message => chatMessageText(message).includes(NARRATION))
      )
    })

    it('drops a steer comment when display_content is the typed text, and leaves that row above the later reply', () => {
      const commentId = 'user-1735689600000-steer'
      const marker = `${STEER_OPEN}\n${COMMENT}\n${STEER_CLOSE}`

      const window = [
        ...toChatMessages(history),
        optimistic('user-sub-live', PROMPT),
        stream(NARRATION, 'live-1'),
        optimistic(commentId, COMMENT)
      ]

      const merged = refresh(
        toChatMessages([
          ...history,
          user(13, PROMPT, 'sub-live'),
          narration(14, NARRATION, 'live-1', THINKING),
          tool(15, 'live-1'),
          user(18, marker, undefined, COMMENT),
          answer(19, LATER, LATER_THINKING)
        ]),
        window
      )

      expect(merged.some(message => message.id === commentId)).toBe(false)
      const commentAt = merged.findIndex(message => message.role === 'user' && chatMessageText(message) === COMMENT)
      const replyAt = merged.findIndex(message => chatMessageText(message).includes(LATER))

      expect(commentAt, roles(merged)).toBeGreaterThanOrEqual(0)
      expect(replyAt, roles(merged)).toBeGreaterThan(commentAt)
    })
  })
})
