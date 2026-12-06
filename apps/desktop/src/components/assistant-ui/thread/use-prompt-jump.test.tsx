import { AssistantRuntimeProvider, type ThreadMessage, useExternalStoreRuntime } from '@assistant-ui/react'
import { act, cleanup, fireEvent, render, waitFor } from '@testing-library/react'
import { atom } from 'nanostores'
import { type ReactNode, type RefObject, useLayoutEffect, useRef, useState } from 'react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { ScrollToBottomButton } from '@/app/chat/scroll-to-bottom-button'
import { PRIMARY_SESSION_VIEW, SessionViewProvider } from '@/app/chat/session-view'
import { $narrowViewport } from '@/components/pane-shell/tree/narrow-reveal'
import { $touchPointer } from '@/lib/touch-interaction'
import { $promptJumpBySession, isPromptJumpScrollSuppressed } from '@/store/prompt-jump'
import { requestThreadPageScroll } from '@/store/thread-scroll'
import { $hideThreadTimeline } from '@/store/thread-timeline'

import { alreadyAtLanding, measurePromptJumpLanding, PROMPT_JUMP_SLACK_EPSILON_PX, readPromptOuterTop } from './prompt-jump-geometry'
import { PromptJumpPill } from './prompt-jump-pill'
import * as timelineIndex from './timeline-index'
import { TranscriptWindowProvider, type TranscriptWindowValue } from './transcript-window'
import {
  applyPromptJumpLanding,
  type PromptJumpHumanRef,
  type PromptJumpLandingIntent,
  resolvePromptJumpLanding,
  usePromptJump
} from './use-prompt-jump'

import { Thread } from '.'

const createdAt = new Date('2026-06-01T00:00:00.000Z')

function textMessage(id: string, role: 'user' | 'assistant', text: string, rowId?: number, attachmentRefs?: string[]): ThreadMessage {
  const custom = {
    ...(rowId !== undefined ? { rowId } : {}),
    ...(attachmentRefs ? { attachmentRefs } : {})
  }

  if (role === 'assistant') {
    return {
      id,
      role,
      content: [{ type: 'text', text }],
      attachments: [],
      createdAt,
      status: { type: 'complete', reason: 'stop' },
      metadata: { unstable_state: null, unstable_annotations: [], unstable_data: [], steps: [], custom }
    } as ThreadMessage
  }

  return {
    id,
    role,
    content: [{ type: 'text', text }],
    attachments: [],
    createdAt,
    metadata: { custom }
  } as ThreadMessage
}

const rect = (top: number, height = 80) =>
  ({ top, bottom: top + height, left: 0, right: 320, width: 320, height, x: 0, y: top, toJSON: () => ({}) }) as DOMRect

interface JumpProps {
  messages: ThreadMessage[]
  paneVisible?: boolean
  sessionId?: string
  sessionKey?: string
  topPillMode?: boolean
  hud?: boolean
  olderAvailable?: boolean
  expandWindow?: TranscriptWindowValue['expandWindow']
  revealRow?: TranscriptWindowValue['revealRow']
  revealHidden?: (messageId: string) => boolean | 'history'
  showEarlier?: boolean
  prompts?: Array<{ id: string; contentY: number }>
  clientHeight?: number
  scrollHeight?: number
  initialScroll?: number
  landingIntentRef?: RefObject<PromptJumpLandingIntent | null>
  metricsRef?: RefObject<JumpMetrics | null>
  pinned?: boolean
  children?: ReactNode
}

interface JumpMetrics {
  clientHeight: number
  scrollHeight: number
  scrollTop: number
  writes: number
}

function JumpSurface(props: JumpProps & { held?: boolean; onHeld?: (held: boolean) => void }) {
  const scrollRef = useRef<HTMLDivElement>(null)
  const ownedLandingIntent = useRef<PromptJumpLandingIntent | null>(null)
  const landingIntent = props.landingIntentRef ?? ownedLandingIntent
  const landingBaseline = useRef<string | null>(null)
  const blocked = useRef(false)
  const promptHumansRef = useRef<PromptJumpHumanRef[]>([])
  const messageFingerprintRef = useRef('')
  const landingResultRef = useRef<(messageId: string | null) => void>(() => {})
  const [held, setHeld] = useState(false)

  const metrics = useRef<JumpMetrics>({
    clientHeight: props.clientHeight ?? 400,
    scrollHeight: props.scrollHeight ?? 5000,
    scrollTop: props.initialScroll ?? 0,
    writes: 0
  })

  if (props.metricsRef) {
    props.metricsRef.current = metrics.current
  }

  const bind = (node: HTMLDivElement | null) => {
    scrollRef.current = node

    if (!node || node.dataset.bound === 'true') {
      return
    }

    node.dataset.bound = 'true'

    if (props.pinned) {
      node.setAttribute('data-keyboard-pin', 'true')
    }

    vi.spyOn(node, 'getBoundingClientRect').mockReturnValue(rect(0, metrics.current.clientHeight))
    Object.defineProperty(node, 'clientHeight', { configurable: true, get: () => metrics.current.clientHeight })
    Object.defineProperty(node, 'scrollHeight', { configurable: true, get: () => metrics.current.scrollHeight })
    Object.defineProperty(node, 'scrollTop', {
      configurable: true,
      get: () => metrics.current.scrollTop,
      set: (value: number) => {
        metrics.current.writes += 1
        metrics.current.scrollTop = value
        node.dispatchEvent(new Event('scroll'))
      }
    })
  }

  useLayoutEffect(() => {
    const viewport = scrollRef.current
    const intent = landingIntent.current

    if (!viewport || !intent || blocked.current) {
      if (blocked.current) {
        landingIntent.current = null
        landingBaseline.current = null
      }

      return
    }

    const sawCommit = landingBaseline.current != null && messageFingerprintRef.current !== landingBaseline.current
    const resolved = resolvePromptJumpLanding(promptHumansRef.current, intent, sawCommit)

    if (resolved.status === 'waiting') {
      return
    }

    if (resolved.status === 'absent') {
      landingIntent.current = null
      landingBaseline.current = null
      landingResultRef.current(null)

      return
    }

    if (applyPromptJumpLanding(viewport, resolved.messageId)) {
      landingIntent.current = null
      landingBaseline.current = null
      landingResultRef.current(resolved.messageId)
    }
  })

  usePromptJump({
    scrollRef,
    paneVisible: props.paneVisible ?? true,
    sessionId: props.sessionId ?? 'session-1',
    sessionKey: props.sessionKey ?? props.sessionId ?? 'session-1',
    topPillMode: props.topPillMode ?? true,
    hud: props.hud ?? false,
    humansRef: promptHumansRef,
    messageFingerprintRef,
    onLandingResultRef: landingResultRef,
    requestLanding: intent => {
      if (!blocked.current) {
        landingIntent.current = intent
        landingBaseline.current = messageFingerprintRef.current
      }
    },
    clearLanding: () => {
      blocked.current = true
      landingIntent.current = null
      landingBaseline.current = null
    },
    armLanding: () => {
      blocked.current = false
    },
    revealHidden: props.revealHidden ?? (() => false),
    onHoldChange: next => {
      setHeld(next)
      props.onHeld?.(next)
    }
  })

  return (
    <div data-shell="" style={{ ['--sticky-human-top' as string]: '0.23rem' }}>
      <div data-slot="aui_thread-viewport" ref={bind} tabIndex={-1}>
        <div data-slot="aui_thread-content">
          {props.showEarlier ? <button type="button">Show earlier messages</button> : null}
          {(props.prompts ?? []).map(prompt => (
            <PromptBox contentY={prompt.contentY} id={prompt.id} key={prompt.id} scrollRef={scrollRef} />
          ))}
          {props.children}
        </div>
      </div>
      <PromptJumpPill
        held={props.held || held}
        hud={props.hud ?? false}
        paneVisible={props.paneVisible ?? true}
        sessionId={props.sessionId ?? 'session-1'}
        topPillMode={props.topPillMode ?? true}
      />
      <ScrollToBottomButton sessionId={props.sessionId ?? 'session-1'} />
      <span data-testid="writes">{metrics.current.writes}</span>
    </div>
  )
}

function PromptBox({
  contentY,
  id,
  scrollRef
}: {
  contentY: number
  id: string
  scrollRef: RefObject<HTMLDivElement | null>
}) {
  const ref = (node: HTMLDivElement | null) => {
    if (!node) {
      return
    }

    // Install before any parent layout effect measures. Read scrollTop lazily so a
    // child ref that runs before the viewport ref still tracks later scrolls.
    node.getBoundingClientRect = () => rect(contentY - (scrollRef.current?.scrollTop ?? 0), 80)
  }

  return (
    <div data-slot="aui_message-group" ref={ref}>
      <div data-slot="aui_turn-pair">
        <div data-message-id={id} tabIndex={-1}>
          <button type="button">Expand prompt</button>
        </div>
      </div>
    </div>
  )
}

function JumpHarness(props: JumpProps) {
  const windowValue: TranscriptWindowValue = {
    olderAvailable: props.olderAvailable ?? false,
    expandWindow: props.expandWindow ?? (async () => true),
    revealRow: props.revealRow ?? (async () => null),
    returnToLatest: () => {},
    isHistorical: false,
    newerAvailable: false,
    currentMessages: []
  }

  return (
    <Runtime messages={props.messages}>
      <TranscriptWindowProvider value={windowValue}>
        <JumpSurface {...props} />
      </TranscriptWindowProvider>
    </Runtime>
  )
}

function renderJump(props: JumpProps) {
  return render(<JumpHarness {...props} />)
}

function Runtime({ children, messages }: { children: ReactNode; messages: ThreadMessage[] }) {
  const runtime = useExternalStoreRuntime<ThreadMessage>({ messages, onNew: async () => {} })

  return <AssistantRuntimeProvider runtime={runtime}>{children}</AssistantRuntimeProvider>
}

function pillOf(container: HTMLElement) {
  return container.querySelector<HTMLButtonElement>('.thread-jump-button[data-edge="top"]')
}

function entryOf(sessionId = 'session-1') {
  return $promptJumpBySession.get()[sessionId]
}

let observers: Array<{ observe: (target: Element) => void }> = []
let originalIntersectionObserver: typeof IntersectionObserver

beforeEach(() => {
  document.documentElement.style.fontSize = '16px'
  $narrowViewport.set(false)
  $touchPointer.set(false)
  $hideThreadTimeline.set(false)
  $promptJumpBySession.set({})
  observers = []
  originalIntersectionObserver = globalThis.IntersectionObserver
  globalThis.IntersectionObserver = class {
    constructor() {
      observers.push(this as unknown as { observe: (target: Element) => void })
    }
    observe(target: Element) {
      ;(this as unknown as { targets: Element[] }).targets ??= []
      ;(this as unknown as { targets: Element[] }).targets.push(target)
    }
    unobserve() {}
    disconnect() {}
    takeRecords() {
      return []
    }
    root = null
    rootMargin = '0px'
    thresholds = [0]
  } as unknown as typeof IntersectionObserver
})

afterEach(async () => {
  cleanup()
  $narrowViewport.set(false)
  $touchPointer.set(false)
  $hideThreadTimeline.set(false)
  $promptJumpBySession.set({})
  document.body.replaceChildren()
  globalThis.IntersectionObserver = originalIntersectionObserver
  vi.restoreAllMocks()
  // The suppress flag clears on the next frame. Flush it so a landed jump
  // cannot swallow the next test's scroll.
  await new Promise<void>(resolve => {
    requestAnimationFrame(() => resolve())
  })
})

function allowSmoothMotion() {
  window.matchMedia = vi.fn().mockImplementation((query: string) => ({
    matches: false,
    media: query,
    addEventListener() {},
    removeEventListener() {},
    addListener() {},
    removeListener() {},
    dispatchEvent() {
      return false
    },
    onchange: null
  })) as unknown as typeof window.matchMedia
}

function holdAnimationFrames() {
  const frames = new Map<number, FrameRequestCallback>()
  let nextId = 1

  vi.spyOn(window, 'requestAnimationFrame').mockImplementation(callback => {
    const id = nextId++
    frames.set(id, callback)

    return id
  })
  vi.spyOn(window, 'cancelAnimationFrame').mockImplementation(id => {
    frames.delete(id)
  })

  return frames
}

function runFrameBatch(frames: Map<number, FrameRequestCallback>, now: number) {
  const batch = [...frames.entries()]
  frames.clear()

  for (const [, callback] of batch) {
    callback(now)
  }

  return batch.length
}

function groupObservations() {
  return observers.reduce((count, observer) => {
    const targets = (observer as unknown as { targets?: Element[] }).targets ?? []

    return count + targets.filter(target => target.getAttribute('data-slot') === 'aui_message-group').length
  }, 0)
}

function renderThread(messages: ThreadMessage[], sessionId = 'session-1') {
  const runtimeHolder = { messages }

  function Harness() {
    const runtime = useExternalStoreRuntime<ThreadMessage>({
      messages: runtimeHolder.messages,
      onNew: async () => {}
    })

    return (
      <AssistantRuntimeProvider runtime={runtime}>
        <TranscriptWindowProvider value={{ olderAvailable: false, expandWindow: () => {} }}>
          <Thread sessionId={sessionId} sessionKey={sessionId} />
        </TranscriptWindowProvider>
      </AssistantRuntimeProvider>
    )
  }

  return render(<Harness />)
}

function readInsideReply(container: HTMLElement) {
  const viewport = container.querySelector<HTMLElement>('[data-slot="aui_thread-viewport"]')
  const group = container.querySelector<HTMLElement>('[data-slot="aui_message-group"]')

  if (!viewport || !group) {
    return
  }

  // jsdom boxes are all zero, which is the top clamp. Park the prompt above
  // the viewport so these host checks read a real upward target.
  vi.spyOn(viewport, 'getBoundingClientRect').mockReturnValue(rect(0, 400))
  vi.spyOn(group, 'getBoundingClientRect').mockReturnValue(rect(-200, 80))
  Object.defineProperty(viewport, 'scrollTop', { configurable: true, value: 200, writable: true })
  viewport.dispatchEvent(new Event('scroll'))
}

describe('host matrix', () => {
  const preview = 'Ship the footer label before the quota row wraps'

  it('shows the pill on a coarse browser at 640 or wider and leaves the pin off', async () => {
    $touchPointer.set(true)
    $narrowViewport.set(false)

    const view = renderThread([
      textMessage('u1', 'user', preview),
      textMessage('a1', 'assistant', 'The reply fills the column.')
    ])

    readInsideReply(view.container)

    await waitFor(() => expect(pillOf(view.container)?.getAttribute('aria-hidden')).not.toBe('true'))
    const root = view.container.querySelector<HTMLElement>('[data-message-id="u1"]')
    expect(root?.className.split(/\s+/)).not.toContain('sticky')
    expect(root?.className.split(/\s+/)).not.toContain('z-40')
    expect(groupObservations()).toBe(0)
  })

  it('keeps sticky mode on wide native Electron even when the pointer is coarse', async () => {
    window.matchMedia = vi.fn().mockImplementation((query: string) => ({
      matches: query.includes('coarse') || query.includes('hover: none'),
      media: query,
      addEventListener() {},
      removeEventListener() {},
      addListener() {},
      removeListener() {},
      dispatchEvent() {
        return false
      },
      onchange: null
    })) as unknown as typeof window.matchMedia
    $touchPointer.set(false)
    $narrowViewport.set(false)
    const view = renderThread([textMessage('u1', 'user', preview), textMessage('a1', 'assistant', 'Reply')])
    const root = view.container.querySelector<HTMLElement>('[data-message-id="u1"]')

    expect(root?.classList.contains('sticky')).toBe(true)
    expect(root?.classList.contains('z-40')).toBe(true)
    expect(pillOf(view.container)?.getAttribute('aria-hidden')).not.toBe('false')
    await waitFor(() => expect(groupObservations()).toBeGreaterThan(0))
  })

  it('shows the pill below 640 on native Electron from the narrow atom alone', async () => {
    $touchPointer.set(false)
    $narrowViewport.set(true)
    const view = renderThread([textMessage('u1', 'user', preview), textMessage('a1', 'assistant', 'Reply')])
    readInsideReply(view.container)

    await waitFor(() => {
      expect(pillOf(view.container)?.getAttribute('data-edge')).toBe('top')
      expect(pillOf(view.container)?.getAttribute('aria-hidden')).not.toBe('true')
    })
    const root = view.container.querySelector<HTMLElement>('[data-message-id="u1"]')
    expect(root?.classList.contains('sticky')).toBe(false)
  })

  it('keeps the pill off and the clip hook mounted on a wide fine pointer at 520px tall', async () => {
    window.matchMedia = vi.fn().mockImplementation((query: string) => ({
      matches: query.includes('max-height: 520'),
      media: query,
      addEventListener() {},
      removeEventListener() {},
      addListener() {},
      removeListener() {},
      dispatchEvent() {
        return false
      },
      onchange: null
    })) as unknown as typeof window.matchMedia
    $touchPointer.set(false)
    $narrowViewport.set(false)
    const view = renderThread([textMessage('u1', 'user', preview), textMessage('a1', 'assistant', 'Reply')])
    const root = view.container.querySelector<HTMLElement>('[data-message-id="u1"]')

    expect(root?.classList.contains('sticky')).toBe(true)
    expect(pillOf(view.container) == null || pillOf(view.container)?.getAttribute('aria-hidden') === 'true').toBe(true)
    await waitFor(() => expect(groupObservations()).toBeGreaterThan(0))
  })
})

describe('J1 read a long reply and jump to the current prompt', () => {
  const preview = 'Ship the footer label before the quota row wraps'

  it('J1 start to M1-scrolled-into-reply shows the current prompt clear of the pin', async () => {
    $narrowViewport.set(true)

    const view = renderJump({
      messages: [textMessage('current', 'user', preview), textMessage('reply', 'assistant', 'A long reply')],
      prompts: [{ id: 'current', contentY: 100 }],
      initialScroll: 800,
      clientHeight: 400
    })

    await waitFor(() => expect(entryOf()?.visible).toBe(true))
    const button = pillOf(view.container)
    expect(button?.textContent).toContain('↑')
    expect(button?.textContent).toContain(preview)
    expect(button?.getAttribute('aria-label')).toBe(`Jump up to prompt: ${preview}`)
    expect(button?.getAttribute('data-rail')).toBe('on')
    expect(view.container.querySelector('[data-message-id="current"]')?.className ?? '').not.toContain('sticky')
  })

  it('J1 M1-scrolled-into-reply to end lands in the Variant B band and keeps the bottom pill', async () => {
    const view = renderJump({
      messages: [
        textMessage('earlier', 'user', 'Check the clamp'),
        textMessage('current', 'user', 'Ship the footer label before the quota row wraps')
      ],
      prompts: [
        { id: 'earlier', contentY: 100 },
        { id: 'current', contentY: 900 }
      ],
      // Scrolled into current's reply (outer top above the landing line), not parked just below it.
      initialScroll: 1100,
      clientHeight: 400
    })

    await waitFor(() => expect(pillOf(view.container)?.textContent).toContain('Ship the footer'))
    const viewport = view.container.querySelector<HTMLElement>('[data-slot="aui_thread-viewport"]')!
    fireEvent.click(pillOf(view.container)!)

    await waitFor(() => {
      const outer = readPromptOuterTop(viewport, 'current')
      const landing = measurePromptJumpLanding(viewport.parentElement as HTMLElement, viewport, false)
      expect(outer).not.toBeNull()
      expect(alreadyAtLanding(outer!, viewport.getBoundingClientRect().top, landing)).toBe(true)
    })
    expect(view.container.querySelectorAll('.thread-jump-button').length).toBeGreaterThan(1)
    expect(pillOf(view.container)?.textContent).toContain('Check the clamp')
  })

  it('names the prompt the reader is inside when a newer prompt is below the viewport', async () => {
    const view = renderJump({
      messages: [
        textMessage('earlier', 'user', 'Rewrite the notes'),
        textMessage('current', 'user', 'Ship the notes to the team'),
        textMessage('newer', 'user', 'Summarize the release')
      ],
      prompts: [
        { id: 'earlier', contentY: 100 },
        { id: 'current', contentY: 900 },
        { id: 'newer', contentY: 1800 }
      ],
      initialScroll: 1100,
      clientHeight: 400
    })

    await waitFor(() => expect(pillOf(view.container)?.textContent).toContain('Ship the notes to the team'))
    expect(pillOf(view.container)?.textContent).not.toContain('Summarize the release')

    const viewport = view.container.querySelector<HTMLElement>('[data-slot="aui_thread-viewport"]')!
    fireEvent.click(pillOf(view.container)!)

    await waitFor(() => {
      const outer = readPromptOuterTop(viewport, 'current')
      const landing = measurePromptJumpLanding(viewport.parentElement as HTMLElement, viewport, false)
      expect(outer).not.toBeNull()
      expect(alreadyAtLanding(outer!, viewport.getBoundingClientRect().top, landing)).toBe(true)
      expect(pillOf(view.container)?.textContent).toContain('Rewrite the notes')
    })
    expect(pillOf(view.container)?.textContent).not.toContain('Summarize the release')
  })
})

describe('J2 repeat-tap through loaded prompts', () => {
  it('J2 start to M2-label-is-previous names the earlier human and skips notices', async () => {
    const view = renderJump({
      messages: [
        textMessage('earlier', 'user', 'Check the clamp'),
        textMessage('process', 'user', '[IMPORTANT: Background process build finished]'),
        textMessage('agent', 'user', 'Message from Ada: shipped the notes'),
        textMessage('current', 'user', 'Ship the footer label')
      ],
      prompts: [
        { id: 'earlier', contentY: 100 },
        { id: 'current', contentY: 900 }
      ],
      initialScroll: 900 - 43.68,
      clientHeight: 400
    })

    await waitFor(() => expect(pillOf(view.container)?.textContent).toContain('Check the clamp'))
    expect(pillOf(view.container)?.textContent).not.toContain('Background process')
    expect(pillOf(view.container)?.textContent).not.toContain('Message from')
    expect(pillOf(view.container)?.textContent).not.toContain('Ship the footer')
  })

  it('J2 M2-label-is-previous to end lands that human, and a hidden row raises render budget with no fetch', async () => {
    const expandWindow = vi.fn(async () => true)
    const revealed: string[] = []
    const [hidden, setHidden] = [false, vi.fn()]
    void hidden
    void setHidden

    function Fixture() {
      const [showHidden, setShowHidden] = useState(false)

      const prompts = showHidden
        ? [
            { id: 'hidden', contentY: 40 },
            { id: 'current', contentY: 900 }
          ]
        : [{ id: 'current', contentY: 900 }]

      return (
        <Runtime
          messages={[
            textMessage('hidden', 'user', 'Hidden in the store'),
            textMessage('current', 'user', 'Ship the footer label')
          ]}
        >
          <TranscriptWindowProvider value={{ olderAvailable: false, expandWindow }}>
            <JumpSurface
              expandWindow={expandWindow}
              initialScroll={900 - 43.68}
              messages={[]}
              prompts={prompts}
              revealHidden={id => {
                revealed.push(id)
                setShowHidden(true)

                return true
              }}
            />
          </TranscriptWindowProvider>
        </Runtime>
      )
    }

    const view = render(<Fixture />)
    await waitFor(() => expect(pillOf(view.container)?.textContent).toContain('Hidden in the store'))
    fireEvent.click(pillOf(view.container)!)
    await waitFor(() => expect(revealed).toEqual(['hidden']))
    expect(expandWindow).not.toHaveBeenCalled()
    const viewport = view.container.querySelector<HTMLElement>('[data-slot="aui_thread-viewport"]')!
    await waitFor(() => {
      const outer = readPromptOuterTop(viewport, 'hidden')
      const landing = measurePromptJumpLanding(viewport.parentElement as HTMLElement, viewport, false)
      expect(alreadyAtLanding(outer!, viewport.getBoundingClientRect().top, landing)).toBe(true)
    })
  })
})

describe('J3 step past the earliest loaded prompt', () => {
  it('loads older history when Show earlier clamps the first prompt to the top of the scroller', async () => {
    const expandWindow = vi.fn(async () => true)
    // The first prompt's content starts at 32px (Show earlier is 26px plus a 6px margin).
    // Stick-to-bottom holds scrollTop at its max, so the box is above the viewport, and
    // scrolling to 0 only reaches delta 32 — still above the 43.68 landing line.

    const view = renderJump({
      messages: [textMessage('earliest', 'user', 'First mounted prompt', 50)],
      prompts: [{ id: 'earliest', contentY: 32 }],
      initialScroll: 173,
      showEarlier: true,
      olderAvailable: true,
      expandWindow,
      clientHeight: 480,
      scrollHeight: 653
    })

    await waitFor(() => expect(pillOf(view.container)).toBeTruthy())
    const viewport = view.container.querySelector<HTMLElement>('[data-slot="aui_thread-viewport"]')!
    const button = view.container.querySelector<HTMLButtonElement>('[data-slot="aui_thread-content"] > button')!
    vi.spyOn(button, 'getBoundingClientRect').mockReturnValue(rect(-173, 28))
    button.style.marginBottom = '6px'
    fireEvent.scroll(viewport)

    await waitFor(() => expect(pillOf(view.container)?.textContent).toContain('First mounted prompt'))
    expect(pillOf(view.container)?.textContent).not.toContain('Earlier prompt')
    const landing = measurePromptJumpLanding(viewport.parentElement as HTMLElement, viewport, true)
    const outer = readPromptOuterTop(viewport, 'earliest')!
    const viewportTop = viewport.getBoundingClientRect().top
    expect(viewport.scrollTop).toBe(173)
    expect(outer).toBeCloseTo(-141)
    expect(alreadyAtLanding(outer, viewportTop, landing, viewport.scrollTop)).toBe(false)

    fireEvent.click(pillOf(view.container)!)
    expect(expandWindow).not.toHaveBeenCalled()

    await waitFor(() => expect(viewport.scrollTop).toBeLessThanOrEqual(PROMPT_JUMP_SLACK_EPSILON_PX))
    await waitFor(() => expect(pillOf(view.container)?.textContent).toContain('Earlier prompt'))
    expect(pillOf(view.container)?.textContent).not.toContain('First mounted')
    const topped = readPromptOuterTop(viewport, 'earliest')!
    expect(topped).toBeCloseTo(32)
    expect(alreadyAtLanding(topped, viewport.getBoundingClientRect().top, landing, viewport.scrollTop)).toBe(true)
    expect(alreadyAtLanding(32, 0, landing, 0)).toBe(true)

    fireEvent.click(pillOf(view.container)!)
    expect(expandWindow).toHaveBeenCalledTimes(1)
    expect(entryOf()?.phase).toBe('loading')
    expect(pillOf(view.container)?.getAttribute('aria-busy')).toBe('true')
    expect(pillOf(view.container)?.querySelector('[data-prompt-jump-disc]')).toBeTruthy()
  })

  it('retires when the earliest prompt is top-clamped and nothing precedes it', async () => {
    const view = renderJump({
      messages: [textMessage('earliest', 'user', 'Draft the launch notes')],
      prompts: [{ id: 'earliest', contentY: 0 }],
      initialScroll: 220,
      olderAvailable: false,
      clientHeight: 480,
      scrollHeight: 900
    })

    await waitFor(() => expect(pillOf(view.container)?.textContent).toContain('Draft the launch notes'))
    const viewport = view.container.querySelector<HTMLElement>('[data-slot="aui_thread-viewport"]')!
    expect(viewport.scrollTop).toBe(220)
    expect(readPromptOuterTop(viewport, 'earliest')).toBeCloseTo(-220)

    fireEvent.click(pillOf(view.container)!)
    await waitFor(() => {
      expect(viewport.scrollTop).toBeLessThanOrEqual(PROMPT_JUMP_SLACK_EPSILON_PX)
      expect(pillOf(view.container)?.getAttribute('data-state')).toBe('out')
    })
    expect(readPromptOuterTop(viewport, 'earliest') ?? 0).toBeGreaterThanOrEqual(-PROMPT_JUMP_SLACK_EPSILON_PX)
    expect(pillOf(view.container)?.getAttribute('aria-hidden')).toBe('true')
  })

  it('J3 start to M3-parked-on-earliest stays idle with Show earlier fully below the pill', async () => {
    const view = renderJump({
      messages: [textMessage('earliest', 'user', 'First mounted prompt', 50)],
      prompts: [{ id: 'earliest', contentY: 900 }],
      initialScroll: 900 - (3.68 + 32 + 8),
      showEarlier: true,
      olderAvailable: true,
      clientHeight: 400
    })

    await waitFor(() => expect(entryOf()?.phase).toBe('idle'))
    expect(entryOf()?.visible).toBe(true)
    expect(pillOf(view.container)?.textContent).toMatch(/Earlier prompt|First mounted/)
    const pill = pillOf(view.container)!
    const button = view.container.querySelector<HTMLButtonElement>('[data-slot="aui_thread-content"] > button')!
    vi.spyOn(pill, 'getBoundingClientRect').mockReturnValue(rect(3.68, 32))
    vi.spyOn(button, 'getBoundingClientRect').mockReturnValue(rect(40, 28))
    const pillBox = pill.getBoundingClientRect()
    const buttonBox = button.getBoundingClientRect()
    expect(buttonBox.top).toBeGreaterThanOrEqual(pillBox.bottom)
    expect(buttonBox.bottom > pillBox.top && buttonBox.top < pillBox.bottom).toBe(false)
  })

  it('J3 M3 to end loads once, lands from the layout effect, and a failed fetch can be retried', async () => {
    let release: ((value: boolean) => void) | undefined
    let before: (() => void) | undefined

    const expandWindow = vi.fn(
      (callback?: () => void) =>
        new Promise<boolean>(resolve => {
          before = callback
          release = resolve
        })
    )

    const writes: number[] = []

    function Fixture({ fail = false }: { fail?: boolean }) {
      const [messages, setMessages] = useState<ThreadMessage[]>([textMessage('earliest', 'user', 'First mounted prompt', 50)])
      const [prompts, setPrompts] = useState([{ id: 'earliest', contentY: 900 }])

      const expand = fail
        ? vi.fn(async () => false)
        : async (callback?: () => void) => {
            const result = expandWindow(callback)
            void result.then(ok => {
              if (!ok) {
                return
              }

              setMessages([
                textMessage('older', 'user', 'Older stored prompt', 10),
                textMessage('earliest', 'user', 'First mounted prompt', 50)
              ])
              setPrompts([
                { id: 'older', contentY: 80 },
                { id: 'earliest', contentY: 900 }
              ])
            })

            return result
          }

      return (
        <Runtime messages={messages}>
          <TranscriptWindowProvider value={{ olderAvailable: true, expandWindow: expand }}>
            <JumpSurface
              expandWindow={expand}
              initialScroll={900 - 43.68}
              messages={messages}
              olderAvailable
              prompts={prompts}
              showEarlier
            />
          </TranscriptWindowProvider>
        </Runtime>
      )
    }

    const view = render(<Fixture />)
    await waitFor(() => expect(pillOf(view.container)).toBeTruthy())
    const viewport = view.container.querySelector<HTMLElement>('[data-slot="aui_thread-viewport"]')!
    const scrollBefore = viewport.scrollTop
    const descriptor = Object.getOwnPropertyDescriptor(viewport, 'scrollTop')
    Object.defineProperty(viewport, 'scrollTop', {
      configurable: true,
      get: () => descriptor?.get?.call(viewport) ?? scrollBefore,
      set: (value: number) => {
        writes.push(value)
        descriptor?.set?.call(viewport, value)
      }
    })

    fireEvent.click(pillOf(view.container)!)
    expect(entryOf()?.phase).toBe('loading')
    expect(pillOf(view.container)?.getAttribute('aria-busy')).toBe('true')
    expect(pillOf(view.container)?.querySelector('[data-prompt-jump-disc]')).toBeTruthy()
    expect(pillOf(view.container)?.textContent).not.toContain('Loading earlier prompt')
    expect(expandWindow).toHaveBeenCalledTimes(1)
    fireEvent.click(pillOf(view.container)!)
    expect(expandWindow).toHaveBeenCalledTimes(1)

    await act(async () => {
      before?.()
      release?.(true)
      await Promise.resolve()
    })

    await waitFor(() => {
      expect(writes.length).toBe(1)
      const outer = readPromptOuterTop(viewport, 'older')
      const first = viewport.querySelector('[data-message-id]')

      const includeEarlier =
        Boolean(view.container.querySelector('[data-slot="aui_thread-content"] > button')) &&
        first?.getAttribute('data-message-id') === 'older'

      const landing = measurePromptJumpLanding(viewport.parentElement as HTMLElement, viewport, includeEarlier)
      expect(outer).not.toBeNull()
      expect(alreadyAtLanding(outer!, viewport.getBoundingClientRect().top, landing)).toBe(true)
      expect(entryOf()?.phase).toBe('idle')
    })
    const after = writes.length
    await act(async () => {
      await Promise.resolve()
    })
    expect(writes.length).toBe(after)
    expect(pillOf(view.container)?.textContent).toContain('Earlier prompt')

    cleanup()
    writes.length = 0
    const failed = render(<Fixture fail />)
    await waitFor(() => expect(pillOf(failed.container)).toBeTruthy())
    const failedViewport = failed.container.querySelector<HTMLElement>('[data-slot="aui_thread-viewport"]')!
    const failedScroll = failedViewport.scrollTop
    const label = pillOf(failed.container)?.textContent
    fireEvent.click(pillOf(failed.container)!)
    await waitFor(() => expect(entryOf()?.phase).toBe('idle'))
    expect(failedViewport.scrollTop).toBe(failedScroll)
    expect(pillOf(failed.container)?.textContent).toBe(label)
    fireEvent.click(pillOf(failed.container)!)
    await waitFor(() => expect(entryOf()?.phase).toBe('idle'))
  })
})

describe('older page without a human prompt', () => {
  it('returns to idle when the loaded page adds no human before the anchor', async () => {
    let release: ((value: boolean) => void) | undefined
    let before: (() => void) | undefined

    const expandWindow = vi.fn(
      (callback?: () => void) =>
        new Promise<boolean>(resolve => {
          before = callback
          release = resolve
        })
    )

    function Fixture() {
      const [messages, setMessages] = useState<ThreadMessage[]>([textMessage('earliest', 'user', 'First mounted prompt', 50)])

      const expand = async (callback?: () => void) => {
        const result = expandWindow(callback)
        void result.then(ok => {
          if (!ok) {
            return
          }

          setMessages([
            textMessage('note', 'assistant', 'A page with no human prompt'),
            textMessage('earliest', 'user', 'First mounted prompt', 50)
          ])
        })

        return result
      }

      return (
        <Runtime messages={messages}>
          <TranscriptWindowProvider value={{ olderAvailable: true, expandWindow: expand }}>
            <JumpSurface
              expandWindow={expand}
              initialScroll={900 - 43.68}
              messages={messages}
              olderAvailable
              prompts={[{ id: 'earliest', contentY: 900 }]}
              showEarlier
            />
          </TranscriptWindowProvider>
        </Runtime>
      )
    }

    const view = render(<Fixture />)
    await waitFor(() => expect(pillOf(view.container)?.textContent).toContain('Earlier prompt'))
    const viewport = view.container.querySelector<HTMLElement>('[data-slot="aui_thread-viewport"]')!
    const scrollBefore = viewport.scrollTop
    fireEvent.click(pillOf(view.container)!)
    expect(entryOf()?.phase).toBe('loading')

    await act(async () => {
      before?.()
      release?.(true)
      await Promise.resolve()
    })

    await waitFor(() => expect(entryOf()?.phase).toBe('idle'))
    expect(viewport.scrollTop).toBeCloseTo(scrollBefore)
    expect(pillOf(view.container)?.getAttribute('aria-busy')).not.toBe('true')
  })
})

describe('J4 cancel an in-flight jump', () => {
  it('J4 start to M4-in-flight keeps the jump alive across its own scroll write', async () => {
    const view = renderJump({
      messages: [textMessage('current', 'user', 'Ship the footer label')],
      prompts: [{ id: 'current', contentY: 200 }],
      initialScroll: 0,
      clientHeight: 800
    })

    await waitFor(() => expect(pillOf(view.container)).toBeTruthy())
    const viewport = view.container.querySelector<HTMLElement>('[data-slot="aui_thread-viewport"]')!
    let suppressed = false
    const descriptor = Object.getOwnPropertyDescriptor(viewport, 'scrollTop')
    Object.defineProperty(viewport, 'scrollTop', {
      configurable: true,
      get: () => descriptor?.get?.call(viewport) ?? 0,
      set: (value: number) => {
        suppressed = isPromptJumpScrollSuppressed(viewport)
        descriptor?.set?.call(viewport, value)
      }
    })

    fireEvent.click(pillOf(view.container)!)
    expect(suppressed).toBe(true)
    expect(entryOf()?.phase === 'loading' || entryOf()?.visible).toBeTruthy()
  })

  it('J4 M4-in-flight to end aborts real gestures and ignores a late page on the same session', async () => {
    let before: (() => void) | undefined

    const expandWindow = vi.fn(
      (callback?: () => void) =>
        new Promise<boolean>(resolve => {
          before = () => {
            callback?.()
            resolve(true)
          }
        })
    )

    const view = renderJump({
      messages: [textMessage('earliest', 'user', 'First mounted prompt', 50)],
      prompts: [{ id: 'earliest', contentY: 900 }],
      initialScroll: 900 - 43.68,
      olderAvailable: true,
      showEarlier: true,
      expandWindow,
      clientHeight: 400
    })

    await waitFor(() => expect(pillOf(view.container)).toBeTruthy())
    const viewport = view.container.querySelector<HTMLElement>('[data-slot="aui_thread-viewport"]')!
    fireEvent.click(pillOf(view.container)!)
    expect(entryOf()?.phase).toBe('loading')
    const parked = viewport.scrollTop

    fireEvent.wheel(viewport, { deltaY: -10 })
    expect(entryOf()?.phase).toBe('idle')
    await act(async () => {
      before?.()
      await Promise.resolve()
    })
    expect(viewport.scrollTop).toBe(parked)

    fireEvent.click(pillOf(view.container)!)
    expect(expandWindow).toHaveBeenCalledTimes(2)
    fireEvent.touchStart(viewport)
    expect(entryOf()?.phase).toBe('idle')
    expect(viewport.scrollTop).toBe(parked)

    fireEvent.click(pillOf(view.container)!)
    viewport.dispatchEvent(new Event('scroll'))
    expect(entryOf()?.phase).toBe('idle')

    fireEvent.click(pillOf(view.container)!)
    requestThreadPageScroll(-1, 'session-1')
    expect(entryOf()?.phase).toBe('idle')
    expect(viewport.scrollTop).toBe(parked)
  })
})

describe('J5 fold and the 640px boundary', () => {
  it('J5 start to M5-unfolded keeps an in-flight jump when touch stays true at 840', async () => {
    $narrowViewport.set(true)
    $touchPointer.set(true)
    let release: (() => void) | undefined

    const expandWindow = vi.fn(
      () =>
        new Promise<boolean>(resolve => {
          release = () => resolve(true)
        })
    )

    const view = renderJump({
      messages: [textMessage('earliest', 'user', 'First mounted prompt', 40)],
      prompts: [{ id: 'earliest', contentY: 900 }],
      initialScroll: 900 - 43.68,
      olderAvailable: true,
      expandWindow,
      topPillMode: true
    })

    await waitFor(() => expect(pillOf(view.container)).toBeTruthy())
    fireEvent.click(pillOf(view.container)!)
    expect(entryOf()?.phase).toBe('loading')

    $narrowViewport.set(false)
    view.rerender(
      <JumpHarness
        expandWindow={expandWindow}
        initialScroll={900 - 43.68}
        messages={[textMessage('earliest', 'user', 'First mounted prompt', 40)]}
        olderAvailable
        prompts={[{ id: 'earliest', contentY: 900 }]}
        topPillMode
      />
    )
    expect(entryOf()?.phase).toBe('loading')
    expect(pillOf(view.container)?.getAttribute('data-edge')).toBe('top')
    release?.()
  })

  it('J5 M5-unfolded to end swaps with the fine-pointer 640 boundary and aborts on the way back to sticky', async () => {
    $narrowViewport.set(true)
    $touchPointer.set(false)
    const expandWindow = vi.fn(() => new Promise<boolean>(() => {}))
    const messages = [textMessage('earliest', 'user', 'First mounted prompt', 40)]

    const view = render(
      <Runtime messages={messages}>
        <TranscriptWindowProvider value={{ olderAvailable: true, expandWindow }}>
          <JumpSurface expandWindow={expandWindow} initialScroll={900 - 43.68} messages={messages} olderAvailable prompts={[{ id: 'earliest', contentY: 900 }]} topPillMode />
        </TranscriptWindowProvider>
      </Runtime>
    )

    await waitFor(() => expect(pillOf(view.container)?.getAttribute('data-rail')).toBe('on'))
    fireEvent.click(pillOf(view.container)!)
    expect(entryOf()?.phase).toBe('loading')

    view.rerender(
      <Runtime messages={messages}>
        <TranscriptWindowProvider value={{ olderAvailable: true, expandWindow }}>
          <JumpSurface
            expandWindow={expandWindow}
            initialScroll={900 - 43.68}
            messages={messages}
            olderAvailable
            prompts={[{ id: 'earliest', contentY: 900 }]}
            topPillMode={false}
          />
        </TranscriptWindowProvider>
      </Runtime>
    )
    await waitFor(() => expect(entryOf()?.phase ?? 'idle').toBe('idle'))
    expect(pillOf(view.container)?.getAttribute('aria-hidden')).toBe('true')
  })
})

describe('J6 focus, empty sessions, motion, attachments, and notices', () => {
  it('J6 start to M6-exiting marks the pill out when the earliest prompt is in the band', async () => {
    const view = renderJump({
      messages: [textMessage('only', 'user', 'Only prompt')],
      prompts: [{ id: 'only', contentY: 400 }],
      initialScroll: 800,
      clientHeight: 400
    })

    await waitFor(() => expect(pillOf(view.container)?.getAttribute('data-state')).toBe('in'))
    pillOf(view.container)?.focus()
    const viewport = view.container.querySelector<HTMLElement>('[data-slot="aui_thread-viewport"]')!
    viewport.scrollTop = 400 - 43.68
    await waitFor(() => expect(pillOf(view.container)?.getAttribute('data-state')).toBe('out'))
  })

  it('J6 M6-exiting to end moves focus to the prompt or the viewport and never the body', async () => {
    const view = renderJump({
      messages: [textMessage('only', 'user', 'Only prompt')],
      prompts: [{ id: 'only', contentY: 400 }],
      initialScroll: 800,
      clientHeight: 400
    })

    await waitFor(() => expect(pillOf(view.container)?.getAttribute('data-state')).toBe('in'))
    const button = pillOf(view.container)!
    button.focus()
    const viewport = view.container.querySelector<HTMLElement>('[data-slot="aui_thread-viewport"]')!
    const message = view.container.querySelector<HTMLElement>('[data-message-id="only"]')!
    viewport.scrollTop = 400 - 43.68
    await waitFor(() => expect(button.getAttribute('data-state')).toBe('out'))
    expect(document.activeElement === message || document.activeElement === viewport).toBe(true)
    expect(document.activeElement).not.toBe(document.body)
    expect(document.activeElement).not.toBe(message.querySelector('button'))

    message.focus = () => undefined
    button.focus()
    viewport.scrollTop = 800
    await waitFor(() => expect(button.getAttribute('data-state')).toBe('in'))
    viewport.scrollTop = 400 - 43.68
    await waitFor(() => expect(document.activeElement).toBe(viewport))
  })

  it('hides for an empty session, a session with no human, and HUD, and labels an attachment', async () => {
    const empty = renderJump({ messages: [], prompts: [] })
    await act(async () => {
      await Promise.resolve()
    })
    expect(entryOf()?.visible ?? false).toBe(false)

    cleanup()

    const assistants = renderJump({
      messages: [textMessage('a1', 'assistant', 'Only a reply')],
      prompts: []
    })

    await act(async () => {
      await Promise.resolve()
    })
    expect(entryOf()?.visible ?? false).toBe(false)

    cleanup()

    const hud = renderJump({
      messages: [textMessage('only', 'user', 'Only prompt')],
      prompts: [{ id: 'only', contentY: 100 }],
      initialScroll: 800,
      hud: true
    })

    await waitFor(() => expect(pillOf(hud.container)?.getAttribute('aria-hidden')).toBe('true'))

    cleanup()

    const chip = renderJump({
      messages: [textMessage('chip', 'user', '', undefined, ['@file:notes.txt'])],
      prompts: [{ id: 'chip', contentY: 100 }],
      initialScroll: 800
    })

    await waitFor(() => expect(pillOf(chip.container)?.textContent).toContain('Attachment'))
    expect(pillOf(chip.container)?.getAttribute('aria-label')).toBe('Jump up to prompt: Attachment')
  })

  it('uses an instant scroll for every distance when motion is reduced', async () => {
    window.matchMedia = vi.fn().mockImplementation((query: string) => ({
      matches: query.includes('prefers-reduced-motion'),
      media: query,
      addEventListener() {},
      removeEventListener() {},
      addListener() {},
      removeListener() {},
      dispatchEvent() {
        return false
      },
      onchange: null
    })) as unknown as typeof window.matchMedia

    const view = renderJump({
      messages: [textMessage('current', 'user', 'Ship the footer label')],
      prompts: [{ id: 'current', contentY: 200 }],
      initialScroll: 0,
      clientHeight: 800
    })

    await waitFor(() => expect(pillOf(view.container)).toBeTruthy())
    const viewport = view.container.querySelector<HTMLElement>('[data-slot="aui_thread-viewport"]')!
    fireEvent.click(pillOf(view.container)!)
    const landing = measurePromptJumpLanding(viewport.parentElement as HTMLElement, viewport, false)
    expect(viewport.scrollTop).toBeCloseTo(200 - landing.landingOffset)

    cleanup()

    const longHop = renderJump({
      messages: [textMessage('current', 'user', 'Ship the footer label')],
      prompts: [{ id: 'current', contentY: 100 }],
      initialScroll: 800,
      clientHeight: 200
    })

    await waitFor(() => expect(pillOf(longHop.container)).toBeTruthy())
    const longViewport = longHop.container.querySelector<HTMLElement>('[data-slot="aui_thread-viewport"]')!
    fireEvent.click(pillOf(longHop.container)!)
    const longLanding = measurePromptJumpLanding(longViewport.parentElement as HTMLElement, longViewport, false)
    expect(longViewport.scrollTop).toBeCloseTo(100 - longLanding.landingOffset)
  })
})

describe('timeline index reach', () => {
  it('limits label lookup to one in-flight call per anchor and ignores an unreachable mark', async () => {
    const fetchSpy = vi.spyOn(timelineIndex, 'fetchTimelineIndex').mockImplementation(() => new Promise(() => undefined as never))
    const previousSpy = vi.spyOn(timelineIndex, 'previousPromptRowId').mockResolvedValue(10)
    vi.spyOn(timelineIndex, 'cachedTimelineIndex').mockReturnValue(undefined)
    const storedId = atom<string | null>('stored-1')

    const view = render(
      <SessionViewProvider value={{ ...PRIMARY_SESSION_VIEW, $storedId: storedId }}>
        <Runtime messages={[textMessage('earliest', 'user', 'First mounted prompt', 50)]}>
          <TranscriptWindowProvider value={{ olderAvailable: true, expandWindow: async () => true }}>
            <JumpSurface
              initialScroll={900 - 43.68}
              messages={[textMessage('earliest', 'user', 'First mounted prompt', 50)]}
              olderAvailable
              prompts={[{ id: 'earliest', contentY: 900 }]}
              showEarlier
            />
          </TranscriptWindowProvider>
        </Runtime>
      </SessionViewProvider>
    )

    await waitFor(() => expect(fetchSpy).toHaveBeenCalledTimes(1))
    expect(previousSpy).not.toHaveBeenCalled()
    expect(pillOf(view.container)?.textContent).toContain('Earlier prompt')
    const viewport = view.container.querySelector<HTMLElement>('[data-slot="aui_thread-viewport"]')!

    for (let tick = 0; tick < 5; tick += 1) {
      fireEvent.scroll(viewport)
    }

    expect(fetchSpy).toHaveBeenCalledTimes(1)
  })
})

describe('keyboard viewport pin', () => {
  it('stays visible and aria-disabled while the pin owns scrollTop and does not start a jump', async () => {
    const expandWindow = vi.fn(async () => true)

    const view = renderJump({
      messages: [textMessage('current', 'user', 'Ship the footer label')],
      prompts: [{ id: 'current', contentY: 100 }],
      initialScroll: 800,
      expandWindow,
      olderAvailable: true
    })

    await waitFor(() => expect(pillOf(view.container)?.getAttribute('data-state')).toBe('in'))
    const viewport = view.container.querySelector<HTMLElement>('[data-slot="aui_thread-viewport"]')!
    viewport.setAttribute('data-keyboard-pin', 'true')
    await waitFor(() => expect(pillOf(view.container)?.getAttribute('aria-disabled')).toBe('true'))
    expect(pillOf(view.container)?.hasAttribute('disabled')).toBe(false)
    const scrollBefore = viewport.scrollTop
    fireEvent.click(pillOf(view.container)!)
    expect(expandWindow).not.toHaveBeenCalled()
    expect(viewport.scrollTop).toBe(scrollBefore)
    expect(pillOf(view.container)?.getAttribute('aria-hidden')).not.toBe('true')
  })

  it('respects a keyboard pin that is already on the viewport when the observer subscribes', () => {
    const view = renderJump({
      messages: [textMessage('current', 'user', 'Ship the footer label')],
      prompts: [{ id: 'current', contentY: 100 }],
      initialScroll: 800,
      pinned: true
    })

    expect(pillOf(view.container)?.getAttribute('aria-disabled')).toBe('true')
    expect(pillOf(view.container)?.getAttribute('data-state')).toBe('in')
  })
})

describe('session switch aborts an in-flight jump', () => {
  it('cancels a smooth hop when the session changes and keeps the restored scrollTop', async () => {
    allowSmoothMotion()
    const messages = [textMessage('current', 'user', 'Ship the footer label')]
    const prompts = [{ id: 'current', contentY: 900 }]

    const view = render(
      <JumpHarness clientHeight={400} initialScroll={1100} messages={messages} prompts={prompts} scrollHeight={5000} sessionId="session-a" />
    )

    await waitFor(() => expect(pillOf(view.container)?.textContent).toContain('Ship the footer'))
    const frames = holdAnimationFrames()
    const viewport = view.container.querySelector<HTMLElement>('[data-slot="aui_thread-viewport"]')!
    fireEvent.click(pillOf(view.container)!)
    const hopFrames = [...frames.keys()]
    expect(hopFrames.length).toBeGreaterThanOrEqual(2)

    view.rerender(
      <JumpHarness clientHeight={400} initialScroll={1100} messages={messages} prompts={prompts} scrollHeight={5000} sessionId="session-b" />
    )

    const restored = 40
    viewport.scrollTop = restored
    expect(viewport.scrollTop).toBe(restored)

    const survivors = hopFrames.filter(id => frames.has(id))
    let now = 1000

    act(() => {
      for (const id of survivors) {
        const callback = frames.get(id)

        frames.delete(id)
        callback?.(now)
        now += 50
      }

      for (let tick = 0; tick < 12 && frames.size > 0; tick += 1) {
        now += 50
        runFrameBatch(frames, now)
      }
    })

    expect(viewport.scrollTop).toBe(restored)
    expect(survivors).toEqual([])
    expect(entryOf('session-b')?.phase).not.toBe('loading')
  })

  it('drops a late expandWindow when the session changes and does not stick the next pill on loading', async () => {
    let before: (() => void) | undefined
    let release: ((value: boolean) => void) | undefined
    const landingIntentRef = { current: null as PromptJumpLandingIntent | null }
    const metricsRef = { current: null as JumpMetrics | null }

    const expandWindow = vi.fn(
      (callback?: () => void) =>
        new Promise<boolean>(resolve => {
          before = callback
          release = resolve
        })
    )

    function Fixture({ sessionId }: { sessionId: string }) {
      const [messages, setMessages] = useState<ThreadMessage[]>([textMessage('earliest', 'user', 'First mounted prompt', 50)])
      const [prompts, setPrompts] = useState([{ id: 'earliest', contentY: 900 }])

      const expand = async (callback?: () => void) => {
        const result = expandWindow(callback)

        void result.then(ok => {
          if (!ok) {
            return
          }

          setMessages([
            textMessage('older', 'user', 'Older stored prompt', 10),
            textMessage('earliest', 'user', 'First mounted prompt', 50)
          ])
          setPrompts([
            { id: 'older', contentY: 200 },
            { id: 'earliest', contentY: 900 }
          ])
        })

        return result
      }

      return (
        <Runtime messages={messages}>
          <TranscriptWindowProvider value={{ olderAvailable: true, expandWindow: expand }}>
            <JumpSurface
              expandWindow={expand}
              initialScroll={900 - 43.68}
              landingIntentRef={landingIntentRef}
              messages={messages}
              metricsRef={metricsRef}
              olderAvailable
              prompts={prompts}
              sessionId={sessionId}
              showEarlier
            />
          </TranscriptWindowProvider>
        </Runtime>
      )
    }

    const view = render(<Fixture sessionId="session-a" />)
    await waitFor(() => expect(pillOf(view.container)?.textContent).toContain('Earlier prompt'))
    const viewport = view.container.querySelector<HTMLElement>('[data-slot="aui_thread-viewport"]')!
    fireEvent.click(pillOf(view.container)!)
    expect(entryOf('session-a')?.phase).toBe('loading')
    expect(expandWindow).toHaveBeenCalledTimes(1)
    const parked = viewport.scrollTop
    const writesBefore = metricsRef.current?.writes ?? 0

    view.rerender(<Fixture sessionId="session-b" />)
    expect(entryOf('session-a')?.phase).toBe('idle')
    expect(entryOf('session-b')?.phase).not.toBe('loading')
    expect(pillOf(view.container)?.getAttribute('aria-busy')).not.toBe('true')

    await act(async () => {
      before?.()
      expect(landingIntentRef.current).toBeNull()
      release?.(true)
      await Promise.resolve()
    })

    expect(landingIntentRef.current).toBeNull()
    expect(viewport.scrollTop).toBe(parked)
    expect(metricsRef.current?.writes).toBe(writesBefore)
    expect(entryOf('session-a')?.phase).toBe('idle')
    expect(entryOf('session-b')?.phase).not.toBe('loading')
    expect(pillOf(view.container)?.getAttribute('aria-busy')).not.toBe('true')
  })

  it('aborts an in-flight hop and expandWindow when the pane hides so a late page does not scroll', async () => {
    allowSmoothMotion()
    const messages = [textMessage('current', 'user', 'Ship the footer label')]
    const prompts = [{ id: 'current', contentY: 900 }]

    const view = render(
      <JumpHarness clientHeight={400} initialScroll={1100} messages={messages} prompts={prompts} scrollHeight={5000} sessionId="session-a" />
    )

    await waitFor(() => expect(pillOf(view.container)?.textContent).toContain('Ship the footer'))
    const frames = holdAnimationFrames()
    const viewport = view.container.querySelector<HTMLElement>('[data-slot="aui_thread-viewport"]')!
    fireEvent.click(pillOf(view.container)!)
    const hopFrames = [...frames.keys()]
    expect(hopFrames.length).toBeGreaterThanOrEqual(2)
    const stepId = hopFrames[hopFrames.length - 1]

    view.rerender(
      <JumpHarness
        clientHeight={400}
        initialScroll={1100}
        messages={messages}
        paneVisible={false}
        prompts={prompts}
        scrollHeight={5000}
        sessionId="session-a"
      />
    )

    const restored = 40
    viewport.scrollTop = restored
    expect(frames.has(stepId)).toBe(false)
    let now = 1000

    act(() => {
      for (let tick = 0; tick < 12 && frames.size > 0; tick += 1) {
        now += 50
        runFrameBatch(frames, now)
      }
    })

    expect(viewport.scrollTop).toBe(restored)

    cleanup()
    vi.restoreAllMocks()

    let before: (() => void) | undefined
    let release: ((value: boolean) => void) | undefined
    const landingIntentRef = { current: null as PromptJumpLandingIntent | null }
    const metricsRef = { current: null as JumpMetrics | null }

    const expandWindow = vi.fn(
      (callback?: () => void) =>
        new Promise<boolean>(resolve => {
          before = callback
          release = resolve
        })
    )

    function HiddenFixture({ paneVisible }: { paneVisible: boolean }) {
      const [threadMessages, setThreadMessages] = useState<ThreadMessage[]>([textMessage('earliest', 'user', 'First mounted prompt', 50)])
      const [threadPrompts, setThreadPrompts] = useState([{ id: 'earliest', contentY: 900 }])

      const expand = async (callback?: () => void) => {
        const result = expandWindow(callback)

        void result.then(ok => {
          if (!ok) {
            return
          }

          setThreadMessages([
            textMessage('older', 'user', 'Older stored prompt', 10),
            textMessage('earliest', 'user', 'First mounted prompt', 50)
          ])
          setThreadPrompts([
            { id: 'older', contentY: 200 },
            { id: 'earliest', contentY: 900 }
          ])
        })

        return result
      }

      return (
        <Runtime messages={threadMessages}>
          <TranscriptWindowProvider value={{ olderAvailable: true, expandWindow: expand }}>
            <JumpSurface
              expandWindow={expand}
              initialScroll={900 - 43.68}
              landingIntentRef={landingIntentRef}
              messages={threadMessages}
              metricsRef={metricsRef}
              olderAvailable
              paneVisible={paneVisible}
              prompts={threadPrompts}
              showEarlier
            />
          </TranscriptWindowProvider>
        </Runtime>
      )
    }

    const hidden = render(<HiddenFixture paneVisible />)
    await waitFor(() => expect(pillOf(hidden.container)?.textContent).toContain('Earlier prompt'))
    const hiddenViewport = hidden.container.querySelector<HTMLElement>('[data-slot="aui_thread-viewport"]')!
    fireEvent.click(pillOf(hidden.container)!)
    expect(entryOf()?.phase).toBe('loading')
    const parked = hiddenViewport.scrollTop
    const writesBefore = metricsRef.current?.writes ?? 0

    hidden.rerender(<HiddenFixture paneVisible={false} />)

    await act(async () => {
      before?.()
      expect(landingIntentRef.current).toBeNull()
      release?.(true)
      await Promise.resolve()
    })

    expect(landingIntentRef.current).toBeNull()
    expect(hiddenViewport.scrollTop).toBe(parked)
    expect(metricsRef.current?.writes).toBe(writesBefore)
  })
})

describe('top-clamped layout land settles loading', () => {
  it('settles a top-clamped older prompt under Show earlier and stays ready for the next tap', async () => {
    let before: (() => void) | undefined
    let release: ((value: boolean) => void) | undefined
    const metricsRef = { current: null as JumpMetrics | null }

    const expandWindow = vi.fn(
      (callback?: () => void) =>
        new Promise<boolean>(resolve => {
          before = callback
          release = resolve
        })
    )

    function Fixture() {
      const [messages, setMessages] = useState<ThreadMessage[]>([textMessage('earliest', 'user', 'First mounted prompt', 50)])
      const [prompts, setPrompts] = useState([{ id: 'earliest', contentY: 900 }])

      const expand = async (callback?: () => void) => {
        const result = expandWindow(callback)

        void result.then(ok => {
          if (!ok) {
            return
          }

          setMessages([
            textMessage('older', 'user', 'Older stored prompt', 10),
            textMessage('earliest', 'user', 'First mounted prompt', 50)
          ])
          setPrompts([
            { id: 'older', contentY: 32 },
            { id: 'earliest', contentY: 900 }
          ])
        })

        return result
      }

      return (
        <Runtime messages={messages}>
          <TranscriptWindowProvider value={{ olderAvailable: true, expandWindow: expand }}>
            <JumpSurface
              expandWindow={expand}
              initialScroll={900 - 43.68}
              messages={messages}
              metricsRef={metricsRef}
              olderAvailable
              prompts={prompts}
              showEarlier
            />
          </TranscriptWindowProvider>
        </Runtime>
      )
    }

    const view = render(<Fixture />)
    await waitFor(() => expect(pillOf(view.container)?.textContent).toContain('Earlier prompt'))
    const viewport = view.container.querySelector<HTMLElement>('[data-slot="aui_thread-viewport"]')!
    fireEvent.click(pillOf(view.container)!)
    expect(entryOf()?.phase).toBe('loading')

    await act(async () => {
      before?.()
      release?.(true)
      await Promise.resolve()
    })

    expect(metricsRef.current?.writes).toBe(1)
    expect(viewport.scrollTop).toBeLessThanOrEqual(PROMPT_JUMP_SLACK_EPSILON_PX)
    expect(entryOf()?.phase).toBe('idle')
    expect(pillOf(view.container)?.getAttribute('aria-busy')).not.toBe('true')
    expect(pillOf(view.container)?.textContent).toContain('Earlier prompt')

    fireEvent.click(pillOf(view.container)!)
    expect(expandWindow).toHaveBeenCalledTimes(2)
    expect(entryOf()?.phase).toBe('loading')
    expect(pillOf(view.container)?.getAttribute('aria-busy')).toBe('true')
  })

  it('settles a top-clamped earliest prompt and retires the pill with focus', async () => {
    let before: (() => void) | undefined
    let release: ((value: boolean) => void) | undefined
    const metricsRef = { current: null as JumpMetrics | null }

    const expandWindow = vi.fn(
      (callback?: () => void) =>
        new Promise<boolean>(resolve => {
          before = callback
          release = resolve
        })
    )

    function Fixture() {
      const [messages, setMessages] = useState<ThreadMessage[]>([textMessage('earliest', 'user', 'First mounted prompt', 50)])
      const [prompts, setPrompts] = useState([{ id: 'earliest', contentY: 900 }])
      const [olderAvailable, setOlderAvailable] = useState(true)
      const [showEarlier, setShowEarlier] = useState(true)

      const expand = async (callback?: () => void) => {
        const result = expandWindow(callback)

        void result.then(ok => {
          if (!ok) {
            return
          }

          setOlderAvailable(false)
          setShowEarlier(false)
          setMessages([
            textMessage('oldest', 'user', 'Draft the launch notes', 1),
            textMessage('earliest', 'user', 'First mounted prompt', 50)
          ])
          setPrompts([
            { id: 'oldest', contentY: 0 },
            { id: 'earliest', contentY: 900 }
          ])
        })

        return result
      }

      return (
        <Runtime messages={messages}>
          <TranscriptWindowProvider value={{ olderAvailable, expandWindow: expand }}>
            <JumpSurface
              expandWindow={expand}
              initialScroll={900 - 43.68}
              messages={messages}
              metricsRef={metricsRef}
              olderAvailable={olderAvailable}
              prompts={prompts}
              showEarlier={showEarlier}
            />
          </TranscriptWindowProvider>
        </Runtime>
      )
    }

    const view = render(<Fixture />)
    await waitFor(() => expect(pillOf(view.container)?.textContent).toContain('Earlier prompt'))
    const viewport = view.container.querySelector<HTMLElement>('[data-slot="aui_thread-viewport"]')!
    fireEvent.click(pillOf(view.container)!)
    expect(entryOf()?.phase).toBe('loading')
    const pill = pillOf(view.container)!
    pill.focus()
    expect(document.activeElement).toBe(pill)

    await act(async () => {
      before?.()
      release?.(true)
      await Promise.resolve()
    })

    expect(metricsRef.current?.writes).toBe(1)
    expect(viewport.scrollTop).toBeLessThanOrEqual(PROMPT_JUMP_SLACK_EPSILON_PX)
    expect(entryOf()?.phase ?? 'idle').toBe('idle')
    expect(pill.getAttribute('data-state')).toBe('out')
    expect(pill.getAttribute('aria-hidden')).toBe('true')
    expect(pill.getAttribute('aria-busy')).not.toBe('true')
    const message = view.container.querySelector<HTMLElement>('[data-message-id="oldest"]')
    expect(document.activeElement === message || document.activeElement === viewport).toBe(true)
    expect(document.activeElement).not.toBe(document.body)
  })
})

function countViewportReads(viewport: HTMLElement) {
  let reads = 0
  const original = viewport.getBoundingClientRect.bind(viewport)

  viewport.getBoundingClientRect = () => {
    reads += 1

    return original()
  }

  return () => reads
}

describe('idle layout measurement', () => {
  const preview = 'Ship the footer label before the quota row wraps'

  function idleProps(assistantText: string): JumpProps {
    return {
      clientHeight: 400,
      initialScroll: 800,
      messages: [textMessage('current', 'user', preview), textMessage('reply', 'assistant', assistantText)],
      prompts: [{ id: 'current', contentY: 100 }]
    }
  }

  it('does not remeasure when only streaming assistant text changes', async () => {
    const view = renderJump(idleProps('partial'))

    await waitFor(() => expect(entryOf()?.visible).toBe(true))
    const viewport = view.container.querySelector<HTMLElement>('[data-slot="aui_thread-viewport"]')!
    const reads = countViewportReads(viewport)

    view.rerender(<JumpHarness {...idleProps('partial reply still streaming')} />)
    await act(async () => {
      await Promise.resolve()
    })

    expect(reads()).toBe(0)
  })

  it('does not measure on wheel or touch while completely idle', async () => {
    const view = renderJump(idleProps('A long reply'))

    await waitFor(() => expect(entryOf()?.visible).toBe(true))
    const viewport = view.container.querySelector<HTMLElement>('[data-slot="aui_thread-viewport"]')!
    const reads = countViewportReads(viewport)

    fireEvent.wheel(viewport, { deltaY: -12 })
    fireEvent.touchStart(viewport)
    fireEvent.touchMove(viewport)

    expect(reads()).toBe(0)
    expect(entryOf()?.phase).toBe('idle')
  })

  it('coalesces an idle scroll burst into one measurement per animation frame', async () => {
    const frames = holdAnimationFrames()
    const view = renderJump(idleProps('A long reply'))

    await waitFor(() => expect(entryOf()?.visible).toBe(true))
    const viewport = view.container.querySelector<HTMLElement>('[data-slot="aui_thread-viewport"]')!
    const reads = countViewportReads(viewport)
    const before = frames.size

    for (let tick = 0; tick < 12; tick += 1) {
      viewport.dispatchEvent(new Event('scroll'))
    }

    expect(reads()).toBe(0)
    expect(frames.size - before).toBe(1)

    act(() => {
      runFrameBatch(frames, 16)
    })

    expect(reads()).toBe(1)
  })

  it('still aborts an in-flight hop or history load on wheel, touch, and manual scroll', async () => {
    allowSmoothMotion()

    const frames = holdAnimationFrames()

    const view = renderJump({
      clientHeight: 400,
      initialScroll: 1100,
      messages: [textMessage('current', 'user', preview)],
      prompts: [{ id: 'current', contentY: 900 }],
      scrollHeight: 5000
    })

    await waitFor(() => expect(pillOf(view.container)?.textContent).toContain('Ship the footer'))
    const viewport = view.container.querySelector<HTMLElement>('[data-slot="aui_thread-viewport"]')!
    fireEvent.click(pillOf(view.container)!)
    expect([...frames.keys()].length).toBeGreaterThan(0)
    const parked = viewport.scrollTop

    fireEvent.wheel(viewport, { deltaY: -8 })
    act(() => {
      let now = 1000

      for (let tick = 0; tick < 12 && frames.size > 0; tick += 1) {
        now += 50
        runFrameBatch(frames, now)
      }
    })
    expect(viewport.scrollTop).toBe(parked)
    expect(entryOf()?.phase).not.toBe('loading')

    cleanup()
    vi.restoreAllMocks()

    const expandWindow = vi.fn(() => new Promise<boolean>(() => undefined))

    const loading = renderJump({
      clientHeight: 400,
      expandWindow,
      initialScroll: 900 - 43.68,
      messages: [textMessage('earliest', 'user', 'First mounted prompt', 50)],
      olderAvailable: true,
      prompts: [{ id: 'earliest', contentY: 900 }],
      showEarlier: true
    })

    await waitFor(() => expect(pillOf(loading.container)?.textContent).toContain('Earlier prompt'))
    const loadingViewport = loading.container.querySelector<HTMLElement>('[data-slot="aui_thread-viewport"]')!
    const loadingParked = loadingViewport.scrollTop
    fireEvent.click(pillOf(loading.container)!)
    expect(entryOf()?.phase).toBe('loading')

    fireEvent.touchMove(loadingViewport)
    expect(entryOf()?.phase).toBe('idle')
    expect(loadingViewport.scrollTop).toBe(loadingParked)

    fireEvent.click(pillOf(loading.container)!)
    expect(entryOf()?.phase).toBe('loading')
    fireEvent.touchStart(loadingViewport)
    expect(entryOf()?.phase).toBe('idle')

    fireEvent.click(pillOf(loading.container)!)
    expect(entryOf()?.phase).toBe('loading')
    loadingViewport.dispatchEvent(new Event('scroll'))
    expect(entryOf()?.phase).toBe('idle')
    expect(loadingViewport.scrollTop).toBe(loadingParked)
  })
})

describe('far revealRow cancellation', () => {
  it('aborts the revealRow signal and clears loading when the reader wheels', async () => {
    let seen: AbortSignal | undefined

    const revealRow = vi.fn((_rowId: number, signal: AbortSignal) => {
      seen = signal

      return new Promise<string | null>(() => undefined)
    })

    const view = renderJump({
      clientHeight: 400,
      initialScroll: 900 - 43.68,
      messages: [
        textMessage('far', 'user', 'Far prompt', 12),
        textMessage('current', 'user', 'Ship the footer label', 13)
      ],
      olderAvailable: true,
      prompts: [{ id: 'current', contentY: 900 }],
      revealHidden: () => 'history',
      revealRow
    })

    await waitFor(() => expect(pillOf(view.container)?.textContent).toContain('Far prompt'))
    fireEvent.click(pillOf(view.container)!)
    expect(entryOf()?.phase).toBe('loading')
    expect(revealRow).toHaveBeenCalled()
    expect(seen?.aborted).toBe(false)

    const viewport = view.container.querySelector<HTMLElement>('[data-slot="aui_thread-viewport"]')!
    fireEvent.wheel(viewport, { deltaY: -12 })

    expect(seen?.aborted).toBe(true)
    expect(entryOf()?.phase).toBe('idle')
  })
})
