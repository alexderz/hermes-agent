// @vitest-environment jsdom
import { readFileSync } from 'node:fs'
import { dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'

import { cleanup, createEvent, fireEvent, render, screen } from '@testing-library/react'
import { MemoryRouter } from 'react-router'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { I18nProvider } from '@/i18n'
import { $touchPointer } from '@/lib/touch-interaction'
import { recordAction } from '@/store/desktop-metrics'
import { $shellChoice } from '@/store/shell-variant'

import { PortalPrimaryActions } from './portal-actions'

vi.mock('@/store/desktop-metrics', async importOriginal => {
  const actual = await importOriginal<Record<string, unknown>>()

  return { ...actual, recordAction: vi.fn() }
})

function wrap(ui: React.ReactNode) {
  return render(
    <MemoryRouter>
      <I18nProvider configClient={null} initialLocale="en">
        {ui}
      </I18nProvider>
    </MemoryRouter>
  )
}

const base = {
  busy: false,
  canSteer: false,
  canSubmit: true,
  cardWaiting: false,
  disabled: false,
  onQueue: vi.fn(),
  onStartConversation: vi.fn(),
  onStop: vi.fn()
}

beforeEach(() => {
  $shellChoice.set(true)
})

afterEach(() => {
  cleanup()
  $shellChoice.set(null)
  delete window.document.documentElement.dataset.hermesDesktopHost
  $touchPointer.set(false)
  vi.clearAllMocks()
})

function buttonLabels(): string[] {
  return screen.getAllByRole('button').map(button => button.getAttribute('aria-label') ?? '')
}

const STEER = 'Steer the current run'

function classTokens(button: HTMLElement): string[] {
  return button.className.split(/\s+/).filter(Boolean)
}

describe('PortalPrimaryActions (Yuna pixel parity)', () => {
  it('renders Send as an icon-only circle: no visible label, one arrow glyph', () => {
    wrap(<PortalPrimaryActions {...base} hasComposerPayload />)

    const send = screen.getByRole('button', { name: 'Send' })

    expect(send.className).toContain('portal-composer-send')
    expect(send.className).toContain('rounded-full')
    expect(send.textContent).toBe('')
    expect(send.querySelector('svg, .codicon')).toBeTruthy()
  })

  it('renders Talk to Hermes as a circle with the audio-waveform glyph, never a mic', () => {
    wrap(<PortalPrimaryActions {...base} hasComposerPayload={false} />)

    const talk = screen.getByRole('button', { name: 'Talk to Hermes' })

    expect(talk.className).toContain('portal-composer-talk')
    expect(talk.className).toContain('rounded-full')
    expect(talk.textContent).toBe('')
    expect(talk.querySelector('.codicon-mic')).toBeNull()
    expect(talk.querySelector('svg')).toBeTruthy()
  })

  it('renders Stop as its own high-contrast circle while a run is live', () => {
    wrap(<PortalPrimaryActions {...base} busy hasComposerPayload />)

    const stop = screen.getByRole('button', { name: 'Stop' })

    expect(stop.className).toContain('portal-composer-stop')
    expect(stop.className).toContain('rounded-full')
    expect(screen.queryByRole('button', { name: 'Send' })).toBeNull()
  })

  it('keeps Queue a 10px icon button right before Stop', () => {
    wrap(<PortalPrimaryActions {...base} busy hasComposerPayload />)

    const queue = screen.getByRole('button', { name: 'Queue message' })

    expect(queue.className).toContain('portal-composer-queue')
    fireEvent.click(queue)
    expect(base.onQueue).toHaveBeenCalledTimes(1)
  })

  it('keeps Stop the primary circle when a live turn has nothing to steer', () => {
    wrap(<PortalPrimaryActions {...base} busy hasComposerPayload={false} />)

    const stop = screen.getByRole('button', { name: 'Stop' })

    expect(classTokens(stop)).toContain('portal-composer-stop')
    expect(classTokens(stop)).toContain('rounded-full')
    expect(screen.queryByRole('button', { name: STEER })).toBeNull()
    expect(screen.queryByRole('button', { name: 'Queue message' })).toBeNull()
    expect(buttonLabels()).toEqual(['Stop'])
  })

  it('keeps Stop the primary circle when steer is allowed but no handler is wired', () => {
    wrap(<PortalPrimaryActions {...base} busy canSteer hasComposerPayload />)

    const stop = screen.getByRole('button', { name: 'Stop' })

    expect(classTokens(stop)).toContain('portal-composer-stop')
    expect(classTokens(stop)).not.toContain('portal-composer-stop-ghost')
    expect(screen.queryByRole('button', { name: STEER })).toBeNull()
    expect(buttonLabels()).toEqual(['Queue message', 'Stop'])
  })
})

describe('PortalPrimaryActions while steer is available', () => {
  const onSteer = vi.fn()
  const onStop = vi.fn()
  const onQueue = vi.fn()

  beforeEach(() => {
    onSteer.mockClear()
    onStop.mockClear()
    onQueue.mockClear()
  })

  function renderSteerable(overrides: Partial<React.ComponentProps<typeof PortalPrimaryActions>> = {}) {
    return wrap(
      <PortalPrimaryActions
        {...base}
        busy
        canSteer
        hasComposerPayload
        onQueue={onQueue}
        onSteer={onSteer}
        onStop={onStop}
        {...overrides}
      />
    )
  }

  it('renders Steer as the brand-blue primary circle', () => {
    renderSteerable()

    const steer = screen.getByRole('button', { name: STEER })

    expect(classTokens(steer)).toEqual(
      expect.arrayContaining(['portal-composer-send', 'portal-composer-steer', 'rounded-full'])
    )
    expect(steer.getAttribute('type')).toBe('button')
    expect(steer.querySelector('.codicon-debug-step-over')).toBeTruthy()
    expect((steer.querySelector('.codicon-debug-step-over') as HTMLElement).style.fontSize).toBe('1rem')
    expect(screen.queryByRole('button', { name: 'Send' })).toBeNull()
  })

  it('demotes Stop to a ghost icon button, not the high-contrast stop circle', () => {
    renderSteerable()

    const stop = screen.getByRole('button', { name: 'Stop' })

    expect(classTokens(stop)).toContain('portal-composer-stop-ghost')
    expect(classTokens(stop)).not.toContain('portal-composer-stop')
    expect(classTokens(stop)).not.toContain('rounded-full')
    expect(stop.getAttribute('type')).toBe('button')
    expect(stop.getAttribute('data-variant')).toBe('ghost')
    expect(stop.getAttribute('data-size')).toBe('icon')
    expect(stop.querySelector('svg')?.classList.contains('fill-current')).toBe(true)
    expect(stop.querySelector('svg')?.classList.contains('size-3')).toBe(true)
  })

  it('orders Stop, Queue, then Steer so Stop sits farthest from the right edge', () => {
    renderSteerable()

    expect(buttonLabels()).toEqual(['Stop', 'Queue message', STEER])
  })

  it('omits Queue when there is no payload or a card is waiting', () => {
    const { unmount } = renderSteerable({ hasComposerPayload: false })

    expect(buttonLabels()).toEqual(['Stop', STEER])
    unmount()

    renderSteerable({ cardWaiting: true })
    expect(buttonLabels()).toEqual(['Stop', STEER])
    expect(screen.queryByRole('button', { name: 'Queue message' })).toBeNull()
  })

  it('steers on click and keeps editor focus on a press that must not blur', () => {
    window.document.documentElement.dataset.hermesDesktopHost = 'browser'
    renderSteerable()

    const steer = screen.getByRole('button', { name: STEER })

    fireEvent.click(steer)
    expect(onSteer).toHaveBeenCalledTimes(1)
    expect(fireEvent.mouseDown(steer)).toBe(false)
  })

  it('disables Steer and the ghost Stop together', () => {
    renderSteerable({ disabled: true })

    expect((screen.getByRole('button', { name: STEER }) as HTMLButtonElement).disabled).toBe(true)
    expect((screen.getByRole('button', { name: 'Stop' }) as HTMLButtonElement).disabled).toBe(true)
  })

  it('does not swallow the press on a native host, matching Send', () => {
    renderSteerable()

    expect(fireEvent.mouseDown(screen.getByRole('button', { name: STEER }))).toBe(true)
  })

  it('records a cancel and stops from the ghost button', () => {
    renderSteerable()

    fireEvent.click(screen.getByRole('button', { name: 'Stop' }))

    expect(recordAction).toHaveBeenCalledWith('composer.cancel', 'click')
    expect(onStop).toHaveBeenCalledTimes(1)
    expect(onSteer).not.toHaveBeenCalled()
  })

  it('gives the demoted Stop ghost the same 10px icon-button radius as Queue', () => {
    const css = readFileSync(
      join(dirname(fileURLToPath(import.meta.url)), '../../../redesign/portal-composer.css'),
      'utf8'
    )
    const radiusRule = css.match(/:is\(([^)]*portal-composer-queue[^)]*)\)\s*\{[^}]*portal-radius-composer-control/)

    expect(radiusRule?.[1]).toContain('.portal-composer-stop-ghost')
  })
})

describe('composer buttons on a touch host (#169453)', () => {
  const point = (x: number, y: number) => ({ clientX: x, clientY: y, identifier: 0 })

  /** The browser's part of a tap whose click never comes. */
  function touch(button: HTMLElement, { at = 0, to = [10, 10] }: { at?: number; to?: [number, number] } = {}) {
    const start = createEvent.touchStart(button, { changedTouches: [point(10, 10)], touches: [point(10, 10)] })
    const end = createEvent.touchEnd(button, { changedTouches: [point(...to)], touches: [] })
    Object.defineProperty(start, 'timeStamp', { value: 5_000 })
    Object.defineProperty(end, 'timeStamp', { value: 5_000 + at })
    fireEvent(button, start)
    fireEvent(button, end)
  }

  it.each([
    ['Talk to Hermes', { hasComposerPayload: false }, 'onStartConversation'],
    ['Stop', { busy: true, hasComposerPayload: false }, 'onStop'],
    ['Queue message', { busy: true, hasComposerPayload: true }, 'onQueue']
  ] as const)('one tap on %s acts once, with or without the browser click', (name, state, action) => {
    $touchPointer.set(true)
    wrap(<PortalPrimaryActions {...base} {...state} />)
    const button = screen.getByRole('button', { name })

    touch(button, { at: 80, to: [12, 11] })
    expect(base[action]).toHaveBeenCalledTimes(1)

    const click = createEvent.click(button, { detail: 1 })
    Object.defineProperty(click, 'timeStamp', { value: 5_090 })
    fireEvent(button, click)
    expect(base[action]).toHaveBeenCalledTimes(1)

    // Keyboard and screen readers send a click with no detail, whenever they like.
    fireEvent.click(button, { detail: 0 })
    expect(base[action]).toHaveBeenCalledTimes(2)
  })

  it('a scroll, a long press and a disabled button do not start voice', () => {
    $touchPointer.set(true)
    const { unmount } = wrap(<PortalPrimaryActions {...base} hasComposerPayload={false} />)
    const talk = screen.getByRole('button', { name: 'Talk to Hermes' })

    touch(talk, { at: 80, to: [10, 60] })
    touch(talk, { at: 900 })
    unmount()

    wrap(<PortalPrimaryActions {...base} disabled hasComposerPayload={false} />)
    touch(screen.getByRole('button', { name: 'Talk to Hermes' }), { at: 80 })
    expect(base.onStartConversation).not.toHaveBeenCalled()
  })

  it('Stop that turns into Talk under the finger starts no voice', () => {
    $touchPointer.set(true)
    const view = wrap(<PortalPrimaryActions {...base} busy hasComposerPayload={false} />)
    const button = screen.getByRole('button', { name: 'Stop' })

    fireEvent.touchStart(button, { changedTouches: [point(10, 10)], touches: [point(10, 10)] })
    view.rerender(
      <MemoryRouter>
        <I18nProvider configClient={null} initialLocale="en">
          <PortalPrimaryActions {...base} hasComposerPayload={false} />
        </I18nProvider>
      </MemoryRouter>
    )
    expect(screen.getByRole('button', { name: 'Talk to Hermes' })).toBe(button)
    // The finger's own node (the Stop icon) is gone, and its touchend with it: only the click comes.
    fireEvent.click(button, { detail: 1 })

    expect(base.onStartConversation).not.toHaveBeenCalled()
    expect(base.onStop).not.toHaveBeenCalled()
  })

  it('a mouse click right after a touch acts too', () => {
    $touchPointer.set(true)
    wrap(<PortalPrimaryActions {...base} hasComposerPayload={false} />)
    const talk = screen.getByRole('button', { name: 'Talk to Hermes' })

    touch(talk, { at: 80 })
    const click = new PointerEvent('click', { bubbles: true, cancelable: true, detail: 1, pointerType: 'mouse' })
    Object.defineProperty(click, 'timeStamp', { value: 5_300 })
    fireEvent(talk, click)
    expect(base.onStartConversation).toHaveBeenCalledTimes(2)
  })
})
