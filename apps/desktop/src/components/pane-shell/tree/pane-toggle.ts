import { findGroupOfPane } from './model'
import { requestNarrowToggle } from './narrow-reveal'
import { $layoutTree, $narrowViewport, adoptContributedPanes, togglePaneVisible, undismissTreePanes } from './store'

/**
 * Explicit user toggle for a contributed pane: on narrow viewports flip the
 * slide-over drawer (open, switch from a sibling, or close when already open);
 * on wide viewports toggle the docked pane via `togglePaneVisible`.
 */
export function toggleTreePane(paneId: string): void {
  if ($narrowViewport.get()) {
    undismissTreePanes([paneId])

    const currentTree = $layoutTree.get()

    if (currentTree && !findGroupOfPane(currentTree, paneId)) {
      adoptContributedPanes()
    }

    const settledTree = $layoutTree.get()

    requestNarrowToggle(Boolean(settledTree && findGroupOfPane(settledTree, paneId)), paneId, true)

    return
  }

  togglePaneVisible(paneId)
}
