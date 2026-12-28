/**
 * Narrow-viewport edge overlays — the tree's take on the app's hover-reveal
 * collapse. Collapsible panes leave the grid below the sidebar-collapse
 * breakpoint; an edge strip (hover) or PANE_TOGGLE_REVEAL_EVENT (⌘B / ⌘G /
 * titlebar toggles route here on narrow) slides the pane OVER the layout
 * instead of squeezing it. Event reveals pin; hover reveals follow the mouse.
 */

import { useStore } from '@nanostores/react'
import { type CSSProperties, type MouseEventHandler, useCallback, useEffect, useMemo, useRef, useState } from 'react'

import { useTitlebarHeight } from '@/app/shell/use-touch-titlebar'
import { Codicon } from '@/components/ui/codicon'
import { PaneTab, PaneTabLabel, PaneTabStrip } from '@/components/ui/pane-tab'
import { usePaneTabKeyboard } from '@/components/ui/pane-tab-keyboard'
import { ContribBoundary, ContribRender } from '@/contrib/react/boundary'
import { useContributions } from '@/contrib/react/use-contributions'
import { contributionById } from '@/contrib/registry'
import type { Contribution } from '@/contrib/types'
import { translateNow } from '@/i18n/runtime'
import { ESCAPE_PRIORITY, isTopEscapeLayer, pushEscapeLayer } from '@/lib/escape-layers'
import { hostHas } from '@/lib/host-capabilities'
import { $touchPointer } from '@/lib/touch-interaction'
import { cn } from '@/lib/utils'
import { $edgeHoverReveal } from '@/store/edge-hover-reveal'
import { $chatOnboardingSolo } from '@/store/onboarding-intro'
import { $paneStates } from '@/store/panes'
import { $unfoldedPreviewFullScreen, setNarrowPreviewSheetBridge } from '@/store/preview-shell'
import { $userSessionOpenRevision, LAUNCH_USER_SESSION_OPEN } from '@/store/session-open-intent'
import { usePortalShell } from '@/store/shell-variant'

import { PANE_TOGGLE_REVEAL_EVENT } from '../..'
import { useWindowControlsOverlap, windowControlsDragOverlap } from '../../geometry'
import { $narrowOverlayPaneIds } from '../../narrow-overlay-state'
import { NO_PANE_GROUP } from '../../pane-visibility'
import { allPaneIds, findGroupOfPane, type LayoutNode } from '../model'
import { $hiddenTreePanes, $layoutTree, $narrowViewport, closeTabPane } from '../store'
import { $routeCollapsedPanes } from '../store-route-collapse'

import { KeepAlivePaneSlot, useStablePaneHosts } from './keep-alive-panes'
import { fixedTrackSize, paneChrome, type TrackContext } from './track-model'

/** Grace delay before dismissing an unpinned hover-revealed overlay after the pointer leaves. */
export const HOVER_LEAVE_CLOSE_MS = 500

/** A zone is the Chats drawer when `panes` includes `sessions` (a generated id, alone or beside Bots),
 *  or its id is `grp-sessions` (layout presets) or `sessions`. */
export function isSessionsDrawer(zone: { id: string; panes: readonly string[] } | null, revealedId: string): boolean {
  if (revealedId === 'sessions') {
    return true
  }

  if (!zone) {
    return false
  }

  return zone.panes.includes('sessions') || zone.id === 'grp-sessions' || zone.id === 'sessions'
}

/** A dismiss control belongs on a right-side sheet (placement other than `left`, including a preview's
 *  `main`) and never on the Chats drawer, even when a right-placement mate is stacked into that zone. */
export function showsNarrowSheetDismiss(
  zone: { id: string; panes: readonly string[] } | null,
  pane: { id: string; placement?: string }
): boolean {
  return pane.placement !== 'left' && !isSessionsDrawer(zone, pane.id)
}

function sheetTitleText(pane: Contribution): string {
  const chrome = paneChrome(pane)

  return chrome.tabTitleText?.() || pane.title || pane.id
}

const NO_DRAG_STYLE = { WebkitAppRegion: 'no-drag' } as CSSProperties

const SHEET_DISMISS_BUTTON_CLASS =
  'flex h-full min-h-10 w-10 min-w-10 shrink-0 items-center justify-center rounded-md text-foreground [-webkit-app-region:no-drag] hover:bg-(--ui-control-hover-background) focus-visible:outline-2 focus-visible:-outline-offset-2 focus-visible:outline-(--ui-accent)'

function SheetDismissButton({ onDismiss, slot }: { onDismiss: () => void; slot: 'bar' | 'tabstrip' }) {
  return (
    <button
      aria-label={translateNow('common.close')}
      className={SHEET_DISMISS_BUTTON_CLASS}
      data-narrow-overlay-close=""
      data-narrow-overlay-close-slot={slot}
      onClick={event => {
        event.preventDefault()
        event.stopPropagation()
        onDismiss()
      }}
      onPointerDown={event => {
        // Claim the press so a tab strip cannot also activate or drag.
        event.stopPropagation()
      }}
      style={NO_DRAG_STYLE}
      type="button"
    >
      <Codicon name="close" size="1rem" />
    </button>
  )
}

/** In-flow header for a lone right-side sheet. Absolute positioning covered the pane's own
 *  PREVIEW / SOURCE row, question cards, and body text — this strip sits above the body. */
function SheetDismissBar({ onDismiss, title }: { onDismiss: () => void; title: string }) {
  return (
    <div
      className="flex h-10 shrink-0 items-center gap-2 border-b border-(--ui-stroke-secondary) ps-3 [-webkit-app-region:no-drag]"
      data-narrow-overlay-close-bar=""
      data-narrow-overlay-close-slot="bar"
      style={NO_DRAG_STYLE}
    >
      <span
        className="min-w-0 flex-1 truncate text-start text-[0.6875rem] font-medium text-foreground"
        data-narrow-overlay-close-title=""
      >
        {title}
      </span>
      <SheetDismissButton onDismiss={onDismiss} slot="bar" />
    </div>
  )
}

/** The width a revealed narrow overlay sizes itself to: the SAME resolution
 *  the pane's zone uses while docked — declared max() refined by the live
 *  widthOverride of the zone's shown panes (fixedTrackSize) — so the overlay
 *  and the docked zone can never disagree. Falls back to the pane's declared
 *  `data.width` (then 18rem) when no zone claims the pane. Pure, so the
 *  regression test asserts the resolution itself (jsdom's CSSOM drops the
 *  `min()` wrapper from style.width, hiding the rendered result). */
export function narrowOverlayWidth(ctx: TrackContext, tree: LayoutNode | null, revealed: Contribution): string {
  if (!tree) {
    return paneChrome(revealed).width ?? '18rem'
  }

  const zone = findGroupOfPane(tree, revealed.id)
  const track = zone ? fixedTrackSize(zone, 'row', ctx) : null

  return track ?? paneChrome(revealed).width ?? '18rem'
}

export interface PreviewSheetSizing {
  fullScreen: boolean
  width: string
}

/** Responsive preview sheet width (C4): full-bleed `100vw` on phones and short
 *  touch landscape; `82vw` (remembered one-tap Full screen `100vw`) on unfolded
 *  touch; capped `82vw`/680px on fine-pointer narrow windows. */
export function previewSheetSizing(input: {
  fullScreen: boolean
  touch: boolean
  viewport: { height: number; width: number }
}): PreviewSheetSizing {
  const { touch, viewport } = input
  const height = viewport.height
  const fullWidth = 'calc(100vw / var(--browser-ui-scale, 1))'
  const compact = viewport.width < 640 || (touch && viewport.width < 1024 && height <= 520)

  if (compact) {
    return { fullScreen: true, width: fullWidth }
  }

  if (viewport.width < 1024) {
    if (input.fullScreen) {
      return { fullScreen: true, width: fullWidth }
    }

    return {
      fullScreen: false,
      width: touch ? 'calc(82vw / var(--browser-ui-scale, 1))' : 'min(calc(82vw / var(--browser-ui-scale, 1)), 680px)'
    }
  }

  return { fullScreen: false, width: fullWidth }
}

interface OverlayStyleInput {
  /** The revealed zone is the chat sidebar's (it holds the core `sessions` pane). */
  chatSidebar: boolean
  /** Revealed pane owns its own narrow preview header (Variant C). */
  ownsPreviewHeader?: boolean
  /** Remembered unfolded full-screen preference (`$unfoldedPreviewFullScreen`). */
  previewFullScreen?: boolean
  previewTouch?: boolean
  previewViewport?: { height: number; width: number }
  overlayWidth: string | null
  portal: boolean
  side: 'left' | 'right'
  titlebarHeight: number
  wcOverlap: { height: number; y: number } | null
}

/** Match the pane's docked width (sessions ~237px, files its rail width) instead of a fat fixed
 *  20rem — capped for tiny screens. The top inset keeps the tab strip below the band on the browser
 *  host and in the redesign, else below the native window controls (macOS traffic lights); the
 *  spacer the overlay draws keeps that band draggable, mirroring TreeGroup's reservation. The
 *  redesign's left overlay is a sheet (portal-shell.css places it past the rail): the chat sidebar
 *  takes the sheet token; any other pane (a plugin's) keeps the width it declared, within the room
 *  a sheet may take. */
export function overlayStyle({
  chatSidebar,
  overlayWidth,
  ownsPreviewHeader = false,
  portal,
  previewFullScreen = false,
  previewTouch = false,
  previewViewport = { height: 0, width: 0 },
  side,
  titlebarHeight,
  wcOverlap
}: OverlayStyleInput): CSSProperties {
  const underBand = portal || hostHas('narrowOverlayChrome')
  const controlsTop = wcOverlap ? wcOverlap.y + wcOverlap.height : undefined

  if (portal && side === 'left') {
    return {
      paddingTop: titlebarHeight,
      width: chatSidebar
        ? 'var(--portal-sheet-panel-width)'
        : `min(${overlayWidth ?? '18rem'}, var(--portal-sheet-panel-max-width))`
    }
  }

  // The redesign's right sheet gets its top padding from CSS: the band inset normally, and the
  // 34px self-drawn window-control bar under [data-window-controls-end] (portal-shell.css). The
  // global/developer rails take space outside this overlay's layout root. Its viewport cap is in
  // screen px, so Webapp zoom > 100% divides it by the UI scale like the left sheet's.
  if (portal) {
    if (ownsPreviewHeader && side === 'right') {
      const sizing = previewSheetSizing({
        fullScreen: previewFullScreen,
        touch: previewTouch,
        viewport: previewViewport
      })

      return sizing.fullScreen
        ? { maxWidth: '100%', width: sizing.width }
        : { maxWidth: 'var(--portal-sheet-end-max-width, 100%)', width: sizing.width }
    }

    return {
      maxWidth: 'var(--portal-sheet-end-max-width, 100%)',
      width: `min(${overlayWidth ?? '18rem'}, calc(85vw / var(--browser-ui-scale, 1)))`
    }
  }

  return { paddingTop: underBand ? titlebarHeight : controlsTop, width: `min(${overlayWidth ?? '18rem'}, 85vw)` }
}

/** A touch screen has no hover to leave the overlay by, so the browser host closes it on a tap
 *  outside; the redesign's sheet does on every host. Native classic lets that click reach the app
 *  and keeps the overlay until Escape, the toggle or hover-out. */
const dismissesOnTapOutside = (portal: boolean) => portal || hostHas('tapOutsideDismiss')

/** A touch screen synthesizes mouse enters on every tap, so in the redesign, where the band's menu
 *  opens the sheet, a tap near the edge would re-open a sheet the user just closed. */
export const revealsOnHover = (portal: boolean, touch: boolean, edgeHoverReveal: boolean) =>
  edgeHoverReveal && !(portal && touch)

/** Hover-intent strips on each edge that has a collapsed pane. */
function EdgeStrips({ onEnter, sides }: { onEnter: (side: string) => void; sides: readonly string[] }) {
  return sides.map(side => (
    <div
      className={cn('absolute inset-y-0 z-30 w-1.5', side === 'left' ? 'left-0' : 'right-0')}
      data-narrow-overlay-edge={side}
      key={side}
      onMouseEnter={() => onEnter(side)}
    />
  ))
}

interface PreviewOverlayFrame {
  fullScreenAttr: '' | undefined
  headerVisible: boolean
  ownsNarrowHeader: boolean
  showDismissBar: boolean
  showTabStrip: boolean
  sheetSizing: PreviewSheetSizing | null
}

function previewOverlayFrame(input: {
  revealed: Contribution | undefined
  touch: boolean
  unfoldedFullScreen: boolean
  viewport: { height: number; width: number }
  zonePaneCount: number
}): PreviewOverlayFrame {
  const { revealed, touch, unfoldedFullScreen, viewport, zonePaneCount } = input
  const ownsNarrowHeader = revealed ? paneChrome(revealed).ownsNarrowHeader === true : false
  const sheetSizing = ownsNarrowHeader ? previewSheetSizing({ fullScreen: unfoldedFullScreen, touch, viewport }) : null
  const showTabsDismiss = !ownsNarrowHeader

  return {
    fullScreenAttr: sheetSizing?.fullScreen ? '' : undefined,
    headerVisible: showTabsDismiss && zonePaneCount > 1,
    ownsNarrowHeader,
    showDismissBar: showTabsDismiss && zonePaneCount === 1,
    showTabStrip: showTabsDismiss && zonePaneCount > 1,
    sheetSizing
  }
}

function usePreviewSheetBridge(input: {
  dismissSheet: () => void
  narrow: boolean
  revealed: Contribution | undefined
  setReveal: (
    next:
      | { id: string; pinned: boolean }
      | null
      | ((current: { id: string; pinned: boolean } | null) => { id: string; pinned: boolean } | null)
  ) => void
  solo: boolean
  zonePanes: readonly Contribution[]
}): void {
  const { dismissSheet, narrow, revealed, setReveal, solo, zonePanes } = input

  useEffect(() => {
    if (!narrow || solo || !revealed || paneChrome(revealed).ownsNarrowHeader !== true) {
      setNarrowPreviewSheetBridge(null)

      return
    }

    const closeable = (pane: Contribution) => {
      const chrome = paneChrome(pane)

      return chrome.uncloseable !== true && chrome.hideOnly !== true
    }

    setNarrowPreviewSheetBridge({
      closeAllTabs: () => {
        for (const pane of zonePanes) {
          // A mixed zone keeps its non-preview tabs: "Close all tabs" here is
          // the preview sheet's own action, never the whole strip's.
          if (pane.id.startsWith('preview-tile:') && closeable(pane)) {
            closeTabPane(pane.id)
          }
        }

        dismissSheet()
      },
      closeTab: paneId => {
        closeTabPane(paneId)

        if (paneId === revealed.id) {
          const next = zonePanes.find(pane => pane.id !== paneId)
          setReveal(next ? current => ({ id: next.id, pinned: current?.pinned ?? false }) : null)
        }
      },
      dismiss: dismissSheet,
      paneId: revealed.id,
      selectTab: paneId => setReveal(current => ({ id: paneId, pinned: current?.pinned ?? false })),
      tabs: zonePanes.map(pane => ({
        active: pane.id === revealed.id,
        closeable: closeable(pane),
        id: pane.id,
        title: sheetTitleText(pane)
      }))
    })

    return () => setNarrowPreviewSheetBridge(null)
  }, [dismissSheet, narrow, revealed, setReveal, solo, zonePanes])
}

function useViewportSize(): { height: number; width: number } {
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

export function NarrowOverlays() {
  const titlebarHeight = useTitlebarHeight()
  // The redesign draws a revealed pane as a sheet on every host (app/shell/shell-sheet.ts): a visible
  // scrim that a tap dismisses, the panel starting under the band, sized by its sheet token.
  const portal = usePortalShell()
  const touchPointer = useStore($touchPointer)
  const edgeHoverReveal = useStore($edgeHoverReveal)
  const narrow = useStore($narrowViewport)
  const solo = useStore($chatOnboardingSolo)
  const tree = useStore($layoutTree)
  const panes = useContributions('panes')
  const paneStates = useStore($paneStates)
  const stableHosts = useStablePaneHosts()
  const hiddenPanes = useStore($hiddenTreePanes)
  const routeCollapsed = useStore($routeCollapsedPanes)
  const unfoldedFullScreen = useStore($unfoldedPreviewFullScreen)
  const viewport = useViewportSize()
  const [reveal, setReveal] = useState<{ id: string; pinned: boolean } | null>(null)
  const leaveTimerRef = useRef<number | undefined>(undefined)

  const cancelHoverLeave = useCallback(() => {
    if (leaveTimerRef.current !== undefined) {
      window.clearTimeout(leaveTimerRef.current)
      leaveTimerRef.current = undefined
    }
  }, [])

  const dismissSheet = useCallback(() => {
    cancelHoverLeave()
    setReveal(null)
  }, [cancelHoverLeave])

  useEffect(() => cancelHoverLeave, [cancelHoverLeave])

  useEffect(() => {
    if (!reveal || reveal.pinned) {
      cancelHoverLeave()
    }
  }, [reveal, cancelHoverLeave])

  // A chat opened from this drawer is an explicit open intent: dismiss the
  // Portal sheet so the transcript it revealed is actually visible. Keyed on the
  // intent revision, NOT on $activeSessionId — choosing a chat that is already
  // on screen (a tile, or main) moves focus without changing the active id,
  // and the sheet has to close in that case too. Listen rather than subscribe
  // so mounting or toggling into Portal after an earlier open never dismisses a
  // revealed drawer, and keep Classic pinned overlays untouched.
  useEffect(() => {
    if (!portal) {
      return
    }

    return $userSessionOpenRevision.listen(revision => {
      if (revision !== LAUNCH_USER_SESSION_OPEN) {
        cancelHoverLeave()
        setReveal(null)
      }
    })
  }, [portal, cancelHoverLeave])

  // The revealed overlay spans the full viewport height (inset-y-0 below), so
  // its tab strip starts at the top edge — under the native window controls
  // (macOS traffic lights) when the sidebar is on the left. Reserve their rect
  // the same way a docked zone does (TreeGroup's wcOverlap -> paddingTop plus
  // an absolute drag-region spacer so the band stays a window-drag target).
  const overlayRef = useRef<HTMLDivElement>(null)
  const outsidePress = useRef<{ id: number; x: number; y: number } | null>(null)
  const wcOverlap = useWindowControlsOverlap(overlayRef, reveal !== null)
  const wcDragOverlap = windowControlsDragOverlap(wcOverlap)

  const onMouseLeave = useCallback<MouseEventHandler<HTMLDivElement>>(
    event => {
      // The overlay's chrome and its stable guest are DOM siblings, but one
      // hover boundary. Crossing between them must not dismiss an unpinned pane.
      const next = event.relatedTarget

      if (next instanceof Element && next.closest('[data-narrow-overlay], [data-pane-overlay]')) {
        cancelHoverLeave()

        return
      }

      cancelHoverLeave()
      leaveTimerRef.current = window.setTimeout(() => {
        leaveTimerRef.current = undefined
        setReveal(current => (current?.pinned ? current : null))
      }, HOVER_LEAVE_CLOSE_MS)
    },
    [cancelHoverLeave]
  )

  // Own an Escape layer only while something is revealed, so Escape closes the
  // overlay only when it's the top layer (never under a dialog / edit mode).
  const revealActive = reveal !== null
  useEffect(() => (revealActive ? pushEscapeLayer(ESCAPE_PRIORITY.narrowOverlay) : undefined), [revealActive])

  const inTree = useMemo(() => new Set(tree ? allPaneIds(tree) : []), [tree])

  const collapsibles = useMemo(
    // Solo adopts sidebar panes without their surrounding sidebar chrome.
    // Suppress every reveal path while those panes are intentionally hidden.
    () =>
      solo
        ? []
        : panes.filter(
            p =>
              paneChrome(p).collapsible &&
              !routeCollapsed.has(p.id) &&
              ((inTree.has(p.id) && !hiddenPanes.has(p.id)) ||
                (reveal?.pinned && reveal.id === p.id && paneChrome(p).narrowRevealWhenHidden))
          ),
    [solo, panes, inTree, hiddenPanes, routeCollapsed, reveal]
  )

  const panesRef = useRef(panes)
  panesRef.current = panes

  useEffect(() => {
    const active = narrow && !solo && reveal ? collapsibles.find(p => p.id === reveal.id) : undefined
    const zone = active && tree ? findGroupOfPane(tree, active.id) : null
    const visible = active ? collapsibles.filter(p => (zone ? zone.panes.includes(p.id) : p.id === active.id)) : []
    // The REVEALED pane's ids lead, its zone mates and aliases behind (the set's readers name the
    // sheet on screen from its first entry: closeOpenSheet, the band's side buttons). Only the
    // revealed pane's own id closes the overlay on a native window, so the order is load-bearing.
    const ordered = active ? [active, ...visible.filter(p => p.id !== active.id)] : []
    $narrowOverlayPaneIds.set(new Set(ordered.flatMap(p => [p.id, ...(paneChrome(p).revealAliases ?? [])])))

    return () => $narrowOverlayPaneIds.set(new Set())
  }, [narrow, solo, reveal, collapsibles, tree])

  // ⌘B / ⌘G's narrow branch dispatches the app's toggle-reveal event with the
  // REAL pane id — accept those via each contribution's revealAliases.
  useEffect(() => {
    if (!narrow || solo) {
      cancelHoverLeave()
      setReveal(null)

      return
    }

    const onToggle = (event: Event) => {
      const detail = (event as CustomEvent<{ id?: string; mode?: 'close' | 'open' | 'toggle' }>).detail
      const id = detail?.id

      if (!id) {
        return
      }

      // Open actions can unhide a pane and dispatch before React paints that change.
      const currentTree = $layoutTree.get()

      const match = panesRef.current.find(
        p =>
          paneChrome(p).collapsible &&
          !$routeCollapsedPanes.get().has(p.id) &&
          ((!$hiddenTreePanes.get().has(p.id) && currentTree && findGroupOfPane(currentTree, p.id)) ||
            paneChrome(p).narrowRevealWhenHidden) &&
          (p.id === id || paneChrome(p).revealAliases?.includes(id))
      )

      if (!match) {
        return
      }

      // `open`/`close` are explicit intents (programmatic reveal, titlebar show);
      // `toggle` (default) is the ⌘B/⌘G flip.
      const mode = detail?.mode ?? 'toggle'

      if (mode !== 'close') {
        cancelHoverLeave()
      }

      setReveal(current => {
        if (mode === 'open') {
          return { id: match.id, pinned: true }
        }

        if (mode === 'close') {
          // The browser host's titlebar Hide names the zone (its alias) while a
          // zone mate may be showing; native close names one pane, as on main.
          const currentTree = $layoutTree.get()

          const targetZone =
            currentTree && hostHas('narrowOverlayChrome') ? findGroupOfPane(currentTree, match.id) : null

          return current && (current.id === match.id || targetZone?.panes.includes(current.id)) ? null : current
        }

        return current?.id === match.id && current.pinned ? null : { id: match.id, pinned: true }
      })
    }

    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key !== 'Escape' || event.defaultPrevented || !isTopEscapeLayer(ESCAPE_PRIORITY.narrowOverlay)) {
        return
      }

      event.preventDefault()
      cancelHoverLeave()
      setReveal(null)
    }

    window.addEventListener(PANE_TOGGLE_REVEAL_EVENT, onToggle)
    window.addEventListener('keydown', onKeyDown)

    return () => {
      window.removeEventListener(PANE_TOGGLE_REVEAL_EVENT, onToggle)
      window.removeEventListener('keydown', onKeyDown)
    }
  }, [narrow, solo, cancelHoverLeave])

  const sideOf = (c: Contribution) => (paneChrome(c).placement === 'left' ? 'left' : 'right')
  const revealed = reveal ? collapsibles.find(p => p.id === reveal.id) : undefined
  const sides = [...new Set(collapsibles.map(sideOf))]

  // Size the overlay the way the pane's zone is sized while docked: declared
  // width refined by the user's drag override (fixedTrackSize), so a pane the
  // user narrowed stays narrowed here too — reading only data.width would
  // reset the overlay to the declared size on every reveal.
  const overlayWidth = revealed
    ? narrowOverlayWidth(
        { paneFor: id => contributionById(panes, id), paneGone: () => false, overrides: paneStates },
        tree,
        revealed
      )
    : null

  // The revealed pane's ZONE-mates that also left the grid (the sessions zone
  // stacks SESSIONS | BOTS): the overlay mirrors the zone's tab strip so a
  // pane docked into a collapsed zone stays reachable on narrow viewports —
  // without this, only the zone's first pane ever surfaces again.
  const revealedZone = revealed && tree ? findGroupOfPane(tree, revealed.id) : null
  const zonePanes = (() => {
    if (!revealed) {
      return []
    }

    if (!revealedZone) {
      return [revealed]
    }

    const shown = revealedZone.panes
      .map(id => collapsibles.find(pane => pane.id === id))
      .filter((pane): pane is Contribution => Boolean(pane))

    return shown.length > 0 ? shown : [revealed]
  })()
  const showSheetDismiss =
    revealed != null &&
    showsNarrowSheetDismiss(revealedZone, { id: revealed.id, placement: paneChrome(revealed).placement })

  const previewOverlay = previewOverlayFrame({
    revealed,
    touch: touchPointer,
    unfoldedFullScreen,
    viewport,
    zonePaneCount: zonePanes.length
  })

  usePreviewSheetBridge({ dismissSheet, narrow, revealed, setReveal, solo, zonePanes })

  const tabKeyboardProps = usePaneTabKeyboard(
    zonePanes.map(pane => pane.id),
    revealed?.id ?? '',
    overlayRef
  )

  if (!narrow || solo || collapsibles.length === 0) {
    return null
  }

  return (
    <>
      {revealed && dismissesOnTapOutside(portal) && (
        <div
          aria-hidden="true"
          className="absolute inset-0 z-30"
          data-narrow-overlay-backdrop=""
          onPointerCancel={() => {
            outsidePress.current = null
          }}
          onPointerDown={event => {
            if (event.button === 0 && isTopEscapeLayer(ESCAPE_PRIORITY.narrowOverlay)) {
              // Dismissal must not focus the transcript or input underneath.
              event.preventDefault()
              outsidePress.current = { id: event.pointerId, x: event.clientX, y: event.clientY }
            }
          }}
          onPointerLeave={() => {
            outsidePress.current = null
          }}
          onPointerMove={event => {
            const press = outsidePress.current

            if (press && Math.hypot(event.clientX - press.x, event.clientY - press.y) > 8) {
              outsidePress.current = null
            }
          }}
          onPointerUp={event => {
            const press = outsidePress.current
            outsidePress.current = null

            if (press?.id === event.pointerId && isTopEscapeLayer(ESCAPE_PRIORITY.narrowOverlay)) {
              event.preventDefault()
              cancelHoverLeave()
              setReveal(null)
            }
          }}
        />
      )}
      {revealsOnHover(portal, touchPointer, edgeHoverReveal) && (
        <EdgeStrips
          onEnter={side => {
            cancelHoverLeave()
            const first = collapsibles.find(p => sideOf(p) === side)

            if (first) {
              setReveal(current => (current?.pinned ? current : { id: first.id, pinned: false }))
            }
          }}
          sides={sides}
        />
      )}

      {revealed && (
        <div
          className={cn(
            'absolute inset-y-0 z-40 flex flex-col overflow-hidden bg-(--ui-sidebar-surface-background) shadow-2xl',
            sideOf(revealed) === 'left'
              ? 'left-0 border-r border-(--ui-stroke-secondary)'
              : 'right-0 border-l border-(--ui-stroke-secondary)'
          )}
          // Floats OVER the layout, so under glass its surface must mask the
          // panes beneath it — a see-through overlay reads as text bleeding
          // through text. Contract: `[data-glass-opaque]` in styles.css.
          data-glass-opaque=""
          data-narrow-overlay={revealed.id}
          data-narrow-overlay-fullscreen={previewOverlay.fullScreenAttr}
          data-narrow-overlay-side={sideOf(revealed)}
          onMouseEnter={cancelHoverLeave}
          onMouseLeave={onMouseLeave}
          ref={overlayRef}
          style={overlayStyle({
            chatSidebar: zonePanes.some(pane => pane.id === 'sessions'),
            overlayWidth,
            ownsPreviewHeader: previewOverlay.ownsNarrowHeader,
            portal,
            previewFullScreen: unfoldedFullScreen,
            previewTouch: touchPointer,
            previewViewport: viewport,
            side: sideOf(revealed),
            titlebarHeight,
            wcOverlap
          })}
        >
          {wcDragOverlap && (
            <div
              aria-hidden="true"
              className="pointer-events-none absolute z-10 [-webkit-app-region:drag]"
              data-window-controls-drag=""
              style={{
                height: wcDragOverlap.height,
                left: wcDragOverlap.x,
                top: wcDragOverlap.y,
                width: wcDragOverlap.width
              }}
            />
          )}
          {/* Zone-mates share the overlay through the zone's own tab strip
              (SESSIONS | BOTS) — a lone pane keeps the stripless form. A right-side
              multi-tab sheet pins its dismiss control at the trailing end of that
              strip; the Chats drawer keeps the strip untouched. */}
          {previewOverlay.showTabStrip && (
            <PaneTabStrip
              className={showSheetDismiss ? 'h-10' : undefined}
              style={showSheetDismiss ? { height: '2.5rem' } : undefined}
              trailing={showSheetDismiss ? <SheetDismissButton onDismiss={dismissSheet} slot="tabstrip" /> : undefined}
            >
              {zonePanes.map(pane => (
                <PaneTab
                  {...tabKeyboardProps(pane.id)}
                  active={pane.id === revealed.id}
                  aria-selected={pane.id === revealed.id}
                  data-narrow-overlay-tab={pane.id}
                  key={pane.id}
                  onActivate={() => setReveal(current => ({ id: pane.id, pinned: current?.pinned ?? false }))}
                  onPointerDown={event => {
                    if (event.button === 0) {
                      event.preventDefault()
                      setReveal(current => ({ id: pane.id, pinned: current?.pinned ?? false }))
                    }
                  }}
                  role="tab"
                >
                  {paneChrome(pane).tabLead?.()}
                  <PaneTabLabel>{paneChrome(pane).tabTitle?.() ?? pane.title ?? pane.id}</PaneTabLabel>
                </PaneTab>
              ))}
            </PaneTabStrip>
          )}
          {previewOverlay.showDismissBar && showSheetDismiss && revealed && (
            <SheetDismissBar onDismiss={dismissSheet} title={sheetTitleText(revealed)} />
          )}
          {stableHosts && paneChrome(revealed).lifecycleKeepAlive ? (
            <div className="relative min-h-0 min-w-0 flex-1">
              <KeepAlivePaneSlot
                groupId={(tree && findGroupOfPane(tree, revealed.id)?.id) || NO_PANE_GROUP}
                headerVisible={previewOverlay.headerVisible}
                onMouseEnter={cancelHoverLeave}
                onMouseLeave={onMouseLeave}
                overlay
                paneId={revealed.id}
                visible
              />
            </div>
          ) : (
            <div className="flex min-h-0 min-w-0 flex-1 flex-col">
              <ContribBoundary id={revealed.id}>
                {revealed.render && <ContribRender render={revealed.render} />}
              </ContribBoundary>
            </div>
          )}
        </div>
      )}
    </>
  )
}
