// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from 'vitest'

import {
  alreadyAtLanding,
  measurePromptJumpLanding,
  PROMPT_JUMP_SLACK_EPSILON_PX,
  promptJumpLanding,
  readPromptOuterTop
} from './prompt-jump-geometry'

const rect = (top: number, height = 32) =>
  ({
    top,
    bottom: top + height,
    left: 0,
    right: 200,
    width: 200,
    height,
    x: 0,
    y: top,
    toJSON: () => ({})
  }) as DOMRect

function landingFor(overlayGapPx: number, clearancePadPx: number, showEarlierBlockPx = 0) {
  return promptJumpLanding({
    insetPx: 3.68,
    overlayGapPx,
    pillHeightPx: 32,
    showEarlierBlockPx,
    clearancePadPx
  })
}

describe('prompt jump landing band', () => {
  it('keeps an exact land inside the closed band for every pad', () => {
    expect(PROMPT_JUMP_SLACK_EPSILON_PX).toBe(4)

    const recommended = landingFor(0, 8)
    expect(recommended.pillTop).toBeCloseTo(3.68)
    expect(recommended.landingOffset).toBeCloseTo(43.68)
    expect(recommended.topEdgeSlack).toBeCloseTo(47.68)
    expect(alreadyAtLanding(100 + recommended.landingOffset, 100, recommended)).toBe(true)

    const variantA = landingFor(4, 4)
    expect(variantA.landingOffset).toBeCloseTo(43.68)
    expect(alreadyAtLanding(100 + variantA.landingOffset, 100, variantA)).toBe(true)

    const variantC = landingFor(8, 12)
    expect(variantC.landingOffset).toBeCloseTo(55.68)
    expect(alreadyAtLanding(100 + variantC.landingOffset, 100, variantC)).toBe(true)
  })

  it('rejects the rail threshold and a prompt five pixels off the line', () => {
    for (const landing of [landingFor(0, 8), landingFor(4, 4), landingFor(8, 12)]) {
      expect(alreadyAtLanding(100 + 8, 100, landing)).toBe(false)
      expect(alreadyAtLanding(100 + landing.landingOffset + 5, 100, landing)).toBe(false)
      expect(alreadyAtLanding(100 + landing.landingOffset - 5, 100, landing)).toBe(false)
    }
  })

  it('moves the line with clearancePad and still accepts the exact land', () => {
    const moved = landingFor(0, 20)
    const recommended = landingFor(0, 8)

    expect(moved.landingOffset).toBeCloseTo(recommended.landingOffset + 12)
    expect(moved.clearancePad).toBe(20)
    expect(alreadyAtLanding(50 + moved.landingOffset, 50, moved)).toBe(true)
    expect(alreadyAtLanding(50 + recommended.landingOffset, 50, moved)).toBe(false)
  })

  it('lengthens the offset by showEarlierBlock and still accepts the exact land', () => {
    const withBlock = landingFor(0, 8, 46)
    const recommended = landingFor(0, 8)

    expect(withBlock.landingOffset).toBeCloseTo(recommended.landingOffset + 46)
    expect(withBlock.showEarlierBlock).toBe(46)
    expect(alreadyAtLanding(20 + withBlock.landingOffset, 20, withBlock)).toBe(true)
  })

  it('treats a top clamp as landed only when the scroller is already at the top', () => {
    const landing = landingFor(0, 8)

    // contentY 32, scrolled 173px into the reply: outer = -141. Another land can still write scrollTop 0.
    expect(alreadyAtLanding(-141, 0, landing, 173)).toBe(false)
    expect(alreadyAtLanding(32 - 800, 0, landing, 800)).toBe(false)
    expect(alreadyAtLanding(32, 0, landing, PROMPT_JUMP_SLACK_EPSILON_PX + 1)).toBe(false)

    // At the top, the box still sits above the band because scrollTop cannot go negative.
    expect(alreadyAtLanding(32, 0, landing, 0)).toBe(true)
    expect(alreadyAtLanding(32, 0, landing, PROMPT_JUMP_SLACK_EPSILON_PX)).toBe(true)

    // At the top, but the box can still be pulled up onto the line.
    expect(alreadyAtLanding(landing.topEdgeSlack + 1, 0, landing, 0)).toBe(false)
  })
})

describe('readPromptOuterTop', () => {
  afterEach(() => {
    document.body.replaceChildren()
    vi.restoreAllMocks()
  })

  it('reads the message group, then the turn pair, then the message, and ignores the bubble', () => {
    const viewport = document.createElement('div')
    const other = document.createElement('div')
    document.body.append(viewport, other)

    const group = document.createElement('div')
    group.dataset.slot = 'aui_message-group'
    const pair = document.createElement('div')
    pair.dataset.slot = 'aui_turn-pair'
    const message = document.createElement('div')
    message.dataset.messageId = 'prompt-1'
    const bubble = document.createElement('div')
    bubble.dataset.slot = 'aui_user-bubble'
    message.append(bubble)
    pair.append(message)
    group.append(pair)
    viewport.append(group)

    const duplicate = message.cloneNode(true) as HTMLElement
    other.append(duplicate)

    const groupRect = vi.spyOn(group, 'getBoundingClientRect').mockReturnValue(rect(43.68, 120))
    const pairRect = vi.spyOn(pair, 'getBoundingClientRect').mockReturnValue(rect(50, 80))
    const bubbleRect = vi.spyOn(bubble, 'getBoundingClientRect').mockReturnValue(rect(60, 40))
    vi.spyOn(duplicate, 'getBoundingClientRect').mockReturnValue(rect(999, 40))

    expect(readPromptOuterTop(viewport, 'prompt-1')).toBe(43.68)
    expect(groupRect).toHaveBeenCalled()
    expect(pairRect).not.toHaveBeenCalled()
    expect(bubbleRect).not.toHaveBeenCalled()

    group.removeAttribute('data-slot')
    expect(readPromptOuterTop(viewport, 'prompt-1')).toBe(50)
    expect(bubbleRect).not.toHaveBeenCalled()

    pair.removeAttribute('data-slot')
    const messageRect = vi.spyOn(message, 'getBoundingClientRect').mockReturnValue(rect(64, 40))
    expect(readPromptOuterTop(viewport, 'prompt-1')).toBe(64)
    expect(messageRect).toHaveBeenCalled()
    expect(bubbleRect).not.toHaveBeenCalled()
  })

  it('does not measure a descendant of a content-visibility skip', () => {
    const viewport = document.createElement('div')
    const skipped = document.createElement('div')
    skipped.style.contentVisibility = 'auto'
    const message = document.createElement('div')
    message.dataset.messageId = 'skipped-prompt'
    skipped.append(message)
    viewport.append(skipped)
    document.body.append(viewport)

    const messageRect = vi.spyOn(message, 'getBoundingClientRect').mockReturnValue(rect(10, 40))
    const skippedRect = vi.spyOn(skipped, 'getBoundingClientRect').mockReturnValue(rect(12, 80))

    expect(readPromptOuterTop(viewport, 'skipped-prompt')).toBeNull()
    expect(messageRect).not.toHaveBeenCalled()
    expect(skippedRect).not.toHaveBeenCalled()
  })

  it('scopes the query to the pane viewport and escapes the message id', () => {
    const viewport = document.createElement('div')
    const sibling = document.createElement('div')
    document.body.append(viewport, sibling)

    const id = 'prompt "quoted"'
    const message = document.createElement('div')
    message.dataset.messageId = id
    viewport.append(message)
    const foreign = document.createElement('div')
    foreign.dataset.messageId = id
    sibling.append(foreign)

    vi.spyOn(message, 'getBoundingClientRect').mockReturnValue(rect(18, 20))
    const foreignRect = vi.spyOn(foreign, 'getBoundingClientRect').mockReturnValue(rect(400, 20))
    const escape = vi.spyOn(CSS, 'escape')

    expect(readPromptOuterTop(viewport, id)).toBe(18)
    expect(escape).toHaveBeenCalledWith(id)
    expect(foreignRect).not.toHaveBeenCalled()

    escape.mockRestore()
    const original = CSS.escape
    // jsdom may omit CSS.escape; the reader still has to find the node.
    Object.defineProperty(CSS, 'escape', { configurable: true, value: undefined })
    const awkward = document.createElement('div')
    awkward.dataset.messageId = 'a"b'
    viewport.append(awkward)
    vi.spyOn(awkward, 'getBoundingClientRect').mockReturnValue(rect(22, 20))

    expect(readPromptOuterTop(viewport, 'a"b')).toBe(22)
    Object.defineProperty(CSS, 'escape', { configurable: true, value: original })
  })
})

describe('measurePromptJumpLanding', () => {
  afterEach(() => {
    document.body.replaceChildren()
  })

  it('uses the shell inset, a live pill box, and the show-earlier block only for the first mounted prompt', () => {
    document.documentElement.style.fontSize = '16px'
    const shell = document.createElement('div')
    shell.style.setProperty('--sticky-human-top', '0.23rem')
    const viewport = document.createElement('div')
    const content = document.createElement('div')
    content.dataset.slot = 'aui_thread-content'
    const button = document.createElement('button')
    button.textContent = 'Show earlier messages'
    button.style.marginBottom = '6px'
    content.append(button)
    const message = document.createElement('div')
    message.dataset.messageId = 'first-prompt'
    content.append(message)
    viewport.append(content)
    const pill = document.createElement('button')
    pill.className = 'thread-jump-button'
    pill.dataset.edge = 'top'
    shell.append(viewport, pill)
    document.body.append(shell)

    vi.spyOn(viewport, 'getBoundingClientRect').mockReturnValue(rect(0, 600))
    vi.spyOn(pill, 'getBoundingClientRect').mockReturnValue(rect(3.68, 32))
    vi.spyOn(button, 'getBoundingClientRect').mockReturnValue(rect(36, 28))

    const withBlock = measurePromptJumpLanding(shell, viewport, true)
    expect(withBlock.pillTop).toBeCloseTo(3.68)
    expect(withBlock.clearancePad).toBeCloseTo(8)
    expect(withBlock.pillHeight).toBe(32)
    expect(withBlock.showEarlierBlock).toBeCloseTo(34)
    expect(withBlock.landingOffset).toBeCloseTo(3.68 + 32 + 34 + 8)

    const withoutBlock = measurePromptJumpLanding(shell, viewport, false)
    expect(withoutBlock.showEarlierBlock).toBe(0)
    expect(withoutBlock.landingOffset).toBeCloseTo(3.68 + 32 + 8)
  })

  it('resolves a portal chip clearance calc instead of falling back behind the pill', () => {
    document.documentElement.style.fontSize = '16px'
    const shell = document.createElement('div')
    shell.style.setProperty('--portal-space-compact', '0.75rem')
    shell.style.setProperty('--sticky-human-top', 'calc(var(--portal-space-compact) + 2rem + 0.375rem)')
    const viewport = document.createElement('div')
    shell.append(viewport)
    document.body.append(shell)

    const landing = measurePromptJumpLanding(shell, viewport, false)

    expect(landing.pillTop).toBeCloseTo(50)
    expect(landing.pillHeight).toBeCloseTo(32)
    expect(landing.clearancePad).toBeCloseTo(8)
    expect(landing.landingOffset).toBeCloseTo(50 + 32 + 8)
  })

  it('sums nested vars and px with rem, and keeps the titlebar fallback', () => {
    document.documentElement.style.fontSize = '16px'
    const shell = document.createElement('div')
    shell.style.setProperty('--pad', '4px')
    shell.style.setProperty('--portal-space-compact', 'calc(0.5rem + 0.25rem)')
    shell.style.setProperty('--sticky-human-top', 'calc(10px + 0.5rem + var(--pad))')
    const viewport = document.createElement('div')
    shell.append(viewport)
    document.body.append(shell)

    expect(measurePromptJumpLanding(shell, viewport, false).pillTop).toBeCloseTo(22)

    shell.style.setProperty('--sticky-human-top', 'calc(var(--titlebar-height) + 0.75rem)')
    shell.style.removeProperty('--titlebar-height')
    expect(measurePromptJumpLanding(shell, viewport, false).pillTop).toBeCloseTo(34 + 12)

    shell.style.setProperty('--titlebar-height', '28px')
    expect(measurePromptJumpLanding(shell, viewport, false).pillTop).toBeCloseTo(28 + 12)

    shell.style.setProperty('--sticky-human-top', 'calc(var(--portal-space-compact) + 2rem + 0.375rem)')
    expect(measurePromptJumpLanding(shell, viewport, false).pillTop).toBeCloseTo(50)
  })

  it('prefers a laid-out pill box over a parsed inset that would park the prompt behind it', () => {
    document.documentElement.style.fontSize = '16px'
    const shell = document.createElement('div')
    shell.style.setProperty('--sticky-human-top', '0.23rem')
    const viewport = document.createElement('div')
    const pill = document.createElement('button')
    pill.className = 'thread-jump-button'
    pill.dataset.edge = 'top'
    shell.append(viewport, pill)
    document.body.append(shell)

    vi.spyOn(shell, 'getBoundingClientRect').mockReturnValue(rect(120, 600))
    vi.spyOn(pill, 'getBoundingClientRect').mockReturnValue(rect(170, 32))

    const cleared = measurePromptJumpLanding(shell, viewport, false)
    expect(cleared.pillTop).toBeCloseTo(50)
    expect(cleared.landingOffset).toBeCloseTo(50 + 32 + 8)
    expect(cleared.landingOffset).toBeGreaterThan(cleared.pillTop + cleared.pillHeight)

    vi.spyOn(pill, 'getBoundingClientRect').mockReturnValue(rect(128, 32))
    shell.style.setProperty('--portal-space-compact', '0.75rem')
    shell.style.setProperty('--sticky-human-top', 'calc(var(--portal-space-compact) + 2rem + 0.375rem)')

    const hugged = measurePromptJumpLanding(shell, viewport, false)
    expect(hugged.pillTop).toBeCloseTo(8)
    expect(hugged.landingOffset).toBeCloseTo(8 + 32 + 8)
    expect(hugged.pillTop).toBeLessThan(16)
  })
})
