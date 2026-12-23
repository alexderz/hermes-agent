import { useAuiState } from '@assistant-ui/react'
import { useStore } from '@nanostores/react'
import { type RefObject, useEffect, useLayoutEffect, useRef } from 'react'

import { useSessionView } from '@/app/chat/session-view'
import { $activeGatewayProfile } from '@/store/profile'
import {
  clearPromptJumpScrollSuppression,
  isPromptJumpScrollSuppressed,
  notePromptJumpScroll,
  onPromptJumpRequest,
  type PromptJumpEntry,
  type PromptJumpPreviewKind,
  publishPromptJump,
  runWithPromptJumpScrollSuppressed,
  takePromptJumpScroll
} from '@/store/prompt-jump'
import { $connection, getSessionOwnerHint } from '@/store/session'
import { onThreadPageScrollRequest } from '@/store/thread-scroll'
import { transcriptTailState } from '@/store/transcript-tail'

import { messageAttachmentRefs, messageContentText } from './content'
import {
  alreadyAtLanding,
  measurePromptJumpLanding,
  PROMPT_JUMP_SLACK_EPSILON_PX,
  queryByMessageId,
  readPromptOuterTop
} from './prompt-jump-geometry'
import { cachedTimelineIndex, fetchTimelineIndex, timelineIndexKey } from './timeline-index'
import { useTranscriptWindow } from './transcript-window'
import { AGENT_MESSAGE_RE, isChipOnlyTurn } from './user-message'

function selectionInside(viewport: HTMLElement): boolean {
  const selection = document.getSelection()

  if (!selection || selection.isCollapsed || selection.rangeCount === 0) {
    return false
  }

  const { anchorNode, focusNode } = selection

  return Boolean((anchorNode && viewport.contains(anchorNode)) || (focusNode && viewport.contains(focusNode)))
}

const HOP_MS = 170

interface JumpMessage {
  content: unknown
  id: string
  metadata?: { custom?: { attachmentRefs?: unknown; legacyProcessNotice?: unknown; rowId?: unknown } }
  role?: string
}

export type PromptJumpLandingIntent =
  | { kind: 'message'; messageId: string }
  | { kind: 'before-anchor'; anchorId: string; targetRowId?: number }

export interface PromptJumpHumanRef {
  id: string
  rowId?: number
}

const EMPTY_JUMP_MESSAGES: readonly JumpMessage[] = []
const selectJumpMessages = (state: { thread: { messages: unknown } }) => state.thread.messages
const selectNoJumpMessages = () => EMPTY_JUMP_MESSAGES

export type PromptJumpLandingResolution =
  | { status: 'ready'; messageId: string }
  | { status: 'waiting' }
  | { status: 'absent' }

export interface UsePromptJumpArgs {
  armLanding: () => void
  clearLanding: () => void
  hud: boolean
  humansRef?: RefObject<PromptJumpHumanRef[]>
  messageFingerprintRef?: RefObject<string>
  onHoldChange?: (held: boolean) => void
  onLandingResultRef?: RefObject<(messageId: string | null) => void>
  paneVisible: boolean
  requestLanding: (intent: PromptJumpLandingIntent) => void
  revealHidden: (messageId: string) => boolean
  scrollRef: RefObject<HTMLElement | null>
  sessionId: string | null
  sessionKey: string | null
  topPillMode: boolean
}

function collapsePreview(text: string): string {
  return text.replace(/\s+/g, ' ').trim()
}

function rowIdOf(message: JumpMessage): number | undefined {
  const rowId = message.metadata?.custom?.rowId

  return typeof rowId === 'number' && Number.isSafeInteger(rowId) ? rowId : undefined
}

const PROCESS_NOTIFICATION_RE = /^\[IMPORTANT: Background process [\s\S]*\]$/

export function humanPrompts(messages: readonly JumpMessage[]): JumpMessage[] {
  return messages.filter(message => {
    if (message.role !== 'user' || !message.id) {
      return false
    }

    if (message.metadata?.custom?.legacyProcessNotice === true) {
      return false
    }

    const text = messageContentText(message.content).trim()

    if (PROCESS_NOTIFICATION_RE.test(text) || AGENT_MESSAGE_RE.test(text)) {
      return false
    }

    const refs = messageAttachmentRefs(message.metadata?.custom?.attachmentRefs)

    return text.length > 0 || isChipOnlyTurn(false, refs)
  })
}

export function promptJumpHumans(messages: readonly JumpMessage[]): PromptJumpHumanRef[] {
  return humanPrompts(messages).map(message => ({ id: message.id, rowId: rowIdOf(message) }))
}

export function messageFingerprint(messages: readonly { id?: string }[]): string {
  return messages.map(message => message.id ?? '').join('\n')
}

export function resolvePromptJumpLanding(
  humans: readonly PromptJumpHumanRef[],
  intent: PromptJumpLandingIntent,
  sawCommit: boolean
): PromptJumpLandingResolution {
  if (intent.kind === 'message') {
    return { status: 'ready', messageId: intent.messageId }
  }

  if (intent.targetRowId != null) {
    const match = humans.find(human => human.rowId === intent.targetRowId)

    if (match) {
      return { status: 'ready', messageId: match.id }
    }
  }

  const anchorIndex = humans.findIndex(human => human.id === intent.anchorId)

  if (anchorIndex > 0) {
    return { status: 'ready', messageId: humans[anchorIndex - 1].id }
  }

  // The indexed row is not loaded, and no human precedes the anchor yet.
  return sawCommit ? { status: 'absent' } : { status: 'waiting' }
}

function previewOf(message: JumpMessage): { preview: string; previewKind: PromptJumpPreviewKind } {
  const text = messageContentText(message.content)
  const refs = messageAttachmentRefs(message.metadata?.custom?.attachmentRefs)

  if (isChipOnlyTurn(text.trim().length > 0, refs)) {
    return { preview: '', previewKind: 'attachment' }
  }

  return { preview: collapsePreview(text), previewKind: 'text' }
}

function marksReach(entries: readonly { rowId?: number }[], rowId: number): boolean {
  return entries.some(entry => entry.rowId !== undefined && entry.rowId >= rowId)
}

function promptBefore(entries: readonly { preview: string; rowId?: number }[], rowId: number) {
  let previous: { preview: string; rowId: number } | null = null

  for (const entry of entries) {
    if (entry.rowId !== undefined && entry.rowId < rowId) {
      previous = { preview: entry.preview, rowId: entry.rowId }
    }
  }

  return previous
}

function readIndexScope(storedId: string) {
  const connection = $connection.get()
  const connectionId = connection?.connectionId || (connection?.mode === 'local' ? 'local' : '')
  const activeProfile = $activeGatewayProfile.get()
  const hintScope = connectionId ? { connectionId, profile: activeProfile } : undefined
  const owner = getSessionOwnerHint(storedId, hintScope)

  if (owner) {
    return { connectionId: owner.connectionId, profile: owner.targetProfile || owner.profile }
  }

  return transcriptTailState(storedId)?.profile ?? { connectionId, profile: activeProfile }
}

function prefersReducedMotion(): boolean {
  return window.matchMedia?.('(prefers-reduced-motion: reduce)').matches ?? false
}

function showEarlierMounted(viewport: HTMLElement): boolean {
  const content = viewport.querySelector('[data-slot="aui_thread-content"]')
  const button = content?.querySelector(':scope > button')

  return button instanceof HTMLElement
}

function focusLanded(viewport: HTMLElement, messageId: string | null, arrival: boolean) {
  const pill = viewport.parentElement?.querySelector<HTMLElement>('.thread-jump-button[data-edge="top"]')

  if (!pill || document.activeElement !== pill) {
    return
  }

  if (arrival && messageId) {
    const message = queryByMessageId(viewport, messageId)

    if (message) {
      message.tabIndex = -1
      message.focus({ preventScroll: true })

      if (document.activeElement === message) {
        return
      }
    }
  }

  viewport.focus({ preventScroll: true })
}

export function applyPromptJumpLanding(viewport: HTMLElement, messageId: string): boolean {
  const shell = viewport.parentElement

  if (!(shell instanceof HTMLElement)) {
    return false
  }

  const outer = readPromptOuterTop(viewport, messageId)

  if (outer == null) {
    return false
  }

  const first = viewport.querySelector('[data-message-id]')

  const includeEarlier =
    showEarlierMounted(viewport) && first instanceof HTMLElement && first.getAttribute('data-message-id') === messageId

  const landing = measurePromptJumpLanding(shell, viewport, includeEarlier)
  const viewportTop = viewport.getBoundingClientRect().top
  const max = Math.max(0, viewport.scrollHeight - viewport.clientHeight)
  const next = Math.min(max, Math.max(0, viewport.scrollTop + (outer - viewportTop - landing.landingOffset)))

  runWithPromptJumpScrollSuppressed(viewport, () => {
    notePromptJumpScroll(viewport, next)
    viewport.scrollTop = next
  })

  return true
}

export function usePromptJump({
  armLanding,
  clearLanding,
  hud,
  humansRef,
  messageFingerprintRef,
  onHoldChange,
  onLandingResultRef,
  paneVisible,
  requestLanding,
  revealHidden,
  scrollRef,
  sessionId,
  sessionKey,
  topPillMode
}: UsePromptJumpArgs) {
  const messages = useAuiState(topPillMode ? selectJumpMessages : selectNoJumpMessages) as unknown as JumpMessage[]
  const { expandWindow, olderAvailable } = useTranscriptWindow()
  const view = useSessionView()
  const messagesRef = useRef(messages)
  const expandWindowRef = useRef(expandWindow)
  const propsRef = useRef({
    armLanding,
    clearLanding,
    hud,
    olderAvailable,
    paneVisible,
    requestLanding,
    revealHidden,
    sessionId,
    topPillMode
  })
  const onHoldChangeRef = useRef(onHoldChange)
  const storedIdRef = useRef<string | null>(null)
  const phaseRef = useRef<'idle' | 'loading'>('idle')
  const generationRef = useRef(0)
  const controllerRef = useRef(new AbortController())
  const frameRef = useRef(0)
  const measureFrameRef = useRef(0)
  const heldRef = useRef(false)
  const landingTargetRef = useRef<string | null>(null)
  const armedIntentRef = useRef<PromptJumpLandingIntent | null>(null)
  const armedFingerprintRef = useRef<string | null>(null)
  const entryRef = useRef<PromptJumpEntry | null>(null)
  const inflightAnchorRef = useRef<number | null>(null)
  const lastSessionIdRef = useRef(sessionId)
  const measureRef = useRef<() => void>(() => {})
  const abortRef = useRef<(measureAfter?: boolean) => void>(() => {})
  const storedId = useStore(view.$storedId)
  messagesRef.current = messages
  expandWindowRef.current = expandWindow
  storedIdRef.current = storedId

  if (topPillMode) {
    if (humansRef) {
      humansRef.current = promptJumpHumans(messages)
    }

    if (messageFingerprintRef) {
      messageFingerprintRef.current = messageFingerprint(messages)
    }
  }

  onHoldChangeRef.current = onHoldChange
  propsRef.current = {
    armLanding,
    clearLanding,
    hud,
    olderAvailable,
    paneVisible,
    requestLanding,
    revealHidden,
    sessionId,
    topPillMode
  }

  const publish = (entry: PromptJumpEntry | null, arrivalId: string | null = null) => {
    const publisher = propsRef.current
    const previous = entryRef.current
    const viewport = scrollRef.current

    if (!publisher.paneVisible) {
      return
    }

    if (!entry || !entry.visible) {
      if (previous?.visible && viewport) {
        focusLanded(viewport, arrivalId, arrivalId != null)
      }

      entryRef.current = null
      publishPromptJump(
        { phase: 'idle', preview: '', previewKind: 'earlier', targetId: null, visible: false },
        { paneVisible: true, sessionId: publisher.sessionId }
      )

      return
    }

    entryRef.current = entry
    publishPromptJump(entry, { paneVisible: true, sessionId: publisher.sessionId })
  }

  const finishLoading = () => {
    if (phaseRef.current !== 'loading') {
      return
    }

    phaseRef.current = 'idle'
    landingTargetRef.current = null
    armedIntentRef.current = null
    armedFingerprintRef.current = null
    measureRef.current()
  }

  const requestLandingTracked = (intent: PromptJumpLandingIntent) => {
    armedIntentRef.current = intent
    armedFingerprintRef.current = messageFingerprint(messagesRef.current)
    landingTargetRef.current = intent.kind === 'message' ? intent.messageId : null
    propsRef.current.requestLanding(intent)
  }

  measureRef.current = () => {
    const publisher = propsRef.current
    const viewport = scrollRef.current

    if (
      !viewport ||
      !publisher.paneVisible ||
      !publisher.topPillMode ||
      publisher.hud ||
      viewport.closest('[data-hud-shell]')
    ) {
      phaseRef.current = publisher.topPillMode ? phaseRef.current : 'idle'
      publish(null)

      return
    }

    if (phaseRef.current === 'loading') {
      return
    }

    const humans = humanPrompts(messagesRef.current)

    if (humans.length === 0) {
      publish(null)

      return
    }

    const shell = viewport.parentElement

    if (!(shell instanceof HTMLElement)) {
      publish(null)

      return
    }

    const mounted = humans.filter(message => readPromptOuterTop(viewport, message.id) != null)

    if (mounted.length === 0) {
      publish(null)

      return
    }

    const viewportTop = viewport.getBoundingClientRect().top
    let landing = measurePromptJumpLanding(shell, viewport, false)
    let line = viewportTop + landing.landingOffset

    let atOrAbove = mounted.filter(
      message => (readPromptOuterTop(viewport, message.id) ?? 0) <= line + PROMPT_JUMP_SLACK_EPSILON_PX
    )

    const firstMounted = mounted[0]
    const showEarlier = showEarlierMounted(viewport)

    // The first prompt's real band includes Show earlier. A land under that
    // button sits below the short line and must not look like "still below".
    if (showEarlier && (atOrAbove.length === 0 || (atOrAbove.length === 1 && atOrAbove[0].id === firstMounted.id))) {
      const longLanding = measurePromptJumpLanding(shell, viewport, true)
      const longLine = viewportTop + longLanding.landingOffset
      const firstOuter = readPromptOuterTop(viewport, firstMounted.id) ?? 0

      if (firstOuter <= longLine + PROMPT_JUMP_SLACK_EPSILON_PX) {
        landing = longLanding
        line = longLine
        atOrAbove = [firstMounted, ...atOrAbove.filter(message => message.id !== firstMounted.id)]
      }
    }

    const decision = (() => {
      if (atOrAbove.length === 0) {
        return { message: firstMounted, arrival: null as string | null, standIn: false }
      }

      const current = atOrAbove[atOrAbove.length - 1]
      const outer = readPromptOuterTop(viewport, current.id) ?? 0

      // The first mounted prompt can sit above the line with the scroller
      // already at 0. Another land would clamp to the same scrollTop.
      const topClamped =
        current.id === firstMounted.id && alreadyAtLanding(outer, viewportTop, landing, viewport.scrollTop)

      if (outer < line - PROMPT_JUMP_SLACK_EPSILON_PX && !topClamped) {
        return { message: current, arrival: null as string | null, standIn: false }
      }

      const index = humans.findIndex(message => message.id === current.id)

      if (index > 0) {
        return { message: humans[index - 1], arrival: current.id, standIn: false }
      }

      return { message: null, arrival: current.id, standIn: true, anchor: current }
    })()

    if (decision.message) {
      const preview = previewOf(decision.message)
      publish(
        {
          visible: true,
          phase: 'idle',
          targetId: decision.message.id,
          preview: preview.preview,
          previewKind: preview.previewKind
        },
        null
      )

      return
    }

    if (!decision.standIn || !propsRef.current.olderAvailable) {
      publish(null, decision.arrival ?? null)

      return
    }

    const anchor = decision.anchor ? rowIdOf(decision.anchor) : undefined
    let preview = ''
    let previewKind: PromptJumpPreviewKind = 'earlier'
    let targetId: string | null = null
    const stored = storedIdRef.current

    if (stored && anchor !== undefined) {
      try {
        const key = timelineIndexKey(stored, readIndexScope(stored))
        const cached = cachedTimelineIndex(key)

        if (cached && marksReach(cached.entries, anchor)) {
          const previous = promptBefore(cached.entries, anchor)

          if (previous) {
            preview = previous.preview
            previewKind = 'text'
            targetId = `history:${previous.rowId}`
          }
        } else if (inflightAnchorRef.current !== anchor) {
          inflightAnchorRef.current = anchor
          void fetchTimelineIndex(stored, readIndexScope(stored), anchor)
            .then(() => {
              if (inflightAnchorRef.current === anchor && phaseRef.current !== 'loading') {
                measureRef.current()
              }
            })
            .catch(() => {})
        }
      } catch {
        // A missing profile scope still leaves the stand-in label usable.
      }
    }

    publish({ visible: true, phase: 'idle', targetId, preview, previewKind: previewKind })
  }

  const settleIfLanded = () => {
    if (phaseRef.current !== 'loading') {
      return
    }

    const viewport = scrollRef.current
    const messageId = landingTargetRef.current
    const shell = viewport?.parentElement

    if (!viewport || !messageId || !(shell instanceof HTMLElement)) {
      return
    }

    const outer = readPromptOuterTop(viewport, messageId)

    if (outer == null) {
      return
    }

    const first = viewport.querySelector('[data-message-id]')

    const includeEarlier =
      showEarlierMounted(viewport) &&
      first instanceof HTMLElement &&
      first.getAttribute('data-message-id') === messageId

    const landing = measurePromptJumpLanding(shell, viewport, includeEarlier)

    if (!alreadyAtLanding(outer, viewport.getBoundingClientRect().top, landing, viewport.scrollTop)) {
      return
    }

    phaseRef.current = 'idle'
    landingTargetRef.current = null
    measureRef.current()
  }

  if (onLandingResultRef) {
    onLandingResultRef.current = (messageId: string | null) => {
      if (phaseRef.current !== 'loading') {
        return
      }

      if (messageId == null) {
        finishLoading()

        return
      }

      landingTargetRef.current = messageId
      armedIntentRef.current = null
      settleIfLanded()
    }
  }

  abortRef.current = (measureAfter = false) => {
    generationRef.current += 1
    cancelAnimationFrame(frameRef.current)
    frameRef.current = 0
    cancelAnimationFrame(measureFrameRef.current)
    measureFrameRef.current = 0
    controllerRef.current.abort()
    controllerRef.current = new AbortController()
    propsRef.current.clearLanding()
    landingTargetRef.current = null
    armedIntentRef.current = null
    armedFingerprintRef.current = null

    if (phaseRef.current === 'loading') {
      phaseRef.current = 'idle'
      const current = entryRef.current

      if (current) {
        const idle = { ...current, phase: 'idle' as const }
        entryRef.current = idle
        publishPromptJump(idle, { paneVisible: propsRef.current.paneVisible, sessionId: propsRef.current.sessionId })
      }
    }

    if (measureAfter) {
      measureRef.current()
    }
  }

  const landedDuringHop = (viewport: HTMLElement) => {
    const messageId = entryRef.current?.targetId
    const shell = viewport.parentElement

    if (!messageId || messageId.startsWith('history:') || !(shell instanceof HTMLElement)) {
      return false
    }

    const outer = readPromptOuterTop(viewport, messageId)

    if (outer == null) {
      return false
    }

    const first = viewport.querySelector('[data-message-id]')

    const includeEarlier =
      showEarlierMounted(viewport) &&
      first instanceof HTMLElement &&
      first.getAttribute('data-message-id') === messageId

    const landing = measurePromptJumpLanding(shell, viewport, includeEarlier)

    return alreadyAtLanding(outer, viewport.getBoundingClientRect().top, landing, viewport.scrollTop)
  }

  const animateTo = (viewport: HTMLElement, destination: number) => {
    const from = viewport.scrollTop
    const distance = destination - from
    const duration = prefersReducedMotion() || Math.abs(distance) > viewport.clientHeight ? 0 : HOP_MS
    const token = generationRef.current

    const write = (value: number) => {
      runWithPromptJumpScrollSuppressed(viewport, () => {
        notePromptJumpScroll(viewport, value)
        viewport.scrollTop = value
      })
    }

    if (duration === 0) {
      write(destination)
      measureRef.current()

      return
    }

    write(from)
    let origin = Number.NaN

    const step = (now: number) => {
      if (token !== generationRef.current) {
        return
      }

      if (Number.isNaN(origin)) {
        origin = now
      }

      const progress = Math.min(1, (now - origin) / HOP_MS)
      const eased = 1 - (1 - progress) ** 3
      write(from + distance * eased)

      // A top clamp counts as landed once scrollTop is within slack. Finish on
      // the clamped destination so the hop does not stop a few pixels short.
      if (progress < 1 && landedDuringHop(viewport)) {
        write(destination)
      }

      if (progress >= 1 || landedDuringHop(viewport)) {
        frameRef.current = 0
        measureRef.current()

        return
      }

      frameRef.current = requestAnimationFrame(step)
    }

    frameRef.current = requestAnimationFrame(step)
  }

  const activate = () => {
    const publisher = propsRef.current
    const viewport = scrollRef.current
    const entry = entryRef.current

    if (
      !viewport ||
      !entry?.visible ||
      !publisher.paneVisible ||
      !publisher.topPillMode ||
      publisher.hud ||
      heldRef.current
    ) {
      return
    }

    if (phaseRef.current === 'loading') {
      return
    }

    const shell = viewport.parentElement

    if (!(shell instanceof HTMLElement)) {
      return
    }

    publisher.armLanding()
    cancelAnimationFrame(frameRef.current)
    controllerRef.current.abort()
    controllerRef.current = new AbortController()
    const signal = controllerRef.current.signal
    const token = ++generationRef.current
    const targetId = entry.targetId

    if (targetId && !targetId.startsWith('history:') && readPromptOuterTop(viewport, targetId) != null) {
      const outer = readPromptOuterTop(viewport, targetId)

      if (outer == null) {
        return
      }

      const first = viewport.querySelector('[data-message-id]')

      const includeEarlier =
        showEarlierMounted(viewport) &&
        first instanceof HTMLElement &&
        first.getAttribute('data-message-id') === targetId

      const landing = measurePromptJumpLanding(shell, viewport, includeEarlier)
      const viewportTop = viewport.getBoundingClientRect().top
      const topClamped = includeEarlier && alreadyAtLanding(outer, viewportTop, landing, viewport.scrollTop)

      if (!topClamped) {
        const max = Math.max(0, viewport.scrollHeight - viewport.clientHeight)
        const destination = Math.min(
          max,
          Math.max(0, viewport.scrollTop + (outer - viewportTop - landing.landingOffset))
        )
        animateTo(viewport, destination)

        return
      }
    }

    if (targetId && !targetId.startsWith('history:') && publisher.revealHidden(targetId)) {
      phaseRef.current = 'loading'
      publish({ ...entry, phase: 'loading' })
      requestLandingTracked({ kind: 'message', messageId: targetId })

      return
    }

    phaseRef.current = 'loading'
    publish({ ...entry, phase: 'loading' })
    const humansNow = humanPrompts(messagesRef.current)
    const anchorId = humansNow[0]?.id ?? null
    let targetRowId: number | undefined

    if (targetId?.startsWith('history:')) {
      const parsed = Number(targetId.slice('history:'.length))

      if (Number.isSafeInteger(parsed)) {
        targetRowId = parsed
      }
    }

    const olderPage = targetId == null || targetId.startsWith('history:')

    void Promise.resolve(
      publisherExpand(expandWindowRef.current, () => {
        if (signal.aborted || token !== generationRef.current) {
          return
        }

        if (!olderPage && targetId) {
          requestLandingTracked({ kind: 'message', messageId: targetId })

          return
        }

        if (anchorId) {
          requestLandingTracked({
            kind: 'before-anchor',
            anchorId,
            ...(targetRowId !== undefined ? { targetRowId } : {})
          })
        }
      })
    )
      .then(ok => {
        if (signal.aborted || token !== generationRef.current) {
          return
        }

        if (ok === false) {
          phaseRef.current = 'idle'
          publish({ ...entry, phase: 'idle' })
        }
      })
      .catch(() => {
        if (signal.aborted || token !== generationRef.current) {
          return
        }

        phaseRef.current = 'idle'
        publish({ ...entry, phase: 'idle' })
      })
  }

  // Runs before the measurement layout effect, and before the list's landing
  // layout effect, so a session change cannot apply the previous hop.
  useLayoutEffect(() => {
    if (lastSessionIdRef.current === sessionId) {
      return
    }

    const prevSessionId = lastSessionIdRef.current
    lastSessionIdRef.current = sessionId
    generationRef.current += 1
    cancelAnimationFrame(frameRef.current)
    frameRef.current = 0
    cancelAnimationFrame(measureFrameRef.current)
    measureFrameRef.current = 0
    controllerRef.current.abort()
    controllerRef.current = new AbortController()
    propsRef.current.clearLanding()
    landingTargetRef.current = null
    armedIntentRef.current = null
    armedFingerprintRef.current = null
    inflightAnchorRef.current = null
    clearPromptJumpScrollSuppression(scrollRef.current)

    const prevEntry = entryRef.current
    const wasLoading = phaseRef.current === 'loading'

    if (wasLoading || prevEntry) {
      phaseRef.current = 'idle'
      entryRef.current = null

      // propsRef.sessionId is already the next session. Publish the idle entry
      // back onto the session that owned the load, even if this pane is hidden,
      // so returning to it does not keep a stale spinner.
      if (wasLoading && prevEntry && prevSessionId) {
        publishPromptJump({ ...prevEntry, phase: 'idle' }, { paneVisible: true, sessionId: prevSessionId })
      }
    }
  }, [scrollRef, sessionId])

  // Prompt ids, not assistant text: a streaming flush keeps this key stable, so the
  // layout read does not run on every token. A history commit changes ids and still settles.
  const promptStructureKey = topPillMode
    ? `${hud ? 1 : 0}|${olderAvailable ? 1 : 0}|${paneVisible ? 1 : 0}|${sessionId ?? ''}|1|${messageFingerprint(messages)}`
    : 'disabled'

  useLayoutEffect(() => {
    if (!topPillMode) {
      return
    }

    if (phaseRef.current === 'loading') {
      const intent = armedIntentRef.current

      if (intent?.kind === 'before-anchor') {
        const sawCommit = messageFingerprint(messagesRef.current) !== armedFingerprintRef.current
        const resolved = resolvePromptJumpLanding(promptJumpHumans(messagesRef.current), intent, sawCommit)

        if (resolved.status === 'absent') {
          finishLoading()

          return
        }

        if (resolved.status === 'ready') {
          landingTargetRef.current = resolved.messageId
        }
      }

      settleIfLanded()

      return
    }

    measureRef.current()
    // The key is the trigger. Settlement and measurement read refs, so a fresh
    // callback identity must not re-run this effect on every streaming render.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [promptStructureKey])

  useEffect(() => {
    if (topPillMode) {
      settleIfLanded()
    }
  })

  // measureFrameRef is a coalesced animation-frame id, not an atom mirror.
  // eslint-disable-next-line hermes-desktop/no-atom-mirrored-ref -- DOM scroll listener, not an atom mirror
  useEffect(() => {
    if (!topPillMode) {
      return
    }

    const viewport = scrollRef.current

    if (!viewport) {
      return
    }

    const onScroll = () => {
      if (isPromptJumpScrollSuppressed(viewport) || takePromptJumpScroll(viewport, viewport.scrollTop)) {
        return
      }

      if (phaseRef.current === 'loading' || frameRef.current !== 0) {
        abortRef.current(true)

        return
      }

      if (measureFrameRef.current !== 0) {
        return
      }

      const token = generationRef.current

      measureFrameRef.current = requestAnimationFrame(() => {
        measureFrameRef.current = 0

        if (token !== generationRef.current || phaseRef.current === 'loading' || frameRef.current !== 0) {
          return
        }

        measureRef.current()
      })
    }

    const onUserGesture = () => {
      if (
        phaseRef.current === 'loading' ||
        frameRef.current !== 0 ||
        landingTargetRef.current !== null ||
        armedIntentRef.current !== null
      ) {
        abortRef.current(true)
      }
    }

    viewport.addEventListener('scroll', onScroll, { passive: true })
    viewport.addEventListener('wheel', onUserGesture, { passive: true })
    viewport.addEventListener('touchstart', onUserGesture, { passive: true })
    viewport.addEventListener('touchmove', onUserGesture, { passive: true })

    return () => {
      cancelAnimationFrame(measureFrameRef.current)
      measureFrameRef.current = 0
      viewport.removeEventListener('scroll', onScroll)
      viewport.removeEventListener('wheel', onUserGesture)
      viewport.removeEventListener('touchstart', onUserGesture)
      viewport.removeEventListener('touchmove', onUserGesture)
    }
  }, [scrollRef, topPillMode])

  const activateRef = useRef(activate)
  activateRef.current = activate

  useEffect(() => {
    if (!topPillMode) {
      return
    }

    return onPromptJumpRequest(() => activateRef.current(), sessionId)
  }, [sessionId, topPillMode])

  useEffect(() => {
    if (!topPillMode) {
      return
    }

    return onThreadPageScrollRequest(() => {
      abortRef.current(true)
    }, sessionKey)
  }, [sessionKey, topPillMode])

  useEffect(() => {
    if (!topPillMode || !paneVisible || hud) {
      abortRef.current(true)
    }
  }, [hud, paneVisible, topPillMode])

  // DOM hold flags, not an atom mirror. The observer writes heldRef when the attribute changes.
  // eslint-disable-next-line hermes-desktop/no-atom-mirrored-ref -- attribute observer, not an atom mirror
  useEffect(() => {
    if (!topPillMode) {
      if (heldRef.current) {
        heldRef.current = false
        onHoldChangeRef.current?.(false)
      }

      return
    }

    const viewport = scrollRef.current

    if (!viewport) {
      return
    }

    const sync = () => {
      const held =
        viewport.hasAttribute('data-keyboard-pin') || viewport.hasAttribute('data-editing') || selectionInside(viewport)

      if (heldRef.current === held) {
        return
      }

      heldRef.current = held
      onHoldChangeRef.current?.(held)

      if (held) {
        abortRef.current(false)
      }
    }

    const observer = new MutationObserver(sync)
    observer.observe(viewport, { attributes: true, attributeFilter: ['data-keyboard-pin', 'data-editing'] })
    document.addEventListener('selectionchange', sync)
    sync()

    return () => {
      observer.disconnect()
      document.removeEventListener('selectionchange', sync)
    }
  }, [scrollRef, topPillMode])

  useEffect(
    () => () => {
      cancelAnimationFrame(frameRef.current)
      cancelAnimationFrame(measureFrameRef.current)
      measureFrameRef.current = 0
      controllerRef.current.abort()
      clearPromptJumpScrollSuppression(scrollRef.current)
    },
    [scrollRef]
  )
}

function publisherExpand(
  expandWindow: (beforePrepend?: () => void) => void | Promise<boolean>,
  beforePrepend: () => void
) {
  return expandWindow(beforePrepend)
}
