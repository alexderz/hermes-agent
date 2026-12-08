import { isSessionOwnerRoute, type SessionOwnerRoute, type SessionOwnerScope } from '@/store/session-request-router'

interface ModelPickerOwnerInput {
  ambientConnectionId?: string
  ambientProfile: string
  focusedStoredSessionId: null | string
  primaryDraftProfile?: null | string
  primaryDraftRoute?: SessionOwnerRoute | null
  primaryLiveOwner?: SessionOwnerScope
  selectedStoredSessionId: null | string
  sessionTiles: readonly {
    ownerProfile?: string
    ownerRoute?: SessionOwnerRoute
    storedSessionId: string
  }[]
}

export interface ModelPickerOwner {
  connectionId?: string
  isolatedDraft?: boolean
  ownerScope?: SessionOwnerScope
  profile: string
  route?: SessionOwnerRoute
}

const normProfile = (profile: null | string | undefined): string => (profile ?? '').trim() || 'default'

function resolveTilePickerOwner(
  tile: { ownerProfile?: string; ownerRoute?: SessionOwnerRoute } | undefined,
  ambientConnectionId: string | undefined,
  ambientProfile: string
): ModelPickerOwner | null {
  if (!tile) {
    return null
  }

  if (tile.ownerRoute) {
    return {
      connectionId: tile.ownerRoute.connectionId || ambientConnectionId,
      profile: tile.ownerRoute.targetProfile || tile.ownerRoute.profile || ambientProfile,
      route: tile.ownerRoute
    }
  }

  if (tile.ownerProfile && normProfile(tile.ownerProfile) !== normProfile(ambientProfile)) {
    const profile = normProfile(tile.ownerProfile)

    return {
      connectionId: undefined,
      ownerScope: profile,
      profile,
      route: undefined
    }
  }

  return null
}

function resolvePrimaryCrossProfileOwner(
  input: Pick<
    ModelPickerOwnerInput,
    | 'ambientConnectionId'
    | 'ambientProfile'
    | 'primaryDraftProfile'
    | 'primaryDraftRoute'
    | 'primaryLiveOwner'
    | 'selectedStoredSessionId'
  >
): ModelPickerOwner | null {
  const ambientKey = normProfile(input.ambientProfile)

  if (!input.selectedStoredSessionId) {
    const route = input.primaryDraftRoute ?? undefined
    const profile = normProfile(route?.targetProfile || route?.profile || input.primaryDraftProfile || ambientKey)
    const crossConn = Boolean(route && input.ambientConnectionId && route.connectionId !== input.ambientConnectionId)

    if (profile !== ambientKey || crossConn) {
      return {
        connectionId: route ? route.connectionId : undefined,
        isolatedDraft: true,
        ownerScope: route ?? profile,
        profile,
        route
      }
    }

    return null
  }

  const liveOwner = input.primaryLiveOwner

  if (isSessionOwnerRoute(liveOwner)) {
    const profile = normProfile(liveOwner.targetProfile || liveOwner.profile)
    const crossConn = Boolean(input.ambientConnectionId && liveOwner.connectionId !== input.ambientConnectionId)

    if (profile !== ambientKey || crossConn) {
      return {
        connectionId: liveOwner.connectionId,
        ownerScope: liveOwner,
        profile,
        route: liveOwner
      }
    }
  } else if (typeof liveOwner === 'string' && liveOwner.trim() && normProfile(liveOwner) !== ambientKey) {
    const profile = normProfile(liveOwner)

    return {
      connectionId: undefined,
      ownerScope: profile,
      profile,
      route: undefined
    }
  }

  return null
}

/** Resolve one coherent owner for every picker operation. A tile route wins
 *  when a tile owns keyboard focus; otherwise a retargeted primary draft or
 *  cross-profile primary session resolves its own profile/connection scope. */
export function resolveModelPickerOwner(input: ModelPickerOwnerInput): ModelPickerOwner {
  const { ambientConnectionId, ambientProfile, focusedStoredSessionId, selectedStoredSessionId, sessionTiles } = input

  if (focusedStoredSessionId && focusedStoredSessionId !== selectedStoredSessionId) {
    const tile = sessionTiles.find(candidate => candidate.storedSessionId === focusedStoredSessionId)
    const tileOwner = resolveTilePickerOwner(tile, ambientConnectionId, ambientProfile)

    if (tileOwner) {
      return tileOwner
    }
  }

  const primaryOwner = resolvePrimaryCrossProfileOwner(input)

  if (primaryOwner) {
    return primaryOwner
  }

  return {
    connectionId: ambientConnectionId,
    profile: ambientProfile,
    route: undefined
  }
}
