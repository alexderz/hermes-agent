import { afterEach, describe, expect, it, vi } from 'vitest'

import { SIDEBAR_PROFILE_GROUP_HEADER_AREA, SIDEBAR_SECTIONS_AREA } from '@/app/routes'
import hermesBotsPlugin from '@/plugins/hermes-bots/plugin'

import { discoverBundledPlugins } from './plugins'
import { $pluginDecisions, $pluginRecords, setPluginEnabled } from './plugins-store'
import { registry } from './registry'

const { startBotRelay, startHideSweepScheduler, stopBotRelay } = vi.hoisted(() => ({
  startBotRelay: vi.fn(),
  startHideSweepScheduler: vi.fn(),
  stopBotRelay: vi.fn()
}))

vi.mock('./runtime-loader', () => ({ watchRuntimePlugins: vi.fn() }))
vi.mock('../plugins/hermes-bots/avatar', () => ({ startFaceClock: vi.fn(), stopFaceClock: vi.fn() }))
vi.mock('../plugins/hermes-bots/relay', () => ({ startBotRelay, stopBotRelay }))
vi.mock('../plugins/hermes-bots/screen-autoraise', () => ({ startScreenAutoRaise: () => () => {} }))
vi.mock('../plugins/hermes-bots/session-sweep', () => ({ startHideSweepScheduler }))

afterEach(async () => {
  await setPluginEnabled('hermes-bots', false)
  $pluginDecisions.set({})
  vi.clearAllMocks()
})

describe('bundled hermes-bots default enablement', () => {
  it('ships with defaultEnabled: false and does not register roster or hide-sweep without an explicit opt-in', async () => {
    expect(hermesBotsPlugin.defaultEnabled).toBe(false)

    // Leave hermes-bots absent from saved user decisions; opt unrelated always-on
    // bundled plugins out so this test isolates hermes-bots discovery.
    $pluginDecisions.set({ 'session-questions': false })
    discoverBundledPlugins()

    expect($pluginRecords.get()['hermes-bots']).toMatchObject({
      id: 'hermes-bots',
      kind: 'bundled',
      status: 'disabled'
    })
    expect(registry.getArea(SIDEBAR_SECTIONS_AREA).some(item => item.source === 'plugin:hermes-bots')).toBe(false)
    expect(registry.getArea(SIDEBAR_PROFILE_GROUP_HEADER_AREA).some(item => item.source === 'plugin:hermes-bots')).toBe(
      false
    )
    expect(startHideSweepScheduler).not.toHaveBeenCalled()
    expect(startBotRelay).not.toHaveBeenCalled()
    expect(stopBotRelay).not.toHaveBeenCalled()

    // Explicit opt-in still activates Bot Mode, its relay, and its sweep cleanly,
    // and disabling tears them back down.
    await setPluginEnabled('hermes-bots', true)
    expect($pluginRecords.get()['hermes-bots']).toMatchObject({ status: 'loaded' })
    expect(registry.getArea(SIDEBAR_SECTIONS_AREA).some(item => item.source === 'plugin:hermes-bots')).toBe(true)
    expect(startHideSweepScheduler).toHaveBeenCalledTimes(1)
    expect(startBotRelay).toHaveBeenCalledTimes(1)
    expect(stopBotRelay).not.toHaveBeenCalled()

    await setPluginEnabled('hermes-bots', false)
    expect($pluginRecords.get()['hermes-bots']).toMatchObject({ status: 'disabled' })
    expect(registry.getArea(SIDEBAR_SECTIONS_AREA).some(item => item.source === 'plugin:hermes-bots')).toBe(false)
    expect(stopBotRelay).toHaveBeenCalledTimes(1)
  })
})
