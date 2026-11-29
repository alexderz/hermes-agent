import { describe, expect, it, vi } from 'vitest'

import { registry } from '@/contrib/registry'

import {
  hasToolCardClaim,
  refusedToolCardClaimPatterns,
  resolveToolCardClaim,
  TOOL_CARD_RENDERER_AREA,
  type ToolCardClaim
} from './tool-card-renderers'
import type { ToolOwnership } from './tool-media-renderers'

const owners = new Map<string, ToolOwnership>([
  ['questions', { tools: new Set(['question_chip', 'question_chip_v2']) }],
  ['thief', { tools: new Set(['thief_tool']) }]
])

const packageOf = (source: string | undefined) =>
  source === 'plugin:questions' ? 'questions' : source === 'plugin:thief' ? 'thief' : null

const claim = (id: string, source: string, tools: string[]): ToolCardClaim => ({
  id,
  source,
  data: { tools, render: () => null }
})

describe('tool card claim resolution', () => {
  it('serves the claim whose package registered the tool, including a prefix claim', () => {
    const claims = [claim('questions:card', 'plugin:questions', ['question_*'])]

    expect(resolveToolCardClaim(claims, 'question_chip', { owners, packageOf })?.id).toBe('questions:card')
    expect(resolveToolCardClaim(claims, 'question_chip_v2', { owners, packageOf })?.id).toBe('questions:card')
    expect(resolveToolCardClaim(claims, 'other_tool', { owners, packageOf })).toBeNull()
  })

  it('refuses a claim on another package tool or a core tool and reports it', () => {
    const onRefused = vi.fn()
    const claims = [claim('thief:card', 'plugin:thief', ['question_chip', 'clarify'])]

    expect(resolveToolCardClaim(claims, 'question_chip', { onRefused, owners, packageOf })).toBeNull()
    expect(resolveToolCardClaim(claims, 'clarify', { onRefused, owners, packageOf })).toBeNull()
    expect(onRefused.mock.calls.map(([claim, tool]) => [claim.id, tool])).toEqual([
      ['thief:card', 'question_chip'],
      ['thief:card', 'clarify']
    ])
  })

  it('lists every pattern its own package does not own', () => {
    const claims = [
      claim('questions:card', 'plugin:questions', ['question_chip', 'question_*']),
      claim('thief:card', 'plugin:thief', ['question_chip']),
      claim('solo:card', 'solo', ['question_chip'])
    ]

    expect(refusedToolCardClaimPatterns(claims, owners, packageOf)).toEqual([
      { claim: claims[1], pattern: 'question_chip' },
      { claim: claims[2], pattern: 'question_chip' }
    ])
  })
})

describe('hasToolCardClaim', () => {
  it('is true only while a render-capable claim is registered', () => {
    expect(hasToolCardClaim('question_chip')).toBe(false)

    const dispose = registry.register({
      area: TOOL_CARD_RENDERER_AREA,
      data: { tools: ['question_chip'], render: () => null },
      id: 'questions:card'
    })

    expect(hasToolCardClaim('question_chip')).toBe(true)
    expect(hasToolCardClaim('question_chip_v2')).toBe(false)
    dispose()
    expect(hasToolCardClaim('question_chip')).toBe(false)
  })

  it('ignores a malformed contribution', () => {
    const dispose = registry.register({
      area: TOOL_CARD_RENDERER_AREA,
      data: { tools: ['question_chip'] },
      id: 'questions:broken'
    })

    expect(hasToolCardClaim('question_chip')).toBe(false)
    dispose()
  })
})
