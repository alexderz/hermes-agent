// @vitest-environment jsdom
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'

import { afterEach, expect, it, vi } from 'vitest'

import {
  parseUiPreferencesWrite,
  readUiPreferences,
  type UiPreferencesSnapshot,
  type UiPreferencesWrite,
  writeUiPreferences
} from '../../../electron/ui-preferences'

import type { UiPreferencesBridge } from './sync'

// A value a store writes for itself at load (its default, a migration from
// config) is not the user's choice and must never reach the machine's store
// ahead of the client that holds the real one (#145536 review), against the
// real native writer on a real file.
const TRANSLUCENCY = 'hermes.desktop.translucency.v2'
const AUTO_SPEAK = 'hermes.desktop.autoSpeakReplies'
const THEME = 'hermes-desktop-theme-v2'
const KEYBINDS = 'hermes.desktop.keybinds'
const HAPTICS_MUTED = 'hermes.desktop.hapticsMuted'
const COMPOSER_AUTOPREDICT = 'hermes.desktop.composerAutopredict.v1'
const COMPOSER_REPO_BAR = 'hermes.desktop.composerRepoBar.v1'
const EDGE_HOVER = 'hermes.desktop.edgeHoverReveal.v1'

// Every store that writes its value the moment its module evaluates.
const LOAD_WRITERS = [
  () => import('@/store/backdrop'),
  () => import('@/store/completion-sound'),
  () => import('@/store/external-links'),
  () => import('@/store/haptics'),
  () => import('@/store/keybinds'),
  () => import('@/store/profile'),
  () => import('@/store/reasoning-disclosure'),
  () => import('@/store/thread-timeline'),
  () => import('@/store/tool-view')
]

const dirs: string[] = []
const tick = (ms = 400) => new Promise(resolve => setTimeout(resolve, ms))

function storeFile(): string {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'hermes-ui-defaults-'))
  dirs.push(dir)

  return path.join(dir, 'ui-preferences.json')
}

function realBridge(file: string) {
  let changed: ((snapshot: UiPreferencesSnapshot) => void) | null = null
  const writes: UiPreferencesWrite[] = []

  const bridge: UiPreferencesBridge = {
    read: async () => readUiPreferences(file),
    write: payload => {
      writes.push(payload)

      return writeUiPreferences(file, parseUiPreferencesWrite(payload))
    },
    onChanged: callback => {
      changed = callback

      return () => (changed = null)
    }
  }

  return { bridge, push: () => changed?.(readUiPreferences(file)), writes }
}

/** One page load, as boot.ts + main.tsx run it: capture, hydrate, then the app's stores. */
async function load(file: string, app: () => Promise<void>) {
  vi.resetModules()
  const sync = await import('./sync')
  sync.captureOwnPreferences()
  sync.hydrateFromSnapshot(readUiPreferences(file))
  const { bridge, push, writes } = realBridge(file)
  const stop = sync.startUiPreferencesSync(bridge)
  await app()
  await tick()

  return { push, stop, writes }
}

/** One page load in production order: the app's stores evaluate before main.tsx starts the sync. */
async function boot(file: string) {
  vi.resetModules()
  const sync = await import('./sync')
  sync.captureOwnPreferences()
  sync.hydrateFromSnapshot(readUiPreferences(file))

  for (const load of LOAD_WRITERS) {
    await load()
  }

  const stop = sync.startUiPreferencesSync(realBridge(file).bridge)
  await tick()
  stop()
}

/** Native Desktop's localStorage is another origin's: switch to it. */
function becomeNative(values: Record<string, string>) {
  window.localStorage.clear()
  window.sessionStorage.clear()
  Object.entries(values).forEach(([key, value]) => window.localStorage.setItem(key, value))
}

afterEach(() => {
  window.localStorage.clear()
  window.sessionStorage.clear()

  for (const dir of dirs.splice(0)) {
    fs.rmSync(dir, { force: true, recursive: true })
  }
})

it('a fresh browser’s translucency default never replaces native’s custom translucency', async () => {
  const file = storeFile()
  const browser = await load(file, async () => void (await import('@/store/translucency')))
  browser.stop()

  const custom = JSON.stringify({ mode: 'clear', base: { intensity: 61 }, light: {}, dark: {} })
  becomeNative({ [TRANSLUCENCY]: custom })
  const native = await load(file, async () => void (await import('@/store/translucency')))
  native.stop()

  expect(window.localStorage.getItem(TRANSLUCENCY)).toBe(custom)
  expect(readUiPreferences(file).values[TRANSLUCENCY]).toBe(custom)
})

it('a fresh browser’s auto-speak migration never replaces native’s choice, across a browser reload too', async () => {
  const file = storeFile()

  const migrate = async () => {
    const prefs = await import('@/store/voice-prefs')
    prefs.applyAutoSpeakFromConfig({ voice: { auto_tts: false } })
  }

  ;(await load(file, migrate)).stop()
  // The reload finds its migrated value already in localStorage.
  ;(await load(file, migrate)).stop()
  expect(window.localStorage.getItem(AUTO_SPEAK)).toBe('false')

  becomeNative({ [AUTO_SPEAK]: 'true' })
  const native = await load(file, migrate)
  native.stop()

  expect(window.localStorage.getItem(AUTO_SPEAK)).toBe('true')
  expect(readUiPreferences(file).values[AUTO_SPEAK]).toBe('true')
})

it('a migrated auto-speak value stays put here while the store lacks it, and a real choice is shared', async () => {
  const file = storeFile()
  becomeNative({ [THEME]: 'nous' })
  const choose: { autoSpeak?: (enabled: boolean) => Promise<void> } = {}

  const native = await load(file, async () => {
    const prefs = await import('@/store/voice-prefs')
    prefs.applyAutoSpeakFromConfig({ voice: { auto_tts: true } })
    choose.autoSpeak = prefs.setAutoSpeakReplies
  })

  // Another client's change reaches this joined window: nothing it lacks is pruned.
  await writeUiPreferences(file, { values: { [THEME]: 'mono' } })
  native.push()
  await tick()
  expect(window.localStorage.getItem(AUTO_SPEAK)).toBe('true')
  expect(readUiPreferences(file).values).toEqual({ [THEME]: 'mono' })

  await choose.autoSpeak?.(false)
  await tick()
  native.stop()

  expect(readUiPreferences(file).values).toEqual({ [AUTO_SPEAK]: 'false', [THEME]: 'mono' })
})

it('a fresh tab hydrates a preseeded composer autopredict false without writing it back', async () => {
  const file = storeFile()
  await writeUiPreferences(file, { values: { [COMPOSER_AUTOPREDICT]: 'false' } })
  const before = readUiPreferences(file)

  const { stop, writes } = await load(file, async () => {
    const { $composerAutopredict } = await import('@/store/composer-autopredict')
    expect($composerAutopredict.get()).toBe(false)
  })
  stop()

  expect(window.localStorage.getItem(COMPOSER_AUTOPREDICT)).toBe('false')
  expect(writes).toEqual([])
  expect(readUiPreferences(file)).toEqual(before)
})

it('a fresh tab hydrates a preseeded composer repo bar false without writing it back', async () => {
  const file = storeFile()
  await writeUiPreferences(file, { values: { [COMPOSER_REPO_BAR]: 'false' } })
  const before = readUiPreferences(file)

  const { stop, writes } = await load(file, async () => {
    const { $composerRepoBar } = await import('@/store/composer-repo-bar')
    expect($composerRepoBar.get()).toBe(false)
  })
  stop()

  expect(window.localStorage.getItem(COMPOSER_REPO_BAR)).toBe('false')
  expect(writes).toEqual([])
  expect(readUiPreferences(file)).toEqual(before)
})

it('a fresh tab hydrates a preseeded edge-hover reveal true without writing it back', async () => {
  const file = storeFile()
  await writeUiPreferences(file, { values: { [EDGE_HOVER]: 'true' } })
  const before = readUiPreferences(file)

  const { stop, writes } = await load(file, async () => {
    const { $edgeHoverReveal } = await import('@/store/edge-hover-reveal')
    expect($edgeHoverReveal.get()).toBe(true)
  })
  stop()

  expect(window.localStorage.getItem(EDGE_HOVER)).toBe('true')
  expect(writes).toEqual([])
  expect(readUiPreferences(file)).toEqual(before)
})

it('a fresh browser that reloads before native connects never fills the store with its defaults', async () => {
  const file = storeFile()
  await boot(file)
  await boot(file)

  expect(window.localStorage.getItem(KEYBINDS)).toBe('{}')
  expect(readUiPreferences(file).values).toEqual({})

  const keybinds = JSON.stringify({ 'composer.modelPicker': ['mod+shift+k'] })
  becomeNative({ [HAPTICS_MUTED]: 'true', [KEYBINDS]: keybinds })
  await boot(file)

  expect(window.localStorage.getItem(KEYBINDS)).toBe(keybinds)
  expect(window.localStorage.getItem(HAPTICS_MUTED)).toBe('true')
  expect(readUiPreferences(file).values).toEqual({ [HAPTICS_MUTED]: 'true', [KEYBINDS]: keybinds })
})

it('defaults edge-hover reveal off for a fresh browser without writing it to the store', async () => {
  const file = storeFile()

  const { stop, writes } = await load(file, async () => {
    const { $edgeHoverReveal } = await import('@/store/edge-hover-reveal')
    expect($edgeHoverReveal.get()).toBe(false)
  })
  stop()

  expect(window.localStorage.getItem(EDGE_HOVER)).toBeNull()
  expect(writes).toEqual([])
  expect(readUiPreferences(file).values).toEqual({})
})
