import { useStore } from '@nanostores/react'
import { type CSSProperties, type RefObject, useLayoutEffect, useMemo } from 'react'

import {
  type ChatVisualIdentityMotif,
  resolveChatVisualIdentity,
  type ResolvedChatVisualIdentity
} from '@/lib/chat-visual-identity'
import { $chatVisualIdentity } from '@/store/chat-visual-identity'
import { $sessions, sessionMatchesStoredId } from '@/store/session'
import { $sessionColorById, sessionColorFor } from '@/store/session-color'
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

/** Background wallpaper + ambient jewel-tone wash (Layer 1) and 4px left edge stripe (Layer 2). */
export function ChatVisualIdentityLayers({ identity }: { identity: ResolvedChatVisualIdentity }) {
  return (
    <>
      <div aria-hidden="true" className="cvi-edge-stripe" data-slot="chat-identity-stripe" />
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
  const sessions = useStore($sessions)
  const colorById = useStore($sessionColorById)
  const { renderedMode } = useTheme()

  return useMemo(() => {
    if (!sessionId || strength === 'off') {
      return null
    }

    const session = sessions.find(row => sessionMatchesStoredId(row, sessionId)) ?? null
    const projectColor = session ? (sessionColorFor(session) ?? null) : (colorById[sessionId] ?? null)

    return resolveChatVisualIdentity({
      mode: renderedMode,
      projectColor,
      session,
      sessionId,
      strength
    })
  }, [colorById, renderedMode, sessionId, sessions, strength])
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

    zone.setAttribute('data-chat-identity', identity.strength)

    for (const [key, value] of entries) {
      zone.style.setProperty(key, value)
    }

    return () => {
      zone.removeAttribute('data-chat-identity')

      for (const [key] of entries) {
        zone.style.removeProperty(key)
      }
    }
  }, [active, identity, surfaceRef])
}
