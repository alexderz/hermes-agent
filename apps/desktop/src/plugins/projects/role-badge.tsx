/**
 * `SESSION_ROW_AREAS.lead` contribution: renders the assigned role glyph tinted
 * by the live dot state, project colour, and role palette colour. Falls back
 * to the host's default status dot whenever no role applies or state is not
 * hydrated. Never touches `SESSION_ROW_AREAS.leading` or `data-has-status`.
 */

import { Tip, useValue } from '@hermes/plugin-sdk'
import type { CSSProperties, ReactNode } from 'react'

import { CLOSED_PATH_RE, resolveBadge, type RoleBadgeModel } from './roles'
import { $projectsRolesState } from './store'

const BADGE_STYLE: CSSProperties = {
  display: 'inline-flex',
  alignItems: 'center',
  justifyContent: 'center',
  lineHeight: 1,
  flexShrink: 0
}

const INVALID_STYLE: CSSProperties = {
  color: '#fb7185',
  fontSize: '12px',
  fontWeight: 700,
  lineHeight: 1,
  width: '13px',
  textAlign: 'center'
}

function iconElement(model: RoleBadgeModel): ReactNode {
  return (
    <svg
      aria-hidden="true"
      fill="none"
      height="13"
      stroke="currentColor"
      strokeLinecap="round"
      strokeLinejoin="round"
      strokeWidth={model.strokeWidth}
      style={{ color: model.iconColor, opacity: model.opacity, display: 'block', flexShrink: 0 }}
      viewBox="0 0 16 16"
      width="13"
    >
      {model.paths.map((d, index) => {
        const fillClosed = model.filled && CLOSED_PATH_RE.test(d)

        return fillClosed ? (
          <path d={d} fill="currentColor" fillOpacity="0.88" fillRule="evenodd" key={`p${index}`} />
        ) : (
          <path d={d} key={`p${index}`} />
        )
      })}
      {model.circles.map((circle, index) =>
        model.hubHollow ? (
          <circle
            cx={circle.cx}
            cy={circle.cy}
            fill="none"
            key={`c${index}`}
            r={circle.r}
            stroke="currentColor"
            strokeWidth="1.3"
          />
        ) : (
          <circle cx={circle.cx} cy={circle.cy} fill="currentColor" key={`c${index}`} r={circle.r} stroke="none" />
        )
      )}
    </svg>
  )
}

export function renderBadge(model: null | RoleBadgeModel): ReactNode {
  if (!model) {
    return null
  }

  const glyph = model.invalid ? (
    <span aria-hidden="true" style={INVALID_STYLE}>
      !
    </span>
  ) : (
    iconElement(model)
  )

  return (
    <Tip label={model.tip}>
      <span
        aria-label={model.aria}
        data-testid="projects-role-badge"
        role={model.ariaRole || 'img'}
        style={BADGE_STYLE}
      >
        {glyph}
      </span>
    </Tip>
  )
}

export interface ProjectsRoleBadgeProps {
  dotState?: unknown
  fallback?: ReactNode
  projectColor?: null | string
  sessionId: string
  statusLabel?: string
}

export function ProjectsRoleBadge({
  dotState,
  fallback = null,
  projectColor,
  sessionId,
  statusLabel
}: ProjectsRoleBadgeProps): ReactNode {
  const state = useValue($projectsRolesState)

  try {
    if (!state) {
      return fallback
    }

    const model = resolveBadge(state, sessionId, { dotState, projectColor, statusLabel })

    return renderBadge(model) ?? fallback
  } catch {
    return fallback
  }
}
