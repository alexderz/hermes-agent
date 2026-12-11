/**
 * Android back swipe on the touch webapp closes the top dismissible layer
 * in place, instead of leaving the chat or the installed app.
 *
 * One same-URL history sentinel is pushed only when the first layer opens.
 * Popping it dismisses the top layer only when the URL is still that
 * sentinel's URL. A popstate whose URL changed (Chrome reports
 * location.hash and location.replace as popstate) is left for the router.
 *
 * A replace that overwrites the sentinel (the chats drawer switching chats)
 * is collapsed onto the entry under it, so the previous chat is not left
 * underneath. That back is scheduled on a microtask: a push in the same
 * turn cancels it and commits immediately, so HashRouter and the address
 * bar stay together. A missing popstate cannot wedge later navigations.
 * Backing onto a stale sentinel steps backward; forwarding onto it steps
 * forward, so the sentinel is not a wall.
 *
 * Active only for a touch pointer on the browser host. Electron and a
 * fine-pointer browser never push or intercept.
 */
import { $shellSheet, closeShellSheet } from '@/app/shell/shell-sheet'
import { togglePaneReveal } from '@/components/pane-shell'
import { $narrowOverlayPaneIds } from '@/components/pane-shell/narrow-overlay-state'
import { isBrowserHostedDesktop } from '@/lib/platform'
import { $touchPointer } from '@/lib/touch-interaction'

export const HERMES_DISMISS_LAYER = '__hermesDismissLayer'

const RADIX_DISMISSIBLE = [
  '[data-radix-popper-content-wrapper]',
  '[role="menu"][data-state="open"]',
  '[role="dialog"][data-state="open"]',
  '[data-slot="dropdown-menu-content"][data-state="open"]',
  '[data-slot="popover-content"][data-state="open"]',
  '[data-slot="dialog-content"][data-state="open"]'
].join(',')

/** Long enough for a real traversal, short enough that a missing popstate cannot stick. */
const COLLAPSE_WATCHDOG_MS = 180

type HistoryMethod = History['pushState']
type HistoryKey = 'pushState' | 'replaceState'

interface HistoryPatch {
  previous: PropertyDescriptor | undefined
  patched: HistoryMethod
  retired: boolean
}

interface PendingCollapse {
  generation: number
  state: unknown
  url: string
}

interface PushedEntry {
  state: unknown
  url: string
}

let installed = false
let armed = false
let settling = false
let ignorePop = 0
let unwindHref: string | null = null
let syncScheduled = false
let unwindGeneration = 0
let rearmGeneration = 0
let observer: MutationObserver | null = null
let stopInstall: (() => void) | null = null
let sentinelHref: string | null = null
let unwinding = false
let collapsing = false
let collapseGeneration = 0
let collapseOntoHref: string | null = null
let pendingCollapse: PendingCollapse | null = null
let collapseBackCalled = false
let collapseTimer: ReturnType<typeof setTimeout> | null = null
let collapseRestore: PushedEntry | null = null
let forwardPastSentinel = false
let lastNonSentinelUrl: string | null = null
let lastNonSentinelIdx: number | null = null
let historyPatches: null | Record<HistoryKey, HistoryPatch> = null
let nativePushState: HistoryMethod | null = null
let nativeReplaceState: HistoryMethod | null = null

function touchBackActive(): boolean {
  return isBrowserHostedDesktop() && $touchPointer.get()
}

function isSentinelState(state: unknown): boolean {
  return Boolean(
    state && typeof state === 'object' && (state as Record<string, unknown>)[HERMES_DISMISS_LAYER] === true
  )
}

function withSentinelFlag(state: unknown): Record<string, unknown> {
  if (state && typeof state === 'object') {
    return { ...(state as Record<string, unknown>), [HERMES_DISMISS_LAYER]: true }
  }

  return { [HERMES_DISMISS_LAYER]: true }
}

function historyIndex(state: unknown): number | null {
  if (!state || typeof state !== 'object') {
    return null
  }

  const idx = (state as Record<string, unknown>).idx

  return typeof idx === 'number' ? idx : null
}

function rememberNonSentinel(): void {
  if (isSentinelState(window.history.state)) {
    return
  }

  lastNonSentinelUrl = window.location.href
  lastNonSentinelIdx = historyIndex(window.history.state)
}

function radixOpen(): boolean {
  return document.querySelector(RADIX_DISMISSIBLE) !== null
}

function narrowOverlayOpen(): boolean {
  return $narrowOverlayPaneIds.get().size > 0 || document.querySelector('[data-narrow-overlay]') !== null
}

function anyDismissibleOpen(): boolean {
  return radixOpen() || narrowOverlayOpen() || $shellSheet.get() !== null
}

function callNative(method: HistoryKey, state: unknown, title: string, url?: string | URL | null): void {
  const fn = method === 'pushState' ? nativePushState : nativeReplaceState

  if (!fn) {
    window.history[method](state, title, url)

    return
  }

  fn.call(window.history, state, title, url)
}

function clearCollapseTimer(): void {
  if (collapseTimer !== null) {
    clearTimeout(collapseTimer)
    collapseTimer = null
  }
}

function armCollapseWatchdog(): void {
  clearCollapseTimer()
  const generation = collapseGeneration

  collapseTimer = setTimeout(() => {
    collapseTimer = null

    if (!collapsing || generation !== collapseGeneration) {
      return
    }

    // history.back() never produced a popstate. Drop the in-flight flag so
    // later navigations are not swallowed. The entry already committed stays.
    collapseRestore = null
    abandonCollapse()
    scheduleSync()
  }, COLLAPSE_WATCHDOG_MS)
}

function finishCollapse(): void {
  const pending = pendingCollapse
  pendingCollapse = null
  collapseOntoHref = null
  collapsing = false
  collapseBackCalled = false
  collapseRestore = null
  clearCollapseTimer()

  if (!pending || pending.generation !== collapseGeneration) {
    syncHistoryPatch()
    scheduleSync()

    return
  }

  callNative('replaceState', pending.state, '', pending.url)
  rememberNonSentinel()
  syncHistoryPatch()
  scheduleSync()
}

function abandonCollapse(): void {
  collapseGeneration += 1
  pendingCollapse = null
  collapseOntoHref = null
  collapsing = false
  collapseBackCalled = false
  collapseRestore = null
  clearCollapseTimer()
  syncHistoryPatch()
}

function cancelScheduledCollapse(): void {
  collapseGeneration += 1
  pendingCollapse = null
  collapseOntoHref = null
  collapsing = false
  collapseBackCalled = false
  collapseRestore = null
  clearCollapseTimer()
}

function beginCollapse(state: unknown, url: string, ontoHref: string): void {
  const generation = ++collapseGeneration
  pendingCollapse = { generation, state, url }
  collapseOntoHref = ontoHref
  collapsing = true
  collapseBackCalled = false
  collapseRestore = null
  armed = false
  sentinelHref = null
  clearCollapseTimer()

  // Defer the traversal so a pushState in this same turn can cancel it
  // before history.back() runs. Calling back() here would desync HashRouter,
  // which commits from the navigate() that is still on the stack.
  queueMicrotask(() => {
    if (!installed || !collapsing || generation !== collapseGeneration || collapseBackCalled) {
      return
    }

    collapseBackCalled = true
    armCollapseWatchdog()
    window.history.back()
  })
}

function onPushState(state: unknown, title: string, url: string | URL | null | undefined, native: HistoryMethod): void {
  // Collapse is only scheduled. A same-turn push must commit now and cancel
  // the back, or HashRouter's listener reads a URL this push never wrote.
  if (collapsing && !collapseBackCalled) {
    cancelScheduledCollapse()
    native.call(window.history, state, title, url)
    rememberNonSentinel()
    scheduleSync()

    return
  }

  // history.back() is already in flight. Apply the push immediately so
  // location, history.state, and HashRouter stay together. If that back's
  // popstate still arrives and pops this entry off, restore it.
  if (collapsing && collapseBackCalled) {
    native.call(window.history, state, title, url)
    collapseRestore = { state: window.history.state, url: window.location.href }
    rememberNonSentinel()

    return
  }

  native.call(window.history, state, title, url)
  rememberNonSentinel()
}

function onReplaceState(
  state: unknown,
  title: string,
  url: string | URL | null | undefined,
  native: HistoryMethod
): void {
  if (collapsing && pendingCollapse) {
    native.call(window.history, state, title, url)

    if (collapseRestore) {
      collapseRestore = { state: window.history.state, url: window.location.href }

      return
    }

    pendingCollapse = { ...pendingCollapse, state: window.history.state, url: window.location.href }

    return
  }

  const wasSentinel = isSentinelState(window.history.state)
  const before = window.location.href
  native.call(window.history, state, title, url)

  if (wasSentinel && window.location.href === before) {
    if (!isSentinelState(window.history.state)) {
      native.call(window.history, withSentinelFlag(window.history.state), '', window.location.href)
    }

    return
  }

  if (!wasSentinel || window.location.href === before || !touchBackActive()) {
    rememberNonSentinel()

    return
  }

  // The replace landed on the sentinel slot. Back onto the entry under it
  // and write this state there, so the previous chat is not left underneath.
  beginCollapse(window.history.state, window.location.href, before)
}

function patchHistory(key: HistoryKey): HistoryPatch {
  const previous = Object.getOwnPropertyDescriptor(window.history, key)
  const native = window.history[key]

  if (key === 'pushState') {
    nativePushState = native
  } else {
    nativeReplaceState = native
  }

  // Close over this object. restoreHistoryPatch nulls the table, so a lookup
  // through historyPatches would miss the retired flag and a later wrapper
  // would keep invoking this one.
  const patched: HistoryMethod = function (this: History, state, title, url) {
    if (patchEntry.retired) {
      native.apply(this, [state, title, url])

      return
    }

    if (key === 'pushState') {
      onPushState(state, title, url, native)
    } else {
      onReplaceState(state, title, url, native)
    }
  }

  const patchEntry: HistoryPatch = { patched, previous, retired: false }
  Object.defineProperty(window.history, key, { configurable: true, value: patched, writable: true })

  return patchEntry
}

function restoreHistoryMethod(key: HistoryKey): void {
  const historyPatch = historyPatches?.[key]

  if (!historyPatch) {
    return
  }

  historyPatch.retired = true

  if (window.history[key] !== historyPatch.patched) {
    return
  }

  if (historyPatch.previous) {
    Object.defineProperty(window.history, key, historyPatch.previous)
  } else {
    delete (window.history as unknown as Record<string, unknown>)[key]
  }
}

function installHistoryPatch(): void {
  if (
    historyPatches &&
    !historyPatches.pushState.retired &&
    !historyPatches.replaceState.retired &&
    window.history.pushState === historyPatches.pushState.patched &&
    window.history.replaceState === historyPatches.replaceState.patched
  ) {
    return
  }

  historyPatches = { pushState: patchHistory('pushState'), replaceState: patchHistory('replaceState') }
}

function restoreHistoryPatch(): void {
  if (!historyPatches) {
    return
  }

  restoreHistoryMethod('pushState')
  restoreHistoryMethod('replaceState')
  historyPatches = null
}

function syncHistoryPatch(): void {
  if (!installed) {
    return
  }

  if (touchBackActive() || collapsing) {
    installHistoryPatch()

    return
  }

  restoreHistoryPatch()
}

function pushSentinel(): void {
  const current = window.history.state
  const next = withSentinelFlag(current)

  sentinelHref = window.location.href
  window.history.pushState(next, '', window.location.href)
  armed = true
}

function unwindSentinel(): void {
  if (!isSentinelState(window.history.state)) {
    armed = false
    sentinelHref = null

    return
  }

  if (unwinding) {
    return
  }

  unwinding = true
  ignorePop += 1
  unwindHref = window.location.href
  armed = false
  sentinelHref = null
  window.history.back()
}

function stepForwardPastSentinel(event: PopStateEvent): void {
  if (forwardPastSentinel || unwinding) {
    return
  }

  event.stopImmediatePropagation()
  forwardPastSentinel = true
  const beforeHref = window.location.href
  const beforeState = window.history.state
  window.history.forward()

  // No entry past the sentinel. Forward was a no-op; do not loop.
  if (window.location.href === beforeHref && window.history.state === beforeState) {
    forwardPastSentinel = false
  }
}

function skipUnarmedSentinel(event: PopStateEvent): void {
  if (!touchBackActive()) {
    return
  }

  if (anyDismissibleOpen()) {
    armed = true
    sentinelHref = window.location.href

    return
  }

  const sentinelIdx = historyIndex(window.history.state)
  const fromHigherIdx = lastNonSentinelIdx !== null && sentinelIdx !== null && lastNonSentinelIdx > sentinelIdx
  const fromDifferentUrl = lastNonSentinelUrl !== null && lastNonSentinelUrl !== window.location.href

  // Back from a later entry (Settings) onto the sentinel. Step backward.
  if (fromDifferentUrl || fromHigherIdx) {
    unwindSentinel()

    return
  }

  const fromUnderlying =
    lastNonSentinelUrl !== null &&
    lastNonSentinelUrl === window.location.href &&
    lastNonSentinelIdx !== null &&
    sentinelIdx !== null &&
    lastNonSentinelIdx <= sentinelIdx

  // Forward from the entry under the sentinel. Glide past it.
  if (fromUnderlying) {
    stepForwardPastSentinel(event)

    return
  }

  unwindSentinel()
}

function onCollapsePop(event: PopStateEvent): void {
  clearCollapseTimer()

  if (collapseRestore) {
    const restore = collapseRestore
    const poppedOff = window.location.href !== restore.url
    collapseRestore = null
    collapseBackCalled = false

    if (poppedOff) {
      event.stopImmediatePropagation()
      callNative('pushState', restore.state, '', restore.url)
    }

    collapseGeneration += 1
    pendingCollapse = null
    collapseOntoHref = null
    collapsing = false
    rememberNonSentinel()
    syncHistoryPatch()
    scheduleSync()

    return
  }

  if (
    pendingCollapse &&
    pendingCollapse.generation === collapseGeneration &&
    collapseOntoHref !== null &&
    window.location.href === collapseOntoHref
  ) {
    event.stopImmediatePropagation()
    finishCollapse()

    return
  }

  abandonCollapse()
}

function dispatchEscape(): boolean {
  const event = new KeyboardEvent('keydown', {
    bubbles: true,
    cancelable: true,
    code: 'Escape',
    key: 'Escape'
  })

  document.dispatchEvent(event)

  return event.defaultPrevented
}

function dismissNarrowOverlay(): void {
  // Questions detail listens on window capture and stopPropagation, so one
  // Escape backs out of the detail and must not also close the drawer. Stop
  // the bubble after that so a higher shell-sheet Escape layer cannot steal
  // the overlay's turn when the detail did not consume it.
  const stopBubble = (event: Event) => {
    event.stopPropagation()
  }

  document.addEventListener('keydown', stopBubble)
  const consumed = dispatchEscape()
  document.removeEventListener('keydown', stopBubble)

  if (consumed) {
    return
  }

  const [id] = $narrowOverlayPaneIds.get()

  if (id) {
    togglePaneReveal(id, 'close')
  }
}

function dismissTopLayer(): void {
  if (radixOpen()) {
    dispatchEscape()

    return
  }

  if (narrowOverlayOpen()) {
    dismissNarrowOverlay()

    return
  }

  if ($shellSheet.get() !== null) {
    closeShellSheet()
  }
}

function scheduleUnwind(): void {
  const href = window.location.href
  const generation = ++unwindGeneration

  queueMicrotask(() => {
    requestAnimationFrame(() => {
      if (!installed || generation !== unwindGeneration || settling || collapsing) {
        return
      }

      if (!touchBackActive() || anyDismissibleOpen() || window.location.href !== href) {
        armed = isSentinelState(window.history.state)

        if (armed) {
          sentinelHref = window.location.href
        }

        return
      }

      if (!isSentinelState(window.history.state)) {
        armed = false
        sentinelHref = null

        return
      }

      unwindSentinel()
    })
  })
}

function scheduleRearm(): void {
  const href = window.location.href
  const generation = ++rearmGeneration

  requestAnimationFrame(() => {
    if (!installed || generation !== rearmGeneration || collapsing) {
      return
    }

    settling = false

    if (!touchBackActive() || window.location.href !== href || !anyDismissibleOpen()) {
      return
    }

    if (isSentinelState(window.history.state)) {
      armed = true
      sentinelHref = window.location.href

      return
    }

    pushSentinel()
  })
}

function sync(): void {
  if (!installed || settling || collapsing) {
    return
  }

  if (!touchBackActive()) {
    if (isSentinelState(window.history.state)) {
      unwindSentinel()
    } else {
      armed = false
      sentinelHref = null
    }

    return
  }

  const open = anyDismissibleOpen()
  const onSentinel = isSentinelState(window.history.state)

  if (armed && !onSentinel) {
    armed = false
    sentinelHref = null
  }

  if (open && !onSentinel) {
    pushSentinel()

    return
  }

  if (!open && onSentinel) {
    scheduleUnwind()
  }
}

function scheduleSync(): void {
  syncHistoryPatch()

  if (!installed || syncScheduled) {
    return
  }

  if (!touchBackActive() && !armed && ignorePop === 0 && !isSentinelState(window.history.state) && !collapsing) {
    return
  }

  syncScheduled = true
  queueMicrotask(() => {
    syncScheduled = false

    if (installed) {
      sync()
    }
  })
}

function onPopState(event: PopStateEvent): void {
  // The forward hop's popstate must reach the router. Do not treat it as
  // another landing on the sentinel, or Forward loops.
  if (forwardPastSentinel) {
    forwardPastSentinel = false

    if (!isSentinelState(window.history.state)) {
      rememberNonSentinel()
    }

    return
  }

  if (!installed && ignorePop === 0 && !collapsing) {
    return
  }

  if (ignorePop > 0) {
    ignorePop -= 1

    if (ignorePop === 0) {
      unwinding = false
    }

    const sameUrl = unwindHref !== null && window.location.href === unwindHref
    unwindHref = null

    if (!isSentinelState(window.history.state)) {
      rememberNonSentinel()
    }

    if (sameUrl) {
      event.stopImmediatePropagation()
    }

    return
  }

  if (collapsing) {
    onCollapsePop(event)

    return
  }

  // Back from a real entry (Settings) onto a sentinel the layer already left
  // steps backward. Forward from the entry under that sentinel steps forward.
  // Do not wait for a DOM mutation to notice either one.
  if (isSentinelState(window.history.state)) {
    skipUnarmedSentinel(event)

    return
  }

  rememberNonSentinel()

  if (!touchBackActive() || !armed) {
    return
  }

  // Same-URL sentinel pop only. A changed URL is an in-app navigation Chrome
  // reported as popstate; swallowing it desyncs HashRouter from the address bar.
  if (sentinelHref === null || window.location.href !== sentinelHref) {
    armed = false
    sentinelHref = null

    return
  }

  event.stopImmediatePropagation()
  settling = true
  armed = false
  sentinelHref = null
  dismissTopLayer()
  scheduleRearm()
}

/** Install the touch-browser back-swipe dismisser. Idempotent; the return uninstalls it. */
export function installTouchBackDismiss(): () => void {
  if (stopInstall) {
    return stopInstall
  }

  installed = true
  window.addEventListener('popstate', onPopState, true)
  observer = new MutationObserver(() => scheduleSync())
  observer.observe(document.documentElement, {
    attributeFilter: ['data-state', 'role', 'data-slot'],
    attributes: true,
    childList: true,
    subtree: true
  })

  const unlistenSheet = $shellSheet.listen(scheduleSync)
  const unlistenOverlay = $narrowOverlayPaneIds.listen(scheduleSync)
  const unlistenTouch = $touchPointer.listen(scheduleSync)

  stopInstall = () => {
    installed = false
    armed = false
    settling = false
    ignorePop = 0
    unwindHref = null
    syncScheduled = false
    unwindGeneration += 1
    rearmGeneration += 1
    sentinelHref = null
    unwinding = false
    collapsing = false
    collapseGeneration += 1
    collapseOntoHref = null
    pendingCollapse = null
    collapseBackCalled = false
    collapseRestore = null
    forwardPastSentinel = false
    lastNonSentinelUrl = null
    lastNonSentinelIdx = null
    clearCollapseTimer()
    restoreHistoryPatch()
    window.removeEventListener('popstate', onPopState, true)
    observer?.disconnect()
    observer = null
    unlistenSheet()
    unlistenOverlay()
    unlistenTouch()
    stopInstall = null
  }

  syncHistoryPatch()

  return stopInstall
}
