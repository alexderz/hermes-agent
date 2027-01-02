import { type RefObject, useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react'

import type { HermesGateway } from '@/hermes'
import { useResizeObserver } from '@/hooks/use-resize-observer'
import { hasCredentialShape } from '@/lib/browser-client-log-redaction'
import { type ChatMessage, chatMessageText } from '@/lib/chat-messages'
import { $gatewaySocketStates } from '@/store/gateway-socket-states'
import {
  $activeSessionId,
  $cronSessions,
  $messagingSessions,
  $selectedStoredSessionId,
  $sessionOwnerHintsVersion,
  $sessions,
  $unlistedSessionOwnerRows
} from '@/store/session'
import { $runtimeSessionOwnersVersion } from '@/store/session-runtime-owners'
import { $sessionTiles } from '@/store/session-states'
import { $storedIdByRuntime } from '@/store/stored-id-by-runtime'

import { completionOwner } from './hooks/completion-route'
import {
  loadPromptHistory,
  onPromptHistoryForget,
  promptHistoryEntries,
  rememberPrompt,
  suggestFromHistory
} from './prompt-history'
import { composerPlainText, insertComposerContentsAtCaret } from './rich-editor'
import { useComposerScope } from './scope'

interface Ghost {
  text: string
  suffix: string
}

/** Copied from the editor so the ghost's hidden copy of the draft wraps exactly as the draft does. */
const MIRRORED_STYLES = [
  'fontFamily',
  'fontSize',
  'fontWeight',
  'letterSpacing',
  'lineHeight',
  'paddingBottom',
  'paddingLeft',
  'paddingRight',
  'paddingTop',
  'textAlign',
  'direction',
  'tabSize'
] as const

type MirroredKey = (typeof MIRRORED_STYLES)[number]
type MirroredStyles = Record<MirroredKey, string>

const historyCache = new WeakMap<readonly ChatMessage[], readonly string[]>()
const messageHistoryCache = new WeakMap<ChatMessage, string | null>()
const ownerStoreIds = new WeakMap<object, number>()
let nextOwnerStoreId = 0

function historyForMessages(messages: readonly ChatMessage[]): readonly string[] {
  const cached = historyCache.get(messages)

  if (cached) {
    return cached
  }

  // The owner keeps a credential shape out of the shared history; this chat's
  // own copy follows the same rule. Cache per message object as well as per
  // array so streaming's new arrays only inspect the new message.
  const filtered: string[] = []

  for (let i = messages.length - 1; i >= 0; i--) {
    const message = messages[i]!
    let text = messageHistoryCache.get(message)

    if (text === undefined) {
      const raw = message.role === 'user' ? chatMessageText(message).trim() : ''
      text = raw && !hasCredentialShape(raw) ? raw : null
      messageHistoryCache.set(message, text)
    }

    if (text !== null) {
      filtered.push(text)
    }
  }

  historyCache.set(messages, filtered)

  return filtered
}

function ownerStoreIdentity(value: unknown): number | string {
  if (value === null || (typeof value !== 'object' && typeof value !== 'function')) {
    return String(value)
  }

  const key = value as object
  let id = ownerStoreIds.get(key)

  if (id === undefined) {
    id = ++nextOwnerStoreId
    ownerStoreIds.set(key, id)
  }

  return id
}

function ownerResolutionKey(sessionId: null | string | undefined): string {
  return [
    ownerStoreIdentity($sessionTiles.get()),
    ownerStoreIdentity($sessions.get()),
    ownerStoreIdentity($cronSessions.get()),
    ownerStoreIdentity($messagingSessions.get()),
    ownerStoreIdentity($unlistedSessionOwnerRows.get()),
    $sessionOwnerHintsVersion.get(),
    ownerStoreIdentity($storedIdByRuntime.get()),
    $runtimeSessionOwnersVersion.get(),
    $activeSessionId.get() ?? '',
    $selectedStoredSessionId.get() ?? '',
    sessionId ?? ''
  ].join('|')
}

/** Whether the collapsed caret sits at the very end of the editor's content. */
function caretAtEnd(editor: HTMLElement): boolean {
  const selection = window.getSelection()

  if (!selection || selection.rangeCount === 0) {
    return false
  }

  const caret = selection.getRangeAt(0)

  if (!caret.collapsed || (selection.rangeCount > 1 && !selection.isCollapsed)) {
    return false
  }

  if (!editor.contains(caret.endContainer)) {
    return false
  }

  const rest = document.createRange()

  rest.setStart(caret.endContainer, caret.endOffset)
  rest.setEnd(editor, editor.childNodes.length)

  return rest.toString() === ''
}

/** The suggestion for the editor as it is right now, or null. Plain-text drafts only: a chip's
 *  rendered width differs from its text, so the ghost could not line up behind it. */
function ghostFor(editor: HTMLElement, entries: readonly string[]): Ghost | null {
  if (document.activeElement !== editor || editor.querySelector('[data-ref-text]') || !caretAtEnd(editor)) {
    return null
  }

  const text = composerPlainText(editor)
  const suffix = suggestFromHistory(text, entries)

  return suffix ? { suffix, text } : null
}

/**
 * The CLI's history auto-suggest for the composer: typing the start of a prompt
 * sent before (this chat's, or any surface's via the shared prompt history)
 * shows the rest as dim ghost text; Tab, Right arrow or End takes it
 * ({@link HistoryGhost} paints it and owns the keys). Tab is taken only while a
 * suffix is actually painted, so a second Tab moves focus as it always did.
 */
export function useHistorySuggestion({
  enabled = true,
  gateway,
  profile,
  sessionId
}: {
  /** False while composer autopredict is off: nothing paints, so do not fetch the history. */
  enabled?: boolean
  gateway: HermesGateway | null | undefined
  profile: null | string | undefined
  sessionId: null | string | undefined
}) {
  const scope = useComposerScope()
  const ownerCacheRef = useRef<{ key: string; owner: ReturnType<typeof completionOwner> } | null>(null)
  const resolveOwner = useCallback((id: null | string | undefined) => {
    const key = ownerResolutionKey(id)
    const cached = ownerCacheRef.current

    if (cached && cached.key === key) {
      return cached.owner
    }

    const owner = completionOwner(id)
    ownerCacheRef.current = { key, owner }

    return owner
  }, [])
  const argsRef = useRef({ enabled, gateway, profile, sessionId })
  const candidatesCacheRef = useRef<{
    history: readonly string[]
    merged: readonly string[]
    userHistory: readonly string[]
  } | null>(null)
  argsRef.current = { enabled, gateway, profile, sessionId }

  useEffect(() => {
    if (enabled && gateway) {
      loadPromptHistory(gateway, resolveOwner(sessionId), profile)
    }
  }, [enabled, gateway, profile, resolveOwner, sessionId])

  // Read per call: this chat's newest prompts lead (they may not have reached
  // the shared file yet).
  const candidates = useCallback((): readonly string[] => {
    if (!argsRef.current.enabled) {
      return []
    }

    const owner = resolveOwner(sessionId)

    if (gateway) {
      loadPromptHistory(gateway, owner, profile)
    }

    const userHistory = historyForMessages(scope.$messages.get())
    const history = promptHistoryEntries(owner, profile, gateway)
    const cached = candidatesCacheRef.current

    if (cached && cached.userHistory === userHistory && cached.history === history) {
      return cached.merged
    }

    const merged = [...userHistory, ...history]
    candidatesCacheRef.current = { history, merged, userHistory }

    return merged
  }, [gateway, profile, resolveOwner, scope, sessionId])

  const remember = useCallback(
    (text: string) => {
      const { gateway: gw, profile: p, sessionId: id } = argsRef.current

      rememberPrompt(gw ?? null, resolveOwner(id), p, text)
    },
    [resolveOwner]
  )

  return { candidates, remember }
}

/** Plain Tab, Right arrow or End, unmodified, outside an IME gesture: the keys that complete a
 *  painted suffix. Every other Tab (Shift/Ctrl/Alt/Meta, composing) stays the browser's own. */
function isAcceptKey(event: KeyboardEvent): boolean {
  return (
    (event.key === 'Tab' || event.key === 'ArrowRight' || event.key === 'End') &&
    !event.metaKey &&
    !event.ctrlKey &&
    !event.altKey &&
    !event.shiftKey &&
    !event.isComposing
  )
}

export function HistoryGhost({
  candidates,
  disabled,
  editorRef,
  onBeforeAccept,
  trigger
}: {
  candidates: () => readonly string[]
  disabled: boolean
  editorRef: RefObject<HTMLDivElement | null>
  /** Banks the pre-accept draft so Undo takes the accepted text back out. */
  onBeforeAccept: () => void
  /** An open `/` or `@` completion list owns the keys and the draft's tail. */
  trigger: unknown
}) {
  const [ghost, setGhost] = useState<Ghost | null>(null)
  const [styleEpoch, setStyleEpoch] = useState(0)
  const ghostRef = useRef<Ghost | null>(null)
  const overlayRef = useRef<HTMLDivElement | null>(null)
  const resizeObserverRef = useRef<ResizeObserver | null>(null)
  const observedEditorRef = useRef<HTMLElement | null>(null)
  const mirrorRef = useRef<{
    applied: Record<string, string>
    editor: HTMLElement | null
    overlay: HTMLDivElement | null
    styles: MirroredStyles | null
  }>({ applied: {}, editor: null, overlay: null, styles: null })
  // The suffix the user can actually see; only that is taken.
  const paintedRef = useRef<null | string>(null)
  const suppressed = disabled || Boolean(trigger)
  const beforeAcceptRef = useRef(onBeforeAccept)
  beforeAcceptRef.current = onBeforeAccept
  ghostRef.current = ghost

  const invalidate = useCallback(() => {
    mirrorRef.current.styles = null

    if (ghostRef.current) {
      setStyleEpoch(current => current + 1)
    }
  }, [])

  useLayoutEffect(() => {
    const theme = new MutationObserver(invalidate)

    theme.observe(document.documentElement, {
      attributeFilter: ['class', 'style', 'data-theme', 'data-shell', 'data-portal-density'],
      attributes: true
    })

    return () => theme.disconnect()
  }, [invalidate])

  // The editor node can be replaced while the ghost stays mounted; follow it.
  useLayoutEffect(() => {
    const editor = editorRef.current

    if (observedEditorRef.current === editor) {
      return
    }

    resizeObserverRef.current?.disconnect()
    resizeObserverRef.current = null
    observedEditorRef.current = editor

    if (!editor || typeof ResizeObserver === 'undefined') {
      return
    }

    const observer = new ResizeObserver(invalidate)
    observer.observe(editor)
    resizeObserverRef.current = observer
  })

  useEffect(
    () => () => {
      resizeObserverRef.current?.disconnect()
      resizeObserverRef.current = null
      observedEditorRef.current = null
    },
    []
  )

  // Retract the taken suffix before the frame that would repaint it: a Tab pressed again in the
  // same tick must fall through to focus, not re-match (or re-take) a ghost already completed.
  const clearPainted = useCallback(() => {
    paintedRef.current = null
    setGhost(null)
  }, [])

  useEffect(() => {
    const editor = editorRef.current

    if (!editor || suppressed) {
      setGhost(null)

      return
    }

    let frame: number | undefined

    const compute = () => {
      frame = undefined
      const next = ghostFor(editor, candidates())

      setGhost(prev => (prev?.text === next?.text && prev?.suffix === next?.suffix ? prev : next))
    }

    // Typing, a programmatic clear or restore, and caret moves all land here;
    // one computation per frame.
    const schedule = () => {
      frame ??= window.requestAnimationFrame(compute)
    }

    const observer = new MutationObserver(schedule)
    const offSocket = $gatewaySocketStates.listen(() => {
      if (document.activeElement === editor) {
        schedule()
      }
    })
    // A just-sent prompt the owner did not keep must not stay painted.
    const offForget = onPromptHistoryForget(schedule)

    // On the editor itself, so it runs before the composer's own (root-delegated)
    // key handling, which then never sees an accepted key. The suggestion is
    // re-derived from the live editor, and taken only while that is what shows.
    const accept = (event: KeyboardEvent) => {
      const current = isAcceptKey(event) ? ghostFor(editor, candidates()) : null

      if (!current || current.suffix !== paintedRef.current) {
        return
      }

      event.preventDefault()
      event.stopPropagation()
      beforeAcceptRef.current()
      clearPainted()
      insertComposerContentsAtCaret(editor, current.suffix)
      // The composer's input path syncs the draft from the editor.
      editor.dispatchEvent(new InputEvent('input', { bubbles: true, inputType: 'insertText' }))
    }

    observer.observe(editor, { characterData: true, childList: true, subtree: true })
    editor.addEventListener('keydown', accept)
    document.addEventListener('selectionchange', schedule)
    editor.addEventListener('focus', schedule)
    editor.addEventListener('blur', schedule)
    schedule()

    return () => {
      offSocket()
      offForget()
      observer.disconnect()
      editor.removeEventListener('keydown', accept)
      document.removeEventListener('selectionchange', schedule)
      editor.removeEventListener('focus', schedule)
      editor.removeEventListener('blur', schedule)

      if (frame !== undefined) {
        window.cancelAnimationFrame(frame)
      }
    }
  }, [candidates, clearPainted, editorRef, suppressed])

  // Lay the overlay exactly over the editor's text box, scrolled with it.
  const place = useCallback(() => {
    const editor = editorRef.current
    const overlay = overlayRef.current
    const mirror = mirrorRef.current

    paintedRef.current = null

    if (!ghost || suppressed || !editor || !overlay) {
      return
    }

    if (mirror.editor !== editor) {
      mirror.editor = editor
      mirror.overlay = null
      mirror.styles = null
      mirror.applied = {}
    }

    if (!mirror.styles) {
      const computed = window.getComputedStyle(editor)
      const styles = {} as MirroredStyles

      for (const key of MIRRORED_STYLES) {
        styles[key] = computed[key]
      }

      mirror.styles = styles
    }

    if (mirror.overlay !== overlay) {
      mirror.overlay = overlay
      mirror.applied = {}
    }

    // Read all editor geometry before writing any overlay style, so each write
    // never forces a fresh synchronous layout for the next read.
    const left = editor.offsetLeft + editor.clientLeft
    const top = editor.offsetTop + editor.clientTop
    const width = editor.clientWidth
    const height = editor.clientHeight
    const scrollTop = editor.scrollTop

    const write = (key: string, value: string) => {
      if (mirror.applied[key] === value) {
        return
      }

      mirror.applied[key] = value
      ;(overlay.style as unknown as Record<string, string>)[key] = value
    }

    for (const key of MIRRORED_STYLES) {
      write(key, mirror.styles[key])
    }

    write('left', `${left}px`)
    write('top', `${top}px`)
    write('width', `${width}px`)
    write('height', `${height}px`)
    overlay.scrollTop = scrollTop

    // The suggestion stays on the caret's line, clipped at the edge as in a
    // terminal. Where it cannot start there, it is not shown, nor taken.
    const [typed, rest] = [overlay.firstElementChild, overlay.lastElementChild]
    const typedEnd = typed?.getClientRects()
    const restStart = rest?.getClientRects()[0]
    const onCaretLine = Boolean(
      typedEnd?.length && restStart && Math.abs(typedEnd[typedEnd.length - 1]!.top - restStart.top) < 2
    )

    write('visibility', onCaretLine ? '' : 'hidden')
    paintedRef.current = onCaretLine ? ghost.suffix : null
  }, [editorRef, ghost, suppressed])

  // The buttons of a running turn narrow the editor while the suggestion stays the same.
  useResizeObserver(place, editorRef)

  useLayoutEffect(() => {
    const editor = editorRef.current
    const overlay = overlayRef.current

    place()

    if (!ghost || !editor || !overlay) {
      return
    }

    const sync = () => {
      overlay.scrollTop = editor.scrollTop
    }

    editor.addEventListener('scroll', sync)

    return () => editor.removeEventListener('scroll', sync)
  }, [editorRef, ghost, place, styleEpoch, suppressed])

  if (!ghost || suppressed) {
    return null
  }

  return (
    <div
      aria-hidden
      className="pointer-events-none absolute overflow-hidden whitespace-pre-wrap break-words [overflow-wrap:anywhere]"
      data-slot="composer-history-ghost"
      ref={overlayRef}
    >
      <span className="invisible">{ghost.text}</span>
      {/* Out of flow, at its static spot right after the draft: it never re-wraps the hidden copy. */}
      <span className="absolute whitespace-pre text-muted-foreground/70">{ghost.suffix}</span>
    </div>
  )
}
