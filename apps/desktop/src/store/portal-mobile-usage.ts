import { atom } from 'nanostores'

/**
 * The compact Chats sidebar's usage slot. `PortalSidebar` registers the mounted element while the
 * phone sidebar exists; `PortalStatusBar` portals the live contributed chips into it so the phone
 * never keeps a second status poll or a fixed floor bar.
 */
export const $mobileSidebarUsageTarget = atom<HTMLElement | null>(null)
