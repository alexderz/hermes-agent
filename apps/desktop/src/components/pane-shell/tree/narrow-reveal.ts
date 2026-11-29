import { atom } from 'nanostores'

import { SIDEBAR_COLLAPSE_MEDIA_QUERY } from '@/app/layout-constants'

import { PANE_TOGGLE_REVEAL_EVENT } from '..'

/**
 * Narrow viewport (the app's sidebar-collapse breakpoint): panes whose
 * contribution declares `collapsible: true` leave the grid and become
 * edge overlays (see NarrowOverlays in renderer.tsx).
 */
// Optional-chained + `typeof window` guarded like every other matchMedia call
// site: this module is imported by non-DOM code paths (session actions) whose
// test env has no `window`/`matchMedia` — an unguarded call throws at load.
const narrowQuery = typeof window !== 'undefined' ? window.matchMedia?.(SIDEBAR_COLLAPSE_MEDIA_QUERY) : undefined

export const $narrowViewport = atom(Boolean(narrowQuery?.matches))

narrowQuery?.addEventListener('change', event => $narrowViewport.set(event.matches))

/** An explicit reveal is an opener: on a narrow viewport a collapsible pane
 *  lives in the slide-over drawer, where only the toggle-reveal event pins it
 *  open — fronting the tab in the hidden tree changes nothing on screen. The
 *  caller announces only a pane that actually has a tree slot, so the drawer
 *  never answers with a second reveal (its handler re-reveals a missing pane)
 *  and a second explicit call stays a no-op. A wide viewport stays docked. */
export function requestNarrowReveal(hasSlot: boolean, paneId: string): void {
  if (typeof window !== 'undefined' && hasSlot && $narrowViewport.get()) {
    window.dispatchEvent(new CustomEvent(PANE_TOGGLE_REVEAL_EVENT, { detail: { id: paneId, mode: 'open' } }))
  }
}

/** Toggle a narrow slide-over drawer: open when closed or on a sibling tab,
 *  close when this pane is already pinned open. */
export function requestNarrowToggle(hasSlot: boolean, paneId: string): void {
  if (typeof window !== 'undefined' && hasSlot && $narrowViewport.get()) {
    window.dispatchEvent(new CustomEvent(PANE_TOGGLE_REVEAL_EVENT, { detail: { id: paneId, mode: 'toggle' } }))
  }
}
