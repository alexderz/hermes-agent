import type { Page } from '@playwright/test'
import { afterEach, describe, expect, it } from 'vitest'

import { seedBotsPluginDecision } from './bots-plugin'

const DECISIONS_KEY = 'hermes.desktop.pluginDecisions.v2'

function makeFakePage(initial: Record<string, string> = {}) {
  const storage = new Map<string, string>(Object.entries(initial))

  const fakeWindow = {
    localStorage: {
      getItem: (key: string) => storage.get(key) ?? null,
      setItem: (key: string, value: string) => {
        storage.set(key, value)
      }
    }
  }

  Object.defineProperty(globalThis, 'window', {
    configurable: true,
    value: fakeWindow
  })

  const page = {
    evaluate: async <R, Arg>(fn: (arg: Arg) => R, arg: Arg) => fn(arg)
  } as unknown as Page

  return { page, storage }
}

afterEach(() => {
  Reflect.deleteProperty(globalThis, 'window')
})

describe('seedBotsPluginDecision', () => {
  it('enables hermes-bots on a fresh sandbox and preserves existing decisions', async () => {
    const { page, storage } = makeFakePage({
      [DECISIONS_KEY]: JSON.stringify({ 'session-questions': false })
    })

    expect(await seedBotsPluginDecision(page)).toBe(true)
    expect(JSON.parse(storage.get(DECISIONS_KEY) ?? '{}')).toEqual({
      'hermes-bots': true,
      'session-questions': false
    })

    // Second call is a no-op once enabled.
    expect(await seedBotsPluginDecision(page)).toBe(false)
  })

  it('recovers cleanly from malformed or non-object stored decisions', async () => {
    const { page, storage } = makeFakePage({
      [DECISIONS_KEY]: 'not-json'
    })

    expect(await seedBotsPluginDecision(page)).toBe(true)
    expect(JSON.parse(storage.get(DECISIONS_KEY) ?? '{}')).toEqual({ 'hermes-bots': true })
  })
})
