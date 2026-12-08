import { randomUuid } from '@hermes/shared'

import { $draftModelOverride, draftOwnerKey } from '@/app/chat/draft-profile-state'
import { defaultNewSessionTarget } from '@/app/session/new-session-route'
import type { ClientSessionState } from '@/app/types'
import { migrateSessionDraft } from '@/store/composer'
import {
  activeGatewayConnectionId,
  requestGatewayForAgent,
  requestGatewayForProfile,
  retainGatewayForAgent
} from '@/store/gateway'
import { notify, notifyError } from '@/store/notifications'
import {
  $activeGatewayProfile,
  $newChatKeepGateway,
  $newChatProfile,
  $profiles,
  type AgentProfileRoute,
  isLegacyNewChatProfile,
  normalizeProfileKey,
  resolveActiveSourceOwnerRoute,
  resolveNewChatOwnerRoute
} from '@/store/profile'
import { projectProfile, resolveNewSessionCwd } from '@/store/projects'
import {
  $connection,
  setCurrentCwdExplicit,
  setCurrentCwdTransient,
  setSessionOwnerHint,
  setWorkspaceCwdOwner
} from '@/store/session'
import { requestForSessionProfile } from '@/store/session-request-router'
import {
  focusOpenSession,
  holdSessionOwnerUntilForeground,
  openSessionTile,
  patchSessionTile,
  releaseSessionOwnerHold,
  type SessionTileWorkspaceScope,
  type TileDock
} from '@/store/session-states'
import { broadcastSessionsChanged } from '@/store/session-sync'
import type { SessionCreateResponse } from '@/types/hermes'

import { markSessionCreatedThisRun } from './created-this-run'
import { backgroundRuntimeOptions, runtimeOwnerProfile } from './runtime-owner'
import { createGatewaySession, desktopSessionCreateParams } from './session-create-request'
import { applyRuntimeInfo, upsertOptimisticSession, upsertUnlistedSessionOwner } from './utils'

type RequestGateway = <T>(method: string, params?: Record<string, unknown>) => Promise<T>

export interface OpenNewSessionTileOptions {
  /** Whether to activate/swap `$activeGatewayProfile` onto the target profile.
   *  Pass `false` for cross-profile tabs so open tabs and `$showAllProfiles`
   *  stay intact while the tile routes through its persisted `ownerRoute`. */
  activateGateway?: boolean
  anchor?: string
  before?: null | string
  /** Optional commit hook run right after `session.create` returns and before
   *  the new tile opens. Returning `false` closes the newly minted session and
   *  aborts without touching open tiles. */
  beforeOpen?: (created: { runtimeId: string; storedSessionId: string }) => boolean | Promise<boolean>
  cwd?: null | string
  includeComposerSelection?: boolean
  listed?: boolean
  /** Move a stashed composer draft from this key onto the new tile's stored id
   *  before the new tile mounts. */
  migrateDraftFrom?: string
  profile?: string
  route?: AgentProfileRoute | null
  workspaceScope?: SessionTileWorkspaceScope
}

export interface OpenNewSessionTileDeps {
  copy: { createSessionFailed: string; sessionUnavailable: string }
  requestGateway: RequestGateway
  updateSessionState: (
    sessionId: string,
    updater: (state: ClientSessionState) => ClientSessionState,
    storedSessionId?: null | string
  ) => ClientSessionState
}

export async function retainCreateTargetLease(
  capturedRoute: AgentProfileRoute | null,
  profileFallback: string | undefined
): Promise<() => void> {
  if (capturedRoute) {
    return retainGatewayForAgent(capturedRoute.connectionId, capturedRoute.profile, {
      spawnPriority: 'foreground'
    })
  }

  if (profileFallback) {
    return retainGatewayForAgent(null, profileFallback, { spawnPriority: 'foreground' })
  }

  return () => undefined
}

export async function prepareSendCreateRequest(cwd: string, createIntent: string) {
  const capturedRoute = resolveNewChatOwnerRoute()
  const activeProfile = normalizeProfileKey($activeGatewayProfile.get())
  const capturedProfile = $newChatProfile.get() || activeProfile
  const legacyProfileIntent = isLegacyNewChatProfile(capturedProfile)
  const activateGateway = !$newChatKeepGateway.get()
  const targetProfileKey = normalizeProfileKey(capturedRoute?.targetProfile || capturedProfile)
  const crossProfile = targetProfileKey !== activeProfile
  const draftModel = $draftModelOverride.get()
  const expectedOwnerKey = draftOwnerKey(targetProfileKey, capturedRoute?.connectionId ?? activeGatewayConnectionId())
  const explicitDraftModel = draftModel && draftModel.ownerKey === expectedOwnerKey ? draftModel : null

  const baseParams = await desktopSessionCreateParams(
    cwd,
    capturedRoute,
    capturedProfile,
    legacyProfileIntent,
    !crossProfile,
    { activateGateway }
  )

  const modelOverride = explicitDraftModel
    ? {
        model: explicitDraftModel.model,
        ...(explicitDraftModel.provider ? { provider: explicitDraftModel.provider } : {})
      }
    : {}

  const profileFallback = !capturedRoute && !activateGateway && crossProfile ? capturedProfile : undefined

  return {
    capturedProfile,
    capturedRoute,
    params: { ...baseParams, ...modelOverride, request_id: createIntent },
    profileFallback
  }
}

export function routeSessionRequest(
  capturedRoute: AgentProfileRoute | null,
  requestGateway: RequestGateway
): RequestGateway {
  if (!capturedRoute) {
    return requestGateway
  }

  return <T>(method: string, requestParams?: Record<string, unknown>) =>
    requestForSessionProfile<T>(capturedRoute, requestGateway, method, requestParams)
}

async function closeOrphanedSession(
  capturedRoute: AgentProfileRoute | null,
  profileFallback: string | undefined,
  sessionId: string,
  requestGateway: RequestGateway
): Promise<void> {
  const closeCreated = capturedRoute
    ? requestGatewayForAgent(capturedRoute.connectionId, capturedRoute.profile, 'session.close', {
        session_id: sessionId
      })
    : profileFallback
      ? requestGatewayForProfile(profileFallback, 'session.close', { session_id: sessionId })
      : requestGateway('session.close', { session_id: sessionId })

  await closeCreated.catch(() => undefined)
}

function resolveTileCapturedRoute(
  options: OpenNewSessionTileOptions | undefined,
  defaultTarget: ReturnType<typeof defaultNewSessionTarget>,
  projectOwnerProfile: string | undefined,
  optionProfile: string | undefined
): AgentProfileRoute | null {
  if (options?.route !== undefined) {
    return options.route
  }

  if (options?.workspaceScope?.ownerRoute) {
    return options.workspaceScope.ownerRoute
  }

  if (defaultTarget) {
    return defaultTarget.route
  }

  if (projectOwnerProfile) {
    return resolveActiveSourceOwnerRoute(projectOwnerProfile)
  }

  return resolveNewChatOwnerRoute(optionProfile)
}

function resolveLegacyTileOwnerProfile(
  options: OpenNewSessionTileOptions | undefined,
  capturedRoute: AgentProfileRoute | null,
  requestedProfile: string
): string | undefined {
  if (options?.route !== undefined || capturedRoute || requestedProfile === 'default') {
    return undefined
  }

  if ($connection.get()?.mode === 'remote') {
    return undefined
  }

  const matches = $profiles.get().filter(profile => normalizeProfileKey(profile.name) === requestedProfile)

  return matches.length === 1 ? requestedProfile : undefined
}

function resolveTileCwd(
  cwdOption: null | string | undefined,
  capturedRoute: AgentProfileRoute | null,
  requestedProfile: string
): string {
  if (cwdOption === null) {
    return ''
  }

  if (typeof cwdOption === 'string') {
    return cwdOption.trim()
  }

  return resolveNewSessionCwd(runtimeOwnerProfile(capturedRoute, requestedProfile))
}

function buildTileWorkspaceScope(
  options: OpenNewSessionTileOptions | undefined,
  capturedRoute: AgentProfileRoute | null,
  legacyOwnerProfile: string | undefined
): SessionTileWorkspaceScope {
  return {
    ...(options?.workspaceScope ?? { workspaceMode: 'sessions' }),
    ...(capturedRoute && !options?.workspaceScope?.ownerRoute ? { ownerRoute: capturedRoute } : {}),
    ...(legacyOwnerProfile ? { ownerProfile: legacyOwnerProfile } : {})
  }
}

function resolveTileCreateTarget(options: OpenNewSessionTileOptions | undefined, activateGateway: boolean) {
  const projectOwnerProfile =
    options?.profile === undefined && typeof options?.cwd === 'string' ? (projectProfile() ?? undefined) : undefined

  const optionProfile = options?.profile ?? projectOwnerProfile

  const explicitTarget =
    optionProfile !== undefined || options?.cwd !== undefined || options?.workspaceScope?.ownerRoute !== undefined

  const defaultTarget = options?.route === undefined && !explicitTarget ? defaultNewSessionTarget() : null
  const capturedRoute = resolveTileCapturedRoute(options, defaultTarget, projectOwnerProfile, optionProfile)
  const activeProfile = normalizeProfileKey($activeGatewayProfile.get())

  const requestedProfile = normalizeProfileKey(
    optionProfile || defaultTarget?.profile || $newChatProfile.get() || activeProfile
  )

  const legacyOwnerProfile = resolveLegacyTileOwnerProfile(options, capturedRoute, requestedProfile)
  const workspaceScope = buildTileWorkspaceScope(options, capturedRoute, legacyOwnerProfile)
  const cwd = resolveTileCwd(options?.cwd, capturedRoute, requestedProfile)
  const includeComposerSelection = options?.includeComposerSelection ?? workspaceScope.workspaceMode !== 'bots'

  const profileFallback =
    !capturedRoute && !activateGateway && requestedProfile !== activeProfile ? requestedProfile : undefined

  return {
    capturedRoute,
    cwd,
    includeComposerSelection,
    legacyOwnerProfile,
    legacyRouteIntent: options?.route === null || defaultTarget?.route === null,
    profileFallback,
    requestedProfile,
    workspaceScope
  }
}

function recordCreatedTileOwnerHold(
  stored: string | undefined,
  capturedRoute: AgentProfileRoute | null,
  fallbackOwner: string | undefined
): void {
  if (!stored) {
    return
  }

  if (capturedRoute) {
    setSessionOwnerHint(stored, capturedRoute)
    holdSessionOwnerUntilForeground(stored, capturedRoute)

    return
  }

  if (fallbackOwner) {
    holdSessionOwnerUntilForeground(stored, fallbackOwner)
  }
}

function mountCreatedSessionTile(params: {
  capturedRoute: AgentProfileRoute | null
  created: SessionCreateResponse
  dir: TileDock
  listed: boolean
  options: OpenNewSessionTileOptions | undefined
  requestedProfile: string
  stored: string
  updateSessionState: OpenNewSessionTileDeps['updateSessionState']
  workspaceScope: SessionTileWorkspaceScope
}): void {
  const { capturedRoute, created, dir, listed, options, requestedProfile, stored, updateSessionState, workspaceScope } =
    params

  markSessionCreatedThisRun(stored)

  if (listed) {
    upsertOptimisticSession(created, stored, null, null, null, undefined, capturedRoute)
  } else {
    upsertUnlistedSessionOwner(created, stored, capturedRoute)
  }

  const runtimeInfo = applyRuntimeInfo(created.info, backgroundRuntimeOptions(capturedRoute, requestedProfile))
  updateSessionState(created.session_id, state => (runtimeInfo ? { ...state, ...runtimeInfo } : state), stored)

  if (options?.migrateDraftFrom) {
    migrateSessionDraft(options.migrateDraftFrom, stored)
  }

  openSessionTile(stored, dir, options?.anchor, options?.before, workspaceScope)
  patchSessionTile(stored, { runtimeId: created.session_id })

  if (dir === 'center' && runtimeInfo?.cwd) {
    setCurrentCwdTransient(runtimeInfo.cwd)
    setWorkspaceCwdOwner(stored)
  }

  focusOpenSession(stored, workspaceScope)

  if (listed) {
    broadcastSessionsChanged()
  }
}

/** Create a fresh session and open it as a tile — leaves the primary chat alone.
 *  Returns the created stored session id, or `null` when aborted or failed. */
export async function runOpenNewSessionTile(
  deps: OpenNewSessionTileDeps,
  dir: TileDock = 'right',
  options?: OpenNewSessionTileOptions
): Promise<null | string> {
  const { copy, requestGateway, updateSessionState } = deps
  const listed = options?.listed ?? true
  const activateGateway = options?.activateGateway ?? true

  try {
    const target = resolveTileCreateTarget(options, activateGateway)
    setCurrentCwdExplicit(typeof options?.cwd === 'string')

    const params = {
      ...(await desktopSessionCreateParams(
        target.cwd,
        target.capturedRoute,
        target.requestedProfile,
        target.legacyRouteIntent,
        target.includeComposerSelection,
        { activateGateway }
      )),
      request_id: randomUuid()
    }

    const releaseCreateLease = await retainCreateTargetLease(target.capturedRoute, target.profileFallback)
    let created: SessionCreateResponse
    let stored: string | undefined

    try {
      created = await createGatewaySession(target.capturedRoute, params, requestGateway, {
        profileFallback: target.profileFallback
      })
      stored = created.stored_session_id
      recordCreatedTileOwnerHold(stored, target.capturedRoute, target.legacyOwnerProfile || target.profileFallback)
    } finally {
      releaseCreateLease()
    }

    if (!stored) {
      await closeOrphanedSession(target.capturedRoute, target.profileFallback, created.session_id, requestGateway)
      notify({ kind: 'error', title: copy.sessionUnavailable, message: copy.createSessionFailed })

      return null
    }

    if (
      options?.beforeOpen &&
      !(await options.beforeOpen({ runtimeId: created.session_id, storedSessionId: stored }))
    ) {
      await closeOrphanedSession(target.capturedRoute, target.profileFallback, created.session_id, requestGateway)
      releaseSessionOwnerHold(stored)

      return null
    }

    mountCreatedSessionTile({
      capturedRoute: target.capturedRoute,
      created,
      dir,
      listed,
      options,
      requestedProfile: target.requestedProfile,
      stored,
      updateSessionState,
      workspaceScope: target.workspaceScope
    })

    return stored
  } catch (error) {
    notifyError(error, copy.createSessionFailed)

    return null
  }
}
