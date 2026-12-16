import { useStore } from '@nanostores/react'
import { type ReactNode, useRef, useState } from 'react'
import { useLocation, useNavigate } from 'react-router'

import { useConnectionsCopy } from '@/app/capabilities/connectors/redesign/connections-copy'
import { useDiscoveryCopy } from '@/app/discovery/discovery-copy'
import { NotificationTrayPanel, openNotificationTray } from '@/app/discovery/notification-tray'
import { notificationTray } from '@/app/discovery/tray-items'
import { usePortalTouchDrawer } from '@/app/redesign/portal-touch-drawer'
import { openMachinesSettings } from '@/app/redesign/portal-update-row'
import {
  appViewForPath,
  ARTIFACTS_ROUTE,
  CAPABILITIES_ROUTE,
  CONNECTIONS_ROUTE,
  CRON_ROUTE,
  navigateToWorkspacePage,
  NEW_CHAT_ROUTE,
  PROFILES_ROUTE,
  sessionRoute,
  SETTINGS_ROUTE
} from '@/app/routes'
import { selectRoutine } from '@/app/routines/routines-store'
import { closeOpenSheet } from '@/app/shell/shell-sheet'
import { Codicon } from '@/components/ui/codicon'
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuSeparator,
  DropdownMenuTrigger
} from '@/components/ui/dropdown-menu'
import { Popover, PopoverAnchor, PopoverContent } from '@/components/ui/popover'
import { useI18n } from '@/i18n'
import { cn } from '@/lib/utils'
import { compactGlobalNavWidth, GLOBAL_NAV_COMPACT_WIDTH } from '@/store/global-nav'
import { recordIaAction } from '@/store/ia-metrics'
import type { IaAction } from '@/store/ia-metrics-contract'
import { $connection, $selectedStoredSessionId } from '@/store/session'
import { $updateSignal, type UpdateSignal } from '@/store/update-signal'
import { openUpdateOverlayFor } from '@/store/updates'

import { compactNavHost } from '../simplified-global-nav'
import { useSimplifiedPluginPages } from '../use-simplified-plugin-pages'

import { useRoutinesAlert } from './portal-mobile-nav-alerts'

const MORE_LABEL = 'More navigation'

/** Questions is the one plugin destination that stays on the strip. Match the route or a questions id. */
export function isQuestionsNavPage(page: { id: string; route: string }): boolean {
  return page.route === '/questions' || page.id.includes('questions')
}

/** Phone drawer without a macOS traffic-light column: the rail is hidden and this strip replaces it.
 *  Folded phones and unfolded coarse-pointer browser hosts share the predicate. */
export function usePhoneRailFree(): boolean {
  const touchDrawer = usePortalTouchDrawer()
  const connection = useStore($connection)

  if (!touchDrawer) {
    return false
  }

  return compactGlobalNavWidth(compactNavHost(connection)) === GLOBAL_NAV_COMPACT_WIDTH
}

function go(navigate: ReturnType<typeof useNavigate>, route: string, area?: string, metric?: IaAction) {
  if (metric) {
    recordIaAction(metric)
  }

  if (area === 'cron') {
    selectRoutine(null)
  }

  navigateToWorkspacePage(navigate, route)
  closeOpenSheet()
}

function updateLabel(signal: UpdateSignal, restart: string, stages: Record<string, string>, available: string): string {
  if (signal.phase === 'installing') {
    return stages[signal.stage] ?? available
  }

  if (signal.phase === 'ready') {
    return restart
  }

  return available
}

/** Chats, Questions, and a more menu, in one compact row for the phone Chats sheet. */
export function PortalMobileNavStrip() {
  const { t } = useI18n()
  const copy = useDiscoveryCopy()
  const connCopy = useConnectionsCopy()
  const navigate = useNavigate()
  const { pathname } = useLocation()
  const sessionId = useStore($selectedStoredSessionId)
  const pluginPages = useSimplifiedPluginPages()
  const routinesAlert = useRoutinesAlert()
  const unseen = useStore(notificationTray.$unseen)
  const signal = useStore($updateSignal)
  const view = appViewForPath(pathname)
  const questions = pluginPages.find(isQuestionsNavPage)
  const morePages = pluginPages.filter(page => !isQuestionsNavPage(page))
  const chatsCurrent = view === 'chat'

  const focusChats = () => {
    recordIaAction('ia.rail.chat')
    closeOpenSheet()

    if (!chatsCurrent) {
      navigateToWorkspacePage(navigate, sessionId ? sessionRoute(sessionId) : NEW_CHAT_ROUTE)
    }
  }

  return (
    <div className="portal-mobile-nav-strip" data-slot="portal-mobile-nav-strip">
      <button
        aria-current={chatsCurrent ? 'page' : undefined}
        className="portal-mobile-nav-pill"
        data-slot="portal-mobile-nav-chats"
        onClick={focusChats}
        type="button"
      >
        <Codicon aria-hidden name="comment-discussion" />
        <span className="portal-mobile-nav-label">{t.simplifiedAgents.chats}</span>
      </button>
      {questions ? (
        <button
          aria-current={pathname === questions.route || pathname.startsWith(`${questions.route}/`) ? 'page' : undefined}
          className="portal-mobile-nav-pill"
          data-slot="portal-mobile-nav-questions"
          onClick={() => go(navigate, questions.route, 'plugin', 'ia.rail.plugin')}
          type="button"
        >
          <questions.icon aria-hidden />
          <span className="portal-mobile-nav-label">{questions.label}</span>
        </button>
      ) : null}
      <MobileMoreMenu
        connectionsLabel={connCopy.page.title}
        morePages={morePages}
        notificationsLabel={copy.tray.title}
        routinesAlert={routinesAlert}
        settingsLabel={t.commandCenter.settings}
        signal={signal}
        unseenCount={unseen.size}
      />
    </div>
  )
}

interface MorePage {
  icon: (props: { className?: string }) => ReactNode
  id: string
  label: string
  route: string
}

function MobileMoreMenu({
  connectionsLabel,
  morePages,
  notificationsLabel,
  routinesAlert,
  settingsLabel,
  signal,
  unseenCount
}: {
  connectionsLabel: string
  morePages: readonly MorePage[]
  notificationsLabel: string
  routinesAlert: string | undefined
  settingsLabel: string
  signal: UpdateSignal | null
  unseenCount: number
}) {
  const { t } = useI18n()
  const copy = useDiscoveryCopy()
  const navigate = useNavigate()
  const [trayOpen, setTrayOpen] = useState(false)
  const [newOnOpen, setNewOnOpen] = useState<ReadonlySet<string>>(new Set())
  const handedOff = useRef(false)
  const trayRef = useRef<HTMLDivElement>(null)
  const hasNews = unseenCount > 0 || Boolean(routinesAlert)

  const openTray = () => {
    window.setTimeout(() => {
      setNewOnOpen(openNotificationTray())
      setTrayOpen(true)
    }, 0)
  }

  const handOff = () => {
    handedOff.current = true
    setTrayOpen(false)
  }

  const core = [
    {
      icon: 'robot',
      label: t.profiles.title,
      route: PROFILES_ROUTE,
      area: 'profiles',
      metric: 'ia.rail.profiles' as const
    },
    {
      icon: 'symbol-misc',
      label: connectionsLabel,
      route: CONNECTIONS_ROUTE,
      area: 'connections',
      metric: 'ia.rail.capabilities' as const
    },
    {
      icon: 'plug',
      label: 'Hermes Market',
      route: CAPABILITIES_ROUTE,
      area: 'capabilities',
      metric: 'ia.rail.capabilities' as const
    },
    {
      icon: 'files',
      label: t.simplifiedAgents.library,
      route: ARTIFACTS_ROUTE,
      area: 'artifacts',
      metric: 'ia.rail.artifacts' as const
    },
    {
      icon: 'clock',
      label: t.cron.title,
      route: CRON_ROUTE,
      area: 'cron',
      metric: 'ia.rail.cron' as const,
      alert: routinesAlert
    }
  ]

  return (
    <Popover
      onOpenChange={next => {
        if (!next) {
          setTrayOpen(false)
        }
      }}
      open={trayOpen}
    >
      <PopoverAnchor asChild>
        <span className="portal-mobile-nav-more">
          <DropdownMenu>
            <DropdownMenuTrigger asChild>
              <button
                aria-label={MORE_LABEL}
                className="portal-mobile-nav-more-btn"
                data-slot="portal-mobile-nav-more"
                type="button"
              >
                <Codicon aria-hidden name="ellipsis" />
                {hasNews ? <span aria-hidden data-slot="rail-alert" data-tone="news" /> : null}
              </button>
            </DropdownMenuTrigger>
            <DropdownMenuContent align="start" className="portal-mobile-nav-menu" side="bottom">
              {core.map(item => (
                <DropdownMenuItem key={item.route} onSelect={() => go(navigate, item.route, item.area, item.metric)}>
                  <Codicon aria-hidden name={item.icon} />
                  <span>{item.label}</span>
                  {item.alert ? <span aria-hidden data-slot="rail-alert" data-tone="news" /> : null}
                </DropdownMenuItem>
              ))}
              {morePages.map(page => (
                <DropdownMenuItem key={page.id} onSelect={() => go(navigate, page.route, 'plugin', 'ia.rail.plugin')}>
                  <page.icon aria-hidden />
                  <span>{page.label}</span>
                </DropdownMenuItem>
              ))}
              <DropdownMenuSeparator />
              <DropdownMenuItem data-slot="portal-mobile-nav-notifications" onSelect={openTray}>
                <Codicon aria-hidden name="bell" />
                <span>{notificationsLabel}</span>
                {unseenCount > 0 ? (
                  <span aria-hidden data-slot="nav-unread-count">
                    {unseenCount}
                  </span>
                ) : null}
              </DropdownMenuItem>
              <DropdownMenuItem onSelect={() => go(navigate, SETTINGS_ROUTE, 'settings')}>
                <Codicon aria-hidden name="settings-gear" />
                <span>{settingsLabel}</span>
              </DropdownMenuItem>
              {signal ? (
                <DropdownMenuItem
                  data-slot="portal-mobile-nav-update"
                  onSelect={() => {
                    if (signal.target === 'machines') {
                      closeOpenSheet()
                      openMachinesSettings()
                    } else {
                      openUpdateOverlayFor(signal.target)
                    }
                  }}
                >
                  <Codicon
                    aria-hidden
                    name={
                      signal.phase === 'installing'
                        ? 'sync'
                        : signal.phase === 'ready'
                          ? 'debug-restart'
                          : 'cloud-download'
                    }
                  />
                  <span>{updateLabel(signal, t.updates.restartToUpdate, t.updates.stages, copy.updateItem.title)}</span>
                </DropdownMenuItem>
              ) : null}
            </DropdownMenuContent>
          </DropdownMenu>
        </span>
      </PopoverAnchor>
      <PopoverContent
        align="end"
        aria-label={notificationsLabel}
        className={cn('portal-rail-popover discovery-tray')}
        collisionPadding={8}
        data-slot="notification-tray"
        onCloseAutoFocus={event => {
          if (handedOff.current) {
            handedOff.current = false
            event.preventDefault()
          }
        }}
        ref={trayRef}
        side="bottom"
        sideOffset={8}
        tabIndex={-1}
        variant="menu"
      >
        <NotificationTrayPanel
          handOff={handOff}
          newOnOpen={newOnOpen}
          onClear={id => {
            notificationTray.clear(id)
            trayRef.current?.focus({ preventScroll: true })
          }}
          onDismiss={() => setTrayOpen(false)}
          onMarkRead={() => setNewOnOpen(new Set())}
        />
      </PopoverContent>
    </Popover>
  )
}
