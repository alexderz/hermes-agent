import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'

import { setAlwaysExternalLinks } from '@/store/external-links'
import { $previewTabs } from '@/store/preview'

import { LocalFilePreview, MarkdownPreview } from './preview-file'
import { usePreviewRuntime } from './preview-mount-frame'

// Behavior tests for the .md file preview renderer: input markdown goes
// through normalizeFilePreviewMath -> Streamdown (+ KaTeX math plugin) and must
// come out as real rendered elements, matching what the chat transcript
// renderer produces. Guards the regression where the preview was a bare
// Streamdown pass with no math plugin and no table/img/a components.
describe('MarkdownPreview', () => {
  afterEach(() => {
    cleanup()
  })

  it('renders block and inline math through KaTeX', () => {
    // KaTeX marks its output; raw "$" delimiters must be gone.
    const { container } = render(
      <MarkdownPreview
        text={'Formula:\n\n$$\nx = \\frac{-b \\pm \\sqrt{b^2-4ac}}{2a}\n$$\n\nInline $a^2 + b^2 = c^2$ too.'}
      />
    )

    expect(container.querySelector('.katex')).not.toBeNull()
    expect(screen.queryByText(/\$\$/)).toBeNull()
  })

  it('renders GFM tables with header and body cells', () => {
    const { container } = render(<MarkdownPreview text={'| h1 | h2 |\n| --- | --- |\n| a | b |'} />)

    const table = container.querySelector('table')
    expect(table).not.toBeNull()
    expect(table?.querySelector('thead th')?.textContent).toBe('h1')
    expect(table?.querySelector('tbody td')?.textContent).toBe('a')
  })

  it('renders images with alt text', () => {
    const { container } = render(<MarkdownPreview text={'![a chart](https://example.com/chart.png)'} />)

    const img = container.querySelector('img')
    expect(img?.getAttribute('alt')).toBe('a chart')
    expect(img?.getAttribute('src')).toBe('https://example.com/chart.png')
  })

  it('opens an https link in the in-app browser instead of a blank window', async () => {
    $previewTabs.set([])
    setAlwaysExternalLinks(false)
    render(<MarkdownPreview text={'[docs](https://example.com/docs)'} />)

    const anchor = screen.getByRole('link', { name: 'docs' })
    const click = new MouseEvent('click', { bubbles: true, cancelable: true })

    anchor.dispatchEvent(click)
    expect(click.defaultPrevented).toBe(true)

    await waitFor(() => {
      expect(
        $previewTabs.get().some(tab => tab.target.kind === 'url' && tab.target.url === 'https://example.com/docs')
      ).toBe(true)
    })
  })

  it('scrolls a table-of-contents link to its heading without changing the app route', () => {
    $previewTabs.set([])

    const hash = window.location.hash
    const scroll = vi.fn()

    HTMLElement.prototype.scrollIntoView = scroll

    const { container } = render(
      <MarkdownPreview text={'## Managed Tiered KV Cache\n\n[jump](#managed-tiered-kv-cache)'} />
    )

    const heading = container.querySelector('#managed-tiered-kv-cache')

    expect(heading?.tagName).toBe('H2')
    fireEvent.click(screen.getByRole('link', { name: 'jump' }))
    expect(scroll).toHaveBeenCalledTimes(1)
    expect(window.location.hash).toBe(hash)
    expect($previewTabs.get()).toEqual([])
  })

  it('scrolls to a heading whose TOC link uses a different Unicode normalization', () => {
    const scroll = vi.fn()

    HTMLElement.prototype.scrollIntoView = scroll

    render(<MarkdownPreview text={'## \u30D3\n\n[jump](#\u30D2\u3099)'} />)

    fireEvent.click(screen.getByRole('link', { name: 'jump' }))
    expect(scroll).toHaveBeenCalledTimes(1)
  })

  it('opens a relative markdown link as the sibling file', async () => {
    $previewTabs.set([])
    render(<MarkdownPreview filePath="/vault/notes/index.md" text={'[next](../other.md)'} />)

    fireEvent.click(screen.getByRole('link', { name: 'next' }))

    await waitFor(() => {
      expect($previewTabs.get().some(tab => tab.target.kind === 'file' && tab.target.path === '/vault/other.md')).toBe(
        true
      )
    })
  })

  it('does not navigate a scriptable link', () => {
    $previewTabs.set([])

    const { container } = render(<MarkdownPreview text={'[bad](javascript:alert(1))'} />)

    expect(container.querySelector('a[href^="javascript:"]')).toBeNull()
    expect($previewTabs.get()).toEqual([])
  })
})

function HeaderDownloadHarness({ sessionId }: { sessionId?: string }) {
  const rt = usePreviewRuntime({
    portal: true,
    reload: () => undefined,
    renderMode: undefined,
    sessionId,
    tabId: 'tab-download-1',
    target: {
      kind: 'file',
      label: 'SCHEMA_V3_LIVE.md',
      path: '/srv/docs/SCHEMA_V3_LIVE.md',
      previewKind: 'text',
      source: '/srv/docs/SCHEMA_V3_LIVE.md',
      url: 'file:///srv/docs/SCHEMA_V3_LIVE.md'
    }
  })

  return <>{rt.headerBar ?? rt.headerOverlay}</>
}

describe('Preview pane download wiring', () => {
  const previousDesktop = window.hermesDesktop

  afterEach(() => {
    cleanup()
    window.hermesDesktop = previousDesktop
  })

  it('wires Download into the unified preview header More menu with sessionId', async () => {
    const saveGatewayFile = vi.fn(async () => ({ saved: true }))
    window.hermesDesktop = { ...previousDesktop, saveGatewayFile } as never

    const { container } = render(<HeaderDownloadHarness sessionId="sess-preview-1" />)
    const more = container.querySelector<HTMLButtonElement>('[aria-label="More actions"]')
    expect(more).not.toBeNull()

    fireEvent.click(more!)
    const download = container.querySelector<HTMLButtonElement>('[data-preview-more-item="download"]')
    expect(download).not.toBeNull()

    await act(async () => {
      fireEvent.click(download!)
    })

    expect(saveGatewayFile).toHaveBeenCalledWith(
      expect.objectContaining({
        path: '/srv/docs/SCHEMA_V3_LIVE.md',
        sessionId: 'sess-preview-1'
      })
    )
  })

  it('offers Download as the primary action on the binary file warning empty state', async () => {
    const saveGatewayFile = vi.fn(async () => ({ saved: true }))
    window.hermesDesktop = { ...previousDesktop, saveGatewayFile } as never

    render(
      <LocalFilePreview
        reloadKey={0}
        sessionId="sess-bin-1"
        target={{
          binary: true,
          kind: 'file',
          label: 'archive.parquet',
          path: '/srv/data/archive.parquet',
          previewKind: 'binary',
          source: '/srv/data/archive.parquet',
          url: 'file:///srv/data/archive.parquet'
        }}
      />
    )

    const download = await screen.findByRole('button', { name: 'Download' })
    expect(screen.getByRole('button', { name: 'Preview anyway' })).toBeTruthy()
    expect(screen.getByRole('button', { name: 'Version history' })).toBeTruthy()

    await act(async () => {
      fireEvent.click(download)
    })

    expect(saveGatewayFile).toHaveBeenCalledWith(
      expect.objectContaining({
        path: '/srv/data/archive.parquet',
        sessionId: 'sess-bin-1'
      })
    )
  })

  it('offers Download alongside Preview anyway on the large file warning empty state', async () => {
    const saveGatewayFile = vi.fn(async () => ({ saved: true }))
    window.hermesDesktop = { ...previousDesktop, saveGatewayFile } as never

    render(
      <LocalFilePreview
        reloadKey={0}
        sessionId="sess-large-1"
        target={{
          byteSize: 12 * 1024 * 1024,
          kind: 'file',
          label: 'huge.log',
          large: true,
          path: '/srv/logs/huge.log',
          previewKind: 'text',
          source: '/srv/logs/huge.log',
          url: 'file:///srv/logs/huge.log'
        }}
      />
    )

    expect(await screen.findByRole('button', { name: 'Preview anyway' })).toBeTruthy()
    const download = screen.getByRole('button', { name: 'Download' })
    expect(screen.getByRole('button', { name: 'Version history' })).toBeTruthy()

    await act(async () => {
      fireEvent.click(download)
    })

    expect(saveGatewayFile).toHaveBeenCalledWith(
      expect.objectContaining({
        path: '/srv/logs/huge.log',
        sessionId: 'sess-large-1'
      })
    )
  })
})
