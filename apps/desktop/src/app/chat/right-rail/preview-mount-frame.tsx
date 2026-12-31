/**
 * Cross-origin preview mount renderer (C5): isolated preview-origin HTML/Canvas
 * in a sandboxed iframe, with Fit <-> 1:1 zoom inside an explicit overflow-clipped
 * wrapper so Chromium never inflates the scrollable stage.
 */

import { useStore } from '@nanostores/react'
import {
  type CSSProperties,
  type ReactNode,
  type RefObject,
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState
} from 'react'

import { $narrowViewport } from '@/components/pane-shell/tree/store'
import { PreviewDocumentFrame } from '@/components/ui/preview-document-frame'
import { useI18n } from '@/i18n'
import { desktopFsSessionOwner } from '@/lib/desktop-fs'
import { hostHas } from '@/lib/host-capabilities'
import { downloadGatewayFileWithFeedback } from '@/lib/media'
import { isBrowserHostedDesktop } from '@/lib/platform'
import {
  forgetPreviewMountForTab,
  type PreviewEntryHints,
  type PreviewMountActive,
  previewMountIdForTab,
  releasePreviewMount,
  rememberPreviewMount,
  requestPreviewMount
} from '@/lib/preview-mounts'
import { $touchPointer } from '@/lib/touch-interaction'
import { cn } from '@/lib/utils'
import { type PreviewRenderMode, type PreviewTarget, setPreviewRenderMode } from '@/store/preview'
import { PREVIEW_TILE_PREFIX } from '@/store/preview-explicit'
import {
  $narrowPreviewSheetBridge,
  $previewTheaterPaneId,
  $previewUnfoldedFullScreen,
  type NarrowPreviewSheetBridge,
  togglePreviewTheater,
  toggleUnfoldedPreviewFullScreen
} from '@/store/preview-shell'

import { PreviewEmptyState } from './preview-file'
import { previewDownloadPath } from './preview-file-views'
import type { useRemoteHtmlPreviewData } from './preview-file-watch'
import { type PreviewHeaderModeOption, type PreviewHeaderZoom, PreviewUnifiedHeader } from './preview-header'
import { type PreviewHeaderSlotModel, usePreviewHeaderZoom, useReportPreviewHeaderSlots } from './preview-header-slots'
import {
  appendPreviewCacheBust,
  type HermesPreviewMetrics,
  type PreviewZoomController,
  usePreviewZoom
} from './use-preview-zoom'

export const PREVIEW_MOUNT_SANDBOX =
  'allow-scripts allow-same-origin allow-forms allow-downloads allow-popups allow-modals'

export interface PreviewExpiredStateProps {
  onReopen: () => void
}

/** Expired / revoked mount recovery card: canonical copy + >= 44px action. */
export function PreviewExpiredState({ onReopen }: PreviewExpiredStateProps) {
  const { t } = useI18n()

  return (
    <div
      className="flex h-full w-full flex-col items-center justify-center gap-3 bg-(--ui-editor-surface-background) p-6 text-center"
      data-preview-expired=""
    >
      <div className="text-sm font-semibold text-foreground">{t.preview.previewExpiredTitle}</div>
      <button
        className="inline-flex min-h-11 items-center justify-center rounded-md border border-(--ui-stroke-tertiary) bg-background px-4 py-2 text-xs font-semibold text-foreground transition-colors hover:bg-accent/55"
        data-preview-expired-action=""
        onClick={onReopen}
        type="button"
      >
        {t.preview.previewExpiredAction}
      </button>
    </div>
  )
}

export interface PreviewMountFrameProps {
  className?: string
  entryHints?: PreviewEntryHints | null
  expired?: boolean
  frameRef?: RefObject<HTMLIFrameElement | null>
  mount: PreviewMountActive
  onMetrics?: (metrics: HermesPreviewMetrics) => void
  onReopen?: () => void
  stageRef?: RefObject<HTMLDivElement | null>
  title: string
  zoom?: PreviewZoomController
}

interface PreviewMountFrameViewProps extends Omit<PreviewMountFrameProps, 'frameRef' | 'stageRef' | 'zoom'> {
  frameRef: RefObject<HTMLIFrameElement | null>
  stageRef: (node: HTMLDivElement | null) => void
  zoom: PreviewZoomController
}

function PreviewMountFrameView({
  className,
  expired = false,
  frameRef,
  mount,
  onMetrics,
  onReopen,
  stageRef,
  title,
  zoom
}: PreviewMountFrameViewProps) {
  const { geometry, metrics, reloadNonce, resolvedMode } = zoom

  useEffect(() => {
    if (metrics) {
      onMetrics?.(metrics)
    }
  }, [metrics, onMetrics])

  if (expired) {
    return <PreviewExpiredState onReopen={onReopen ?? (() => undefined)} />
  }

  const stageStyle: CSSProperties = {
    height: '100%',
    overflow: 'auto',
    position: 'relative',
    width: '100%'
  }

  const clipStyle: CSSProperties = {
    height: `${geometry.clipHeight}px`,
    overflow: 'hidden',
    position: 'relative',
    width: `${geometry.clipWidth}px`
  }

  const frameStyle: CSSProperties = {
    border: 0,
    display: 'block',
    height: `${geometry.frameHeight}px`,
    transform: geometry.transform,
    transformOrigin: '0 0',
    width: `${geometry.frameWidth}px`
  }

  return (
    <div
      className={cn('h-full w-full overflow-hidden bg-white', className)}
      data-preview-mount-frame=""
      data-preview-zoom-mode={resolvedMode}
    >
      <div data-preview-mount-stage="" ref={stageRef} style={stageStyle}>
        <div data-preview-clip-wrapper="" style={clipStyle}>
          <iframe
            data-preview-mount-iframe=""
            key={mount.mount_id}
            ref={frameRef}
            sandbox={PREVIEW_MOUNT_SANDBOX}
            src={appendPreviewCacheBust(mount.preview_url, reloadNonce)}
            style={frameStyle}
            title={title}
          />
        </div>
      </div>
    </div>
  )
}

/**
 * Render an isolated preview-origin mount. The parent may pass the zoom
 * controller it already reads for the unified header; otherwise the frame owns one.
 * Controlled and uncontrolled wrappers are split so a parent controller never
 * creates a second ResizeObserver or window message listener.
 */
export function PreviewMountFrame(props: PreviewMountFrameProps) {
  return props.zoom ? (
    <ControlledPreviewMountFrame {...props} zoom={props.zoom} />
  ) : (
    <UncontrolledPreviewMountFrame {...props} />
  )
}

function ControlledPreviewMountFrame(props: PreviewMountFrameProps & { zoom: PreviewZoomController }) {
  const ownFrameRef = useRef<HTMLIFrameElement>(null)
  const frameRef = props.frameRef ?? ownFrameRef

  return (
    <PreviewMountFrameView
      {...props}
      frameRef={frameRef}
      stageRef={props.zoom.containerCallbackRef}
      zoom={props.zoom}
    />
  )
}

function UncontrolledPreviewMountFrame(props: PreviewMountFrameProps) {
  const ownFrameRef = useRef<HTMLIFrameElement>(null)
  const frameRef = props.frameRef ?? ownFrameRef
  const externalStageRef = props.stageRef
  const internalZoom = usePreviewZoom({
    containerRef: externalStageRef,
    entryHints: props.entryHints ?? null,
    frameRef,
    previewOrigin: props.mount.preview_origin
  })
  const { containerCallbackRef } = internalZoom
  const stageRef = useCallback(
    (node: HTMLDivElement | null) => {
      containerCallbackRef(node)

      if (externalStageRef) {
        externalStageRef.current = node
      }
    },
    [containerCallbackRef, externalStageRef]
  )

  return <PreviewMountFrameView {...props} frameRef={frameRef} stageRef={stageRef} zoom={internalZoom} />
}

/** Standalone hook helper for a parent that owns the frame refs (e.g. PreviewPane). */
export function usePreviewMountZoom(options: {
  containerRef: RefObject<HTMLDivElement | null>
  entryHints?: PreviewEntryHints | null
  frameRef: RefObject<HTMLIFrameElement | null>
  mount: PreviewMountActive
}) {
  return usePreviewZoom({
    containerRef: options.containerRef,
    entryHints: options.entryHints ?? null,
    frameRef: options.frameRef,
    previewOrigin: options.mount.preview_origin
  })
}

function useWindowSize(): { height: number; width: number } {
  const read = () => ({
    height: typeof window === 'undefined' ? 0 : window.innerHeight,
    width: typeof window === 'undefined' ? 0 : window.innerWidth
  })
  const [size, setSize] = useState(read)

  useEffect(() => {
    if (typeof window === 'undefined' || typeof window.addEventListener !== 'function') {
      return
    }

    const onResize = () => setSize(read())

    window.addEventListener('resize', onResize)

    return () => window.removeEventListener('resize', onResize)
  }, [])

  return size
}

/** Request (and lazily revoke) an isolated preview mount for a file tab. */
export function usePreviewMountForTarget({
  enabled,
  sessionId,
  tabId,
  target
}: {
  enabled: boolean
  sessionId?: string
  tabId?: string
  target: PreviewTarget
}) {
  const path = target.kind === 'file' ? target.path || target.source : ''
  const [mount, setMount] = useState<PreviewMountActive | null>(null)
  const [pending, setPending] = useState(enabled)
  const [reloadKey, setReloadKey] = useState(0)

  useEffect(() => {
    if (!enabled || !path) {
      setMount(null)
      setPending(false)

      return
    }

    const controller = new AbortController()
    const owner = desktopFsSessionOwner({ sessionId })
    let active = true
    let mountId: string | null = null

    setMount(null)
    setPending(true)
    void requestPreviewMount({
      connectionId: owner.connectionId,
      path,
      profile: owner.profile,
      sessionId,
      signal: controller.signal
    })
      .then(result => {
        if (!active) {
          if (result.mode === 'mount') {
            void releasePreviewMount(result.mount_id, owner)
          }

          return
        }

        setPending(false)

        if (result.mode !== 'mount') {
          return
        }

        mountId = result.mount_id
        setMount(result)

        if (tabId) {
          rememberPreviewMount(tabId, result.mount_id, owner)
        }
      })
      .catch(() => {
        if (active) {
          setPending(false)
        }

        // Aborted or offline: the fixed in-Hermes fallback frame stays.
      })

    return () => {
      active = false
      controller.abort()

      if (mountId) {
        if (tabId) {
          if (previewMountIdForTab(tabId) === null) {
            // The tab close handler already revoked and forgot this mount.
            return
          }

          forgetPreviewMountForTab(tabId, mountId)
        }

        void releasePreviewMount(mountId, owner)
      }
    }
  }, [enabled, path, reloadKey, sessionId, tabId])

  const reopen = useCallback(() => setReloadKey(key => key + 1), [])

  return { mount, pending, reopen }
}

function isHtmlFileTab(tabId: string | undefined, target: PreviewTarget): boolean {
  return Boolean(tabId) && target.kind === 'file' && target.previewKind === 'html'
}

function legacyModeSwitcherVisible(
  showUnifiedHeader: boolean,
  tabId: string | undefined,
  target: PreviewTarget,
  renderMode: PreviewRenderMode | undefined
): boolean {
  return !showUnifiedHeader && isHtmlFileTab(tabId, target) && renderMode !== 'source'
}

function selectRenderModeFor(tabId: string | undefined, next: PreviewRenderMode): void {
  if (tabId) {
    setPreviewRenderMode(tabId, next)
  }
}

function RemoteHtmlBody({
  html,
  onRetry,
  title
}: {
  html: ReturnType<typeof useRemoteHtmlPreviewData>
  onRetry: () => void
  title: string
}) {
  const { t } = useI18n()
  const frameRef = useRef<HTMLIFrameElement>(null)
  const [metrics, setMetrics] = useState<HermesPreviewMetrics | null>(null)
  const zoom = usePreviewZoom({ frameRef, metricsOverride: metrics })
  const headerZoom = usePreviewHeaderZoom(zoom)
  const slotModel = useMemo<PreviewHeaderSlotModel>(() => ({ zoom: headerZoom }), [headerZoom])

  useReportPreviewHeaderSlots('remote-html', slotModel)

  if (!html.document) {
    return (
      <PreviewEmptyState
        body={title}
        primaryAction={html.failed ? { label: t.preview.web.tryAgain, onClick: onRetry } : undefined}
        title={html.failed ? t.preview.unavailable : t.preview.loading}
      />
    )
  }

  const { geometry } = zoom
  const stageStyle: CSSProperties = {
    height: '100%',
    overflow: 'auto',
    position: 'relative',
    width: '100%'
  }
  const clipStyle: CSSProperties = {
    height: `${geometry.clipHeight}px`,
    overflow: 'hidden',
    position: 'relative',
    width: `${geometry.clipWidth}px`
  }
  const frameStyle: CSSProperties = {
    border: 0,
    display: 'block',
    height: `${geometry.frameHeight}px`,
    transform: geometry.transform,
    transformOrigin: '0 0',
    width: `${geometry.frameWidth}px`
  }

  return (
    <div className="absolute inset-0 flex bg-transparent" data-preview-remote-html="">
      <div data-preview-mount-stage="" ref={zoom.containerCallbackRef} style={stageStyle}>
        <div data-preview-clip-wrapper="" style={clipStyle}>
          <PreviewDocumentFrame
            className="border-0 bg-white"
            frameRef={frameRef}
            key={html.scripts ? 'interactive' : 'static'}
            onMetrics={setMetrics}
            referrerPolicy="no-referrer"
            sandbox={html.scripts ? 'allow-scripts' : ''}
            srcDoc={html.document}
            style={frameStyle}
            title={title}
          />
        </div>
      </div>
    </div>
  )
}

function headerModeOptions(
  canRenderHtmlFile: boolean,
  renderMode: PreviewRenderMode | undefined,
  selectRenderMode: (next: PreviewRenderMode) => void,
  labels: { rendered: string; source: string; viewModeAria: (mode: string) => string }
) {
  if (!canRenderHtmlFile) {
    return []
  }

  return [
    {
      active: renderMode !== 'source',
      ariaLabel: labels.viewModeAria(labels.rendered),
      id: 'rendered',
      label: labels.rendered,
      onSelect: () => selectRenderMode('preview')
    },
    {
      active: renderMode === 'source',
      ariaLabel: labels.viewModeAria(labels.source),
      id: 'source',
      label: labels.source,
      onSelect: () => selectRenderMode('source')
    }
  ]
}

function paneHeaderBindings(input: {
  bridgeActive: boolean
  hudExpandable: boolean
  narrowSheet: boolean
  onClose?: () => void
  previewPaneId: string | null
  sheetBridge: NarrowPreviewSheetBridge | null
  theaterPaneId: string | null
  unfoldedFullScreen: boolean
}) {
  const {
    bridgeActive,
    hudExpandable,
    narrowSheet,
    onClose,
    previewPaneId,
    sheetBridge,
    theaterPaneId,
    unfoldedFullScreen
  } = input
  const bridge = bridgeActive && sheetBridge ? sheetBridge : null
  const expanded = narrowSheet ? unfoldedFullScreen : theaterPaneId === previewPaneId
  let expandKind: 'sheet' | 'theater' | null = null

  if (narrowSheet) {
    expandKind = hudExpandable ? 'sheet' : null
  } else if (previewPaneId) {
    expandKind = 'theater'
  }

  let onToggleExpand: (() => void) | undefined

  if (narrowSheet) {
    onToggleExpand = hudExpandable ? toggleUnfoldedPreviewFullScreen : undefined
  } else if (previewPaneId) {
    const id = previewPaneId
    onToggleExpand = () => togglePreviewTheater(id)
  }

  return {
    expanded,
    expandKind,
    onCloseAllTabs: bridge?.closeAllTabs,
    onCloseTab: bridge?.closeTab,
    onDismiss: bridge ? bridge.dismiss : onClose,
    onSelectTab: bridge?.selectTab,
    onToggleExpand,
    tabs: bridge
      ? bridge.tabs.map(tab => ({ active: tab.active, closeable: tab.closeable, id: tab.id, title: tab.title }))
      : []
  }
}

function paneHeaderActions(
  target: PreviewTarget,
  mount: PreviewMountActive | null,
  mountZoom: PreviewZoomController,
  reloadPreview: () => void,
  sessionId?: string
) {
  const copyPath = target.path || target.source
  let onCopyPath: (() => void) | undefined

  if (copyPath) {
    onCopyPath = () => {
      void navigator.clipboard?.writeText(copyPath).catch(() => undefined)
    }
  }

  const downloadPath = previewDownloadPath(target)
  const onDownload = downloadPath
    ? () => {
        void downloadGatewayFileWithFeedback(downloadPath, sessionId ? { sessionId } : undefined)
      }
    : undefined

  return {
    onCopyPath,
    onDownload,
    onReload: mount ? mountZoom.bumpReload : reloadPreview,
    standaloneUrl: mount?.preview_url
  }
}

export interface PreviewPaneRuntime {
  canRenderHtmlFile: boolean
  headerBar: ReactNode
  headerOverlay: ReactNode
  mount: PreviewMountActive | null
  mountFrameRef: RefObject<HTMLIFrameElement | null>
  mountPending: boolean
  mountZoom: PreviewZoomController
  reopenMount: () => void
  selectRenderMode: (next: PreviewRenderMode) => void
  showLegacyModeSwitcher: boolean
  showUnifiedHeader: boolean
}

/** Everything the preview pane's unified header, zoom controller and mount need,
 *  kept out of PreviewPane so its render body stays within the health budget. */
function isRemoteHtmlTargetFor(target: PreviewTarget, renderMode: PreviewRenderMode | undefined): boolean {
  if (target.kind !== 'file' || target.previewKind !== 'html') {
    return false
  }

  return Boolean(target.dataUrl || target.transient || (!hostHas('webviewPreview') && renderMode !== 'source'))
}

function mountEnabledFor(
  target: PreviewTarget,
  renderMode: PreviewRenderMode | undefined,
  isRemoteHtmlTarget: boolean
): boolean {
  if (!isBrowserHostedDesktop() || !isRemoteHtmlTarget || renderMode === 'source') {
    return false
  }

  return target.kind === 'file'
}

function showUnifiedHeaderFor(target: PreviewTarget, portal: boolean, narrowSheet: boolean): boolean {
  return target.kind !== 'url' && (portal || narrowSheet)
}

function hudExpandableFor(viewport: { height: number; width: number }, touchPointer: boolean): boolean {
  return viewport.width >= 640 && viewport.width < 1024 && (!touchPointer || viewport.height > 520)
}

function previewPaneIdentity(tabId: string | undefined, sheetBridge: NarrowPreviewSheetBridge | null) {
  const previewPaneId = tabId ? `${PREVIEW_TILE_PREFIX}:${tabId}` : null
  const bridgeActive = Boolean(sheetBridge && previewPaneId && sheetBridge.paneId === previewPaneId)

  return { bridgeActive, previewPaneId }
}

function runtimeHeaderModes(
  headerSlots: PreviewHeaderSlotModel | null,
  fallbackModes: readonly PreviewHeaderModeOption[]
) {
  return headerSlots?.modes?.length ? headerSlots.modes : fallbackModes
}

function runtimeHeaderZoom(
  headerSlots: PreviewHeaderSlotModel | null,
  mount: PreviewMountActive | null,
  mountHeaderZoom: PreviewHeaderZoom
): PreviewHeaderZoom | undefined {
  return headerSlots?.zoom ?? (mount ? mountHeaderZoom : undefined)
}

export function usePreviewRuntime(options: {
  headerSlots?: PreviewHeaderSlotModel | null
  onClose?: () => void
  portal: boolean
  reload: () => void
  renderMode: PreviewRenderMode | undefined
  sessionId?: string
  tabId?: string
  target: PreviewTarget
}): PreviewPaneRuntime {
  const { headerSlots = null, onClose, portal, reload: reloadPreview, renderMode, sessionId, tabId, target } = options
  const isRemoteHtmlTarget = isRemoteHtmlTargetFor(target, renderMode)
  const { t } = useI18n()
  const narrowSheet = useStore($narrowViewport)
  const touchPointer = useStore($touchPointer)
  const sheetBridge = useStore($narrowPreviewSheetBridge)
  const theaterPaneId = useStore($previewTheaterPaneId)
  const unfoldedFullScreen = useStore($previewUnfoldedFullScreen)
  const viewport = useWindowSize()
  const mountFrameRef = useRef<HTMLIFrameElement>(null)
  const mountEnabled = mountEnabledFor(target, renderMode, isRemoteHtmlTarget)
  const {
    mount,
    pending: mountPending,
    reopen: reopenMount
  } = usePreviewMountForTarget({ enabled: mountEnabled, sessionId, tabId, target })
  const mountZoom = usePreviewZoom({
    entryHints: mount?.entry_hints ?? null,
    frameRef: mountFrameRef,
    previewOrigin: mount?.preview_origin ?? null
  })
  const mountHeaderZoom = usePreviewHeaderZoom(mountZoom)
  const { bridgeActive, previewPaneId } = previewPaneIdentity(tabId, sheetBridge)
  const showUnifiedHeader = showUnifiedHeaderFor(target, portal, narrowSheet)
  const hudExpandable = hudExpandableFor(viewport, touchPointer)
  const headerTitle = target.label || t.preview.web.fallbackTitle
  const canRenderHtmlFile = isHtmlFileTab(tabId, target)
  const selectRenderMode = useCallback((next: PreviewRenderMode) => selectRenderModeFor(tabId, next), [tabId])
  const fallbackModes = headerModeOptions(canRenderHtmlFile, renderMode, selectRenderMode, {
    rendered: t.preview.renderedPreview,
    source: t.preview.source,
    viewModeAria: t.preview.viewModeAria
  })
  const headerModes = runtimeHeaderModes(headerSlots, fallbackModes)
  const bindings = paneHeaderBindings({
    bridgeActive,
    hudExpandable,
    narrowSheet,
    onClose,
    previewPaneId,
    sheetBridge,
    theaterPaneId,
    unfoldedFullScreen
  })
  const actions = paneHeaderActions(target, mount, mountZoom, reloadPreview, sessionId)
  const header = showUnifiedHeader ? (
    <PreviewUnifiedHeader
      {...bindings}
      {...actions}
      actions={headerSlots?.actions}
      canEdit={false}
      canExport={false}
      modes={headerModes}
      title={headerTitle}
      variant={narrowSheet ? 'hud' : 'desktop'}
      zoom={runtimeHeaderZoom(headerSlots, mount, mountHeaderZoom)}
    />
  ) : null

  return {
    canRenderHtmlFile,
    headerBar: narrowSheet ? null : header,
    headerOverlay: narrowSheet ? header : null,
    mount,
    mountFrameRef,
    mountPending,
    mountZoom,
    reopenMount,
    selectRenderMode,
    showLegacyModeSwitcher: legacyModeSwitcherVisible(showUnifiedHeader, tabId, target, renderMode),
    showUnifiedHeader
  }
}

/** Render the isolated mount when available, else the fixed in-Hermes fallback. */
export function PreviewRemoteHtmlSlot({
  chrome,
  html,
  title
}: {
  chrome: PreviewPaneRuntime
  html: ReturnType<typeof useRemoteHtmlPreviewData>
  title: string
}) {
  if (!chrome.mount) {
    return <RemoteHtmlBody html={html} onRetry={html.reload} title={title} />
  }

  return (
    <PreviewMountFrame
      entryHints={chrome.mount.entry_hints}
      frameRef={chrome.mountFrameRef}
      mount={chrome.mount}
      onReopen={chrome.reopenMount}
      title={title}
      zoom={chrome.mountZoom}
    />
  )
}
