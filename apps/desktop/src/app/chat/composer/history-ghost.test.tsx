import { useStore } from '@nanostores/react'
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react'
import { useRef } from 'react'
import { afterAll, afterEach, beforeAll, beforeEach, expect, it, vi } from 'vitest'

import type { HermesGateway } from '@/hermes'
import type * as RedactionModule from '@/lib/browser-client-log-redaction'
import type { ChatMessage } from '@/lib/chat-messages'
import { $composerAutopredict, setComposerAutopredict } from '@/store/composer-autopredict'
import { noteGatewaySocketState } from '@/store/gateway-socket-states'
import { $messages, $sessions } from '@/store/session'
import { $sessionTiles } from '@/store/session-states'

import { HistoryGhost, useHistorySuggestion } from './history-ghost'
import { rememberPrompt, resetPromptHistoryCache } from './prompt-history'
import { RICH_INPUT_SLOT } from './rich-editor'

const credentialScan = vi.hoisted(() => ({ texts: [] as string[] }))

vi.mock('@/lib/browser-client-log-redaction', async importOriginal => {
  const actual = await importOriginal<typeof RedactionModule>()

  return {
    ...actual,
    hasCredentialShape: (text: string) => {
      credentialScan.texts.push(text)

      return actual.hasCredentialShape(text)
    }
  }
})

function Composer({
  gateway,
  onBeforeAccept = () => undefined,
  trigger = null
}: {
  gateway: HermesGateway
  onBeforeAccept?: () => void
  trigger?: unknown
}) {
  const editorRef = useRef<HTMLDivElement>(null)
  const { candidates } = useHistorySuggestion({ gateway, profile: 'default', sessionId: null })

  return (
    <>
      <div contentEditable data-slot={RICH_INPUT_SLOT} ref={editorRef} role="textbox" tabIndex={0} />
      <HistoryGhost
        candidates={candidates}
        disabled={false}
        editorRef={editorRef}
        onBeforeAccept={onBeforeAccept}
        trigger={trigger}
      />
    </>
  )
}

function GatedComposer({ gateway }: { gateway: HermesGateway }) {
  const editorRef = useRef<HTMLDivElement>(null)
  const enabled = useStore($composerAutopredict)
  const { candidates } = useHistorySuggestion({ enabled, gateway, profile: 'default', sessionId: null })

  return (
    <>
      <div contentEditable data-slot={RICH_INPUT_SLOT} ref={editorRef} role="textbox" tabIndex={0} />
      <HistoryGhost
        candidates={candidates}
        disabled={!enabled}
        editorRef={editorRef}
        onBeforeAccept={vi.fn()}
        trigger={null}
      />
    </>
  )
}

const nextFrame = () =>
  act(async () => {
    await new Promise(resolve => window.requestAnimationFrame(resolve))
  })

// useResizeObserver keeps one observer for the whole file, so it is stubbed before the first render.
let notifyResize: ResizeObserverCallback = () => undefined
const observed = new Set<Element>()

const resize = (element: Element) => {
  expect(observed).toContain(element)
  notifyResize([{ target: element } as unknown as ResizeObserverEntry], {} as ResizeObserver)
}

beforeAll(() => {
  vi.stubGlobal(
    'ResizeObserver',
    class {
      constructor(callback: ResizeObserverCallback) {
        notifyResize = callback
      }
      observe = (element: Element) => void observed.add(element)
      unobserve = (element: Element) => void observed.delete(element)
      disconnect = () => observed.clear()
    }
  )
})

afterAll(() => {
  vi.unstubAllGlobals()
})

beforeEach(() => {
  setComposerAutopredict(true)
})

afterEach(() => {
  cleanup()
  setComposerAutopredict(true)
  resetPromptHistoryCache()
  $messages.set([])
  $sessions.set([])
  $sessionTiles.set([])
  vi.restoreAllMocks()
})

it.each(['disconnect', 'pick'])('clears the painted suffix on %s without editing the draft', async change => {
  const client = (entries: string[]) => ({
    socketIdentity: {} as object | null,
    request: vi.fn().mockResolvedValue({ entries })
  })
  const a = client(['private on A'])
  // jsdom does not lay out the two spans on a line.
  vi.spyOn(Element.prototype, 'getClientRects').mockReturnValue([new DOMRect()] as unknown as DOMRectList)
  const { rerender } = render(<Composer gateway={a as unknown as HermesGateway} />)
  const editor = screen.getByRole('textbox')
  editor.focus()
  editor.textContent = 'priv'
  window.getSelection()!.collapse(editor.firstChild, 4)
  // Let selectionchange and the editor mutation settle before switching sockets.
  await nextFrame()
  await nextFrame()
  expect(screen.queryByText('ate on A')).not.toBeNull()

  if (change === 'disconnect') {
    a.socketIdentity = null
    act(() => noteGatewaySocketState())
  } else {
    rerender(<Composer gateway={client([]) as unknown as HermesGateway} />)
  }

  await nextFrame()
  expect(screen.queryByText('ate on A')).toBeNull()
  expect(editor.textContent).toBe('priv')
  expect(editor.ownerDocument.activeElement).toBe(editor)
})

it('follows the editor when it is resized under an unchanged suggestion', async () => {
  vi.spyOn(Element.prototype, 'getClientRects').mockReturnValue([new DOMRect()] as unknown as DOMRectList)
  const width = vi.spyOn(Element.prototype, 'clientWidth', 'get').mockReturnValue(400)
  const gateway = { socketIdentity: {}, request: vi.fn().mockResolvedValue({ entries: ['private on A'] }) }
  render(<Composer gateway={gateway as unknown as HermesGateway} />)
  const editor = screen.getByRole('textbox')
  editor.focus()
  editor.textContent = 'priv'
  window.getSelection()!.collapse(editor.firstChild, 4)
  await nextFrame()
  await nextFrame()
  const overlay = screen.getByText('ate on A').parentElement!
  expect(overlay.style.width).toBe('400px')

  width.mockReturnValue(250)
  act(() => resize(editor))

  expect(overlay.style.width).toBe('250px')
})

const pendingSaveGateway = () => {
  let fail: (error: unknown) => void = () => undefined
  const gateway = {
    connectionState: 'open',
    socketIdentity: {},
    request: vi.fn((method: string) =>
      method === 'prompt.history.add'
        ? new Promise((_resolve, reject) => (fail = reject))
        : Promise.resolve({ entries: [] })
    )
  } as unknown as HermesGateway

  return { fail: (error: unknown) => fail(error), gateway }
}

async function typeDraft(text: string) {
  const editor = screen.getByRole('textbox')
  editor.focus()
  editor.textContent = text
  window.getSelection()!.collapse(editor.firstChild, text.length)
  await nextFrame()
  await nextFrame()

  return editor
}

it('never offers a credential another chat sent, while its save is pending or after it times out', async () => {
  const { fail, gateway } = pendingSaveGateway()
  vi.spyOn(Element.prototype, 'getClientRects').mockReturnValue([new DOMRect()] as unknown as DOMRectList)
  render(<Composer gateway={gateway} />)
  // Sent from another chat; the owner has not answered yet.
  rememberPrompt(gateway, null, 'default', 'use sk-made-up-key-0000 for staging')
  const editor = await typeDraft('use sk')
  expect(screen.queryByText('-made-up-key-0000 for staging')).toBeNull()

  await act(async () => fail(new Error('request timed out')))
  await nextFrame()
  editor.textContent = 'use s'
  window.getSelection()!.collapse(editor.firstChild, 5)
  await nextFrame()
  expect(screen.queryByText('k-made-up-key-0000 for staging')).toBeNull()
  expect(editor.textContent).toBe('use s')
})

it('takes a just-sent prompt off the screen once the owner refuses it', async () => {
  const { fail, gateway } = pendingSaveGateway()
  vi.spyOn(Element.prototype, 'getClientRects').mockReturnValue([new DOMRect()] as unknown as DOMRectList)
  render(<Composer gateway={gateway} />)
  // No shape the pre-check knows; the owner's broader detector refuses it later.
  rememberPrompt(gateway, null, 'default', 'use the vault phrase plum-otter-42')
  const editor = await typeDraft('use the')
  expect(screen.queryByText('vault phrase plum-otter-42')).not.toBeNull()

  // No keystroke, caret move or socket change: only the failed save.
  await act(async () => fail(new Error('request timed out')))
  await nextFrame()
  expect(screen.queryByText('vault phrase plum-otter-42')).toBeNull()
  expect(editor.textContent).toBe('use the')
})

it("skips a credential in this chat's own transcript and still completes its ordinary prompts", async () => {
  const { gateway } = pendingSaveGateway()
  const user = (id: string, text: string) =>
    ({ id, parts: [{ text, type: 'text' }], role: 'user' }) as unknown as ChatMessage
  // Newest last: the key is the newest match for the draft.
  $messages.set([user('u1', 'use the staging box'), user('u2', 'use sk-made-up-key-0000 for staging')])
  vi.spyOn(Element.prototype, 'getClientRects').mockReturnValue([new DOMRect()] as unknown as DOMRectList)
  render(<Composer gateway={gateway} />)
  await typeDraft('use ')
  expect(screen.queryByText('«redacted:sk-…» for staging')).toBeNull()
  expect(screen.queryByText('the staging box')).not.toBeNull()
})

it('does not rescan transcript credentials while typing with unchanged messages', async () => {
  const { gateway } = pendingSaveGateway()
  const user = (id: string, text: string) =>
    ({ id, parts: [{ text, type: 'text' }], role: 'user' }) as unknown as ChatMessage
  $messages.set([user('u1', 'deploy staging'), user('u2', 'fix the lint errors')])
  vi.spyOn(Element.prototype, 'getClientRects').mockReturnValue([new DOMRect()] as unknown as DOMRectList)
  render(<Composer gateway={gateway} />)
  credentialScan.texts.length = 0

  const editor = await typeDraft('dep')
  expect(screen.queryByText('loy staging')).not.toBeNull()
  expect(credentialScan.texts).toEqual(['fix the lint errors', 'deploy staging'])

  for (const text of ['depl', 'deplo', 'deploy']) {
    editor.textContent = text
    window.getSelection()!.collapse(editor.firstChild, text.length)
    await nextFrame()
    await nextFrame()
  }

  expect(credentialScan.texts).toEqual(['fix the lint errors', 'deploy staging'])
})

it('does not rescan existing user messages when streaming appends assistant messages', async () => {
  const { gateway } = pendingSaveGateway()
  const user = (id: string, text: string) =>
    ({ id, parts: [{ text, type: 'text' }], role: 'user' }) as unknown as ChatMessage
  const assistant = (id: string, text: string) =>
    ({ id, parts: [{ text, type: 'text' }], role: 'assistant' }) as unknown as ChatMessage
  const users = [user('u1', 'deploy staging'), user('u2', 'fix the lint errors')]
  $messages.set(users)
  vi.spyOn(Element.prototype, 'getClientRects').mockReturnValue([new DOMRect()] as unknown as DOMRectList)
  render(<Composer gateway={gateway} />)
  credentialScan.texts.length = 0

  const editor = await typeDraft('dep')
  expect(screen.queryByText('loy staging')).not.toBeNull()
  expect(credentialScan.texts).toEqual(['fix the lint errors', 'deploy staging'])

  for (const [draft, streamed] of [
    ['depl', 'wor'],
    ['deplo', 'worki']
  ] as const) {
    act(() => {
      $messages.set([...users, assistant('a1', streamed)])
    })
    editor.textContent = draft
    window.getSelection()!.collapse(editor.firstChild, draft.length)
    await nextFrame()
    await nextFrame()
  }

  expect(credentialScan.texts).toEqual(['fix the lint errors', 'deploy staging'])
})

it('does not re-render a history-suggestion host when session stores update', () => {
  const { gateway } = pendingSaveGateway()
  let renders = 0

  function Host() {
    renders += 1
    useHistorySuggestion({ gateway, profile: 'default', sessionId: 'session-1' })

    return null
  }

  render(<Host />)
  const before = renders

  act(() => {
    $sessions.set([{ id: 'session-1' } as never])
  })
  act(() => {
    $sessionTiles.set([{ runtimeId: 'runtime-1', storedSessionId: 'session-1' } as never])
  })

  expect(renders).toBe(before)
})

it('reuses mirrored computed styles across ghost suffix updates', async () => {
  const { gateway } = pendingSaveGateway()
  const user = (id: string, text: string) =>
    ({ id, parts: [{ text, type: 'text' }], role: 'user' }) as unknown as ChatMessage
  $messages.set([user('u1', 'deploy staging')])
  vi.spyOn(Element.prototype, 'getClientRects').mockReturnValue([new DOMRect()] as unknown as DOMRectList)
  render(<Composer gateway={gateway} />)
  const editor = screen.getByRole('textbox')
  const computed = vi.spyOn(window, 'getComputedStyle')
  editor.focus()
  editor.textContent = 'de'
  window.getSelection()!.collapse(editor.firstChild, 2)
  await nextFrame()
  await nextFrame()
  expect(screen.queryByText('ploy staging')).not.toBeNull()
  const editorReads = () => computed.mock.calls.filter(([node]) => node === editor).length
  expect(editorReads()).toBe(1)

  for (const [text, suffix] of [
    ['dep', 'loy staging'],
    ['depl', 'oy staging']
  ] as const) {
    editor.textContent = text
    window.getSelection()!.collapse(editor.firstChild, text.length)
    await nextFrame()
    await nextFrame()
    expect(screen.queryByText(suffix)).not.toBeNull()
    expect(editorReads()).toBe(1)
  }
})

it.each([
  { draft: 'dep', full: 'deploy staging', key: 'ArrowRight' },
  { draft: 'fix t', full: 'fix the lint errors', key: 'End' }
])('still accepts the ghost with $key', async ({ draft, full, key }) => {
  const { gateway } = pendingSaveGateway()
  const user = (id: string, text: string) =>
    ({ id, parts: [{ text, type: 'text' }], role: 'user' }) as unknown as ChatMessage
  $messages.set([user('u1', 'deploy staging'), user('u2', 'fix the lint errors')])
  vi.spyOn(Element.prototype, 'getClientRects').mockReturnValue([new DOMRect()] as unknown as DOMRectList)
  render(<Composer gateway={gateway} />)
  const editor = await typeDraft(draft)
  expect(screen.queryByText(full.slice(draft.length))).not.toBeNull()

  fireEvent.keyDown(editor, { key })

  expect(editor.textContent).toBe(full)
})

const autopredictGateway = (entries: string[]) =>
  ({
    socketIdentity: {} as object | null,
    request: vi.fn().mockResolvedValue({ entries })
  }) as unknown as HermesGateway

it('takes a painted suffix on Tab, then leaves the second Tab to move focus', async () => {
  const onBeforeAccept = vi.fn()
  vi.spyOn(Element.prototype, 'getClientRects').mockReturnValue([new DOMRect()] as unknown as DOMRectList)
  render(<Composer gateway={autopredictGateway(['private suffix'])} onBeforeAccept={onBeforeAccept} />)
  const editor = await typeDraft('priv')
  expect(screen.queryByText('ate suffix')).not.toBeNull()

  let firstAllowed = true
  act(() => {
    firstAllowed = fireEvent.keyDown(editor, { key: 'Tab' })
  })

  // Consumed: the suffix lands in the draft, focus never leaves, Undo has its point.
  expect(firstAllowed).toBe(false)
  expect(editor.textContent).toBe('private suffix')
  expect(editor.ownerDocument.activeElement).toBe(editor)
  expect(onBeforeAccept).toHaveBeenCalledTimes(1)
  expect(screen.queryByText('ate suffix')).toBeNull()

  // A second Tab in the same tick — no frame has run — belongs to the browser.
  let secondAllowed = false
  act(() => {
    secondAllowed = fireEvent.keyDown(editor, { key: 'Tab' })
  })
  expect(secondAllowed).toBe(true)
  expect(editor.textContent).toBe('private suffix')

  // The completed prompt paints no ghost again on the frames that follow.
  await nextFrame()
  await nextFrame()
  expect(screen.queryByText('ate suffix')).toBeNull()
  expect(editor.textContent).toBe('private suffix')
})

it('leaves Tab alone when nothing is painted or the key is modified', async () => {
  vi.spyOn(Element.prototype, 'getClientRects').mockReturnValue([new DOMRect()] as unknown as DOMRectList)

  // No candidate matches the draft: Tab is the browser's from the first press.
  const plain = render(<Composer gateway={autopredictGateway(['private suffix'])} />)
  const unmatched = await typeDraft('zzz')
  expect(screen.queryByText('ate suffix')).toBeNull()
  let allowed = false
  act(() => {
    allowed = fireEvent.keyDown(unmatched, { key: 'Tab' })
  })
  expect(allowed).toBe(true)
  plain.unmount()

  render(<Composer gateway={autopredictGateway(['private suffix'])} />)
  const painted = await typeDraft('priv')
  expect(screen.queryByText('ate suffix')).not.toBeNull()

  // Shift/Ctrl/Alt/Meta and IME Tab keep their browser meaning even while a ghost shows.
  const modified: KeyboardEventInit[] = [
    { shiftKey: true },
    { ctrlKey: true },
    { altKey: true },
    { metaKey: true },
    { isComposing: true }
  ]

  for (const init of modified) {
    let untouched = false
    act(() => {
      untouched = fireEvent.keyDown(painted, { key: 'Tab', ...init })
    })
    expect({ init, untouched }).toEqual({ init, untouched: true })
  }

  expect(painted.textContent).toBe('priv')
  expect(screen.queryByText('ate suffix')).not.toBeNull()
})

it('gives Tab to an open / or @ completion list', async () => {
  vi.spyOn(Element.prototype, 'getClientRects').mockReturnValue([new DOMRect()] as unknown as DOMRectList)
  render(<Composer gateway={autopredictGateway(['private suffix'])} trigger={{ kind: '/' }} />)
  const editor = await typeDraft('priv')

  // The popover owns the keys and the draft's tail, so no ghost paints and Tab is free.
  expect(screen.queryByText('ate suffix')).toBeNull()
  let allowed = false
  act(() => {
    allowed = fireEvent.keyDown(editor, { key: 'Tab' })
  })
  expect(allowed).toBe(true)
  expect(editor.textContent).toBe('priv')
})

it('clears a painted suffix and releases Right arrow, End and Tab when autopredict is turned off', async () => {
  vi.spyOn(Element.prototype, 'getClientRects').mockReturnValue([new DOMRect()] as unknown as DOMRectList)
  render(<GatedComposer gateway={autopredictGateway(['private suffix'])} />)
  const editor = await typeDraft('priv')
  expect(screen.queryByText('ate suffix')).not.toBeNull()

  act(() => setComposerAutopredict(false))

  // No stale ghost stays painted, and the editor's own accept keys work again.
  expect(screen.queryByText('ate suffix')).toBeNull()

  for (const key of ['ArrowRight', 'End', 'Tab']) {
    let defaultAllowed = false
    act(() => {
      defaultAllowed = fireEvent.keyDown(editor, { key })
    })
    expect(defaultAllowed).toBe(true)
    expect(editor.textContent).toBe('priv')
  }
})

it('returns no candidates from a retained callback after autopredict is turned off', async () => {
  const request = vi.fn().mockResolvedValue({ entries: ['private suffix'] })
  const gateway = { socketIdentity: {} as object | null, request } as unknown as HermesGateway
  let retained: (() => readonly string[]) | null = null

  function Capture() {
    const enabled = useStore($composerAutopredict)
    const { candidates } = useHistorySuggestion({ enabled, gateway, profile: 'default', sessionId: null })
    retained = candidates

    return null
  }

  render(<Capture />)
  await nextFrame()
  expect(retained).not.toBeNull()
  const candidates = retained!
  request.mockClear()
  resetPromptHistoryCache()

  act(() => setComposerAutopredict(false))

  expect(candidates()).toEqual([])
  expect(request).not.toHaveBeenCalled()
})

it('skips the history fetch while off and paints again once switched back on', async () => {
  setComposerAutopredict(false)
  const gateway = autopredictGateway(['private suffix'])
  vi.spyOn(Element.prototype, 'getClientRects').mockReturnValue([new DOMRect()] as unknown as DOMRectList)
  render(<GatedComposer gateway={gateway} />)
  await typeDraft('priv')

  expect(gateway.request).not.toHaveBeenCalled()
  expect(screen.queryByText('ate suffix')).toBeNull()

  act(() => setComposerAutopredict(true))
  await nextFrame()
  // A fresh keystroke re-derives the suggestion from the now-warm history cache.
  await typeDraft('priv')

  expect(screen.queryByText('ate suffix')).not.toBeNull()
})
