/**
 * Real HashRouter — not a mocked navigationType. Chrome fires popstate for
 * location.hash and location.replace, and HashRouter classifies that as POP.
 * An in-app open (Questions → Open chat, the update overlay, host.navigate)
 * must land on the target and stay there. A real history.back() that would
 * open a stale chat must be put back.
 */
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { useLayoutEffect, useRef } from 'react'
import { HashRouter, useLocation, useNavigate, useNavigationType } from 'react-router'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { BackendUpdateWaitingView } from '@/app/backend-update-wait-panel'
import { appViewForPath, ROUTES_AREA, routeSessionId, SETTINGS_ROUTE } from '@/app/routes'
import { _resetAppNavigateForTests, registerAppNavigate } from '@/app/shell/router-navigate'
import { Dialog, DialogContent } from '@/components/ui/dialog'
import { registry } from '@/contrib/registry'
import { I18nProvider } from '@/i18n'
import { host } from '@/sdk'
import { $backendUpdateWait, type BackendUpdateWaitState, resetBackendUpdateWait } from '@/store/backend-update-wait'
import { $freshSessionRequest, markFreshSessionServed } from '@/store/profile'

import { useRouteResume } from './use-route-resume'

const QUESTIONS = '/questions'

function seedHistory(entries: string[]): void {
  window.history.replaceState({ idx: 0, key: 'h0', usr: null }, '', entries[0])

  for (let index = 1; index < entries.length; index += 1) {
    window.history.pushState({ idx: index, key: `h${index}`, usr: null }, '', entries[index])
  }
}

function ChatGuard({
  bridge,
  resumeSession,
  seen
}: {
  bridge: boolean
  resumeSession: ReturnType<typeof vi.fn>
  seen: string[]
}) {
  const location = useLocation()
  const navigationType = useNavigationType()
  const navigate = useNavigate()
  const activeSessionIdRef = useRef<null | string>('runtime-b')
  const creatingSessionRef = useRef(false)
  const runtimeIdByStoredSessionIdRef = useRef(new Map([['session-b', 'runtime-b']]))
  const selectedStoredSessionIdRef = useRef<null | string>('session-b')

  useLayoutEffect(() => {
    if (!bridge) {
      return
    }

    return registerAppNavigate((to, options) => {
      void navigate(to, options)
    })
  }, [bridge, navigate])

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

  const entry = `${navigationType}:${location.pathname}${location.search}`

  if (seen.at(-1) !== entry) {
    seen.push(entry)
  }

  return <div data-nav={navigationType} data-path={`${location.pathname}${location.search}`} data-testid="route" />
}

function routeEl(): HTMLElement {
  return screen.getByTestId('route')
}

function path(): string | null {
  return routeEl().getAttribute('data-path')
}

async function flushBack(): Promise<void> {
  await act(async () => {
    window.history.back()
    await new Promise(resolve => setTimeout(resolve, 20))
  })
}

describe('HashRouter back swipe vs in-app open', () => {
  const seen: string[] = []
  let disposeRoute: (() => void) | null = null
  let resumeSession: ReturnType<typeof vi.fn>

  beforeEach(() => {
    seen.length = 0
    resumeSession = vi.fn(async () => undefined)
    window.document.documentElement.dataset.hermesDesktopHost = 'browser'
    disposeRoute = registry.register({
      area: ROUTES_AREA,
      data: { path: QUESTIONS },
      id: 'hash-router-questions',
      render: () => null
    })
    resetBackendUpdateWait()
  })

  afterEach(() => {
    cleanup()
    disposeRoute?.()
    disposeRoute = null
    delete window.document.documentElement.dataset.hermesDesktopHost
    _resetAppNavigateForTests()
    window.history.replaceState(null, '', '/#/')
    resetBackendUpdateWait()
  })

  function renderGuard(bridge = true, hash = '#/session-b') {
    seedHistory([hash])

    return render(
      <HashRouter useTransitions={false}>
        <ChatGuard bridge={bridge} resumeSession={resumeSession} seen={seen} />
      </HashRouter>
    )
  }

  async function openStays(open: () => void | Promise<void>, target: string) {
    renderGuard()
    await waitFor(() => expect(path()).toBe('/session-b'))
    resumeSession.mockClear()
    seen.length = 0

    await act(async () => {
      await open()
    })

    await waitFor(() => expect(path()).toBe(target))
    expect(routeEl().getAttribute('data-nav')).toBe('REPLACE')
    expect(window.history.state).toEqual(expect.objectContaining({ idx: expect.any(Number) }))
    expect(resumeSession).toHaveBeenCalledWith(target.slice(1), true)
    expect(path()).toBe(target)
  }

  it('keeps host.navigate on the target chat', async () => {
    await openStays(() => host.navigate('/session-nav'), '/session-nav')
  })

  it('keeps Questions → Open chat (host.openSession) on the target chat', async () => {
    await openStays(() => host.openSession('session-questions'), '/session-questions')
  })

  it('keeps a new chat open instead of restoring the previous chat', async () => {
    renderGuard()
    await waitFor(() => expect(path()).toBe('/session-b'))
    resumeSession.mockClear()

    let pending: Promise<void> = Promise.resolve()
    await act(async () => {
      pending = host.newChat()
    })

    await waitFor(() => expect(path()).toBe('/'))
    expect(routeEl().getAttribute('data-nav')).toBe('REPLACE')
    expect(path()).toBe('/')
    markFreshSessionServed($freshSessionRequest.get())
    await pending
  })

  it('keeps the update overlay Open chat on the target chat', async () => {
    seedHistory(['#/session-b'])
    const wait: BackendUpdateWaitState = {
      ...$backendUpdateWait.get(),
      activeWork: [{ kind: 'chat', session_id: 'session-panel', title: 'Waiting chat' }]
    }

    render(
      <HashRouter useTransitions={false}>
        <I18nProvider>
          <ChatGuard bridge resumeSession={resumeSession} seen={seen} />
          <Dialog open>
            <DialogContent>
              <BackendUpdateWaitingView
                onCancel={() => undefined}
                onContinueInBackground={() => undefined}
                onForce={() => undefined}
                wait={wait}
              />
            </DialogContent>
          </Dialog>
        </I18nProvider>
      </HashRouter>
    )
    await waitFor(() => expect(path()).toBe('/session-b'))
    resumeSession.mockClear()

    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: 'Open chat' }))
    })

    await waitFor(() => expect(path()).toBe('/session-panel'))
    expect(routeEl().getAttribute('data-nav')).toBe('REPLACE')
    expect(resumeSession).toHaveBeenCalledWith('session-panel', true)
    expect(path()).toBe('/session-panel')
  })

  it('does not undo a hash write made before the router navigate is mounted', async () => {
    renderGuard(false)
    await waitFor(() => expect(path()).toBe('/session-b'))
    resumeSession.mockClear()

    await act(async () => {
      host.navigate('/session-fallback')
      window.dispatchEvent(new PopStateEvent('popstate', { state: window.history.state }))
    })

    await waitFor(() => expect(path()).toBe('/session-fallback'))
    expect(resumeSession).toHaveBeenCalledWith('session-fallback', true)
    expect(path()).toBe('/session-fallback')
  })

  it('restores the current chat when history.back() pops a stale chat', async () => {
    seedHistory(['#/session-a', '#/session-b'])
    render(
      <HashRouter useTransitions={false}>
        <ChatGuard bridge resumeSession={resumeSession} seen={seen} />
      </HashRouter>
    )
    await waitFor(() => expect(path()).toBe('/session-b'))
    resumeSession.mockClear()
    seen.length = 0

    await flushBack()

    await waitFor(() => expect(seen.some(entry => entry.startsWith('POP:/session-a'))).toBe(true))
    await waitFor(() => expect(path()).toBe('/session-b'))
    expect(resumeSession).not.toHaveBeenCalledWith('session-a', expect.anything())
  })

  it.each([SETTINGS_ROUTE, QUESTIONS])(
    'history.back() from %s returns to the current chat, not a stale one',
    async page => {
      seedHistory(['#/session-a', '#/session-b'])
      let go: (to: string) => void = () => undefined

      function PageJump() {
        const navigate = useNavigate()
        go = to => {
          void navigate(to)
        }

        return null
      }

      render(
        <HashRouter useTransitions={false}>
          <ChatGuard bridge resumeSession={resumeSession} seen={seen} />
          <PageJump />
        </HashRouter>
      )
      await waitFor(() => expect(path()).toBe('/session-b'))

      await act(async () => {
        go(page)
      })
      await waitFor(() => expect(path()).toBe(page))
      resumeSession.mockClear()
      seen.length = 0

      await flushBack()

      await waitFor(() => expect(path()).toBe('/session-b'))
      expect(seen.some(entry => entry.startsWith('POP:/session-a'))).toBe(false)
      expect(resumeSession).not.toHaveBeenCalledWith('session-a', expect.anything())
    }
  )
})
