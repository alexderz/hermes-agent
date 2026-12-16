import { useStore } from '@nanostores/react'
import { useCallback } from 'react'
import { useLocation, useNavigate } from 'react-router'

import { ChatIdentityMedallion, useChatVisualIdentity } from '@/app/chat/chat-visual-identity'
import { useTitlebarToolContributions } from '@/app/contrib/panes'
import { hudTargetSessionId } from '@/app/hud/handoff'
import { toggleTerminalPane } from '@/app/right-sidebar/terminal/reveal-focus'
import { $workspaceIsPage, appViewForPath, isOverlayView, routeSessionId, SETTINGS_ROUTE } from '@/app/routes'
import { $openSheet, toggleShellSheet } from '@/app/shell/shell-sheet'
import { type TitlebarTool, TitlebarToolButton, useSidebarEdges, withCountBadge } from '@/app/shell/titlebar-controls'
import { TitlebarIcon } from '@/app/shell/titlebar-icon'
import { toggleLayoutEditMode } from '@/components/pane-shell/edit-mode'
import { $narrowOverlayPaneIds } from '@/components/pane-shell/narrow-overlay-state'
import { tabStripVisibleForZone } from '@/components/pane-shell/tree/renderer/strip-visibility'
import { paneChrome } from '@/components/pane-shell/tree/renderer/track-model'
import type { ZoneHeaderHook } from '@/components/pane-shell/tree/renderer/zone-header-provider'
import {
  $layoutTree,
  $narrowViewport,
  $paneVisible,
  activateTreePane,
  closeTabPane
} from '@/components/pane-shell/tree/store'
import { Button } from '@/components/ui/button'
import { Codicon } from '@/components/ui/codicon'
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuLabel,
  DropdownMenuSeparator,
  DropdownMenuTrigger
} from '@/components/ui/dropdown-menu'
import { Tip } from '@/components/ui/tooltip'
import { useI18n } from '@/i18n'
import {
  publishSimpleChatChipHost,
  SIMPLE_CHAT_CHIP_HOST_SLOT,
  simpleChatChipHostId
} from '@/lib/simple-chat-chip-host'
import { cn } from '@/lib/utils'
import { recordAction } from '@/store/desktop-metrics'
import { canUseHud, toggleHud } from '@/store/hud'
import { $interfaceMode, $showsAdvancedChrome, shownInMode } from '@/store/interface-mode'
import { $sidebarOpen, CHAT_SIDEBAR_PANE_ID, toggleSidebarOpen } from '@/store/layout'
import { OVERVIEW_PANE_ID } from '@/store/overview-pane'
import { $activeSessionId, $selectedStoredSessionId } from '@/store/session'
import { usePortalShell } from '@/store/shell-variant'
import { $tabStripDefault } from '@/store/tabstrip-prefs'

import { $widthClass } from './breakpoints'
import { $pageHasNavToggle } from './page-header'
import {
  type OverflowTabEntry,
  PortalPanelAddToolMenu,
  PortalPanelMoreMenu,
  PortalPanelNewTabButton,
  PortalTabOverflowChip
} from './portal-tab-overflow'
import { usePortalTouchDrawer } from './portal-touch-drawer'
import { classifyPortalZone, isConversationPane, isPageTabPane } from './portal-zone-stripless'

export function usePortalConversation(paneId: string) {
  const portal = usePortalShell()
  const page = useStore($workspaceIsPage)

  return portal && isConversationPane(paneId) && (paneId !== 'workspace' || !page)
}

function shouldShowCompactWorkspacePageNav(opts: {
  active: string
  compact: boolean
  minimized?: boolean
  page: boolean
  pageHasNavToggle: boolean
  pathname: string
  portal: boolean
}): boolean {
  return (
    opts.portal &&
    opts.compact &&
    !opts.minimized &&
    opts.active === 'workspace' &&
    opts.page &&
    !isOverlayView(appViewForPath(opts.pathname)) &&
    !opts.pageHasNavToggle
  )
}

/** Zone header resolver for Portal (Figma 00 · Global / J / M):
 *  - Simple (Default) mode chat column: NO top chat bar — only the floating 32px right-sidebar toggle;
 *    a stacked column keeps its tab strip so every chat is reachable.
 *  - Simple (Default) mode side panel: NO tab row when Overview is alone; tab row appears once a second tab opens.
 *  - Engineer (Advanced) mode chat column: 48px chat bar with tabs, a `+` that opens another chat tab,
 *    +N overflow, side-panel toggle, and View menu.
 *  - Engineer (Advanced) mode side panel: tab row with pinned Overview leftmost + `+` ("Open in this panel"). */
export const usePortalZoneHeader: ZoneHeaderHook = (node, options) => {
  const portal = usePortalShell()
  const advanced = useStore($showsAdvancedChrome)
  const touchDrawer = usePortalTouchDrawer()
  const { pathname } = useLocation()
  const page = useStore($workspaceIsPage)
  const pageHasNavToggle = useStore($pageHasNavToggle)
  useStore($tabStripDefault)
  const strip = tabStripVisibleForZone({ ...options, mode: node.tabStrip })
  const tree = $layoutTree.get()
  const zoneKind = portal
    ? classifyPortalZone(node, {
        active: options.active,
        headerVeto: paneChrome(options.paneFor(options.active)).headerVeto,
        tree,
        workspaceIsPage: page
      })
    : 'standard'

  const toOverflowEntries = (): OverflowTabEntry[] =>
    options.shown.map(id => {
      const pane = options.paneFor(id)
      const chrome = paneChrome(pane)
      const label = chrome.tabTitleText?.() ?? pane?.title ?? id
      const closeable = id !== OVERVIEW_PANE_ID && !chrome.uncloseable

      return {
        active: id === options.active,
        closeable,
        icon: chrome.tabLead?.(),
        id,
        label,
        onClose: closeable ? () => closeTabPane(id) : undefined,
        onSelect: () => activateTreePane(node.id, id)
      }
    })

  if (zoneKind === 'sessions') {
    return {
      conversationBar: false,
      conversationHeader: null,
      hideNewTab: true,
      stripless: true,
      stripVisible: false
    }
  }

  if (zoneKind === 'side-panel') {
    const onlyOverview = options.shown.length <= 1 && options.shown[0] === OVERVIEW_PANE_ID
    const overflowCount = Math.max(0, options.shown.length - 3)
    const stripVisible = advanced || !onlyOverview

    return {
      conversationBar: false,
      // Simple hides the strip while Overview is alone, and the strip carries
      // the "+": float it over the pane instead, or the first page is unreachable.
      conversationHeader: stripVisible ? null : (
        <div className="portal-panel-floating-tools" data-slot="portal-panel-floating-tools">
          <PortalPanelNewTabButton floating />
        </div>
      ),
      hideNewTab: true,
      pinFirstPaneId: OVERVIEW_PANE_ID,
      stripless: true,
      stripTrailing: (
        <>
          {overflowCount > 0 && <PortalTabOverflowChip hiddenCount={overflowCount} tabs={toOverflowEntries()} />}
          {advanced ? (
            <>
              <PortalPanelAddToolMenu groupId={node.id} shownPanes={options.shown} />
              <PortalPanelMoreMenu shownPanes={options.shown} />
            </>
          ) : (
            <PortalPanelNewTabButton />
          )}
        </>
      ),
      stripVisible
    }
  }

  if (zoneKind === 'conversation') {
    if (!advanced) {
      // One chat keeps the lone floating toggle: no top bar, no tabs. Stacked chats (session tabs
      // and Group Chat tabs share this column) use one unified 48px bar with the tab strip and
      // Simple's two toggles (no double-stacked headers, no Engineer View menu).
      const stacked = options.shown.length > 1

      if (stacked) {
        return {
          conversationBar: true,
          conversationHeader: <PortalSimpleStackedTools paneId={options.active} />,
          headerLeading: <PortalConversationLeading paneId={options.active} touchDrawer={touchDrawer} />,
          hideNewTab: true,
          stripless: true,
          stripVisible: true
        }
      }

      return {
        conversationBar: false,
        conversationHeader: <PortalSimpleFloatingToggle groupId={node.id} paneId={options.active} />,
        hideNewTab: true,
        stripless: true,
        stripVisible: false
      }
    }

    const overflowCount = Math.max(0, options.shown.length - 5)
    const closeAllExtra = () => {
      for (const id of options.shown) {
        if (id !== 'workspace') {
          closeTabPane(id)
        }
      }
    }

    return {
      conversationBar: true,
      conversationHeader: <PortalConversationHeader paneId={options.active} />,
      headerLeading: <PortalConversationLeading paneId={options.active} touchDrawer={touchDrawer} />,
      stripless: true,
      stripTrailing:
        overflowCount > 0 ? (
          <PortalTabOverflowChip
            hiddenCount={overflowCount}
            onCloseAll={closeAllExtra}
            searchable
            tabs={toOverflowEntries()}
          />
        ) : null,
      stripVisible: true
    }
  }

  if (zoneKind === 'page') {
    if (
      shouldShowCompactWorkspacePageNav({
        active: options.active,
        compact: touchDrawer,
        minimized: node.minimized,
        page,
        pageHasNavToggle,
        pathname,
        portal
      })
    ) {
      return {
        conversationBar: false,
        conversationHeader: null,
        headerLeading: <PortalCompactPageNavToggle />,
        stripless: true,
        stripVisible: strip
      }
    }

    return {
      conversationBar: false,
      conversationHeader: null,
      stripless: true,
      stripVisible: strip
    }
  }

  const pageTab = simplePageTabChrome({ active: options.active, advanced, minimized: node.minimized, portal, strip })

  if (pageTab) {
    return pageTab
  }

  return {
    conversationBar: false,
    conversationHeader: null,
    stripVisible: strip
  }
}

/** Visible right-side plugin titlebar tools (e.g. session questions badge/toggle) surfaced in
 *  Portal's chat header, since Portal parks the classic window titlebar clusters. */
function useVisiblePortalRightTools(): TitlebarTool[] {
  const rightTools = useTitlebarToolContributions('right')
  const interfaceMode = useStore($interfaceMode)
  const shown = shownInMode(interfaceMode)

  return rightTools.filter(tool => !tool.hidden && shown(tool))
}

function PortalRightTitlebarTools() {
  const navigate = useNavigate()
  const rightTools = useVisiblePortalRightTools()

  if (rightTools.length === 0) {
    return null
  }

  return (
    <>
      {rightTools.map(tool => (
        <TitlebarToolButton
          key={tool.id}
          navigate={navigate}
          portal
          tool={{ ...tool, className: cn('[-webkit-app-region:no-drag]', tool.className) }}
        />
      ))}
    </>
  )
}

/** Simple mode's one on-screen door to the right sidebar is the chat column's toggle; a page or a
 *  plugin workspace standing in a chat's place (its own zone, or a tab in the chat's) carries it
 *  too, at the end of its strip or, stripless, on the same floating band. */
function simplePageTabChrome(zone: {
  active: string
  advanced: boolean
  minimized?: boolean
  portal: boolean
  strip: boolean
}): ReturnType<ZoneHeaderHook> | null {
  if (!zone.portal || zone.advanced || zone.minimized || !isPageTabPane(zone.active)) {
    return null
  }

  // The chat bar's slot, not the strip's trailing end: a narrow touch window swaps the strip for
  // the compact tab picker, which draws no trailing chrome.
  return zone.strip
    ? {
        conversationBar: true,
        conversationHeader: (
          <div className="portal-chat-bar-tools" data-slot="portal-chat-bar-tools">
            <PortalSidePanelToggle />
          </div>
        ),
        stripVisible: true
      }
    : {
        conversationBar: false,
        conversationHeader: (
          <div className="portal-simple-panel-toggle-wrap" data-slot="portal-simple-panel-toggle" data-window-drag="">
            <PortalSimplePanelToggle />
          </div>
        ),
        stripVisible: false
      }
}

/** Simple mode's floating header strip: the chat list's own show/hide control (always present, so
 *  the list can be folded and restored without the rail), contributed right tools (Questions), the
 *  agent chip host, and the 32px right-sidebar toggle (Figma M0/J1/N1, HADESK-318, HADESK-602). */
function PortalSimpleFloatingToggle({ groupId, paneId }: { groupId: string; paneId: string }) {
  const { pathname } = useLocation()
  const navigate = useNavigate()
  const rightTools = useVisiblePortalRightTools()
  const page = useStore($workspaceIsPage)
  const hostId = simpleChatChipHostId(groupId)
  // Stable, so React attaches it once per mount: the chip docks here for as long as the band is up.
  const publishHost = useCallback(
    (host: HTMLDivElement | null) => (host ? publishSimpleChatChipHost(hostId, host) : undefined),
    [hostId]
  )

  if (isOverlayView(appViewForPath(pathname)) || (paneId === 'workspace' && page)) {
    return null
  }

  return (
    <div className="portal-simple-panel-toggle-wrap" data-slot="portal-simple-panel-toggle" data-window-drag="">
      <div
        className="portal-simple-chip-host [-webkit-app-region:no-drag]"
        data-slot={SIMPLE_CHAT_CHIP_HOST_SLOT}
        id={hostId}
        ref={publishHost}
      />
      <PortalChatsToggle variant="simple" />
      <PortalChatIdentityMedallion paneId={paneId} />
      <div className="ml-auto flex items-center gap-(--portal-space-tight)">
        {rightTools.map(tool => (
          <Tip key={tool.id} label={tool.title ?? tool.label} placement="toolbar">
            <button
              aria-expanded={tool.expanded}
              aria-label={tool.label}
              aria-pressed={tool.active ?? undefined}
              className={cn('portal-simple-panel-toggle ms-0! [-webkit-app-region:no-drag]', tool.className)}
              data-active={tool.active || undefined}
              data-portal-right-tool={tool.id}
              data-tour={tool.tour}
              disabled={tool.disabled}
              onClick={event => {
                if (tool.actionId) {
                  recordAction(tool.actionId, 'click')
                }

                if (tool.to) {
                  void navigate(tool.to)
                }

                tool.onSelect?.(event)
              }}
              onPointerDown={event => event.stopPropagation()}
              type="button"
            >
              {withCountBadge(tool.icon, tool.badge)}
            </button>
          </Tip>
        ))}
        <PortalSimplePanelToggle className="ms-0!" />
      </div>
    </div>
  )
}

/** Simple mode's 32px right-sidebar toggle, at the trailing edge of its floating band. */
function PortalSimplePanelToggle({ className }: { className?: string } = {}) {
  const { t } = useI18n()
  const { right } = useSidebarEdges()
  const label = right.open ? t.titlebar.hideRightSidebar : t.titlebar.showRightSidebar

  return (
    <Tip label={label} placement="toolbar">
      <button
        aria-expanded={right.expanded}
        aria-label={label}
        aria-pressed={right.open}
        className={cn('portal-simple-panel-toggle [-webkit-app-region:no-drag]', className)}
        data-active={right.open || undefined}
        onClick={() => right.toggle()}
        onPointerDown={event => event.stopPropagation()}
        type="button"
      >
        <TitlebarIcon name="layout-sidebar-right" />
      </button>
    </Tip>
  )
}

/** Trailing controls for stacked Simple chat tabs inside the single 48px header bar: chats toggle,
 *  contributed right tools (Questions), and right side-panel toggle (no Engineer View menu). */
function PortalSimpleStackedTools({ paneId }: { paneId: string }) {
  const { pathname } = useLocation()
  const page = useStore($workspaceIsPage)

  if (isOverlayView(appViewForPath(pathname)) || (paneId === 'workspace' && page)) {
    return null
  }

  return (
    <div className="portal-chat-bar-tools" data-slot="portal-simple-stacked-tools">
      <PortalChatsToggle />
      <PortalRightTitlebarTools />
      <PortalSidePanelToggle />
    </div>
  )
}

/** Chrome stays outside the chat host, so mode/theme changes cannot discard its draft.
 *  Engineer mode 48px chat bar trailing controls (Figma J1–J3 / M3): the chats toggle (always, open
 *  or folded), right side-panel toggle, and compact ⌄ View menu (bottom status bar stays intact). */
export function PortalConversationHeader({ paneId }: { paneId: string }) {
  const { pathname } = useLocation()
  const page = useStore($workspaceIsPage)

  if (isOverlayView(appViewForPath(pathname)) || (paneId === 'workspace' && page)) {
    return null
  }

  return (
    <div className="portal-chat-bar-tools" data-slot="portal-chat-bar-tools">
      <PortalChatsToggle />
      <PortalRightTitlebarTools />
      <PortalSidePanelToggle />
      <PortalViewMenu />
    </div>
  )
}

const SESSION_TILE_PREFIX = 'session-tile:'

/** Resolve the active session id owned by a conversation pane (`workspace` or `session-tile:<id>`). */
function usePaneChatSessionId(paneId: string): null | string {
  const { pathname } = useLocation()
  const selectedStoredSessionId = useStore($selectedStoredSessionId)
  const activeSessionId = useStore($activeSessionId)

  if (paneId.startsWith(SESSION_TILE_PREFIX)) {
    return paneId.slice(SESSION_TILE_PREFIX.length) || null
  }

  if (paneId === 'workspace') {
    return selectedStoredSessionId || routeSessionId(pathname) || activeSessionId || null
  }

  return null
}

function PortalChatIdentityMedallion({ paneId }: { paneId: string }) {
  const sessionId = usePaneChatSessionId(paneId)
  const identity = useChatVisualIdentity(sessionId)

  return identity ? <ChatIdentityMedallion identity={identity} /> : null
}

function PortalCompactNavToggleButton() {
  const { t } = useI18n()
  const { left } = useSidebarEdges()
  const label = left.open ? t.simplifiedAgents.hideChats : t.simplifiedAgents.showChats

  return (
    <Tip label={label} placement="toolbar">
      <Button
        aria-expanded={Boolean(left.open)}
        aria-label={label}
        className="portal-chrome-button"
        data-slot="portal-compact-nav-toggle"
        onClick={() => left.toggle()}
        onPointerDown={event => event.stopPropagation()}
        size="icon-titlebar"
        type="button"
        variant="ghost"
      >
        <TitlebarIcon name="menu" />
      </Button>
    </Tip>
  )
}

/** Leading cluster for Engineer mode's chat bar: compact nav trigger on touch drawers plus the
 *  active chat's visual identity medallion beside the chat title/tabs. */
function PortalConversationLeading({ paneId, touchDrawer }: { paneId: string; touchDrawer: boolean }) {
  const { pathname } = useLocation()
  const page = useStore($workspaceIsPage)
  const sessionId = usePaneChatSessionId(paneId)
  const identity = useChatVisualIdentity(sessionId)

  if (isOverlayView(appViewForPath(pathname)) || (paneId === 'workspace' && page)) {
    return null
  }

  if (!touchDrawer && !identity) {
    return null
  }

  return (
    <div className="portal-chat-bar-leading" data-slot="portal-chat-bar-leading">
      {touchDrawer && <PortalCompactNavToggleButton />}
      {identity && <ChatIdentityMedallion identity={identity} />}
    </div>
  )
}

/** Leading left menu trigger for compact (<640px) full workspace pages without PageStickyBar
 *  (e.g. /kanban, GH #163341), opening the global navigation sheet so phone users are never stranded. */
function PortalCompactPageNavToggle() {
  const { t } = useI18n()
  const navOpen = useStore($openSheet) === 'nav'
  const label = navOpen ? t.titlebar.hideSidebar : t.titlebar.showSidebar

  return (
    <div className="portal-chat-bar-leading" data-slot="portal-chat-bar-leading">
      <Tip label={label} placement="toolbar">
        <Button
          aria-expanded={navOpen}
          aria-label={label}
          className="portal-chrome-button"
          data-slot="portal-workspace-page-nav-toggle"
          onClick={() => toggleShellSheet('nav')}
          onPointerDown={event => event.stopPropagation()}
          size="icon-titlebar"
          type="button"
          variant="ghost"
        >
          <TitlebarIcon name="menu" />
        </Button>
      </Tip>
    </div>
  )
}

/** The conversation header's own chats control (HADESK-602): Hide chats while the list is on
 *  screen, Show chats while it is folded. Wide windows dock the list; below wide it is the layout's
 *  sessions sheet. Compact and the unfolded touch drawer already have a leading menu, so the chrome
 *  variant stays hidden there instead of painting a second control. */
export function PortalChatsToggle({ variant = 'chrome' }: { variant?: 'chrome' | 'simple' }) {
  const { t } = useI18n()
  const sidebarOpen = useStore($sidebarOpen)
  const narrow = useStore($narrowViewport)
  const overlayPanes = useStore($narrowOverlayPaneIds)
  const compact = useStore($widthClass) === 'compact'
  const touchDrawer = usePortalTouchDrawer()
  const { left } = useSidebarEdges()
  const open = narrow ? overlayPanes.has(CHAT_SIDEBAR_PANE_ID) : sidebarOpen
  const label = open ? t.simplifiedAgents.hideChats : t.simplifiedAgents.showChats

  if (variant === 'chrome' && (compact || touchDrawer)) {
    return null
  }

  const toggle = () => {
    if (narrow) {
      left.toggle()
    } else {
      toggleSidebarOpen()
    }
  }

  const icon = (
    <TitlebarIcon name={compact || touchDrawer ? 'menu' : open ? 'layout-sidebar-left' : 'layout-sidebar-left-off'} />
  )

  if (variant === 'simple') {
    return (
      <Tip label={label} placement="toolbar">
        <button
          aria-expanded={open}
          aria-label={label}
          className="portal-simple-panel-toggle portal-simple-panel-toggle-left [-webkit-app-region:no-drag]"
          data-active={open || undefined}
          data-slot="portal-simple-chats-toggle"
          onClick={toggle}
          onPointerDown={event => event.stopPropagation()}
          type="button"
        >
          {icon}
        </button>
      </Tip>
    )
  }

  return (
    <Tip label={label} placement="toolbar">
      <Button
        aria-expanded={open}
        aria-label={label}
        className="portal-chrome-button"
        data-slot="portal-chats-toggle"
        onClick={toggle}
        onPointerDown={event => event.stopPropagation()}
        size="icon-titlebar"
        type="button"
        variant="ghost"
      >
        {icon}
      </Button>
    </Tip>
  )
}

/** The chat bar's side-panel toggle: the developer tool panel where it has a column, the pane
 *  sheets below wide (the same right edge the band's button drove). */
export function PortalSidePanelToggle() {
  const { t } = useI18n()
  const { right } = useSidebarEdges()
  const label = right.open ? t.titlebar.hideRightSidebar : t.titlebar.showRightSidebar

  return (
    <Tip label={label} placement="toolbar">
      <Button
        aria-expanded={right.expanded}
        aria-label={label}
        aria-pressed={right.open}
        className="portal-chrome-button"
        data-slot="portal-side-panel-toggle"
        onClick={() => right.toggle()}
        onPointerDown={event => event.stopPropagation()}
        size="icon-titlebar"
        type="button"
        variant="ghost"
      >
        <TitlebarIcon name="layout-sidebar-right" />
      </Button>
    </Tip>
  )
}

/** Engineer mode compact ⌄ "View" menu next to the side-panel toggle (Figma J3). It carries the
 *  Terminal toggle the classic bottom bar had: the redesign's status bar leaves the terminal to the
 *  side panel's `+` menu, and a phone gets neither the bar nor that menu (HADESK-665). */
function PortalViewMenu() {
  const { t } = useI18n()
  const navigate = useNavigate()
  const { right } = useSidebarEdges()
  const touchDrawer = usePortalTouchDrawer()
  const terminalOpen = useStore($paneVisible('terminal'))
  const hud = canUseHud()

  return (
    <DropdownMenu>
      <Tip label={t.keybinds.categories.view} placement="toolbar">
        <DropdownMenuTrigger asChild>
          <Button
            aria-label={t.keybinds.categories.view}
            className="portal-chat-view portal-chrome-button [-webkit-app-region:no-drag]"
            size="icon-titlebar"
            type="button"
            variant="ghost"
          >
            <TitlebarIcon name="chevron-down" />
          </Button>
        </DropdownMenuTrigger>
      </Tip>
      <DropdownMenuContent align="end" className="portal-chat-view-menu" sideOffset={8}>
        <DropdownMenuLabel className="normal-case tracking-normal">{t.keybinds.categories.view}</DropdownMenuLabel>
        <DropdownMenuItem onSelect={() => right.toggle()}>
          <Codicon name="layout-sidebar-right" />
          <span className="flex-1">{t.titlebar.showRightSidebar.replace(/^Show\s+/i, '')}</span>
          {right.open && <Codicon className="text-(--portal-text-brand)" name="check" size="0.8125rem" />}
        </DropdownMenuItem>
        <DropdownMenuItem onSelect={() => toggleTerminalPane()}>
          <Codicon name="terminal" />
          <span className="flex-1">{t.sidebar.terminal}</span>
          {terminalOpen && <Codicon className="text-(--portal-text-brand)" name="check" size="0.8125rem" />}
        </DropdownMenuItem>
        {(!touchDrawer || hud) && <DropdownMenuSeparator />}
        {!touchDrawer && (
          <DropdownMenuItem onSelect={() => toggleLayoutEditMode()}>
            <Codicon name="layout" />
            <span>{t.titlebar.layoutEditor}</span>
          </DropdownMenuItem>
        )}
        {hud && (
          <DropdownMenuItem onSelect={() => toggleHud(hudTargetSessionId())}>
            <Codicon name="comment-discussion" />
            <span>{t.titlebar.enterHud}</span>
          </DropdownMenuItem>
        )}
        <DropdownMenuSeparator />
        <DropdownMenuItem onSelect={() => navigate(SETTINGS_ROUTE)}>
          <Codicon name="settings-gear" />
          <span>{t.titlebar.openSettings}</span>
        </DropdownMenuItem>
      </DropdownMenuContent>
    </DropdownMenu>
  )
}
