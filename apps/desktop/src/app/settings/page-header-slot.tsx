import { createContext, type ReactNode, useCallback, useContext, useMemo, useRef, useState } from 'react'
import { createPortal } from 'react-dom'

import { usePortalShell } from '@/store/shell-variant'

/** The route frame's page-header actions slot (HADESK-627). The frame owns the H1 — Machines'
 *  "+ Add machine" sits opposite it — while the content that knows what to do lives in the page
 *  below. The frame renders the slot in the header and provides this context around both; a page
 *  mounts its own control with {@link SettingsPageHeaderActions}. */
interface SettingsPageHeaderSlotContextValue {
  node: HTMLElement | null
  setNode: (node: HTMLElement | null) => void
}

const SettingsPageHeaderSlotContext = createContext<SettingsPageHeaderSlotContextValue>({
  node: null,
  setNode: () => undefined
})

export function SettingsPageHeaderActionsHost({ children }: { children: ReactNode }) {
  const [node, setNode] = useState<HTMLElement | null>(null)
  const value = useMemo(() => ({ node, setNode }), [node])

  return <SettingsPageHeaderSlotContext.Provider value={value}>{children}</SettingsPageHeaderSlotContext.Provider>
}

/** The header's empty box, rendered by the frame. `display: contents` keeps the header's own flex
 *  row untouched, so a portalled control lines up exactly as if the frame had drawn it. Classic's
 *  breadcrumb row never gains it. */
export function SettingsPageHeaderSlot() {
  const { setNode } = useContext(SettingsPageHeaderSlotContext)
  const attached = useRef<{ actions: HTMLElement; observer: MutationObserver } | null>(null)
  const attach = useCallback(
    (node: HTMLSpanElement | null) => {
      attached.current?.observer.disconnect()

      if (attached.current) {
        attached.current.actions.removeAttribute('data-actions-empty')
        attached.current = null
      }

      setNode(node)

      if (!node) {
        return
      }

      const actions = node.closest<HTMLElement>('.portal-page-header-actions')

      if (!actions) {
        return
      }

      const sync = () => {
        if (node.childNodes.length === 0) {
          actions.setAttribute('data-actions-empty', '')
        } else {
          actions.removeAttribute('data-actions-empty')
        }
      }

      sync()
      const observer = new MutationObserver(sync)
      observer.observe(node, { childList: true })
      attached.current = { actions, observer }
    },
    [setNode]
  )

  return usePortalShell() ? <span className="contents" ref={attach} /> : null
}

/** A page's own header actions, mounted into the frame's header slot (nothing without the frame). */
export function SettingsPageHeaderActions({ children }: { children: ReactNode }) {
  const { node } = useContext(SettingsPageHeaderSlotContext)

  return node ? createPortal(children, node) : null
}
