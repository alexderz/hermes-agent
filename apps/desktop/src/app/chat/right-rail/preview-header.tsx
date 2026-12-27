/**
 * Unified preview header (C4/§4.1).
 *
 *  - Narrow / touch (`variant="hud"`): Variant C — floating top-left pill
 *    (back + filename + tab-count trigger) and top-right pill (mode, Fit/1:1,
 *    unfolded expand, tuck HUD, More), collapsing to a single `HUD ▾` chip.
 *  - Desktop (`variant="desktop"`): compact 40px bar, title-only (the zone tab
 *    strip owns tabs) with segmented mode, zoom, Theater toggle and More.
 *
 * Every popover opens on CLICK only. `aria-expanded` lives on popover triggers;
 * `aria-pressed` lives strictly on toggle buttons (Fit / 1:1, mode, expand).
 */

import { useStore } from '@nanostores/react'
import { type ReactNode, useCallback, useEffect, useRef, useState } from 'react'

import { useI18n } from '@/i18n'
import { cn } from '@/lib/utils'
import { $previewHudTucked, setPreviewHudTucked } from '@/store/preview-shell'

export interface PreviewHeaderTab {
  id: string
  title: string
  active: boolean
  closeable: boolean
}

export interface PreviewHeaderModeOption {
  id: string
  label: string
  shortLabel?: string
  ariaLabel?: string
  active: boolean
  onSelect: () => void
}

export interface PreviewHeaderZoom {
  resolvedMode: 'actual' | 'custom' | 'fit'
  scalePercent: number
  onActual: () => void
  onFit: () => void
  onZoomIn: () => void
  onZoomOut: () => void
}

export interface PreviewUnifiedHeaderProps {
  /** Pane-contributed trailing controls (Edit/Export, artifact version/download, PDF open). */
  actions?: ReactNode
  canEdit?: boolean
  canExport?: boolean
  dismissLabel?: string
  expanded?: boolean
  expandKind?: 'sheet' | 'theater' | null
  modes?: readonly PreviewHeaderModeOption[]
  onCloseAllTabs?: () => void
  onCloseTab?: (id: string) => void
  onCopyPath?: () => void
  onDismiss?: () => void
  onDownload?: () => void
  onEdit?: () => void
  onExport?: () => void
  onOpenGithub?: () => void
  onOpenStandalone?: () => void
  onReload?: () => void
  onSelectTab?: (id: string) => void
  onToggleExpand?: () => void
  standaloneUrl?: string
  tabs?: readonly PreviewHeaderTab[]
  title: string
  variant: 'desktop' | 'hud'
  zoom?: PreviewHeaderZoom
}

type PopoverId = 'more' | 'tabs' | 'zoom'

function PopoverAnchor({
  align = 'end',
  children,
  id,
  label,
  onOpenChange,
  open,
  trigger
}: {
  align?: 'end' | 'start'
  children: ReactNode
  id: PopoverId
  label: string
  onOpenChange: (open: boolean) => void
  open: boolean
  trigger: ReactNode
}) {
  const anchorRef = useRef<HTMLDivElement>(null)

  useEffect(() => {
    if (!open) {
      return
    }

    const onPointerDown = (event: PointerEvent) => {
      const node = event.target

      if (node instanceof Node && anchorRef.current?.contains(node)) {
        return
      }

      onOpenChange(false)
    }

    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape') {
        event.stopPropagation()
        onOpenChange(false)
      }
    }

    document.addEventListener('pointerdown', onPointerDown, true)
    document.addEventListener('keydown', onKeyDown, true)

    return () => {
      document.removeEventListener('pointerdown', onPointerDown, true)
      document.removeEventListener('keydown', onKeyDown, true)
    }
  }, [onOpenChange, open])

  return (
    <div className="relative flex min-w-0 items-center" ref={anchorRef}>
      {trigger}
      {open && (
        <div
          aria-label={label}
          className={cn(
            'absolute top-full z-30 mt-1 min-w-56 rounded-lg border border-(--ui-stroke-tertiary) bg-popover p-1 text-popover-foreground shadow-lg',
            align === 'end' ? 'end-0' : 'start-0'
          )}
          data-preview-popover={id}
          role="menu"
        >
          {children}
        </div>
      )}
    </div>
  )
}

const REMOTE_OR_BLANK_ADDRESS = /^(about|blob|chrome|data|devtools|javascript):/i

function openStandalone(standaloneUrl?: string, onOpenStandalone?: () => void) {
  if (onOpenStandalone) {
    onOpenStandalone()

    return
  }

  if (standaloneUrl && !REMOTE_OR_BLANK_ADDRESS.test(standaloneUrl)) {
    window.open(standaloneUrl, '_blank', 'noopener,noreferrer')
  }
}

export function PreviewTabPopover({
  onCloseAllTabs,
  onCloseTab,
  onSelectTab,
  tabs
}: {
  onCloseAllTabs?: () => void
  onCloseTab?: (id: string) => void
  onSelectTab?: (id: string) => void
  tabs: readonly PreviewHeaderTab[]
}) {
  const { t } = useI18n()

  return (
    <div className="flex flex-col gap-0.5" data-preview-tab-popover="">
      <div className="px-2 py-1.5 text-[0.6875rem] font-semibold text-muted-foreground">
        {t.preview.tabsCount(tabs.length)}
      </div>
      {tabs.map(tab => (
        <div className="flex items-center gap-1" key={tab.id}>
          <button
            aria-current={tab.active ? 'true' : undefined}
            className={cn(
              'flex min-h-11 min-w-0 flex-1 items-center truncate rounded-md px-2 text-start text-xs',
              tab.active ? 'bg-accent/60 font-semibold text-foreground' : 'text-foreground/90 hover:bg-accent/40'
            )}
            data-preview-tab-select={tab.id}
            onClick={() => onSelectTab?.(tab.id)}
            type="button"
          >
            <span className="truncate">{tab.title}</span>
          </button>
          {tab.closeable && onCloseTab ? (
            <button
              aria-label={t.preview.closeTab(tab.title)}
              className="flex size-11 shrink-0 items-center justify-center rounded-md text-muted-foreground hover:bg-accent/50 hover:text-foreground"
              data-preview-tab-close={tab.id}
              onClick={() => onCloseTab(tab.id)}
              type="button"
            >
              ×
            </button>
          ) : null}
        </div>
      ))}
      {onCloseAllTabs ? (
        <button
          className="mt-1 flex min-h-11 w-full items-center rounded-md border-t border-(--ui-stroke-tertiary) px-2 text-xs font-semibold text-foreground hover:bg-accent/40"
          data-preview-close-all=""
          onClick={onCloseAllTabs}
          type="button"
        >
          {t.preview.closeAllTabs}
        </button>
      ) : null}
    </div>
  )
}

export function PreviewZoomPopover({ zoom }: { zoom: PreviewHeaderZoom }) {
  const { t } = useI18n()

  return (
    <div className="flex flex-col gap-1 p-1" data-preview-zoom-popover="">
      <div className="flex items-center justify-between gap-3 px-1.5 py-1 text-[0.6875rem] font-semibold">
        <span>{t.preview.zoomMenu}</span>
        <span data-preview-zoom-readout="">{zoom.scalePercent}%</span>
      </div>
      <div className="flex gap-1">
        <button
          aria-pressed={zoom.resolvedMode === 'fit'}
          className={cn(
            'min-h-11 flex-1 rounded-md px-2 text-xs font-semibold',
            zoom.resolvedMode === 'fit' ? 'bg-accent/70 text-foreground' : 'text-muted-foreground hover:bg-accent/40'
          )}
          data-preview-zoom-fit=""
          onClick={zoom.onFit}
          type="button"
        >
          {t.preview.fitToWidth}
        </button>
        <button
          aria-pressed={zoom.resolvedMode === 'actual'}
          className={cn(
            'min-h-11 flex-1 rounded-md px-2 text-xs font-semibold',
            zoom.resolvedMode === 'actual' ? 'bg-accent/70 text-foreground' : 'text-muted-foreground hover:bg-accent/40'
          )}
          data-preview-zoom-actual=""
          onClick={zoom.onActual}
          type="button"
        >
          {t.preview.actualSize}
        </button>
      </div>
      <div className="flex items-center gap-1">
        <button
          aria-label={t.preview.zoomOut}
          className="flex size-11 shrink-0 items-center justify-center rounded-md text-sm hover:bg-accent/40"
          data-preview-zoom-out=""
          onClick={zoom.onZoomOut}
          type="button"
        >
          −
        </button>
        <span className="flex-1 text-center text-xs tabular-nums">{zoom.scalePercent}%</span>
        <button
          aria-label={t.preview.zoomIn}
          className="flex size-11 shrink-0 items-center justify-center rounded-md text-sm hover:bg-accent/40"
          data-preview-zoom-in=""
          onClick={zoom.onZoomIn}
          type="button"
        >
          +
        </button>
      </div>
    </div>
  )
}

export function PreviewMoreMenu(props: PreviewUnifiedHeaderProps & { onOpenChange?: (open: boolean) => void }) {
  const { t } = useI18n()
  const {
    actions,
    onCopyPath,
    onDownload,
    onEdit,
    onExport,
    onOpenChange,
    onOpenGithub,
    onOpenStandalone,
    onReload,
    standaloneUrl,
    variant
  } = props
  const hudActions = variant === 'hud' ? actions : null
  const canEdit = props.canEdit !== false && Boolean(onEdit)
  const canExport = props.canExport !== false && Boolean(onExport)
  const canStandalone = Boolean(onOpenStandalone) || Boolean(standaloneUrl)
  const items: { icon: string; label: string; onSelect: () => void; slot: string }[] = []

  if (canStandalone) {
    items.push({
      icon: '↗',
      label: t.preview.openStandaloneTab,
      onSelect: () => openStandalone(standaloneUrl, onOpenStandalone),
      slot: 'standalone'
    })
  }

  if (onReload) {
    items.push({ icon: '⟳', label: t.preview.reload, onSelect: onReload, slot: 'reload' })
  }

  if (canEdit && onEdit) {
    items.push({ icon: '✎', label: t.preview.edit, onSelect: onEdit, slot: 'edit' })
  }

  if (canExport && onExport) {
    items.push({ icon: '⇩', label: t.preview.export, onSelect: onExport, slot: 'export' })
  }

  if (onOpenGithub) {
    items.push({ icon: '◉', label: t.preview.openOnGithub, onSelect: onOpenGithub, slot: 'github' })
  }

  if (onDownload) {
    items.push({ icon: '⇣', label: t.fileMenu.download, onSelect: onDownload, slot: 'download' })
  }

  if (onCopyPath) {
    items.push({ icon: '❐', label: t.preview.copyPath, onSelect: onCopyPath, slot: 'copy-path' })
  }

  if (items.length === 0 && !hudActions) {
    return null
  }

  return (
    <div className="flex flex-col gap-0.5" data-preview-more-popover="">
      {hudActions ? (
        <div
          className="flex flex-wrap items-center gap-0.5 border-b border-(--ui-stroke-tertiary) pb-0.5"
          data-preview-header-actions=""
          onClick={event => {
            // A nested menu trigger (ReportExportMenu's Export) must keep its
            // own menu alive: only plain actions dismiss the More popover.
            const target = event.target

            if (target instanceof Element && target.closest('[aria-haspopup="menu"]')) {
              return
            }

            onOpenChange?.(false)
          }}
        >
          {hudActions}
        </div>
      ) : null}
      <div className="px-2 py-1.5 text-[0.6875rem] font-semibold text-muted-foreground">{t.preview.moreActions}</div>
      {items.map(item => (
        <button
          className="flex min-h-11 w-full items-center gap-2 rounded-md px-2 text-start text-xs text-foreground hover:bg-accent/40"
          data-preview-more-item={item.slot}
          key={item.slot}
          onClick={() => {
            item.onSelect()
            onOpenChange?.(false)
          }}
          type="button"
        >
          <span aria-hidden="true" className="w-4 text-center opacity-70">
            {item.icon}
          </span>
          <span>{item.label}</span>
        </button>
      ))}
    </div>
  )
}

function moreMenuItems(props: PreviewUnifiedHeaderProps): boolean {
  const canEdit = props.canEdit !== false && Boolean(props.onEdit)
  const canExport = props.canExport !== false && Boolean(props.onExport)

  return Boolean(
    (props.variant === 'hud' && props.actions) ||
    props.onOpenStandalone ||
    props.standaloneUrl ||
    props.onReload ||
    canEdit ||
    canExport ||
    props.onOpenGithub ||
    props.onDownload ||
    props.onCopyPath
  )
}

function ModeControl({ modes, variant }: { modes: readonly PreviewHeaderModeOption[]; variant: 'desktop' | 'hud' }) {
  const { t } = useI18n()

  if (modes.length <= 1) {
    return null
  }

  const activeIndex = modes.findIndex(mode => mode.active)
  const active = activeIndex >= 0 ? modes[activeIndex] : modes[0]
  const next = modes[(Math.max(0, activeIndex) + 1) % modes.length]

  if (variant === 'hud') {
    return (
      <button
        aria-label={active.ariaLabel ?? t.preview.viewModeAria(active.label)}
        aria-pressed
        className="flex min-h-11 min-w-11 shrink-0 items-center rounded-full px-3 text-xs font-semibold text-foreground"
        data-preview-mode=""
        data-preview-mode-active={active.id}
        onClick={next.onSelect}
        type="button"
      >
        {active.shortLabel ?? active.label}
      </button>
    )
  }

  return (
    <div className="flex items-center gap-0.5" data-preview-mode-group="">
      {modes.map(mode => (
        <button
          aria-label={mode.ariaLabel}
          aria-pressed={mode.active}
          className={cn(
            'flex h-8 items-center rounded-md px-2 text-[0.6875rem] font-semibold',
            mode.active ? 'bg-accent/70 text-foreground' : 'text-muted-foreground hover:bg-accent/40'
          )}
          data-preview-mode={mode.id}
          key={mode.id}
          onClick={mode.onSelect}
          type="button"
        >
          {mode.label}
        </button>
      ))}
    </div>
  )
}

function HeaderDismissButton({ label, onDismiss }: { label: string; onDismiss?: () => void }) {
  if (!onDismiss) {
    return null
  }

  return (
    <button
      aria-label={label}
      className="flex min-h-11 min-w-11 shrink-0 items-center justify-center rounded-full text-[0.95rem] text-foreground"
      data-preview-dismiss=""
      onClick={onDismiss}
      type="button"
    >
      ←
    </button>
  )
}

function HeaderTabsPill(
  props: PreviewUnifiedHeaderProps & { onClose: () => void; onOpenChange: (open: boolean) => void; open: boolean }
) {
  const { t } = useI18n()
  const { onClose, onOpenChange, open, tabs = [], title, variant } = props
  const enabled = variant === 'hud' && Boolean(props.onSelectTab || props.onCloseTab || props.onCloseAllTabs)

  if (!enabled) {
    return (
      <span className="flex min-h-11 min-w-0 max-w-48 items-center truncate px-1 text-xs font-semibold text-foreground">
        {title}
      </span>
    )
  }

  return (
    <PopoverAnchor
      align="start"
      id="tabs"
      label={t.preview.tabsCount(tabs.length)}
      onOpenChange={onOpenChange}
      open={open}
      trigger={
        <button
          aria-expanded={open}
          aria-haspopup="menu"
          className="flex min-h-11 min-w-0 max-w-full items-center gap-1.5 overflow-hidden rounded-full px-3 text-xs font-semibold text-foreground"
          data-preview-tab-trigger=""
          onClick={() => onOpenChange(!open)}
          type="button"
        >
          <span className="truncate">{title}</span>
          <span className="shrink-0 tabular-nums opacity-70">▾{tabs.length}</span>
        </button>
      }
    >
      <PreviewTabPopover
        onCloseAllTabs={
          props.onCloseAllTabs
            ? () => {
                props.onCloseAllTabs?.()
                onClose()
              }
            : undefined
        }
        onCloseTab={props.onCloseTab}
        onSelectTab={
          props.onSelectTab
            ? id => {
                props.onSelectTab?.(id)
                onClose()
              }
            : undefined
        }
        tabs={tabs}
      />
    </PopoverAnchor>
  )
}

function HeaderZoomControl({
  onOpenChange,
  open,
  zoom
}: {
  onOpenChange: (open: boolean) => void
  open: boolean
  zoom?: PreviewHeaderZoom
}) {
  const { t } = useI18n()

  if (!zoom) {
    return null
  }

  return (
    <PopoverAnchor
      align="end"
      id="zoom"
      label={t.preview.zoomMenu}
      onOpenChange={onOpenChange}
      open={open}
      trigger={
        <button
          aria-expanded={open}
          aria-haspopup="menu"
          className="flex min-h-11 min-w-11 shrink-0 items-center rounded-full px-3 text-xs font-semibold text-foreground"
          data-preview-zoom-trigger=""
          onClick={() => onOpenChange(!open)}
          type="button"
        >
          {zoomTriggerLabel(zoom, t.preview.fitToWidth, t.preview.actualSize)}
        </button>
      }
    >
      <PreviewZoomPopover zoom={zoom} />
    </PopoverAnchor>
  )
}

function HeaderExpandControl({
  expanded,
  expandKind,
  onToggleExpand,
  variant
}: Pick<PreviewUnifiedHeaderProps, 'expanded' | 'expandKind' | 'onToggleExpand' | 'variant'>) {
  const { t } = useI18n()

  if (!expandKind || !onToggleExpand) {
    return null
  }

  if (variant === 'hud') {
    const label = expanded ? t.preview.sheetWidth : t.preview.fullScreen

    return (
      <button
        aria-label={label}
        aria-pressed={Boolean(expanded)}
        className="flex min-h-11 min-w-11 shrink-0 items-center justify-center rounded-full text-xs font-semibold text-foreground"
        data-preview-expand=""
        onClick={onToggleExpand}
        type="button"
      >
        ⛶
      </button>
    )
  }

  return (
    <button
      aria-pressed={Boolean(expanded)}
      className="flex h-8 shrink-0 items-center gap-1 rounded-md px-2 text-[0.6875rem] font-semibold text-muted-foreground hover:bg-accent/40 hover:text-foreground"
      data-preview-expand=""
      onClick={onToggleExpand}
      type="button"
    >
      {expandKind === 'theater'
        ? expanded
          ? t.preview.collapseStage
          : t.preview.expandStage
        : expanded
          ? t.preview.sheetWidth
          : t.preview.fullScreen}
    </button>
  )
}

function HeaderMoreControl({
  headerProps,
  onOpenChange,
  open
}: {
  headerProps: PreviewUnifiedHeaderProps
  onOpenChange: (open: boolean) => void
  open: boolean
}) {
  const { t } = useI18n()

  if (!moreMenuItems(headerProps)) {
    return null
  }

  return (
    <PopoverAnchor
      align="end"
      id="more"
      label={t.preview.moreActions}
      onOpenChange={onOpenChange}
      open={open}
      trigger={
        <button
          aria-expanded={open}
          aria-haspopup="menu"
          aria-label={t.preview.moreActions}
          className="flex min-h-11 min-w-11 shrink-0 items-center justify-center rounded-full text-sm font-bold text-foreground"
          data-preview-more-trigger=""
          onClick={() => onOpenChange(!open)}
          type="button"
        >
          ···
        </button>
      }
    >
      <PreviewMoreMenu {...headerProps} onOpenChange={onOpenChange} />
    </PopoverAnchor>
  )
}

function HeaderTuckButton({ onTuck, variant }: { onTuck: () => void; variant: PreviewUnifiedHeaderProps['variant'] }) {
  const { t } = useI18n()

  if (variant !== 'hud') {
    return null
  }

  return (
    <button
      aria-label={t.preview.tuckHud}
      className="flex min-h-11 min-w-11 shrink-0 items-center justify-center rounded-full text-xs text-foreground"
      data-preview-hud-tuck=""
      onClick={onTuck}
      type="button"
    >
      ▴
    </button>
  )
}

function zoomTriggerLabel(zoom: PreviewHeaderZoom, fitLabel: string, actualLabel: string): string {
  if (zoom.resolvedMode === 'fit') {
    return fitLabel
  }

  if (zoom.resolvedMode === 'actual') {
    return actualLabel
  }

  return `${zoom.scalePercent}%`
}

export function PreviewUnifiedHeader(props: PreviewUnifiedHeaderProps) {
  const { t } = useI18n()
  const {
    actions,
    dismissLabel,
    expandKind,
    expanded,
    modes = [],
    onDismiss,
    onToggleExpand,
    title,
    variant,
    zoom
  } = props
  const tucked = useStore($previewHudTucked)
  const [popover, setPopover] = useState<PopoverId | null>(null)

  useEffect(() => {
    if (tucked) {
      setPopover(null)
    }
  }, [tucked])

  const closePopover = useCallback(() => setPopover(null), [])
  const setOpen = useCallback((id: PopoverId, open: boolean) => {
    setPopover(current => (open ? id : current === id ? null : current))
  }, [])

  if (variant === 'hud' && tucked) {
    return (
      <div
        className="pointer-events-none absolute inset-x-0 top-0 z-20 flex items-start justify-end p-2"
        data-preview-header=""
        data-preview-header-variant="hud"
        data-preview-hud-tucked=""
      >
        <button
          aria-expanded={false}
          className="pointer-events-auto flex min-h-11 min-w-11 items-center justify-center rounded-full border border-(--ui-stroke-tertiary) bg-(--ui-bg-elevated) px-3 text-xs font-semibold text-foreground shadow-lg"
          data-preview-hud-reveal=""
          onClick={() => setPreviewHudTucked(false)}
          type="button"
        >
          {t.preview.revealHud}
        </button>
      </div>
    )
  }

  const dismissButton = <HeaderDismissButton label={dismissLabel ?? t.common.close} onDismiss={onDismiss} />
  const tabsPill = (
    <HeaderTabsPill
      {...props}
      onClose={closePopover}
      onOpenChange={open => setOpen('tabs', open)}
      open={popover === 'tabs'}
    />
  )
  const zoomControl = (
    <HeaderZoomControl onOpenChange={open => setOpen('zoom', open)} open={popover === 'zoom'} zoom={zoom} />
  )
  const expandButton = (
    <HeaderExpandControl
      expanded={expanded}
      expandKind={expandKind}
      onToggleExpand={onToggleExpand}
      variant={variant}
    />
  )
  const moreControl = (
    <HeaderMoreControl headerProps={props} onOpenChange={open => setOpen('more', open)} open={popover === 'more'} />
  )
  const tuckButton = (
    <HeaderTuckButton
      onTuck={() => {
        setPopover(null)
        setPreviewHudTucked(true)
      }}
      variant={variant}
    />
  )

  if (variant === 'hud') {
    return (
      <div
        className="pointer-events-none absolute inset-x-0 top-0 z-20"
        data-preview-header=""
        data-preview-header-variant="hud"
        style={{
          alignItems: 'center',
          display: 'flex',
          gap: 6,
          justifyContent: 'space-between',
          padding: '6px 8px',
          width: '100%'
        }}
      >
        <div
          className="pointer-events-auto flex min-h-11 min-w-0 items-center gap-0.5 rounded-full border border-(--ui-stroke-tertiary) bg-(--ui-bg-elevated) px-1 shadow-lg"
          data-preview-hud-left=""
          style={{ flex: '0 1 auto', minWidth: 0 }}
        >
          {dismissButton}
          {tabsPill}
        </div>
        <div
          className="pointer-events-auto flex min-h-11 shrink-0 items-center gap-0.5 rounded-full border border-(--ui-stroke-tertiary) bg-(--ui-bg-elevated) px-1 shadow-lg"
          data-preview-hud-right=""
          style={{ flex: '0 0 auto' }}
        >
          <ModeControl modes={modes} variant="hud" />
          {zoomControl}
          {expandButton}
          {tuckButton}
          {moreControl}
        </div>
      </div>
    )
  }

  return (
    <div
      className="flex h-10 shrink-0 items-center gap-1 border-b border-(--ui-stroke-secondary) px-1.5"
      data-preview-header=""
      data-preview-header-variant="desktop"
    >
      {dismissButton}
      <span
        className="min-w-0 flex-1 truncate text-start text-xs font-semibold text-foreground"
        data-preview-header-title=""
      >
        {title}
      </span>
      {actions ? (
        <div className="flex shrink-0 items-center gap-1" data-preview-header-actions="">
          {actions}
        </div>
      ) : null}
      <ModeControl modes={modes} variant="desktop" />
      {zoomControl}
      {expandButton}
      {moreControl}
    </div>
  )
}
