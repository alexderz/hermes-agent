import { useStore } from '@nanostores/react'
import { useCallback } from 'react'

import { $widthClass } from '@/app/redesign/breakpoints'
import { $mobileSidebarUsageTarget } from '@/store/portal-mobile-usage'

/** Slot under the Chats header. Mounted only on compact so desktop never registers a portal target. */
export function PortalSidebarMobileUsage() {
  const compact = useStore($widthClass) === 'compact'
  const setTarget = useCallback((node: HTMLDivElement | null) => {
    $mobileSidebarUsageTarget.set(node)
  }, [])

  if (!compact) {
    return null
  }

  return <div className="portal-sidebar-mobile-usage" data-slot="portal-sidebar-mobile-usage" ref={setTarget} />
}
