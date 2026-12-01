import type { ReactNode } from 'react'

import type { SessionDotState } from '@/store/session-dot-state'

/**
 * Session-row decoration surface — the seams a plugin can decorate a sidebar
 * session row through, with the SAME registry schema as every other surface
 * (statusbar, composer, panes):
 *
 *   render areas (`data`):  sessionRow.lead      — replaces the status dot
 *                                                  inside the fixed lead cell
 *                                                  (falls back to the dot on
 *                                                  null/error)
 *                           sessionRow.leading   — inline right after the
 *                                                  status dot / drag handle
 *                           sessionRow.trailing  — inline before the row's
 *                                                  hover actions cluster
 *
 * Core keeps ownership of the row's layout, gestures, and labels. `leading` /
 * `trailing` AUGMENT a row with a small decoration; `lead` lets a plugin
 * substitute the status glyph (e.g. a role icon tinted with the dot's status
 * and project colour) while failing open to the default dot.
 */

export const SESSION_ROW_AREAS = {
  lead: 'sessionRow.lead',
  leading: 'sessionRow.leading',
  trailing: 'sessionRow.trailing'
} as const

/** Props handed to a session-row decoration's `render`. */
export interface SessionRowSlotProps {
  /** The STORED (durable) id of the session the row renders — the lineage root,
   *  not the live id. Auto-compression rotates the live id, so a plugin that
   *  remembers `session.id` decorates the row until the next compaction and then
   *  silently stops matching; the durable id is the one `host.sessions.*` and
   *  core's own pin/reorder address (see `sessionPinId`). */
  sessionId: string
}

/** Payload of a `sessionRow.leading` / `sessionRow.trailing` contribution. */
export interface SessionRowSlotContribution {
  /** Renders the decoration, or `null` to leave the row untouched. Mounted as
   *  a component inside the contribution error boundary, so it can subscribe
   *  to its own stores; a throw degrades to an inline error, not a dead row. */
  render: (props: SessionRowSlotProps) => ReactNode
}

/** Props handed to a `sessionRow.lead` contribution's `render`. */
export interface SessionRowLeadProps extends SessionRowSlotProps {
  /** Resolved live status state painted by `SessionStatusDot`. */
  dotState: SessionDotState
  /** Default status dot (or next lead contribution) — return when declining a row. */
  fallback: ReactNode
  /** Resolved project/override colour hex when any, else `null`. */
  projectColor: null | string
  /** Localized status description for non-idle states, undefined when idle. */
  statusLabel?: string
}

/** Payload of a `sessionRow.lead` contribution's `data`. */
export interface SessionRowLeadContribution {
  /** Renders a replacement lead glyph, or returns `null` / `props.fallback` to
   *  keep the default status dot (or defer to the next lead contribution). */
  render: (props: SessionRowLeadProps) => ReactNode
}
