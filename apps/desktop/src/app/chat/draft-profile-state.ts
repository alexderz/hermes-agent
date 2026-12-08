import { LOCAL_CONNECTION_ID } from '@hermes/shared'
import { atom } from 'nanostores'

import { hostHas } from '@/lib/host-capabilities'
import { activeGatewayConnectionId } from '@/store/gateway'
import type { AgentProfileRoute } from '@/store/profile'
import { $profileRemoteOverrides } from '@/store/profile-remote-override'

export interface DraftModelOverride {
  effort?: string
  fast?: boolean
  intentRevision?: number
  model?: string
  ownerKey: string
  provider?: string
  serviceTier?: string
}

const normProfile = (name: null | string | undefined): string => (name ?? '').trim() || 'default'

/** Explicit model/reasoning/speed picks made on a cross-profile primary blank
 *  draft so editing the draft never overwrites the active profile's sticky
 *  composer state in localStorage. */
export const $draftModelOverride = atom<DraftModelOverride | null>(null)

export function draftOwnerKey(profile: string, connectionId?: null | string): string {
  return `${(connectionId ?? '').trim()}::${normProfile(profile)}`
}

export function isMatchingDraftOverride(
  override: DraftModelOverride | null,
  ownerKey: string,
  intentRevision: number
): DraftModelOverride | null {
  if (!override || override.ownerKey !== ownerKey) {
    return null
  }

  if (override.intentRevision !== undefined && override.intentRevision !== intentRevision) {
    return null
  }

  return override
}

export function clearDraftModelOverride(): void {
  if ($draftModelOverride.get() !== null) {
    $draftModelOverride.set(null)
  }
}

/** Resolve the served owner route for creating or retargeting a session in
 *  `profile` on the active gateway without swapping `$activeGatewayProfile`.
 *  Returns `null` only for legacy local Electron installs without a registry id
 *  or for a local named profile with a per-profile remote/sandbox override
 *  (which resolves through the legacy profile-only door). */
export function resolveCrossProfileRoute(
  profile: string,
  connectionId: null | string = activeGatewayConnectionId()
): AgentProfileRoute | null {
  const key = normProfile(profile)
  const conn = (connectionId ?? '').trim()

  if (conn && conn !== LOCAL_CONNECTION_ID) {
    return { connectionId: conn, profile: key }
  }

  if (hostHas('servingOriginConnection')) {
    return { connectionId: LOCAL_CONNECTION_ID, profile: key }
  }

  if (conn === LOCAL_CONNECTION_ID) {
    if (key !== 'default' && $profileRemoteOverrides.get()[key]) {
      return null
    }

    return { connectionId: LOCAL_CONNECTION_ID, profile: key }
  }

  return null
}

export type OpenNewSessionInProfileHandler = (profile: string, route?: AgentProfileRoute | null) => Promise<void> | void

export interface RetargetTileDraftProfileArgs {
  runtimeId: string
  storedSessionId: string
  targetProfile: string
  targetRoute: AgentProfileRoute | null
}

export type RetargetTileDraftProfileHandler = (args: RetargetTileDraftProfileArgs) => Promise<boolean>

export const $openNewSessionInProfileHandler = atom<null | OpenNewSessionInProfileHandler>(null)
export const $retargetTileDraftProfileHandler = atom<null | RetargetTileDraftProfileHandler>(null)

export function setOpenNewSessionInProfileHandler(handler: null | OpenNewSessionInProfileHandler): void {
  $openNewSessionInProfileHandler.set(handler)
}

export function setRetargetTileDraftProfileHandler(handler: null | RetargetTileDraftProfileHandler): void {
  $retargetTileDraftProfileHandler.set(handler)
}

export function openNewSessionInProfile(profile: string, route?: AgentProfileRoute | null): Promise<void> | void {
  return $openNewSessionInProfileHandler.get()?.(profile, route)
}

export function retargetTileDraftProfile(args: RetargetTileDraftProfileArgs): Promise<boolean> {
  const handler = $retargetTileDraftProfileHandler.get()

  return handler ? handler(args) : Promise.resolve(false)
}
