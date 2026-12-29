import { describe, expect, it } from 'vitest'

import type { DesktopAgentRoster } from '@/global'

import { connectionAgentCount, connectionStatus } from './connection-status'

const roster = (sources: DesktopAgentRoster['sources']): DesktopAgentRoster => ({ agents: [], sources })

describe('connectionStatus', () => {
  it('gives a deferred (connect-on-demand) source no status, even with last-known agents, and reads probed ones', () => {
    const facts = {
      activeConnectionId: 'local',
      gatewayState: 'open' as const,
      roster: roster([
        { connectionId: 'night-owl', label: 'Night owl', kind: 'cloud', reachable: true, error: 'connect-on-demand' },
        { connectionId: 'studio', label: 'Studio', kind: 'cloud', reachable: false, error: '404' },
        { connectionId: 'vps', label: 'VPS', kind: 'remote', reachable: true }
      ])
    }

    expect(connectionStatus('night-owl', facts)).toBeNull()
    expect(connectionStatus('studio', facts)).toBe('offline')
    expect(connectionStatus('vps', facts)).toBe('online')
  })

  it('reads an SSH-only agent machine by SSH reachability and reports no agent count', () => {
    const facts = {
      activeConnectionId: 'local',
      gatewayState: 'open' as const,
      roster: roster([
        { connectionId: 'gpu', label: 'GPU', kind: 'ssh', reachable: true, sshOnly: true },
        { connectionId: 'dead-box', label: 'Dead box', kind: 'ssh', reachable: false, sshOnly: true, error: 'timeout' }
      ])
    }

    expect(connectionStatus('gpu', facts)).toBe('online')
    expect(connectionStatus('dead-box', facts)).toBe('offline')
    expect(connectionAgentCount('gpu', facts.roster)).toBeNull()
    expect(
      connectionAgentCount('gpu', {
        agents: [
          { connectionId: 'gpu', connectionKind: 'ssh', connectionLabel: 'GPU', handle: 'default', profile: 'default' }
        ],
        sources: facts.roster!.sources
      })
    ).toBeNull()
  })
})

// One status for every surface (`machineState`): a Hermes Cloud machine asleep, or the window's own
// parked on a refused Nous login, reads CONNECTED on the Machines page as in the sidebar and popover.
describe('a Hermes Cloud machine asleep or waiting on sign-in', () => {
  it('reads CONNECTED, never no-status or a pending socket', () => {
    const asleep = roster([
      { connectionId: 'night-owl', label: 'Night owl', kind: 'cloud', reachable: true, error: 'connect-on-demand' }
    ])

    expect(
      connectionStatus('night-owl', {
        activeConnectionId: 'local',
        row: { cloud: true, failed: false },
        gatewayState: 'open',
        roster: asleep
      })
    ).toBe('online')
    expect(
      connectionStatus('night-owl', {
        activeConnectionId: 'night-owl',
        row: { cloud: true, failed: false },
        gatewayState: 'idle',
        roster: null
      })
    ).toBe('online')
    expect(
      connectionStatus('night-owl', {
        activeConnectionId: 'night-owl',
        row: { cloud: true, failed: false },
        gatewayState: 'connecting',
        roster: null
      })
    ).toBe('pending')
  })
})

// The Machines page reads the same recorded failure as the sidebar and the popover: a stopped Cloud
// machine the user's dial met is OFFLINE there too, never CONNECTED.
it('a Cloud machine whose dial met a real failure reads offline on the Machines page', () => {
  expect(
    connectionStatus('night-owl', {
      activeConnectionId: 'local',
      gatewayState: 'open',
      roster: null,
      row: { cloud: true, failed: true }
    })
  ).toBe('offline')
})
