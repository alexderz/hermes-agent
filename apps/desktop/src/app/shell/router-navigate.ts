import { isChatHistoryRoute, routePathname } from '@/app/routes'
import { shouldReplaceChatHistory } from '@/app/shell/chat-history'

/**
 * Navigate the mounted HashRouter from outside React (plugin SDK, update overlay).
 *
 * `window.location.hash` and `window.location.replace('#…')` fire `popstate` in
 * Chrome. HashRouter's only listener is `popstate`, so it classifies that write
 * as `POP`. The back-swipe guard then restores the chat already on screen and
 * the open never lands. `history.pushState` / `replaceState` do not fire
 * `popstate`; the router's own `navigate` dispatches `PUSH` / `REPLACE`.
 */

export type AppNavigate = (to: string, options?: { replace?: boolean }) => void

let registered: AppNavigate | null = null

/** Path of an in-app hash write that Chrome will report as POP. */
let explicitHashTarget: string | null = null

export function registerAppNavigate(navigate: AppNavigate): () => void {
  const previous = registered
  registered = navigate

  return () => {
    if (registered === navigate) {
      registered = previous
    }
  }
}

function normalizeAppPath(to: string): string {
  return to.startsWith('#') ? to.slice(1) : to
}

export function noteExplicitHashNavigation(to: string): void {
  explicitHashTarget = normalizeAppPath(to)
}

export function clearExplicitHashNavigation(): void {
  explicitHashTarget = null
}

/**
 * True when this POP is the Chrome echo of an in-app hash write, not a back
 * swipe. Consumes the mark either way so a later real swipe is not exempted.
 */
export function takeExplicitHashNavigation(pathname: string, search = ''): boolean {
  const target = explicitHashTarget
  explicitHashTarget = null

  if (!target) {
    return false
  }

  const landed = `${pathname}${search}`

  return target === landed || routePathname(target) === routePathname(pathname)
}

/**
 * Navigate to an in-app path. Browser hosts replace chat targets so a back
 * swipe cannot reopen a previous chat. Uses the registered router navigate
 * when HashRouter has mounted; otherwise writes the hash and marks the target
 * so the resulting POP is not undone.
 */
export function navigateAppHash(to: string, options?: { replace?: boolean }): void {
  const path = normalizeAppPath(to)
  const replace = Boolean(options?.replace) || (shouldReplaceChatHistory() && isChatHistoryRoute(path))

  if (registered) {
    clearExplicitHashNavigation()

    if (replace) {
      registered(path, { replace: true })
    } else {
      registered(path)
    }

    return
  }

  noteExplicitHashNavigation(path)
  const hash = `#${path}`

  if (replace) {
    window.location.replace(hash)
  } else {
    window.location.hash = hash
  }
}

/** Test isolation. Production callers unregister via the register return. */
export function _resetAppNavigateForTests(): void {
  registered = null
  explicitHashTarget = null
}
