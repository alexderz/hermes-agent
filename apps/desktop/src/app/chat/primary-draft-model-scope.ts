import { useStore } from '@nanostores/react'
import { useMemo } from 'react'

import type { ModelMenuHostProps } from '@/app/shell/use-model-menu-controller'
import { $activeConnectionId } from '@/store/connections'
import { type ModelPreset, modelPresetServiceTier } from '@/store/model-presets'
import {
  $activeGatewayProfile,
  $newChatProfile,
  $newChatRoute,
  type AgentProfileRoute,
  currentNewChatIntent,
  normalizeProfileKey
} from '@/store/profile'
import { $sessions } from '@/store/session'
import { isSessionOwnerRoute, requestForSessionProfile, type SessionOwnerScope } from '@/store/session-request-router'
import { knownOwnerForSession } from '@/store/session-states'

import {
  $draftModelOverride,
  clearDraftModelOverride,
  type DraftModelOverride,
  draftOwnerKey,
  isMatchingDraftOverride
} from './draft-profile-state'
import type { SessionView } from './session-view'
import { useChatBarState } from './use-chat-bar-state'

type GatewayRequestFn = <T>(method: string, params?: Record<string, unknown>) => Promise<T>

export interface PrimaryDraftModelScope {
  clearDraftModel?: () => void
  connectionId: string | undefined
  kind: 'draft' | 'live'
  override?: DraftModelOverride | null
  ownerScope: SessionOwnerScope
  patchDraftPreset?: (patch: ModelPreset) => void
  profile: string
  selectDraftModel?: (selection: { model: string; provider: string }) => Promise<boolean>
}

export function routeModelRequestForOwner(
  ownerScope: SessionOwnerScope,
  fallbackRequest: GatewayRequestFn | undefined
): GatewayRequestFn | undefined {
  if (!fallbackRequest) {
    return undefined
  }

  return <T>(method: string, params?: Record<string, unknown>): Promise<T> =>
    requestForSessionProfile<T>(ownerScope, fallbackRequest, method, params)
}

function mergeDraftOverride(ownerKey: string, patch: Partial<DraftModelOverride>): void {
  const intentRevision = currentNewChatIntent()
  const prev = isMatchingDraftOverride($draftModelOverride.get(), ownerKey, intentRevision)

  $draftModelOverride.set({
    ...(prev ?? { ownerKey }),
    ...patch,
    intentRevision,
    ownerKey
  })
}

function applyDraftPresetPatch(ownerKey: string, patch: ModelPreset): void {
  const tier = modelPresetServiceTier(patch)
  const fast = tier === undefined ? undefined : tier !== 'normal'

  mergeDraftOverride(ownerKey, {
    ...(patch.effort !== undefined ? { effort: patch.effort } : {}),
    ...(tier !== undefined ? { fast, serviceTier: tier } : {})
  })
}

function resolveUncreatedPrimaryModelScope(params: {
  activeConnectionId: null | string
  activeProfileKey: string
  draftModelOverride: DraftModelOverride | null
  newChatProfile: null | string
  newChatRoute: AgentProfileRoute | null
}): null | PrimaryDraftModelScope {
  const { activeConnectionId, activeProfileKey, draftModelOverride, newChatProfile, newChatRoute } = params

  const draftProfile = normalizeProfileKey(
    newChatRoute?.targetProfile || newChatRoute?.profile || newChatProfile || activeProfileKey
  )

  const draftConnectionId = newChatRoute ? newChatRoute.connectionId : undefined

  const crossConnection = Boolean(
    newChatRoute && activeConnectionId && newChatRoute.connectionId !== activeConnectionId
  )

  if (draftProfile === activeProfileKey && !crossConnection) {
    return null
  }

  const ownerKey = draftOwnerKey(draftProfile, draftConnectionId)
  const matchingOverride = isMatchingDraftOverride(draftModelOverride, ownerKey, currentNewChatIntent())

  return {
    clearDraftModel: clearDraftModelOverride,
    connectionId: draftConnectionId,
    kind: 'draft',
    override: matchingOverride,
    ownerScope: newChatRoute ?? draftProfile,
    patchDraftPreset: patch => applyDraftPresetPatch(ownerKey, patch),
    profile: draftProfile,
    selectDraftModel: selection => {
      mergeDraftOverride(ownerKey, { model: selection.model, provider: selection.provider })

      return Promise.resolve(true)
    }
  }
}

function resolveLivePrimaryModelScope(params: {
  activeConnectionId: null | string
  activeProfileKey: string
  sessionId: null | string
}): null | PrimaryDraftModelScope {
  const owner = knownOwnerForSession(params.sessionId)

  if (!owner) {
    return null
  }

  if (isSessionOwnerRoute(owner)) {
    const ownerProfile = normalizeProfileKey(owner.targetProfile || owner.profile)

    if (
      ownerProfile === params.activeProfileKey &&
      (!params.activeConnectionId || owner.connectionId === params.activeConnectionId)
    ) {
      return null
    }

    return {
      connectionId: owner.connectionId,
      kind: 'live',
      ownerScope: owner,
      profile: ownerProfile
    }
  }

  const ownerProfile = normalizeProfileKey(owner)

  if (ownerProfile === params.activeProfileKey) {
    return null
  }

  return {
    connectionId: undefined,
    kind: 'live',
    ownerScope: ownerProfile,
    profile: ownerProfile
  }
}

/**
 * When the primary chat surface targets a profile/connection different from the
 * active foreground gateway — either on an untouched blank draft retargeted via
 * `DraftProfilePill` / profile `+`, or on a live cross-profile primary session —
 * return its isolated model-options scope so `ChatView`, `ModelMenuPanel`, and
 * `ReasoningMenuPanel` query and display that profile's catalog instead of the
 * active gateway's sticky model. Returns `null` for tiles and same-profile views.
 */
export function usePrimaryDraftModelScope(view: SessionView): null | PrimaryDraftModelScope {
  const isPrimary = view.kind === 'primary'
  const runtimeId = useStore(view.$runtimeId)
  const storedId = useStore(view.$storedId)
  const activeGatewayProfile = useStore($activeGatewayProfile)
  const activeConnectionId = useStore($activeConnectionId)
  const newChatProfile = useStore($newChatProfile)
  const newChatRoute = useStore($newChatRoute)
  const draftModelOverride = useStore($draftModelOverride)
  const sessions = useStore($sessions)

  return useMemo(() => {
    if (!isPrimary) {
      return null
    }

    const activeProfileKey = normalizeProfileKey(activeGatewayProfile)

    if (!runtimeId && !storedId) {
      return resolveUncreatedPrimaryModelScope({
        activeConnectionId,
        activeProfileKey,
        draftModelOverride,
        newChatProfile,
        newChatRoute
      })
    }

    // Subscribe to sessions so newly upserted optimistic rows recompute ownership.
    void sessions.length

    return resolveLivePrimaryModelScope({
      activeConnectionId,
      activeProfileKey,
      sessionId: runtimeId ?? storedId
    })
  }, [
    activeConnectionId,
    activeGatewayProfile,
    draftModelOverride,
    isPrimary,
    newChatProfile,
    newChatRoute,
    runtimeId,
    sessions,
    storedId
  ])
}

export function applyPrimaryModelScopeToMenuProps(
  props: ModelMenuHostProps,
  primaryModelScope: null | PrimaryDraftModelScope,
  routedRequestGateway: GatewayRequestFn
): ModelMenuHostProps {
  if (!primaryModelScope) {
    return props
  }

  const isDraft = primaryModelScope.kind === 'draft'
  const override = primaryModelScope.override

  return {
    ...props,
    ...(isDraft
      ? {
          draftPresetOverride: {
            effort: override?.effort ?? '',
            fast: override?.fast ?? false,
            serviceTier: override?.serviceTier ?? ''
          },
          onPatchDraftPreset: primaryModelScope.patchDraftPreset
        }
      : {}),
    gateway: undefined,
    isolatePrimary: true,
    onSelectModel:
      isDraft && primaryModelScope.selectDraftModel ? primaryModelScope.selectDraftModel : props.onSelectModel,
    ownerConnectionId: primaryModelScope.connectionId,
    profile: primaryModelScope.profile,
    requestGateway: routedRequestGateway,
    selectedOverride: isDraft
      ? override?.model
        ? { model: override.model, provider: override.provider ?? '' }
        : null
      : props.selectedOverride
  }
}

export function usePrimaryScopedChatBarState(view: SessionView, params: Parameters<typeof useChatBarState>[0]) {
  const primaryModelScope = usePrimaryDraftModelScope(view)

  const requestModelOptionsForOwner = useMemo(
    () =>
      primaryModelScope
        ? routeModelRequestForOwner(primaryModelScope.ownerScope, params.requestModelOptionsForOwner)
        : params.requestModelOptionsForOwner,
    [primaryModelScope, params.requestModelOptionsForOwner]
  )

  const isolatedDraftModel = useMemo(() => {
    if (params.isolatedDraftModel) {
      return params.isolatedDraftModel
    }

    if (primaryModelScope?.kind !== 'draft') {
      return null
    }

    const override = primaryModelScope.override

    return {
      effort: override?.effort ?? '',
      fast: override?.fast ?? false,
      model: override?.model ?? '',
      pinned: Boolean(override?.model),
      provider: override?.provider ?? '',
      serviceTier: override?.serviceTier ?? ''
    }
  }, [params.isolatedDraftModel, primaryModelScope])

  const effectiveProfile = primaryModelScope?.profile ?? params.modelOptionsProfile

  const chatBarState = useChatBarState({
    ...params,
    gateway: primaryModelScope ? null : params.gateway,
    isolatedDraftModel,
    modelOptionsOwnerConnectionId: primaryModelScope
      ? primaryModelScope.connectionId
      : params.modelOptionsOwnerConnectionId,
    modelOptionsProfile: effectiveProfile,
    requestModelOptionsForOwner
  })

  return { chatBarState, effectiveProfile }
}
