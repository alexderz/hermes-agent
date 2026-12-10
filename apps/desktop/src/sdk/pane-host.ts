import { computed, type ReadableAtom } from 'nanostores'

import { $narrowOverlayPaneIds } from '@/components/pane-shell/narrow-overlay-state'
import { toggleTreePane } from '@/components/pane-shell/tree/pane-toggle'
import { paneChrome } from '@/components/pane-shell/tree/renderer/track-model'
import {
  $narrowViewport,
  $paneVisible,
  adoptContributedPanes,
  isPaneVisible,
  revealTreePane,
  undismissTreePanes
} from '@/components/pane-shell/tree/store'
import { registry } from '@/contrib/registry'
import { isRegisteredToolPanelPane, prepareRegisteredToolPanel } from '@/store/tool-panel-panes'

const paneVisibilityCache = new Map<string, ReadableAtom<boolean>>()

function isToolPanelPane(paneId: string): boolean {
  if (isRegisteredToolPanelPane(paneId)) {
    return true
  }

  const pane = registry.getArea('panes').find(c => c.id === paneId)

  return Boolean(pane && paneChrome(pane).toolPanel)
}

/** Pane visibility and reveal/toggle actions exposed on the plugin SDK `host`. */
export const paneHostActions = {
  /** Reactive on-screen visibility of a contributed pane (docked on wide,
   *  front narrow-overlay sheet on compact/medium viewports). */
  paneVisibility: (paneId: string): ReadableAtom<boolean> => {
    let cached = paneVisibilityCache.get(paneId)

    if (!cached) {
      cached = computed(
        [$paneVisible(paneId), $narrowViewport, $narrowOverlayPaneIds],
        (docked, narrow, overlays) => (narrow ? overlays.values().next().value === paneId : docked)
      )
      paneVisibilityCache.set(paneId, cached)
    }

    return cached
  },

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

    if (!$narrowViewport.get() && isToolPanelPane(id)) {
      prepareRegisteredToolPanel(id)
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

    if (!$narrowViewport.get() && !isPaneVisible(id) && isToolPanelPane(id)) {
      prepareRegisteredToolPanel(id)
    }

    toggleTreePane(id)
  }
}
