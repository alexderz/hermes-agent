// @vitest-environment jsdom
import { act, cleanup, render, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

vi.mock('./right-rail/preview', () => ({
  PreviewTilePane: () => <div data-testid="preview-body">preview</div>
}))

vi.mock('./right-rail/preview-console-store', () => ({
  forgetPreviewConsole: () => undefined
}))

const SESSION = 'sess-cold'
const FILE_ID = 'file:/notes/piece-1.md' as const
const PANE_ID = `preview-tile:${FILE_ID}`

const fileTab = {
  id: FILE_ID,
  pinned: false,
  sessionId: SESSION,
  target: {
    kind: 'file' as const,
    label: 'piece-1.md',
    path: '/notes/piece-1.md',
    source: '/notes/piece-1.md',
    url: '/notes/piece-1.md'
  }
}

beforeEach(() => {
  window.localStorage.clear()
  vi.resetModules()
})

afterEach(() => {
  cleanup()
  vi.resetModules()
})

async function boot() {
  const preview = await import('@/store/preview')
  const session = await import('@/store/session')
  const tree = await import('@/components/pane-shell/tree/store')
  const model = await import('@/components/pane-shell/tree/model')
  const { registry } = await import('@/contrib/registry')
  const { $shellChoice } = await import('@/store/shell-variant')
  const { PANE_TOGGLE_REVEAL_EVENT } = await import('@/components/pane-shell')
  const { watchPreviewTiles } = await import('./preview-tile')
  const { NarrowOverlays } = await import('@/components/pane-shell/tree/renderer/narrow-overlays')

  registry.register({
    area: 'panes',
    data: { placement: 'main', uncloseable: true },
    id: 'workspace',
    render: () => null,
    title: 'workspace'
  })
  tree.declareDefaultTree(model.group(['workspace'], { active: 'workspace', id: 'grp-main' }))
  tree.watchContributedPanes()
  // The app root wires this before route resume homes the persisted session.
  watchPreviewTiles()

  return { $shellChoice, NarrowOverlays, PANE_TOGGLE_REVEAL_EVENT, model, preview, session, tree }
}

function captureReveals(eventName: string) {
  const events: Array<{ id?: string; mode?: string }> = []
  const listener = (event: Event) => {
    events.push((event as CustomEvent<{ id?: string; mode?: string }>).detail ?? {})
  }

  window.addEventListener(eventName, listener)

  return {
    events,
    stop: () => window.removeEventListener(eventName, listener)
  }
}

describe('a phone cold start does not cover the chat with a persisted file preview', () => {
  it('does not pin the narrow overlay when the restored session brings a persisted file tab back', async () => {
    const { $shellChoice, NarrowOverlays, PANE_TOGGLE_REVEAL_EVENT, preview, session, tree } = await boot()

    $shellChoice.set(true)
    tree.$narrowViewport.set(true)
    render(<NarrowOverlays />)
    preview.$previewTabs.set([fileTab])

    const captured = captureReveals(PANE_TOGGLE_REVEAL_EVENT)

    act(() => {
      session.$selectedStoredSessionId.set(SESSION)
    })
    captured.stop()

    expect(captured.events.filter(event => event.mode !== 'close')).toEqual([])
    expect(globalThis.document.querySelector('[data-narrow-overlay]')).toBeNull()
  })

  it('still opens the sheet when a file is opened during the session', async () => {
    const { $shellChoice, NarrowOverlays, PANE_TOGGLE_REVEAL_EVENT, preview, session, tree } = await boot()

    $shellChoice.set(true)
    tree.$narrowViewport.set(true)
    session.$selectedStoredSessionId.set(SESSION)
    render(<NarrowOverlays />)

    const captured = captureReveals(PANE_TOGGLE_REVEAL_EVENT)

    act(() => {
      preview.openPreview(fileTab.target)
    })
    captured.stop()

    expect(captured.events.some(event => event.mode === 'open')).toBe(true)
    await waitFor(() => {
      expect(globalThis.document.querySelector('[data-narrow-overlay]')).not.toBeNull()
    })
  })

  it('shows a close control on the sheet and does not bring it back on the next focus', async () => {
    const { $shellChoice, NarrowOverlays, preview, session, tree } = await boot()

    $shellChoice.set(true)
    tree.$narrowViewport.set(true)
    session.$selectedStoredSessionId.set(SESSION)
    render(<NarrowOverlays />)

    act(() => {
      preview.openPreview(fileTab.target)
    })

    await waitFor(() => {
      expect(globalThis.document.querySelector('[data-narrow-overlay]')).not.toBeNull()
    })

    const overlay = globalThis.document.querySelector<HTMLElement>('[data-narrow-overlay]')
    const close = overlay?.querySelector<HTMLButtonElement>('[data-narrow-overlay-close]')
    const bar = overlay?.querySelector<HTMLElement>('[data-narrow-overlay-close-bar]')
    const body = overlay?.querySelector('[data-testid="preview-body"]')

    expect(close).not.toBeNull()
    expect(close?.getAttribute('aria-label')).toBeTruthy()
    expect(bar).not.toBeNull()
    expect(bar?.className.split(/\s+/)).not.toContain('absolute')
    expect(close?.className.split(/\s+/)).not.toContain('absolute')
    expect(close?.style.position).not.toBe('absolute')
    expect(close?.className).toContain('focus-visible:outline-2')
    expect(close?.className).toContain('[-webkit-app-region:no-drag]')
    expect(bar!.compareDocumentPosition(body!) & Node.DOCUMENT_POSITION_FOLLOWING).not.toBe(0)

    act(() => {
      close?.click()
    })

    expect(globalThis.document.querySelector('[data-narrow-overlay]')).toBeNull()

    act(() => {
      session.$selectedStoredSessionId.set(null)
      session.$selectedStoredSessionId.set(SESSION)
    })

    expect(globalThis.document.querySelector('[data-narrow-overlay]')).toBeNull()
  })

  it('re-opens the same preview tab after the sheet is dismissed', async () => {
    const { $shellChoice, NarrowOverlays, preview, session, tree } = await boot()

    $shellChoice.set(true)
    tree.$narrowViewport.set(true)
    session.$selectedStoredSessionId.set(SESSION)
    const view = render(<NarrowOverlays />)

    act(() => {
      preview.openPreview(fileTab.target)
    })

    await waitFor(() => {
      expect(globalThis.document.querySelector('[data-narrow-overlay]')).not.toBeNull()
    })

    act(() => {
      globalThis.document.querySelector<HTMLButtonElement>('[data-narrow-overlay-close]')?.click()
    })
    expect(globalThis.document.querySelector('[data-narrow-overlay]')).toBeNull()

    act(() => {
      preview.openPreview(fileTab.target)
    })

    await waitFor(() => {
      expect(globalThis.document.querySelector('[data-narrow-overlay]')).not.toBeNull()
    })
    expect(globalThis.document.querySelector('[data-narrow-overlay-close-bar]')).not.toBeNull()
    expect(globalThis.document.querySelector('[data-narrow-overlay-close]')?.className.split(/\s+/)).not.toContain(
      'absolute'
    )

    view.unmount()
    render(<NarrowOverlays />)
    expect(globalThis.document.querySelector('[data-narrow-overlay]')).toBeNull()
  })

  it('still fronts the docked preview on a wide desktop without opening a sheet', async () => {
    const { $shellChoice, PANE_TOGGLE_REVEAL_EVENT, model, preview, session, tree } = await boot()

    $shellChoice.set(true)
    tree.$narrowViewport.set(false)
    preview.$previewTabs.set([fileTab])

    const captured = captureReveals(PANE_TOGGLE_REVEAL_EVENT)

    act(() => {
      session.$selectedStoredSessionId.set(SESSION)
    })
    captured.stop()

    expect(captured.events.filter(event => event.mode !== 'close')).toEqual([])

    const root = tree.$layoutTree.get()

    expect(root && model.findGroupOfPane(root, PANE_ID)?.active).toBe(PANE_ID)
  })
})
