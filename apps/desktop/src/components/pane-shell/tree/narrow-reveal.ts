import { PANE_TOGGLE_REVEAL_EVENT } from '..'

/** An explicit reveal is an opener: on a narrow viewport a collapsible pane
 *  lives in the slide-over drawer, where only the toggle-reveal event pins it
 *  open — fronting the tab in the hidden tree changes nothing on screen. The
 *  caller announces only a pane that actually has a tree slot, so the drawer
 *  never answers with a second reveal (its handler re-reveals a missing pane)
 *  and a second explicit call stays a no-op. A wide viewport stays docked. */
export function requestNarrowReveal(hasSlot: boolean, paneId: string, isNarrow: boolean): void {
  if (typeof window !== 'undefined' && hasSlot && isNarrow) {
    window.dispatchEvent(new CustomEvent(PANE_TOGGLE_REVEAL_EVENT, { detail: { id: paneId, mode: 'open' } }))
  }
}

/** Toggle a narrow slide-over drawer: open when closed or on a sibling tab,
 *  close when this pane is already pinned open. */
export function requestNarrowToggle(hasSlot: boolean, paneId: string, isNarrow: boolean): void {
  if (typeof window !== 'undefined' && hasSlot && isNarrow) {
    window.dispatchEvent(new CustomEvent(PANE_TOGGLE_REVEAL_EVENT, { detail: { id: paneId, mode: 'toggle' } }))
  }
}
