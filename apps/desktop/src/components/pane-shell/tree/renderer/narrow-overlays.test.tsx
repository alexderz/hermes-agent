import { act, cleanup, fireEvent, render, screen } from '@testing-library/react'
import type { ReactNode } from 'react'
import { afterEach, beforeAll, beforeEach, describe, expect, it, onTestFinished, vi } from 'vitest'

import { PANE_TOGGLE_REVEAL_EVENT } from '@/components/pane-shell'
import { $narrowOverlayPaneIds } from '@/components/pane-shell/narrow-overlay-state'
import { DropdownMenu, DropdownMenuContent, DropdownMenuItem, DropdownMenuTrigger } from '@/components/ui/dropdown-menu'
import { registry } from '@/contrib/registry'
import type { HermesConnection } from '@/global'
import { handleApprovalKey } from '@/lib/keybinds/approval-keys'
import { setEdgeHoverReveal } from '@/store/edge-hover-reveal'
import { $chatOnboardingSolo } from '@/store/onboarding-intro'
import { $paneStates, setPaneWidthOverride } from '@/store/panes'
import { $narrowPreviewSheetBridge } from '@/store/preview-shell'
import { $connection } from '@/store/session'
import { _resetUserSessionOpenForTests, noteUserSessionOpen } from '@/store/session-open-intent'
import { $shellChoice } from '@/store/shell-variant'
import { stubMenuDomApis, stubResizeObserver } from '@/test/jsdom'

import { findGroupOfPane, group, split } from '../model'
import { toggleTreePane } from '../pane-toggle'
import {
  $collapsedTreeSides,
  $hiddenTreePanes,
  $layoutTree,
  $narrowViewport,
  declareDefaultTree,
  revealTreePane
} from '../store'

import { KeepAlivePanes } from './keep-alive-panes'
import {
  HOVER_LEAVE_CLOSE_MS,
  isSessionsDrawer,
  NarrowOverlays,
  narrowOverlayWidth,
  previewSheetSizing,
  revealsOnHover,
  showsNarrowSheetDismiss
} from './narrow-overlays'

// Ground truth for "the Bots tab is still visible when the sessions sidebar
// collapses on a narrow window". A collapsible pane DOCKED into the sessions
// zone (SESSIONS | BOTS) must leave the grid with the zone, and the narrow
// edge overlay must mirror the zone's tab strip so the docked pane stays
// reachable — not just the zone's first pane.

beforeAll(() => {
  stubResizeObserver()
})

const disposers: (() => void)[] = []

const registerPane = (id: string, title: string, data: Record<string, unknown>, body: ReactNode) => {
  disposers.push(
    registry.register({
      area: 'panes',
      data,
      id,
      render: () => <div data-testid={`${id}-body`}>{body}</div>,
      title
    })
  )
}

beforeEach(() => {
  window.localStorage.clear()
  setEdgeHoverReveal(false)
  $hiddenTreePanes.set(new Set())

  registerPane(
    'sessions',
    'sessions',
    { collapsible: true, placement: 'left', width: '237px', revealAliases: ['chat-sidebar'] },
    'session rows'
  )
  registerPane('bots', 'Bots', { collapsible: true, placement: 'left', width: '260px' }, 'bot roster')
  registerPane('workspace', 'workspace', { placement: 'main', uncloseable: true }, 'chat')

  declareDefaultTree(split('row', [group(['sessions', 'bots']), group(['workspace'])]))
  $narrowViewport.set(true)
})

afterEach(() => {
  cleanup()
  setEdgeHoverReveal(false)
  $narrowViewport.set(false)
  $layoutTree.set(null)
  $connection.set(null)
  vi.useRealTimers()
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
  delete window.document.documentElement.dataset.hermesDesktopHost
  delete (window as unknown as { hermesDesktop?: unknown }).hermesDesktop
  disposers.splice(0).forEach(dispose => dispose())
})

const revealPane = (id: string) => {
  act(() => {
    window.dispatchEvent(new CustomEvent(PANE_TOGGLE_REVEAL_EVENT, { detail: { id, mode: 'open' } }))
  })
}

const overlayTab = (paneId: string) =>
  globalThis.document.querySelector<HTMLElement>(`[data-narrow-overlay-tab="${paneId}"]`)

it('reveals a pane unhidden by the same user action before React rerenders', () => {
  $hiddenTreePanes.set(new Set(['sessions']))
  render(<NarrowOverlays />)
  act(() => {
    $hiddenTreePanes.set(new Set())
    window.dispatchEvent(new CustomEvent(PANE_TOGGLE_REVEAL_EVENT, { detail: { id: 'sessions', mode: 'open' } }))
  })
  expect(globalThis.document.querySelector('[data-narrow-overlay="sessions"]')).not.toBeNull()
})

// The page the browser-hosted Desktop serves (its bridge writes this marker).
const asBrowserHost = () => {
  window.document.documentElement.dataset.hermesDesktopHost = 'browser'
}

// Native Desktop: the Electron preload's bridge exists and no browser marker is set.
const asNativeDesktop = () => {
  ;(window as unknown as { hermesDesktop?: unknown }).hermesDesktop = {}
}

it('dismisses a Radix menu before its drawer and leaves the next Back to history', () => {
  asBrowserHost()
  stubMenuDomApis()
  const watchers = new Set<FakeCloseWatcher>()
  class FakeCloseWatcher {
    onclose: (() => void) | null = null
    destroy = () => watchers.delete(this)

    constructor() {
      watchers.add(this)
    }
  }

  const requestClose = () => {
    const [watcher] = watchers

    if (!watcher) {
      return false
    }

    act(() => {
      watcher.destroy() // A native CloseWatcher is spent before its close event fires.
      watcher.onclose?.()
    })

    return true
  }

  vi.stubGlobal('CloseWatcher', FakeCloseWatcher)
  registerPane(
    'files',
    'files',
    { collapsible: true, placement: 'right' },
    <DropdownMenu>
      <DropdownMenuTrigger>File actions</DropdownMenuTrigger>
      <DropdownMenuContent>
        <DropdownMenuItem>Rename</DropdownMenuItem>
      </DropdownMenuContent>
    </DropdownMenu>
  )
  $layoutTree.set(split('row', [group(['sessions']), group(['workspace']), group(['files'])]))
  const { queryByTestId } = render(<NarrowOverlays />)
  expect(watchers.size).toBe(0)

  revealPane('files')
  fireEvent.pointerDown(screen.getByRole('button', { name: 'File actions' }), { button: 0, ctrlKey: false })
  expect(screen.getByRole('menu')).toBeTruthy()
  const [firstWatcher] = watchers

  expect(requestClose()).toBe(true)
  expect(queryByTestId('files-body')).not.toBeNull()
  expect(screen.queryByRole('menu')).toBeNull()
  expect(watchers.size).toBe(1)
  expect(watchers.has(firstWatcher)).toBe(false)

  expect(requestClose()).toBe(true)
  expect(queryByTestId('files-body')).toBeNull()
  expect(requestClose()).toBe(false)

  revealPane('sessions')
  expect(requestClose()).toBe(true)
  expect(queryByTestId('sessions-body')).toBeNull()

  revealPane('sessions')
  act(() => {
    window.dispatchEvent(new CustomEvent(PANE_TOGGLE_REVEAL_EVENT, { detail: { id: 'sessions', mode: 'close' } }))
  })
  expect(watchers.size).toBe(0)
})

it('closes the drawer on Back without answering an approval waiting behind it', () => {
  asBrowserHost()
  const watcher = { onclose: null as (() => void) | null, destroy: vi.fn() }
  vi.stubGlobal(
    'CloseWatcher',
    class {
      constructor() {
        return watcher
      }
    }
  )
  // The app's shortcut listener sees every key before the drawer does.
  const onKeyDown = (event: KeyboardEvent) => void handleApprovalKey(event)
  window.addEventListener('keydown', onKeyDown, true)
  onTestFinished(() => window.removeEventListener('keydown', onKeyDown, true))
  const deny = vi.fn()

  const { queryByTestId } = render(
    <>
      <div data-approval-stack="">
        <div data-stack-active="true">
          <button data-approval-deny="" onClick={deny}>
            Deny
          </button>
        </div>
      </div>
      <NarrowOverlays />
    </>
  )

  revealPane('sessions')
  act(() => watcher.onclose?.())
  expect(deny).not.toHaveBeenCalled()
  expect(queryByTestId('sessions-body')).toBeNull()

  // The card is live: Escape with nothing open still denies it.
  fireEvent.keyDown(window.document.body, { key: 'Escape' })
  expect(deny).toHaveBeenCalledTimes(1)
})

describe('narrow overlay in native Desktop', () => {
  // A narrow native window keeps main's overlay: no full-window backdrop, so a
  // click outside a pinned overlay reaches the app under it and the overlay
  // stays open until Escape, the toggle or the edge hover closes it.
  it('puts no outside-click backdrop over the app and keeps a pinned overlay open', () => {
    asNativeDesktop()
    // Classic's native overlay; the redesign draws a sheet with a scrim on every host (below).
    $shellChoice.set(false)
    onTestFinished(() => $shellChoice.set(null))
    declareDefaultTree(split('row', [group(['sessions', 'bots']), group(['workspace'])]))
    $narrowViewport.set(true)
    render(<NarrowOverlays />)
    revealPane('sessions')

    expect(globalThis.document.querySelector('[data-narrow-overlay-backdrop]')).toBeNull()
    expect(globalThis.document.querySelector('[data-narrow-overlay="sessions"]')).not.toBeNull()
  })

  // Closing the sessions sidebar (⌘B's setter in a narrow window) closes the
  // overlay only when it shows that pane, as on main; a zone mate it shows
  // instead (Bots) stays open.
  it('closes only the named pane, not the zone mate the overlay shows', () => {
    asNativeDesktop()
    const { queryByTestId } = render(<NarrowOverlays />)
    revealPane('bots')
    void act(() =>
      window.dispatchEvent(new CustomEvent(PANE_TOGGLE_REVEAL_EVENT, { detail: { id: 'chat-sidebar', mode: 'close' } }))
    )
    expect(queryByTestId('bots-body')).toBeTruthy()

    void act(() =>
      window.dispatchEvent(new CustomEvent(PANE_TOGGLE_REVEAL_EVENT, { detail: { id: 'bots', mode: 'close' } }))
    )
    expect(queryByTestId('bots-body')).toBeNull()
  })
})

describe('edge hover reveal setting', () => {
  const edgeStrip = (side: 'left' | 'right') =>
    globalThis.document.querySelector<HTMLElement>(`[data-narrow-overlay-edge="${side}"]`)
  const overlay = (paneId: string) =>
    globalThis.document.querySelector<HTMLElement>(`[data-narrow-overlay="${paneId}"]`)

  const renderWithBothEdges = () => {
    registerPane('files', 'files', { collapsible: true, placement: 'right', width: '260px' }, 'files')
    $layoutTree.set(split('row', [group(['sessions']), group(['workspace']), group(['files'])]))
    render(<NarrowOverlays />)
  }

  it('keeps the edge-hover reveal off by default for both sidebars', () => {
    renderWithBothEdges()

    expect(edgeStrip('left')).toBeNull()
    expect(edgeStrip('right')).toBeNull()
    expect(overlay('sessions')).toBeNull()
    expect(overlay('files')).toBeNull()
  })

  it('reveals both sidebars on edge hover when the setting is on', () => {
    setEdgeHoverReveal(true)
    renderWithBothEdges()

    expect(edgeStrip('left')).not.toBeNull()
    expect(edgeStrip('right')).not.toBeNull()

    fireEvent.mouseEnter(edgeStrip('left')!)
    expect(overlay('sessions')).not.toBeNull()

    fireEvent.mouseEnter(edgeStrip('right')!)
    expect(overlay('files')).not.toBeNull()
  })

  it('suppresses both edge strips when the setting is off and still honors explicit reveals', () => {
    setEdgeHoverReveal(false)
    renderWithBothEdges()

    expect(edgeStrip('left')).toBeNull()
    expect(edgeStrip('right')).toBeNull()
    expect(overlay('sessions')).toBeNull()

    revealPane('sessions')
    expect(overlay('sessions')).not.toBeNull()
    revealPane('files')
    expect(overlay('files')).not.toBeNull()
  })

  it('offers no edge reveal on a touchscreen in the redesign regardless of the setting', () => {
    expect(revealsOnHover(true, true, true)).toBe(false)
    expect(revealsOnHover(true, true, false)).toBe(false)
    expect(revealsOnHover(false, true, true)).toBe(true)
    expect(revealsOnHover(true, false, false)).toBe(false)
  })
})

describe('narrow overlay of a stacked zone', () => {
  it('dismisses an outside tap while preserving inside controls and cancelled gestures', () => {
    asBrowserHost()
    render(<NarrowOverlays />)
    revealPane('sessions')
    fireEvent.pointerDown(overlayTab('bots')!, { button: 0 })
    expect(overlayTab('bots')?.getAttribute('aria-selected')).toBe('true')

    const backdrop = globalThis.document.querySelector<HTMLElement>('[data-narrow-overlay-backdrop]')!
    expect(backdrop).not.toBeNull()
    fireEvent.pointerDown(backdrop, { pointerId: 1, button: 0, clientX: 300, clientY: 200 })
    fireEvent.pointerCancel(backdrop, { pointerId: 1 })
    fireEvent.pointerUp(backdrop, { pointerId: 1, button: 0, clientX: 300, clientY: 200 })
    expect(overlayTab('bots')).not.toBeNull()

    fireEvent.pointerDown(backdrop, { pointerId: 2, button: 0, clientX: 300, clientY: 200 })
    fireEvent.pointerUp(backdrop, { pointerId: 2, button: 0, clientX: 300, clientY: 200 })
    expect(globalThis.document.querySelector('[data-narrow-overlay]')).toBeNull()
    expect($narrowOverlayPaneIds.get().size).toBe(0)
  })

  it('closes the visible zone mate through the sessions sidebar alias', () => {
    asBrowserHost()
    const { queryByTestId } = render(<NarrowOverlays />)
    revealPane('bots')
    expect(queryByTestId('bots-body')).toBeTruthy()
    void act(() =>
      window.dispatchEvent(new CustomEvent(PANE_TOGGLE_REVEAL_EVENT, { detail: { id: 'chat-sidebar', mode: 'close' } }))
    )
    expect(queryByTestId('bots-body')).toBeNull()
    expect($narrowOverlayPaneIds.get().size).toBe(0)
  })
  it('publishes visible zone mates and clears them when Escape closes the overlay', () => {
    const view = render(<NarrowOverlays />)
    expect($narrowOverlayPaneIds.get().size).toBe(0)
    revealPane('sessions')
    expect([...$narrowOverlayPaneIds.get()]).toEqual(expect.arrayContaining(['sessions', 'bots', 'chat-sidebar']))
    fireEvent.keyDown(window, { key: 'Escape' })
    expect($narrowOverlayPaneIds.get().size).toBe(0)
    revealPane('bots')
    view.unmount()
    expect($narrowOverlayPaneIds.get().size).toBe(0)
  })

  it('reserves the browser touch titlebar above overlay tabs', () => {
    window.document.documentElement.dataset.hermesDesktopHost = 'browser'
    // Classic's pointer band is the compact one; the redesign's 60px band already fits touch.
    $shellChoice.set(false)
    onTestFinished(() => $shellChoice.set(null))
    // The shell flip re-homes the layout; declare the zone again for the classic shell.
    declareDefaultTree(split('row', [group(['sessions', 'bots']), group(['workspace'])]))

    const overlayInset = (touch: boolean) => {
      vi.stubGlobal(
        'matchMedia',
        vi.fn().mockReturnValue({ matches: touch, addEventListener: vi.fn(), removeEventListener: vi.fn() })
      )
      $narrowViewport.set(true)
      const { container, unmount } = render(<NarrowOverlays />)
      revealPane('sessions')
      const inset = parseFloat(container.querySelector<HTMLElement>('[data-narrow-overlay]')!.style.paddingTop)
      unmount()

      return inset
    }

    // The touch titlebar is taller than the pointer one; the tabs clear it.
    expect(overlayInset(true)).toBeGreaterThan(overlayInset(false))
  })
  it('mirrors the zone tab strip so every stacked collapsible stays reachable', () => {
    const { getByTestId, queryByTestId } = render(<NarrowOverlays />)

    revealPane('sessions')

    // Both zone-mates surface as tabs; the revealed pane's body is on screen.
    expect(overlayTab('sessions')).toBeTruthy()
    expect(overlayTab('bots')).toBeTruthy()
    expect(getByTestId('sessions-body')).toBeTruthy()
    expect(queryByTestId('bots-body')).toBeNull()

    // Clicking the BOTS tab swaps the overlay to the docked pane.
    fireEvent.pointerDown(overlayTab('bots')!, { button: 0 })
    expect(getByTestId('bots-body')).toBeTruthy()
    expect(queryByTestId('sessions-body')).toBeNull()
  })

  it('focuses zone tabs without switching until keyboard activation and retains tab focus', () => {
    const { getByTestId, queryByTestId } = render(<NarrowOverlays />)
    revealPane('sessions')
    const sessions = overlayTab('sessions')!
    const bots = overlayTab('bots')!
    act(() => sessions.focus())

    expect(sessions.tabIndex).toBe(0)
    expect(bots.tabIndex).toBe(-1)
    fireEvent.keyDown(sessions, { key: 'ArrowRight' })
    expect(globalThis.document.activeElement).toBe(bots)
    expect(getByTestId('sessions-body')).toBeTruthy()
    expect(queryByTestId('bots-body')).toBeNull()
    fireEvent.keyDown(bots, { key: 'Enter' })
    expect(getByTestId('bots-body')).toBeTruthy()
    expect(queryByTestId('sessions-body')).toBeNull()
    expect(globalThis.document.activeElement).toBe(overlayTab('bots'))
  })

  it('keeps the stripless form for a zone with a single collapsible', () => {
    // Direct set: declareDefaultTree only ADOPTS into an existing tree — it
    // would keep the beforeEach zone (with bots) instead of replacing it.
    $layoutTree.set(split('row', [group(['sessions']), group(['workspace'])]))

    const { getByTestId } = render(<NarrowOverlays />)

    revealPane('sessions')

    expect(getByTestId('sessions-body')).toBeTruthy()
    expect(overlayTab('sessions')).toBeNull()
  })

  it('pads the overlay below the native window controls on macOS', () => {
    // Classic shell: the SESSIONS tab strip must stay below the 34px native traffic-light band (#110033).
    $shellChoice.set(false)
    onTestFinished(() => $shellChoice.set(null))
    declareDefaultTree(split('row', [group(['sessions', 'bots']), group(['workspace'])]))
    $narrowViewport.set(true)
    Object.defineProperty(window, 'hermesDesktop', { configurable: true, value: {} })
    $connection.set({ windowButtonPosition: { x: 24, y: 0 } } as never)
    vi.spyOn(HTMLElement.prototype, 'getBoundingClientRect').mockReturnValue({
      bottom: 800,
      height: 800,
      left: 0,
      right: 237,
      toJSON: () => ({}),
      top: 0,
      width: 237,
      x: 0,
      y: 0
    } as DOMRect)

    render(<NarrowOverlays />)
    revealPane('sessions')

    // Controls rect = { x: 0, y: 0, width: 24 + 58, height: 34 }. The redesign's sheet starts under
    // its whole 60px band (where Electron seats the lights), past the controls' overlap.
    const overlay = globalThis.document.querySelector<HTMLElement>('[data-narrow-overlay="sessions"]')
    expect(parseFloat(overlay!.style.paddingTop)).toBeGreaterThanOrEqual(34)
    // The reserved band stays a window-drag target, as in a docked TreeGroup.
    const dragSpacer = overlay?.querySelector<HTMLElement>('[aria-hidden="true"]')
    expect(dragSpacer).not.toBeNull()
    expect(dragSpacer?.style.height).toBe('34px')
  })

  it('honors the user drag width, not the declared width, when the zone collapsed', () => {
    // The sash writes a widthOverride per shown pane of the zone; the overlay
    // must size from the same resolution the docked zone uses (fixedTrackSize
    // = declared max() refined by overrides), not from data.width alone.
    // jsdom's CSSOM drops the min() wrapper from style.width, so the rendered
    // width is unobservable here — assert the overlay's own resolution
    // (narrowOverlayWidth, the pure helper the component styles from) against
    // the live tree + store the mounted overlay saw.
    setPaneWidthOverride('sessions', 170)
    setPaneWidthOverride('bots', 170)

    const { container } = render(<NarrowOverlays />)

    revealPane('bots')

    const overlay = container.querySelector<HTMLElement>('[data-narrow-overlay]')
    expect(overlay).toBeTruthy()

    const tree = $layoutTree.get()!
    const bots = registry.getArea('panes').find(p => p.id === 'bots')!

    const width = narrowOverlayWidth(
      {
        paneFor: id => registry.getArea('panes').find(p => p.id === id),
        paneGone: () => false,
        overrides: $paneStates.get()
      },
      tree,
      bots
    )

    // The user dragged the zone to 170px; the declared 260px must lose.
    expect(width).toBe('170px')
    expect(width).not.toBe('260px')

    // And the seamless fallback: without a tree the declared width still
    // sizes the overlay.
    expect(narrowOverlayWidth({ paneFor: () => undefined, paneGone: () => false, overrides: {} }, null, bots)).toBe(
      '260px'
    )
  })
})

describe('explicit pane reveal', () => {
  it('opens the narrow drawer, fronts the pane tab, and a second call is a no-op', () => {
    asNativeDesktop()
    registerPane('files', 'Files', { collapsible: true, placement: 'right', narrowRevealWhenHidden: true }, 'file tree')
    registerPane('review', 'Review', { collapsible: true, placement: 'right' }, 'review body')
    $layoutTree.set(
      split(
        'row',
        [
          group(['sessions', 'bots'], { id: 'nav' }),
          group(['workspace'], { id: 'main' }),
          group(['files', 'review'], { id: 'tools' })
        ],
        [1, 5, 2]
      )
    )
    $collapsedTreeSides.set(new Set(['right']))

    render(<NarrowOverlays />)
    const overlay = () => globalThis.document.querySelector('[data-narrow-overlay="files"]')

    expect(overlay()).toBeNull()

    act(() => revealTreePane('files'))

    expect(overlay()).not.toBeNull()
    expect(screen.getByText('file tree')).toBeTruthy()
    expect(overlayTab('files')?.getAttribute('aria-selected')).toBe('true')
    expect($collapsedTreeSides.get().has('right')).toBe(false)

    const tree = $layoutTree.get()

    act(() => revealTreePane('files'))

    expect(globalThis.document.querySelectorAll('[data-narrow-overlay="files"]')).toHaveLength(1)
    expect($layoutTree.get()).toBe(tree)
    expect(screen.getByText('file tree')).toBeTruthy()
  })

  it('leaves a wide viewport docked: reveal fronts the tab and asks for no overlay', () => {
    asNativeDesktop()
    $narrowViewport.set(false)
    registerPane('files', 'Files', { collapsible: true, placement: 'right' }, 'file tree')
    $layoutTree.set(
      split(
        'row',
        [
          group(['sessions', 'bots'], { id: 'nav' }),
          group(['workspace'], { id: 'main' }),
          group(['files'], { id: 'tools' })
        ],
        [1, 5, 2]
      )
    )

    const listener = vi.fn()
    window.addEventListener(PANE_TOGGLE_REVEAL_EVENT, listener)

    act(() => revealTreePane('files'))

    expect(listener).not.toHaveBeenCalled()
    expect(findGroupOfPane($layoutTree.get()!, 'files')?.active).toBe('files')
    window.removeEventListener(PANE_TOGGLE_REVEAL_EVENT, listener)
  })

  it('toggles the narrow drawer open on first call, switches from a sibling, and closes on second call', () => {
    asNativeDesktop()
    registerPane(
      'files',
      'Files',
      { closeBehavior: 'dismiss', collapsible: true, narrowRevealWhenHidden: true, placement: 'right' },
      'file tree'
    )
    registerPane('review', 'Review', { collapsible: true, placement: 'right' }, 'review body')
    $layoutTree.set(
      split(
        'row',
        [
          group(['sessions', 'bots'], { id: 'nav' }),
          group(['workspace'], { id: 'main' }),
          group(['files', 'review'], { id: 'tools' })
        ],
        [1, 5, 2]
      )
    )

    render(<NarrowOverlays />)
    const overlay = (id: string) => globalThis.document.querySelector(`[data-narrow-overlay="${id}"]`)

    expect(overlay('files')).toBeNull()

    act(() => toggleTreePane('files'))
    expect(overlay('files')).not.toBeNull()

    act(() => toggleTreePane('files'))
    expect(overlay('files')).toBeNull()

    act(() => revealTreePane('review'))
    expect(overlay('review')).not.toBeNull()

    act(() => toggleTreePane('files'))
    expect(overlay('files')).not.toBeNull()

    act(() => toggleTreePane('files'))
    expect(overlay('files')).toBeNull()
  })

  it('toggles a wide docked pane closed when visible and reopens it on the next call', () => {
    asNativeDesktop()
    $narrowViewport.set(false)
    registerPane(
      'session-questions:questions',
      'Questions',
      { closeBehavior: 'dismiss', collapsible: true, placement: 'right' },
      'questions body'
    )
    $layoutTree.set(
      split(
        'row',
        [
          group(['sessions', 'bots'], { id: 'nav' }),
          group(['workspace'], { id: 'main' }),
          group(['session-questions:questions'], { id: 'tools' })
        ],
        [1, 5, 2]
      )
    )

    expect(findGroupOfPane($layoutTree.get()!, 'session-questions:questions')).not.toBeNull()

    act(() => toggleTreePane('session-questions:questions'))
    expect(findGroupOfPane($layoutTree.get()!, 'session-questions:questions')).toBeNull()

    act(() => toggleTreePane('session-questions:questions'))
    expect(findGroupOfPane($layoutTree.get()!, 'session-questions:questions')?.active).toBe(
      'session-questions:questions'
    )
  })
})

describe('narrow overlay in the redesign', () => {
  // Below wide the redesign shows the chat sidebar as a sheet: a scrim a tap dismisses, on native
  // Desktop too, the panel starting under the band, sized by its sheet token.
  it('is a sheet with a dismissing scrim on every host', () => {
    asNativeDesktop()
    render(<NarrowOverlays />)
    revealPane('sessions')

    const sheet = globalThis.document.querySelector<HTMLElement>('[data-narrow-overlay="sessions"]')
    expect(sheet?.dataset.narrowOverlaySide).toBe('left')
    expect(sheet?.style.width).toBe('var(--portal-sheet-panel-width)')
    expect(sheet?.style.paddingTop).toBe('6px')
    const scrim = globalThis.document.querySelector<HTMLElement>('[data-narrow-overlay-backdrop]')
    expect(scrim).not.toBeNull()
    fireEvent.pointerDown(scrim!, { button: 0, pointerId: 1 })
    fireEvent.pointerUp(scrim!, { button: 0, pointerId: 1 })
    expect(globalThis.document.querySelector('[data-narrow-overlay]')).toBeNull()
  })

  it('keeps a plugin pane’s declared width in its sheet, within the room a sheet may take', () => {
    registerPane('plugin:notes', 'Notes', { collapsible: true, placement: 'left', width: '420px' }, 'notes')
    $layoutTree.set(split('row', [group(['sessions']), group(['plugin:notes']), group(['workspace'])]))
    render(<NarrowOverlays />)

    revealPane('plugin:notes')
    expect(globalThis.document.querySelector<HTMLElement>('[data-narrow-overlay="plugin:notes"]')?.style.width).toBe(
      'min(420px, var(--portal-sheet-panel-max-width))'
    )

    revealPane('sessions')
    expect(globalThis.document.querySelector<HTMLElement>('[data-narrow-overlay="sessions"]')?.style.width).toBe(
      'var(--portal-sheet-panel-width)'
    )
  })

  it('closes on Escape and on an explicit close', () => {
    render(<NarrowOverlays />)
    revealPane('sessions')
    fireEvent.keyDown(window, { key: 'Escape' })
    expect(globalThis.document.querySelector('[data-narrow-overlay]')).toBeNull()

    revealPane('sessions')
    act(() => {
      window.dispatchEvent(new CustomEvent(PANE_TOGGLE_REVEAL_EVENT, { detail: { id: 'chat-sidebar', mode: 'close' } }))
    })
    expect(globalThis.document.querySelector('[data-narrow-overlay]')).toBeNull()
  })
})

// The drawer is the only way to reach the session list on a narrow viewport,
// so it must get out of the way once a chat is chosen — including the case the
// review called out: the chosen chat is already on screen (a tile, or main), so
// $activeSessionId never changes even though the person did open a session.
describe('narrow overlay and an explicit session open', () => {
  beforeEach(() => {
    _resetUserSessionOpenForTests()
  })

  afterEach(() => {
    _resetUserSessionOpenForTests()
  })

  it('still opens normally after a dismissal', () => {
    asNativeDesktop()
    const { queryByTestId } = render(<NarrowOverlays />)

    revealPane('sessions')
    act(() => noteUserSessionOpen())
    expect(queryByTestId('sessions-body')).toBeNull()

    revealPane('sessions')
    expect(queryByTestId('sessions-body')).toBeTruthy()
  })

  it('leaves a pinned Classic overlay open on session open while dismissing the Portal drawer', () => {
    asNativeDesktop()
    $shellChoice.set(false)
    onTestFinished(() => $shellChoice.set(null))
    declareDefaultTree(split('row', [group(['sessions', 'bots']), group(['workspace'])]))
    $narrowViewport.set(true)
    const { queryByTestId } = render(<NarrowOverlays />)

    revealPane('sessions')
    expect(queryByTestId('sessions-body')).toBeTruthy()

    act(() => noteUserSessionOpen())
    expect(queryByTestId('sessions-body')).toBeTruthy()
  })

  it('does not dismiss an already-revealed drawer when subscribing after a prior session open', () => {
    asNativeDesktop()
    noteUserSessionOpen()
    $shellChoice.set(false)
    onTestFinished(() => $shellChoice.set(null))
    declareDefaultTree(split('row', [group(['sessions', 'bots']), group(['workspace'])]))
    $narrowViewport.set(true)
    const { queryByTestId } = render(<NarrowOverlays />)

    // Reveal while Classic is active, then switch to Portal so the Portal listener effect subscribes
    // while `reveal` is already non-null and `$userSessionOpenRevision` is already > launch.
    revealPane('sessions')
    expect(queryByTestId('sessions-body')).toBeTruthy()

    act(() => {
      $shellChoice.set(true)
      $narrowViewport.set(true)
      $layoutTree.set(split('row', [group(['sessions', 'bots']), group(['workspace'])]))
    })

    expect(queryByTestId('sessions-body')).toBeTruthy()
  })
})

// A revealed sheet spans the full viewport height, including the top-right corner the Windows/
// Linux renderer-drawn - □ × cluster occupies. That cluster is a live DOM target: a drag spacer
// here would make the OS swallow its hover/press before the page ever sees it.
describe('narrow overlay window-controls drag spacer', () => {
  const VIEWPORT = { bottom: 768, height: 768, left: 0, right: 1024, top: 0, width: 1024, x: 0, y: 0 } as DOMRect

  function revealWithSpacer() {
    vi.spyOn(HTMLElement.prototype, 'getBoundingClientRect').mockImplementation(() => VIEWPORT)
    render(<NarrowOverlays />)
    revealPane('sessions')

    return globalThis.document.querySelector<HTMLElement>('[data-narrow-overlay="sessions"]')!
  }

  it('keeps the renderer-drawn cluster free of a drag spacer', () => {
    asNativeDesktop()
    $connection.set({
      customWindowControls: true,
      isFullscreen: false,
      nativeChrome: { end: 144, start: 0, top: 34 },
      nativeOverlayWidth: 144,
      windowButtonPosition: null
    } as unknown as HermesConnection)

    const overlay = revealWithSpacer()

    expect(overlay.querySelector('[data-window-controls-drag]')).toBeNull()
  })

  it('keeps the drag spacer under native macOS traffic lights', () => {
    asNativeDesktop()
    $connection.set({
      customWindowControls: false,
      isFullscreen: false,
      nativeChrome: null,
      nativeOverlayWidth: 0,
      windowButtonPosition: { x: 11, y: 23 }
    } as unknown as HermesConnection)

    const overlay = revealWithSpacer()

    expect(overlay.querySelector('[data-window-controls-drag]')).not.toBeNull()
  })
})

describe('narrow overlay hover-leave close grace delay', () => {
  beforeEach(() => {
    vi.useFakeTimers()
    setEdgeHoverReveal(true)
    _resetUserSessionOpenForTests()
  })

  afterEach(() => {
    $chatOnboardingSolo.set(false)
    _resetUserSessionOpenForTests()
    vi.useRealTimers()
  })

  const leftEdgeStrip = () => globalThis.document.querySelector<HTMLElement>('.absolute.inset-y-0.z-30.left-0')!
  const sessionsOverlay = () => globalThis.document.querySelector<HTMLElement>('[data-narrow-overlay="sessions"]')

  it('keeps an unpinned hover-revealed overlay open until HOVER_LEAVE_CLOSE_MS elapses', () => {
    render(<NarrowOverlays />)

    fireEvent.mouseEnter(leftEdgeStrip())
    const overlay = sessionsOverlay()
    expect(overlay).not.toBeNull()

    fireEvent.mouseLeave(overlay!, { relatedTarget: globalThis.document.body })
    expect(sessionsOverlay()).not.toBeNull()

    act(() => {
      vi.advanceTimersByTime(HOVER_LEAVE_CLOSE_MS - 1)
    })
    expect(sessionsOverlay()).not.toBeNull()

    act(() => {
      vi.advanceTimersByTime(1)
    })
    expect(sessionsOverlay()).toBeNull()
  })

  it('cancels the close timer when re-entering [data-narrow-overlay] before HOVER_LEAVE_CLOSE_MS', () => {
    render(<NarrowOverlays />)

    fireEvent.mouseEnter(leftEdgeStrip())
    const overlay = sessionsOverlay()!

    fireEvent.mouseLeave(overlay, { relatedTarget: globalThis.document.body })
    act(() => {
      vi.advanceTimersByTime(HOVER_LEAVE_CLOSE_MS - 1)
    })
    expect(sessionsOverlay()).not.toBeNull()

    fireEvent.mouseEnter(overlay)
    act(() => {
      vi.advanceTimersByTime(HOVER_LEAVE_CLOSE_MS * 2)
    })
    expect(sessionsOverlay()).not.toBeNull()

    // A later leave still honors the full grace delay.
    fireEvent.mouseLeave(overlay, { relatedTarget: globalThis.document.body })
    act(() => {
      vi.advanceTimersByTime(HOVER_LEAVE_CLOSE_MS - 1)
    })
    expect(sessionsOverlay()).not.toBeNull()
    act(() => {
      vi.advanceTimersByTime(1)
    })
    expect(sessionsOverlay()).toBeNull()
  })

  it('keeps a keep-alive overlay open when crossing boundaries or re-entering [data-pane-overlay]', () => {
    registerPane(
      'live-sidebar',
      'Live Sidebar',
      { collapsible: true, lifecycleKeepAlive: true, placement: 'right', width: '240px' },
      'live sidebar body'
    )
    $layoutTree.set(split('row', [group(['workspace']), group(['live-sidebar'])]))

    render(
      <KeepAlivePanes>
        <NarrowOverlays />
      </KeepAlivePanes>
    )

    const rightEdgeStrip = globalThis.document.querySelector<HTMLElement>('.absolute.inset-y-0.z-30.right-0')!
    fireEvent.mouseEnter(rightEdgeStrip)

    const chrome = globalThis.document.querySelector<HTMLElement>('[data-narrow-overlay="live-sidebar"]')!
    const guestOverlay = globalThis.document.querySelector<HTMLElement>('[data-pane-overlay]')!
    expect(chrome).not.toBeNull()
    expect(guestOverlay).not.toBeNull()

    // The keep-alive body over a narrow sheet is position: fixed so its anchor
    // shares the fixed overlay's containing block. An absolute host in the
    // layout tree cannot resolve the sheet slot's anchor() (CSS Anchor
    // Positioning rejects an anchor whose containing-block chain crosses a
    // fixed ancestor), collapsing the host to content size at the tree corner
    // and leaving the drawer body blank.
    expect(guestOverlay.classList.contains('fixed')).toBe(true)
    expect(guestOverlay.classList.contains('absolute')).toBe(false)
    expect(guestOverlay.classList.contains('overflow-auto')).toBe(true)
    // The sheet paints at the portal sheet layer (45), so the body must outrank it.
    expect(guestOverlay.style.zIndex).toBe('calc(var(--portal-layer-sheet, 40) + 1)')

    // Crossing between the overlay chrome and the sibling keep-alive guest never dismisses.
    fireEvent.mouseLeave(chrome, { relatedTarget: guestOverlay })
    act(() => {
      vi.advanceTimersByTime(HOVER_LEAVE_CLOSE_MS * 2)
    })
    expect(globalThis.document.querySelector('[data-narrow-overlay="live-sidebar"]')).not.toBeNull()

    fireEvent.mouseLeave(guestOverlay, { relatedTarget: chrome })
    act(() => {
      vi.advanceTimersByTime(HOVER_LEAVE_CLOSE_MS * 2)
    })
    expect(globalThis.document.querySelector('[data-narrow-overlay="live-sidebar"]')).not.toBeNull()

    // Leaving the keep-alive guest and re-entering it before HOVER_LEAVE_CLOSE_MS cancels dismissal.
    fireEvent.mouseLeave(guestOverlay, { relatedTarget: globalThis.document.body })
    act(() => {
      vi.advanceTimersByTime(HOVER_LEAVE_CLOSE_MS - 1)
    })
    expect(globalThis.document.querySelector('[data-narrow-overlay="live-sidebar"]')).not.toBeNull()

    fireEvent.mouseEnter(guestOverlay)
    act(() => {
      vi.advanceTimersByTime(HOVER_LEAVE_CLOSE_MS * 2)
    })
    expect(globalThis.document.querySelector('[data-narrow-overlay="live-sidebar"]')).not.toBeNull()

    // Leaving without returning closes once the full grace delay elapses.
    fireEvent.mouseLeave(guestOverlay, { relatedTarget: globalThis.document.body })
    act(() => {
      vi.advanceTimersByTime(HOVER_LEAVE_CLOSE_MS)
    })
    expect(globalThis.document.querySelector('[data-narrow-overlay="live-sidebar"]')).toBeNull()
  })

  it('ignores hover-leave on pinned overlays even past HOVER_LEAVE_CLOSE_MS', () => {
    render(<NarrowOverlays />)
    revealPane('sessions')

    const overlay = sessionsOverlay()!
    fireEvent.mouseLeave(overlay, { relatedTarget: globalThis.document.body })
    act(() => {
      vi.advanceTimersByTime(HOVER_LEAVE_CLOSE_MS * 2)
    })
    expect(sessionsOverlay()).not.toBeNull()
  })

  it('clears a pending hover-leave timer on re-entry via EdgeStrips, pinning, dismissal, viewport reset, and unmount', () => {
    asBrowserHost()
    const view = render(<NarrowOverlays />)

    // 1. Re-entering EdgeStrips before 500 ms cancels the pending leave timer.
    fireEvent.mouseEnter(leftEdgeStrip())
    fireEvent.mouseLeave(sessionsOverlay()!, { relatedTarget: globalThis.document.body })
    act(() => {
      vi.advanceTimersByTime(HOVER_LEAVE_CLOSE_MS - 100)
    })
    fireEvent.mouseEnter(leftEdgeStrip())
    act(() => {
      vi.advanceTimersByTime(HOVER_LEAVE_CLOSE_MS * 2)
    })
    expect(sessionsOverlay()).not.toBeNull()

    // 2. Pinning via PANE_TOGGLE_REVEAL_EVENT cancels the pending leave timer.
    fireEvent.mouseLeave(sessionsOverlay()!, { relatedTarget: globalThis.document.body })
    act(() => {
      vi.advanceTimersByTime(HOVER_LEAVE_CLOSE_MS - 100)
    })
    revealPane('sessions')
    expect(vi.getTimerCount()).toBe(0)
    act(() => {
      vi.advanceTimersByTime(HOVER_LEAVE_CLOSE_MS * 2)
    })
    expect(sessionsOverlay()).not.toBeNull()

    // Close the pinned overlay so subsequent checks start unpinned.
    act(() => {
      window.dispatchEvent(new CustomEvent(PANE_TOGGLE_REVEAL_EVENT, { detail: { id: 'sessions', mode: 'close' } }))
    })
    expect(sessionsOverlay()).toBeNull()

    // 3. Explicit close clears the pending timer so a quick re-hover stays open.
    fireEvent.mouseEnter(leftEdgeStrip())
    fireEvent.mouseLeave(sessionsOverlay()!, { relatedTarget: globalThis.document.body })
    act(() => {
      vi.advanceTimersByTime(HOVER_LEAVE_CLOSE_MS - 100)
      window.dispatchEvent(new CustomEvent(PANE_TOGGLE_REVEAL_EVENT, { detail: { id: 'sessions', mode: 'close' } }))
    })
    expect(vi.getTimerCount()).toBe(0)

    // 4. Escape clears the pending timer.
    fireEvent.mouseEnter(leftEdgeStrip())
    fireEvent.mouseLeave(sessionsOverlay()!, { relatedTarget: globalThis.document.body })
    fireEvent.keyDown(window, { key: 'Escape' })
    expect(sessionsOverlay()).toBeNull()
    expect(vi.getTimerCount()).toBe(0)

    // 5. Tap-outside backdrop clears the pending timer.
    fireEvent.mouseEnter(leftEdgeStrip())
    fireEvent.mouseLeave(sessionsOverlay()!, { relatedTarget: globalThis.document.body })
    const backdrop = globalThis.document.querySelector<HTMLElement>('[data-narrow-overlay-backdrop]')!
    fireEvent.pointerDown(backdrop, { button: 0, clientX: 300, clientY: 200, pointerId: 1 })
    fireEvent.pointerUp(backdrop, { button: 0, clientX: 300, clientY: 200, pointerId: 1 })
    expect(sessionsOverlay()).toBeNull()
    expect(vi.getTimerCount()).toBe(0)

    // 6. Session open intent clears the pending timer.
    fireEvent.mouseEnter(leftEdgeStrip())
    fireEvent.mouseLeave(sessionsOverlay()!, { relatedTarget: globalThis.document.body })
    act(() => noteUserSessionOpen())
    expect(sessionsOverlay()).toBeNull()
    expect(vi.getTimerCount()).toBe(0)

    // 7. Leaving narrow viewport or entering solo clears the pending timer.
    fireEvent.mouseEnter(leftEdgeStrip())
    fireEvent.mouseLeave(sessionsOverlay()!, { relatedTarget: globalThis.document.body })
    act(() => $narrowViewport.set(false))
    expect(sessionsOverlay()).toBeNull()
    expect(vi.getTimerCount()).toBe(0)

    act(() => $narrowViewport.set(true))
    fireEvent.mouseEnter(leftEdgeStrip())
    fireEvent.mouseLeave(sessionsOverlay()!, { relatedTarget: globalThis.document.body })
    act(() => $chatOnboardingSolo.set(true))
    expect(sessionsOverlay()).toBeNull()
    expect(vi.getTimerCount()).toBe(0)
    act(() => $chatOnboardingSolo.set(false))

    // 8. Unmounting clears the pending hover-leave timer (checked by timer ID
    // so unrelated store unmount timers do not mask or flake the assertion).
    const setTimeoutSpy = vi.spyOn(window, 'setTimeout')
    const clearTimeoutSpy = vi.spyOn(window, 'clearTimeout')
    fireEvent.mouseEnter(leftEdgeStrip())
    fireEvent.mouseLeave(sessionsOverlay()!, { relatedTarget: globalThis.document.body })
    const hoverTimerCallIndex = setTimeoutSpy.mock.calls.findIndex(([, delay]) => delay === HOVER_LEAVE_CLOSE_MS)
    expect(hoverTimerCallIndex).toBeGreaterThanOrEqual(0)
    const hoverTimerId = setTimeoutSpy.mock.results[hoverTimerCallIndex]?.value
    expect(hoverTimerId).toBeDefined()

    view.unmount()
    expect(clearTimeoutSpy).toHaveBeenCalledWith(hoverTimerId)
  })

  it('shows right-side zone-mate tabs with tabLead and tabTitle when Files and Questions share a zone', () => {
    const dispose = registry.registerMany([
      {
        area: 'panes',
        data: { collapsible: true, placement: 'right', tabTitle: () => <span>Files</span> },
        id: 'files',
        render: () => <div data-testid="files-body">files</div>,
        title: 'Files'
      },
      {
        area: 'panes',
        data: {
          collapsible: true,
          narrowRevealWhenHidden: true,
          placement: 'right',
          tabLead: () => <span data-testid="questions-lead">Q</span>,
          tabTitle: () => <span>Questions 2</span>
        },
        id: 'session-questions:questions',
        render: () => <div data-testid="questions-body">questions</div>,
        title: 'Questions'
      }
    ])
    $layoutTree.set(
      split('row', [
        group(['workspace'], { active: 'workspace', id: 'main' }),
        group(['files', 'session-questions:questions'], { active: 'files', id: 'right' })
      ])
    )

    try {
      const { getByTestId, queryByTestId } = render(<NarrowOverlays />)

      revealPane('files')

      expect(getByTestId('files-body')).toBeTruthy()
      expect(overlayTab('files')?.textContent).toContain('Files')
      expect(overlayTab('session-questions:questions')?.textContent).toContain('Questions 2')
      expect(getByTestId('questions-lead')).toBeTruthy()

      fireEvent.pointerDown(overlayTab('session-questions:questions')!, { button: 0 })

      expect(getByTestId('questions-body')).toBeTruthy()
      expect(queryByTestId('files-body')).toBeNull()
    } finally {
      dispose()
    }
  })
})

const classTokens = (element: Element | null | undefined) => element?.className.split(/\s+/) ?? []

const rightEdgeStrip = () => globalThis.document.querySelector<HTMLElement>('.absolute.inset-y-0.z-30.right-0')

function assertNoSheetDismiss(root: ParentNode = globalThis.document) {
  expect(root.querySelector('[data-narrow-overlay-close]')).toBeNull()
  expect(root.querySelector('[data-narrow-overlay-close-bar]')).toBeNull()
  expect(root.querySelector('[data-narrow-overlay-close-slot]')).toBeNull()

  const floaters = [...root.querySelectorAll('button')].filter(
    button => classTokens(button).includes('absolute') || (button as HTMLElement).style.position === 'absolute'
  )

  expect(floaters).toEqual([])
}

function assertInFlowDismiss(overlay: HTMLElement, slot: 'bar' | 'tabstrip') {
  const close = overlay.querySelector<HTMLButtonElement>(`button[data-narrow-overlay-close-slot="${slot}"]`)

  expect(close).not.toBeNull()
  expect(close?.tagName).toBe('BUTTON')
  expect(close?.getAttribute('aria-label')).toBeTruthy()
  expect(classTokens(close)).toContain('shrink-0')
  expect(classTokens(close)).toContain('min-w-10')
  expect(classTokens(close)).toContain('focus-visible:outline-2')
  expect(classTokens(close)).toContain('[-webkit-app-region:no-drag]')
  expect(classTokens(close)).not.toContain('absolute')
  expect(close?.style.position).not.toBe('absolute')
  expect(overlay.querySelectorAll('[data-narrow-overlay-close]')).toHaveLength(1)

  return close!
}

describe('narrow sheet dismiss stays in flow and off the Chats drawer', () => {
  it('treats grp-sessions and any zone that holds the sessions pane as the Chats drawer', () => {
    expect(isSessionsDrawer({ id: 'grp-sessions', panes: ['sessions', 'bots'] }, 'bots')).toBe(true)
    expect(isSessionsDrawer({ id: 'g-generated', panes: ['sessions'] }, 'bots')).toBe(true)
    expect(isSessionsDrawer({ id: 'sessions', panes: ['bots'] }, 'bots')).toBe(true)
    expect(isSessionsDrawer(null, 'sessions')).toBe(true)
    expect(isSessionsDrawer({ id: 'tools', panes: ['files', 'review'] }, 'files')).toBe(false)
    expect(
      showsNarrowSheetDismiss({ id: 'grp-sessions', panes: ['sessions', 'files'] }, { id: 'files', placement: 'right' })
    ).toBe(false)
    expect(showsNarrowSheetDismiss({ id: 'tools', panes: ['files'] }, { id: 'files', placement: 'right' })).toBe(true)
    expect(showsNarrowSheetDismiss({ id: 'tools', panes: ['preview'] }, { id: 'preview', placement: 'main' })).toBe(
      true
    )
    expect(showsNarrowSheetDismiss({ id: 'nav', panes: ['plugin'] }, { id: 'plugin', placement: 'left' })).toBe(false)
  })

  it('leaves the Chats button and the SESSIONS tab uncovered on the sessions drawer', () => {
    disposers.push(
      registry.register({
        area: 'panes',
        data: { collapsible: true, placement: 'left', revealAliases: ['chat-sidebar'], width: '237px' },
        id: 'sessions',
        render: () => (
          <div data-testid="sessions-body">
            <div className="portal-mobile-nav-strip" data-slot="portal-mobile-nav-strip">
              <button data-slot="portal-mobile-nav-chats" type="button">
                Chats
              </button>
            </div>
            session rows
          </div>
        ),
        title: 'sessions'
      })
    )
    $layoutTree.set(
      split('row', [group(['sessions', 'bots'], { id: 'grp-sessions' }), group(['workspace'], { id: 'grp-main' })])
    )

    render(<NarrowOverlays />)
    revealPane('sessions')

    const overlay = globalThis.document.querySelector<HTMLElement>('[data-narrow-overlay="sessions"]')
    const chats = overlay?.querySelector<HTMLButtonElement>('[data-slot="portal-mobile-nav-chats"]')

    expect(overlay).not.toBeNull()
    expect(chats).not.toBeNull()
    assertNoSheetDismiss(overlay!)
    expect(overlayTab('sessions')).not.toBeNull()
    expect(overlayTab('bots')).not.toBeNull()

    let chatsClicks = 0
    chats!.addEventListener('click', () => {
      chatsClicks += 1
    })
    fireEvent.click(chats!)

    expect(chatsClicks).toBe(1)
    expect(globalThis.document.querySelector('[data-narrow-overlay="sessions"]')).toBe(overlay)

    fireEvent.pointerDown(overlayTab('bots')!, { button: 0 })

    const botsOverlay = globalThis.document.querySelector<HTMLElement>('[data-narrow-overlay="bots"]')
    const sessionsTab = overlayTab('sessions')

    expect(botsOverlay).not.toBeNull()
    expect(sessionsTab).not.toBeNull()
    assertNoSheetDismiss(botsOverlay!)
    fireEvent.pointerDown(sessionsTab!, { button: 0 })
    expect(globalThis.document.querySelector('[data-narrow-overlay="sessions"]')).not.toBeNull()
    expect(globalThis.document.querySelector('[data-slot="portal-mobile-nav-chats"]')).not.toBeNull()
    assertNoSheetDismiss()
  })

  it('leaves a lone Chats drawer without a sheet close bar', () => {
    disposers.push(
      registry.register({
        area: 'panes',
        data: { collapsible: true, placement: 'left', width: '237px' },
        id: 'sessions',
        render: () => (
          <button data-slot="portal-mobile-nav-chats" type="button">
            Chats
          </button>
        ),
        title: 'Chats'
      })
    )
    $layoutTree.set(
      split('row', [group(['sessions'], { id: 'grp-sessions' }), group(['workspace'], { id: 'grp-main' })])
    )

    render(<NarrowOverlays />)
    revealPane('sessions')

    const overlay = globalThis.document.querySelector<HTMLElement>('[data-narrow-overlay="sessions"]')
    const chats = overlay?.querySelector('[data-slot="portal-mobile-nav-chats"]')

    expect(chats).not.toBeNull()
    expect(overlayTab('sessions')).toBeNull()
    assertNoSheetDismiss(overlay!)
    fireEvent.click(chats!)
    expect(globalThis.document.querySelector('[data-narrow-overlay="sessions"]')).not.toBeNull()
  })

  it('does not add a dismiss control when a right pane is stacked into the sessions zone', () => {
    registerPane('files', 'Files', { collapsible: true, placement: 'right' }, 'file tree')
    $layoutTree.set(
      split('row', [group(['sessions', 'files'], { id: 'grp-sessions' }), group(['workspace'], { id: 'grp-main' })])
    )

    render(<NarrowOverlays />)
    revealPane('files')

    const overlay = globalThis.document.querySelector<HTMLElement>('[data-narrow-overlay="files"]')

    expect(overlay).not.toBeNull()
    expect(overlayTab('sessions')).not.toBeNull()
    assertNoSheetDismiss(overlay!)
  })

  it('puts a lone right sheet dismiss bar above the body and closes pinned and hover reveals', () => {
    registerPane(
      'preview-tile:file',
      'piece-1.md',
      { collapsible: true, placement: 'main', tabTitleText: () => 'piece-1.md' },
      'preview body'
    )
    registerPane('questions', 'Questions', { collapsible: true, placement: 'right' }, 'question card')
    $layoutTree.set(
      split('row', [group(['workspace'], { id: 'grp-main' }), group(['preview-tile:file'], { id: 'preview' })])
    )

    const { unmount } = render(<NarrowOverlays />)
    revealPane('preview-tile:file')

    const overlay = globalThis.document.querySelector<HTMLElement>('[data-narrow-overlay="preview-tile:file"]')
    const body = overlay?.querySelector('[data-testid="preview-tile:file-body"]')
    const bar = overlay?.querySelector<HTMLElement>('[data-narrow-overlay-close-bar]')

    expect(overlay).not.toBeNull()
    expect(bar).not.toBeNull()
    expect(classTokens(bar)).toContain('flex')
    expect(classTokens(bar)).toContain('h-10')
    expect(classTokens(bar)).not.toContain('absolute')
    expect(bar?.style.position).not.toBe('absolute')
    expect(bar?.className).toContain('[-webkit-app-region:no-drag]')
    expect(overlay?.querySelector('[data-narrow-overlay-close-title]')?.textContent).toBe('piece-1.md')
    expect(body).not.toBeNull()
    expect(bar!.compareDocumentPosition(body!) & Node.DOCUMENT_POSITION_FOLLOWING).not.toBe(0)
    expect(body!.compareDocumentPosition(bar!) & Node.DOCUMENT_POSITION_CONTAINS).toBe(0)

    const close = assertInFlowDismiss(overlay!, 'bar')
    fireEvent.click(close)
    expect(globalThis.document.querySelector('[data-narrow-overlay]')).toBeNull()

    act(() => setEdgeHoverReveal(true))
    fireEvent.mouseEnter(rightEdgeStrip()!)
    const hovered = globalThis.document.querySelector<HTMLElement>('[data-narrow-overlay="preview-tile:file"]')
    expect(hovered).not.toBeNull()
    fireEvent.click(assertInFlowDismiss(hovered!, 'bar'))
    expect(globalThis.document.querySelector('[data-narrow-overlay]')).toBeNull()

    unmount()
    $layoutTree.set(split('row', [group(['workspace'], { id: 'grp-main' }), group(['questions'], { id: 'ask' })]))
    render(<NarrowOverlays />)
    revealPane('questions')

    const questions = globalThis.document.querySelector<HTMLElement>('[data-narrow-overlay="questions"]')
    const card = questions?.querySelector('[data-testid="questions-body"]')
    const questionsBar = questions?.querySelector('[data-narrow-overlay-close-bar]')

    expect(questionsBar).not.toBeNull()
    expect(questionsBar!.compareDocumentPosition(card!) & Node.DOCUMENT_POSITION_FOLLOWING).not.toBe(0)
    expect(classTokens(questionsBar)).not.toContain('absolute')
    expect(questions?.querySelector('[data-narrow-overlay-close-title]')?.textContent).toBe('Questions')
  })

  it('pins the multi-tab dismiss button at the end of the tab strip and closes without covering a tab', () => {
    registerPane('files', 'Files', { collapsible: true, placement: 'right', tabTitleText: () => 'Files' }, 'file tree')
    registerPane('review', 'Review', { collapsible: true, placement: 'right' }, 'review body')
    $layoutTree.set(
      split('row', [group(['workspace'], { id: 'grp-main' }), group(['files', 'review'], { id: 'tools' })])
    )

    render(<NarrowOverlays />)
    revealPane('files')

    const overlay = globalThis.document.querySelector<HTMLElement>('[data-narrow-overlay="files"]')
    const tablist = overlay?.querySelector('[role="tablist"]')
    const close = assertInFlowDismiss(overlay!, 'tabstrip')
    const strip = tablist?.parentElement

    expect(overlayTab('files')).not.toBeNull()
    expect(overlayTab('review')).not.toBeNull()
    expect(close.closest('[data-narrow-overlay-tab]')).toBeNull()
    expect(close.closest('[role="tab"]')).toBeNull()
    expect(close.parentElement).toBe(strip)
    expect(tablist!.compareDocumentPosition(close) & Node.DOCUMENT_POSITION_FOLLOWING).not.toBe(0)
    expect(strip?.style.height).toBe('2.5rem')
    expect(classTokens(strip)).toContain('h-10')
    expect(classTokens(strip)).not.toContain('h-7')

    fireEvent.pointerDown(overlayTab('review')!, { button: 0 })
    expect(globalThis.document.querySelector('[data-narrow-overlay="review"]')).not.toBeNull()
    expect(overlayTab('files')).not.toBeNull()

    fireEvent.click(globalThis.document.querySelector('[data-narrow-overlay-close]')!)
    expect(globalThis.document.querySelector('[data-narrow-overlay]')).toBeNull()

    revealPane('review')
    expect(globalThis.document.querySelector('[data-narrow-overlay="review"]')).not.toBeNull()
    expect(globalThis.document.querySelector('[data-narrow-overlay-close-slot="tabstrip"]')).not.toBeNull()
  })

  it('sizes Variant C preview sheets responsively', () => {
    expect(previewSheetSizing({ fullScreen: false, touch: true, viewport: { height: 680, width: 360 } })).toEqual({
      fullScreen: true,
      width: 'calc(100vw / var(--browser-ui-scale, 1))'
    })
    expect(previewSheetSizing({ fullScreen: false, touch: true, viewport: { height: 360, width: 680 } })).toEqual({
      fullScreen: true,
      width: 'calc(100vw / var(--browser-ui-scale, 1))'
    })
    expect(previewSheetSizing({ fullScreen: false, touch: true, viewport: { height: 840, width: 800 } })).toEqual({
      fullScreen: false,
      width: 'calc(82vw / var(--browser-ui-scale, 1))'
    })
    expect(previewSheetSizing({ fullScreen: true, touch: true, viewport: { height: 840, width: 800 } })).toEqual({
      fullScreen: true,
      width: 'calc(100vw / var(--browser-ui-scale, 1))'
    })
    expect(previewSheetSizing({ fullScreen: false, touch: false, viewport: { height: 840, width: 800 } })).toEqual({
      fullScreen: false,
      width: 'min(calc(82vw / var(--browser-ui-scale, 1)), 680px)'
    })
  })

  it('renders a preview sheet full-bleed with its own header bridge and no tab strip or dismiss bar', () => {
    act(() => {
      $shellChoice.set(true)
      $narrowViewport.set(true)
    })
    const priorWidth = window.innerWidth
    Object.defineProperty(window, 'innerWidth', { configurable: true, value: 360 })
    onTestFinished(() => {
      $shellChoice.set(null)
      Object.defineProperty(window, 'innerWidth', { configurable: true, value: priorWidth })
    })
    registerPane(
      'preview-tile:a',
      'canvas.html',
      { collapsible: true, ownsNarrowHeader: true, placement: 'main' },
      'canvas'
    )
    registerPane(
      'preview-tile:b',
      'report.md',
      { collapsible: true, ownsNarrowHeader: true, placement: 'main' },
      'report'
    )
    $layoutTree.set(
      split('row', [
        group(['workspace'], { id: 'grp-main' }),
        group(['preview-tile:a', 'preview-tile:b'], { id: 'preview-zone' })
      ])
    )

    render(<NarrowOverlays />)
    revealPane('preview-tile:a')

    const overlay = globalThis.document.querySelector<HTMLElement>('[data-narrow-overlay="preview-tile:a"]')!

    expect(overlay.getAttribute('data-narrow-overlay-fullscreen')).toBe('')
    expect(overlay.style.width).toContain('100vw')
    expect(overlay.querySelector('[role="tablist"]')).toBeNull()
    expect(overlay.querySelector('[data-narrow-overlay-close-bar]')).toBeNull()
    expect(overlay.querySelector('[data-narrow-overlay-close]')).toBeNull()

    const bridge = $narrowPreviewSheetBridge.get()!

    expect(bridge.paneId).toBe('preview-tile:a')
    expect(bridge.tabs.map(tab => tab.title)).toEqual(['canvas.html', 'report.md'])
    act(() => bridge.selectTab('preview-tile:b'))
    expect(globalThis.document.querySelector('[data-narrow-overlay="preview-tile:b"]')).not.toBeNull()
    act(() => bridge.dismiss())
    expect(globalThis.document.querySelector('[data-narrow-overlay]')).toBeNull()
    expect($narrowPreviewSheetBridge.get()).toBeNull()
  })

  it('closes only preview tabs when the sheet bridge closes all tabs in a mixed zone', () => {
    act(() => {
      $shellChoice.set(true)
      $narrowViewport.set(true)
    })
    onTestFinished(() => {
      $shellChoice.set(null)
    })
    registerPane(
      'preview-tile:a',
      'canvas.html',
      { collapsible: true, ownsNarrowHeader: true, placement: 'main' },
      'canvas'
    )
    registerPane(
      'preview-tile:b',
      'report.md',
      { collapsible: true, ownsNarrowHeader: true, placement: 'main' },
      'report'
    )
    registerPane('notes', 'Notes', { placement: 'main' }, 'side notes')
    $layoutTree.set(
      split('row', [
        group(['workspace'], { id: 'grp-main' }),
        group(['preview-tile:a', 'preview-tile:b', 'notes'], { id: 'preview-zone' })
      ])
    )

    render(<NarrowOverlays />)
    revealPane('preview-tile:a')

    const bridge = $narrowPreviewSheetBridge.get()!
    act(() => bridge.closeAllTabs())

    const tree = $layoutTree.get()!
    expect(findGroupOfPane(tree, 'preview-tile:a')).toBeNull()
    expect(findGroupOfPane(tree, 'preview-tile:b')).toBeNull()
    expect(findGroupOfPane(tree, 'notes')).not.toBeNull()
  })

  it('shrinks a non-keep-alive sheet body into the space under the dismiss bar', () => {
    registerPane('files', 'Files', { collapsible: true, placement: 'right' }, 'file tree')
    $layoutTree.set(split('row', [group(['workspace'], { id: 'grp-main' }), group(['files'], { id: 'tools' })]))

    render(<NarrowOverlays />)
    revealPane('files')

    const overlay = globalThis.document.querySelector<HTMLElement>('[data-narrow-overlay="files"]')
    const body = overlay?.querySelector<HTMLElement>('[data-testid="files-body"]')
    const wrapper = body?.parentElement
    const bar = overlay?.querySelector('[data-narrow-overlay-close-bar]')

    expect(overlay).not.toBeNull()
    expect(body).not.toBeNull()
    expect(wrapper).not.toBe(overlay)
    expect(wrapper?.parentElement).toBe(overlay)
    expect(classTokens(wrapper)).toEqual(expect.arrayContaining(['min-h-0', 'min-w-0', 'flex-1', 'flex', 'flex-col']))
    expect(bar!.compareDocumentPosition(wrapper!) & Node.DOCUMENT_POSITION_FOLLOWING).not.toBe(0)
  })
})
