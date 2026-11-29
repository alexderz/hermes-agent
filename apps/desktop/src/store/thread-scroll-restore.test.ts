import { describe, expect, it } from 'vitest'

import {
  shouldPinThreadViewportShrink,
  shouldPreserveBottomOnViewportGrow,
  shouldReapplyFrozenThreadScrollOffset,
  threadScrollTargetTop,
  threadScrollTranscriptHeight
} from './thread-scroll'

const OFFSET = { fromBottom: 800, kind: 'offset' as const }
const BOTTOM = { kind: 'bottom' as const }

describe('shouldReapplyFrozenThreadScrollOffset', () => {
  it('does not re-pin a frozen offset when only composer clearance / viewport box resized', () => {
    const previous = { clearanceHeight: 120, clientHeight: 600, scrollHeight: 5000 }
    const next = { clearanceHeight: 200, clientHeight: 520, scrollHeight: 5080 }

    expect(threadScrollTranscriptHeight(previous)).toBe(threadScrollTranscriptHeight(next))
    expect(shouldReapplyFrozenThreadScrollOffset(OFFSET, true, previous, next)).toBe(false)

    // Blind re-apply (the v0.21.1 post-settle RO) would rewrite scrollTop.
    expect(threadScrollTargetTop(OFFSET, previous)).not.toBe(threadScrollTargetTop(OFFSET, next))
  })

  it('does not rewrite when a settled offset sees a no-op / same-transcript resize', () => {
    const metrics = { clearanceHeight: 120, clientHeight: 600, scrollHeight: 5000 }

    expect(shouldReapplyFrozenThreadScrollOffset(OFFSET, true, metrics, metrics)).toBe(false)
  })

  it('re-pins when transcript content height grew (streaming, prepend, markdown)', () => {
    const previous = { clearanceHeight: 120, clientHeight: 600, scrollHeight: 5000 }
    const next = { clearanceHeight: 120, clientHeight: 600, scrollHeight: 5600 }

    expect(shouldReapplyFrozenThreadScrollOffset(OFFSET, true, previous, next)).toBe(true)
    expect(threadScrollTargetTop(OFFSET, next)).toBe(5600 - 600 - 800)
  })

  it('re-pins a settled bottom target only on transcript growth, never on a composer-only resize', () => {
    const previous = { clearanceHeight: 120, clientHeight: 600, scrollHeight: 5000 }

    expect(shouldReapplyFrozenThreadScrollOffset(BOTTOM, true, previous, { ...previous, scrollHeight: 5600 })).toBe(
      true
    )
    expect(
      shouldReapplyFrozenThreadScrollOffset(BOTTOM, true, previous, { clearanceHeight: 200, scrollHeight: 5080 })
    ).toBe(false)
    expect(shouldReapplyFrozenThreadScrollOffset(BOTTOM, true, previous, { ...previous, scrollHeight: 4000 })).toBe(
      false
    )
  })

  it('does not re-pin while the session-switch settle loop is still running', () => {
    const previous = { clearanceHeight: 120, clientHeight: 600, scrollHeight: 5000 }
    const next = { clearanceHeight: 120, clientHeight: 600, scrollHeight: 5600 }

    expect(shouldReapplyFrozenThreadScrollOffset(OFFSET, false, previous, next)).toBe(false)
  })
})

describe('shouldPinThreadViewportShrink', () => {
  it('returns true when viewport shrinks while parked at bottom, including short overflowing threads', () => {
    expect(
      shouldPinThreadViewportShrink(
        { clientHeight: 750, scrollHeight: 5000 },
        { clientHeight: 320, scrollHeight: 5000 },
        4249
      )
    ).toBe(true)
    expect(
      shouldPinThreadViewportShrink(
        { clientHeight: 750, scrollHeight: 750 },
        { clientHeight: 320, scrollHeight: 500 },
        0
      )
    ).toBe(true)
  })

  it('returns false for scrolled-up readers, unchanged/growing viewports, and zero-height layouts', () => {
    expect(
      shouldPinThreadViewportShrink(
        { clientHeight: 750, scrollHeight: 5000 },
        { clientHeight: 320, scrollHeight: 5000 },
        3450
      )
    ).toBe(false)
    expect(
      shouldPinThreadViewportShrink(
        { clientHeight: 750, scrollHeight: 5000 },
        { clientHeight: 750, scrollHeight: 5168 },
        4250
      )
    ).toBe(false)
    expect(
      shouldPinThreadViewportShrink(
        { clientHeight: 320, scrollHeight: 5000 },
        { clientHeight: 750, scrollHeight: 5000 },
        4680
      )
    ).toBe(false)
    expect(
      shouldPinThreadViewportShrink(
        { clientHeight: 750, scrollHeight: 5000 },
        { clientHeight: 0, scrollHeight: 5000 },
        4250
      )
    ).toBe(false)
    expect(
      shouldPinThreadViewportShrink(
        { clientHeight: 0, scrollHeight: 5000 },
        { clientHeight: 320, scrollHeight: 5000 },
        0
      )
    ).toBe(false)
  })
})

describe('shouldPreserveBottomOnViewportGrow', () => {
  it('returns true only when viewport grew from a parked-at-bottom state and remains clamped at bottom', () => {
    expect(
      shouldPreserveBottomOnViewportGrow(
        { clientHeight: 320 },
        { clientHeight: 750, scrollHeight: 5000, scrollTop: 4250 },
        BOTTOM
      )
    ).toBe(true)
    expect(
      shouldPreserveBottomOnViewportGrow(
        { clientHeight: 320 },
        { clientHeight: 750, scrollHeight: 750, scrollTop: 0 },
        BOTTOM
      )
    ).toBe(true)
  })

  it('returns false when reader was scrolled up, scrolled away during grow, or layout height was zero', () => {
    expect(
      shouldPreserveBottomOnViewportGrow(
        { clientHeight: 320 },
        { clientHeight: 750, scrollHeight: 5000, scrollTop: 4250 },
        OFFSET
      )
    ).toBe(false)
    expect(
      shouldPreserveBottomOnViewportGrow(
        { clientHeight: 320 },
        { clientHeight: 750, scrollHeight: 5000, scrollTop: 3500 },
        BOTTOM
      )
    ).toBe(false)
    expect(
      shouldPreserveBottomOnViewportGrow(
        { clientHeight: 0 },
        { clientHeight: 750, scrollHeight: 5000, scrollTop: 4250 },
        BOTTOM
      )
    ).toBe(false)
  })
})
