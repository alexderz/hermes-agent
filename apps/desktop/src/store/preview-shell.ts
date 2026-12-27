/**
 * Lightweight store bridge shared by the pane shell (narrow sheet + desktop
 * theater) and the preview surfaces. Kept free of React so the shell can read
 * the flags synchronously during layout and tests can drive it directly.
 */

import { atom } from 'nanostores'

import { $narrowViewport } from '@/components/pane-shell/tree/store'

export interface NarrowSheetTabItem {
  /** Pane id, e.g. `preview-tile:...`. */
  id: string
  title: string
  active: boolean
  closeable: boolean
}

export interface NarrowPreviewSheetBridge {
  paneId: string
  tabs: readonly NarrowSheetTabItem[]
  dismiss: () => void
  selectTab: (paneId: string) => void
  closeTab: (paneId: string) => void
  closeAllTabs: () => void
}

export const $narrowPreviewSheetBridge = atom<NarrowPreviewSheetBridge | null>(null)

export function setNarrowPreviewSheetBridge(bridge: NarrowPreviewSheetBridge | null): void {
  $narrowPreviewSheetBridge.set(bridge)
}

const UNFOLDED_FULLSCREEN_KEY = 'hermes.preview.unfoldedFullScreen'
const HUD_TUCKED_KEY = 'hermes.preview.hudTucked'

function readStoredFlag(key: string): boolean {
  try {
    return typeof localStorage !== 'undefined' && localStorage.getItem(key) === '1'
  } catch {
    return false
  }
}

function writeStoredFlag(key: string, value: boolean): void {
  try {
    if (typeof localStorage !== 'undefined') {
      localStorage.setItem(key, value ? '1' : '0')
    }
  } catch {
    // Storage can be unavailable (private mode, restricted embed); the in-memory atom still holds.
  }
}

/** Unfolded touch foldable (640–1023 px): `true` asks the narrow preview sheet for `100vw`. */
export const $unfoldedPreviewFullScreen = atom<boolean>(readStoredFlag(UNFOLDED_FULLSCREEN_KEY))
/** Alias named by the contract. */
export const $previewUnfoldedFullScreen = $unfoldedPreviewFullScreen

export function setUnfoldedPreviewFullScreen(value: boolean): void {
  $unfoldedPreviewFullScreen.set(value)
  writeStoredFlag(UNFOLDED_FULLSCREEN_KEY, value)
}

export function toggleUnfoldedPreviewFullScreen(): void {
  setUnfoldedPreviewFullScreen(!$unfoldedPreviewFullScreen.get())
}

/** Desktop (>= 1024 px) inline / keep-alive preview theater pane, or null when docked. */
export const $previewTheaterPaneId = atom<string | null>(null)

export function setPreviewTheaterPaneId(paneId: string | null): void {
  $previewTheaterPaneId.set(paneId)
}

export function clearPreviewTheater(): void {
  $previewTheaterPaneId.set(null)
}

export function togglePreviewTheater(paneId: string): void {
  $previewTheaterPaneId.set($previewTheaterPaneId.get() === paneId ? null : paneId)
}

/** Variant C floating HUD pill state on narrow preview sheets. */
export const $previewHudTucked = atom<boolean>(readStoredFlag(HUD_TUCKED_KEY))

export function setPreviewHudTucked(value: boolean): void {
  $previewHudTucked.set(value)
  writeStoredFlag(HUD_TUCKED_KEY, value)
}

export function togglePreviewHudTucked(): void {
  setPreviewHudTucked(!$previewHudTucked.get())
}

// Crossing below 1024 px (entering narrow mode) must never leave a fixed
// desktop Theater stage behind the narrow sheet.
$narrowViewport.listen(narrow => {
  if (narrow && $previewTheaterPaneId.get() !== null) {
    $previewTheaterPaneId.set(null)
  }
})
