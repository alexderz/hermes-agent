import { describe, expect, it } from 'vitest'

import type { DesktopAgentRoster, DesktopRegistryConnection } from '@/global'

import { isSshAgentCandidate, isSshAgentOnlySource, isSshWithoutRemoteGateway } from './ssh-agent-machine'

const sshRow = (over: Partial<DesktopRegistryConnection> = {}): DesktopRegistryConnection => ({
  agentExec: true,
  host: 'box.example',
  id: 'box',
  kind: 'ssh',
  label: 'Box',
  tokenPreview: null,
  tokenSet: false,
  ...over
})

const roster = (sources: DesktopAgentRoster['sources']): DesktopAgentRoster => ({ agents: [], sources })

describe('ssh agent machine helpers', () => {
  it('identifies an SSH row with agent tools and no remote Hermes profile or path', () => {
    expect(isSshAgentCandidate(sshRow())).toBe(true)
    expect(isSshAgentCandidate(sshRow({ remoteProfile: '   ', remoteHermesPath: '  ' }))).toBe(true)
    expect(isSshAgentCandidate(sshRow({ remoteProfile: 'ops' }))).toBe(false)
    expect(isSshAgentCandidate(sshRow({ remoteHermesPath: '/opt/hermes/bin/hermes' }))).toBe(false)
    expect(isSshAgentCandidate(sshRow({ agentExec: false }))).toBe(false)
    expect(isSshAgentCandidate(sshRow({ kind: 'remote' }))).toBe(false)
  })

  it('reads the sshOnly source flag', () => {
    expect(isSshAgentOnlySource({ sshOnly: true })).toBe(true)
    expect(isSshAgentOnlySource({ sshOnly: false })).toBe(false)
    expect(isSshAgentOnlySource(null)).toBe(false)
  })

  it('treats a source proved sshOnly or hermesNotFound as having no remote gateway', () => {
    expect(
      isSshWithoutRemoteGateway(
        sshRow(),
        roster([{ connectionId: 'box', kind: 'ssh', label: 'Box', reachable: true, sshOnly: true }])
      )
    ).toBe(true)
    expect(
      isSshWithoutRemoteGateway(
        sshRow({ remoteHermesPath: '/opt/hermes' }),
        roster([{ connectionId: 'box', kind: 'ssh', label: 'Box', reachable: true, hermesNotFound: true }])
      )
    ).toBe(true)
  })

  it('treats a cold agentExec host with Hermes installed as a real remote gateway, even connect-on-demand', () => {
    expect(
      isSshWithoutRemoteGateway(
        sshRow(),
        roster([
          {
            connectionId: 'box',
            error: 'connect-on-demand',
            hermesInstalled: true,
            kind: 'ssh',
            label: 'Box',
            reachable: true
          }
        ])
      )
    ).toBe(false)
  })

  it('keeps an SSH agent candidate out until a reachable remote-Hermes gateway answers', () => {
    expect(isSshWithoutRemoteGateway(sshRow(), null)).toBe(true)
    expect(
      isSshWithoutRemoteGateway(sshRow(), roster([{ connectionId: 'box', kind: 'ssh', label: 'Box', reachable: true }]))
    ).toBe(false)
    expect(
      isSshWithoutRemoteGateway(
        sshRow(),
        roster([{ connectionId: 'box', error: 'connect-on-demand', kind: 'ssh', label: 'Box', reachable: true }])
      )
    ).toBe(true)
    expect(isSshWithoutRemoteGateway(sshRow({ remoteHermesPath: '/opt/hermes' }), null)).toBe(false)
  })
})
