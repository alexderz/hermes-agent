import { type RefObject, useLayoutEffect } from 'react'

/** Mirror the chat surface's landing state onto its enclosing `[data-tree-group]` so the artwork
 *  veil can key off a static attribute instead of a runtime `:has()` selector. */
export function useChatLandingTreeAttribute(surfaceRef: RefObject<HTMLDivElement | null>, centered: boolean): void {
  useLayoutEffect(() => {
    const tree = surfaceRef.current?.closest<HTMLElement>('[data-tree-group]')

    if (!tree) {
      return
    }

    if (centered) {
      tree.setAttribute('data-has-chat-landing', '')
    } else {
      tree.removeAttribute('data-has-chat-landing')
    }

    return () => tree.removeAttribute('data-has-chat-landing')
  }, [centered, surfaceRef])
}
