import { describe, expect, it } from 'vitest'

import { applyStoredToolResult, toolCallOwnerIndex, toolCallOwnerMessageId } from './tool-parts'
import type { ChatMessage, ChatMessagePart } from './types'

function toolPart(toolCallId: string, extra: Partial<Extract<ChatMessagePart, { type: 'tool-call' }>> = {}): ChatMessagePart {
  return {
    type: 'tool-call',
    toolCallId,
    toolName: 'terminal',
    args: {},
    argsText: '{}',
    ...extra
  }
}

function message(
  id: string,
  parts: ChatMessagePart[],
  extra: Partial<ChatMessage> = {}
): ChatMessage {
  return { id, role: 'assistant', parts, ...extra }
}

const payload = (tool_id: string) => ({ tool_id, name: 'terminal' })

describe('toolCallOwnerMessageId index', () => {
  it('matches a backward scan: latest unresolved call wins, and non-tool or finished parts do not', () => {
    const messages = [
      message('older', [toolPart('dup'), { type: 'text', text: 'note' }]),
      message('done', [toolPart('dup', { result: 'finished' })]),
      message('latest', [toolPart('other'), toolPart('dup', { completedAt: 1 })])
    ]

    expect(toolCallOwnerMessageId(messages, payload('dup'), 'complete')).toBe('latest')
    expect(toolCallOwnerMessageId(messages, payload('missing'), 'complete')).toBeNull()
    expect(toolCallOwnerMessageId(messages, {}, 'complete')).toBeNull()
    expect(toolCallOwnerMessageId(messages, { tool_id: '' }, 'running')).toBeNull()
  })

  it('keeps a sealed running call only when that row is still in flight', () => {
    const messages = [
      message('settled', [toolPart('again', { completedAt: 1 })]),
      message('live', [toolPart('again', { completedAt: 2 })], { pending: true })
    ]

    expect(toolCallOwnerMessageId(messages, payload('again'), 'running')).toBe('live')
    expect(toolCallOwnerMessageId(messages, payload('again'), 'running', 'live')).toBe('live')
    expect(toolCallOwnerMessageId([messages[0]], payload('again'), 'running', 'settled')).toBeNull()
  })

  it('reuses one index for repeated lookups on the same snapshot', () => {
    const messages = [message('older', [toolPart('call-1')]), message('newer', [toolPart('call-1')])]

    expect(toolCallOwnerIndex(messages)).toBeUndefined()
    expect(toolCallOwnerMessageId(messages, payload('call-1'), 'complete')).toBe('newer')

    const index = toolCallOwnerIndex(messages)

    expect(index?.get('call-1')).toBe('newer')
    expect(toolCallOwnerMessageId(messages, payload('call-1'), 'complete')).toBe('newer')
    expect(toolCallOwnerMessageId(messages, payload('call-1'), 'running')).toBe('newer')
    expect(toolCallOwnerIndex(messages)).toBe(index)
  })

  it('builds a fresh index when the snapshot array is replaced', () => {
    const messages = [message('older', [toolPart('call-1')]), message('newer', [toolPart('call-1')])]

    toolCallOwnerMessageId(messages, payload('call-1'), 'complete')
    const cached = toolCallOwnerIndex(messages)
    const next = messages.slice(0, 1)

    expect(toolCallOwnerMessageId(next, payload('call-1'), 'complete')).toBe('older')
    expect(toolCallOwnerIndex(next)).not.toBe(cached)
    expect(toolCallOwnerIndex(messages)).toBe(cached)
  })

  it('drops a cached index when a stored result mutates that same array', () => {
    const messages = [message('owner', [toolPart('call-1')])]

    expect(toolCallOwnerMessageId(messages, payload('call-1'), 'complete')).toBe('owner')
    expect(toolCallOwnerIndex(messages)?.get('call-1')).toBe('owner')

    const applied = applyStoredToolResult(messages, {
      content: 'stored',
      role: 'tool',
      tool_call_id: 'call-1',
      tool_name: 'terminal'
    })

    expect(applied).toBe(true)
    expect(toolCallOwnerIndex(messages)).toBeUndefined()
    expect(toolCallOwnerMessageId(messages, payload('call-1'), 'complete')).toBeNull()
  })
})
