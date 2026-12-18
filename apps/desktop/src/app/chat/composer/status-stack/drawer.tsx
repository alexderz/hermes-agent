import './drawer.css'

import { type ReactNode, useCallback } from 'react'

import { FreePlanLimitStrip } from '@/components/free-tier/plan-limit'
import { Button } from '@/components/ui/button'
import { Tip } from '@/components/ui/tooltip'
import { useI18n } from '@/i18n'

interface StatusDrawerContentProps {
  children: ReactNode
  collapsed: boolean
  id: string
}

/** Keep the live sections mounted: hiding the drawer must not reset their disclosures. */
export function StatusDrawerContent({ children, collapsed, id }: StatusDrawerContentProps) {
  return (
    <div
      aria-hidden={collapsed || undefined}
      className="status-drawer"
      data-collapsed={collapsed ? '' : undefined}
      id={id}
      inert={collapsed}
    >
      <div className="status-drawer-clip">
        <div className="status-drawer-content">{children}</div>
      </div>
    </div>
  )
}

/** The session's billing blocker stays actionable even when ordinary status is folded away. */
export function SessionStatusDrawer({ sessionId, ...drawer }: StatusDrawerContentProps & { sessionId: string | null }) {
  return (
    <>
      <StatusDrawerContent {...drawer} />
      <FreePlanLimitStrip sessionId={sessionId} />
    </>
  )
}

/** Flags the enclosing status drawer and composer dock while this subtree is
 *  mounted. Lets CSS key off a static attribute instead of a `:has()` relation
 *  anchored on the composer dock (an ancestor of the editor). */
export function useComposerPresenceFlag(flag: 'data-has-coding-bar' | 'data-has-status-stack') {
  return useCallback(
    (node: HTMLElement | null) => {
      if (!node) {
        return
      }

      const targets = [
        node.closest<HTMLElement>('.status-drawer'),
        node.closest<HTMLElement>('[data-slot="composer-dock"]')
      ].filter((element): element is HTMLElement => element !== null)

      for (const target of targets) {
        target.setAttribute(flag, '')
      }

      return () => {
        for (const target of targets) {
          target.removeAttribute(flag)
        }
      }
    },
    [flag]
  )
}

interface StatusDrawerToggleProps {
  collapsed: boolean
  controls: string
  onToggle: () => void
}

export function StatusDrawerToggle({ collapsed, controls, onToggle }: StatusDrawerToggleProps) {
  const { t } = useI18n()
  const label = collapsed ? t.statusStack.showStack : t.statusStack.hideStack

  return (
    <Tip label={label}>
      <Button
        aria-controls={controls}
        aria-expanded={!collapsed}
        aria-label={label}
        className="status-drawer-toggle absolute -top-2 left-1/2 z-10 -translate-x-1/2"
        data-slot="status-drawer-toggle"
        onClick={onToggle}
        size="grip"
        type="button"
        variant="grip"
      >
        <span aria-hidden className="h-0.75 w-7 rounded-full bg-current" />
      </Button>
    </Tip>
  )
}
