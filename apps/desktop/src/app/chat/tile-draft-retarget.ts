import type { MutableRefObject } from 'react'

import { mainChatOccupied } from '@/app/open-session'
import { $workspaceIsPage } from '@/app/routes'
import type { OpenNewSessionTileOptions } from '@/app/session/hooks/use-session-actions/open-new-session-tile'
import { findGroupOfPane } from '@/components/pane-shell/tree/model'
import { $layoutTree, noteActiveTreeGroup, revealTreePane } from '@/components/pane-shell/tree/store'
import { setWorkspaceScope } from '@/components/pane-shell/workspace-scope'
import { requestComposerDraftSync } from '@/store/composer'
import { $queuedPromptsBySession } from '@/store/composer-queue'
import { type AgentProfileRoute, normalizeProfileKey, pinNewChatDraftTarget } from '@/store/profile'
import {
  $selectedStoredSessionId,
  $sessions,
  forgetSessionOwnerHintsForSession,
  knownSessionOwner,
  ownerLookupSessionRows,
  sessionMatchesStoredId,
  setUnlistedSessionOwnerRows
} from '@/store/session'
import { TILE_PANE_PREFIX } from '@/store/session-focus'
import { requestForSessionProfile } from '@/store/session-request-router'
import {
  $sessionStates,
  $sessionTiles,
  discardSessionTile,
  knownOwnerForSession,
  releaseSessionOwnerHold,
  type SessionTile,
  type TileDock
} from '@/store/session-states'

import { requestComposerFocus } from './composer/focus'
import {
  clearDraftModelOverride,
  type OpenNewSessionInProfileHandler,
  resolveCrossProfileRoute,
  type RetargetTileDraftProfileHandler
} from './draft-profile-state'

/** Pin the primary blank draft to `profile` without swapping the active
 *  gateway, touching `$showAllProfiles`, or rotating the composer draft key. */
export function retargetPrimaryDraftProfile(
  profile: string,
  route: AgentProfileRoute | null = resolveCrossProfileRoute(profile)
): void {
  pinNewChatDraftTarget(profile, route)
  clearDraftModelOverride()
}

type OpenNewSessionTile = (dir?: TileDock, options?: OpenNewSessionTileOptions) => Promise<null | string>
type StartFreshSessionDraft = (options?: { preserveProfileSwitch?: boolean; rotateFreshDraftKey?: boolean }) => void
type RequestGateway = <T>(method: string, params?: Record<string, unknown>) => Promise<T>

function hasQueuedForTile(storedSessionId: string, runtimeId: string): boolean {
  const queues = $queuedPromptsBySession.get()

  return Boolean(queues[storedSessionId]?.length || queues[runtimeId]?.length)
}

/** True while the tile is still an unlisted 0-message idle Sessions draft. */
export function isRetargetableDraftTile(storedSessionId: string, runtimeId: string): boolean {
  const tile = $sessionTiles.get().find(candidate => candidate.storedSessionId === storedSessionId)

  if (!tile || (tile.workspaceMode ?? 'sessions') !== 'sessions' || tile.error || tile.runtimeId !== runtimeId) {
    return false
  }

  const state = $sessionStates.get()[runtimeId]

  if (!state || state.messages.length > 0 || state.busy || state.awaitingResponse) {
    return false
  }

  if ($sessions.get().some(session => sessionMatchesStoredId(session, storedSessionId))) {
    return false
  }

  return !hasQueuedForTile(storedSessionId, runtimeId)
}

function captureTilePlacement(tile: SessionTile): {
  anchor: string | undefined
  before: null | string | undefined
  dir: TileDock
} {
  const tree = $layoutTree.get()
  const paneId = `${TILE_PANE_PREFIX}${tile.storedSessionId}`
  const group = tree ? findGroupOfPane(tree, paneId) : null
  const siblings = group?.panes.filter(id => id !== paneId) ?? []

  if (group && siblings.length > 0) {
    return {
      anchor: siblings[0],
      before: group.panes[group.panes.indexOf(paneId) + 1] ?? null,
      dir: 'center'
    }
  }

  return {
    anchor: tile.anchor,
    before: tile.before,
    dir: tile.dir ?? 'center'
  }
}

export function createOpenNewSessionInProfileAction(deps: {
  activeSessionIdRef: MutableRefObject<null | string>
  openNewSessionTile: OpenNewSessionTile
  startFreshSessionDraft: StartFreshSessionDraft
}): OpenNewSessionInProfileHandler {
  return (profile: string, route?: AgentProfileRoute | null) => {
    const target = normalizeProfileKey(profile)
    const resolvedRoute = route !== undefined ? route : resolveCrossProfileRoute(target)

    setWorkspaceScope('sessions')

    if (mainChatOccupied(deps.activeSessionIdRef.current, $selectedStoredSessionId.get())) {
      return deps
        .openNewSessionTile('center', {
          activateGateway: false,
          includeComposerSelection: false,
          listed: false,
          profile: target,
          route: resolvedRoute
        })
        .then(() => undefined)
    }

    retargetPrimaryDraftProfile(target, resolvedRoute)

    if ($workspaceIsPage.get()) {
      deps.startFreshSessionDraft({ preserveProfileSwitch: true, rotateFreshDraftKey: false })
    } else {
      revealTreePane('workspace')
      noteActiveTreeGroup(null)
    }
  }
}

export function createRetargetTileDraftProfileAction(deps: {
  openNewSessionTile: OpenNewSessionTile
  requestGateway: RequestGateway
}): RetargetTileDraftProfileHandler {
  const inFlight = new Set<string>()

  return async ({ runtimeId, storedSessionId, targetProfile, targetRoute }) => {
    if (inFlight.has(storedSessionId) || !isRetargetableDraftTile(storedSessionId, runtimeId)) {
      return false
    }

    const tile = $sessionTiles.get().find(candidate => candidate.storedSessionId === storedSessionId)

    if (!tile) {
      return false
    }

    const oldOwner =
      knownOwnerForSession(storedSessionId) ??
      tile.ownerRoute ??
      tile.ownerProfile ??
      knownSessionOwner(ownerLookupSessionRows(), storedSessionId)

    const placement = captureTilePlacement(tile)
    const target = normalizeProfileKey(targetProfile)
    const route = targetRoute !== undefined ? targetRoute : resolveCrossProfileRoute(target)

    inFlight.add(storedSessionId)

    try {
      requestComposerDraftSync('flush', `tile:${storedSessionId}`)

      const replacementId = await deps.openNewSessionTile(placement.dir, {
        activateGateway: false,
        anchor: placement.anchor,
        before: placement.before,
        beforeOpen: () => {
          // Re-verify after session.create returns: a send started mid-switch
          // (or closing the old tab) wins over retargeting.
          if (!isRetargetableDraftTile(storedSessionId, runtimeId)) {
            return false
          }

          requestComposerDraftSync('flush', `tile:${storedSessionId}`)
          setUnlistedSessionOwnerRows(prev =>
            prev.some(session => session.id === storedSessionId)
              ? prev.filter(session => session.id !== storedSessionId)
              : prev
          )
          forgetSessionOwnerHintsForSession(storedSessionId)
          releaseSessionOwnerHold(storedSessionId)
          discardSessionTile(storedSessionId)

          return true
        },
        includeComposerSelection: false,
        listed: false,
        migrateDraftFrom: storedSessionId,
        profile: target,
        route
      })

      if (!replacementId) {
        return false
      }

      void requestForSessionProfile(oldOwner, deps.requestGateway, 'session.close', {
        session_id: runtimeId
      }).catch(() => undefined)
      requestComposerFocus(`tile:${replacementId}`)

      return true
    } finally {
      inFlight.delete(storedSessionId)
    }
  }
}
