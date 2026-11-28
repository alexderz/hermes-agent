import { SESSION_ROW_AREAS, Tip, host, queryClient, useQuery, useValue } from '@hermes/plugin-sdk'
import { useEffect, useState } from 'react'
import { jsx, jsxs } from 'react/jsx-runtime'

const PATH_RE = /^[MmLlHhVvCcSsQqTtAaZz0-9.,+\-\s]+$/
const COLORS = {
  teal: { icon: '#2dd4bf', label: '#94d2cb' },
  amethyst: { icon: '#c084fc', label: '#c9a7eb' },
  sapphire: { icon: '#38bdf8', label: '#9dc5dc' },
  emerald: { icon: '#34d399', label: '#86e0b8' },
  amber: { icon: '#f59e0b', label: '#f3c97b' },
  rose: { icon: '#fb7185', label: '#f6a6b2' },
}
const COLOR_NAMES = new Set(Object.keys(COLORS))

export const COLOR_PALETTE = COLORS

export const BUILTIN_ICONS = {
  'project-owner': {
    paths: ['M2.2 12.5h11.6l1-7.2-3.3 2.5L8 3.2 4.5 7.8 1.2 5.3l1 7.2z'],
    circles: [],
    color: 'teal',
    strokeWidth: '1.6',
  },
  orchestrator: {
    paths: [
      'M4.6 8h9.2',
      'M4.3 7.1L13 3.2',
      'M4.3 8.9L13 12.8',
      'M11.6 6.2L13.8 8l-2.2 1.8',
      'M10.7 2.5l2.5.6-.8 2.4',
      'M10.7 13.5l2.5-.6-.8-2.4',
    ],
    circles: [{ cx: 3, cy: 8, r: 1.6 }],
    color: 'amethyst',
    strokeWidth: '1.55',
  },
}

export const HEXAGON = {
  paths: ['M8 2l5.2 3v6L8 14l-5.2-3V5L8 2z'],
  circles: [],
  color: 'sapphire',
  strokeWidth: '1.55',
}

const BADGE_STYLE = {
  display: 'inline-flex',
  alignItems: 'center',
  gap: '4px',
  fontSize: '11.5px',
  fontWeight: 500,
  lineHeight: 1,
  flexShrink: 0,
  minWidth: 0,
}

function finiteIn(value, low, high) {
  return typeof value === 'number' && Number.isFinite(value) && value >= low && value <= high
}

export function validateIconSpec(spec) {
  if (!spec || typeof spec !== 'object' || Array.isArray(spec)) return null
  const allowed = new Set(['paths', 'circles', 'color', 'source', 'strokeWidth', 'stroke_width'])
  for (const key of Object.keys(spec)) {
    if (!allowed.has(key)) return null
  }
  const paths = spec.paths
  if (!Array.isArray(paths) || paths.length < 1 || paths.length > 8) return null
  const cleanPaths = []
  for (const item of paths) {
    if (typeof item !== 'string' || item.length < 1 || item.length > 256 || !PATH_RE.test(item)) {
      return null
    }
    cleanPaths.push(item)
  }
  const rawCircles = spec.circles == null ? [] : spec.circles
  if (!Array.isArray(rawCircles) || rawCircles.length > 4) return null
  const circles = []
  for (const item of rawCircles) {
    if (!item || typeof item !== 'object' || Array.isArray(item)) return null
    const keys = Object.keys(item)
    if (keys.length !== 3 || !keys.includes('cx') || !keys.includes('cy') || !keys.includes('r')) {
      return null
    }
    if (!finiteIn(item.cx, 0, 16) || !finiteIn(item.cy, 0, 16) || !finiteIn(item.r, 0.2, 6)) {
      return null
    }
    circles.push({ cx: item.cx, cy: item.cy, r: item.r })
  }
  const color = spec.color == null ? 'sapphire' : spec.color
  if (typeof color !== 'string' || !COLOR_NAMES.has(color)) return null
  return { paths: cleanPaths, circles, color }
}

function lookupAssignment(state, sessionId) {
  if (!state || !sessionId) return null
  const assignments = state.assignments || {}
  if (Object.prototype.hasOwnProperty.call(assignments, sessionId)) {
    return assignments[sessionId]
  }
  const mapped = (state.active_segment_to_root || {})[sessionId]
  if (mapped && Object.prototype.hasOwnProperty.call(assignments, mapped)) {
    return assignments[mapped]
  }
  return null
}

function shortLabel(name, narrow) {
  if (!narrow) return name
  if (name === 'project-owner') return 'owner'
  if (name === 'orchestrator') return 'orch'
  return name
}

function labelMaxWidth(name, narrow) {
  if (!narrow) return '112px'
  if (name === 'project-owner' || name === 'orchestrator') return null
  return '72px'
}

function roleIcon(state, name) {
  const roles = (state && state.roles) || []
  for (const role of roles) {
    if (role && role.name === name) return role.icon || null
  }
  return null
}

function chooseIcon(name, icon) {
  if (icon && icon.source === 'custom') {
    const custom = validateIconSpec(icon)
    if (custom) return { spec: custom, strokeWidth: '1.55' }
  }
  const builtin = BUILTIN_ICONS[name]
  if (builtin) return { spec: builtin, strokeWidth: builtin.strokeWidth }
  const loose = icon ? validateIconSpec(icon) : null
  if (loose && (!icon.source || icon.source === 'custom')) {
    return { spec: loose, strokeWidth: '1.55' }
  }
  return { spec: HEXAGON, strokeWidth: HEXAGON.strokeWidth }
}

export function resolveBadge(state, sessionId, narrow) {
  const entry = lookupAssignment(state, sessionId)
  if (!entry || !entry.role) return null
  const name = String(entry.role)
  const label = shortLabel(name, !!narrow)
  const icon = roleIcon(state, name)
  if (entry.invalid_reason) {
    const reason = String(entry.invalid_reason)
    const tip = `Role ${name} invalid: ${reason}`
    return {
      name,
      label,
      invalid: true,
      tip,
      aria: tip,
      iconColor: '#fb7185',
      labelColor: '#fb7185',
      labelMaxWidth: labelMaxWidth(name, !!narrow),
      paths: [],
      circles: [],
      strokeWidth: '1.55',
    }
  }
  const chosen = chooseIcon(name, icon)
  const tone = COLORS[chosen.spec.color] || COLORS.sapphire
  const tip = `Role: ${name}`
  return {
    name,
    label,
    invalid: false,
    tip,
    aria: tip,
    iconColor: tone.icon,
    labelColor: tone.label,
    labelMaxWidth: labelMaxWidth(name, !!narrow),
    paths: chosen.spec.paths,
    circles: chosen.spec.circles || [],
    strokeWidth: chosen.strokeWidth,
  }
}

function iconElement(model) {
  const children = []
  model.paths.forEach((d, index) => {
    children.push(jsx('path', { d, key: `p${index}` }))
  })
  model.circles.forEach((circle, index) => {
    children.push(jsx('circle', {
      cx: circle.cx,
      cy: circle.cy,
      r: circle.r,
      fill: 'currentColor',
      stroke: 'none',
      key: `c${index}`,
    }))
  })
  return jsxs('svg', {
    viewBox: '0 0 16 16',
    width: '13',
    height: '13',
    fill: 'none',
    stroke: 'currentColor',
    strokeWidth: model.strokeWidth,
    strokeLinecap: 'round',
    strokeLinejoin: 'round',
    style: { color: model.iconColor, flexShrink: 0 },
    children,
  })
}

export function renderBadge(model) {
  if (!model) return null
  const labelStyle = {
    color: model.labelColor,
    overflow: 'hidden',
    textOverflow: 'ellipsis',
    whiteSpace: 'nowrap',
    minWidth: 0,
  }
  if (model.labelMaxWidth) labelStyle.maxWidth = model.labelMaxWidth
  const children = []
  if (model.invalid) {
    children.push(jsx('span', { style: { color: '#fb7185' }, children: '!' }))
  } else {
    children.push(iconElement(model))
  }
  children.push(jsx('span', { style: labelStyle, children: model.label }))
  return jsx(Tip, {
    label: model.tip,
    children: jsxs('span', {
      style: BADGE_STYLE,
      'aria-label': model.aria,
      children,
    }),
  })
}

export function useNarrowViewport() {
  const query = '(max-width: 420px)'
  const [narrow, setNarrow] = useState(() => {
    if (typeof window === 'undefined' || !window.matchMedia) return false
    return window.matchMedia(query).matches
  })
  useEffect(() => {
    if (typeof window === 'undefined' || !window.matchMedia) return undefined
    const media = window.matchMedia(query)
    const onChange = () => setNarrow(media.matches)
    onChange()
    if (media.addEventListener) media.addEventListener('change', onChange)
    else if (media.addListener) media.addListener(onChange)
    return () => {
      if (media.removeEventListener) media.removeEventListener('change', onChange)
      else if (media.removeListener) media.removeListener(onChange)
    }
  }, [])
  return narrow
}

export function RoleBadge({ sessionId }) {
  const profile = useValue(host.state.profile)
  const query = useQuery({
    queryKey: ['session-roles', 'state', profile],
    queryFn: () => host.request('plugin.session-roles.state', {}),
    staleTime: 15000,
    refetchInterval: 60000,
  }) || {}
  const narrow = useNarrowViewport()
  try {
    if (query.isError || query.isLoading || !query.data) return null
    return renderBadge(resolveBadge(query.data, sessionId, narrow))
  } catch (err) {
    return null
  }
}

const plugin = {
  id: 'session-roles',
  name: 'Session Roles',
  register(ctx) {
    const invalidate = () => {
      queryClient.invalidateQueries({ queryKey: ['session-roles', 'state'] })
    }
    ctx.onEvent('plugin.session-roles.assignments.changed', invalidate)
    ctx.onEvent('plugin.session-roles.roles.changed', invalidate)
    ctx.register({
      id: 'session-roles.badge',
      area: SESSION_ROW_AREAS.trailing,
      data: {
        render: ({ sessionId }) => jsx(RoleBadge, { sessionId }),
      },
    })
  },
}

export default plugin
