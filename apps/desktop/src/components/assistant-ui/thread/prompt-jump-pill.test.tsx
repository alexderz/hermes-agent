import { readFileSync } from 'node:fs'
import { dirname, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'

import { cleanup, fireEvent, render } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'

import { triggerHaptic } from '@/lib/haptics'
import { $outlineSessionId } from '@/store/outline-sheet'
import { $promptJumpBySession, onPromptJumpRequest, type PromptJumpEntry } from '@/store/prompt-jump'
import { $hideThreadTimeline } from '@/store/thread-timeline'

import { PromptJumpPill } from './prompt-jump-pill'

vi.mock('@/lib/haptics', () => ({ triggerHaptic: vi.fn() }))

const css = readFileSync(resolve(dirname(fileURLToPath(import.meta.url)), '../../../styles.css'), 'utf8')

const entry = (patch: Partial<PromptJumpEntry> = {}): PromptJumpEntry => ({
  visible: true,
  phase: 'idle',
  targetId: 'prompt-1',
  preview: 'Ship the footer label before the quota row wraps',
  previewKind: 'text',
  ...patch
})

function renderPill(patch: Partial<PromptJumpEntry> = {}, props: Partial<Parameters<typeof PromptJumpPill>[0]> = {}) {
  $promptJumpBySession.set({ 'session-1': entry(patch) })

  return render(
    <div
      style={{ ['--sticky-human-top' as string]: '0.23rem' }}
    >
      <PromptJumpPill hud={false} paneVisible sessionId="session-1" topPillMode {...props} />
    </div>
  )
}

afterEach(() => {
  cleanup()
  $promptJumpBySession.set({})
  $hideThreadTimeline.set(false)
  vi.clearAllMocks()
})

describe('PromptJumpPill', () => {
  it('names the full preview, keeps the arrow decorative, and reuses the bottom pill footprint', () => {
    const view = renderPill()
    const button = view.container.querySelector<HTMLButtonElement>('.thread-jump-button[data-edge="top"]')

    expect(button).toBeTruthy()
    expect(button?.tagName).toBe('BUTTON')
    expect(button?.className).toContain('thread-jump-button')
    expect(button?.className).toContain('absolute')
    expect(button?.className).toContain('left-1/2')
    expect(button?.className).toContain('z-20')
    expect(button?.className).toContain('h-8')
    expect(button?.className).toContain('[-webkit-app-region:no-drag]')
    expect(button?.className).not.toContain('thread-jump-button-top')
    expect(button?.getAttribute('data-rail')).toBe('on')
    expect(button?.getAttribute('aria-label')).toBe(
      'Jump up to prompt: Ship the footer label before the quota row wraps'
    )
    expect(button?.textContent).toContain('↑')
    expect(button?.textContent).toContain('Ship the footer label before the quota row wraps')
    expect(button?.querySelector('.truncate')?.textContent).toBe('Ship the footer label before the quota row wraps')
    expect(button?.querySelector('[aria-hidden="true"]')?.textContent).toBe('↑')
    expect(button?.tabIndex).toBe(0)
    expect(button?.getAttribute('aria-hidden')).not.toBe('true')
    expect(button?.hasAttribute('disabled')).toBe(false)

    $hideThreadTimeline.set(true)
    view.rerender(
      <PromptJumpPill hud={false} paneVisible sessionId="session-1" topPillMode />
    )
    expect(view.container.querySelector('[data-edge="top"]')?.getAttribute('data-rail')).toBe('off')
  })

  it('keeps the preview and shows a half-rem disc while loading', () => {
    const view = renderPill({ phase: 'loading' })
    const button = view.container.querySelector<HTMLButtonElement>('[data-edge="top"]')
    const disc = button?.querySelector<HTMLElement>('[data-prompt-jump-disc]')

    expect(button?.getAttribute('aria-busy')).toBe('true')
    expect(button?.textContent).toContain('Ship the footer label before the quota row wraps')
    expect(button?.textContent).not.toContain('Loading earlier prompt')
    expect(button?.getAttribute('aria-label')).toBe(
      'Jump up to prompt: Ship the footer label before the quota row wraps'
    )
    expect(disc?.getAttribute('aria-hidden')).toBe('true')
    expect(disc?.style.width).toBe('0.5rem')
    expect(disc?.style.height).toBe('0.5rem')
    expect(disc?.style.backgroundColor.toLowerCase()).toBe('currentcolor')
    expect(button?.className).toContain('h-8')
  })

  it('stays in the tree when held, without the disabled attribute', () => {
    const view = renderPill({}, { held: true })
    const button = view.container.querySelector<HTMLButtonElement>('[data-edge="top"]')

    expect(button?.getAttribute('aria-disabled')).toBe('true')
    expect(button?.hasAttribute('disabled')).toBe(false)
    expect(button?.textContent).toContain('Ship the footer label before the quota row wraps')

    fireEvent.click(button!)
    expect(triggerHaptic).not.toHaveBeenCalled()
  })

  it('activates from click, Enter, and Space, and hides from tab order otherwise', () => {
    const jumps = vi.fn()
    const unsubscribe = onPromptJumpRequest(jumps, 'session-1')
    const view = renderPill()
    const button = view.container.querySelector<HTMLButtonElement>('[data-edge="top"]')!

    fireEvent.keyDown(button, { key: 'Enter' })
    fireEvent.keyDown(button, { key: ' ' })
    fireEvent.click(button)
    expect(jumps).toHaveBeenCalledTimes(3)
    expect(triggerHaptic).toHaveBeenCalledWith('selection')
    unsubscribe()

    view.rerender(<PromptJumpPill hud paneVisible sessionId="session-1" topPillMode />)
    const hidden = view.container.querySelector<HTMLButtonElement>('[data-edge="top"]')
    expect(hidden?.getAttribute('aria-hidden')).toBe('true')
    expect(hidden?.tabIndex).toBe(-1)

    view.rerender(<PromptJumpPill hud={false} paneVisible={false} sessionId="session-1" topPillMode />)
    expect(view.container.querySelector<HTMLButtonElement>('[data-edge="top"]')?.tabIndex).toBe(-1)
  })

  it('localizes attachment and earlier stand-ins in the text node and the name together', () => {
    const view = renderPill({ preview: '', previewKind: 'attachment', targetId: 'chip-1' })
    const button = () => view.container.querySelector<HTMLButtonElement>('[data-edge="top"]')

    expect(button()?.textContent).toContain('↑')
    expect(button()?.textContent).toContain('Attachment')
    expect(button()?.getAttribute('aria-label')).toBe('Jump up to prompt: Attachment')

    $promptJumpBySession.set({
      'session-1': entry({ preview: '', previewKind: 'earlier', targetId: null })
    })
    view.rerender(<PromptJumpPill hud={false} paneVisible sessionId="session-1" topPillMode />)
    expect(button()?.textContent).toContain('Earlier prompt')
    expect(button()?.getAttribute('aria-label')).toBe('Jump up to prompt: Earlier prompt')

    $promptJumpBySession.set({
      'session-1': entry({ preview: 'Check the clamp', previewKind: 'text', targetId: 'prompt-2' })
    })
    view.rerender(<PromptJumpPill hud={false} paneVisible sessionId="session-1" topPillMode />)
    expect(button()?.textContent).toContain('Check the clamp')
    expect(button()?.getAttribute('aria-label')).toBe('Jump up to prompt: Check the clamp')
  })

  it('cancels a long-press when the session changes or the pill unmounts', () => {
    vi.useFakeTimers()
    $outlineSessionId.set(null)
    const view = renderPill()
    const button = view.container.querySelector<HTMLButtonElement>('[data-edge="top"]')!

    fireEvent.pointerDown(button, { clientX: 4, clientY: 4 })
    view.rerender(<PromptJumpPill hud={false} paneVisible sessionId="session-2" topPillMode />)
    vi.advanceTimersByTime(500)
    expect($outlineSessionId.get()).toBeNull()

    view.rerender(<PromptJumpPill hud={false} paneVisible sessionId="session-1" topPillMode />)
    fireEvent.pointerDown(view.container.querySelector<HTMLButtonElement>('[data-edge="top"]')!, { clientX: 4, clientY: 4 })
    view.unmount()
    vi.advanceTimersByTime(500)
    expect($outlineSessionId.get()).toBeNull()
    vi.useRealTimers()
  })

  it('ships Variant B caps and top-edge motion only when the reader allows motion', () => {
    const narrow = css.slice(css.indexOf('@media (max-width: 839.98px)'))
    expect(narrow).toContain('.thread-jump-button[data-edge="top"][data-rail="on"]')
    expect(narrow).toContain('max-width: 14.5rem')
    expect(narrow).toContain('.thread-jump-button[data-edge="top"][data-rail="off"]')
    expect(narrow).toContain('max-width: 18rem')

    const wide = css.slice(css.indexOf('@media (min-width: 840px)'))
    expect(wide).toContain('.thread-jump-button[data-edge="top"][data-rail="on"]')
    expect(wide).toContain('.thread-jump-button[data-edge="top"][data-rail="off"]')
    expect(wide).toContain('max-width: 28rem')

    const motion = css.slice(css.indexOf('@media (prefers-reduced-motion: no-preference)'))
    const motionBlock = motion.slice(0, motion.indexOf('@media', 10) === -1 ? motion.length : motion.indexOf('@media', 10))
    expect(motion).toContain('@keyframes thread-jump-in-top')
    expect(motion).toContain('@keyframes thread-jump-out-top')
    expect(css.indexOf('@keyframes thread-jump-in-top')).toBeGreaterThan(css.indexOf('prefers-reduced-motion: no-preference'))
    expect(motionBlock).toContain('translateX(-50%) translateY(-0.3rem)')
    expect(motionBlock).toContain('translateX(-50%) translateY(0)')
    expect(css).not.toContain('thread-jump-button-top')
  })
})
