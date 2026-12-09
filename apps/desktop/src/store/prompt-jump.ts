import { atom } from 'nanostores'

export type PromptJumpPhase = 'idle' | 'loading'

export type PromptJumpPreviewKind = 'text' | 'attachment' | 'earlier'

export interface PromptJumpEntry {
  phase: PromptJumpPhase
  preview: string
  previewKind: PromptJumpPreviewKind
  targetId: string | null
  visible: boolean
}

export const $promptJumpBySession = atom<Record<string, PromptJumpEntry>>({})

interface PromptJumpPublisher {
  paneVisible: boolean
  sessionId?: string | null
}

function sameEntry(left: PromptJumpEntry, right: PromptJumpEntry): boolean {
  return (
    left.visible === right.visible &&
    left.phase === right.phase &&
    left.targetId === right.targetId &&
    left.preview === right.preview &&
    left.previewKind === right.previewKind
  )
}

export function publishPromptJump(entry: PromptJumpEntry, publisher: PromptJumpPublisher): void {
  if (!publisher.paneVisible || !publisher.sessionId) {
    return
  }

  const current = $promptJumpBySession.get()
  const existing = current[publisher.sessionId]

  if (!entry.visible) {
    if (!existing) {
      return
    }

    const next = { ...current }
    delete next[publisher.sessionId]
    $promptJumpBySession.set(next)

    return
  }

  if (existing && sameEntry(existing, entry)) {
    return
  }

  $promptJumpBySession.set({ ...current, [publisher.sessionId]: entry })
}

export function resetPromptJump(publisher: PromptJumpPublisher): void {
  if (!publisher.paneVisible || !publisher.sessionId) {
    return
  }

  const current = $promptJumpBySession.get()

  if (!current[publisher.sessionId]) {
    return
  }

  const next = { ...current }
  delete next[publisher.sessionId]
  $promptJumpBySession.set(next)
}

const jumpHandlers = new Map<string | null, Set<() => void>>()

export function onPromptJumpRequest(handler: () => void, sessionId: string | null = null) {
  const scoped = jumpHandlers.get(sessionId) ?? new Set<() => void>()

  scoped.add(handler)
  jumpHandlers.set(sessionId, scoped)

  return () => {
    scoped.delete(handler)

    if (scoped.size === 0) {
      jumpHandlers.delete(sessionId)
    }
  }
}

export function requestPromptJump(sessionId: string | null = null) {
  jumpHandlers.get(sessionId)?.forEach(handler => handler())
}

interface PromptJumpScrollGuard {
  clearSuppressFrame: number
  programmaticScrollTop: number | null
  scrollSuppressed: boolean
  suppressToken: number
}

const scrollGuards = new WeakMap<HTMLElement, PromptJumpScrollGuard>()

function scrollGuard(viewport: HTMLElement): PromptJumpScrollGuard {
  const existing = scrollGuards.get(viewport)

  if (existing) {
    return existing
  }

  const created: PromptJumpScrollGuard = {
    clearSuppressFrame: 0,
    programmaticScrollTop: null,
    scrollSuppressed: false,
    suppressToken: 0
  }

  scrollGuards.set(viewport, created)

  return created
}

export function isPromptJumpScrollSuppressed(viewport: HTMLElement): boolean {
  return scrollGuards.get(viewport)?.scrollSuppressed ?? false
}

export function notePromptJumpScroll(viewport: HTMLElement, scrollTop: number): void {
  scrollGuard(viewport).programmaticScrollTop = scrollTop
}

// Chromium can deliver the write's scroll event after the suppress flag
// drops. One later event at that same position is still the write.
export function takePromptJumpScroll(viewport: HTMLElement, scrollTop: number): boolean {
  const guard = scrollGuards.get(viewport)

  if (!guard || guard.programmaticScrollTop === null) {
    return false
  }

  const matches = Math.abs(scrollTop - guard.programmaticScrollTop) <= 0.5
  guard.programmaticScrollTop = null

  return matches
}

export function clearPromptJumpScrollSuppression(viewport: HTMLElement | null): void {
  if (!viewport) {
    return
  }

  const guard = scrollGuards.get(viewport)

  if (!guard) {
    return
  }

  cancelAnimationFrame(guard.clearSuppressFrame)
  guard.clearSuppressFrame = 0
  guard.scrollSuppressed = false
  guard.suppressToken += 1
  guard.programmaticScrollTop = null
}

export function runWithPromptJumpScrollSuppressed(viewport: HTMLElement, fn: () => void): void {
  const guard = scrollGuard(viewport)
  guard.scrollSuppressed = true
  const token = ++guard.suppressToken

  try {
    fn()
  } finally {
    const clear = () => {
      if (token === guard.suppressToken) {
        guard.scrollSuppressed = false
      }
    }

    // The write's own scroll event is synchronous. Clear on the following
    // animation frame so a scroll listener queued from that write still sees
    // the flag. takePromptJumpScroll covers an event that arrives later.
    cancelAnimationFrame(guard.clearSuppressFrame)
    guard.clearSuppressFrame = requestAnimationFrame(clear)
  }
}
