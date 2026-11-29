import {
  type AppendMessage,
  AssistantRuntimeProvider,
  ExportedMessageRepository,
  type ThreadMessage
} from '@assistant-ui/react'
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { en } from '@/i18n/en'
import { useIncrementalExternalStoreRuntime } from '@/lib/incremental-external-store-runtime'
import { DAY, fmtFullDateTime, MINUTE, relativeTime } from '@/lib/time'
import { $touchPointer } from '@/lib/touch-interaction'
import { $displayTimestamps } from '@/store/display-timestamps'
import { $localReactions } from '@/store/reactions-local'

import { stubThreadEnvironment, stubThreadViewportSize, ThreadRuntime } from '../test-utils'

import { formatMessageTimestamp } from './timestamp'

import { Thread } from '.'

const observers = new Map<Element, Set<ResizeObserverCallback>>()

class DrivenResizeObserver {
  private readonly callback: ResizeObserverCallback

  constructor(callback: ResizeObserverCallback) {
    this.callback = callback
  }

  disconnect() {
    for (const callbacks of observers.values()) {
      callbacks.delete(this.callback)
    }
  }

  observe(element: Element) {
    observers.set(element, (observers.get(element) ?? new Set()).add(this.callback))
  }

  unobserve(element: Element) {
    observers.get(element)?.delete(this.callback)
  }
}

stubThreadEnvironment()
vi.stubGlobal('ResizeObserver', DrivenResizeObserver)
stubThreadViewportSize()

const INTERCOM_ID = 'abcd1234'
const INTERCOM_HEADER = `📡 Not Sam · reply requested · hermes@bob says (session local-1 · message ${INTERCOM_ID}):`
const clockOnly = (time: string) => time

function makeUser(
  id: string,
  text: string,
  date: Date | undefined,
  custom: Record<string, unknown> = {}
): ThreadMessage {
  return {
    attachments: [],
    content: [{ text, type: 'text' }],
    createdAt: date,
    id,
    metadata: { custom },
    role: 'user'
  } as unknown as ThreadMessage
}

function makeAssistant(
  id: string,
  text: string,
  date: Date | undefined,
  custom: Record<string, unknown> = {}
): ThreadMessage {
  return {
    content: text ? [{ text, type: 'text' }] : [],
    createdAt: date,
    id,
    metadata: {
      custom,
      steps: [],
      unstable_annotations: [],
      unstable_data: [],
      unstable_state: null
    },
    role: 'assistant',
    status: { reason: 'stop', type: 'complete' }
  } as unknown as ThreadMessage
}

function layOutPrompt(promptText: string, blockSize: number) {
  const text = screen.getByText(promptText)
  const holders = [...observers.keys()].filter(element => observers.get(element)?.size && element.contains(text))
  const box = holders.find(element => !holders.some(other => other !== element && element.contains(other)))

  expect(box).toBeTruthy()

  const entry = { borderBoxSize: [{ blockSize, inlineSize: 600 }], target: box } as unknown as ResizeObserverEntry

  act(() => {
    for (const callback of observers.get(box!) ?? []) {
      callback([entry], {} as ResizeObserver)
    }
  })

  return box!.parentElement!
}

function IncrementalTouchHarness({
  messages,
  onEdit
}: {
  messages: ThreadMessage[]
  onEdit: (message: AppendMessage) => Promise<void>
}) {
  const repository = ExportedMessageRepository.fromArray(messages)

  const runtime = useIncrementalExternalStoreRuntime<ThreadMessage>({
    isRunning: false,
    messageRepository: repository,
    onCancel: async () => {},
    onEdit,
    onNew: async () => {},
    onReload: async () => {},
    setMessages: () => {}
  })

  return (
    <AssistantRuntimeProvider runtime={runtime}>
      <Thread />
    </AssistantRuntimeProvider>
  )
}

beforeEach(() => {
  observers.clear()
  $displayTimestamps.set(false)
  $touchPointer.set(false)
  $localReactions.set({})
  delete window.document.documentElement.dataset.hermesDesktopHost
})

afterEach(() => {
  cleanup()
  $displayTimestamps.set(false)
  $touchPointer.set(false)
  $localReactions.set({})
  delete window.document.documentElement.dataset.hermesDesktopHost
})

describe('touch assistant timestamps and lazy popover', () => {
  it('renders compact time in .aui-message-actions-touch before Copy and lazily toggles detail popover', async () => {
    window.document.documentElement.dataset.hermesDesktopHost = 'browser'
    $touchPointer.set(true)

    const now = Date.now()
    const fiveMinAgo = new Date(now - 5 * MINUTE)
    const completedAt = fiveMinAgo.getTime() / 1000

    const expectedClock = formatMessageTimestamp(fiveMinAgo, {
      today: clockOnly,
      yesterday: en.assistant.thread.yesterday
    })

    const expectedFull = fmtFullDateTime.format(fiveMinAgo)

    const { container } = render(
      <ThreadRuntime
        messages={[
          makeUser('u1', 'check status', new Date(now - 6 * MINUTE)),
          makeAssistant('a1', 'all systems healthy', new Date(now - 6 * MINUTE), {
            timelineCompletedAt: completedAt,
            timelineTimestamp: (now - 6 * MINUTE) / 1000
          })
        ]}
      >
        <Thread />
      </ThreadRuntime>
    )

    await screen.findByText('all systems healthy')

    const touchActions = container.querySelector<HTMLElement>('.aui-message-actions-touch')

    expect(touchActions).toBeTruthy()
    expect(window.document.querySelector('[data-slot="popover-content"]')).toBeNull()

    const timeButton = touchActions!.querySelector<HTMLButtonElement>('button[data-slot="aui_message-time"]')
    const copyButton = within(touchActions!).getByRole('button', { name: /^copy$/i })

    expect(timeButton).toBeTruthy()
    expect(timeButton!.hasAttribute('data-state')).toBe(false)
    expect(timeButton!.type).toBe('button')
    expect(timeButton!.getAttribute('aria-expanded')).toBe('false')
    expect(timeButton!.getAttribute('aria-haspopup')).toBe('dialog')
    expect(timeButton!.textContent).toBe(expectedClock)
    expect(timeButton!.querySelector('time')?.dateTime).toBe(fiveMinAgo.toISOString())
    expect(timeButton!.compareDocumentPosition(copyButton) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy()

    fireEvent.click(timeButton!)

    const popover = await waitFor(() => {
      const node = window.document.querySelector<HTMLElement>('[data-slot="popover-content"]')

      expect(node).not.toBeNull()

      return node!
    })

    expect(popover.textContent).toContain(expectedFull)
    expect(popover.textContent).toContain(`${relativeTime(fiveMinAgo.getTime(), Date.now())} · ${expectedFull}`)

    const openTrigger = touchActions!.querySelector<HTMLButtonElement>('button[data-slot="aui_message-time"]')

    expect(openTrigger?.getAttribute('aria-expanded')).toBe('true')

    fireEvent.click(openTrigger!)

    await waitFor(() => {
      expect(window.document.querySelector('[data-slot="popover-content"]')).toBeNull()
    })
    expect(touchActions!.querySelector('button[data-slot="aui_message-time"]')?.getAttribute('aria-expanded')).toBe(
      'false'
    )

    fireEvent.click(touchActions!.querySelector('button[data-slot="aui_message-time"]')!)
    await waitFor(() => {
      expect(window.document.querySelector('[data-slot="popover-content"]')).not.toBeNull()
    })

    fireEvent.keyDown(window.document.activeElement ?? window.document.body, { key: 'Escape' })

    await waitFor(() => {
      expect(window.document.querySelector('[data-slot="popover-content"]')).toBeNull()
    })

    const restoredButton = touchActions!.querySelector<HTMLButtonElement>('button[data-slot="aui_message-time"]')

    expect(window.document.activeElement).toBe(restoredButton)
  })

  it('omits relative age in the popover for messages older than 24h or with future clock skew', async () => {
    window.document.documentElement.dataset.hermesDesktopHost = 'browser'
    $touchPointer.set(true)

    const now = Date.now()
    const older = new Date(now - 3 * DAY)
    const futureSkew = new Date(now + 10 * MINUTE)

    const { container } = render(
      <ThreadRuntime
        messages={[
          makeUser('u1', 'older prompt', older),
          makeAssistant('a1', 'older reply', older),
          makeUser('u2', 'future prompt', futureSkew),
          makeAssistant('a2', 'future reply', futureSkew)
        ]}
      >
        <Thread />
      </ThreadRuntime>
    )

    await screen.findByText('future reply')

    const touchBars = [...container.querySelectorAll<HTMLElement>('.aui-message-actions-touch')]

    expect(touchBars).toHaveLength(2)

    const olderTrigger = touchBars[0].querySelector<HTMLButtonElement>('button[data-slot="aui_message-time"]')

    expect(olderTrigger).toBeTruthy()
    fireEvent.click(olderTrigger!)

    const olderPopover = await waitFor(() => {
      const node = window.document.querySelector<HTMLElement>('[data-slot="popover-content"]')

      expect(node).not.toBeNull()

      return node!
    })

    expect(olderPopover.textContent).toBe(fmtFullDateTime.format(older))
    expect(olderPopover.textContent).not.toContain('·')

    fireEvent.keyDown(window.document.activeElement ?? window.document.body, { key: 'Escape' })
    await waitFor(() => expect(window.document.querySelector('[data-slot="popover-content"]')).toBeNull())

    const futureTrigger = touchBars[1].querySelector<HTMLButtonElement>('button[data-slot="aui_message-time"]')!
    fireEvent.click(futureTrigger)

    const futurePopover = await waitFor(() => {
      const node = window.document.querySelector<HTMLElement>('[data-slot="popover-content"]')

      expect(node).not.toBeNull()

      return node!
    })

    expect(futurePopover.textContent).toBe(fmtFullDateTime.format(futureSkew))
    expect(futurePopover.textContent).not.toContain('·')
  })
})

describe('desktop hover tooltip and click/keyboard popover', () => {
  it('keeps the hover tooltip while closed and opens the popover on click', async () => {
    const now = Date.now()
    const fiveMinAgo = new Date(now - 5 * MINUTE)
    const expectedFull = fmtFullDateTime.format(fiveMinAgo)

    const { container } = render(
      <ThreadRuntime
        messages={[
          makeUser('u1', 'desktop prompt', new Date(now - 6 * MINUTE)),
          makeAssistant('a1', 'desktop reply', fiveMinAgo)
        ]}
      >
        <Thread />
      </ThreadRuntime>
    )

    await screen.findByText('desktop reply')

    const desktopBar = container.querySelector<HTMLElement>('.aui-message-actions-desktop')!
    const trigger = desktopBar.querySelector<HTMLButtonElement>('button[data-slot="aui_message-time"]')!

    expect(trigger).toBeTruthy()
    expect(trigger.getAttribute('aria-expanded')).toBe('false')
    expect(trigger.getAttribute('aria-haspopup')).toBe('dialog')
    expect(trigger.dataset.slot).toBe('aui_message-time')
    expect(trigger.hasAttribute('data-state')).toBe(true)
    expect(window.document.querySelector('[data-slot="popover-content"]')).toBeNull()

    fireEvent.pointerEnter(trigger)
    fireEvent.pointerMove(trigger, { pointerType: 'mouse' })

    await waitFor(
      () => {
        const tip = window.document.querySelector<HTMLElement>('[data-slot="tooltip-content"]')

        expect(tip).not.toBeNull()
        expect(tip!.textContent).toContain(expectedFull)
      },
      { timeout: 2000 }
    )

    fireEvent.click(trigger)

    const popover = await waitFor(() => {
      const node = window.document.querySelector<HTMLElement>('[data-slot="popover-content"]')

      expect(node).not.toBeNull()

      return node!
    })

    expect(popover.textContent).toContain(expectedFull)
    expect(desktopBar.querySelector('button[data-slot="aui_message-time"]')?.getAttribute('aria-expanded')).toBe('true')

    fireEvent.keyDown(window.document.activeElement ?? window.document.body, { key: 'Escape' })
    await waitFor(() => expect(window.document.querySelector('[data-slot="popover-content"]')).toBeNull())
  })

  it('restores focus on Escape without reopening the hover tooltip, while Tab-focus and hover still open it', async () => {
    const originalMatches = Element.prototype.matches

    const matchesSpy = vi.spyOn(Element.prototype, 'matches').mockImplementation(function (
      this: Element,
      selector: string
    ) {
      if (selector === ':focus-visible') {
        return this === window.document.activeElement
      }

      return originalMatches.call(this, selector)
    })

    try {
      const now = Date.now()
      const fiveMinAgo = new Date(now - 5 * MINUTE)
      const expectedFull = fmtFullDateTime.format(fiveMinAgo)

      const { container } = render(
        <ThreadRuntime
          messages={[
            makeUser('u1', 'desktop prompt', new Date(now - 6 * MINUTE)),
            makeAssistant('a1', 'desktop reply', fiveMinAgo)
          ]}
        >
          <Thread />
        </ThreadRuntime>
      )

      await screen.findByText('desktop reply')

      const desktopBar = container.querySelector<HTMLElement>('.aui-message-actions-desktop')!
      const initialTrigger = desktopBar.querySelector<HTMLButtonElement>('button[data-slot="aui_message-time"]')!

      fireEvent.click(initialTrigger)
      await waitFor(() => expect(window.document.querySelector('[data-slot="popover-content"]')).not.toBeNull())

      fireEvent.keyDown(window.document.activeElement ?? window.document.body, { key: 'Escape' })
      await waitFor(() => expect(window.document.querySelector('[data-slot="popover-content"]')).toBeNull())

      const restoredTrigger = desktopBar.querySelector<HTMLButtonElement>('button[data-slot="aui_message-time"]')!

      expect(window.document.activeElement).toBe(restoredTrigger)
      expect(window.document.querySelector('[data-slot="tooltip-content"]')).toBeNull()

      // Subsequent keyboard Tab-focus still opens the tooltip for a11y.
      restoredTrigger.blur()
      fireEvent.keyDown(window.document.body, { key: 'Tab' })
      restoredTrigger.focus()

      await waitFor(
        () => {
          const tip = window.document.querySelector<HTMLElement>('[data-slot="tooltip-content"]')

          expect(tip).not.toBeNull()
          expect(tip!.textContent).toContain(expectedFull)
        },
        { timeout: 2000 }
      )

      restoredTrigger.blur()
      await waitFor(() => expect(window.document.querySelector('[data-slot="tooltip-content"]')).toBeNull())

      // Subsequent pointer hover also still opens the tooltip.
      fireEvent.pointerEnter(restoredTrigger)
      fireEvent.pointerMove(restoredTrigger, { pointerType: 'mouse' })

      await waitFor(
        () => {
          const tip = window.document.querySelector<HTMLElement>('[data-slot="tooltip-content"]')

          expect(tip).not.toBeNull()
          expect(tip!.textContent).toContain(expectedFull)
        },
        { timeout: 2000 }
      )
    } finally {
      matchesSpy.mockRestore()
    }
  })

  it('restores focus without opening the hover tooltip when toggling the open trigger via keyboard', async () => {
    const originalMatches = Element.prototype.matches

    const matchesSpy = vi.spyOn(Element.prototype, 'matches').mockImplementation(function (
      this: Element,
      selector: string
    ) {
      if (selector === ':focus-visible') {
        return this === window.document.activeElement
      }

      return originalMatches.call(this, selector)
    })

    try {
      const now = Date.now()
      const fiveMinAgo = new Date(now - 5 * MINUTE)

      const { container } = render(
        <ThreadRuntime
          messages={[
            makeUser('u1', 'desktop prompt', new Date(now - 6 * MINUTE)),
            makeAssistant('a1', 'desktop reply', fiveMinAgo)
          ]}
        >
          <Thread />
        </ThreadRuntime>
      )

      await screen.findByText('desktop reply')

      const desktopBar = container.querySelector<HTMLElement>('.aui-message-actions-desktop')!
      const initialTrigger = desktopBar.querySelector<HTMLButtonElement>('button[data-slot="aui_message-time"]')!

      fireEvent.click(initialTrigger)
      await waitFor(() => expect(window.document.querySelector('[data-slot="popover-content"]')).not.toBeNull())

      const openTrigger = desktopBar.querySelector<HTMLButtonElement>('button[data-slot="aui_message-time"]')!

      openTrigger.focus()
      fireEvent.keyDown(openTrigger, { key: 'Enter' })
      fireEvent.click(openTrigger, { detail: 0 })

      await waitFor(() => expect(window.document.querySelector('[data-slot="popover-content"]')).toBeNull())

      const restoredTrigger = desktopBar.querySelector<HTMLButtonElement>('button[data-slot="aui_message-time"]')!

      expect(window.document.activeElement).toBe(restoredTrigger)
      expect(window.document.querySelector('[data-slot="tooltip-content"]')).toBeNull()
    } finally {
      matchesSpy.mockRestore()
    }
  })

  it('keeps assistant action bar and desktop user bubble actions visible while timestamp popover is open', async () => {
    const now = Date.now()

    const { container } = render(
      <ThreadRuntime
        messages={[
          makeUser('u1', 'desktop prompt', new Date(now - 6 * MINUTE)),
          makeAssistant('a1', 'desktop reply', new Date(now - 5 * MINUTE))
        ]}
      >
        <Thread />
      </ThreadRuntime>
    )

    await screen.findByText('desktop reply')

    const actionBar = container.querySelector<HTMLElement>('[data-slot="aui_msg-actions"]')!
    const assistantTrigger = actionBar.querySelector<HTMLButtonElement>('button[data-slot="aui_message-time"]')!

    expect(actionBar.className).toContain('has-[[data-slot$=message-time][aria-expanded=true]]:opacity-100')
    expect(actionBar.className).toContain('has-[[data-slot$=message-time][aria-expanded=true]]:pointer-events-auto')

    fireEvent.click(assistantTrigger)
    await waitFor(() => expect(window.document.querySelector('[data-slot="popover-content"]')).not.toBeNull())
    expect(actionBar.querySelector('button[data-slot="aui_message-time"]')?.getAttribute('aria-expanded')).toBe('true')

    fireEvent.keyDown(window.document.activeElement ?? window.document.body, { key: 'Escape' })
    await waitFor(() => expect(window.document.querySelector('[data-slot="popover-content"]')).toBeNull())

    const userRoot = container.querySelector<HTMLElement>('[data-slot="aui_user-message-root"]')!
    const userTrigger = userRoot.querySelector<HTMLButtonElement>('button[data-slot="aui_message-time"]')!
    const userBubbleActions = userTrigger.parentElement!

    expect(userBubbleActions.className).toContain('has-[[data-slot$=message-time][aria-expanded=true]]:opacity-100')

    fireEvent.click(userTrigger)
    await waitFor(() => expect(window.document.querySelector('[data-slot="popover-content"]')).not.toBeNull())
    expect(userBubbleActions.querySelector('button[data-slot="aui_message-time"]')?.getAttribute('aria-expanded')).toBe(
      'true'
    )
  })
})

describe('folded inter-agent inline timestamps', () => {
  it.each(['desktop', 'touch'] as const)(
    'renders inline timestamps on gist and legacy folded rows (%s) and opens popover without toggling details',
    async surface => {
      if (surface === 'touch') {
        window.document.documentElement.dataset.hermesDesktopHost = 'browser'
        $touchPointer.set(true)
      }

      const now = Date.now()
      const t1 = new Date(now - 8 * MINUTE)
      const t2 = new Date(now - 7 * MINUTE)
      const t3 = new Date(now - 4 * MINUTE)
      const t4 = new Date(now - 3 * MINUTE)

      const { container } = render(
        <ThreadRuntime
          messages={[
            makeUser(
              'u-gist',
              `Message from 📡 bob (@bob): “Third review round passed.”\n${INTERCOM_HEADER}\nFull frame body.`,
              t1,
              { timelineTimestamp: t1.getTime() / 1000 }
            ),
            makeAssistant('a-gist', `[REPLY ${INTERCOM_ID}]\nGist: Third review passed.\nAll green.\n[/REPLY]`, t2, {
              timelineCompletedAt: t2.getTime() / 1000,
              timelineTimestamp: t2.getTime() / 1000
            }),
            makeUser('u-legacy', 'Message from 🤖 Hermes (@hermes): please check the build', t3, {
              timelineTimestamp: t3.getTime() / 1000
            }),
            makeAssistant('a-legacy', 'build is green', t4, {
              timelineCompletedAt: t4.getTime() / 1000,
              timelineTimestamp: t4.getTime() / 1000
            })
          ]}
        >
          <Thread />
        </ThreadRuntime>
      )

      const gistNote = (await screen.findByText('bob')).closest<HTMLElement>('[data-slot="aui_agent-message-note"]')!

      const legacyNote = screen
        .getByText(/Message from Hermes/)
        .closest<HTMLElement>('[data-slot="aui_agent-message-note"]')!

      const gistReply = screen.getByText('Replied').closest<HTMLElement>('[data-slot="aui_assistant-message-root"]')!

      const legacyReply = screen
        .getByText('Replied to Hermes')
        .closest<HTMLElement>('[data-slot="aui_assistant-message-root"]')!

      for (const [row, date] of [
        [gistNote, t1],
        [gistReply, t2],
        [legacyNote, t3],
        [legacyReply, t4]
      ] as const) {
        const header = row.querySelector('span')!
        const timeButton = row.querySelector<HTMLButtonElement>('button[data-slot="aui_message-time"]')!
        const details = row.querySelector('details') as HTMLDetailsElement

        expect(header.textContent).toContain('·')
        expect(timeButton).toBeTruthy()
        expect(timeButton.querySelector('time')?.dateTime).toBe(date.toISOString())
        expect(details.open).toBe(false)

        fireEvent.click(timeButton)

        await waitFor(() => {
          const popover = window.document.querySelector<HTMLElement>('[data-slot="popover-content"]')

          expect(popover).not.toBeNull()
          expect(popover!.textContent).toContain(fmtFullDateTime.format(date))
        })
        expect(details.open).toBe(false)

        fireEvent.keyDown(window.document.activeElement ?? window.document.body, { key: 'Escape' })
        await waitFor(() => expect(window.document.querySelector('[data-slot="popover-content"]')).toBeNull())
      }

      expect(container.querySelectorAll('[data-slot="timeline-timestamp"]')).toHaveLength(0)
    }
  )

  it('switches folded inter-agent rows to TimelineTimestamp when display.timestamps is on', async () => {
    const now = Date.now()
    const t1 = new Date(now - 5 * MINUTE)
    const t2 = new Date(now - 4 * MINUTE)

    const { container } = render(
      <ThreadRuntime
        messages={[
          makeUser(
            'u-gist',
            `Message from 📡 bob (@bob): “Third review round passed.”\n${INTERCOM_HEADER}\nFull frame body.`,
            t1,
            { timelineTimestamp: t1.getTime() / 1000 }
          ),
          makeAssistant('a-gist', `[REPLY ${INTERCOM_ID}]\nGist: All green.\nDone.\n[/REPLY]`, t2, {
            timelineCompletedAt: t2.getTime() / 1000,
            timelineTimestamp: t2.getTime() / 1000
          })
        ]}
      >
        <Thread />
      </ThreadRuntime>
    )

    await screen.findByText('bob')
    expect(container.querySelectorAll('button[data-slot="aui_message-time"]')).toHaveLength(2)

    act(() => $displayTimestamps.set(true))

    expect(container.querySelectorAll('button[data-slot="aui_message-time"]')).toHaveLength(0)
    expect(container.querySelectorAll('[data-slot="timeline-timestamp"]')).toHaveLength(2)
  })

  it('keeps the dot separator and timestamp in one non-wrapping inline unit in default and timeline modes', async () => {
    const now = Date.now()
    const t1 = new Date(now - 5 * MINUTE)
    const t2 = new Date(now - 4 * MINUTE)

    const { container } = render(
      <ThreadRuntime
        messages={[
          makeUser(
            'u-gist',
            `Message from 📡 bob (@bob): “Third review round passed.”\n${INTERCOM_HEADER}\nFull frame body.`,
            t1,
            { timelineTimestamp: t1.getTime() / 1000 }
          ),
          makeAssistant('a-gist', `[REPLY ${INTERCOM_ID}]\nGist: All green.\nDone.\n[/REPLY]`, t2, {
            timelineCompletedAt: t2.getTime() / 1000,
            timelineTimestamp: t2.getTime() / 1000
          })
        ]}
      >
        <Thread />
      </ThreadRuntime>
    )

    const inbound = (await screen.findByText('bob')).closest<HTMLElement>('[data-slot="aui_agent-message-note"]')!
    const reply = screen.getByText('Replied').closest<HTMLElement>('[data-slot="aui_assistant-message-root"]')!

    for (const row of [inbound, reply]) {
      const outerHeader = row.querySelector('span')!

      const dot = [...outerHeader.querySelectorAll<HTMLElement>('span[aria-hidden]')].find(
        el => el.textContent?.trim() === '·'
      )!

      const timeButton = row.querySelector<HTMLButtonElement>('button[data-slot="aui_message-time"]')!
      const unit = dot.parentElement!

      expect(unit).not.toBe(outerHeader)
      expect(unit.tagName).toBe('SPAN')
      expect(unit.className).toContain('inline-flex')
      expect(unit.className).toContain('shrink-0')
      expect(unit.className).toContain('whitespace-nowrap')
      expect(unit.contains(timeButton)).toBe(true)
    }

    act(() => $displayTimestamps.set(true))

    for (const row of [inbound, reply]) {
      const outerHeader = row.querySelector('span')!

      const dot = [...outerHeader.querySelectorAll<HTMLElement>('span[aria-hidden]')].find(
        el => el.textContent?.trim() === '·'
      )!

      const timelineStamp = row.querySelector<HTMLElement>('[data-slot="timeline-timestamp"]')!
      const unit = dot.parentElement!

      expect(unit).not.toBe(outerHeader)
      expect(unit.tagName).toBe('SPAN')
      expect(unit.className).toContain('inline-flex')
      expect(unit.className).toContain('shrink-0')
      expect(unit.className).toContain('whitespace-nowrap')
      expect(unit.contains(timelineStamp)).toBe(true)
    }

    expect(container.querySelectorAll('[data-slot="timeline-timestamp"]')).toHaveLength(2)
  })

  it('renders no dangling dot separator on folded rows when timestamps are missing or invalid', async () => {
    const validDate = new Date(Date.now() - 5 * MINUTE)

    const { container, unmount } = render(
      <ThreadRuntime
        messages={[
          makeUser('u-missing', `Message from 📡 bob (@bob): “No clock here.”\n${INTERCOM_HEADER}\nBody.`, undefined),
          makeAssistant('a-nan', `[REPLY ${INTERCOM_ID}]\nGist: Missing clock.\nDone.\n[/REPLY]`, new Date(Number.NaN))
        ]}
      >
        <Thread />
      </ThreadRuntime>
    )

    const inbound = (await screen.findByText('bob')).closest<HTMLElement>('[data-slot="aui_agent-message-note"]')!
    const reply = screen.getByText('Replied').closest<HTMLElement>('[data-slot="aui_assistant-message-root"]')!

    expect(inbound.querySelector('span')!.textContent).not.toContain('·')
    expect(reply.querySelector('span')!.textContent).not.toContain('·')
    expect(container.querySelectorAll('time')).toHaveLength(0)

    unmount()

    $displayTimestamps.set(true)
    render(
      <ThreadRuntime
        messages={[
          makeUser('u-no-tl', 'Message from 🤖 Hermes (@hermes): no timeline stamp', validDate, {}),
          makeAssistant('a-no-tl', 'reply without timeline stamp', validDate, {})
        ]}
      >
        <Thread />
      </ThreadRuntime>
    )

    const legacyInbound = (await screen.findByText(/Message from Hermes/)).closest<HTMLElement>(
      '[data-slot="aui_agent-message-note"]'
    )!

    const legacyReply = screen
      .getByText('Replied to Hermes')
      .closest<HTMLElement>('[data-slot="aui_assistant-message-root"]')!

    expect(legacyInbound.querySelector('span')!.textContent).not.toContain('·')
    expect(legacyReply.querySelector('span')!.textContent).not.toContain('·')
    expect(legacyInbound.querySelector('[data-slot="timeline-timestamp"]')).toBeNull()
    expect(legacyReply.querySelector('[data-slot="timeline-timestamp"]')).toBeNull()
  })
})

describe('touch user message timestamps', () => {
  it('renders below the bubble, shares one row with reactions, hides under display.timestamps, and avoids bubble expand or edit', async () => {
    window.document.documentElement.dataset.hermesDesktopHost = 'browser'
    $touchPointer.set(true)

    const now = Date.now()
    const t1 = new Date(now - 6 * MINUTE)
    const t2 = new Date(now - 2 * MINUTE)
    const clampedPrompt = 'a long touch user prompt that clamps under the sticky bubble header'
    const onEdit = vi.fn(async () => {})

    const { container } = render(
      <IncrementalTouchHarness
        messages={[
          makeUser('u-clamped', clampedPrompt, t1, { timelineTimestamp: t1.getTime() / 1000 }),
          makeAssistant('a-1', 'first reply', new Date(now - 5 * MINUTE), {
            timelineCompletedAt: (now - 5 * MINUTE) / 1000,
            timelineTimestamp: (now - 5 * MINUTE) / 1000
          }),
          makeUser('u-reacted', 'reacted prompt', t2, {
            reactions: [{ author: 'user', emoji: '👍' }],
            timelineTimestamp: t2.getTime() / 1000
          }),
          makeAssistant('a-2', 'second reply', new Date(now - 1 * MINUTE), {
            timelineCompletedAt: (now - 1 * MINUTE) / 1000,
            timelineTimestamp: (now - 1 * MINUTE) / 1000
          })
        ]}
        onEdit={onEdit}
      />
    )

    await screen.findByText('second reply')
    layOutPrompt(clampedPrompt, 400)

    const userRoots = [...container.querySelectorAll<HTMLElement>('[data-slot="aui_user-message-root"]')]

    expect(userRoots).toHaveLength(2)

    const firstRoot = userRoots[0]
    const expandToggle = within(firstRoot).getByRole('button', { name: en.assistant.thread.expandMessage })
    const firstTimeButton = firstRoot.querySelector<HTMLButtonElement>('button[data-slot="aui_message-time"]')!

    expect(expandToggle.getAttribute('aria-expanded')).toBe('false')
    expect(firstTimeButton).toBeTruthy()
    expect(expandToggle.contains(firstTimeButton)).toBe(false)
    expect(firstTimeButton.querySelector('time')?.dateTime).toBe(t1.toISOString())

    fireEvent.click(firstTimeButton)

    await waitFor(() => {
      const popover = window.document.querySelector<HTMLElement>('[data-slot="popover-content"]')

      expect(popover).not.toBeNull()
      expect(popover!.textContent).toContain(fmtFullDateTime.format(t1))
    })
    expect(expandToggle.getAttribute('aria-expanded')).toBe('false')
    expect(screen.queryByRole('textbox', { name: en.assistant.thread.editMessage })).toBeNull()
    expect(onEdit).not.toHaveBeenCalled()

    fireEvent.keyDown(window.document.activeElement ?? window.document.body, { key: 'Escape' })
    await waitFor(() => expect(window.document.querySelector('[data-slot="popover-content"]')).toBeNull())

    const secondRoot = userRoots[1]
    const sharedMetaRow = secondRoot.querySelector<HTMLElement>('[data-slot="aui_user-touch-meta"]')!

    expect(sharedMetaRow).toBeTruthy()
    expect(sharedMetaRow.querySelector('[data-slot="aui_msg-reactions"]')).toBeTruthy()
    expect(sharedMetaRow.querySelector('button[data-slot="aui_message-time"]')).toBeTruthy()

    act(() => $displayTimestamps.set(true))

    expect(firstRoot.querySelector('button[data-slot="aui_message-time"]')).toBeNull()
    expect(firstRoot.querySelector('[data-slot="timeline-timestamp"]')).toBeTruthy()
    expect(secondRoot.querySelector('button[data-slot="aui_message-time"]')).toBeNull()
    expect(secondRoot.querySelector('[data-slot="timeline-timestamp"]')).toBeTruthy()
  })
})

describe('missing and invalid timestamps', () => {
  it.each([
    ['missing createdAt', undefined, {}],
    ['NaN createdAt', new Date(Number.NaN), {}],
    ['epoch zero createdAt', new Date(0), {}],
    ['negative createdAt', new Date(-1000), {}],
    ['NaN timelineCompletedAt', new Date(Date.now() - 60_000), { timelineCompletedAt: Number.NaN }],
    ['zero timelineCompletedAt', new Date(Date.now() - 60_000), { timelineCompletedAt: 0 }],
    ['negative timelineCompletedAt', new Date(Date.now() - 60_000), { timelineCompletedAt: -5 }]
  ] as const)('renders nothing for %s', async (_label, createdAt, custom) => {
    window.document.documentElement.dataset.hermesDesktopHost = 'browser'
    $touchPointer.set(true)

    const { container } = render(
      <ThreadRuntime
        messages={[
          makeUser('u-bad', 'bad user ts', createdAt, custom),
          makeAssistant('a-bad', 'bad assistant ts', createdAt, custom)
        ]}
      >
        <Thread />
      </ThreadRuntime>
    )

    await screen.findByText('bad assistant ts')

    expect(container.querySelectorAll('time')).toHaveLength(0)
    expect(container.querySelectorAll('[data-slot="aui_message-time"]')).toHaveLength(0)
  })
})
