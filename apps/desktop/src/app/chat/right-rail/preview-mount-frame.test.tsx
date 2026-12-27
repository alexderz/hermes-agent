// @vitest-environment jsdom
import { cleanup, fireEvent, render } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'

import type { PreviewMountActive } from '@/lib/preview-mounts'

import { PREVIEW_MOUNT_SANDBOX, PreviewMountFrame } from './preview-mount-frame'
import type { PreviewZoomController, PreviewZoomGeometry } from './use-preview-zoom'

const mount: PreviewMountActive = {
  entry_hints: { declared_canvas_height: 500, declared_canvas_width: 900, has_viewport_meta: false },
  entry_rel_path: 'demos/canvas.html',
  idle_ttl_seconds: 86_400,
  mime_type: 'text/html',
  mode: 'mount',
  mount_id: 'a1b2c3d4e5f60718293a4b5c6d7e8f90',
  preview_origin: 'https://preview.example.test',
  preview_url: 'https://preview.example.test/demos/canvas.html',
  single_file_only: false
}

const fitGeometry: PreviewZoomGeometry = {
  clipHeight: 680,
  clipWidth: 360,
  fit: true,
  frameHeight: 1700,
  frameWidth: 900,
  scale: 0.4,
  transform: 'scale(0.4)',
  virtualHeight: 1700,
  virtualWidth: 900
}

const actualGeometry: PreviewZoomGeometry = {
  clipHeight: 680,
  clipWidth: 900,
  fit: false,
  frameHeight: 680,
  frameWidth: 900,
  scale: 1,
  transform: 'none',
  virtualHeight: 680,
  virtualWidth: 900
}

function makeZoom(overrides: Partial<PreviewZoomController> = {}): PreviewZoomController {
  return {
    bumpReload: vi.fn(),
    containerCallbackRef: vi.fn(),
    geometry: fitGeometry,
    metrics: null,
    mode: 'auto',
    reloadNonce: 0,
    resolvedMode: 'fit',
    scalePercent: 40,
    setActual: vi.fn(),
    setCustomScale: vi.fn(),
    setFit: vi.fn(),
    zoomIn: vi.fn(),
    zoomOut: vi.fn(),
    ...overrides
  }
}

afterEach(cleanup)

describe('PreviewMountFrame', () => {
  it('sandboxes without either top-navigation flag', () => {
    const { container } = render(<PreviewMountFrame mount={mount} title="Canvas" zoom={makeZoom()} />)
    const frame = container.querySelector('iframe')!

    expect(frame.getAttribute('sandbox')).toBe(PREVIEW_MOUNT_SANDBOX)
    expect(frame.getAttribute('sandbox')).toContain(
      'allow-scripts allow-same-origin allow-forms allow-downloads allow-popups allow-modals'
    )
    expect(frame.getAttribute('sandbox')).not.toContain('allow-top-navigation')
    expect(frame.getAttribute('sandbox')).not.toContain('allow-top-navigation-by-user-activation')
  })

  it('renders the clipped wrapper inside the scrollable stage for Fit scaling', () => {
    const { container } = render(<PreviewMountFrame mount={mount} title="Canvas" zoom={makeZoom()} />)
    const stage = container.querySelector<HTMLElement>('[data-preview-mount-stage]')!
    const clip = container.querySelector<HTMLElement>('[data-preview-clip-wrapper]')!
    const frame = container.querySelector<HTMLIFrameElement>('iframe')!

    expect(stage.style.overflow).toBe('auto')
    expect(stage.style.position).toBe('relative')
    expect(clip.style.overflow).toBe('hidden')
    expect(clip.style.width).toBe('360px')
    expect(clip.style.height).toBe('680px')
    expect(frame.style.width).toBe('900px')
    expect(frame.style.height).toBe('1700px')
    expect(frame.style.transform).toBe('scale(0.4)')
    expect(frame.style.transformOrigin).toBe('0 0')
  })

  it('switches Fit -> 1:1 without remounting or reloading the iframe', () => {
    const { container, rerender } = render(<PreviewMountFrame mount={mount} title="Canvas" zoom={makeZoom()} />)
    const frame = container.querySelector('iframe')!
    const src = frame.getAttribute('src')

    rerender(
      <PreviewMountFrame
        mount={mount}
        title="Canvas"
        zoom={makeZoom({ geometry: actualGeometry, mode: 'actual', resolvedMode: 'actual', scalePercent: 100 })}
      />
    )

    expect(container.querySelector('iframe')).toBe(frame)
    expect(frame.getAttribute('src')).toBe(src)
    expect(frame.style.transform).toBe('none')
    expect(container.querySelector<HTMLElement>('[data-preview-clip-wrapper]')!.style.width).toBe('900px')
  })

  it('cache-busts the src when reloadNonce advances', () => {
    const { container, rerender } = render(<PreviewMountFrame mount={mount} title="Canvas" zoom={makeZoom()} />)

    expect(container.querySelector('iframe')!.getAttribute('src')).toBe(
      'https://preview.example.test/demos/canvas.html'
    )

    rerender(<PreviewMountFrame mount={mount} title="Canvas" zoom={makeZoom({ reloadNonce: 2 })} />)
    expect(container.querySelector('iframe')!.getAttribute('src')).toBe(
      'https://preview.example.test/demos/canvas.html?_hpr=2'
    )
  })

  it('shows the expired recovery card and invokes Reopen preview', () => {
    const onReopen = vi.fn()
    const { container, getByRole, getByText } = render(
      <PreviewMountFrame expired mount={mount} onReopen={onReopen} title="Canvas" zoom={makeZoom()} />
    )

    expect(getByText('Preview expired')).toBeTruthy()
    expect(container.querySelector('iframe')).toBeNull()
    fireEvent.click(getByRole('button', { name: 'Reopen preview' }))
    expect(onReopen).toHaveBeenCalledOnce()
  })
})
