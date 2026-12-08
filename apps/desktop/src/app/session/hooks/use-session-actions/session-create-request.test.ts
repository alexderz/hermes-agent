import { JsonRpcGatewayError } from '@hermes/shared'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

const requestGatewayForAgent = vi.fn()
const requestGatewayForProfile = vi.fn()
const ensureGatewayAgent = vi.fn(async (..._args: unknown[]) => undefined)
const ensureGatewayProfile = vi.fn(async (..._args: unknown[]) => undefined)

vi.mock('@/store/gateway', () => ({
  requestGatewayForAgent: (...args: unknown[]) => requestGatewayForAgent(...args),
  requestGatewayForProfile: (...args: unknown[]) => requestGatewayForProfile(...args)
}))

vi.mock('@/store/profile', async original => ({
  ...(await original<Record<string, unknown>>()),
  ensureGatewayAgent: (...args: unknown[]) => ensureGatewayAgent(...args),
  ensureGatewayProfile: (...args: unknown[]) => ensureGatewayProfile(...args)
}))

import { $activeGatewayProfile } from '@/store/profile'
import {
  clearComposerSelectionOwner,
  markComposerSelectionManual,
  setComposerSelectionOwner,
  setConnection,
  setCurrentModel,
  setCurrentModelSource,
  setCurrentProvider
} from '@/store/session'

import { createGatewaySession, desktopSessionCreateParams } from './session-create-request'

// Verbatim admission rejections from older backends (tui_gateway/contracts/registry.py).
const rejection = (field: string, suffix = '') =>
  new JsonRpcGatewayError(`invalid params for session.create: ${field}: Extra inputs are not permitted${suffix}`, {
    code: 4000
  })

const OUT_OF_SYNC =
  ' — the client and the Hermes backend are out of sync (different versions); run `hermes update` and restart both'

const PRE_122899_REJECTION = rejection('cwd_explicit', OUT_OF_SYNC) // v0.21.4 – v0.21.5 wording
const V0213_REJECTION = rejection('cwd_explicit') // v0.21.3 wording, no out-of-sync suffix

const params = { cols: 96, cwd: '/work/repo', cwd_explicit: true, profile: 'default', source: 'desktop' }
const route = { connectionId: 'cloud', profile: 'default' }

describe('createGatewaySession', () => {
  beforeEach(() => requestGatewayForAgent.mockReset())

  it('resends once without cwd_explicit (cwd kept) when a pre-#122899 backend rejects the flag', async () => {
    const { cwd_explicit: _flag, ...withoutFlag } = params

    requestGatewayForAgent.mockRejectedValueOnce(PRE_122899_REJECTION).mockResolvedValueOnce({ session_id: 's1' })
    await expect(createGatewaySession(route, params, vi.fn())).resolves.toEqual({ session_id: 's1' })
    expect(requestGatewayForAgent).toHaveBeenNthCalledWith(
      2,
      'cloud',
      'default',
      'session.create',
      withoutFlag,
      undefined,
      undefined,
      { spawnPriority: 'foreground' }
    )
    expect(requestGatewayForAgent.mock.calls[0][3]).toEqual(params)

    const requestGateway = vi.fn().mockRejectedValueOnce(V0213_REJECTION).mockResolvedValueOnce({ session_id: 's2' })
    await expect(createGatewaySession(null, params, requestGateway)).resolves.toEqual({ session_id: 's2' })
    expect(requestGateway.mock.calls.map(call => call[1])).toEqual([params, withoutFlag])
  })

  it('drops service_tier (fast kept) for a pre-Ultrafast backend, one rejected field at a time', async () => {
    const tiered = { ...params, fast: true, service_tier: 'ultrafast' }
    const { cwd_explicit: _flag, service_tier: _tier, ...legacy } = tiered

    const requestGateway = vi
      .fn()
      .mockRejectedValueOnce(rejection('service_tier', OUT_OF_SYNC))
      .mockRejectedValueOnce(V0213_REJECTION)
      .mockResolvedValueOnce({ session_id: 's3' })

    await expect(createGatewaySession(null, tiered, requestGateway)).resolves.toEqual({ session_id: 's3' })
    expect(requestGateway.mock.calls.map(call => call[1])).toEqual([tiered, { ...legacy, cwd_explicit: true }, legacy])
  })

  it('never resends on any other failure, even one that mentions the field', async () => {
    const cases: Array<[Error, Record<string, unknown>]> = [
      [new Error('request timed out'), params],
      [new Error('handler error: could not resolve cwd_explicit workspace'), params],
      [rejection('some_newer_field', OUT_OF_SYNC), params],
      // The flag was never sent, so a resend would be identical.
      [PRE_122899_REJECTION, { cwd: '/work/repo' }]
    ]

    for (const [failure, sentParams] of cases) {
      const requestGateway = vi.fn().mockRejectedValue(failure)

      await expect(createGatewaySession(null, sentParams, requestGateway)).rejects.toBe(failure)
      expect(requestGateway).toHaveBeenCalledTimes(1)
    }
  })

  it('routes through requestGatewayForProfile when profileFallback is set on an unrouted create', async () => {
    requestGatewayForProfile.mockResolvedValueOnce({ session_id: 's-profile' })
    const requestGateway = vi.fn()

    await expect(
      createGatewaySession(null, { ...params, profile: 'work' }, requestGateway, { profileFallback: 'work' })
    ).resolves.toEqual({ session_id: 's-profile' })

    expect(requestGateway).not.toHaveBeenCalled()
    expect(requestGatewayForProfile).toHaveBeenCalledWith(
      'work',
      'session.create',
      { ...params, profile: 'work' },
      undefined,
      undefined,
      { spawnPriority: 'foreground' }
    )
  })
})

describe('desktopSessionCreateParams cross-profile safeguards', () => {
  beforeEach(() => {
    ensureGatewayAgent.mockClear()
    ensureGatewayProfile.mockClear()
    $activeGatewayProfile.set('default')
    setConnection({ baseUrl: '', connectionId: 'local', mode: 'local' } as never)
    setComposerSelectionOwner('local', 'default')
    setCurrentModel('default-sticky-model')
    setCurrentProvider('default-sticky-provider')
    markComposerSelectionManual()
  })

  afterEach(() => {
    clearComposerSelectionOwner()
    setCurrentModelSource('')
    setConnection(null)
    window.localStorage.clear()
  })

  it('omits sticky composer model/provider/fast when targeting a profile other than $activeGatewayProfile', async () => {
    const result = await desktopSessionCreateParams(
      '',
      { connectionId: 'local', profile: 'work' },
      'work',
      false,
      true,
      {
        activateGateway: false
      }
    )

    expect(ensureGatewayAgent).not.toHaveBeenCalled()
    expect(ensureGatewayProfile).not.toHaveBeenCalled()
    expect(result).toMatchObject({ cols: 96, profile: 'work', source: 'desktop' })
    expect(result).not.toHaveProperty('model')
    expect(result).not.toHaveProperty('provider')
    expect(result).not.toHaveProperty('fast')
    expect(result).not.toHaveProperty('reasoning_effort')
  })

  it('still ships sticky selection and activates by default for same-profile creates', async () => {
    const result = await desktopSessionCreateParams('', { connectionId: 'local', profile: 'default' }, 'default')

    expect(ensureGatewayAgent).toHaveBeenCalledWith('local', 'default')
    expect(result).toMatchObject({
      model: 'default-sticky-model',
      profile: 'default',
      provider: 'default-sticky-provider'
    })
  })
})
