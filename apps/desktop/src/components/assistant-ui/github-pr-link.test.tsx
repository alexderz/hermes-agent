import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, type Mock, vi } from 'vitest'

import { setApiRequestConnection, setApiRequestLocalMode, setApiRequestProfile } from '@/api/client'
import { ComposerScopeProvider, MAIN_COMPOSER_SCOPE } from '@/app/chat/composer/scope'
import { isTopEscapeLayer } from '@/lib/escape-layers'
import { __resetGithubPrPreviewCache } from '@/lib/github-pr-links'
import { $findInPage } from '@/store/find-in-page'
import { wipeSessionListsForGatewaySwitch } from '@/store/gateway-switch'
import { $previewTabs, closeRightRail } from '@/store/preview'

import { closeGithubPrCard, placeGithubPrCard } from './github-pr-link'
import { MarkdownTextContent } from './markdown-text'

const URL_164443 = 'https://github.com/NousResearch/hermes-agent/pull/164443'

function preview(number: number, state: string, extra: Record<string, unknown> = {}) {
  return {
    additions: 660,
    author: 'unsupportedpastels',
    baseRef: 'main',
    bodyExcerpt: 'When the web dashboard relays its sessions through the background gateway…',
    changedFiles: 6,
    deletions: 45,
    draft: state === 'draft',
    headRef: 'fix/relayed-cron-run-now-and-docker-docs',
    isPrivate: false,
    merged: state === 'merged',
    number,
    owner: 'NousResearch',
    repo: 'hermes-agent',
    state,
    title: `PR ${number} title`,
    updatedAt: '2026-12-05T08:00:44Z',
    url: `https://github.com/NousResearch/hermes-agent/pull/${number}`,
    ...extra
  }
}

const STATES: Record<number, string> = { 1: 'open', 2: 'draft', 3: 'closed', 164443: 'merged' }

let api: Mock

function installApi(handler?: (path: string) => unknown) {
  api = vi.fn(async ({ path }: { path: string }) => {
    if (handler) {
      return handler(path)
    }

    const number = Number(new URLSearchParams(path.split('?')[1]).get('number'))

    return preview(number, STATES[number] ?? 'open')
  })
  Object.defineProperty(window, 'hermesDesktop', {
    configurable: true,
    value: { api, openExternal: vi.fn().mockResolvedValue(undefined) },
    writable: true
  })
}

// The query layer batches its notifications on a zero-delay timer: let a few macrotasks run.
async function settle() {
  await act(async () => {
    for (let i = 0; i < 3; i++) {
      await new Promise(resolve => setTimeout(resolve, 0))
    }
  })
}

// jsdom has no layout, so the setup's observer never reports an element. These tests stand in for
// the browser: by default every observed link is on screen at once (`near: 'auto'`); `'manual'`
// links stay off screen until a test brings one near with `bringNear`.
const realIntersectionObserver = globalThis.IntersectionObserver
let near: 'auto' | 'manual' = 'auto'
let observers: ViewportObserver[] = []

class ViewportObserver {
  readonly root = null
  readonly rootMargin: string
  readonly thresholds = [0]
  readonly targets = new Set<Element>()

  constructor(
    readonly callback: IntersectionObserverCallback,
    options?: IntersectionObserverInit
  ) {
    this.rootMargin = options?.rootMargin ?? '0px'
    observers.push(this)
  }

  observe(target: Element) {
    this.targets.add(target)

    if (near === 'auto') {
      this.deliver(target)
    }
  }

  unobserve(target: Element) {
    this.targets.delete(target)
  }

  disconnect() {
    this.targets.clear()
  }

  takeRecords(): IntersectionObserverEntry[] {
    return []
  }

  deliver(target: Element) {
    if (this.targets.has(target)) {
      this.callback([{ isIntersecting: true, target } as IntersectionObserverEntry], this as never)
    }
  }
}

function bringNear(target: Element) {
  act(() => {
    for (const observer of observers) {
      observer.deliver(target)
    }
  })
}

function chipFor(number: number): HTMLElement {
  const anchor = screen
    .getAllByRole('link')
    .find(link => link.getAttribute('href') === `https://github.com/NousResearch/hermes-agent/pull/${number}`)!

  return anchor.closest('[data-slot="github-pr-link"]') as HTMLElement
}

function anchorFor(number: number): HTMLElement {
  return chipFor(number).querySelector('a')!
}

function numbersAsked(): number[] {
  return api.mock.calls.map(([{ path }]) => Number(new URLSearchParams(path.split('?')[1]).get('number')))
}

beforeEach(() => {
  __resetGithubPrPreviewCache()
  installApi()
  near = 'auto'
  observers = []
  globalThis.IntersectionObserver = ViewportObserver as unknown as typeof IntersectionObserver
})

afterEach(() => {
  closeGithubPrCard()
  cleanup()
  vi.useRealTimers()
  globalThis.IntersectionObserver = realIntersectionObserver
  Object.defineProperty(window, 'hermesDesktop', { configurable: true, value: undefined, writable: true })
})

describe('GitHub PR inline links', () => {
  it('shortens a bare PR URL to PR #N and names its live state on the glyph only', async () => {
    render(<MarkdownTextContent isRunning={false} text={`Threads on ${URL_164443} were resolved.`} />)

    const anchor = (await screen.findByRole('link')) as HTMLAnchorElement
    expect(anchor.getAttribute('href')).toBe(URL_164443)
    expect(anchor.textContent).toBe('PR #164443')

    const glyph = await screen.findByRole('img', { name: 'Merged' })
    expect(anchor.contains(glyph)).toBe(true)
    // The glyph is the only visible state in prose: no state word beside the link.
    expect(anchor.textContent).toBe('PR #164443')
    expect(screen.queryByText('Merged')).toBeNull()
    const chip = anchor.closest('[data-slot="github-pr-link"]')!
    expect(chip.textContent).toBe('PR #164443')
    expect(chip.getAttribute('data-pr-state')).toBe('merged')
    expect(api).toHaveBeenCalledTimes(1)
  })

  it.each([
    [1, 'Open'],
    [2, 'Draft'],
    [3, 'Closed']
  ])('marks PR #%i as %s on its glyph', async (number, label) => {
    render(
      <MarkdownTextContent isRunning={false} text={`See https://github.com/NousResearch/hermes-agent/pull/${number}`} />
    )

    expect(await screen.findByRole('img', { name: label })).toBeTruthy()
    expect(screen.queryByText(label)).toBeNull()
    expect(screen.getByRole('link').textContent).toBe(`PR #${number}`)
  })

  it('keeps owner/repo#N and other authored labels, shortens #N', async () => {
    render(
      <MarkdownTextContent
        isRunning={false}
        text={`[NousResearch/hermes-agent#164443](${URL_164443}) and [#164443](${URL_164443}) and [discussion_r4809715896](${URL_164443}#discussion_r4809715896) and [my fix](${URL_164443}/files)`}
      />
    )

    const links = (await screen.findAllByRole('link')) as HTMLAnchorElement[]
    expect(links.map(link => link.textContent)).toEqual([
      'NousResearch/hermes-agent#164443',
      'PR #164443',
      'discussion_r4809715896',
      'my fix'
    ])
    expect(links[2].getAttribute('href')).toBe(`${URL_164443}#discussion_r4809715896`)
    await settle()
    // One backend call for four links to the same PR; each glyph, authored labels included, names the state.
    expect(api).toHaveBeenCalledTimes(1)
    expect(screen.getAllByRole('img', { name: 'Merged' })).toHaveLength(4)
    expect(screen.queryByText('Merged')).toBeNull()
  })

  it('stays a working shortened link without status when the endpoint is unavailable', async () => {
    installApi(() => {
      throw new Error('404 Not Found')
    })
    render(<MarkdownTextContent isRunning={false} text={`See ${URL_164443}`} />)

    const anchor = (await screen.findByRole('link')) as HTMLAnchorElement
    await settle()
    expect(anchor.textContent).toBe('PR #164443')
    expect(anchor.closest('[data-slot="github-pr-link"]')!.hasAttribute('data-pr-state')).toBe(false)
    expect(screen.queryByRole('img', { name: 'Merged' })).toBeNull()

    // ⌘/Ctrl-click still hands the PR to the system browser (ExternalLink behavior is untouched).
    fireEvent.click(anchor, { ctrlKey: true, detail: 1, metaKey: true })
    expect(window.hermesDesktop?.openExternal).toHaveBeenCalledWith(URL_164443)
  })

  it('leaves non-PR GitHub links alone', async () => {
    render(<MarkdownTextContent isRunning={false} text="See https://github.com/NousResearch/hermes-agent/issues/12" />)

    const anchor = await screen.findByRole('link')
    expect(anchor.textContent).toContain('github.com/NousResearch/hermes-agent/issues/12')
    expect(api).not.toHaveBeenCalled()
  })
})

describe('GitHub PR detail card', () => {
  async function renderReady() {
    render(<MarkdownTextContent isRunning={false} text={`Threads on ${URL_164443} were resolved.`} />)
    await screen.findByRole('img', { name: 'Merged' })

    return {
      anchor: screen.getByRole('link'),
      chip: screen.getByRole('link').closest('[data-slot="github-pr-link"]') as HTMLElement
    }
  }

  it('ignores hover and opens on an explicit click until Escape, an outside press, or a second click', async () => {
    const { anchor, chip } = await renderReady()

    fireEvent.mouseEnter(chip)
    fireEvent.pointerEnter(anchor)
    expect(screen.queryByRole('dialog')).toBeNull()

    fireEvent.click(anchor, { detail: 1 })
    expect(window.hermesDesktop?.openExternal).not.toHaveBeenCalled()
    const card = screen.getByRole('dialog')
    expect(card.getAttribute('role')).toBe('dialog')
    expect(card.textContent).toContain('NousResearch/hermes-agent')
    expect(card.textContent).toContain('#164443')
    expect(card.textContent).toContain('PR 164443 title')
    expect(card.textContent).toContain('fix/relayed-cron-run-now-and-docker-docs')
    expect(card.textContent).toContain('@unsupportedpastels')
    expect(card.textContent).toContain('+660')
    expect(card.textContent).toContain('−45')
    expect(card.querySelector('.github-pr-card-state')?.textContent).toBe('Merged')
    expect(screen.getByRole('img', { name: 'Branch' })).toBeTruthy()
    expect(anchor.getAttribute('aria-describedby')).toBe(card.id)

    // Clicking inside or moving the pointer across the card keeps it up.
    fireEvent.pointerDown(card)
    fireEvent.mouseLeave(chip)
    fireEvent.mouseLeave(card)
    expect(screen.getByRole('dialog')).toBeTruthy()

    fireEvent.pointerDown(globalThis.document.body)
    expect(screen.queryByRole('dialog')).toBeNull()

    fireEvent.click(anchor, { detail: 1 })
    expect(screen.getByRole('dialog')).toBeTruthy()
    fireEvent.click(anchor, { detail: 1 })
    expect(screen.queryByRole('dialog')).toBeNull()
    expect(window.hermesDesktop?.openExternal).not.toHaveBeenCalled()
  })

  it('keeps the card open when focus moves into its portaled content, and its title link opens the PR', async () => {
    const { anchor } = await renderReady()

    fireEvent.click(anchor, { detail: 1 })
    const card = screen.getByRole('dialog')
    const openLink = within(card).getByRole('link', { name: 'PR 164443 title' })

    expect(openLink.getAttribute('href')).toBe(URL_164443)

    // Clicking inside the portaled card moves focus out of the link wrapper; it must not dismiss it.
    fireEvent.blur(anchor, { relatedTarget: openLink })
    fireEvent.pointerDown(openLink)
    expect(screen.getByRole('dialog')).toBeTruthy()

    fireEvent.click(openLink, { ctrlKey: true, detail: 1, metaKey: true })
    expect(window.hermesDesktop?.openExternal).toHaveBeenCalledWith(URL_164443)
    expect(screen.getByRole('dialog')).toBeTruthy()
  })

  it('lets modifier clicks navigate directly without opening the card', async () => {
    const { anchor } = await renderReady()

    fireEvent.click(anchor, { ctrlKey: true, detail: 1, metaKey: true })
    expect(window.hermesDesktop?.openExternal).toHaveBeenCalledWith(URL_164443)
    expect(screen.queryByRole('dialog')).toBeNull()
  })

  it('opens on keyboard focus and Escape closes it as the top layer', async () => {
    const { anchor, chip } = await renderReady()
    const matches = vi.spyOn(anchor, 'matches').mockImplementation(selector => selector === ':focus-visible')

    act(() => anchor.focus())
    expect(screen.getByRole('dialog')).toBeTruthy()
    expect(isTopEscapeLayer(40)).toBe(false)

    const composerEscape = vi.fn()
    window.addEventListener('keydown', composerEscape)
    fireEvent.keyDown(chip, { key: 'Escape' })
    window.removeEventListener('keydown', composerEscape)

    expect(screen.queryByRole('dialog')).toBeNull()
    expect(composerEscape).not.toHaveBeenCalled()
    expect(isTopEscapeLayer(40)).toBe(true)
    matches.mockRestore()
  })

  it('Escape yields to an open Find in Page bar instead of closing both', async () => {
    const { anchor, chip } = await renderReady()
    const matches = vi.spyOn(anchor, 'matches').mockImplementation(selector => selector === ':focus-visible')

    act(() => anchor.focus())
    expect(screen.getByRole('dialog')).toBeTruthy()

    $findInPage.set({ ...$findInPage.get(), active: true })

    try {
      const findBarEscape = vi.fn((event: KeyboardEvent) => event.defaultPrevented)
      window.addEventListener('keydown', findBarEscape)
      fireEvent.keyDown(chip, { key: 'Escape' })
      window.removeEventListener('keydown', findBarEscape)

      // The bar's Escape is the one gesture: the card stays and the key reaches the bar unclaimed.
      expect(screen.getByRole('dialog')).toBeTruthy()
      expect(findBarEscape).toHaveBeenCalledTimes(1)
      expect(findBarEscape.mock.results[0].value).toBe(false)
    } finally {
      $findInPage.set({ ...$findInPage.get(), active: false })
      matches.mockRestore()
    }
  })

  it('closes when Escape is pressed with focus inside the card', async () => {
    const { anchor } = await renderReady()

    fireEvent.click(anchor, { detail: 1 })
    const card = screen.getByRole('dialog')
    const openLink = within(card).getByRole('link', { name: 'PR 164443 title' })

    openLink.focus()
    fireEvent.keyDown(openLink, { key: 'Escape' })

    expect(screen.queryByRole('dialog')).toBeNull()
  })

  it('navigates on keyboard Enter after focus opened the card', async () => {
    const { anchor } = await renderReady()
    const matches = vi.spyOn(anchor, 'matches').mockImplementation(selector => selector === ':focus-visible')

    try {
      act(() => anchor.focus())
      expect(screen.getByRole('dialog')).toBeTruthy()

      fireEvent.click(anchor, { detail: 0 })

      expect(screen.queryByRole('dialog')).toBeNull()
      await waitFor(() => expect($previewTabs.get().at(-1)?.target.url).toBe(URL_164443))
    } finally {
      closeRightRail()
      matches.mockRestore()
    }
  })

  it('uses the authored link href, including subpaths, for the card title link', async () => {
    const subpath = `${URL_164443}/files`
    render(<MarkdownTextContent isRunning={false} text={`[my fix](${subpath})`} />)
    await screen.findByRole('img', { name: 'Merged' })

    fireEvent.click(screen.getByRole('link'), { detail: 1 })
    const openLink = within(screen.getByRole('dialog')).getByRole('link', { name: 'PR 164443 title' })

    expect(openLink.getAttribute('href')).toBe(subpath)
  })

  it('shows a lock for a private repository', async () => {
    installApi(path => {
      const number = Number(new URLSearchParams(path.split('?')[1]).get('number'))

      return preview(number, 'open', { isPrivate: true, owner: 'me', repo: 'secret' })
    })
    render(<MarkdownTextContent isRunning={false} text="See https://github.com/me/secret/pull/5" />)
    await screen.findByRole('img', { name: 'Open' })

    fireEvent.click(screen.getByRole('link'), { detail: 1 })
    expect(screen.getByRole('img', { name: 'Private repository' })).toBeTruthy()
  })

  it('converts anchor rects and viewport dimensions from zoomed screen pixels under Webapp UI scale', async () => {
    window.document.documentElement.style.setProperty('--browser-ui-scale', '1.25')
    const prevInnerWidth = window.innerWidth
    const prevInnerHeight = window.innerHeight
    const zoomListeners = new Set<(state: { level: number; percent: number }) => void>()
    const prevDesktop = window.hermesDesktop
    window.hermesDesktop = {
      ...prevDesktop,
      zoom: {
        factor: () => Number(window.document.documentElement.style.getPropertyValue('--browser-ui-scale')) || 1,
        get: async () => ({ level: 0, percent: 125 }),
        onChanged: cb => {
          zoomListeners.add(cb)

          return () => zoomListeners.delete(cb)
        },
        setPercent: () => {}
      }
    } as Window['hermesDesktop']

    try {
      Object.defineProperty(window, 'innerWidth', { configurable: true, value: 1200 })
      Object.defineProperty(window, 'innerHeight', { configurable: true, value: 800 })

      const { anchor, chip } = await renderReady()
      Object.defineProperty(chip, 'currentCSSZoom', { configurable: true, value: 1.25 })
      let anchorRect = new DOMRect(500, 250, 125, 25)
      vi.spyOn(chip, 'getClientRects').mockImplementation(() => [anchorRect] as unknown as DOMRectList)

      fireEvent.click(anchor, { detail: 1 })

      const card = screen.getByRole('dialog')
      // Layout position of (500, 250..275) at 1.25x zoom is left=400, bottom=220; +6px gap -> top=226.
      expect(card.style.left).toBe('400px')
      expect(card.style.top).toBe('226px')

      // Near the right edge of a 1200px viewport at 1.25x (960px layout width, 336px default card width):
      // clamping against unscaled 1200 would leave left=856 -> 1070px screen (clipped off-screen).
      anchorRect = new DOMRect(1000, 250, 125, 25)
      act(() => {
        window.dispatchEvent(new Event('resize'))
      })
      expect(card.style.left).toBe(`${960 - 336 - 8}px`)

      // Live scale change to 150% re-anchors once settled.
      window.document.documentElement.style.setProperty('--browser-ui-scale', '1.5')
      Object.defineProperty(chip, 'currentCSSZoom', { configurable: true, value: 1.5 })
      anchorRect = new DOMRect(600, 300, 150, 30)
      act(() => {
        zoomListeners.forEach(cb => cb({ level: 2, percent: 150 }))
      })
      expect(card.style.left).toBe('400px')
      expect(card.style.top).toBe('226px')
    } finally {
      window.document.documentElement.style.removeProperty('--browser-ui-scale')
      Object.defineProperty(window, 'innerWidth', { configurable: true, value: prevInnerWidth })
      Object.defineProperty(window, 'innerHeight', { configurable: true, value: prevInnerHeight })
      window.hermesDesktop = prevDesktop
    }
  })
})

describe('placeGithubPrCard', () => {
  const viewport = { height: 800, width: 1200 }
  const card = { height: 200, width: 336 }

  it('sits below the link when it fits', () => {
    expect(placeGithubPrCard({ bottom: 120, left: 100, right: 180, top: 100 }, card, viewport)).toEqual({
      left: 100,
      placement: 'below',
      top: 126
    })
  })

  it('flips above near the bottom edge and clamps to the right margin', () => {
    expect(placeGithubPrCard({ bottom: 760, left: 1100, right: 1180, top: 740 }, card, viewport)).toEqual({
      left: 1200 - 336 - 8,
      placement: 'above',
      top: 740 - 6 - 200
    })
  })

  it('aligns to the end edge in RTL', () => {
    expect(placeGithubPrCard({ bottom: 120, left: 500, right: 600, top: 100 }, card, viewport, true).left).toBe(264)
  })
})

describe('GitHub PR link: click loading and live refresh', () => {
  async function flush() {
    await act(async () => {
      await vi.advanceTimersByTimeAsync(0)
    })
  }

  it('opens the card when the preview arrives after the link was clicked', async () => {
    const answer = Promise.withResolvers<unknown>()
    installApi(() => answer.promise)
    vi.useFakeTimers()
    render(<MarkdownTextContent isRunning={false} text={`See ${URL_164443}.`} />)
    await flush()

    fireEvent.click(screen.getByRole('link'), { detail: 1 })
    expect(screen.queryByRole('dialog')).toBeNull()

    answer.resolve(preview(164443, 'merged'))
    await flush()
    expect(screen.getByRole('dialog').textContent).toContain('PR 164443 title')
  })

  it('does not open when the card was dismissed before the preview arrived', async () => {
    const answer = Promise.withResolvers<unknown>()
    installApi(() => answer.promise)
    vi.useFakeTimers()
    render(<MarkdownTextContent isRunning={false} text={`See ${URL_164443}.`} />)
    await flush()

    fireEvent.click(screen.getByRole('link'), { detail: 1 })
    fireEvent.pointerDown(globalThis.document.body)

    answer.resolve(preview(164443, 'merged'))
    await flush()
    expect(screen.queryByRole('dialog')).toBeNull()
  })

  it('asks nothing in the background while a link sits idle: no TTL polling, focus or reconnect refetch', async () => {
    installApi(path => preview(Number(new URLSearchParams(path.split('?')[1]).get('number')), 'open'))
    vi.useFakeTimers()
    render(<MarkdownTextContent isRunning={false} text={`See ${URL_164443}.`} />)
    await flush()
    expect(screen.getByRole('img', { name: 'Open' })).toBeTruthy()

    await act(async () => {
      await vi.advanceTimersByTimeAsync(2 * 60 * 60_000)
      window.dispatchEvent(new Event('focus'))
      window.dispatchEvent(new Event('visibilitychange'))
      window.dispatchEvent(new Event('online'))
      await vi.advanceTimersByTimeAsync(60_000)
    })
    await flush()
    expect(api).toHaveBeenCalledTimes(1)
  })

  it('refreshes an expired preview when clicked, so a PR that merged changes its glyph', async () => {
    let state = 'open'
    installApi(path => preview(Number(new URLSearchParams(path.split('?')[1]).get('number')), state))
    vi.useFakeTimers()
    render(<MarkdownTextContent isRunning={false} text={`See ${URL_164443}.`} />)
    await flush()
    expect(screen.getByRole('img', { name: 'Open' })).toBeTruthy()

    state = 'merged'
    await act(async () => {
      await vi.advanceTimersByTimeAsync(5 * 60_000 + 10)
    })
    expect(api).toHaveBeenCalledTimes(1)

    fireEvent.click(screen.getByRole('link'), { detail: 1 })
    await flush()
    expect(screen.getByRole('img', { name: 'Merged' })).toBeTruthy()
    expect(api).toHaveBeenCalledTimes(2)
  })

  it('a fresh preview is not asked again on click', async () => {
    vi.useFakeTimers()
    render(<MarkdownTextContent isRunning={false} text={`See ${URL_164443}.`} />)
    await flush()

    fireEvent.click(screen.getByRole('link'), { detail: 1 })
    await flush()
    expect(screen.getByRole('dialog')).toBeTruthy()
    expect(api).toHaveBeenCalledTimes(1)
  })

  it('moving the pointer across expired links asks nothing', async () => {
    vi.useFakeTimers()
    render(
      <MarkdownTextContent
        isRunning={false}
        text="See https://github.com/NousResearch/hermes-agent/pull/1, https://github.com/NousResearch/hermes-agent/pull/2 and https://github.com/NousResearch/hermes-agent/pull/3."
      />
    )
    await flush()
    expect(api).toHaveBeenCalledTimes(3)

    await act(async () => {
      await vi.advanceTimersByTimeAsync(30 * 60_000 + 10)
    })

    for (const number of [1, 2, 3]) {
      fireEvent.mouseEnter(chipFor(number))
      fireEvent.mouseLeave(chipFor(number))
    }

    await flush()
    expect(api).toHaveBeenCalledTimes(3)
  })

  it('keyboard focus refreshes an expired preview at once', async () => {
    let state = 'open'
    installApi(path => preview(Number(new URLSearchParams(path.split('?')[1]).get('number')), state))
    vi.useFakeTimers()
    render(<MarkdownTextContent isRunning={false} text={`See ${URL_164443}.`} />)
    await flush()

    state = 'closed'
    await act(async () => {
      await vi.advanceTimersByTimeAsync(5 * 60_000 + 10)
    })

    const anchor = screen.getByRole('link')
    const matches = vi.spyOn(anchor, 'matches').mockImplementation(selector => selector === ':focus-visible')
    act(() => anchor.focus())
    await flush()
    expect(screen.getByRole('img', { name: 'Closed' })).toBeTruthy()
    expect(api).toHaveBeenCalledTimes(2)
    matches.mockRestore()
  })

  it.each([['502 GitHub is unavailable'], ['429: GitHub rate limit reached'], ['Failed to fetch']])(
    'retries a transient failure (%s) on click before its TTL',
    async failure => {
      let fail = true
      installApi(path => {
        if (fail) {
          throw new Error(failure)
        }

        return preview(Number(new URLSearchParams(path.split('?')[1]).get('number')), 'closed')
      })
      vi.useFakeTimers()
      render(<MarkdownTextContent isRunning={false} text={`See ${URL_164443}.`} />)
      await flush()
      expect(screen.queryByRole('img', { name: 'Closed' })).toBeNull()

      fail = false
      await act(async () => {
        await vi.advanceTimersByTimeAsync(10_000)
      })
      expect(api).toHaveBeenCalledTimes(1)

      fireEvent.click(screen.getByRole('link'), { detail: 1 })
      await flush()
      expect(screen.getByRole('img', { name: 'Closed' })).toBeTruthy()
      expect(api).toHaveBeenCalledTimes(2)
    }
  )

  it('does not re-ask a not-found answer on click before its TTL', async () => {
    installApi(() => {
      throw new Error('404: pull request not found or not accessible')
    })
    vi.useFakeTimers()
    render(<MarkdownTextContent isRunning={false} text={`See ${URL_164443}.`} />)
    await flush()

    fireEvent.click(screen.getByRole('link'), { detail: 1 })
    await flush()
    expect(api).toHaveBeenCalledTimes(1)
  })
})

describe('GitHub PR link: near-viewport loading', () => {
  const THREE =
    'See https://github.com/NousResearch/hermes-agent/pull/1, https://github.com/NousResearch/hermes-agent/pull/2 and https://github.com/NousResearch/hermes-agent/pull/3.'

  it('asks for a link only once it nears the viewport, through one shared observer', async () => {
    near = 'manual'
    render(<MarkdownTextContent isRunning={false} text={THREE} />)
    await settle()
    expect(api).not.toHaveBeenCalled()
    expect(observers).toHaveLength(1)
    expect(observers[0].targets.size).toBe(3)

    bringNear(chipFor(2))
    await settle()
    expect(numbersAsked()).toEqual([2])
    expect(screen.getByRole('img', { name: 'Draft' })).toBeTruthy()
    // Latched: the link stops being watched, and leaving the viewport again asks nothing more.
    expect(observers[0].targets.has(chipFor(2))).toBe(false)
    expect(observers[0].targets.size).toBe(2)
  })

  it('clicking a link that has not neared the viewport still loads it and opens the card', async () => {
    near = 'manual'
    render(<MarkdownTextContent isRunning={false} text={THREE} />)
    await settle()

    fireEvent.click(anchorFor(3), { detail: 1 })
    await settle()
    expect(numbersAsked()).toEqual([3])

    expect(screen.getByRole('dialog').textContent).toContain('PR 3 title')
    expect(api).toHaveBeenCalledTimes(1)
  })
})

describe('GitHub PR link wrapping', () => {
  it('keeps only the shortened PR #N label on one line; an authored label wraps as prose', async () => {
    render(
      <MarkdownTextContent
        isRunning={false}
        text={`Short: ${URL_164443}. Long: [the follow-up that moves cron run-now onto the relay](${URL_164443}).`}
      />
    )

    const [short, long] = (await screen.findAllByRole('link')) as HTMLAnchorElement[]

    expect(short.textContent).toBe('PR #164443')
    expect(getComputedStyle(short).whiteSpace).toBe('nowrap')
    expect(long.textContent).toBe('the follow-up that moves cron run-now onto the relay')
    expect(getComputedStyle(long).whiteSpace).not.toBe('nowrap')
    expect(getComputedStyle(long.closest('[data-slot="github-pr-link"]')!).whiteSpace).toBe('normal')
  })
})

describe('GitHub PR link owner', () => {
  afterEach(() => {
    setApiRequestConnection(null)
    setApiRequestProfile(null)
    setApiRequestLocalMode(false)
  })

  it("asks a session tile's own gateway and profile, not the foreground window's", async () => {
    setApiRequestConnection('local')
    setApiRequestProfile('default')

    render(
      <ComposerScopeProvider
        value={{ ...MAIN_COMPOSER_SCOPE, connectionId: 'remote-1', profile: 'work', target: 'tile:session-1' }}
      >
        <MarkdownTextContent isRunning={false} text={`See ${URL_164443}.`} />
      </ComposerScopeProvider>
    )
    await settle()

    expect(api).toHaveBeenCalledTimes(1)
    expect(api.mock.calls[0][0]).toMatchObject({ connectionId: 'remote-1', profile: 'work' })
  })

  it('re-keys and asks again when the primary flips between the local pool and a remote', async () => {
    setApiRequestProfile('default')
    setApiRequestLocalMode(true)
    installApi(() => preview(164443, 'open'))

    render(<MarkdownTextContent isRunning={false} text={`See ${URL_164443}.`} />)
    await settle()
    expect(api).toHaveBeenCalledTimes(1)
    expect(screen.getByRole('img', { name: 'Open' })).toBeTruthy()

    api.mockRejectedValue(new Error('404 Not Found'))
    act(() => setApiRequestLocalMode(false))
    await settle()

    expect(api).toHaveBeenCalledTimes(2)
    expect(screen.queryByRole('img', { name: 'Open' })).toBeNull()
  })

  it("a gateway switch drops the previous gateway's private preview when the new one cannot see it", async () => {
    installApi(() => preview(164443, 'open', { title: 'Gateway A private title' }))

    const first = render(<MarkdownTextContent isRunning={false} text={`See ${URL_164443}.`} />)
    await settle()
    expect(screen.getByRole('img', { name: 'Open' })).toBeTruthy()
    first.unmount()

    api.mockRejectedValue(new Error('404 Not Found'))
    act(() => wipeSessionListsForGatewaySwitch())

    const second = render(<MarkdownTextContent isRunning={false} text={`See ${URL_164443}.`} />)
    await settle()

    const chip = screen.getByRole('link').closest('[data-slot="github-pr-link"]') as HTMLElement
    expect(api).toHaveBeenCalledTimes(2)
    expect(chip.hasAttribute('data-pr-state')).toBe(false)
    expect(second.baseElement.textContent).not.toContain('Gateway A private title')
  })
})
