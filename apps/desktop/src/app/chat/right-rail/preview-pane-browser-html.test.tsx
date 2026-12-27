import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { $connection } from '@/store/session'

import { PreviewPane } from './preview-pane'

describe('PreviewPane browser-hosted HTML files', () => {
  const desktopWindow = window as unknown as { hermesDesktop?: Window['hermesDesktop'] }

  beforeEach(() => {
    globalThis.document.documentElement.dataset.hermesDesktopHost = 'browser'
    $connection.set({ connectionId: 'local', mode: 'remote', profile: 'default' } as never)
    vi.stubGlobal('requestAnimationFrame', (callback: FrameRequestCallback) =>
      window.setTimeout(() => callback(Date.now()), 0)
    )
    vi.stubGlobal('cancelAnimationFrame', (id: number) => window.clearTimeout(id))
    vi.stubGlobal('__HERMES_BASE_PATH__', '')
    vi.stubGlobal('__HERMES_UI_SURFACE__', 'webapp')
  })

  afterEach(() => {
    cleanup()
    globalThis.document.documentElement.removeAttribute('data-hermes-desktop-host')
    $connection.set(null)
    delete desktopWindow.hermesDesktop
    vi.unstubAllGlobals()
  })

  it('loads a browser-hosted file HTML preview with no preloaded data URL through the authenticated full read', async () => {
    const html =
      '<!doctype html><html><body><h1>Full read works</h1><script>document.body.dataset.ran="1"</script></body></html>'
    const reads: string[] = []
    const api = vi.fn(async (req: { path: string }) => {
      if (req.path.startsWith('/api/fs/read-text')) {
        reads.push(req.path)

        return { binary: false, byteSize: html.length, mimeType: 'text/html', path: '/srv/live.html', text: html }
      }

      return {}
    })
    const watchPreviewFile = vi.fn(async () => ({ id: 'browser-watch-live', path: '/srv/live.html' }))
    const stopPreviewFileWatch = vi.fn(async () => true)
    const onPreviewFileChanged = vi.fn(() => () => undefined)

    desktopWindow.hermesDesktop = {
      api,
      onPreviewFileChanged,
      stopPreviewFileWatch,
      watchPreviewFile
    } as unknown as Window['hermesDesktop']

    let rendered!: ReturnType<typeof render>

    await act(async () => {
      rendered = render(
        <PreviewPane
          tabId="file:/srv/live.html"
          target={{
            kind: 'file',
            label: 'live.html',
            path: '/srv/live.html',
            previewKind: 'html',
            renderMode: 'preview',
            source: '/srv/live.html',
            url: 'file:///srv/live.html'
          }}
        />
      )
    })

    expect(rendered.container.querySelector('iframe[src^="file:"]')).toBeNull()
    await waitFor(() => expect(reads.some(path => path.includes('full_html=true'))).toBe(true))

    const iframe = rendered.container.querySelector('iframe') as HTMLIFrameElement

    expect(iframe).toBeInstanceOf(HTMLIFrameElement)
    expect(iframe.getAttribute('src')).toBe(`${window.location.origin}/assets/webapp-preview.html`)
    expect(iframe.getAttribute('sandbox')).toBe('allow-scripts')
    expect(iframe.getAttribute('srcdoc')).toBeNull()

    const posted: unknown[] = []
    Object.defineProperty(iframe, 'contentWindow', {
      configurable: true,
      value: { postMessage: (msg: unknown) => posted.push(msg) }
    })

    await act(async () => {
      iframe.dispatchEvent(new Event('load'))
    })

    await waitFor(() =>
      expect(posted).toContainEqual(
        expect.objectContaining({
          html: expect.stringContaining('Full read works'),
          type: 'hermes-preview-document'
        })
      )
    )

    rendered.unmount()
  })

  it('shows a visible error with retry when a transient browser-hosted HTML full read fails', async () => {
    let fail = true
    const reads: string[] = []
    const api = vi.fn(async (req: { path: string }) => {
      if (req.path.startsWith('/api/fs/read-text')) {
        reads.push(req.path)

        if (fail) {
          throw new Error('gateway read failed')
        }

        return {
          binary: false,
          byteSize: 28,
          mimeType: 'text/html',
          path: '/srv/broken.html',
          text: '<h1>Recovered</h1>'
        }
      }

      return {}
    })

    desktopWindow.hermesDesktop = { api } as unknown as Window['hermesDesktop']

    let rendered!: ReturnType<typeof render>

    await act(async () => {
      rendered = render(
        <PreviewPane
          tabId="file:/srv/broken.html"
          target={{
            kind: 'file',
            label: 'broken.html',
            path: '/srv/broken.html',
            previewKind: 'html',
            renderMode: 'preview',
            source: '/srv/broken.html',
            transient: true,
            url: 'file:///srv/broken.html'
          }}
        />
      )
    })

    await waitFor(() => expect(rendered.container.textContent).toContain('Preview unavailable'))
    expect(rendered.container.querySelector('iframe')).toBeNull()
    expect(reads).toHaveLength(1)

    fail = false
    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: 'Try again' }))
    })

    await waitFor(() => expect(reads).toHaveLength(2))
    const iframe = rendered.container.querySelector('iframe') as HTMLIFrameElement

    expect(iframe).toBeInstanceOf(HTMLIFrameElement)
    expect(iframe.getAttribute('src')).toBe(`${window.location.origin}/assets/webapp-preview.html`)
    rendered.unmount()
  })

  it('falls back to the authenticated full read when a preloaded HTML data URL is not decodable', async () => {
    const reads: string[] = []
    const api = vi.fn(async (req: { path: string }) => {
      if (req.path.startsWith('/api/fs/read-text')) {
        reads.push(req.path)

        return {
          binary: false,
          byteSize: 32,
          mimeType: 'text/html',
          path: '/srv/corrupt.html',
          text: '<h1>Repaired document</h1>'
        }
      }

      return {}
    })

    desktopWindow.hermesDesktop = { api } as unknown as Window['hermesDesktop']

    let rendered!: ReturnType<typeof render>

    await act(async () => {
      rendered = render(
        <PreviewPane
          tabId="file:/srv/corrupt.html"
          target={{
            dataUrl: 'data:text/html;base64,***not-base64***',
            kind: 'file',
            label: 'corrupt.html',
            path: '/srv/corrupt.html',
            previewKind: 'html',
            source: '/srv/corrupt.html',
            url: 'file:///srv/corrupt.html'
          }}
        />
      )
    })

    await waitFor(() => expect(reads.some(path => path.includes('full_html=true'))).toBe(true))
    expect(rendered.container.textContent).not.toContain('Loading preview')
    const iframe = rendered.container.querySelector('iframe') as HTMLIFrameElement

    expect(iframe).toBeInstanceOf(HTMLIFrameElement)
    expect(iframe.getAttribute('src')).toBe(`${window.location.origin}/assets/webapp-preview.html`)
    rendered.unmount()
  })

  it('renders an isolated preview-origin mount when the mount API is active and revokes it on unmount', async () => {
    const mountId = 'a1b2c3d4e5f60718293a4b5c6d7e8f90'
    const origin = `https://${mountId}.preview.example.test`
    const requests: { method?: string; path: string }[] = []
    const api = vi.fn(async (req: { method?: string; path: string }) => {
      requests.push(req)

      if (req.path === '/api/preview/mounts') {
        return {
          entry_hints: { declared_canvas_height: 500, declared_canvas_width: 900, has_viewport_meta: false },
          entry_rel_path: 'demos/canvas.html',
          idle_ttl_seconds: 86_400,
          mime_type: 'text/html',
          mode: 'mount',
          mount_id: mountId,
          preview_origin: origin,
          preview_url: `${origin}/demos/canvas.html`,
          single_file_only: false
        }
      }

      if (req.path === `/api/preview/mounts/${mountId}`) {
        return { revoked: true }
      }

      if (req.path.startsWith('/api/fs/read-text')) {
        return { binary: false, byteSize: 20, mimeType: 'text/html', path: '/srv/canvas.html', text: '<h1>c</h1>' }
      }

      return {}
    })

    desktopWindow.hermesDesktop = { api } as unknown as Window['hermesDesktop']

    let rendered!: ReturnType<typeof render>

    await act(async () => {
      rendered = render(
        <PreviewPane
          tabId="file:/srv/canvas.html"
          target={{
            kind: 'file',
            label: 'canvas.html',
            path: '/srv/canvas.html',
            previewKind: 'html',
            renderMode: 'preview',
            source: '/srv/canvas.html',
            url: 'file:///srv/canvas.html'
          }}
        />
      )
    })

    await waitFor(() => expect(rendered.container.querySelector('[data-preview-mount-frame]')).not.toBeNull())
    const frame = rendered.container.querySelector('iframe[data-preview-mount-iframe]') as HTMLIFrameElement

    expect(frame.getAttribute('src')).toBe(`${origin}/demos/canvas.html`)
    expect(frame.getAttribute('sandbox')).toBe(
      'allow-scripts allow-same-origin allow-forms allow-downloads allow-popups allow-modals'
    )
    expect(requests.some(req => req.method === 'POST' && req.path === '/api/preview/mounts')).toBe(true)

    rendered.unmount()
    await waitFor(() =>
      expect(requests.some(req => req.method === 'DELETE' && req.path === `/api/preview/mounts/${mountId}`)).toBe(true)
    )
  })

  it('binds stage geometry after an async mount resolves so Fit is not a 1x1 collapse', async () => {
    const mountId = 'b1c2d3e4f5a60718293a4b5c6d7e8f90'
    const origin = `https://${mountId}.preview.example.test`
    const api = vi.fn(async (req: { method?: string; path: string }) => {
      if (req.path === '/api/preview/mounts') {
        return {
          entry_hints: { declared_canvas_height: 500, declared_canvas_width: 900, has_viewport_meta: false },
          entry_rel_path: 'demos/canvas.html',
          idle_ttl_seconds: 86_400,
          mime_type: 'text/html',
          mode: 'mount',
          mount_id: mountId,
          preview_origin: origin,
          preview_url: `${origin}/demos/canvas.html`,
          single_file_only: false
        }
      }

      if (req.path === `/api/preview/mounts/${mountId}`) {
        return { revoked: true }
      }

      return {}
    })

    desktopWindow.hermesDesktop = { api } as unknown as Window['hermesDesktop']
    const rectSpy = vi.spyOn(HTMLElement.prototype, 'getBoundingClientRect').mockImplementation(
      () =>
        ({
          bottom: 680,
          height: 680,
          left: 0,
          right: 360,
          toJSON: () => ({}),
          top: 0,
          width: 360,
          x: 0,
          y: 0
        }) as DOMRect
    )

    let rendered!: ReturnType<typeof render>

    try {
      await act(async () => {
        rendered = render(
          <PreviewPane
            tabId="file:/srv/canvas.html"
            target={{
              kind: 'file',
              label: 'canvas.html',
              path: '/srv/canvas.html',
              previewKind: 'html',
              renderMode: 'preview',
              source: '/srv/canvas.html',
              url: 'file:///srv/canvas.html'
            }}
          />
        )
      })

      await waitFor(() => expect(rendered.container.querySelector('[data-preview-mount-stage]')).not.toBeNull())
      const stage = rendered.container.querySelector<HTMLElement>('[data-preview-mount-stage]')!
      const clip = rendered.container.querySelector<HTMLElement>('[data-preview-clip-wrapper]')!
      const frame = rendered.container.querySelector<HTMLIFrameElement>('iframe[data-preview-mount-iframe]')!

      expect(parseFloat(stage.style.width)).toBeGreaterThan(0)
      expect(parseFloat(clip.style.width)).toBeGreaterThan(0)
      expect(parseFloat(clip.style.height)).toBeGreaterThan(0)
      expect(clip.style.width).not.toBe('1px')
      expect(clip.style.height).not.toBe('1px')
      expect(frame.style.transform).toMatch(/^scale\(/)
      expect(frame.style.transform).not.toBe('scale(1)')

      rendered.unmount()
    } finally {
      rectSpy.mockRestore()
    }
  })
})
