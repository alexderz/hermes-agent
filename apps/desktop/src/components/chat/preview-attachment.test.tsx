import { act, cleanup, fireEvent, render, screen } from '@testing-library/react'
import type * as Nanostores from 'nanostores'
import { atom, type WritableAtom } from 'nanostores'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { PRIMARY_SESSION_VIEW, SessionViewProvider } from '@/app/chat/session-view'
import { InlineFileLink, PreviewAttachment } from '@/components/chat/preview-attachment'
import type * as PreviewStore from '@/store/preview'
import { $currentCwd } from '@/store/session'

// #101683 regression coverage: the delivered-file card and inline prose links
// must branch on the target's LOCAL filesystem state — an existing directory
// opens natively with no Download and no broken preview, an existing local file
// reveals instead of re-downloading, a remote-backend file keeps the
// gateway-backed actions, and a missing path reports instead of fabricating a
// preview tab.

const { closePreviewForSource, isDesktopFsRemoteMode, notifyError, openPreview } = vi.hoisted(() => ({
  closePreviewForSource: vi.fn(),
  isDesktopFsRemoteMode: vi.fn(() => false),
  notifyError: vi.fn(),
  openPreview: vi.fn()
}))

vi.mock('@/lib/desktop-fs', () => ({
  isDesktopFsRemoteMode,
  readDesktopDir: vi.fn(),
  readDesktopFileDataUrl: vi.fn(),
  readDesktopFileText: vi.fn()
}))

vi.mock('@/store/notifications', () => ({ notifyError }))

vi.mock('@/store/preview', async importOriginal => {
  const { atom: createAtom } = await vi.importActual<typeof Nanostores>('nanostores')

  return {
    ...(await importOriginal<typeof PreviewStore>()),
    $previewTabSources: createAtom<string[]>([]),
    closePreviewForSource,
    openPreview
  }
})

import { $previewTabSources } from '@/store/preview'

const setPreviewTabSources = (sources: string[]) => ($previewTabSources as WritableAtom<string[]>).set(sources)

const previousDesktop = window.hermesDesktop

function fileTarget(path: string, previewKind = 'text') {
  return {
    kind: 'file' as const,
    label: path.split('/').filter(Boolean).pop() || path,
    path,
    previewKind,
    source: `file://${path}`,
    url: `file://${path}`
  }
}

function mountDesktopStub(normalizePreviewTarget: (target: string, baseDir?: string) => unknown) {
  const openDir = vi.fn(async () => ({ ok: true }))
  const revealPath = vi.fn(async () => true)
  const saveGatewayFile = vi.fn(async () => ({ saved: true }))

  window.hermesDesktop = {
    normalizePreviewTarget: vi.fn(normalizePreviewTarget),
    openDir,
    revealPath,
    saveGatewayFile
  } as never

  return { openDir, revealPath, saveGatewayFile }
}

async function buttonLabels() {
  return (await screen.findAllByRole('button')).map(button => button.getAttribute('aria-label') || button.textContent)
}

describe('PreviewAttachment local target classification (#101683)', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    isDesktopFsRemoteMode.mockReturnValue(false)
    $currentCwd.set('')
    setPreviewTabSources([])
  })

  afterEach(() => {
    cleanup()
    $currentCwd.set('')
    setPreviewTabSources([])
    window.hermesDesktop = previousDesktop
  })

  it('opens a Windows file:///C:/... directory link natively as a single clickable row with no Download or preview action', async () => {
    const { openDir, revealPath } = mountDesktopStub(() => fileTarget('C:/Users/E/reports/historical', 'directory'))

    render(<PreviewAttachment target="file:///C:/Users/E/reports/historical" />)

    const open = await screen.findByRole('button', { name: 'Open containing folder: historical' })
    expect(await buttonLabels()).toEqual(['Open containing folder: historical'])

    await act(async () => {
      fireEvent.click(open)
    })

    expect(openDir).toHaveBeenCalledWith('C:/Users/E/reports/historical')
    expect(revealPath).not.toHaveBeenCalled()
    expect(openPreview).not.toHaveBeenCalled()
  })

  it('renders a preview-first primary row and an icon-only reveal action for an existing local file', async () => {
    const { openDir, revealPath } = mountDesktopStub(() => fileTarget('/work/report.md'))

    render(<PreviewAttachment target="/work/report.md" />)

    const reveal = await screen.findByRole('button', { name: 'Open containing folder' })
    expect(await buttonLabels()).toEqual(['Open preview: report.md', 'Open containing folder'])
    expect(reveal.textContent).toBe('')

    await act(async () => {
      fireEvent.click(reveal)
    })

    expect(revealPath).toHaveBeenCalledWith('/work/report.md')
    expect(openDir).not.toHaveBeenCalled()
  })

  it('keeps preview-first primary row and icon-only Download for a remote-backend file', async () => {
    isDesktopFsRemoteMode.mockReturnValue(true)
    const { openDir, revealPath, saveGatewayFile } = mountDesktopStub(() => fileTarget('/srv/report.md'))

    render(<PreviewAttachment target="/srv/report.md" />)

    expect(await buttonLabels()).toEqual(['Open preview: report.md', 'Download'])
    const download = screen.getByRole('button', { name: 'Download' })
    expect(download.textContent).toBe('')

    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: 'Open preview: report.md' }))
    })

    // The remote path is not on this machine: no native folder action fires.
    expect(openDir).not.toHaveBeenCalled()
    expect(revealPath).not.toHaveBeenCalled()
    expect(openPreview).toHaveBeenCalled()

    await act(async () => {
      fireEvent.click(download)
    })

    expect(saveGatewayFile).toHaveBeenCalledWith(expect.objectContaining({ path: '/srv/report.md' }))
  })

  it('retries an unclassified relative path on a deliberate click once the session has a folder', async () => {
    $currentCwd.set('/work/project')
    const target = fileTarget('//nas/share/notes.txt')
    mountDesktopStub(vi.fn().mockResolvedValueOnce(null).mockResolvedValue(target))
    await act(async () => {
      render(<PreviewAttachment target="notes.txt" />)
    })
    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: 'Open preview: notes.txt' }))
    })
    expect(openPreview).toHaveBeenCalledWith(expect.objectContaining({ path: target.path }))
  })

  it("shows a remote agent's file that it wrote on this computer, and opens it from here", async () => {
    isDesktopFsRemoteMode.mockReturnValue(true)
    const { revealPath } = mountDesktopStub(() => fileTarget('/home/me/report.md'))
    const openExternal = vi.fn()
    window.hermesDesktop!.openExternal = openExternal

    const parts = [
      { args: { device: 'user', path: '/home/me/report.md' }, result: {}, toolName: 'write_file', type: 'tool-call' }
    ]

    render(
      <SessionViewProvider value={{ ...PRIMARY_SESSION_VIEW, $messages: atom([{ parts }]) } as never}>
        <PreviewAttachment target="/home/me/report.md" />
      </SessionViewProvider>
    )

    const reveal = await screen.findByRole('button', { name: 'Open containing folder' })
    // Its gateway has no such file: neither Download nor the gateway-backed preview is offered.
    expect(await buttonLabels()).toEqual(['Open: report.md', 'Open containing folder'])

    await act(async () => {
      fireEvent.click(reveal)
    })
    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: 'Open: report.md' }))
    })

    expect(revealPath).toHaveBeenCalledWith('/home/me/report.md')
    expect(openExternal).toHaveBeenCalledWith('/home/me/report.md')
    expect(openPreview).not.toHaveBeenCalled()
  })

  it('asks for a session folder when a relative link has no cwd', async () => {
    mountDesktopStub(() => null)
    await act(async () => {
      render(<PreviewAttachment target="./canvas-app.html" />)
    })
    expect(screen.getByText('Open a session folder to preview relative file paths.')).toBeTruthy()
    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: 'Open preview: canvas-app.html' }))
    })
    expect(openPreview).not.toHaveBeenCalled()
    expect(notifyError).toHaveBeenCalledWith(
      expect.objectContaining({ message: 'Open a session folder to preview relative file paths.' }),
      'Preview unavailable'
    )
  })

  it('opens a deferred share directory natively on click', async () => {
    const target = fileTarget('//nas/share/reports', 'directory')
    const { openDir } = mountDesktopStub(() => target)
    render(<PreviewAttachment target="file://nas/share/reports" />)
    expect(window.hermesDesktop?.normalizePreviewTarget).not.toHaveBeenCalled()
    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: 'Open preview: reports' }))
    })
    expect(openDir).toHaveBeenCalledWith(target.path)
    expect(openPreview).not.toHaveBeenCalled()
  })

  it('reports a missing path instead of opening a broken preview tab', async () => {
    mountDesktopStub(() => fileTarget('/work/gone.md', 'missing'))

    render(<PreviewAttachment target="/work/gone.md" />)

    const preview = await screen.findByRole('button', { name: 'Preview unavailable: gone.md' })

    await act(async () => {
      fireEvent.click(preview)
    })

    expect(notifyError).toHaveBeenCalled()
    expect(openPreview).not.toHaveBeenCalled()
  })

  it('marks the standalone card active when its target is open and closes it on click', async () => {
    setPreviewTabSources(['/srv/report.md'])
    isDesktopFsRemoteMode.mockReturnValue(true)

    const { container } = render(<PreviewAttachment target="/srv/report.md" />)
    const card = container.querySelector('[data-preview-attachment]')
    const primary = screen.getByRole('button', { name: 'Hide: report.md' })

    expect(card?.getAttribute('data-preview-active')).toBe('true')
    expect(primary.getAttribute('aria-pressed')).toBe('true')

    await act(async () => {
      fireEvent.click(primary)
    })

    expect(closePreviewForSource).toHaveBeenCalledWith('/srv/report.md')
  })
})

describe('InlineFileLink', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    isDesktopFsRemoteMode.mockReturnValue(false)
    $currentCwd.set('')
    setPreviewTabSources([])
  })

  afterEach(() => {
    cleanup()
    $currentCwd.set('')
    setPreviewTabSources([])
    window.hermesDesktop = previousDesktop
  })

  it('preserves authored labels, shortens raw paths/file URLs, and never renders block divs', () => {
    const { container } = render(
      <p>
        See <InlineFileLink target="/srv/docs/SCHEMA_V3_LIVE.md">the schema</InlineFileLink>,{' '}
        <InlineFileLink target="/srv/docs/ORACLE_DESIGN.md">/srv/docs/ORACLE_DESIGN.md</InlineFileLink>,{' '}
        <InlineFileLink target="file:///srv/docs/PLAN.md">/srv/docs/PLAN.md</InlineFileLink>, and{' '}
        <InlineFileLink target="/srv/docs/EMPTY.md">{'   '}</InlineFileLink>.
      </p>
    )

    expect(container.querySelector('p div')).toBeNull()
    expect(screen.getByRole('button', { name: 'the schema' }).getAttribute('title')).toBe('/srv/docs/SCHEMA_V3_LIVE.md')
    expect(screen.getByRole('button', { name: 'ORACLE_DESIGN.md' }).getAttribute('title')).toBe(
      '/srv/docs/ORACLE_DESIGN.md'
    )
    expect(screen.getByRole('button', { name: 'PLAN.md' }).getAttribute('title')).toBe('file:///srv/docs/PLAN.md')
    expect(screen.getByRole('button', { name: 'EMPTY.md' }).getAttribute('title')).toBe('/srv/docs/EMPTY.md')
  })

  it('defers local classification IPC until click and opens directories natively', async () => {
    const { openDir } = mountDesktopStub(() => fileTarget('/work/reports', 'directory'))

    render(<InlineFileLink target="/work/reports">reports</InlineFileLink>)

    expect(window.hermesDesktop?.normalizePreviewTarget).not.toHaveBeenCalled()

    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: 'reports' }))
    })

    expect(window.hermesDesktop?.normalizePreviewTarget).toHaveBeenCalledTimes(1)
    expect(openDir).toHaveBeenCalledWith('/work/reports')
    expect(openPreview).not.toHaveBeenCalled()
  })

  it('reports missing local files on deferred click without opening a broken tab', async () => {
    mountDesktopStub(() => fileTarget('/work/gone.md', 'missing'))

    render(<InlineFileLink target="/work/gone.md">gone.md</InlineFileLink>)

    expect(window.hermesDesktop?.normalizePreviewTarget).not.toHaveBeenCalled()

    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: 'gone.md' }))
    })

    expect(notifyError).toHaveBeenCalled()
    expect(openPreview).not.toHaveBeenCalled()
  })

  it('opens a user-device file written by a remote agent externally on click', async () => {
    isDesktopFsRemoteMode.mockReturnValue(true)
    mountDesktopStub(() => fileTarget('/home/me/report.md'))
    const openExternal = vi.fn()
    window.hermesDesktop!.openExternal = openExternal

    const parts = [
      { args: { device: 'user', path: '/home/me/report.md' }, result: {}, toolName: 'write_file', type: 'tool-call' }
    ]

    render(
      <SessionViewProvider value={{ ...PRIMARY_SESSION_VIEW, $messages: atom([{ parts }]) } as never}>
        <InlineFileLink target="/home/me/report.md">report.md</InlineFileLink>
      </SessionViewProvider>
    )

    expect(window.hermesDesktop?.normalizePreviewTarget).not.toHaveBeenCalled()

    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: 'report.md' }))
    })

    expect(openExternal).toHaveBeenCalledWith('/home/me/report.md')
    expect(openPreview).not.toHaveBeenCalled()
  })

  it('exposes active state when open in the preview pane and closes it on click', async () => {
    setPreviewTabSources(['/srv/docs/SCHEMA_V3_LIVE.md'])

    render(<InlineFileLink target="/srv/docs/SCHEMA_V3_LIVE.md">SCHEMA_V3_LIVE.md</InlineFileLink>)

    const link = screen.getByRole('button', { name: 'SCHEMA_V3_LIVE.md' })
    expect(link.getAttribute('data-preview-active')).toBe('true')
    expect(link.getAttribute('aria-pressed')).toBe('true')

    await act(async () => {
      fireEvent.keyDown(link, { key: 'Enter' })
    })

    expect(closePreviewForSource).toHaveBeenCalledWith('/srv/docs/SCHEMA_V3_LIVE.md')
  })

  it('activates preview via keyboard Space and Enter', async () => {
    mountDesktopStub(() => fileTarget('/work/report.md'))

    render(<InlineFileLink target="/work/report.md">report.md</InlineFileLink>)

    const link = screen.getByRole('button', { name: 'report.md' })

    await act(async () => {
      fireEvent.keyDown(link, { key: ' ' })
    })

    expect(openPreview).toHaveBeenCalledWith(expect.objectContaining({ path: '/work/report.md' }))
  })
})
