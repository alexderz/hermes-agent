import { useCallback } from 'react'

import { usePortalTouchDrawer } from '@/app/redesign/portal-touch-drawer'
import { $mobileSidebarUsageTarget } from '@/store/portal-mobile-usage'

/** Slot under the Chats header. Mounted only while the phone drawer is the layout, so a fine-pointer
 *  desktop never registers a portal target. */
export function PortalSidebarMobileUsage() {
  const touchDrawer = usePortalTouchDrawer()
  const setTarget = useCallback((node: HTMLDivElement | null) => {
    $mobileSidebarUsageTarget.set(node)
  }, [])

  if (!touchDrawer) {
    return null
  }

  return <div className="portal-sidebar-mobile-usage" data-slot="portal-sidebar-mobile-usage" ref={setTarget} />
}
