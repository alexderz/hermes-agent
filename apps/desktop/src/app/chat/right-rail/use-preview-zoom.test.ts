// @vitest-environment jsdom
import { act, cleanup, render } from '@testing-library/react'
import { createElement, useRef } from 'react'
import { afterEach, describe, expect, it, vi } from 'vitest'

import {
  appendPreviewCacheBust,
  AUTO_FALLBACK_SETTLE_MS,
  computePreviewGeometry,
  FALLBACK_VIRTUAL_WIDTH_PX,
  initialPreviewFrameWidth,
  parsePreviewMetricsMessage,
  type PreviewZoomController,
  resolveAutoZoomMode,
  resolvePreviewContent,
  resolveZoomMode,
  usePreviewZoom
} from './use-preview-zoom'

const HINTS = { declared_canvas_height: 500, declared_canvas_width: 900, has_viewport_meta: false }

afterEach(cleanup)

describe('initialPreviewFrameWidth', () => {
  it('uses declared canvas width + 16, never 1024px', () => {
    expect(initialPreviewFrameWidth(HINTS, 360)).toBe(916)
    expect(initialPreviewFrameWidth(null, 360)).toBe(360)
    expect(initialPreviewFrameWidth(null, 0)).toBe(1)
    expect(initialPreviewFrameWidth({ ...HINTS, declared_canvas_width: null }, 800)).toBe(800)
  })
})

describe('parsePreviewMetricsMessage', () => {
  it('accepts a valid v1 message and clamps bounds', () => {
    expect(
      parsePreviewMetricsMessage({
        hasViewportMeta: false,
        maxCanvasHeight: 500,
        maxCanvasWidth: 900,
        scrollHeight: 500,
        scrollWidth: 900,
        type: 'hermes-preview-metrics',
        version: 1
      })
    ).toEqual({
      hasViewportMeta: false,
      maxCanvasHeight: 500,
      maxCanvasWidth: 900,
      scrollHeight: 500,
      scrollWidth: 900
    })

    expect(
      parsePreviewMetricsMessage({
        hasViewportMeta: true,
        maxCanvasWidth: 99_999,
        scrollHeight: 0,
        scrollWidth: -10,
        type: 'hermes-preview-metrics',
        version: 1
      })
    ).toMatchObject({ maxCanvasWidth: 16_384, scrollHeight: 1, scrollWidth: 1 })
  })

  it.each([
    null,
    { type: 'wrong', version: 1 },
    { type: 'hermes-preview-metrics', version: 2 },
    { type: 'hermes-preview-metrics', scrollHeight: 10, scrollWidth: 10, version: 1 },
    { hasViewportMeta: false, scrollHeight: 'x', scrollWidth: 10, type: 'hermes-preview-metrics', version: 1 }
  ])('ignores malformed payloads: %j', data => {
    expect(parsePreviewMetricsMessage(data)).toBeNull()
  })
})

describe('resolvePreviewContent and auto mode', () => {
  it('prefers maxCanvasWidth over viewport-clamped scrollWidth', () => {
    const content = resolvePreviewContent(
      { hasViewportMeta: false, maxCanvasHeight: 500, maxCanvasWidth: 900, scrollHeight: 400, scrollWidth: 360 },
      HINTS
    )

    expect(content).toMatchObject({ contentHeight: 500, contentWidth: 900, measured: true })
  })

  it('falls back to entry hints before metrics arrive', () => {
    expect(resolvePreviewContent(null, HINTS)).toEqual({
      contentHeight: 500,
      contentWidth: 900,
      hasViewportMeta: false,
      measured: false
    })
  })

  it('preserves has_viewport_meta even when declared_canvas_width is absent', () => {
    expect(
      resolvePreviewContent(null, {
        declared_canvas_height: null,
        declared_canvas_width: null,
        has_viewport_meta: true
      })
    ).toEqual({
      contentHeight: null,
      contentWidth: null,
      hasViewportMeta: true,
      measured: false
    })
  })

  it('uses honest 1:1 only for viewport-meta pages that fit', () => {
    expect(resolveAutoZoomMode({ contentWidth: 360, containerWidth: 360, hasViewportMeta: true })).toBe('actual')
    expect(resolveAutoZoomMode({ contentWidth: null, containerWidth: 360, hasViewportMeta: true })).toBe('actual')
    expect(resolveAutoZoomMode({ contentWidth: 900, containerWidth: 360, hasViewportMeta: false })).toBe('fit')
    expect(resolveZoomMode('custom', { contentWidth: 360, containerWidth: 360, hasViewportMeta: true })).toBe('custom')
  })
})

describe('computePreviewGeometry', () => {
  it('fits a 900x500 canvas into 360x680 inside a clipped wrapper', () => {
    const geometry = computePreviewGeometry({
      containerHeight: 680,
      containerWidth: 360,
      contentHeight: 500,
      contentWidth: 900,
      mode: 'fit'
    })

    expect(geometry).toEqual({
      clipHeight: 680,
      clipWidth: 360,
      fit: true,
      frameHeight: 1700,
      frameWidth: 900,
      scale: 0.4,
      transform: 'scale(0.4)',
      virtualHeight: 1700,
      virtualWidth: 900
    })
  })

  it('keeps 1:1 native scroll with no transform', () => {
    const geometry = computePreviewGeometry({
      containerHeight: 680,
      containerWidth: 360,
      contentHeight: 500,
      contentWidth: 900,
      mode: 'actual'
    })

    expect(geometry).toMatchObject({
      clipHeight: 680,
      clipWidth: 900,
      fit: false,
      frameHeight: 680,
      frameWidth: 900,
      scale: 1,
      transform: 'none'
    })
  })

  it('clamps custom zoom to 50%–300%', () => {
    expect(
      computePreviewGeometry({
        containerHeight: 680,
        containerWidth: 360,
        contentHeight: 500,
        contentWidth: 900,
        customScale: 1.5,
        mode: 'custom'
      })
    ).toMatchObject({ clipHeight: 1020, clipWidth: 1350, scale: 1.5, transform: 'scale(1.5)' })

    expect(
      computePreviewGeometry({
        containerHeight: 680,
        containerWidth: 360,
        contentHeight: 500,
        contentWidth: 900,
        customScale: 99,
        mode: 'custom'
      })
    ).toMatchObject({ scale: 3 })
  })

  it('uses the 1024px fallback only for an explicit fit with no measurement', () => {
    const fallback = computePreviewGeometry({
      allowFallbackWidth: true,
      containerHeight: 680,
      containerWidth: 360,
      contentHeight: null,
      contentWidth: null,
      mode: 'fit'
    })

    expect(fallback.frameWidth).toBe(FALLBACK_VIRTUAL_WIDTH_PX)
    const initial = computePreviewGeometry({
      containerHeight: 680,
      containerWidth: 360,
      contentHeight: null,
      contentWidth: null,
      mode: 'fit'
    })
    expect(initial.frameWidth).toBe(360)
  })
})

describe('appendPreviewCacheBust', () => {
  it('adds _hpr only for positive nonces on http(s) urls', () => {
    expect(appendPreviewCacheBust('https://preview.example.test/a.html', 2)).toBe(
      'https://preview.example.test/a.html?_hpr=2'
    )
    expect(appendPreviewCacheBust('https://preview.example.test/a.html?x=1', 1)).toBe(
      'https://preview.example.test/a.html?x=1&_hpr=1'
    )
    expect(appendPreviewCacheBust('https://preview.example.test/a.html', 0)).toBe('https://preview.example.test/a.html')
    expect(appendPreviewCacheBust('about:blank', 3)).toBe('about:blank')
  })
})

interface HarnessProps {
  entryHints?: {
    declared_canvas_height: number | null
    declared_canvas_width: number | null
    has_viewport_meta: boolean
  }
  onController: (controller: PreviewZoomController) => void
}

function ZoomHarness({ entryHints = HINTS, onController }: HarnessProps) {
  const containerRef = useRef<HTMLDivElement>(null)
  const frameRef = useRef<HTMLIFrameElement>(null)
  const controller = usePreviewZoom({
    containerRef,
    entryHints,
    frameRef,
    previewOrigin: 'https://preview.test'
  })

  onController(controller)

  return createElement(
    'div',
    null,
    createElement('div', { ref: containerRef, style: { height: 680, width: 360 } }),
    createElement('iframe', { ref: frameRef, title: 'frame' })
  )
}

describe('usePreviewZoom manual actual mode', () => {
  it('settles an unmeasured no-viewport-meta page to the 1024px fallback width', async () => {
    vi.useFakeTimers()
    const originalRect = HTMLElement.prototype.getBoundingClientRect
    HTMLElement.prototype.getBoundingClientRect = () =>
      ({ bottom: 680, height: 680, left: 0, right: 360, toJSON: () => ({}), top: 0, width: 360, x: 0, y: 0 }) as DOMRect
    let controller: PreviewZoomController | null = null

    try {
      const rendered = render(
        createElement(ZoomHarness, {
          entryHints: { declared_canvas_height: null, declared_canvas_width: null, has_viewport_meta: false },
          onController: (next: PreviewZoomController) => {
            controller = next
          }
        })
      )

      expect(controller!.geometry.frameWidth).toBe(360)
      await act(async () => {
        vi.advanceTimersByTime(AUTO_FALLBACK_SETTLE_MS)
      })
      expect(controller!.geometry.frameWidth).toBe(FALLBACK_VIRTUAL_WIDTH_PX)
      expect(controller!.geometry.clipWidth).toBeGreaterThan(0)
      await act(async () => {
        await rendered.unmount()
      })
    } finally {
      vi.useRealTimers()
      HTMLElement.prototype.getBoundingClientRect = originalRect
    }
  })

  it('ignores unsolicited metrics feedback while in actual mode', () => {
    const originalRect = HTMLElement.prototype.getBoundingClientRect
    HTMLElement.prototype.getBoundingClientRect = () =>
      ({ bottom: 680, height: 680, left: 0, right: 360, toJSON: () => ({}), top: 0, width: 360, x: 0, y: 0 }) as DOMRect
    let controller: PreviewZoomController | null = null
    const rendered = render(
      createElement(ZoomHarness, {
        onController: (next: PreviewZoomController) => {
          controller = next
        }
      })
    )

    try {
      expect(controller!.resolvedMode).toBe('fit')
      expect(controller!.geometry.frameWidth).toBe(916)
      expect(controller!.geometry.scale).toBeCloseTo(360 / 916, 3)

      act(() => controller!.setActual())
      expect(controller!.resolvedMode).toBe('actual')
      expect(controller!.geometry.transform).toBe('none')

      act(() => {
        window.dispatchEvent(
          new MessageEvent('message', {
            data: {
              hasViewportMeta: false,
              maxCanvasHeight: 500,
              maxCanvasWidth: 900,
              scrollHeight: 500,
              scrollWidth: 900,
              type: 'hermes-preview-metrics',
              version: 1
            },
            origin: 'https://preview.test',
            source: rendered.container.querySelector('iframe')!.contentWindow ?? null
          })
        )
      })

      expect(controller!.mode).toBe('actual')
      expect(controller!.resolvedMode).toBe('actual')
      expect(controller!.geometry.transform).toBe('none')

      act(() => controller!.setFit())
      expect(controller!.resolvedMode).toBe('fit')
    } finally {
      HTMLElement.prototype.getBoundingClientRect = originalRect
    }
  })
})
