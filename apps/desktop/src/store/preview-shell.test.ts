// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it } from 'vitest'

import { $narrowViewport } from '@/components/pane-shell/tree/store'

import {
  $narrowPreviewSheetBridge,
  $previewHudTucked,
  $previewTheaterPaneId,
  $unfoldedPreviewFullScreen,
  setNarrowPreviewSheetBridge,
  setPreviewHudTucked,
  setPreviewTheaterPaneId,
  setUnfoldedPreviewFullScreen,
  togglePreviewHudTucked,
  togglePreviewTheater,
  toggleUnfoldedPreviewFullScreen
} from './preview-shell'

beforeEach(() => {
  window.localStorage.clear()
  $narrowPreviewSheetBridge.set(null)
  $previewTheaterPaneId.set(null)
  $previewHudTucked.set(false)
  setUnfoldedPreviewFullScreen(false)
  $narrowViewport.set(false)
})

afterEach(() => {
  window.localStorage.clear()
})

describe('preview shell store bridge', () => {
  it('stores and clears the narrow preview sheet bridge', () => {
    const bridge = {
      closeAllTabs: () => undefined,
      closeTab: () => undefined,
      dismiss: () => undefined,
      paneId: 'preview-tile:tab-1',
      selectTab: () => undefined,
      tabs: [{ active: true, closeable: true, id: 'preview-tile:tab-1', title: 'canvas.html' }]
    }

    setNarrowPreviewSheetBridge(bridge)
    expect($narrowPreviewSheetBridge.get()).toBe(bridge)
    setNarrowPreviewSheetBridge(null)
    expect($narrowPreviewSheetBridge.get()).toBeNull()
  })

  it('remembers the unfolded full-screen toggle in localStorage', () => {
    expect($unfoldedPreviewFullScreen.get()).toBe(false)
    toggleUnfoldedPreviewFullScreen()
    expect($unfoldedPreviewFullScreen.get()).toBe(true)
    expect(window.localStorage.getItem('hermes.preview.unfoldedFullScreen')).toBe('1')
    toggleUnfoldedPreviewFullScreen()
    expect(window.localStorage.getItem('hermes.preview.unfoldedFullScreen')).toBe('0')
  })

  it('toggles and clears the desktop theater pane', () => {
    togglePreviewTheater('preview-tile:a')
    expect($previewTheaterPaneId.get()).toBe('preview-tile:a')
    togglePreviewTheater('preview-tile:a')
    expect($previewTheaterPaneId.get()).toBeNull()
    setPreviewTheaterPaneId('preview-tile:b')
    expect($previewTheaterPaneId.get()).toBe('preview-tile:b')
    $narrowViewport.set(true)
    expect($previewTheaterPaneId.get()).toBeNull()
  })

  it('persists the Variant C HUD tuck state', () => {
    setPreviewHudTucked(true)
    expect($previewHudTucked.get()).toBe(true)
    expect(window.localStorage.getItem('hermes.preview.hudTucked')).toBe('1')
    togglePreviewHudTucked()
    expect($previewHudTucked.get()).toBe(false)
  })
})
