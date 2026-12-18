import { useStore } from '@nanostores/react'
import { type CSSProperties, type RefObject, useLayoutEffect, useMemo } from 'react'

import {
  type ChatVisualIdentityMotif,
  resolveChatVisualIdentity,
  type ResolvedChatVisualIdentity
} from '@/lib/chat-visual-identity'
import { useProjectSessionPriority } from '@/lib/project-session-order'
import { useStoresSelector } from '@/lib/use-session-slice'
import { $chatVisualIdentity } from '@/store/chat-visual-identity'
import {
  $sessionColorById,
  $sessionColorOverrides,
  findKnownSessionById,
  KNOWN_SESSION_STORES,
  SESSION_COLOR_SUBSCRIPTION_STORES,
  sessionColorResolutionFor
} from '@/store/session-color'
import { useTheme } from '@/themes/context'

export function ChatIdentityMotifSvg({
  motif,
  strokeWidth = 2
}: {
  motif: ChatVisualIdentityMotif
  strokeWidth?: number
}) {
  return (
    <svg
      aria-hidden="true"
      fill="none"
      stroke="currentColor"
      strokeLinecap="round"
      strokeLinejoin="round"
      strokeWidth={strokeWidth}
      viewBox="0 0 48 48"
    >
      {motif.shapes.map((shape, index) =>
        shape.kind === 'path' ? (
          <path d={shape.d} key={index} />
        ) : (
          <circle
            cx={shape.cx}
            cy={shape.cy}
            fill={shape.filled ? 'currentColor' : undefined}
            key={index}
            r={shape.r}
            stroke={shape.filled ? 'none' : undefined}
          />
        )
      )}
    </svg>
  )
}

/** Colored header motif medallion rendered beside the active chat title / tabs. */
export function ChatIdentityMedallion({ identity }: { identity: ResolvedChatVisualIdentity }) {
  return (
    <span
      aria-hidden="true"
      className="cvi-header-medallion"
      data-color-source={identity.colorSource}
      data-motif={identity.motif.id}
      data-slot="chat-identity-medallion"
      style={
        {
          '--cvi-hex': identity.hex,
          '--cvi-rgb': identity.rgb
        } as CSSProperties
      }
      title={`${identity.colorName} · ${identity.motif.name}`}
    >
      <ChatIdentityMotifSvg motif={identity.motif} strokeWidth={2} />
    </span>
  )
}

/** Background wallpaper + ambient jewel-tone wash (Layer 1) and a thin complete frame (Layer 2). */
export function ChatVisualIdentityLayers({ identity }: { identity: ResolvedChatVisualIdentity }) {
  return (
    <>
      <div aria-hidden="true" className="cvi-frame" data-slot="chat-identity-frame" />
      <div aria-hidden="true" className="cvi-backdrop" data-slot="chat-identity-backdrop">
        <div className="cvi-ambient-wash" data-slot="chat-identity-wash" />
        <div
          className="cvi-wallpaper-tile"
          data-motif={identity.motif.id}
          data-slot="chat-identity-wallpaper"
          style={{ backgroundImage: identity.tileUrl }}
        />
      </div>
    </>
  )
}

/** Resolve the live visual identity for a chat session id (or null when off / blank draft). */
export function useChatVisualIdentity(sessionId: null | string | undefined): ResolvedChatVisualIdentity | null {
  const strength = useStore($chatVisualIdentity)
  const session = useStoresSelector(KNOWN_SESSION_STORES, () => (sessionId ? findKnownSessionById(sessionId) : null))
  const encodedColor = useStoresSelector(SESSION_COLOR_SUBSCRIPTION_STORES, () => {
    if (!sessionId) {
      return ''
    }

    const currentSession = findKnownSessionById(sessionId)

    if (currentSession) {
      const resolution = sessionColorResolutionFor(currentSession)

      return resolution ? `${resolution.source}\0${resolution.color}` : ''
    }

    const overrideColor = $sessionColorOverrides.get()[sessionId]?.trim()

    if (overrideColor) {
      return `override\0${overrideColor}`
    }

    const fallbackColor = $sessionColorById.get()[sessionId]?.trim()

    return fallbackColor ? `project\0${fallbackColor}` : ''
  })
  const projectSessionPriority = useProjectSessionPriority()
  const { renderedMode } = useTheme()

  return useMemo(() => {
    if (!sessionId || strength === 'off') {
      return null
    }

    const sep = encodedColor.indexOf('\0')
    const colorSource = sep >= 0 ? encodedColor.slice(0, sep) : ''
    const projectColor = sep >= 0 ? encodedColor.slice(sep + 1) : null
    const isCanonicalProjectSession =
      colorSource === 'override' || Boolean(session && projectSessionPriority && projectSessionPriority(session) > 0)

    return resolveChatVisualIdentity({
      isCanonicalProjectSession,
      mode: renderedMode,
      projectColor,
      session,
      sessionId,
      strength
    })
  }, [encodedColor, projectSessionPriority, renderedMode, session, sessionId, strength])
}

/** Mirror the active visible chat's `--cvi-*` vars & attribute onto its enclosing `[data-tree-group]`
 *  so the zone's top header bar (`[data-panel-header]` / `.portal-simple-panel-toggle-wrap`) inherits
 *  the exact active chat tint without touching inactive kept-alive tabs. */
export function useSyncZoneChatVisualIdentity(
  surfaceRef: RefObject<HTMLDivElement | null>,
  identity: ResolvedChatVisualIdentity | null,
  active: boolean
): void {
  useLayoutEffect(() => {
    if (!active || !identity) {
      return
    }

    const zone = surfaceRef.current?.closest<HTMLElement>('[data-tree-group]')

    if (!zone) {
      return
    }

    const entries = Object.entries(identity.cssVars)
    const tree = zone.closest<HTMLElement>('[data-slot="layout-tree"]')

    zone.setAttribute('data-chat-identity', identity.strength)
    tree?.setAttribute('data-has-chat-identity', '')

    for (const [key, value] of entries) {
      zone.style.setProperty(key, value)
    }

    return () => {
      zone.removeAttribute('data-chat-identity')

      if (tree && !tree.querySelector('[data-chat-identity]')) {
        tree.removeAttribute('data-has-chat-identity')
      }

      for (const [key] of entries) {
        zone.style.removeProperty(key)
      }
    }
  }, [active, identity, surfaceRef])
}
