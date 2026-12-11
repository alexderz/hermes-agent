// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from 'vitest'

import { isSharedPreferenceKey } from '@/lib/ui-preferences/keys'

const STORAGE_KEY = 'hermes.desktop.chatVisualIdentity'

async function loadFreshStore() {
  vi.resetModules()

  return import('@/store/chat-visual-identity')
}

afterEach(() => {
  localStorage.removeItem(STORAGE_KEY)
})

describe('chat visual identity store', () => {
  it('defaults to bold when nothing is stored and registers as a shared preference key', async () => {
    localStorage.removeItem(STORAGE_KEY)
    const { $chatVisualIdentity, CHAT_VISUAL_IDENTITY_STORAGE_KEY } = await loadFreshStore()

    expect(CHAT_VISUAL_IDENTITY_STORAGE_KEY).toBe(STORAGE_KEY)
    expect($chatVisualIdentity.get()).toBe('bold')
    expect(isSharedPreferenceKey(STORAGE_KEY)).toBe(true)
  })

  it('persists off, subtle, bold, and vivid choices', async () => {
    const { $chatVisualIdentity, setChatVisualIdentityStrength } = await loadFreshStore()

    for (const strength of ['off', 'subtle', 'vivid', 'bold'] as const) {
      setChatVisualIdentityStrength(strength)
      expect($chatVisualIdentity.get()).toBe(strength)
      expect(localStorage.getItem(STORAGE_KEY)).toBe(strength)
    }
  })

  it('recovers safely to bold when storage contains an invalid value', async () => {
    for (const bad of ['', 'neon', '{"bad":true}', 'BOLD']) {
      localStorage.setItem(STORAGE_KEY, bad)
      const { $chatVisualIdentity } = await loadFreshStore()

      expect($chatVisualIdentity.get()).toBe('bold')
    }
  })

  it('restores a valid persisted value across reloads', async () => {
    localStorage.setItem(STORAGE_KEY, 'vivid')
    const { $chatVisualIdentity } = await loadFreshStore()

    expect($chatVisualIdentity.get()).toBe('vivid')
  })
})
