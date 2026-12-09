import { useStore } from '@nanostores/react'
import { computed } from 'nanostores'

import { $touchPointer } from '@/lib/touch-interaction'

import { $widthClass, type WidthClass } from './breakpoints'

/** Presence on `<html>`. CSS and React both read this; neither re-derives the media query. */
export const PORTAL_TOUCH_DRAWER_ATTR = 'data-portal-touch-drawer'

/**
 * Phone drawer chrome: every compact window (the folded layout, any pointer) plus an unfolded
 * coarse-pointer browser host below wide. `$touchPointer` is already browser-host only, so a
 * fine-pointer laptop at 640–1023 and native Electron stay on the desktop rail and floor bar.
 */
export function portalTouchDrawer(width: WidthClass, touch: boolean): boolean {
  return width === 'compact' || (width === 'medium' && touch)
}

export const $portalTouchDrawer = computed([$widthClass, $touchPointer], portalTouchDrawer)

/** main.tsx / portal-boot, before first paint: mirror the predicate onto `<html>`. */
export function installPortalTouchDrawerAttribute(root: HTMLElement = document.documentElement): () => void {
  return $portalTouchDrawer.subscribe(on => {
    root.toggleAttribute(PORTAL_TOUCH_DRAWER_ATTR, on)
  })
}

export function usePortalTouchDrawer(): boolean {
  return useStore($portalTouchDrawer)
}
