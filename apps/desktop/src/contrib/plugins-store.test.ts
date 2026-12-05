import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

const DECISIONS_KEY = 'hermes.desktop.pluginDecisions.v2'
const LEGACY_DISABLED_KEY = 'hermes.desktop.disabledPlugins.v1'
const BOTS_DEFAULT_OFF_MIGRATION_KEY = 'hermes.desktop.pluginDecisions.botsDefaultOffMigrated.v1'

async function loadStore() {
  vi.resetModules()

  return import('./plugins-store')
}

describe('plugins-store hermes-bots default-off migration', () => {
  beforeEach(() => {
    window.localStorage.clear()
  })

  afterEach(() => {
    vi.restoreAllMocks()
    window.localStorage.clear()
  })

  it('clears legacy hermes-bots: true once, preserves sibling decisions, and marks migrated', async () => {
    window.localStorage.setItem(DECISIONS_KEY, JSON.stringify({ 'hermes-bots': true, 'other-plugin': false }))

    const { $pluginDecisions, pluginActive } = await loadStore()

    expect($pluginDecisions.get()).toEqual({ 'other-plugin': false })
    expect(pluginActive('hermes-bots', false)).toBe(false)
    expect(pluginActive('other-plugin', true)).toBe(false)
    expect(JSON.parse(window.localStorage.getItem(DECISIONS_KEY) ?? '{}')).toEqual({ 'other-plugin': false })
    expect(window.localStorage.getItem(BOTS_DEFAULT_OFF_MIGRATION_KEY)).toBe('1')
  })

  it('preserves hermes-bots: true once the migration marker is already set', async () => {
    window.localStorage.setItem(DECISIONS_KEY, JSON.stringify({ 'hermes-bots': true }))
    window.localStorage.setItem(BOTS_DEFAULT_OFF_MIGRATION_KEY, '1')

    const { $pluginDecisions, pluginActive } = await loadStore()

    expect($pluginDecisions.get()).toEqual({ 'hermes-bots': true })
    expect(pluginActive('hermes-bots', false)).toBe(true)
    expect(JSON.parse(window.localStorage.getItem(DECISIONS_KEY) ?? '{}')).toEqual({ 'hermes-bots': true })
    expect(window.localStorage.getItem(BOTS_DEFAULT_OFF_MIGRATION_KEY)).toBe('1')
  })

  it('preserves legacy hermes-bots: false and sets the migration marker', async () => {
    window.localStorage.setItem(DECISIONS_KEY, JSON.stringify({ 'hermes-bots': false }))

    const { $pluginDecisions, pluginActive } = await loadStore()

    expect($pluginDecisions.get()).toEqual({ 'hermes-bots': false })
    expect(pluginActive('hermes-bots', false)).toBe(false)
    expect(JSON.parse(window.localStorage.getItem(DECISIONS_KEY) ?? '{}')).toEqual({ 'hermes-bots': false })
    expect(window.localStorage.getItem(BOTS_DEFAULT_OFF_MIGRATION_KEY)).toBe('1')
  })

  it('stamps the migration marker when setPluginEnabled explicitly enables hermes-bots so it survives reload', async () => {
    const first = await loadStore()

    // Simulate storage cleared between boot and an explicit user toggle.
    window.localStorage.clear()
    await first.setPluginEnabled('hermes-bots', true)

    expect(JSON.parse(window.localStorage.getItem(DECISIONS_KEY) ?? '{}')).toEqual({ 'hermes-bots': true })
    expect(window.localStorage.getItem(BOTS_DEFAULT_OFF_MIGRATION_KEY)).toBe('1')

    const reloaded = await loadStore()

    expect(reloaded.$pluginDecisions.get()).toEqual({ 'hermes-bots': true })
    expect(reloaded.pluginActive('hermes-bots', false)).toBe(true)
  })

  it('keeps fresh storage free of a synthetic decisions blob while stamping the migration marker', async () => {
    const { $pluginDecisions, pluginActive } = await loadStore()

    expect($pluginDecisions.get()).toEqual({})
    expect(pluginActive('hermes-bots', false)).toBe(false)
    expect(window.localStorage.getItem(DECISIONS_KEY)).toBeNull()
    expect(window.localStorage.getItem(BOTS_DEFAULT_OFF_MIGRATION_KEY)).toBe('1')
  })

  it('handles corrupt JSON and non-object values in decisions storage without throwing', async () => {
    for (const badValue of ['not-json', 'null', '["hermes-bots"]', '42', '"true"']) {
      window.localStorage.clear()
      window.localStorage.setItem(DECISIONS_KEY, badValue)

      const { $pluginDecisions, pluginActive } = await loadStore()

      expect($pluginDecisions.get()).toEqual({})
      expect(pluginActive('hermes-bots', false)).toBe(false)
      expect(window.localStorage.getItem(BOTS_DEFAULT_OFF_MIGRATION_KEY)).toBe('1')
    }

    window.localStorage.clear()
    window.localStorage.setItem(DECISIONS_KEY, JSON.stringify({ 'hermes-bots': 'yes', 'other-plugin': false }))

    const { $pluginDecisions, pluginActive } = await loadStore()

    expect($pluginDecisions.get()).toEqual({ 'other-plugin': false })
    expect(pluginActive('hermes-bots', false)).toBe(false)
    expect(window.localStorage.getItem(BOTS_DEFAULT_OFF_MIGRATION_KEY)).toBe('1')
  })

  it('migrates legacy v1 disabledPlugins list and stamps the migration marker', async () => {
    window.localStorage.setItem(LEGACY_DISABLED_KEY, JSON.stringify(['hermes-bots', 'other-plugin']))

    const { $pluginDecisions, pluginActive } = await loadStore()

    expect($pluginDecisions.get()).toEqual({ 'hermes-bots': false, 'other-plugin': false })
    expect(pluginActive('hermes-bots', false)).toBe(false)
    expect(pluginActive('other-plugin', true)).toBe(false)
    expect(window.localStorage.getItem(BOTS_DEFAULT_OFF_MIGRATION_KEY)).toBe('1')
  })

  it('never throws when localStorage writes fail and still clears stale hermes-bots in memory', async () => {
    window.localStorage.setItem(DECISIONS_KEY, JSON.stringify({ 'hermes-bots': true, 'other-plugin': false }))

    const setItemSpy = vi.spyOn(window.localStorage, 'setItem').mockImplementation(() => {
      throw new Error('QuotaExceededError')
    })

    const { $pluginDecisions, pluginActive, setPluginEnabled } = await loadStore()

    expect($pluginDecisions.get()).toEqual({ 'other-plugin': false })
    expect(pluginActive('hermes-bots', false)).toBe(false)
    expect(window.localStorage.getItem(BOTS_DEFAULT_OFF_MIGRATION_KEY)).toBeNull()

    await expect(setPluginEnabled('hermes-bots', true)).resolves.toBeUndefined()
    expect($pluginDecisions.get()).toEqual({ 'hermes-bots': true, 'other-plugin': false })

    setItemSpy.mockRestore()
  })
})
