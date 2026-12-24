import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'

import { I18nProvider } from '@/i18n'
import { IS_MAC } from '@/lib/keybinds/combo'
import { $previewTabs, closeRightRail } from '@/store/preview'

import { ComposerDirectiveActions } from './directive-actions'
import { refChipElement } from './rich-editor'

const desktopWindow = window as unknown as { hermesDesktop?: Window['hermesDesktop'] }

const openSession = vi.fn()

vi.mock('@/app/open-session', () => ({ openSession: (...args: unknown[]) => openSession(...args) }))

/** A live contenteditable holding real chips, with the watcher bound to it —
 *  the same pair both composers mount. */
function mountEditor(chips: { kind: string; value: string }[]) {
  const editor = document.createElement('div')

  editor.contentEditable = 'true'
  editor.append(...chips.map(chip => refChipElement(chip.kind, `\`${chip.value}\``)))
  document.body.append(editor)

  render(
    <I18nProvider configClient={null} initialLocale="en">
      <ComposerDirectiveActions editorRef={{ current: editor }} />
    </I18nProvider>
  )

  return editor
}

function chips(editor: HTMLElement, kind: string) {
  return Array.from(editor.querySelectorAll(`[data-ref-kind="${kind}"]`))
}

function clickChip(node: Element) {
  fireEvent.click(node)
}

/** The reference the visible action pill points at, or null when there is none. */
function pillValue() {
  return document.querySelector('[data-slot="composer-directive-action"]')?.getAttribute('data-value') ?? null
}

afterEach(() => {
  cleanup()
  document.body.replaceChildren()
  closeRightRail()
  delete desktopWindow.hermesDesktop
  openSession.mockReset()
  vi.useRealTimers()
})

describe('ComposerDirectiveActions', () => {
  it('opens a url in the in-app browser rather than navigating the app', async () => {
    const openExternal = vi.fn().mockResolvedValue(undefined)

    desktopWindow.hermesDesktop = { openExternal } as unknown as Window['hermesDesktop']

    const editor = mountEditor([{ kind: 'url', value: 'https://example.com/docs' }])

    clickChip(chips(editor, 'url')[0]!)
    fireEvent.click(screen.getByRole('button'))

    expect(openExternal).not.toHaveBeenCalled()
    await vi.waitFor(() => expect($previewTabs.get().at(-1)?.target.url).toBe('https://example.com/docs'))
    expect(pillValue()).toBeNull()
  })

  // Platform-specific on purpose (same rule as lib/external-link.test.tsx):
  // ⌘ on macOS, Ctrl elsewhere. The suite runs as non-mac.
  it('sends the pill to the system browser on the platform open-elsewhere modifier', () => {
    const openExternal = vi.fn().mockResolvedValue(undefined)

    desktopWindow.hermesDesktop = { openExternal } as unknown as Window['hermesDesktop']

    const editor = mountEditor([{ kind: 'url', value: 'https://example.com/docs' }])

    clickChip(chips(editor, 'url')[0]!)
    fireEvent.click(screen.getByRole('button'), IS_MAC ? { metaKey: true } : { ctrlKey: true })

    expect(openExternal).toHaveBeenCalledWith('https://example.com/docs')
    expect($previewTabs.get()).toHaveLength(0)
  })

  it('runs the kind-specific action — a session chip opens the session', async () => {
    const editor = mountEditor([{ kind: 'session', value: 'default/20260722_204335_d62c16' }])

    clickChip(chips(editor, 'session')[0]!)
    fireEvent.click(screen.getByRole('button'))
    // openSessionRef lazy-imports the navigator, so the call lands a tick later.
    await vi.waitFor(() =>
      expect(openSession).toHaveBeenCalledWith('20260722_204335_d62c16', expect.any(Function), 'tab')
    )
  })

  it('leaves kinds with no action alone', () => {
    const editor = mountEditor([{ kind: 'file', value: 'src/main.tsx' }])

    clickChip(chips(editor, 'file')[0]!)

    expect(pillValue()).toBeNull()
  })

  it('ignores hover over a chip', () => {
    const editor = mountEditor([{ kind: 'url', value: 'https://example.com' }])
    const chip = chips(editor, 'url')[0]!

    fireEvent.pointerOver(chip, { bubbles: true })
    expect(pillValue()).toBeNull()
  })

  it('switches from one chip to the next on click, and a second click closes it', () => {
    const editor = mountEditor([
      { kind: 'url', value: 'https://one.example' },
      { kind: 'url', value: 'https://two.example' }
    ])

    const [first, second] = chips(editor, 'url')

    clickChip(first!)
    expect(pillValue()).toBe('https://one.example')

    clickChip(second!)
    expect(pillValue()).toBe('https://two.example')

    clickChip(second!)
    expect(pillValue()).toBeNull()
  })

  it('stays open until an outside click or Escape dismisses it', () => {
    const editor = mountEditor([{ kind: 'url', value: 'https://example.com' }])
    const chip = chips(editor, 'url')[0]!

    clickChip(chip)
    expect(pillValue()).toBe('https://example.com')

    fireEvent.click(globalThis.document.body)
    expect(pillValue()).toBeNull()

    clickChip(chip)
    expect(pillValue()).toBe('https://example.com')

    fireEvent.keyDown(window, { key: 'Escape' })
    expect(pillValue()).toBeNull()
  })

  it('binds to the document so a late-attached editor still gets the affordance', () => {
    // The edit composer's editor isn't reliably in the DOM when the effect
    // first runs; a document listener that reads the editor lazily works
    // regardless — this is the whole reason it binds to document, not editor.
    const editor = document.createElement('div')

    editor.contentEditable = 'true'
    editor.append(refChipElement('url', '`https://late.example`'))

    render(
      <I18nProvider configClient={null} initialLocale="en">
        <ComposerDirectiveActions editorRef={{ current: editor }} />
      </I18nProvider>
    )

    // Editor attached AFTER mount.
    document.body.append(editor)
    clickChip(editor.querySelector('[data-ref-kind="url"]')!)

    expect(pillValue()).toBe('https://late.example')
  })

  it('divides chip coordinates by Webapp CSS zoom so the portalled pill stays directly above its chip', () => {
    window.document.documentElement.style.setProperty('--browser-ui-scale', '1.25')

    try {
      const editor = mountEditor([{ kind: 'url', value: 'https://zoomed.example' }])
      const chip = chips(editor, 'url')[0]! as HTMLElement

      Object.defineProperty(chip, 'currentCSSZoom', { configurable: true, value: 1.25 })
      vi.spyOn(chip, 'getBoundingClientRect').mockReturnValue(new DOMRect(500, 300, 150, 25))

      clickChip(chip)

      const pill = window.document.querySelector('[data-slot="composer-directive-action"]') as HTMLElement
      expect(pill.style.left).toBe('400px')
      expect(pill.style.top).toBe('240px')
    } finally {
      window.document.documentElement.style.removeProperty('--browser-ui-scale')
    }
  })
  it('closes the pill when the clicked chip is removed from the editor', async () => {
    const editor = mountEditor([{ kind: 'url', value: 'https://gone.example' }])
    const chip = chips(editor, 'url')[0]!

    clickChip(chip)
    expect(pillValue()).toBe('https://gone.example')

    chip.remove()
    await vi.waitFor(() => expect(pillValue()).toBeNull())
  })

  it('leaves Escape alone when an earlier handler already claimed it', () => {
    const editor = mountEditor([{ kind: 'url', value: 'https://example.com' }])
    const chip = chips(editor, 'url')[0]!

    clickChip(chip)
    expect(pillValue()).toBe('https://example.com')

    const claimed = new KeyboardEvent('keydown', { bubbles: true, cancelable: true, key: 'Escape' })
    claimed.preventDefault()
    window.dispatchEvent(claimed)
    expect(pillValue()).toBe('https://example.com')

    fireEvent.keyDown(window, { key: 'Escape' })
    expect(pillValue()).toBeNull()
  })
})
