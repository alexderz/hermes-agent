/**
 * Whether resting the pointer on a window edge reveals a hidden pane.
 *
 * Off by default: a collapsed sidebar / files pane stays closed until an explicit control
 * (⌘B / ⌘G, the titlebar toggle) opens it, so crossing the window edge on the way to another app
 * does not yank a pane over the chat. Settings → Appearance can opt back into edge-hover reveal.
 */

import { Codecs, persistentAtom } from '@/lib/persisted'

const KEY = 'hermes.desktop.edgeHoverReveal.v1'

export const $edgeHoverReveal = persistentAtom(KEY, false, Codecs.bool)

export function setEdgeHoverReveal(enabled: boolean): void {
  $edgeHoverReveal.set(enabled)
}
