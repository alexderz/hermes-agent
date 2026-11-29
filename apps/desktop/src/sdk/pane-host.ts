import type { ReadableAtom } from 'nanostores'

import { toggleTreePane } from '@/components/pane-shell/tree/pane-toggle'
import {
  $paneVisible,
  adoptContributedPanes,
  revealTreePane,
  undismissTreePanes
} from '@/components/pane-shell/tree/store'

/** Pane visibility and reveal/toggle actions exposed on the plugin SDK `host`. */
export const paneHostActions = {
  /** Reactive on-screen visibility of a contributed pane. */
  paneVisibility: (paneId: string): ReadableAtom<boolean> => $paneVisible(paneId),

  /** Forget a persisted Close for a contributed pane without fronting it. */
  undismissPane: (paneId: string): void => {
    const id = (paneId ?? '').trim()

    if (!id) {
      return
    }

    undismissTreePanes([id])
    adoptContributedPanes()
  },

  /** Reveal a contributed pane and its zone from an explicit user action. */
  revealPane: (paneId: string): void => {
    const id = (paneId ?? '').trim()

    if (!id) {
      return
    }

    revealTreePane(id)
  },

  /** Toggle a contributed pane from an explicit user action (open when hidden,
   *  close when already showing on screen). */
  togglePane: (paneId: string): void => {
    const id = (paneId ?? '').trim()

    if (!id) {
      return
    }

    toggleTreePane(id)
  }
}
