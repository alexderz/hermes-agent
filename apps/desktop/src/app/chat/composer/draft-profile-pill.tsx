import { useStore } from '@nanostores/react'
import { useMemo, useRef, useState } from 'react'

import { resolveCrossProfileRoute, retargetTileDraftProfile } from '@/app/chat/draft-profile-state'
import { type SessionView, useSessionView } from '@/app/chat/session-view'
import { useUnservedProfiles } from '@/app/chat/sidebar/unserved-profiles'
import { retargetPrimaryDraftProfile } from '@/app/chat/tile-draft-retarget'
import { composerFloatingPill } from '@/components/chat/composer-dock'
import { useOnboardingChatActive } from '@/components/onboarding/first-run/assembly'
import { Codicon } from '@/components/ui/codicon'
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuRadioGroup,
  DropdownMenuRadioItem,
  DropdownMenuTrigger
} from '@/components/ui/dropdown-menu'
import { releaseTypingFocus } from '@/components/ui/keyboard-first'
import { ProfileGlyph } from '@/components/ui/profile-glyph'
import { Tip } from '@/components/ui/tooltip'
import { useI18n } from '@/i18n'
import { triggerHaptic } from '@/lib/haptics'
import { Loader2 } from '@/lib/icons'
import { resolveProfileColor } from '@/lib/profile-color'
import { cn } from '@/lib/utils'
import { freshDraftScope } from '@/store/composer'
import { $queuedPromptsBySession } from '@/store/composer-queue'
import {
  $activeGatewayProfile,
  $newChatProfile,
  $newChatRoute,
  $profileColors,
  $profileOrder,
  $profiles,
  type AgentProfileRoute,
  normalizeProfileKey,
  profileLabel,
  sortByProfileOrder
} from '@/store/profile'
import { $sessions, knownSessionOwner, ownerLookupSessionRows, sessionMatchesStoredId } from '@/store/session'
import { $sessionTiles, type SessionTile } from '@/store/session-states'
import type { ProfileInfo } from '@/types/hermes'

import { useSwitchSendTarget } from './send-target-hint'

function hasQueuedDraftPrompts(
  queuedPrompts: Record<string, unknown[]>,
  isPrimary: boolean,
  storedId: null | string,
  runtimeId: null | string
): boolean {
  if (storedId && queuedPrompts[storedId]?.length) {
    return true
  }

  if (runtimeId && queuedPrompts[runtimeId]?.length) {
    return true
  }

  return isPrimary && Boolean(queuedPrompts[freshDraftScope()]?.length)
}

function isUntouchedDraftSurface(params: {
  awaitingResponse: boolean
  busy: boolean
  hasQueued: boolean
  isPrimary: boolean
  listedInSessions: boolean
  messagesEmpty: boolean
  runtimeId: null | string
  storedId: null | string
  tile: SessionTile | undefined
}): boolean {
  if (!params.messagesEmpty || params.busy || params.awaitingResponse || params.hasQueued) {
    return false
  }

  if (params.isPrimary) {
    return !params.runtimeId && !params.storedId
  }

  const { tile } = params

  return Boolean(
    tile &&
    params.runtimeId &&
    !tile.error &&
    (tile.workspaceMode ?? 'sessions') === 'sessions' &&
    !params.listedInSessions
  )
}

function resolveCurrentDraftProfileKey(params: {
  activeGatewayProfile: string
  draftProfile: null | string
  draftRoute: AgentProfileRoute | null
  isPrimary: boolean
  storedId: null | string
  tile: SessionTile | undefined
}): string {
  if (params.isPrimary) {
    return normalizeProfileKey(
      params.draftRoute?.targetProfile ||
        params.draftRoute?.profile ||
        params.draftProfile ||
        params.activeGatewayProfile
    )
  }

  const tileOwner =
    params.tile?.ownerRoute ??
    (params.storedId ? knownSessionOwner(ownerLookupSessionRows(), params.storedId) : undefined)

  const ownerProfile =
    tileOwner && typeof tileOwner === 'object' ? tileOwner.targetProfile || tileOwner.profile : tileOwner

  return normalizeProfileKey(ownerProfile || params.tile?.ownerProfile || params.activeGatewayProfile)
}

function useDraftProfileViewState(view: SessionView) {
  const runtimeId = useStore(view.$runtimeId)
  const storedId = useStore(view.$storedId)
  const messagesEmpty = useStore(view.$messagesEmpty)
  const busy = useStore(view.$busy)
  const awaitingResponse = useStore(view.$awaitingResponse)
  const profiles = useStore($profiles)
  const order = useStore($profileOrder)
  const activeGatewayProfile = useStore($activeGatewayProfile)
  const draftProfile = useStore($newChatProfile)
  const draftRoute = useStore($newChatRoute)
  const sessions = useStore($sessions)
  const tiles = useStore($sessionTiles)
  const queuedPrompts = useStore($queuedPromptsBySession)
  const onboarding = useOnboardingChatActive()
  const switchSendTarget = useSwitchSendTarget()
  const unserved = useUnservedProfiles(profiles)

  const servedProfiles = useMemo(() => {
    const defaultProfile = profiles.find(profile => profile.is_default)

    const named = sortByProfileOrder(
      profiles.filter(profile => !profile.is_default),
      order
    )

    const ordered = defaultProfile ? [defaultProfile, ...named] : named

    return ordered.filter(profile => !unserved.has(normalizeProfileKey(profile.name)))
  }, [order, profiles, unserved])

  const isPrimary = view.kind === 'primary'
  const tile = !isPrimary && storedId ? tiles.find(candidate => candidate.storedSessionId === storedId) : undefined
  const listedInSessions = Boolean(storedId && sessions.some(session => sessionMatchesStoredId(session, storedId)))
  const hasQueued = hasQueuedDraftPrompts(queuedPrompts, isPrimary, storedId, runtimeId)

  const untouched = isUntouchedDraftSurface({
    awaitingResponse,
    busy,
    hasQueued,
    isPrimary,
    listedInSessions,
    messagesEmpty,
    runtimeId,
    storedId,
    tile
  })

  const visible = servedProfiles.length > 1 && !onboarding && !switchSendTarget && untouched

  const currentProfileKey = resolveCurrentDraftProfileKey({
    activeGatewayProfile,
    draftProfile,
    draftRoute,
    isPrimary,
    storedId,
    tile
  })

  return { currentProfileKey, isPrimary, runtimeId, servedProfiles, storedId, visible }
}

function DraftProfileMenuItems({
  colors,
  servedProfiles
}: {
  colors: Record<string, string>
  servedProfiles: readonly ProfileInfo[]
}) {
  return (
    <>
      {servedProfiles.map(profile => {
        const key = normalizeProfileKey(profile.name)

        return (
          <DropdownMenuRadioItem className="min-w-0" key={profile.name} value={key}>
            <span className="flex min-w-0 items-center gap-1.5">
              <ProfileGlyph
                aria-hidden="true"
                color={resolveProfileColor(profile.name, colors)}
                isDefault={profile.is_default}
                name={profile.name}
              />
              <span className="truncate">{profileLabel(profile)}</span>
            </span>
          </DropdownMenuRadioItem>
        )
      })}
    </>
  )
}

/**
 * Pre-first-message profile selector floating above the composer on untouched
 * 0-message drafts (primary or session tile). Lets the user aim a new session
 * at any served profile without switching the sidebar or wiping open tabs, and
 * locks/hides deterministically the instant the first message is sent.
 */
export function DraftProfilePill() {
  const { t } = useI18n()
  const view = useSessionView()
  const colors = useStore($profileColors)
  const { currentProfileKey, isPrimary, runtimeId, servedProfiles, storedId, visible } = useDraftProfileViewState(view)
  const [open, setOpen] = useState(false)
  const [switching, setSwitching] = useState(false)
  const switchingRef = useRef(false)

  if (!visible) {
    return null
  }

  const activeProfileInfo = servedProfiles.find(profile => normalizeProfileKey(profile.name) === currentProfileKey)
  const currentLabel = activeProfileInfo ? profileLabel(activeProfileInfo) : currentProfileKey
  const ariaLabel = t.composer.draftProfile?.(currentLabel) ?? `Session profile: ${currentLabel}`
  const tooltipLabel = t.composer.chooseDraftProfile ?? 'Choose profile for new session'

  const handleOpenChange = (next: boolean) => {
    setOpen(next)

    if (!next) {
      releaseTypingFocus()
    }
  }

  const handleSelect = (nextValue: string) => {
    const targetKey = normalizeProfileKey(nextValue)

    if (!nextValue || targetKey === currentProfileKey || switchingRef.current) {
      return
    }

    triggerHaptic('selection')
    const targetRoute = resolveCrossProfileRoute(targetKey)

    if (isPrimary) {
      retargetPrimaryDraftProfile(targetKey, targetRoute)

      return
    }

    if (!storedId || !runtimeId) {
      return
    }

    switchingRef.current = true
    setSwitching(true)
    setOpen(false)

    void retargetTileDraftProfile({
      runtimeId,
      storedSessionId: storedId,
      targetProfile: targetKey,
      targetRoute
    }).finally(() => {
      switchingRef.current = false
      setSwitching(false)
    })
  }

  return (
    <DropdownMenu onOpenChange={handleOpenChange} open={open}>
      <Tip label={tooltipLabel} side="top">
        <DropdownMenuTrigger asChild>
          <button
            aria-busy={switching || undefined}
            aria-label={ariaLabel}
            className={cn(composerFloatingPill, 'max-w-48 disabled:pointer-events-none disabled:opacity-60')}
            data-slot="draft-profile-picker"
            disabled={switching}
            type="button"
          >
            {switching ? (
              <Loader2 aria-hidden="true" className="size-3 shrink-0 animate-spin" />
            ) : (
              <ProfileGlyph
                aria-hidden="true"
                color={resolveProfileColor(currentProfileKey, colors)}
                isDefault={currentProfileKey === 'default'}
                name={currentProfileKey}
              />
            )}
            <span className="truncate">{currentLabel}</span>
            <Codicon aria-hidden="true" className="shrink-0 opacity-60" name="chevron-down" size="0.75rem" />
          </button>
        </DropdownMenuTrigger>
      </Tip>
      <DropdownMenuContent
        align="start"
        className="min-w-44 max-w-64"
        collisionPadding={8}
        onCloseAutoFocus={event => event.preventDefault()}
        side="top"
      >
        <DropdownMenuRadioGroup onValueChange={handleSelect} value={currentProfileKey}>
          <DraftProfileMenuItems colors={colors} servedProfiles={servedProfiles} />
        </DropdownMenuRadioGroup>
      </DropdownMenuContent>
    </DropdownMenu>
  )
}
