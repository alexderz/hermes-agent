import type * as React from 'react'
import { useEffect, useLayoutEffect, useRef } from 'react'

export const SIDEBAR_SCROLL_TOP_STORAGE_KEY = 'hermes.desktop.sidebarScrollTop.v1'

const RESTORE_TOLERANCE_PX = 2
const SETTLE_TIMEOUT_MS = 150
const SCROLL_KEYS = new Set(['ArrowUp', 'ArrowDown', 'PageUp', 'PageDown', 'Home', 'End', ' '])

export interface UseSidebarScrollMemoryOptions {
  contentElement?: HTMLElement | null
  contentKey: number | string
  inProject: boolean
  isLoading: boolean
  isSearching: boolean
  scrollElement: HTMLElement | null
  searchAnchorElement?: HTMLElement | null
  searchAnchorRef?: React.RefObject<HTMLElement | null>
}

interface ScrollMemoryRuntime {
  dirty: boolean
  inProject: boolean
  initialized: boolean
  isLoading: boolean
  isSearching: boolean
  lastPersisted: null | number
  overviewScrollTop: number
  pendingRestore: null | number
  preSearchScrollTop: null | number
  prevInProject: boolean
  prevIsSearching: boolean
  saveRafId: null | number
  scrollElement: HTMLElement | null
  settleTimerId: null | number
}

export function readStoredSidebarScrollTop(): number {
  try {
    const raw = globalThis.localStorage?.getItem(SIDEBAR_SCROLL_TOP_STORAGE_KEY)

    if (raw == null) {
      return 0
    }

    const parsed = Number(raw)

    return Number.isFinite(parsed) && parsed > 0 ? Math.round(parsed) : 0
  } catch {
    return 0
  }
}

export function writeStoredSidebarScrollTop(scrollTop: number): void {
  try {
    const clamped = Number.isFinite(scrollTop) && scrollTop > 0 ? Math.round(scrollTop) : 0
    globalThis.localStorage?.setItem(SIDEBAR_SCROLL_TOP_STORAGE_KEY, String(clamped))
  } catch {
    // Ignore storage quota or access errors.
  }
}

function isEditableTarget(target: EventTarget | null): boolean {
  if (!(target instanceof HTMLElement)) {
    return false
  }

  const tag = target.tagName

  return tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT' || target.isContentEditable
}

function clearSettleTimer(runtime: ScrollMemoryRuntime): void {
  if (runtime.settleTimerId !== null) {
    window.clearTimeout(runtime.settleTimerId)
    runtime.settleTimerId = null
  }
}

function cancelPendingSave(runtime: ScrollMemoryRuntime): void {
  if (runtime.saveRafId !== null) {
    window.cancelAnimationFrame(runtime.saveRafId)
    runtime.saveRafId = null
  }
}

function cancelPendingRestore(runtime: ScrollMemoryRuntime): void {
  runtime.pendingRestore = null
  clearSettleTimer(runtime)
}

function persistOverviewScrollTop(runtime: ScrollMemoryRuntime, scrollTop: number): void {
  const clamped = Number.isFinite(scrollTop) && scrollTop > 0 ? Math.round(scrollTop) : 0
  runtime.overviewScrollTop = clamped
  runtime.dirty = false
  runtime.lastPersisted = clamped
  writeStoredSidebarScrollTop(clamped)
}

function flushCurrentScrollTop(runtime: ScrollMemoryRuntime, readLiveElement: boolean): void {
  cancelPendingSave(runtime)

  if (runtime.isSearching || runtime.inProject || runtime.pendingRestore !== null) {
    return
  }

  const el = runtime.scrollElement

  const top =
    readLiveElement && el && el.isConnected ? Math.max(0, Math.round(el.scrollTop)) : runtime.overviewScrollTop

  if (!runtime.dirty && (runtime.lastPersisted === top || (runtime.lastPersisted === null && top === 0))) {
    return
  }

  persistOverviewScrollTop(runtime, top)
}

function tryApplyRestore(runtime: ScrollMemoryRuntime): void {
  const target = runtime.pendingRestore
  const el = runtime.scrollElement

  if (target === null || !el || runtime.isSearching || runtime.inProject) {
    return
  }

  const maxScroll = Math.max(0, el.scrollHeight - el.clientHeight)
  const nextTop = Math.min(target, maxScroll)

  if (nextTop > 0 || el.scrollTop !== 0) {
    el.scrollTop = nextTop
  }

  if (Math.abs(el.scrollTop - target) <= RESTORE_TOLERANCE_PX) {
    cancelPendingRestore(runtime)
    runtime.overviewScrollTop = Math.max(0, Math.round(el.scrollTop))

    return
  }

  if (runtime.isLoading) {
    clearSettleTimer(runtime)

    return
  }

  clearSettleTimer(runtime)
  runtime.settleTimerId = window.setTimeout(() => {
    runtime.settleTimerId = null

    if (runtime.pendingRestore === null || runtime.isLoading || runtime.isSearching || runtime.inProject) {
      return
    }

    const currentEl = runtime.scrollElement

    if (currentEl) {
      const settledMax = Math.max(0, currentEl.scrollHeight - currentEl.clientHeight)
      currentEl.scrollTop = Math.min(runtime.pendingRestore, settledMax)
      runtime.overviewScrollTop = Math.max(0, Math.round(currentEl.scrollTop))
    }

    runtime.pendingRestore = null
  }, SETTLE_TIMEOUT_MS)
}

export function useSidebarScrollMemory({
  contentElement = null,
  contentKey,
  inProject,
  isLoading,
  isSearching,
  scrollElement,
  searchAnchorElement = null,
  searchAnchorRef
}: UseSidebarScrollMemoryOptions): void {
  const runtimeRef = useRef<ScrollMemoryRuntime>({
    dirty: false,
    inProject: false,
    initialized: false,
    isLoading: false,
    isSearching: false,
    lastPersisted: null,
    overviewScrollTop: 0,
    pendingRestore: null,
    preSearchScrollTop: null,
    prevInProject: false,
    prevIsSearching: false,
    saveRafId: null,
    scrollElement: null,
    settleTimerId: null
  })

  useLayoutEffect(() => {
    const runtime = runtimeRef.current

    if (!runtime.initialized) {
      runtime.initialized = true
      const saved = readStoredSidebarScrollTop()
      runtime.lastPersisted = saved > 0 ? saved : null
      runtime.overviewScrollTop = saved
      runtime.prevInProject = inProject
      runtime.prevIsSearching = isSearching

      if (saved > 0 && !isSearching && !inProject) {
        runtime.pendingRestore = saved
      }
    }

    runtime.scrollElement = scrollElement
    runtime.inProject = inProject
    runtime.isLoading = isLoading
    runtime.isSearching = isSearching

    if (!runtime.prevInProject && inProject) {
      const savedOverview =
        runtime.pendingRestore ??
        (runtime.prevIsSearching ? runtime.preSearchScrollTop : null) ??
        (scrollElement ? Math.max(0, Math.round(scrollElement.scrollTop)) : runtime.overviewScrollTop)

      cancelPendingSave(runtime)
      cancelPendingRestore(runtime)
      runtime.overviewScrollTop = savedOverview

      if (runtime.dirty && !runtime.prevIsSearching) {
        persistOverviewScrollTop(runtime, savedOverview)
      }

      if (scrollElement) {
        scrollElement.scrollTop = 0
      }
    } else if (runtime.prevInProject && !inProject) {
      cancelPendingSave(runtime)

      if (isSearching) {
        runtime.preSearchScrollTop = runtime.overviewScrollTop
      } else if (runtime.overviewScrollTop > 0) {
        runtime.pendingRestore = runtime.overviewScrollTop
      } else if (scrollElement) {
        cancelPendingRestore(runtime)
        scrollElement.scrollTop = 0
      }
    }

    if (!runtime.prevIsSearching && isSearching) {
      const preSearch =
        runtime.pendingRestore ??
        (scrollElement ? Math.max(0, Math.round(scrollElement.scrollTop)) : runtime.overviewScrollTop)

      cancelPendingSave(runtime)
      cancelPendingRestore(runtime)
      runtime.preSearchScrollTop = preSearch

      if (!inProject) {
        runtime.overviewScrollTop = preSearch

        if (runtime.dirty) {
          persistOverviewScrollTop(runtime, preSearch)
        }
      }

      const anchor = searchAnchorRef?.current ?? searchAnchorElement
      anchor?.scrollIntoView?.({ block: 'nearest' })
    } else if (runtime.prevIsSearching && !isSearching) {
      const target = runtime.preSearchScrollTop
      runtime.preSearchScrollTop = null

      if (target !== null) {
        if (inProject) {
          if (scrollElement) {
            const maxScroll = Math.max(0, scrollElement.scrollHeight - scrollElement.clientHeight)
            scrollElement.scrollTop = Math.min(target, maxScroll)
          }
        } else if (target > 0) {
          runtime.pendingRestore = target
        } else if (scrollElement) {
          cancelPendingRestore(runtime)
          scrollElement.scrollTop = 0
        }
      }
    }

    runtime.prevInProject = inProject
    runtime.prevIsSearching = isSearching

    tryApplyRestore(runtime)
  }, [scrollElement, inProject, isLoading, isSearching, contentKey, searchAnchorElement, searchAnchorRef])

  useEffect(() => {
    if (!scrollElement) {
      return
    }

    const runtime = runtimeRef.current
    runtime.scrollElement = scrollElement

    const onScroll = () => {
      if (runtime.isSearching || runtime.inProject || runtime.pendingRestore !== null) {
        return
      }

      runtime.overviewScrollTop = Math.max(0, Math.round(scrollElement.scrollTop))
      runtime.dirty = true

      if (runtime.saveRafId === null) {
        runtime.saveRafId = window.requestAnimationFrame(() => {
          runtime.saveRafId = null
          flushCurrentScrollTop(runtime, true)
        })
      }
    }

    const onUserInteract = () => {
      if (runtime.pendingRestore !== null) {
        cancelPendingRestore(runtime)
      }
    }

    const onKeyDown = (event: KeyboardEvent) => {
      if (runtime.pendingRestore !== null && SCROLL_KEYS.has(event.key) && !isEditableTarget(event.target)) {
        cancelPendingRestore(runtime)
      }
    }

    const onUnload = () => {
      flushCurrentScrollTop(runtime, true)
    }

    scrollElement.addEventListener('scroll', onScroll, { passive: true })
    scrollElement.addEventListener('wheel', onUserInteract, { passive: true })
    scrollElement.addEventListener('touchstart', onUserInteract, { passive: true })
    scrollElement.addEventListener('pointerdown', onUserInteract, { passive: true })
    scrollElement.addEventListener('keydown', onKeyDown)
    window.addEventListener('pagehide', onUnload)
    window.addEventListener('beforeunload', onUnload)

    let observer: null | ResizeObserver = null

    if (typeof ResizeObserver !== 'undefined') {
      observer = new ResizeObserver(() => {
        tryApplyRestore(runtime)
      })
      observer.observe(scrollElement)

      const observedContent = contentElement ?? scrollElement.firstElementChild

      if (observedContent && observedContent !== scrollElement) {
        observer.observe(observedContent)
      }
    }

    return () => {
      flushCurrentScrollTop(runtime, false)
      clearSettleTimer(runtime)
      observer?.disconnect()
      scrollElement.removeEventListener('scroll', onScroll)
      scrollElement.removeEventListener('wheel', onUserInteract)
      scrollElement.removeEventListener('touchstart', onUserInteract)
      scrollElement.removeEventListener('pointerdown', onUserInteract)
      scrollElement.removeEventListener('keydown', onKeyDown)
      window.removeEventListener('pagehide', onUnload)
      window.removeEventListener('beforeunload', onUnload)
    }
  }, [scrollElement, contentElement])
}
