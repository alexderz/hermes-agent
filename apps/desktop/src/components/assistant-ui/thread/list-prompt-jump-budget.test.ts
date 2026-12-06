import { describe, expect, it } from 'vitest'

import { planPromptJumpMount } from './transcript-window'

const weights = (count: number, each = 30) => Array.from({ length: count }, () => each)

describe('planPromptJumpMount', () => {
  it('mounts a nearby hidden prompt without the whole retained transcript', () => {
    const plan = planPromptJumpMount({
      hiddenCount: 14,
      paneBudget: 600,
      renderBudget: 600,
      targetIndex: 10,
      weights: weights(20, 80)
    })

    expect(plan).toEqual({ kind: 'mount', budget: 800 })
  })

  it('sends a far in-memory prompt to the history window instead of mounting every later row', () => {
    const plan = planPromptJumpMount({
      hiddenCount: 90,
      paneBudget: 600,
      renderBudget: 600,
      targetIndex: 2,
      weights: weights(100, 40)
    })

    expect(plan).toEqual({ kind: 'history' })
  })

  it('mounts a heavy bounded history page instead of asking for another around-page', () => {
    const plan = planPromptJumpMount({
      boundedPage: true,
      hiddenCount: 18,
      paneBudget: 600,
      renderBudget: 600,
      targetIndex: 1,
      weights: weights(20, 90)
    })

    expect(plan).toEqual({ kind: 'mount', budget: 19 * 90 })
  })

  it('does not mount every hidden predecessor when the target is already on screen', () => {
    const plan = planPromptJumpMount({
      hiddenCount: 4,
      paneBudget: 600,
      renderBudget: 600,
      targetIndex: 8,
      weights: weights(12, 40)
    })

    expect(plan).toEqual({ kind: 'ready' })
  })
})
