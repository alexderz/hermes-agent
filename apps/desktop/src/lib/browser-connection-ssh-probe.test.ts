// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from 'vitest'

import type { DesktopRegistryConnection } from '@/global'

import { createBrowserConnectionBridge } from './browser-connection'
import { type BrowserSshProbeResult, createBrowserSavedConnections } from './browser-saved-connections'
import { browserApi, type BrowserBootstrap } from './browser-transport'

const bootstrap: BrowserBootstrap = { authRequired: true, basePath: '', privateSession: false, token: '' }

const sshRow = (over: Partial<DesktopRegistryConnection> = {}): DesktopRegistryConnection => ({
  agentExec: true,
  host: 'box.example',
  id: 'box',
  kind: 'ssh',
  label: 'Work Box',
  tokenPreview: null,
  tokenSet: false,
  ...over
})

const registryFor = (row: DesktopRegistryConnection) => ({
  connections: [{ id: 'local', kind: 'local', label: 'Hub', tokenPreview: null, tokenSet: false }, row],
  lastUsed: 'local',
  primary: 'local',
  secureStorage: true,
  version: 2
})

function bridgeAnswering(probe: BrowserSshProbeResult, row = sshRow()) {
  const requests: { body?: unknown; method: string; path: string }[] = []
  const fetchMock = vi.fn(async (url: URL, init?: RequestInit) => {
    const path = url.pathname
    const body = init?.body ? JSON.parse(String(init.body)) : undefined
    requests.push({ body, method: init?.method || 'GET', path })

    if (path === '/api/gateway-connections') {
      return Response.json(registryFor(row))
    }

    if (path === `/api/gateway-connections/${row.id}/ssh/probe`) {
      return Response.json(probe)
    }

    if (path === '/api/profiles') {
      return Response.json({ profiles: [{ name: 'default' }] })
    }

    if (path === `/api/relay/${row.id}/api/profiles`) {
      return Response.json({ profiles: [{ name: 'default' }, { name: 'research' }] })
    }

    if (path === `/api/relay/${row.id}/api/profiles/active`) {
      return Response.json({ active: 'default', current: 'default' })
    }

    return Response.json({})
  })

  vi.stubGlobal('fetch', fetchMock)
  const relays = createBrowserSavedConnections({ api: request => browserApi(bootstrap, request), bootstrap })
  const methods = createBrowserConnectionBridge({
    api: request => browserApi(bootstrap, request),
    bootstrap,
    relays
  })

  return { methods, relays, requests }
}

afterEach(() => {
  vi.useRealTimers()
  vi.unstubAllGlobals()
})

describe('Webapp roster for saved SSH machines', () => {
  it('probes sshOnly, keeps the machine reachable with no agents, and never reads relayed profiles', async () => {
    const { methods, requests } = bridgeAnswering({
      arch: 'x64',
      connected: false,
      hermesInstalled: false,
      hostname: 'box',
      mode: 'ssh-only',
      ok: true,
      os: 'linux',
      reachable: true,
      sshOnly: true
    })

    const roster = await methods.getAgentRoster!()

    expect(roster.agents.filter(agent => agent.connectionId === 'box')).toEqual([])
    expect(roster.sources.find(source => source.connectionId === 'box')).toMatchObject({
      kind: 'ssh',
      label: 'Work Box',
      reachable: true,
      sshOnly: true
    })
    expect(requests.some(entry => entry.path === '/api/relay/box/api/profiles')).toBe(false)
    expect(requests.filter(entry => entry.path === '/api/gateway-connections/box/ssh/probe')).toEqual([
      expect.objectContaining({ body: { force: false }, method: 'POST' })
    ])
  })

  it('forwards force to the SSH probe on a forced roster refresh', async () => {
    const { methods, requests } = bridgeAnswering({
      connected: false,
      hermesInstalled: false,
      mode: 'ssh-only',
      ok: true,
      reachable: true,
      sshOnly: true
    })

    await methods.getAgentRoster!()
    await methods.getAgentRoster!({ force: true })

    expect(
      requests.filter(entry => entry.path === '/api/gateway-connections/box/ssh/probe').map(entry => entry.body)
    ).toEqual([{ force: false }, { force: true }])
  })

  it('lists an unreachable sshOnly machine as offline with its SSH error', async () => {
    const { methods } = bridgeAnswering({
      connected: false,
      error: 'SSH connect timed out',
      errorKind: 'timeout',
      hermesInstalled: false,
      mode: 'ssh-only',
      ok: true,
      reachable: false,
      sshOnly: true
    })

    const roster = await methods.getAgentRoster!()

    expect(roster.sources.find(source => source.connectionId === 'box')).toMatchObject({
      error: 'SSH connect timed out',
      reachable: false,
      sshOnly: true
    })
  })

  it('reads the relayed profiles of a warm remote-Hermes SSH gateway', async () => {
    const { methods, requests } = bridgeAnswering(
      { connected: true, hermesInstalled: true, mode: 'gateway', ok: true, reachable: true, sshOnly: false },
      sshRow({ remoteHermesPath: '/opt/hermes/bin/hermes' })
    )

    const roster = await methods.getAgentRoster!()

    expect(roster.agents.filter(agent => agent.connectionId === 'box').map(agent => agent.profile)).toEqual([
      'default',
      'research'
    ])
    expect(roster.sources.find(source => source.connectionId === 'box')).toMatchObject({
      reachable: true
    })
    expect(roster.sources.find(source => source.connectionId === 'box')?.sshOnly).toBeUndefined()
    expect(requests.some(entry => entry.path === '/api/relay/box/api/profiles')).toBe(true)
  })

  it('propagates hermesInstalled for a cold agentExec SSH host that has Hermes installed', async () => {
    const { methods, requests } = bridgeAnswering(
      {
        connected: false,
        connectOnDemand: true,
        hermesInstalled: true,
        mode: 'gateway',
        ok: true,
        reachable: false,
        sshOnly: false
      },
      sshRow()
    )

    const roster = await methods.getAgentRoster!()

    expect(roster.sources.find(source => source.connectionId === 'box')).toMatchObject({
      error: 'connect-on-demand',
      hermesInstalled: true,
      reachable: true
    })
    expect(roster.sources.find(source => source.connectionId === 'box')?.hermesNotFound).toBeUndefined()
    expect(requests.some(entry => entry.path.startsWith('/api/relay/box/'))).toBe(false)
  })

  it('keeps a cold remote-Hermes SSH gateway connect-on-demand without dialing its relay', async () => {
    const { methods, requests } = bridgeAnswering(
      {
        connected: false,
        connectOnDemand: true,
        hermesInstalled: false,
        hermesNotFound: true,
        mode: 'gateway',
        ok: true,
        reachable: false,
        sshOnly: false
      },
      sshRow({ remoteHermesPath: '/opt/hermes/bin/hermes' })
    )

    const roster = await methods.getAgentRoster!()

    expect(roster.agents.filter(agent => agent.connectionId === 'box')).toEqual([])
    expect(roster.sources.find(source => source.connectionId === 'box')).toMatchObject({
      error: 'connect-on-demand',
      hermesNotFound: true,
      reachable: true
    })
    expect(requests.some(entry => entry.path.startsWith('/api/relay/box/'))).toBe(false)
  })
})

describe('browser-saved-connections probeSsh', () => {
  it('posts the force flag to the ssh probe with a 20s bound', async () => {
    vi.useFakeTimers()
    let signal: AbortSignal | null | undefined
    let finish: (response: Response) => void = () => undefined
    const fetchMock = vi.fn((url: URL, init?: RequestInit) => {
      if (url.pathname.endsWith('/ssh/probe')) {
        signal = init?.signal

        return new Promise<Response>(resolve => {
          finish = resolve
        })
      }

      return Promise.resolve(Response.json(registryFor(sshRow())))
    })
    vi.stubGlobal('fetch', fetchMock)
    const relays = createBrowserSavedConnections({ api: request => browserApi(bootstrap, request), bootstrap })
    await relays.gateways()

    const pending = relays.probeSsh('box', { force: true })
    await vi.advanceTimersByTimeAsync(20_000)
    expect(signal?.aborted).toBe(true)
    finish(Response.json({ mode: 'ssh-only', ok: true, reachable: true, sshOnly: true }))
    await expect(pending).resolves.toMatchObject({ sshOnly: true })
    expect(fetchMock.mock.calls.map(([url]) => url.pathname)).toEqual([
      '/api/gateway-connections',
      '/api/gateway-connections/box/ssh/probe'
    ])
  })
})
