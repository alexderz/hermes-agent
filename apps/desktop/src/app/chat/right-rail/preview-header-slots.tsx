import { createContext, type ReactNode, useContext, useEffect, useMemo } from 'react'

import type { PreviewHeaderModeOption, PreviewHeaderZoom } from './preview-header'
import type { PreviewZoomController } from './use-preview-zoom'

/** Header controls a preview body contributes to the pane's unified header. */
export interface PreviewHeaderSlotModel {
  /** Trailing action controls (Edit/Export, artifact version/download, PDF open). */
  actions?: ReactNode
  /** Pane-specific view modes (Markdown/Text/Diff/SVG/Artifact). */
  modes?: readonly PreviewHeaderModeOption[]
  /** Pane-specific zoom controller (Images/SVG/fallback remote HTML). */
  zoom?: PreviewHeaderZoom
}

interface PreviewHeaderSlotsContextValue {
  enabled: boolean
  report: (owner: string, model: PreviewHeaderSlotModel | null) => void
}

const PreviewHeaderSlotsContext = createContext<PreviewHeaderSlotsContextValue>({
  enabled: false,
  report: () => undefined
})

export function PreviewHeaderSlotsProvider({
  children,
  enabled,
  report
}: {
  children: ReactNode
  enabled: boolean
  report: (owner: string, model: PreviewHeaderSlotModel | null) => void
}) {
  const value = useMemo(() => ({ enabled, report }), [enabled, report])

  return <PreviewHeaderSlotsContext.Provider value={value}>{children}</PreviewHeaderSlotsContext.Provider>
}

/** True when the pane's unified header is showing, so bodies suppress their own bars. */
export function usePreviewHeaderSlotsEnabled(): boolean {
  return useContext(PreviewHeaderSlotsContext).enabled
}

/** Publish (or clear) this body's controls for the unified header. */
export function useReportPreviewHeaderSlots(owner: string, model: PreviewHeaderSlotModel | null): void {
  const { enabled, report } = useContext(PreviewHeaderSlotsContext)

  useEffect(() => {
    if (!enabled) {
      return
    }

    report(owner, model)

    return () => report(owner, null)
  }, [enabled, owner, report, model])
}

/** Stable header zoom snapshot for a usePreviewZoom controller. */
export function usePreviewHeaderZoom(zoom: PreviewZoomController): PreviewHeaderZoom {
  const { resolvedMode, scalePercent, setActual, setFit, zoomIn, zoomOut } = zoom

  return useMemo(
    () => ({
      onActual: setActual,
      onFit: setFit,
      onZoomIn: zoomIn,
      onZoomOut: zoomOut,
      resolvedMode,
      scalePercent
    }),
    [resolvedMode, scalePercent, setActual, setFit, zoomIn, zoomOut]
  )
}
