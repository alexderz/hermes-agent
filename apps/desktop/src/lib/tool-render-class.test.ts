import { afterEach, describe, expect, it } from 'vitest'

import { registry } from '@/contrib/registry'

import { TOOL_CARD_RENDERER_AREA } from './tool-card-renderers'
import { isCardTool, isSilentTool } from './tool-render-class'

const disposers: (() => void)[] = []

afterEach(() => disposers.splice(0).forEach(dispose => dispose()))

describe('tool render class', () => {
  it('classifies a contributed tool as a card so tool progress cannot fold it away', () => {
    expect(isCardTool('question_chip')).toBe(false)

    disposers.push(
      registry.register({
        area: TOOL_CARD_RENDERER_AREA,
        data: { tools: ['question_chip'], render: () => null },
        id: 'questions:card'
      })
    )

    expect(isCardTool('question_chip')).toBe(true)
    expect(isCardTool('question_chip_v2')).toBe(false)
  })

  it('keeps the built-in file-edit, core-card and silent classifications', () => {
    expect(isCardTool('edit_file')).toBe(true)
    expect(isCardTool('clarify')).toBe(true)
    expect(isCardTool('manage_connections')).toBe(true)
    expect(isSilentTool('todo')).toBe(true)
    expect(isCardTool('terminal')).toBe(false)
  })

  it('forgets a claim once its contribution is removed', () => {
    const dispose = registry.register({
      area: TOOL_CARD_RENDERER_AREA,
      data: { tools: ['question_chip'], render: () => null },
      id: 'questions:card'
    })

    expect(isCardTool('question_chip')).toBe(true)
    dispose()
    expect(isCardTool('question_chip')).toBe(false)
  })
})
