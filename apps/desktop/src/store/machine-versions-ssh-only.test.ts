import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import type { DesktopRegistryConnection } from '@/global'

const checkHermesUpdate = vi.fn<(force: boolean, owner?: { connectionId: null | string }) => Promise<unknown>>()

vi.mock('@/api/system', () => ({ checkHermesUpdate: (...args: [boolean, never]) => checkHermesUpdate(...args) }))

const { $machineVersions, refreshMachineVersion, uncheckedMachines, updateAllPlan } = await import('./machine-versions')
const { $fleetRoster } = await import('@/store/fleet-roster')

const sshAgent = (id = 'gpu'): DesktopRegistryConnection => ({
  agentExec: true,
  host: 'gpu.example',
  id,
  kind: 'ssh',
  label: 'GPU',
  tokenPreview: null,
  tokenSet: false
})

const noSleep = () => Promise.resolve()

beforeEach(() => {
  checkHermesUpdate.mockReset()
  $machineVersions.set({})
  $fleetRoster.set(null)
})

afterEach(() => {
  vi.useRealTimers()
})

describe('SSH-only agent machines skip Hermes version checks', () => {
  it('does not probe an SSH-only machine and leaves it out of unchecked warnings and update runs', async () => {
    const row = sshAgent()
    $fleetRoster.set({
      agents: [],
      sources: [{ connectionId: 'gpu', kind: 'ssh', label: 'GPU', reachable: true, sshOnly: true }]
    })

    await expect(refreshMachineVersion(row, { sleep: noSleep })).resolves.toEqual({ state: 'unknown' })
    expect(checkHermesUpdate).not.toHaveBeenCalled()
    expect($machineVersions.get().gpu).toBeUndefined()

    const plan = updateAllPlan([row], $machineVersions.get())
    expect(plan.rows).toEqual([])
    expect(plan.run).toEqual([])
    expect(uncheckedMachines(plan)).toEqual([])
  })

  it('does not probe an SSH agent candidate the roster reported hermesNotFound', async () => {
    const row = sshAgent('box')
    $fleetRoster.set({
      agents: [],
      sources: [{ connectionId: 'box', kind: 'ssh', label: 'GPU', reachable: true, hermesNotFound: true }]
    })

    await refreshMachineVersion(row, { sleep: noSleep })
    expect(checkHermesUpdate).not.toHaveBeenCalled()
    expect(uncheckedMachines(updateAllPlan([row], $machineVersions.get()))).toEqual([])
  })
})
