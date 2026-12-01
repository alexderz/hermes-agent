import { SESSION_ROW_AREAS, Tip, host, queryClient, useQuery, useValue } from '@hermes/plugin-sdk'
import { jsx, jsxs } from 'react/jsx-runtime'

const PATH_RE = /^[MmLlHhVvCcSsQqTtAaZz0-9.,+\-\s]+$/
const COLORS = {
  teal: { icon: '#2dd4bf' },
  amethyst: { icon: '#c084fc' },
  sapphire: { icon: '#38bdf8' },
  emerald: { icon: '#34d399' },
  amber: { icon: '#f59e0b' },
  rose: { icon: '#fb7185' },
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
  justifyContent: 'center',
  lineHeight: 1,
  flexShrink: 0,
}

const INVALID_STYLE = {
  color: '#fb7185',
  fontSize: '12px',
  fontWeight: 700,
  lineHeight: 1,
  width: '13px',
  textAlign: 'center',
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

export function resolveBadge(state, sessionId) {
  const entry = lookupAssignment(state, sessionId)
  if (!entry || !entry.role) return null
  const name = String(entry.role)
  const icon = roleIcon(state, name)
  if (entry.invalid_reason) {
    const reason = String(entry.invalid_reason)
    const tip = `Role ${name} invalid: ${reason}`
    return {
      name,
      invalid: true,
      tip,
      aria: tip,
      iconColor: '#fb7185',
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
    invalid: false,
    tip,
    aria: tip,
    iconColor: tone.icon,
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
    'aria-hidden': 'true',
    viewBox: '0 0 16 16',
    width: '13',
    height: '13',
    fill: 'none',
    stroke: 'currentColor',
    strokeWidth: model.strokeWidth,
    strokeLinecap: 'round',
    strokeLinejoin: 'round',
    style: { color: model.iconColor, display: 'block', flexShrink: 0 },
    children,
  })
}

export function renderBadge(model) {
  if (!model) return null
  const glyph = model.invalid
    ? jsx('span', { 'aria-hidden': 'true', style: INVALID_STYLE, children: '!' })
    : iconElement(model)
  return jsx(Tip, {
    label: model.tip,
    children: jsx('span', {
      style: BADGE_STYLE,
      'aria-label': model.aria,
      children: glyph,
    }),
  })
}

export function RoleBadge({ sessionId }) {
  const profile = useValue(host.state.profile)
  const query = useQuery({
    queryKey: ['session-roles', 'state', profile],
    queryFn: () => host.request('plugin.session-roles.state', {}),
    staleTime: 15000,
    refetchInterval: 60000,
  }) || {}
  try {
    if (query.isError || query.isLoading || !query.data) return null
    return renderBadge(resolveBadge(query.data, sessionId))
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
      area: SESSION_ROW_AREAS.leading,
      data: {
        render: ({ sessionId }) => jsx(RoleBadge, { sessionId }),
      },
    })
  },
}

export default plugin
