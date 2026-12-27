// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'

import { $previewHudTucked } from '@/store/preview-shell'

import { PreviewUnifiedHeader, type PreviewUnifiedHeaderProps } from './preview-header'

function makeProps(overrides: Partial<PreviewUnifiedHeaderProps> = {}): PreviewUnifiedHeaderProps {
  return {
    canEdit: true,
    canExport: true,
    dismissLabel: 'Back to chat',
    expanded: false,
    expandKind: 'sheet',
    modes: [
      { active: true, id: 'rendered', label: 'PREVIEW', onSelect: vi.fn(), shortLabel: 'Prev' },
      { active: false, id: 'source', label: 'SOURCE', onSelect: vi.fn(), shortLabel: 'Src' }
    ],
    onCloseAllTabs: vi.fn(),
    onCloseTab: vi.fn(),
    onCopyPath: vi.fn(),
    onDismiss: vi.fn(),
    onDownload: vi.fn(),
    onEdit: vi.fn(),
    onExport: vi.fn(),
    onOpenGithub: vi.fn(),
    onReload: vi.fn(),
    onSelectTab: vi.fn(),
    onToggleExpand: vi.fn(),
    standaloneUrl: 'https://preview.example.test/demos/canvas.html',
    tabs: [
      { active: true, closeable: true, id: 'preview-tile:a', title: 'canvas.html' },
      { active: false, closeable: true, id: 'preview-tile:b', title: 'report.md' }
    ],
    title: 'canvas.html',
    variant: 'hud',
    zoom: {
      onActual: vi.fn(),
      onFit: vi.fn(),
      onZoomIn: vi.fn(),
      onZoomOut: vi.fn(),
      resolvedMode: 'fit',
      scalePercent: 40
    },
    ...overrides
  }
}

afterEach(() => {
  cleanup()
  $previewHudTucked.set(false)
})

describe('PreviewUnifiedHeader Variant C (HUD)', () => {
  it('renders floating left/right pills with 44px touch targets', () => {
    const { container } = render(<PreviewUnifiedHeader {...makeProps()} />)
    const root = container.querySelector('[data-preview-header]')!

    expect(root.getAttribute('data-preview-header-variant')).toBe('hud')
    expect(container.querySelector('[data-preview-hud-left]')).not.toBeNull()
    expect(container.querySelector('[data-preview-hud-right]')).not.toBeNull()
    expect(container.querySelector('[data-preview-dismiss]')).not.toBeNull()
    expect(screen.getByText('canvas.html')).toBeTruthy()
    expect(screen.getByText('▾2')).toBeTruthy()
    expect(container.querySelector('[data-preview-expand]')?.textContent).toBe('⛶')

    for (const button of root.querySelectorAll<HTMLButtonElement>('button')) {
      expect(button.className).toContain('min-h-11')
      expect(button.className).toMatch(/min-w-11|max-w-48|min-w-0/)
    }
  })

  it('opens the tab switcher on click only and supports per-tab close and Close all', () => {
    const props = makeProps()
    const { container } = render(<PreviewUnifiedHeader {...props} />)
    const trigger = container.querySelector<HTMLButtonElement>('[data-preview-tab-trigger]')!

    fireEvent.mouseEnter(trigger)
    expect(container.querySelector('[data-preview-popover="tabs"]')).toBeNull()

    fireEvent.click(trigger)
    expect(trigger.getAttribute('aria-expanded')).toBe('true')
    expect(screen.getByText('2 open previews')).toBeTruthy()

    const closeButtons = container.querySelectorAll<HTMLButtonElement>('[data-preview-tab-close]')
    expect(closeButtons).toHaveLength(2)
    expect(closeButtons[0].getAttribute('aria-label')).toBe('Close canvas.html')
    expect(closeButtons[0].className).toContain('size-11')

    fireEvent.click(closeButtons[1])
    expect(props.onCloseTab).toHaveBeenCalledWith('preview-tile:b')

    fireEvent.click(container.querySelector('[data-preview-close-all]')!)
    expect(props.onCloseAllTabs).toHaveBeenCalledOnce()
    expect(container.querySelector('[data-preview-popover="tabs"]')).toBeNull()
  })

  it('keeps aria-expanded on the zoom trigger and aria-pressed only on Fit/1:1 buttons', () => {
    const props = makeProps()
    const { container } = render(<PreviewUnifiedHeader {...props} />)
    const trigger = container.querySelector<HTMLButtonElement>('[data-preview-zoom-trigger]')!

    expect(trigger.getAttribute('aria-expanded')).toBe('false')
    expect(trigger.hasAttribute('aria-pressed')).toBe(false)

    fireEvent.click(trigger)
    expect(trigger.getAttribute('aria-expanded')).toBe('true')
    expect(trigger.hasAttribute('aria-pressed')).toBe(false)

    const fit = container.querySelector<HTMLButtonElement>('[data-preview-zoom-fit]')!
    const actual = container.querySelector<HTMLButtonElement>('[data-preview-zoom-actual]')!

    expect(fit.getAttribute('aria-pressed')).toBe('true')
    expect(actual.getAttribute('aria-pressed')).toBe('false')
    expect(fit.textContent).toBe('Fit')
    expect(actual.textContent).toBe('1:1')

    fireEvent.click(fit)
    expect(props.zoom!.onFit).toHaveBeenCalledOnce()
    fireEvent.click(actual)
    expect(props.zoom!.onActual).toHaveBeenCalledOnce()
    fireEvent.click(container.querySelector('[data-preview-zoom-in]')!)
    expect(props.zoom!.onZoomIn).toHaveBeenCalledOnce()
    fireEvent.click(container.querySelector('[data-preview-zoom-out]')!)
    expect(props.zoom!.onZoomOut).toHaveBeenCalledOnce()
  })

  it('tucks both pills into a single HUD reveal chip and closes popovers', () => {
    const props = makeProps()
    const { container } = render(<PreviewUnifiedHeader {...props} />)

    fireEvent.click(container.querySelector('[data-preview-tab-trigger]')!)
    fireEvent.click(container.querySelector('[data-preview-hud-tuck]')!)

    expect($previewHudTucked.get()).toBe(true)
    expect(container.querySelector('[data-preview-hud-left]')).toBeNull()
    expect(container.querySelector('[data-preview-hud-right]')).toBeNull()
    expect(container.querySelector('[data-preview-popover]')).toBeNull()

    const reveal = container.querySelector<HTMLButtonElement>('[data-preview-hud-reveal]')!
    expect(reveal.textContent).toBe('HUD ▾')
    expect(reveal.className).toContain('min-h-11')

    fireEvent.click(reveal)
    expect($previewHudTucked.get()).toBe(false)
    expect(container.querySelector('[data-preview-hud-left]')).not.toBeNull()
    expect(container.querySelector('[data-preview-hud-right]')).not.toBeNull()
  })

  it('lists canonical More actions without dead Webapp Console/DevTools rows', () => {
    const props = makeProps()
    const { container } = render(<PreviewUnifiedHeader {...props} />)
    const trigger = container.querySelector<HTMLButtonElement>('[data-preview-more-trigger]')!

    expect(trigger.getAttribute('aria-label')).toBe('More actions')
    fireEvent.click(trigger)

    const labels = [...container.querySelectorAll('[data-preview-more-item]')].map(node => node.textContent)
    expect(labels.join(' ')).toContain('Open in standalone tab')
    expect(labels.join(' ')).toContain('Reload')
    expect(labels.join(' ')).toContain('Edit')
    expect(labels.join(' ')).toContain('Export')
    expect(labels.join(' ')).toContain('Open on GitHub')
    expect(labels.join(' ')).toContain('Download')
    expect(labels.join(' ')).toContain('Copy path')
    expect(labels.join(' ')).not.toMatch(/Console|DevTools/)

    fireEvent.click(container.querySelector('[data-preview-more-item="copy-path"]')!)
    expect(props.onCopyPath).toHaveBeenCalledOnce()
    expect(container.querySelector('[data-preview-popover="more"]')).toBeNull()
  })

  it('never clips the HUD left pill so the tabs popover can overhang it', () => {
    const { container } = render(<PreviewUnifiedHeader {...makeProps()} />)
    const left = container.querySelector<HTMLElement>('[data-preview-hud-left]')!

    expect(left.style.overflow).not.toBe('hidden')
    expect(left.style.overflow).toBe('')

    const trigger = container.querySelector<HTMLElement>('[data-preview-tab-trigger]')!
    const anchor = trigger.parentElement!
    expect(anchor.className).toContain('relative')
    expect(anchor.className).toContain('min-w-0')
    expect(trigger.className).toContain('min-w-0')
    expect(trigger.className).toContain('max-w-full')
    expect(trigger.className).toContain('overflow-hidden')

    fireEvent.click(trigger)
    expect(container.querySelector('[data-preview-popover="tabs"]')).not.toBeNull()
  })

  it('keeps the More popover open when a nested menu trigger is clicked inside its actions', () => {
    const props = makeProps({
      actions: (
        <>
          <button aria-haspopup="menu" data-testid="nested-export" type="button">
            Export
          </button>
          <button data-testid="plain-action" type="button">
            Plain
          </button>
        </>
      )
    })
    const { container } = render(<PreviewUnifiedHeader {...props} />)

    fireEvent.click(container.querySelector('[data-preview-more-trigger]')!)
    expect(container.querySelector('[data-preview-popover="more"]')).not.toBeNull()

    fireEvent.click(screen.getByTestId('nested-export'))
    expect(container.querySelector('[data-preview-popover="more"]')).not.toBeNull()

    fireEvent.click(screen.getByTestId('plain-action'))
    expect(container.querySelector('[data-preview-popover="more"]')).toBeNull()
  })

  it('closes a popover on Escape', () => {
    const { container } = render(<PreviewUnifiedHeader {...makeProps()} />)
    fireEvent.click(container.querySelector('[data-preview-more-trigger]')!)
    expect(container.querySelector('[data-preview-popover="more"]')).not.toBeNull()
    fireEvent.keyDown(globalThis.document, { key: 'Escape' })
    expect(container.querySelector('[data-preview-popover="more"]')).toBeNull()
  })
})

describe('PreviewUnifiedHeader Desktop bar', () => {
  it('renders a 40px title-only bar with segmented modes and Theater expand labels', () => {
    const props = makeProps({ expandKind: 'theater', variant: 'desktop' })
    const { container, rerender } = render(<PreviewUnifiedHeader {...props} />)
    const root = container.querySelector('[data-preview-header]')!

    expect(root.className).toContain('h-10')
    expect(root.getAttribute('data-preview-header-variant')).toBe('desktop')
    expect(container.querySelector('[data-preview-tab-trigger]')).toBeNull()
    expect(container.querySelector('[data-preview-header-title]')?.textContent).toBe('canvas.html')
    expect(container.querySelectorAll('[data-preview-mode]')).toHaveLength(2)
    expect(container.querySelector('[data-preview-mode="rendered"]')?.getAttribute('aria-pressed')).toBe('true')
    expect(container.querySelector('[data-preview-expand]')?.textContent).toBe('Expand')

    fireEvent.click(container.querySelector('[data-preview-expand]')!)
    expect(props.onToggleExpand).toHaveBeenCalledOnce()

    rerender(<PreviewUnifiedHeader {...props} expanded />)
    expect(container.querySelector('[data-preview-expand]')?.textContent).toBe('Restore size')
    expect(container.querySelector('[data-preview-expand]')?.getAttribute('aria-pressed')).toBe('true')
  })
})
