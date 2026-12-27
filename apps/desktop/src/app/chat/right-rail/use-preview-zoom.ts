/**
 * Fit <-> 1:1 zoom math for HTML/Canvas/Image previews (C5).
 *
 * Three Chromium 159 pitfalls are encoded here:
 *  1. The iframe starts at `declared_canvas_width + 16` or the container width
 *     — never 1024px (which would clamp `scrollWidth` to 1024 for a 900px canvas).
 *  2. Fit scaling always renders inside an `overflow: hidden` clip wrapper sized
 *     to the SCALED box, so the untransformed iframe box never inflates the
 *     `overflow: auto` stage's `scrollWidth`.
 *  3. Explicit mode state: unsolicited `hermes-preview-metrics` messages are
 *     recorded passively and never snap an `actual` (1:1) or `custom` zoom back.
 */

import { type RefObject, useCallback, useEffect, useMemo, useRef, useState } from 'react'

import type { PreviewEntryHints } from '@/lib/preview-mounts'

export type PreviewZoomMode = 'actual' | 'auto' | 'custom' | 'fit'
export type PreviewResolvedZoomMode = 'actual' | 'custom' | 'fit'

export const FALLBACK_VIRTUAL_WIDTH_PX = 1024
export const MIN_PREVIEW_SCALE = 0.5
export const MAX_PREVIEW_SCALE = 3
export const AUTO_FALLBACK_SETTLE_MS = 700
const ZOOM_STEP = 0.1

export interface HermesPreviewMetrics {
  hasViewportMeta: boolean
  maxCanvasHeight: number
  maxCanvasWidth: number
  scrollHeight: number
  scrollWidth: number
}

export interface PreviewZoomGeometry {
  /** `fit` = transform scale inside a clipped wrapper; `actual` = native scroll at 1:1. */
  clipHeight: number
  clipWidth: number
  fit: boolean
  frameHeight: number
  frameWidth: number
  scale: number
  transform: string
  virtualHeight: number
  virtualWidth: number
}

export interface PreviewContentMeasurement {
  contentHeight: number | null
  contentWidth: number | null
  hasViewportMeta: boolean | null
  measured: boolean
}

export interface ComputeGeometryInput {
  allowFallbackWidth?: boolean
  containerHeight: number
  containerWidth: number
  contentHeight: number | null
  contentWidth: number | null
  customScale?: number
  mode: PreviewResolvedZoomMode
}

function clamp(value: number, min: number, max: number): number {
  return Math.min(max, Math.max(min, value))
}

function clampNumber(value: unknown, min: number, max: number): number | null {
  if (typeof value !== 'number' || !Number.isFinite(value)) {
    return null
  }

  return clamp(value, min, max)
}

/** Validate a `hermes-preview-metrics` message, clamping every numeric field. */
export function parsePreviewMetricsMessage(data: unknown): HermesPreviewMetrics | null {
  if (!data || typeof data !== 'object') {
    return null
  }

  const record = data as Record<string, unknown>

  if (record.type !== 'hermes-preview-metrics' || record.version !== 1) {
    return null
  }

  const scrollWidth = clampNumber(record.scrollWidth, 1, 16_384)
  const scrollHeight = clampNumber(record.scrollHeight, 1, 32_768)

  if (scrollWidth === null || scrollHeight === null || typeof record.hasViewportMeta !== 'boolean') {
    return null
  }

  const maxCanvasWidth = clampNumber(record.maxCanvasWidth ?? 0, 0, 16_384) ?? 0
  const maxCanvasHeight = clampNumber(record.maxCanvasHeight ?? 0, 0, 32_768) ?? 0

  return {
    hasViewportMeta: record.hasViewportMeta,
    maxCanvasHeight: Math.round(maxCanvasHeight),
    maxCanvasWidth: Math.round(maxCanvasWidth),
    scrollHeight: Math.round(scrollHeight),
    scrollWidth: Math.round(scrollWidth)
  }
}

/** Initial iframe CSS width: declared canvas + 16, else the container width — never 1024px. */
export function initialPreviewFrameWidth(hints: PreviewEntryHints | null | undefined, containerWidth: number): number {
  if (hints?.declared_canvas_width && hints.declared_canvas_width > 0) {
    return hints.declared_canvas_width + 16
  }

  return containerWidth > 0 ? containerWidth : 1
}

export function resolvePreviewContent(
  metrics: HermesPreviewMetrics | null,
  hints: PreviewEntryHints | null | undefined
): PreviewContentMeasurement {
  if (metrics) {
    return {
      contentHeight: metrics.maxCanvasHeight > 0 ? metrics.maxCanvasHeight : metrics.scrollHeight,
      contentWidth: metrics.maxCanvasWidth > 0 ? metrics.maxCanvasWidth : metrics.scrollWidth,
      hasViewportMeta: metrics.hasViewportMeta,
      measured: true
    }
  }

  const hasViewportMeta = hints?.has_viewport_meta ?? null

  if (hints?.declared_canvas_width && hints.declared_canvas_width > 0) {
    return {
      contentHeight: hints.declared_canvas_height ?? null,
      contentWidth: hints.declared_canvas_width,
      hasViewportMeta,
      measured: false
    }
  }

  return { contentHeight: null, contentWidth: null, hasViewportMeta, measured: false }
}

export function resolveAutoZoomMode(input: {
  contentWidth: number | null
  containerWidth: number
  hasViewportMeta: boolean | null
}): 'actual' | 'fit' {
  if (input.hasViewportMeta === true && (input.contentWidth ?? 0) <= Math.max(1, input.containerWidth)) {
    return 'actual'
  }

  return 'fit'
}

export function resolveZoomMode(
  mode: PreviewZoomMode,
  input: { contentWidth: number | null; containerWidth: number; hasViewportMeta: boolean | null }
): PreviewResolvedZoomMode {
  if (mode === 'auto') {
    return resolveAutoZoomMode(input)
  }

  return mode
}

function fitGeometry(input: ComputeGeometryInput): PreviewZoomGeometry {
  const containerWidth = Math.max(1, input.containerWidth)
  const containerHeight = Math.max(1, input.containerHeight)
  const rawContentWidth = input.contentWidth && input.contentWidth > 0 ? input.contentWidth : null

  // The 1024px fallback applies ONLY when the caller explicitly fits with no
  // measurement at all; never as an initial CSS width.
  const resolvedContentWidth =
    rawContentWidth ?? (input.allowFallbackWidth ? FALLBACK_VIRTUAL_WIDTH_PX : containerWidth)
  const virtualWidth = Math.max(resolvedContentWidth, containerWidth)
  const scale = Math.min(1, containerWidth / virtualWidth)
  const virtualHeight = Math.max(input.contentHeight ?? 0, Math.ceil(containerHeight / scale))

  return {
    clipHeight: Math.round(virtualHeight * scale),
    clipWidth: Math.round(virtualWidth * scale),
    fit: true,
    frameHeight: virtualHeight,
    frameWidth: virtualWidth,
    scale,
    transform: `scale(${scale})`,
    virtualHeight,
    virtualWidth
  }
}

function actualGeometry(input: ComputeGeometryInput): PreviewZoomGeometry {
  const containerWidth = Math.max(1, input.containerWidth)
  const containerHeight = Math.max(1, input.containerHeight)
  const width = Math.max(containerWidth, input.contentWidth ?? containerWidth)
  const height = Math.max(containerHeight, input.contentHeight ?? containerHeight)

  return {
    clipHeight: height,
    clipWidth: width,
    fit: false,
    frameHeight: height,
    frameWidth: width,
    scale: 1,
    transform: 'none',
    virtualHeight: height,
    virtualWidth: width
  }
}

function customGeometry(input: ComputeGeometryInput): PreviewZoomGeometry {
  const containerWidth = Math.max(1, input.containerWidth)
  const containerHeight = Math.max(1, input.containerHeight)
  const scale = clamp(input.customScale ?? 1, MIN_PREVIEW_SCALE, MAX_PREVIEW_SCALE)
  const virtualWidth = Math.max(containerWidth, input.contentWidth ?? containerWidth)
  const virtualHeight = Math.max(containerHeight, input.contentHeight ?? containerHeight)

  return {
    clipHeight: Math.round(virtualHeight * scale),
    clipWidth: Math.round(virtualWidth * scale),
    fit: false,
    frameHeight: virtualHeight,
    frameWidth: virtualWidth,
    scale,
    transform: `scale(${scale})`,
    virtualHeight,
    virtualWidth
  }
}

/** Layout geometry for the stage, clip wrapper and iframe (never CSS `zoom`). */
export function computePreviewGeometry(input: ComputeGeometryInput): PreviewZoomGeometry {
  if (input.mode === 'actual') {
    return actualGeometry(input)
  }

  if (input.mode === 'custom') {
    return customGeometry(input)
  }

  return fitGeometry(input)
}

export function appendPreviewCacheBust(url: string, nonce: number): string {
  if (!url || nonce <= 0) {
    return url
  }

  try {
    const parsed = new URL(url, typeof window !== 'undefined' ? window.location.origin : 'http://localhost')

    if (!/^https?:$/.test(parsed.protocol)) {
      return url
    }

    parsed.searchParams.set('_hpr', String(nonce))

    return parsed.href
  } catch {
    return url
  }
}

export interface UsePreviewZoomOptions {
  /** Attach the live stage element through `containerCallbackRef` so it binds even after async mounting. */
  containerRef?: RefObject<HTMLElement | null>
  entryHints?: PreviewEntryHints | null
  frameRef?: RefObject<HTMLIFrameElement | null>
  /** Metrics forwarded from a shell frame (the in-Hermes fallback document). */
  metricsOverride?: HermesPreviewMetrics | null
  /** Exact preview mount origin; omit for the in-Hermes opaque fallback frame. */
  previewOrigin?: null | string
}

export interface PreviewZoomController {
  bumpReload: () => void
  containerCallbackRef: (node: HTMLElement | null) => void
  geometry: PreviewZoomGeometry
  metrics: HermesPreviewMetrics | null
  mode: PreviewZoomMode
  reloadNonce: number
  resolvedMode: PreviewResolvedZoomMode
  scalePercent: number
  setActual: () => void
  setCustomScale: (scale: number) => void
  setFit: () => void
  zoomIn: () => void
  zoomOut: () => void
}

export function usePreviewZoom({
  containerRef,
  entryHints = null,
  frameRef,
  metricsOverride = null,
  previewOrigin = null
}: UsePreviewZoomOptions): PreviewZoomController {
  const [containerElement, setContainerElement] = useState<HTMLElement | null>(null)
  const [size, setSize] = useState<{ height: number; width: number }>({ height: 0, width: 0 })
  const [mode, setMode] = useState<PreviewZoomMode>('auto')
  const [customScale, setCustomScaleState] = useState(1)
  const [metrics, setMetrics] = useState<HermesPreviewMetrics | null>(null)
  const [reloadNonce, setReloadNonce] = useState(0)
  const [autoFallbackSettled, setAutoFallbackSettled] = useState(false)
  const modeRef = useRef<PreviewZoomMode>('auto')
  modeRef.current = mode
  const containerCallbackRef = useCallback((node: HTMLElement | null) => {
    setContainerElement(node)
  }, [])

  useEffect(() => {
    const element = containerElement ?? containerRef?.current

    if (!element) {
      return
    }

    const update = () => {
      const rect = element.getBoundingClientRect()
      const next = {
        height: rect.height || element.clientHeight || 0,
        width: rect.width || element.clientWidth || 0
      }
      setSize(previous => (previous.height === next.height && previous.width === next.width ? previous : next))
    }

    update()

    if (typeof ResizeObserver === 'undefined') {
      if (typeof window === 'undefined' || typeof window.addEventListener !== 'function') {
        return
      }

      window.addEventListener('resize', update)

      return () => window.removeEventListener('resize', update)
    }

    const observer = new ResizeObserver(update)
    observer.observe(element)

    return () => observer.disconnect()
  }, [containerElement, containerRef])

  useEffect(() => {
    const onMessage = (event: MessageEvent) => {
      const frame = frameRef?.current

      if (!frame || event.source !== frame.contentWindow) {
        return
      }

      const expectedOrigin = previewOrigin ?? (typeof window !== 'undefined' ? window.location.origin : null)

      if (!expectedOrigin || event.origin !== expectedOrigin) {
        return
      }

      const parsed = parsePreviewMetricsMessage(event.data)

      if (!parsed) {
        return
      }

      // Passive measurement only: actual/custom modes ignore the resize feedback
      // loop (`poc.md` Pitfall #3) and never snap back to Fit.
      setMetrics(parsed)
    }

    if (typeof window === 'undefined' || typeof window.addEventListener !== 'function') {
      return
    }

    window.addEventListener('message', onMessage)

    return () => window.removeEventListener('message', onMessage)
  }, [frameRef, previewOrigin])

  const measuredMetrics = metricsOverride ?? metrics
  const content = useMemo(() => resolvePreviewContent(measuredMetrics, entryHints), [entryHints, measuredMetrics])
  const resolvedMode = resolveZoomMode(mode, {
    contentWidth: content.contentWidth,
    containerWidth: size.width,
    hasViewportMeta: content.hasViewportMeta
  })
  // Before metrics arrive the iframe starts at declared_canvas_width + 16 (or
  // the container width) — never 1024px, which would clamp scrollWidth to 1024.
  const geometryContentWidth = measuredMetrics
    ? content.contentWidth
    : entryHints?.declared_canvas_width
      ? initialPreviewFrameWidth(entryHints, size.width)
      : content.contentWidth

  const declaredCanvasWidth = entryHints?.declared_canvas_width ?? null
  const settlesToFallbackWidth =
    mode === 'auto' &&
    measuredMetrics === null &&
    declaredCanvasWidth == null &&
    entryHints?.has_viewport_meta === false

  useEffect(() => {
    if (!settlesToFallbackWidth) {
      setAutoFallbackSettled(false)

      return
    }

    const timer = setTimeout(() => setAutoFallbackSettled(true), AUTO_FALLBACK_SETTLE_MS)

    return () => clearTimeout(timer)
  }, [declaredCanvasWidth, entryHints, measuredMetrics, mode, settlesToFallbackWidth])

  const geometry = useMemo(
    () =>
      computePreviewGeometry({
        allowFallbackWidth: mode !== 'auto' || autoFallbackSettled,
        containerHeight: size.height,
        containerWidth: size.width,
        contentHeight: content.contentHeight,
        contentWidth: geometryContentWidth,
        customScale,
        mode: resolvedMode
      }),
    [
      autoFallbackSettled,
      content.contentHeight,
      customScale,
      geometryContentWidth,
      resolvedMode,
      size.height,
      size.width,
      mode
    ]
  )

  const setFit = useCallback(() => setMode('fit'), [])
  const setActual = useCallback(() => setMode('actual'), [])
  const setCustomScale = useCallback((scale: number) => {
    setCustomScaleState(clamp(scale, MIN_PREVIEW_SCALE, MAX_PREVIEW_SCALE))
    setMode('custom')
  }, [])
  const zoomIn = useCallback(() => {
    setCustomScaleState(previous => {
      const base = modeRef.current === 'custom' ? previous : geometry.scale

      return clamp(Math.round((base + ZOOM_STEP) * 100) / 100, MIN_PREVIEW_SCALE, MAX_PREVIEW_SCALE)
    })
    setMode('custom')
  }, [geometry.scale])
  const zoomOut = useCallback(() => {
    setCustomScaleState(previous => {
      const base = modeRef.current === 'custom' ? previous : geometry.scale

      return clamp(Math.round((base - ZOOM_STEP) * 100) / 100, MIN_PREVIEW_SCALE, MAX_PREVIEW_SCALE)
    })
    setMode('custom')
  }, [geometry.scale])
  const bumpReload = useCallback(() => setReloadNonce(previous => previous + 1), [])

  return {
    bumpReload,
    containerCallbackRef,
    geometry,
    metrics: measuredMetrics,
    mode,
    reloadNonce,
    resolvedMode,
    scalePercent: Math.round(geometry.scale * 100),
    setActual,
    setCustomScale,
    setFit,
    zoomIn,
    zoomOut
  }
}
