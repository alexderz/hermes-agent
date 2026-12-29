import type { DesktopAgentRoster, DesktopRegistryConnection } from '@/global'

type SshAgentCandidate = Pick<DesktopRegistryConnection, 'agentExec' | 'kind' | 'remoteHermesPath' | 'remoteProfile'>

type SshMachineRow = SshAgentCandidate & Pick<DesktopRegistryConnection, 'id'>

/** A saved SSH machine the user enabled agent tools on, with no remote Hermes profile or path. */
export function isSshAgentCandidate(row: SshAgentCandidate): boolean {
  return row.kind === 'ssh' && row.agentExec === true && !row.remoteProfile?.trim() && !row.remoteHermesPath?.trim()
}

/** The roster source proved this machine has no remote Hermes gateway (SSH-only agent machine). */
export function isSshAgentOnlySource(source: { sshOnly?: boolean } | null | undefined): boolean {
  return Boolean(source?.sshOnly)
}

/**
 * True when a saved SSH machine has no remote Hermes gateway to dial: the roster proved the
 * source is SSH-only, it reported no Hermes install, or the row is an agent-only candidate with
 * no reachable remote-Hermes gateway behind it.
 */
export function isSshWithoutRemoteGateway(row: SshMachineRow, roster: DesktopAgentRoster | null | undefined): boolean {
  const source = roster?.sources.find(entry => entry.connectionId === row.id)

  // A cold agentExec host that has Hermes installed is a real gateway, even when its probe deferred.
  if (source?.hermesInstalled === true) {
    return false
  }

  if (source?.sshOnly === true || source?.hermesNotFound === true) {
    return true
  }

  return (
    isSshAgentCandidate(row) && !(source && source.reachable && !source.sshOnly && source.error !== 'connect-on-demand')
  )
}
