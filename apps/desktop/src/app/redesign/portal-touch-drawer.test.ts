// @vitest-environment jsdom
import { afterEach, describe, expect, it } from 'vitest'

import { $touchPointer } from '@/lib/touch-interaction'

import { $widthClass } from './breakpoints'
import {
  $portalTouchDrawer,
  installPortalTouchDrawerAttribute,
  PORTAL_TOUCH_DRAWER_ATTR,
  portalTouchDrawer
} from './portal-touch-drawer'

afterEach(() => {
  $widthClass.set('wide')
  $touchPointer.set(false)
  document.documentElement.removeAttribute(PORTAL_TOUCH_DRAWER_ATTR)
})

describe('portalTouchDrawer', () => {
  it('is the folded phone layout at every pointer, and unfolded only for a coarse browser pointer', () => {
    expect(portalTouchDrawer('compact', false)).toBe(true)
    expect(portalTouchDrawer('compact', true)).toBe(true)
    expect(portalTouchDrawer('medium', true)).toBe(true)
    expect(portalTouchDrawer('medium', false)).toBe(false)
    expect(portalTouchDrawer('wide', true)).toBe(false)
    expect(portalTouchDrawer('wide', false)).toBe(false)
  })

  it('mirrors the store onto <html> and turns off for a fine-pointer medium window', () => {
    const root = document.createElement('html')
    const stop = installPortalTouchDrawerAttribute(root)

    $widthClass.set('compact')
    expect(root.hasAttribute(PORTAL_TOUCH_DRAWER_ATTR)).toBe(true)
    expect($portalTouchDrawer.get()).toBe(true)

    $widthClass.set('medium')
    $touchPointer.set(false)
    expect(root.hasAttribute(PORTAL_TOUCH_DRAWER_ATTR)).toBe(false)

    $touchPointer.set(true)
    expect(root.hasAttribute(PORTAL_TOUCH_DRAWER_ATTR)).toBe(true)

    $widthClass.set('wide')
    expect(root.hasAttribute(PORTAL_TOUCH_DRAWER_ATTR)).toBe(false)

    stop()
    $widthClass.set('compact')
    expect(root.hasAttribute(PORTAL_TOUCH_DRAWER_ATTR)).toBe(false)
  })
})
