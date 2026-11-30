// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react'
import { MemoryRouter } from 'react-router'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { SidebarProvider } from '@/components/ui/sidebar'
import { registry } from '@/contrib/registry'
import { $cronJobs } from '@/store/cron'
import { $interfaceMode } from '@/store/interface-mode'
import {
  $sidebarCronOpen,
  $sidebarMessagingOpenIds,
  SESSION_SEARCH_FOCUS_EVENT,
  setSidebarAgentsGrouped
} from '@/store/layout'
import { $profiles } from '@/store/profile'
import { $profileRailVisible } from '@/store/profile-rail-prefs'
import { $projectScope, ALL_PROJECTS } from '@/store/project-scope'
import { $projectTree, $projectTreeLoading } from '@/store/projects'
import { $corruptSessionStores, $messagingSessions, $sessions, $sessionsLoading } from '@/store/session'
import { makeSessionInfo } from '@/test/session-info'
import type { CronJob } from '@/types/hermes'

import { ROUTES_AREA, SIDEBAR_NAV_AREA } from '../../routes'

import { SIDEBAR_SCROLL_TOP_STORAGE_KEY } from './use-sidebar-scroll-memory'

import { ChatSidebar } from './index'

const noop = () => {}

const noopAsync = async () => {}

function renderSidebar() {
  return render(
    <MemoryRouter initialEntries={['/chat']}>
      <SidebarProvider>
        <ChatSidebar
          currentView="chat"
          onArchiveSession={noop}
          onBranchSession={noop}
          onDeleteSession={noop}
          onLoadMoreSessions={noop}
          onManageCronJob={noop}
          onNavigate={noop}
          onNewSessionInWorkspace={noop}
          onNewSessionSplit={noop}
          onResumeSession={noop}
          onRetrySessions={noopAsync}
          onTriggerCronJob={noopAsync}
        />
      </SidebarProvider>
    </MemoryRouter>
  )
}

function makeCronJob(id: string): CronJob {
  return {
    id,
    name: `Job ${id}`,
    prompt: 'check',
    schedule: '0 * * * *',
    state: 'active'
  } as unknown as CronJob
}

function attachScrollMetrics(el: HTMLElement, clientHeight: number, scrollHeight: number) {
  let currentScrollTop = 0

  Object.defineProperty(el, 'clientHeight', { configurable: true, get: () => clientHeight })
  Object.defineProperty(el, 'scrollHeight', { configurable: true, get: () => scrollHeight })
  Object.defineProperty(el, 'scrollTop', {
    configurable: true,
    get: () => currentScrollTop,
    set: (value: number) => {
      const max = Math.max(0, scrollHeight - clientHeight)
      currentScrollTop = Math.max(0, Math.min(Number.isFinite(value) ? value : 0, max))
    }
  })
}

describe('ChatSidebar unified scroll layout', () => {
  let disposeNav: () => void = noop

  beforeEach(() => {
    window.localStorage.removeItem(SIDEBAR_SCROLL_TOP_STORAGE_KEY)
    disposeNav = registry.registerMany([
      { area: ROUTES_AREA, id: 'plugin-page', data: { path: '/plugin-page' }, render: () => null },
      { area: SIDEBAR_NAV_AREA, id: 'plugin-nav', data: { codicon: 'plug', label: 'Plugin Nav', path: '/plugin-page' } }
    ])
    $interfaceMode.set('advanced')
    $sessionsLoading.set(false)
    $projectTreeLoading.set(false)
    $sessions.set([
      makeSessionInfo({ id: 's-1', last_active: 100, profile: 'default', started_at: 90, title: 'Session One' }),
      makeSessionInfo({ id: 's-2', last_active: 80, profile: 'default', started_at: 70, title: 'Session Two' })
    ])
    $messagingSessions.set([
      makeSessionInfo({
        id: 'tg-1',
        last_active: 95,
        profile: 'default',
        source: 'telegram',
        started_at: 90,
        title: 'Telegram thread'
      })
    ])
    $sidebarMessagingOpenIds.set(['telegram'])
    $cronJobs.set([makeCronJob('c-1')])
    $sidebarCronOpen.set(true)
    $profiles.set([
      { name: 'default', is_default: true },
      { name: 'work', is_default: false }
    ] as typeof $profiles.value)
    $profileRailVisible.set(true)
  })

  afterEach(() => {
    cleanup()
    disposeNav()
    disposeNav = noop
    window.localStorage.removeItem(SIDEBAR_SCROLL_TOP_STORAGE_KEY)
    $corruptSessionStores.set([])
    $sessions.set([])
    $sessionsLoading.set(true)
    $messagingSessions.set([])
    $sidebarMessagingOpenIds.set([])
    $cronJobs.set([])
    $sidebarCronOpen.set(false)
    $projectTree.set([])
    $projectScope.set(ALL_PROJECTS)
    setSidebarAgentsGrouped(false)
    $profiles.set([])
    vi.restoreAllMocks()
  })

  it('places nav, storage notice, search, and session area inside a single scroll root below a fixed titlebar spacer and keeps ProfileRail pinned outside', () => {
    $corruptSessionStores.set(['default'])
    const { container } = renderSidebar()

    const sidebarContent = container.querySelector<HTMLElement>('[data-slot="sidebar-content"]')
    const scrollRoot = container.querySelector<HTMLElement>('[data-sidebar-scroll-root]')
    const navLabel = container.querySelector<HTMLElement>('[data-tour="sidebar-nav-new-session"]')
    const pluginNavButton = screen.getByRole('button', { name: 'Plugin Nav' })
    const corruptNotice = screen.getByTestId('storage-corrupt-notice')
    const searchInput = screen.getByPlaceholderText('Search sessions…')
    const sessionsArea = container.querySelector<HTMLElement>('[data-sessions-mode]')

    expect(sidebarContent).toBeTruthy()
    expect(scrollRoot).toBeTruthy()
    expect(scrollRoot!.className).toContain('overflow-y-auto')

    // Fixed non-scrolling top spacer sits directly inside SidebarContent before scrollRoot.
    const topSpacer = sidebarContent!.firstElementChild as HTMLElement | null
    expect(topSpacer).toBeTruthy()
    expect(topSpacer).not.toBe(scrollRoot)
    expect(topSpacer!.className).toContain('h-[calc(var(--titlebar-height)+0.375rem)]')
    expect(topSpacer!.className).toContain('shrink-0')
    expect(scrollRoot!.contains(topSpacer)).toBe(false)

    // Nav, plugin nav, corrupt notice, search, and sessions area all live inside scrollRoot.
    expect(scrollRoot!.contains(navLabel)).toBe(true)
    expect(scrollRoot!.contains(pluginNavButton)).toBe(true)
    expect(scrollRoot!.contains(corruptNotice)).toBe(true)
    expect(scrollRoot!.contains(searchInput)).toBe(true)
    expect(scrollRoot!.contains(sessionsArea)).toBe(true)

    // ProfileRail remains pinned outside scrollRoot at the bottom of SidebarContent.
    const lastChild = sidebarContent!.lastElementChild as HTMLElement | null
    expect(lastChild).toBeTruthy()
    expect(lastChild).not.toBe(scrollRoot)
    expect(scrollRoot!.contains(lastChild)).toBe(false)
  })

  it('removes nested scroll traps from Sessions, Projects, Messaging, Cron jobs, Search results, and virtualized flat lists', () => {
    const { container } = renderSidebar()
    const scrollRoot = container.querySelector<HTMLElement>('[data-sidebar-scroll-root]')
    expect(scrollRoot).toBeTruthy()

    const assertNoNestedScrollTraps = (root: HTMLElement) => {
      const descendants = [
        ...root.querySelectorAll<HTMLElement>('[data-slot="sidebar-group"], [data-slot="sidebar-group-content"]')
      ]

      expect(descendants.length).toBeGreaterThan(0)

      for (const el of descendants) {
        expect(el.className).not.toContain('overflow-y-auto')
        expect(el.className).not.toContain('overflow-hidden')
        expect(el.className).not.toContain('min-h-32')
        expect(el.className).not.toContain('max-h-56')
        expect(el.className).not.toContain('max-h-72')
        expect(el.className).not.toContain('compact:')
      }

      const nestedOverflow = [...root.querySelectorAll<HTMLElement>('*')].filter(
        el => el.className && typeof el.className === 'string' && el.className.includes('overflow-y-auto')
      )

      expect(nestedOverflow).toEqual([])
    }

    // Flat mode + Messaging + Cron jobs.
    assertNoNestedScrollTraps(scrollRoot!)

    // Projects grouped mode.
    act(() => {
      setSidebarAgentsGrouped(true)
      $projectTree.set([{ id: '/repos/alpha', label: 'Alpha', path: '/repos/alpha', repos: [], sessionCount: 2 }])
    })
    assertNoNestedScrollTraps(scrollRoot!)

    // Search results mode.
    const searchInput = screen.getByPlaceholderText('Search sessions…')
    fireEvent.change(searchInput, { target: { value: 'Session' } })
    assertNoNestedScrollTraps(scrollRoot!)
    fireEvent.change(searchInput, { target: { value: '' } })

    // Virtualized flat mode (>= 25 rows): shares outer scrollRoot with zero nested overflow-y-auto.
    act(() => {
      setSidebarAgentsGrouped(false)
      $sessions.set(
        Array.from({ length: 30 }, (_, index) =>
          makeSessionInfo({
            id: `v-${index}`,
            last_active: 1000 - index,
            profile: 'default',
            started_at: 900 - index,
            title: `Virtualized Session ${index}`
          })
        )
      )
    })
    assertNoNestedScrollTraps(scrollRoot!)
  })

  it('scrolls the search input into view when the search focus hotkey event fires', () => {
    renderSidebar()
    const searchInput = screen.getByPlaceholderText('Search sessions…') as HTMLInputElement
    const scrollIntoView = vi.fn()
    searchInput.scrollIntoView = scrollIntoView

    fireEvent(window, new Event(SESSION_SEARCH_FOCUS_EVENT))

    expect(scrollIntoView).toHaveBeenCalledWith({ block: 'nearest' })
    expect(window.document.activeElement).toBe(searchInput)
  })

  it('preserves overview scrollTop across search and project entry/exit in ChatSidebar', () => {
    vi.spyOn(window, 'requestAnimationFrame').mockImplementation(cb => {
      cb(0)

      return 1
    })
    setSidebarAgentsGrouped(true)
    $projectTree.set([{ id: '/repos/alpha', label: 'Alpha', path: '/repos/alpha', repos: [], sessionCount: 2 }])

    const { container } = renderSidebar()
    const scrollRoot = container.querySelector<HTMLElement>('[data-sidebar-scroll-root]')!
    expect(scrollRoot).toBeTruthy()
    attachScrollMetrics(scrollRoot, 400, 1400)

    scrollRoot.scrollTop = 320
    fireEvent.scroll(scrollRoot)
    expect(window.localStorage.getItem(SIDEBAR_SCROLL_TOP_STORAGE_KEY)).toBe('320')

    // Entering search preserves saved scrollTop and clearing restores it.
    const searchInput = screen.getByPlaceholderText('Search sessions…')
    fireEvent.change(searchInput, { target: { value: 'Session' } })
    scrollRoot.scrollTop = 40
    fireEvent.scroll(scrollRoot)
    expect(window.localStorage.getItem(SIDEBAR_SCROLL_TOP_STORAGE_KEY)).toBe('320')

    fireEvent.change(searchInput, { target: { value: '' } })
    expect(scrollRoot.scrollTop).toBe(320)

    // Entering project resets scrollTop to 0 without overwriting overview, and exiting restores 320.
    act(() => $projectScope.set('/repos/alpha'))
    expect(scrollRoot.scrollTop).toBe(0)
    expect(window.localStorage.getItem(SIDEBAR_SCROLL_TOP_STORAGE_KEY)).toBe('320')

    act(() => $projectScope.set(ALL_PROJECTS))
    expect(scrollRoot.scrollTop).toBe(320)
  })
})
