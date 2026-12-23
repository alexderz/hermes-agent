/**
 * Android back swipe on the touch webapp closes the top dismissible layer
 * in place. It must not switch chats, and it must not trap back when nothing
 * is open.
 */
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { useRef, useState } from 'react'
import { HashRouter, useLocation, useNavigate, useNavigationType } from 'react-router'
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest'

import { armInstructionsGuard } from '@/app/agent-settings/instructions-guard'
import { appViewForPath, routeSessionId } from '@/app/routes'
import { useRouteResume } from '@/app/session/hooks/use-route-resume'
import { $historyPosition, canGoBack, useTrackHistoryPosition } from '@/app/shell/history-position'
import { PANE_TOGGLE_REVEAL_EVENT } from '@/components/pane-shell'
import { $narrowOverlayPaneIds } from '@/components/pane-shell/narrow-overlay-state'
import { DropdownMenu, DropdownMenuContent, DropdownMenuItem } from '@/components/ui/dropdown-menu'
import { $touchPointer } from '@/lib/touch-interaction'
import { currentNewChatIntent } from '@/store/profile'

import { $shellSheet } from './shell-sheet'
import { HERMES_DISMISS_LAYER, installTouchBackDismiss } from './touch-back-dismiss'

const CHAT = '/#/session-b'
const EARLIER = '/#/session-a'

function enableTouchBrowser(): void {
  window.document.documentElement.dataset.hermesDesktopHost = 'browser'
  $touchPointer.set(true)
}

function openMenu(): HTMLElement {
  const menu = window.document.createElement('div')
  menu.setAttribute('role', 'menu')
  menu.setAttribute('data-state', 'open')
  menu.setAttribute('data-slot', 'dropdown-menu-content')
  window.document.body.append(menu)

  return menu
}

function sentinel(): boolean {
  const state = window.history.state as Record<string, unknown> | null

  return state?.[HERMES_DISMISS_LAYER] === true
}

async function flush(): Promise<void> {
  await act(async () => {
    await new Promise(resolve => setTimeout(resolve, 50))
  })
}

async function swipeBack(): Promise<void> {
  await act(async () => {
    window.history.back()
    await new Promise(resolve => setTimeout(resolve, 50))
  })
}

async function swipeForward(): Promise<void> {
  await act(async () => {
    window.history.forward()
    await new Promise(resolve => setTimeout(resolve, 50))
  })
}

/** Drop own-property history wrappers so the next test sees the prototype methods. */
function restorePrototypeHistory(): void {
  for (const key of ['pushState', 'replaceState'] as const) {
    while (Object.prototype.hasOwnProperty.call(window.history, key)) {
      delete (window.history as unknown as Record<string, unknown>)[key]
    }
  }
}

beforeAll(() => {
  Element.prototype.hasPointerCapture ??= () => false
  Element.prototype.releasePointerCapture ??= () => undefined
  Element.prototype.scrollIntoView ??= () => undefined
})

describe('touch back swipe closes the top layer', () => {
  let stop: () => void
  let releaseGuard: (() => void) | null = null

  beforeEach(() => {
    window.history.replaceState({ idx: 2, key: 'chat', usr: null }, '', CHAT)
    stop = installTouchBackDismiss()
    enableTouchBrowser()
  })

  afterEach(() => {
    releaseGuard?.()
    releaseGuard = null
    stop()
    cleanup()
    window.document.body.replaceChildren()
    $shellSheet.set(null)
    $narrowOverlayPaneIds.set(new Set())
    $touchPointer.set(false)
    $historyPosition.set({ index: 0, last: 0 })
    delete window.document.documentElement.dataset.hermesDesktopHost
    window.history.replaceState(null, '', '/#/')
  })

  it('pushes one sentinel for an open menu and Escape-closes it without leaving the chat', async () => {
    const menu = openMenu()
    const escapes: KeyboardEvent[] = []
    const onKey = (event: Event) => {
      const key = event as KeyboardEvent

      if (key.key !== 'Escape') {
        return
      }

      escapes.push(key)
      key.preventDefault()
      menu.remove()
    }
    window.document.addEventListener('keydown', onKey, true)

    try {
      await flush()

      expect(window.history.state).toEqual(expect.objectContaining({ [HERMES_DISMISS_LAYER]: true, idx: 2 }))
      expect(window.location.hash).toBe('#/session-b')

      await swipeBack()

      expect(escapes).toHaveLength(1)
      expect(escapes[0]?.cancelable).toBe(true)
      expect(menu.isConnected).toBe(false)
      expect(window.location.hash).toBe('#/session-b')
      expect(sentinel()).toBe(false)
    } finally {
      window.document.removeEventListener('keydown', onKey, true)
    }
  })

  it('closes an open nav sheet and leaves the chat URL alone', async () => {
    $shellSheet.set('nav')
    await flush()

    expect(sentinel()).toBe(true)
    expect(window.location.hash).toBe('#/session-b')

    await swipeBack()

    expect($shellSheet.get()).toBeNull()
    expect(window.location.hash).toBe('#/session-b')
    expect(sentinel()).toBe(false)
  })

  it('closes the mobile chats drawer on back and backs out of a nested detail first', async () => {
    $narrowOverlayPaneIds.set(new Set(['sessions']))
    await flush()
    expect(sentinel()).toBe(true)

    let detailOpen = true
    const onKey = (event: Event) => {
      const key = event as KeyboardEvent

      if (key.key !== 'Escape' || !detailOpen) {
        return
      }

      key.preventDefault()
      key.stopPropagation()
      detailOpen = false
    }
    const closes: string[] = []
    const onReveal = (event: Event) => {
      closes.push(String((event as CustomEvent<{ id?: string }>).detail?.id))
      $narrowOverlayPaneIds.set(new Set())
    }
    window.addEventListener('keydown', onKey, true)
    window.addEventListener(PANE_TOGGLE_REVEAL_EVENT, onReveal)

    try {
      await swipeBack()

      expect(detailOpen).toBe(false)
      expect(closes).toEqual([])
      expect($narrowOverlayPaneIds.get().has('sessions')).toBe(true)
      expect(window.location.hash).toBe('#/session-b')
      expect(sentinel()).toBe(true)

      await swipeBack()

      expect(closes).toEqual(['sessions'])
      expect($narrowOverlayPaneIds.get().size).toBe(0)
      expect(window.location.hash).toBe('#/session-b')
    } finally {
      window.removeEventListener('keydown', onKey, true)
      window.removeEventListener(PANE_TOGGLE_REVEAL_EVENT, onReveal)
    }
  })

  it('unwinds the sentinel when a menu closes without navigating', async () => {
    window.history.replaceState({ idx: 0, key: 'a', usr: null }, '', EARLIER)
    window.history.pushState({ idx: 1, key: 'b', usr: null }, '', CHAT)
    const menu = openMenu()
    await flush()
    expect(sentinel()).toBe(true)

    menu.remove()
    await flush()

    expect(sentinel()).toBe(false)
    expect(window.location.hash).toBe('#/session-b')

    await swipeBack()

    expect(window.location.hash).toBe('#/session-a')
  })

  it('does not pop /settings when a menu item navigates there', async () => {
    const menu = openMenu()
    await flush()
    expect(sentinel()).toBe(true)
    const length = window.history.length

    window.history.pushState({ idx: 3, key: 'settings', usr: null }, '', '/#/settings')
    menu.remove()
    await flush()

    expect(window.location.hash).toBe('#/settings')
    expect(sentinel()).toBe(false)
    expect(window.history.length).toBe(length + 1)
  })

  it('pushes no sentinel and does not trap back when nothing is open', async () => {
    await flush()
    expect(sentinel()).toBe(false)

    window.history.pushState({ idx: 3, key: 'settings', usr: null }, '', '/#/settings')
    const seen = vi.fn()
    window.addEventListener('popstate', seen)

    try {
      await swipeBack()

      expect(seen).toHaveBeenCalledTimes(1)
      expect(window.location.hash).toBe('#/session-b')
      expect(sentinel()).toBe(false)
    } finally {
      window.removeEventListener('popstate', seen)
    }
  })

  it('does not push a second sentinel while one layer is already open', async () => {
    openMenu()
    await flush()
    const length = window.history.length

    $shellSheet.set('nav')
    await flush()

    expect(sentinel()).toBe(true)
    expect(window.history.length).toBe(length)
  })

  it('does not trip the unsaved-instructions guard when pushing or unwinding the sentinel', async () => {
    const onBlocked = vi.fn()
    const guard = armInstructionsGuard(window.location.href, onBlocked)
    releaseGuard = guard.release
    const menu = openMenu()
    await flush()

    expect(onBlocked).not.toHaveBeenCalled()
    expect(sentinel()).toBe(true)

    menu.remove()
    await flush()

    expect(onBlocked).not.toHaveBeenCalled()
    expect(window.location.href.endsWith('#/session-b')).toBe(true)
    expect(sentinel()).toBe(false)
  })

  it('does not swallow a popstate whose URL changed while a layer is armed', async () => {
    const menu = openMenu()
    const escapes: string[] = []
    const onKey = (event: Event) => {
      if ((event as KeyboardEvent).key === 'Escape') {
        escapes.push('escape')
      }
    }
    const bubble = vi.fn()
    window.document.addEventListener('keydown', onKey, true)
    window.addEventListener('popstate', bubble)

    try {
      await flush()
      expect(sentinel()).toBe(true)

      window.location.hash = '#/settings'
      await flush()

      expect(bubble).toHaveBeenCalled()
      expect(escapes).toEqual([])
      expect(window.location.hash).toBe('#/settings')
      expect(sentinel()).toBe(false)
    } finally {
      window.document.removeEventListener('keydown', onKey, true)
      window.removeEventListener('popstate', bubble)
      menu.remove()
    }
  })

  it('keeps the sentinel flag when replaceState does not change the URL', async () => {
    openMenu()
    await flush()
    const length = window.history.length

    window.history.replaceState({ idx: 2, key: 'chat', usr: { n: 1 } }, '', window.location.href)
    await flush()

    expect(sentinel()).toBe(true)
    expect(window.history.length).toBe(length)
    expect(window.history.state).toEqual(
      expect.objectContaining({ [HERMES_DISMISS_LAYER]: true, idx: 2, usr: { n: 1 } })
    )
    expect(window.location.hash).toBe('#/session-b')
  })

  it('collapses a replace over the sentinel so the previous chat is not underneath', async () => {
    window.history.replaceState({ idx: 0, key: 'a', usr: null }, '', EARLIER)
    window.history.pushState({ idx: 0, key: 'b', usr: null }, '', CHAT)
    const menu = openMenu()
    await flush()
    expect(sentinel()).toBe(true)

    window.history.replaceState({ idx: 0, key: 'c', usr: null }, '', '/#/session-c')
    menu.remove()
    await flush()

    expect(window.location.hash).toBe('#/session-c')
    expect(sentinel()).toBe(false)
    expect(window.history.state).toEqual(expect.objectContaining({ idx: 0, key: 'c' }))

    await swipeBack()

    expect(window.location.hash).toBe('#/session-a')
  })

  it('collapses the latest replace when chats switch twice before the sentinel back lands', async () => {
    window.history.replaceState({ idx: 0, key: 'a', usr: null }, '', EARLIER)
    window.history.pushState({ idx: 0, key: 'b', usr: null }, '', CHAT)
    const menu = openMenu()
    await flush()

    window.history.replaceState({ idx: 0, key: 'c', usr: null }, '', '/#/session-c')
    window.history.replaceState({ idx: 0, key: 'd', usr: null }, '', '/#/session-d')
    menu.remove()
    await flush()

    expect(window.location.hash).toBe('#/session-d')
    expect(sentinel()).toBe(false)

    await swipeBack()

    expect(window.location.hash).toBe('#/session-a')
  })

  it('cancels a not-yet-started collapse when a push follows in the same turn', async () => {
    window.history.replaceState({ idx: 0, key: 'a', usr: null }, '', EARLIER)
    window.history.pushState({ idx: 0, key: 'b', usr: null }, '', CHAT)
    const menu = openMenu()
    await flush()

    const back = vi.spyOn(window.history, 'back')

    try {
      window.history.replaceState({ idx: 0, key: 'c', usr: null }, '', '/#/session-c')
      window.history.pushState({ idx: 1, key: 'settings', usr: null }, '', '/#/settings')
      menu.remove()

      expect(back).not.toHaveBeenCalled()
      expect(window.location.hash).toBe('#/settings')
      expect(window.history.state).toEqual(expect.objectContaining({ idx: 1, key: 'settings' }))
      expect(sentinel()).toBe(false)
    } finally {
      back.mockRestore()
    }

    await flush()

    expect(window.location.hash).toBe('#/settings')
    expect(window.history.state).toEqual(expect.objectContaining({ idx: 1, key: 'settings' }))
    expect(sentinel()).toBe(false)

    await swipeBack()

    expect(window.location.hash).toBe('#/session-c')
    expect(sentinel()).toBe(false)

    await swipeBack()

    expect(window.location.hash).toBe('#/session-b')
  })

  it('commits a push that arrives after collapse back is called and before popstate', async () => {
    window.history.replaceState({ idx: 0, key: 'a', usr: null }, '', EARLIER)
    window.history.pushState({ idx: 0, key: 'b', usr: null }, '', CHAT)
    openMenu()
    await flush()
    expect(sentinel()).toBe(true)

    const back = vi.spyOn(window.history, 'back').mockImplementation(() => undefined)

    try {
      window.history.replaceState({ idx: 0, key: 'c', usr: null }, '', '/#/session-c')
      await act(async () => {
        await new Promise(resolve => setTimeout(resolve, 0))
      })
      expect(back).toHaveBeenCalledTimes(1)
      expect(window.location.hash).toBe('#/session-c')

      window.history.pushState({ idx: 2, key: 'settings', usr: null }, '', '/#/settings')

      expect(window.location.hash).toBe('#/settings')
      expect(window.history.state).toEqual(expect.objectContaining({ idx: 2, key: 'settings' }))
    } finally {
      back.mockRestore()
    }
  })

  it('restores a push when the in-flight collapse popstate arrives late', async () => {
    window.history.replaceState({ idx: 0, key: 'a', usr: null }, '', EARLIER)
    window.history.pushState({ idx: 0, key: 'b', usr: null }, '', CHAT)
    const menu = openMenu()
    await flush()

    const back = vi.spyOn(window.history, 'back').mockImplementation(() => undefined)

    try {
      window.history.replaceState({ idx: 0, key: 'c', usr: null }, '', '/#/session-c')
      await act(async () => {
        await new Promise(resolve => setTimeout(resolve, 0))
      })
      expect(back).toHaveBeenCalledTimes(1)

      window.history.pushState({ idx: 2, key: 'settings', usr: null }, '', '/#/settings')
      expect(window.location.hash).toBe('#/settings')
      menu.remove()
      back.mockRestore()

      await swipeBack()

      expect(window.location.hash).toBe('#/settings')
      expect(window.history.state).toEqual(expect.objectContaining({ idx: 2, key: 'settings' }))
      expect(sentinel()).toBe(false)
    } finally {
      back.mockRestore()
    }
  })

  it('clears a collapse when history.back never fires popstate', async () => {
    window.history.replaceState({ idx: 0, key: 'a', usr: null }, '', EARLIER)
    window.history.pushState({ idx: 0, key: 'b', usr: null }, '', CHAT)
    openMenu()
    await flush()
    expect(sentinel()).toBe(true)

    const back = vi.spyOn(window.history, 'back').mockImplementation(() => undefined)

    try {
      window.history.replaceState({ idx: 0, key: 'c', usr: null }, '', '/#/session-c')

      await act(async () => {
        await new Promise(resolve => setTimeout(resolve, 300))
      })

      expect(back).toHaveBeenCalled()
      expect(window.location.hash).toBe('#/session-c')
      expect(sentinel()).toBe(true)

      window.history.pushState({ idx: 3, key: 'later', usr: null }, '', '/#/later')

      expect(window.location.hash).toBe('#/later')
      expect(window.history.state).toEqual(expect.objectContaining({ key: 'later' }))
    } finally {
      back.mockRestore()
    }
  })

  it('does not leak history.back after stop when a later replaceState wrapper remains', async () => {
    openMenu()
    await flush()
    expect(sentinel()).toBe(true)

    const ours = window.history.replaceState
    let laterCalls = 0
    const later = function (this: History, state: unknown, title: string, url?: string | URL | null) {
      laterCalls += 1

      return ours.call(this, state, title, url)
    }
    Object.defineProperty(window.history, 'replaceState', { configurable: true, value: later, writable: true })

    const back = vi.spyOn(window.history, 'back')

    try {
      stop()
      back.mockClear()
      window.history.replaceState({ idx: 4, key: 'settings', usr: null }, '', '/#/settings')

      expect(laterCalls).toBe(1)
      expect(back).not.toHaveBeenCalled()
      expect(window.location.hash).toBe('#/settings')
    } finally {
      back.mockRestore()
      restorePrototypeHistory()
    }
  })

  it('does not leak history.back when the touch pointer toggles under a later wrapper', async () => {
    const menu = openMenu()
    await flush()
    expect(sentinel()).toBe(true)

    const ours = window.history.replaceState
    const later = function (this: History, state: unknown, title: string, url?: string | URL | null) {
      return ours.call(this, state, title, url)
    }
    Object.defineProperty(window.history, 'replaceState', { configurable: true, value: later, writable: true })

    const back = vi.spyOn(window.history, 'back')

    try {
      $touchPointer.set(false)
      await flush()
      back.mockClear()
      window.history.replaceState({ idx: 4, key: 'gone', usr: null }, '', '/#/settings')

      expect(back).not.toHaveBeenCalled()
      expect(window.location.hash).toBe('#/settings')

      window.history.replaceState({ idx: 1, key: 'b', usr: null }, '', CHAT)
      enableTouchBrowser()
      await flush()
      expect(sentinel()).toBe(true)

      back.mockClear()
      menu.remove()
      window.history.replaceState({ idx: 1, key: 'c', usr: null }, '', '/#/session-c')
      await flush()

      expect(back).toHaveBeenCalledTimes(1)
      expect(window.location.hash).toBe('#/session-c')
      expect(sentinel()).toBe(false)
    } finally {
      back.mockRestore()
      restorePrototypeHistory()
    }
  })

  it('skips a stale sentinel forward onto the route pushed over it', async () => {
    window.history.replaceState({ idx: 0, key: 'a', usr: null }, '', EARLIER)
    window.history.pushState({ idx: 1, key: 'b', usr: null }, '', CHAT)
    $shellSheet.set('nav')
    await flush()
    expect(sentinel()).toBe(true)

    window.history.pushState({ idx: 2, key: 'settings', usr: null }, '', '/#/settings')
    $shellSheet.set(null)
    await flush()
    expect(window.location.hash).toBe('#/settings')
    expect(sentinel()).toBe(false)

    await swipeBack()

    expect(window.location.hash).toBe('#/session-b')
    expect(sentinel()).toBe(false)

    await swipeForward()

    expect(window.location.hash).toBe('#/settings')
    expect(sentinel()).toBe(false)
    expect(window.history.state).toEqual(expect.objectContaining({ idx: 2, key: 'settings' }))

    await flush()

    expect(window.location.hash).toBe('#/settings')
    expect(sentinel()).toBe(false)
  })

  it('skips a stale sentinel on back from a pushed route without a DOM change', async () => {
    window.history.replaceState({ idx: 0, key: 'a', usr: null }, '', EARLIER)
    window.history.pushState({ idx: 0, key: 'b', usr: null }, '', CHAT)
    $shellSheet.set('nav')
    await flush()
    expect(sentinel()).toBe(true)

    window.history.pushState({ idx: 1, key: 'settings', usr: null }, '', '/#/settings')
    $shellSheet.set(null)
    await flush()
    expect(window.location.hash).toBe('#/settings')
    expect(sentinel()).toBe(false)

    await swipeBack()

    expect(window.location.hash).toBe('#/session-b')
    expect(sentinel()).toBe(false)

    await swipeBack()

    expect(window.location.hash).toBe('#/session-a')
  })

  it('restores wrapped history methods when the touch pointer turns off', async () => {
    const wrappedReplace = window.history.replaceState
    const wrappedPush = window.history.pushState

    $touchPointer.set(false)
    await flush()

    const restoredReplace = window.history.replaceState
    const restoredPush = window.history.pushState
    expect(restoredReplace).not.toBe(wrappedReplace)
    expect(restoredPush).not.toBe(wrappedPush)

    enableTouchBrowser()
    await flush()
    expect(window.history.replaceState).not.toBe(restoredReplace)
    expect(window.history.pushState).not.toBe(restoredPush)

    $touchPointer.set(false)
    await flush()
    expect(window.history.replaceState).toBe(restoredReplace)
    expect(window.history.pushState).toBe(restoredPush)
  })
})

describe('touch back swipe is host-gated', () => {
  let stop: () => void

  beforeEach(() => {
    window.history.replaceState({ idx: 0, key: 'chat', usr: null }, '', CHAT)
    stop = installTouchBackDismiss()
  })

  afterEach(() => {
    stop()
    window.document.body.replaceChildren()
    $touchPointer.set(false)
    delete window.document.documentElement.dataset.hermesDesktopHost
    delete (window as Window & { __HERMES_UI_SURFACE__?: string }).__HERMES_UI_SURFACE__
    window.history.replaceState(null, '', '/#/')
  })

  it('does nothing on a fine-pointer browser', async () => {
    window.document.documentElement.dataset.hermesDesktopHost = 'browser'
    $touchPointer.set(false)
    openMenu()
    await flush()

    expect(sentinel()).toBe(false)
    expect(window.history.state).toEqual(expect.objectContaining({ idx: 0, key: 'chat' }))
  })

  it('does nothing in Electron even with a coarse pointer', async () => {
    delete window.document.documentElement.dataset.hermesDesktopHost
    $touchPointer.set(true)
    openMenu()
    await flush()

    expect(sentinel()).toBe(false)
  })
})

function ResumeProbe({
  renders,
  resumeSession
}: {
  renders: { count: number }
  resumeSession: ReturnType<typeof vi.fn>
}) {
  const location = useLocation()
  const navigationType = useNavigationType()
  const navigate = useNavigate()
  const activeSessionIdRef = useRef<null | string>('runtime-b')
  const creatingSessionRef = useRef(false)
  const runtimeIdByStoredSessionIdRef = useRef(new Map([['session-b', 'runtime-b']]))
  const selectedStoredSessionIdRef = useRef<null | string>('session-b')

  useTrackHistoryPosition()
  useRouteResume({
    activeSessionId: 'runtime-b',
    activeSessionIdRef,
    creatingSessionRef,
    currentView: appViewForPath(location.pathname),
    freshDraftReady: false,
    gatewayState: 'open',
    locationPathname: location.pathname,
    locationSearch: location.search,
    navigate,
    navigationType,
    resumeExhaustedSessionId: null,
    resumeFailedSessionId: null,
    resumeSession: resumeSession as never,
    routedSessionId: routeSessionId(location.pathname),
    runtimeIdByStoredSessionIdRef,
    selectedStoredSessionId: 'session-b',
    selectedStoredSessionIdRef,
    sessionResumeRequest: null,
    startFreshSessionDraft: () => undefined
  })
  renders.count += 1

  return <div data-nav={navigationType} data-path={location.pathname} data-testid="route" />
}

function SameTurnSwitch() {
  const location = useLocation()
  const navigate = useNavigate()
  const navigationType = useNavigationType()

  return (
    <>
      <div data-nav={navigationType} data-path={location.pathname} data-testid="route" />
      <button
        onClick={() => {
          void navigate('/session-c', { replace: true })
          void navigate('/settings')
          $narrowOverlayPaneIds.set(new Set())
        }}
        type="button"
      >
        Same turn
      </button>
    </>
  )
}
function SettingsItem() {
  const navigate = useNavigate()
  const [open, setOpen] = useState(true)

  return (
    <DropdownMenu onOpenChange={setOpen} open={open}>
      <DropdownMenuContent>
        <DropdownMenuItem onSelect={() => navigate('/settings')}>Settings</DropdownMenuItem>
      </DropdownMenuContent>
    </DropdownMenu>
  )
}

function HistoryProbe({ log, resumeSession }: { log: string[]; resumeSession: ReturnType<typeof vi.fn> }) {
  const location = useLocation()
  const navigationType = useNavigationType()
  const navigate = useNavigate()
  const sessionId = routeSessionId(location.pathname)
  const activeSessionIdRef = useRef<null | string>('runtime-b')
  const creatingSessionRef = useRef(false)
  const runtimeIdByStoredSessionIdRef = useRef(
    new Map([
      ['session-b', 'runtime-b'],
      ['session-c', 'runtime-c']
    ])
  )
  const selectedStoredSessionIdRef = useRef<null | string>('session-b')

  if (navigationType !== 'POP' && sessionId) {
    selectedStoredSessionIdRef.current = sessionId
    activeSessionIdRef.current = `runtime-${sessionId}`
  }

  useTrackHistoryPosition()
  useRouteResume({
    activeSessionId: activeSessionIdRef.current,
    activeSessionIdRef,
    creatingSessionRef,
    currentView: appViewForPath(location.pathname),
    freshDraftReady: false,
    gatewayState: 'open',
    locationPathname: location.pathname,
    locationSearch: location.search,
    navigate,
    navigationType,
    resumeExhaustedSessionId: null,
    resumeFailedSessionId: null,
    resumeSession: resumeSession as never,
    routedSessionId: sessionId,
    runtimeIdByStoredSessionIdRef,
    selectedStoredSessionId: selectedStoredSessionIdRef.current,
    selectedStoredSessionIdRef,
    sessionResumeRequest: null,
    startFreshSessionDraft: () => undefined
  })

  const entry = `${navigationType}:${location.pathname}${location.search}`

  if (log.at(-1) !== entry) {
    log.push(entry)
  }

  return (
    <>
      <div data-nav={navigationType} data-path={`${location.pathname}${location.search}`} data-testid="route" />
      <button
        onClick={() => {
          void Promise.resolve(navigate('/session-c', { replace: true })).then(() => {
            $narrowOverlayPaneIds.set(new Set())
          })
        }}
        type="button"
      >
        Chat C
      </button>
      <button
        onClick={() => {
          window.location.hash = '#/settings?tab=about'
        }}
        type="button"
      >
        Hash settings
      </button>
      <button
        onClick={() => {
          void Promise.resolve(navigate('/settings')).then(() => {
            $narrowOverlayPaneIds.set(new Set())
          })
        }}
        type="button"
      >
        Open settings
      </button>
      <button
        onClick={() => {
          void Promise.resolve(navigate('/connections')).then(() => {
            $narrowOverlayPaneIds.set(new Set())
          })
        }}
        type="button"
      >
        Open connections
      </button>
    </>
  )
}

/** Walk back to the first entry. Earlier tests leave chats behind the current one. */
async function rewindHistory(): Promise<void> {
  for (let step = 0; step < 40; step += 1) {
    const before = `${window.location.href}|${JSON.stringify(window.history.state)}`
    window.history.back()
    await new Promise(resolve => setTimeout(resolve, 0))
    await new Promise(resolve => setTimeout(resolve, 0))
    const after = `${window.location.href}|${JSON.stringify(window.history.state)}`

    if (after === before) {
      return
    }
  }
}

describe('touch back swipe and HashRouter', () => {
  let stop: () => void

  beforeEach(async () => {
    await rewindHistory()
    window.history.replaceState({ idx: 2, key: 'chat', usr: null }, '', CHAT)
    stop = installTouchBackDismiss()
    enableTouchBrowser()
    $historyPosition.set({ index: 0, last: 0 })
  })

  afterEach(() => {
    stop()
    cleanup()
    window.document.body.replaceChildren()
    $touchPointer.set(false)
    $historyPosition.set({ index: 0, last: 0 })
    delete window.document.documentElement.dataset.hermesDesktopHost
    window.history.replaceState(null, '', '/#/')
  })

  it('keeps the open chat and does not resume it when back closes a menu', async () => {
    const resumeSession = vi.fn(async () => undefined)
    const renders = { count: 0 }

    render(
      <HashRouter useTransitions={false}>
        <ResumeProbe renders={renders} resumeSession={resumeSession} />
      </HashRouter>
    )
    await waitFor(() => expect(screen.getByTestId('route').getAttribute('data-path')).toBe('/session-b'))
    await flush()
    resumeSession.mockClear()
    const intent = currentNewChatIntent()
    const position = $historyPosition.get()
    const rendersBefore = renders.count
    const menu = openMenu()
    const onKey = (event: Event) => {
      if ((event as KeyboardEvent).key === 'Escape') {
        event.preventDefault()
        menu.remove()
      }
    }
    window.document.addEventListener('keydown', onKey, true)

    try {
      await flush()
      expect(sentinel()).toBe(true)

      await swipeBack()

      expect(menu.isConnected).toBe(false)
      expect(screen.getByTestId('route').getAttribute('data-path')).toBe('/session-b')
      expect(screen.getByTestId('route').getAttribute('data-nav')).not.toBe('PUSH')
      expect(resumeSession).not.toHaveBeenCalled()
      expect(currentNewChatIntent()).toBe(intent)
      expect($historyPosition.get()).toEqual(position)
      expect(canGoBack($historyPosition.get())).toBe(canGoBack(position))
      expect(renders.count).toBe(rendersBefore)
      expect(window.location.hash).toBe('#/session-b')
    } finally {
      window.document.removeEventListener('keydown', onKey, true)
    }
  })

  it('keeps /settings when a menu item navigates there', async () => {
    render(
      <HashRouter useTransitions={false}>
        <SettingsItem />
      </HashRouter>
    )
    await waitFor(() => expect(screen.getByRole('menuitem', { name: 'Settings' })).toBeTruthy())
    await flush()
    expect(sentinel()).toBe(true)

    fireEvent.click(screen.getByRole('menuitem', { name: 'Settings' }))
    await flush()

    expect(window.location.hash).toBe('#/settings')
    expect(sentinel()).toBe(false)
  })

  it('keeps Chat B and does not trap back after a drawer replace switches chats', async () => {
    const resumeSession = vi.fn(async () => undefined)
    const log: string[] = []

    render(
      <HashRouter useTransitions={false}>
        <HistoryProbe log={log} resumeSession={resumeSession} />
      </HashRouter>
    )
    await waitFor(() => expect(screen.getByTestId('route').getAttribute('data-path')).toBe('/session-b'))
    $narrowOverlayPaneIds.set(new Set(['sessions']))
    await flush()
    expect(sentinel()).toBe(true)
    resumeSession.mockClear()
    log.length = 0

    fireEvent.click(screen.getByRole('button', { name: 'Chat C' }))
    await flush()

    expect(screen.getByTestId('route').getAttribute('data-path')).toBe('/session-c')
    expect(screen.getByTestId('route').getAttribute('data-nav')).toBe('REPLACE')
    expect(sentinel()).toBe(false)
    expect(window.location.hash).toBe('#/session-c')
    expect(log.some(entry => entry.startsWith('POP:'))).toBe(false)
    const settled = [...log]
    resumeSession.mockClear()

    await swipeBack()

    expect(log).toEqual(settled)
    expect(screen.getByTestId('route').getAttribute('data-path')).toBe('/session-c')
    expect(window.location.hash).toBe('#/session-c')
    expect(resumeSession).not.toHaveBeenCalled()
    expect(sentinel()).toBe(false)
  })

  it('does not swallow a location.hash write or dismiss the dialog that wrote it', async () => {
    const resumeSession = vi.fn(async () => undefined)
    const log: string[] = []
    const escapes: string[] = []
    const onKey = (event: Event) => {
      if ((event as KeyboardEvent).key === 'Escape') {
        escapes.push('escape')
      }
    }
    window.document.addEventListener('keydown', onKey, true)

    render(
      <HashRouter useTransitions={false}>
        <HistoryProbe log={log} resumeSession={resumeSession} />
      </HashRouter>
    )
    await waitFor(() => expect(screen.getByTestId('route').getAttribute('data-path')).toBe('/session-b'))
    const dialog = window.document.createElement('div')
    dialog.setAttribute('role', 'dialog')
    dialog.setAttribute('data-state', 'open')
    window.document.body.append(dialog)

    try {
      await flush()
      expect(sentinel()).toBe(true)

      fireEvent.click(screen.getByRole('button', { name: 'Hash settings' }))
      await flush()

      expect(escapes).toEqual([])
      expect(screen.getByTestId('route').getAttribute('data-path')).toBe('/settings?tab=about')
      expect(window.location.hash).toContain('#/settings')
      expect(log.some(entry => entry.includes('/settings'))).toBe(true)
    } finally {
      window.document.removeEventListener('keydown', onKey, true)
      dialog.remove()
    }
  })

  it('keeps hash and HashRouter on /settings when replace and push happen in the same turn', async () => {
    render(
      <HashRouter useTransitions={false}>
        <SameTurnSwitch />
      </HashRouter>
    )
    await waitFor(() => expect(screen.getByTestId('route').getAttribute('data-path')).toBe('/session-b'))
    $narrowOverlayPaneIds.set(new Set(['sessions']))
    await flush()
    expect(sentinel()).toBe(true)

    fireEvent.click(screen.getByRole('button', { name: 'Same turn' }))

    const committed = window.history.state
    expect(window.location.hash).toBe('#/settings')
    expect(screen.getByTestId('route').getAttribute('data-path')).toBe('/settings')
    expect(screen.getByTestId('route').getAttribute('data-nav')).toBe('PUSH')
    expect(sentinel()).toBe(false)
    expect(committed).toEqual(expect.objectContaining({ idx: expect.any(Number) }))

    await flush()

    expect(window.location.hash).toBe('#/settings')
    expect(window.history.state).toEqual(committed)
    expect(screen.getByTestId('route').getAttribute('data-path')).toBe('/settings')
    expect(screen.getByTestId('route').getAttribute('data-nav')).toBe('PUSH')
  })

  it('forwards past a stale sentinel onto the workspace route that was pushed over it', async () => {
    const resumeSession = vi.fn(async () => undefined)
    const log: string[] = []

    render(
      <HashRouter useTransitions={false}>
        <HistoryProbe log={log} resumeSession={resumeSession} />
      </HashRouter>
    )
    await waitFor(() => expect(screen.getByTestId('route').getAttribute('data-path')).toBe('/session-b'))
    $narrowOverlayPaneIds.set(new Set(['sessions']))
    await flush()
    expect(sentinel()).toBe(true)

    fireEvent.click(screen.getByRole('button', { name: 'Open connections' }))
    await flush()

    expect(screen.getByTestId('route').getAttribute('data-path')).toBe('/connections')
    expect(window.location.hash).toBe('#/connections')

    await swipeBack()

    expect(screen.getByTestId('route').getAttribute('data-path')).toBe('/session-b')
    expect(window.location.hash).toBe('#/session-b')
    expect(sentinel()).toBe(false)

    await swipeForward()

    expect(screen.getByTestId('route').getAttribute('data-path')).toBe('/connections')
    expect(window.location.hash).toBe('#/connections')
    expect(sentinel()).toBe(false)
    expect(log.at(-1)).toBe('POP:/connections')
  })

  it('backs from a pushed workspace route onto the chat, not a stale sentinel', async () => {
    const resumeSession = vi.fn(async () => undefined)
    const log: string[] = []

    render(
      <HashRouter useTransitions={false}>
        <HistoryProbe log={log} resumeSession={resumeSession} />
      </HashRouter>
    )
    await waitFor(() => expect(screen.getByTestId('route').getAttribute('data-path')).toBe('/session-b'))
    $narrowOverlayPaneIds.set(new Set(['sessions']))
    await flush()
    expect(sentinel()).toBe(true)

    fireEvent.click(screen.getByRole('button', { name: 'Open connections' }))
    await flush()

    expect(screen.getByTestId('route').getAttribute('data-path')).toBe('/connections')
    expect(sentinel()).toBe(false)
    expect(window.location.hash).toBe('#/connections')

    await swipeBack()

    expect(screen.getByTestId('route').getAttribute('data-path')).toBe('/session-b')
    expect(window.location.hash).toBe('#/session-b')
    expect(sentinel()).toBe(false)
    expect(log.at(-1)).toBe('POP:/session-b')
  })
})
