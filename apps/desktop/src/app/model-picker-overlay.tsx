import { useStore } from '@nanostores/react'
import { useQueryClient } from '@tanstack/react-query'
import { useCallback } from 'react'

import { $draftModelOverride, draftOwnerKey, isMatchingDraftOverride } from '@/app/chat/draft-profile-state'
import { useModelControls } from '@/app/session/hooks/use-model-controls'
import type { ModelSelection } from '@/app/shell/model-menu-panel'
import { ModelPickerDialog } from '@/components/model-picker'
import type { HermesGateway } from '@/hermes'
import { resolveModelPickerOwner } from '@/lib/model-picker-owner'
import { useStoreSelector } from '@/lib/use-session-slice'
import { completeFlow } from '@/store/desktop-metrics'
import { $newChatProfile, $newChatRoute, currentNewChatIntent } from '@/store/profile'
import {
  $activeSessionId,
  $currentModel,
  $currentProvider,
  $gatewayState,
  $modelPickerOpen,
  $selectedStoredSessionId,
  $sessions,
  setModelPickerOpen
} from '@/store/session'
import { $focusedStoredSessionId } from '@/store/session-focus'
import { requestForSessionProfile } from '@/store/session-request-router'
import { $focusedRuntimeId, $focusedSessionState, $sessionTiles, knownOwnerForSession } from '@/store/session-states'

interface ModelPickerOverlayProps {
  gateway?: HermesGateway
  onSelect: (selection: ModelSelection) => void
  ownerConnectionId?: string
  profile: string
  requestGateway: <T = unknown>(method: string, params?: Record<string, unknown>) => Promise<T>
}

export function ModelPickerOverlay({
  gateway,
  onSelect,
  ownerConnectionId,
  profile,
  requestGateway
}: ModelPickerOverlayProps) {
  const queryClient = useQueryClient()
  const primarySessionId = useStore($activeSessionId)
  const selectedStoredSessionId = useStore($selectedStoredSessionId)
  const primaryModel = useStore($currentModel)
  const primaryProvider = useStore($currentProvider)
  const focusedRuntimeId = useStore($focusedRuntimeId)
  const focusedStoredSessionId = useStore($focusedStoredSessionId)
  const sessionTiles = useStore($sessionTiles)
  const newChatProfile = useStore($newChatProfile)
  const newChatRoute = useStore($newChatRoute)
  const draftModelOverride = useStore($draftModelOverride)
  const sessions = useStore($sessions)
  // `$focusedSessionState` is a projection of `$sessionStates`, republished on
  // EVERY message delta — and this overlay is mounted app-wide. Only two
  // fields are read off it, so subscribing to the whole object re-rendered
  // this component (and the un-memoized closed dialog below) per token while
  // the focused session streamed. Select each scalar so an unchanged
  // model/provider bails out instead — same fix as the statusbar (#72163).
  const focusedModel = useStoreSelector($focusedSessionState, state => state?.model ?? null)
  const focusedProvider = useStoreSelector($focusedSessionState, state => state?.provider ?? null)
  const gatewayOpen = useStore($gatewayState) === 'open'
  const open = useStore($modelPickerOpen)

  // Subscribe to sessions so newly upserted rows recompute live primary ownership.
  void sessions.length

  const pickerOwner = resolveModelPickerOwner({
    ambientConnectionId: ownerConnectionId,
    ambientProfile: profile,
    focusedStoredSessionId,
    primaryDraftProfile: newChatProfile,
    primaryDraftRoute: newChatRoute,
    primaryLiveOwner: selectedStoredSessionId
      ? knownOwnerForSession(primarySessionId ?? selectedStoredSessionId)
      : undefined,
    selectedStoredSessionId,
    sessionTiles
  })

  const activeOwnerScope = pickerOwner.ownerScope ?? pickerOwner.route

  const requestPickerGateway = useCallback(
    <T,>(method: string, params?: Record<string, unknown>): Promise<T> =>
      requestForSessionProfile<T>(activeOwnerScope, requestGateway, method, params),
    [activeOwnerScope, requestGateway]
  )

  const { selectModel: selectFocusedModel } = useModelControls({
    cacheOwnerConnectionId: pickerOwner.connectionId,
    cacheProfile: pickerOwner.profile,
    queryClient,
    requestGateway: requestPickerGateway
  })

  // Prefer the focused tile's runtime when the overlay opens from a tile that
  // lacked a live menu (gateway closed → fallback path).
  const sessionId = focusedRuntimeId ?? primarySessionId

  const draftOwner = pickerOwner.isolatedDraft ? draftOwnerKey(pickerOwner.profile, pickerOwner.connectionId) : ''

  const matchingDraftOverride = pickerOwner.isolatedDraft
    ? isMatchingDraftOverride(draftModelOverride, draftOwner, currentNewChatIntent())
    : null

  const currentModel = pickerOwner.isolatedDraft
    ? (matchingDraftOverride?.model ?? '')
    : focusedRuntimeId && focusedModel !== null
      ? focusedModel
      : primaryModel

  const currentProvider = pickerOwner.isolatedDraft
    ? (matchingDraftOverride?.provider ?? '')
    : focusedRuntimeId && focusedProvider !== null
      ? focusedProvider
      : primaryProvider

  if (!gatewayOpen) {
    return null
  }

  return (
    <ModelPickerDialog
      currentModel={currentModel}
      currentProvider={currentProvider}
      gw={activeOwnerScope ? undefined : gateway}
      onOpenChange={setModelPickerOpen}
      onSelect={selection => {
        completeFlow('model_picker')

        if (pickerOwner.isolatedDraft) {
          const intentRevision = currentNewChatIntent()
          const prev = isMatchingDraftOverride($draftModelOverride.get(), draftOwner, intentRevision)

          $draftModelOverride.set({
            ...(prev ?? { ownerKey: draftOwner }),
            intentRevision,
            model: selection.model,
            ownerKey: draftOwner,
            provider: selection.provider
          })

          return
        }

        ;(activeOwnerScope ? selectFocusedModel : onSelect)({ ...selection, sessionId })
      }}
      open={open}
      ownerConnectionId={pickerOwner.connectionId}
      profile={pickerOwner.profile}
      request={activeOwnerScope ? requestPickerGateway : undefined}
      sessionId={sessionId}
      setupProfile={pickerOwner.route?.profile ?? pickerOwner.profile}
    />
  )
}
