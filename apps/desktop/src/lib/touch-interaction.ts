import { atom } from 'nanostores'

import { matchesQuery } from '@/hooks/use-media-query'
import { isBrowserHostedDesktop } from '@/lib/platform'

export const TOUCH_POINTER_QUERY = '(hover: none), (pointer: coarse)'

// One listener shared by every transcript bubble instead of a media-query hook
// per bubble. Guarded like `$narrowViewport`: jsdom and node test envs have no
// `matchMedia`.
const touchPointerQuery = typeof window !== 'undefined' ? window.matchMedia?.(TOUCH_POINTER_QUERY) : undefined

/** The browser-hosted Desktop's touch layout: a coarse-pointer / no-hover surface, the same query
 * the touch CSS keys on. Native Desktop keeps its hover layout on any pointer. */
export const $touchPointer = atom(isBrowserHostedDesktop() && Boolean(touchPointerQuery?.matches))

touchPointerQuery?.addEventListener('change', event => $touchPointer.set(isBrowserHostedDesktop() && event.matches))

/** A soft-keyboard Return edits a multiline message; explicit modified shortcuts stay available. */
export function isTouchNewline(event: Pick<KeyboardEvent, 'key' | 'altKey' | 'ctrlKey' | 'metaKey'>): boolean {
  return $touchPointer.get() && event.key === 'Enter' && !event.altKey && !event.ctrlKey && !event.metaKey
}

const BROWSER_OWNED_TOUCH_TARGET =
  '[data-slot="aui_user-message-root"], [data-slot="aui_assistant-message-root"], [data-slot="aui_assistant-message-content"], [data-slot="aui_system-message-root"], [data-slot="aui_content-refused"], [data-selectable-text="true"], code, pre, input, textarea, [contenteditable]:not([contenteditable="false"]), a[href], img, video, audio'

const EXPLICIT_CONTEXT_MENU_TRIGGER =
  '[data-hermes-context-menu-trigger]:not([data-zone-body]), [data-slot="context-menu-trigger"]:not([data-zone-body])'

const RECENT_TOUCH_MS = 2000

type InputModality = 'mouse' | 'touch'

let lastPointerModality: InputModality | null = null
let lastTouchAt = Number.NEGATIVE_INFINITY
let touchEventActive = false
const activeTouchPointers = new Set<number>()

function markTouch(event: TouchEvent) {
  if (!isBrowserHostedDesktop()) {
    return
  }

  lastPointerModality = 'touch'
  lastTouchAt = Date.now()
  touchEventActive = Boolean(event.touches?.length)
}

function markPointerDown(event: PointerEvent) {
  if (!isBrowserHostedDesktop()) {
    return
  }

  if (event.pointerType === 'touch' || event.pointerType === 'pen') {
    lastPointerModality = 'touch'
    lastTouchAt = Date.now()
    activeTouchPointers.add(event.pointerId ?? 0)
  } else if (event.pointerType === 'mouse') {
    lastPointerModality = 'mouse'
    touchEventActive = false
    activeTouchPointers.clear()
  }
}

function markPointerRelease(event: PointerEvent) {
  if (!isBrowserHostedDesktop()) {
    return
  }

  if (event.pointerType === 'touch' || event.pointerType === 'pen') {
    lastPointerModality = 'touch'
    lastTouchAt = Date.now()
    activeTouchPointers.delete(event.pointerId ?? 0)
  }
}

if (typeof window !== 'undefined') {
  window.addEventListener('touchstart', markTouch, { capture: true, passive: true })
  window.addEventListener('touchend', markTouch, { capture: true, passive: true })
  window.addEventListener('touchcancel', markTouch, { capture: true, passive: true })
  window.addEventListener('pointerdown', markPointerDown, { capture: true, passive: true })
  window.addEventListener('pointerup', markPointerRelease, { capture: true, passive: true })
  window.addEventListener('pointercancel', markPointerRelease, { capture: true, passive: true })
}

/** Clear tracked pointer modality between test cases. */
export function resetTouchInteractionState(): void {
  lastPointerModality = null
  lastTouchAt = Number.NEGATIVE_INFINITY
  touchEventActive = false
  activeTouchPointers.clear()
}

/** Resolve an event target to its element, unwrapping Text and other non-Element nodes. */
export function eventTargetElement(target: EventTarget | null): Element | null {
  if (target instanceof Element) {
    return target
  }

  return target instanceof Node ? target.parentElement : null
}

function getActiveTextSelection(): Selection | null {
  const selection = typeof window !== 'undefined' ? window.getSelection() : null

  return selection && !selection.isCollapsed && selection.toString().trim().length > 0 ? selection : null
}

function isRecentTouchInput(): boolean {
  if (lastPointerModality !== 'touch') {
    return false
  }

  return touchEventActive || activeTouchPointers.size > 0 || Date.now() - lastTouchAt <= RECENT_TOUCH_MS
}

function isTouchContextMenuGesture(): boolean {
  if (lastPointerModality !== 'touch') {
    return false
  }

  // Android's native selection handles run above the DOM, so dragging a handle
  // can finish several seconds after the last touchstart/pointerdown before
  // Chromium dispatches a synthetic contextmenu event. Keep touch ownership for
  // active selections and coarse-pointer surfaces until an actual mouse press.
  return isRecentTouchInput() || Boolean(getActiveTextSelection()) || matchesQuery(TOUCH_POINTER_QUERY)
}

function isTouchSelectionContextMenu(event: Event, element: Element | null): boolean {
  if (event.type !== 'contextmenu' || !getActiveTextSelection()) {
    return false
  }

  // Keep explicit row, tab, and status-bar menus reachable even when text
  // remains selected elsewhere in the transcript.
  return !element?.closest(EXPLICIT_CONTEXT_MENU_TRIGGER)
}

function isPointerDownInsideSelection(event: Event, element: Element | null): boolean {
  if (event.type !== 'pointerdown' || !element) {
    return false
  }

  const selection = getActiveTextSelection()

  if (!selection) {
    return false
  }

  for (let index = 0; index < selection.rangeCount; index += 1) {
    const range = selection.getRangeAt(index)
    const ancestor = eventTargetElement(range.commonAncestorContainer)

    if (ancestor && range.intersectsNode(element) && (ancestor === element || ancestor.contains(element))) {
      return true
    }
  }

  return false
}

/** A browser-host touch on text, editables, links or media: its long-press
 * belongs to the browser/OS (selection, paste, link and media callouts),
 * including the interval before selection handles exist and while adjusting an
 * active selection. */
export function isBrowserOwnedTouch(event: Event): boolean {
  if (!isBrowserHostedDesktop() || !isTouchInteraction(event)) {
    return false
  }

  const element = eventTargetElement(event.target)

  if (element?.closest(BROWSER_OWNED_TOUCH_TARGET)) {
    return true
  }

  return isTouchSelectionContextMenu(event, element) || isPointerDownInsideSelection(event, element)
}

/** Context-menu/double-click events are not PointerEvents in every browser.
 * Prefer actual input evidence, then tracked browser-host touch modality and
 * coarse-pointer capability. Touch handling is the browser-hosted Desktop's:
 * native Desktop treats every pointer, a touchscreen's included, as it always
 * has. */
export function isTouchInteraction(event?: Event): boolean {
  if (!isBrowserHostedDesktop()) {
    return false
  }

  const input = event as
    (Event & { pointerType?: string; sourceCapabilities?: { firesTouchEvents?: boolean } }) | undefined

  if (input?.pointerType === 'touch' || input?.pointerType === 'pen') {
    return true
  }

  if (input?.sourceCapabilities?.firesTouchEvents === true) {
    return true
  }

  if (input?.type === 'contextmenu') {
    if (isTouchContextMenuGesture()) {
      return true
    }

    if (lastPointerModality === 'mouse' || Boolean(input.pointerType)) {
      return false
    }

    // Chromium on Android often dispatches long-press and selection-handle
    // contextmenu events with pointerType === '' and
    // sourceCapabilities.firesTouchEvents === false; fall back to coarse
    // pointer capability instead of treating that flag as mouse proof.
    return matchesQuery(TOUCH_POINTER_QUERY)
  }

  if (input?.pointerType) {
    return false
  }

  if (input?.type === 'dblclick' && isRecentTouchInput()) {
    return true
  }

  if (input?.sourceCapabilities) {
    return false
  }

  return matchesQuery(TOUCH_POINTER_QUERY)
}
