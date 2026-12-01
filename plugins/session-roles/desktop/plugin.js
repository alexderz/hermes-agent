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

const CLOSED_PATH_RE = /[zZ]\s*$/

const ORCH_FILLED_SHAFTS = ['M4.6 8h8.6', 'M4.3 7.1L12.5 3.4', 'M4.3 8.9L12.5 12.6']
const ORCH_FILLED_HEADS = [
  'M11.3 6.1L14.1 8l-2.8 1.9z',
  'M10.5 2.2l3.1.8-1 2.9z',
  'M10.5 13.8l3.1-.8-1-2.9z',
]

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

const DOT_STATE_COLOR = {
  'needs-input': 'var(--color-amber-500, #f59e0b)',
  working: 'var(--ui-accent)',
  stalled: 'var(--ui-accent)',
  background: 'var(--ui-text-tertiary)',
  unread: 'var(--ui-success)',
  draft: 'var(--ui-text-quaternary)',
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

/** Option C (Quiet Idle + Crisp Active): map SessionStatusDot state and project
 *  colour onto icon colour, fill, stroke weight, opacity, and hub style. */
export function resolveDotTone(dotState, projectColor) {
  const state = typeof dotState === 'string' && dotState ? dotState : 'idle'
  const color = state === 'idle' ? projectColor || 'var(--ui-text-quaternary)' : DOT_STATE_COLOR[state] || projectColor || 'var(--ui-text-quaternary)'
  if (state === 'needs-input' || state === 'working' || state === 'unread') {
    return { color, filled: true, strokeWidth: '1.65', opacity: 1, hubHollow: false, isLiveStatus: true }
  }
  if (state === 'stalled' || state === 'background' || state === 'draft') {
    return {
      color,
      filled: false,
      strokeWidth: '1.25',
      opacity: state === 'stalled' ? 0.62 : 1,
      hubHollow: true,
      isLiveStatus: state !== 'draft',
    }
  }
  return { color, filled: false, strokeWidth: '1.4', opacity: 0.78, hubHollow: false, isLiveStatus: false }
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
    if (custom) return { spec: custom, kind: 'custom' }
  }
  if (Object.prototype.hasOwnProperty.call(BUILTIN_ICONS, name)) {
    return { spec: BUILTIN_ICONS[name], kind: name }
  }
  const loose = icon ? validateIconSpec(icon) : null
  if (loose && (!icon.source || icon.source === 'custom')) {
    return { spec: loose, kind: 'custom' }
  }
  return { spec: HEXAGON, kind: 'fallback' }
}

export function resolveBadge(state, sessionId, options) {
  const entry = lookupAssignment(state, sessionId)
  if (!entry || !entry.role) return null
  const name = String(entry.role)
  const icon = roleIcon(state, name)
  const opts = options || {}
  const statusLabel = opts.statusLabel ? String(opts.statusLabel) : ''
  if (entry.invalid_reason) {
    const reason = String(entry.invalid_reason)
    const baseTip = `Role ${name} invalid: ${reason}`
    const tip = statusLabel ? `${baseTip} · ${statusLabel}` : baseTip
    return {
      name,
      invalid: true,
      tip,
      aria: tip,
      ariaRole: 'status',
      iconColor: '#fb7185',
      opacity: 1,
      filled: false,
      hubHollow: false,
      paths: [],
      filledPaths: [],
      circles: [],
      strokeWidth: '1.55',
    }
  }
  const chosen = chooseIcon(name, icon)
  const tone = resolveDotTone(opts.dotState, opts.projectColor)
  const baseTip = `Role: ${name}`
  const tip = statusLabel ? `${baseTip} · ${statusLabel}` : baseTip
  let paths = chosen.spec.paths
  let filledPaths = []
  let circles = chosen.spec.circles || []
  if (chosen.kind === 'orchestrator') {
    if (tone.filled) {
      paths = ORCH_FILLED_SHAFTS
      filledPaths = ORCH_FILLED_HEADS
      circles = [{ cx: 3, cy: 8, r: 1.85 }]
    } else if (tone.hubHollow) {
      circles = [{ cx: 3, cy: 8, r: 1.6 }]
    } else {
      circles = [{ cx: 3, cy: 8, r: 1.55 }]
    }
  }
  return {
    name,
    invalid: false,
    tip,
    aria: tip,
    ariaRole: tone.isLiveStatus ? 'status' : 'img',
    iconColor: tone.color,
    opacity: tone.opacity,
    filled: tone.filled,
    hubHollow: tone.hubHollow,
    paths,
    filledPaths,
    circles,
    strokeWidth: tone.strokeWidth,
  }
}

function iconElement(model) {
  const children = []
  model.paths.forEach((d, index) => {
    const fillClosed = model.filled && CLOSED_PATH_RE.test(d)
    const props = fillClosed ? { d, fill: 'currentColor', fillOpacity: '0.88' } : { d }
    children.push(jsx('path', props, `p${index}`))
  })
  ;(model.filledPaths || []).forEach((d, index) => {
    children.push(jsx('path', { d, fill: 'currentColor', stroke: 'none' }, `fp${index}`))
  })
  model.circles.forEach((circle, index) => {
    const props = model.hubHollow
      ? { cx: circle.cx, cy: circle.cy, r: circle.r, fill: 'none', stroke: 'currentColor', strokeWidth: '1.3' }
      : { cx: circle.cx, cy: circle.cy, r: circle.r, fill: 'currentColor', stroke: 'none' }
    children.push(jsx('circle', props, `c${index}`))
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
    style: { color: model.iconColor, opacity: model.opacity, display: 'block', flexShrink: 0 },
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
      role: model.ariaRole || 'img',
      'aria-label': model.aria,
      children: glyph,
    }),
  })
}

export function RoleBadge({ sessionId, dotState, projectColor, statusLabel, fallback = null }) {
  const profile = useValue(host.state.profile)
  const query = useQuery({
    queryKey: ['session-roles', 'state', profile],
    queryFn: () => host.request('plugin.session-roles.state', {}),
    staleTime: 15000,
    refetchInterval: 60000,
  }) || {}
  try {
    if (query.isError || query.isLoading || !query.data) return fallback
    const model = resolveBadge(query.data, sessionId, { dotState, projectColor, statusLabel })
    return renderBadge(model) ?? fallback
  } catch (err) {
    return fallback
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
      area: SESSION_ROW_AREAS.lead ?? SESSION_ROW_AREAS.leading,
      data: {
        render: (props) => jsx(RoleBadge, props),
      },
    })
  },
}

export default plugin
