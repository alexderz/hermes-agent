import * as pluginSdk from '@hermes/plugin-sdk'
import { jsx, jsxs } from 'react/jsx-runtime'

const { PROJECT_SESSION_ORDER_AREA, SESSION_ROW_AREAS, Tip, host, queryClient, useQuery, useValue } = pluginSdk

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

export const BUILTIN_ICONS = {
  owner: {
    paths: ['M2.2 12.5h11.6l1-7.2-3.3 2.5L8 3.2 4.5 7.8 1.2 5.3l1 7.2z'],
    circles: [],
    color: 'teal',
    strokeWidth: '1.6',
  },
  manager: {
    paths: ['M8 1.8L9.9 6.1L14.2 8L9.9 9.9L8 14.2L6.1 9.9L1.8 8L6.1 6.1z'],
    circles: [],
    color: 'amethyst',
    strokeWidth: '1.55',
  },
  worker: {
    paths: [
      'M6.8 1.8h2.4l.4 1.6 1.3.7 1.5-.6 1.2 2.1-1.2 1.1v2.6l1.2 1.1-1.2 2.1-1.5-.6-1.3.7-.4 1.6H6.8l-.4-1.6-1.3-.7-1.5.6-1.2-2.1 1.2-1.1V6.7L2.4 5.6l1.2-2.1 1.5.6 1.3-.7z M10 8a2 2 0 1 0-4 0 2 2 0 1 0 4 0z',
    ],
    circles: [],
    color: 'emerald',
    strokeWidth: '1.55',
  },
  chief: {
    paths: ['M8 1.8L14.2 7.2H12.4V13.8H3.6V7.2H1.8z'],
    circles: [],
    color: 'amber',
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
  delegating: 'var(--ui-accent)',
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

/** Option C (Quiet Idle + Crisp Active): map SessionStatusDot state, project
 *  colour, and role colour onto icon colour, fill, stroke weight, opacity, and
 *  hub style. A set project colour still wins for idle project sessions.
 *  Standalone chats (no project colour) idle in the role colour, including a
 *  profile override from role-meta, before quaternary. Live states keep
 *  DOT_STATE_COLOR. */
export function resolveDotTone(dotState, projectColor, roleColor) {
  const state = typeof dotState === 'string' && dotState ? dotState : 'idle'
  const roleFallback = typeof roleColor === 'string' && roleColor ? roleColor : 'var(--ui-text-quaternary)'
  const color = state === 'idle' ? projectColor || roleFallback : DOT_STATE_COLOR[state] || projectColor || roleFallback
  if (state === 'needs-input' || state === 'working' || state === 'unread') {
    return { color, filled: true, strokeWidth: '1.65', opacity: 1, hubHollow: false, isLiveStatus: true }
  }
  if (state === 'stalled' || state === 'delegating' || state === 'background' || state === 'draft') {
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

function lookupAssignmentInMap(assignments, segments, sessionId) {
  if (!sessionId) return null
  const map = assignments && typeof assignments === 'object' ? assignments : {}
  if (Object.prototype.hasOwnProperty.call(map, sessionId)) {
    return map[sessionId]
  }
  const segMap = segments && typeof segments === 'object' ? segments : {}
  const mapped = Object.prototype.hasOwnProperty.call(segMap, sessionId) ? segMap[sessionId] : null
  if (mapped && Object.prototype.hasOwnProperty.call(map, mapped)) {
    return map[mapped]
  }
  return null
}

function lookupAssignment(state, sessionId) {
  if (!state || typeof state !== 'object' || !sessionId) return null
  return lookupAssignmentInMap(state.assignments, state.active_segment_to_root, sessionId)
}

function normalizeProfileName(value) {
  return typeof value === 'string' && value.trim() ? value.trim() : 'default'
}

function normalizeConnectionName(value) {
  const trimmed = typeof value === 'string' ? value.trim() : ''
  return !trimmed || trimmed === 'local' ? 'local' : trimmed
}

export function stateQueryKey(connection, profile) {
  return ['session-roles', 'state', normalizeConnectionName(connection), normalizeProfileName(profile)]
}

const NO_CONNECTION_ATOM = {
  get() {
    return null
  },
  listen() {
    return () => {}
  },
}

function candidateSessionIds(session) {
  if (!session || typeof session !== 'object') return []
  const ids = []
  const push = (value) => {
    if (typeof value === 'string') {
      const trimmed = value.trim()
      if (trimmed && !ids.includes(trimmed)) ids.push(trimmed)
    }
  }
  push(session._lineage_root_id)
  push(session.id)
  if (Array.isArray(session._lineage_ids)) {
    for (const alias of session._lineage_ids) push(alias)
  }
  return ids
}

export function lookupAssignmentForSession(state, session, options) {
  if (!state || typeof state !== 'object' || !session || typeof session !== 'object') return null
  const opts = options || {}
  const activeProfile = normalizeProfileName(opts.activeProfile)
  const activeConnection = normalizeConnectionName(opts.activeConnection)
  const rowConnection = typeof session.connection_id === 'string' ? session.connection_id.trim() : ''
  if (rowConnection && normalizeConnectionName(rowConnection) !== activeConnection) {
    return null
  }
  const sessionProfile = normalizeProfileName(session.profile)
  const ids = candidateSessionIds(session)
  if (ids.length === 0) return null

  const profiles = state.profiles
  if (profiles && typeof profiles === 'object' && !Array.isArray(profiles)) {
    if (!Object.prototype.hasOwnProperty.call(profiles, sessionProfile)) return null
    const bucket = profiles[sessionProfile]
    if (!bucket || typeof bucket !== 'object') return null
    for (const id of ids) {
      const entry = lookupAssignmentInMap(bucket.assignments, bucket.active_segment_to_root, id)
      if (entry) return entry
    }
    return null
  }

  for (const id of ids) {
    const entry = lookupAssignment(state, id)
    if (!entry) continue
    const entryProfile = normalizeProfileName(entry.profile || activeProfile)
    if (entryProfile === sessionProfile) return entry
  }
  return null
}

export function resolveProjectSessionPriority(state, session, options) {
  const entry = lookupAssignmentForSession(state, session, options)
  return entry && entry.role === 'owner' ? 1 : 0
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
  // A multiplexed sibling row carries its own profile's icon. Launch rows do not,
  // and keep resolving through this home's role list.
  const icon = entry.icon || roleIcon(state, name)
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
      circles: [],
      strokeWidth: '1.55',
    }
  }
  const chosen = chooseIcon(name, icon)
  const palette = COLORS[chosen.spec.color]
  const roleColor = palette ? palette.icon : ''
  const tone = resolveDotTone(opts.dotState, opts.projectColor, roleColor)
  const baseTip = `Role: ${name}`
  const tip = statusLabel ? `${baseTip} · ${statusLabel}` : baseTip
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
    paths: chosen.spec.paths,
    circles: chosen.spec.circles || [],
    strokeWidth: tone.strokeWidth,
  }
}

function iconElement(model) {
  const children = []
  model.paths.forEach((d, index) => {
    const fillClosed = model.filled && CLOSED_PATH_RE.test(d)
    const props = fillClosed
      ? { d, fill: 'currentColor', fillOpacity: '0.88', fillRule: 'evenodd' }
      : { d }
    children.push(jsx('path', props, `p${index}`))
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
  const connection = useValue((host.state && host.state.connectionId) || NO_CONNECTION_ATOM)
  const query = useQuery({
    queryKey: stateQueryKey(connection, profile),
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

function readAtom(atomLike, fallback) {
  try {
    return atomLike && typeof atomLike.get === 'function' ? atomLike.get() : fallback
  } catch {
    return fallback
  }
}

const plugin = {
  id: 'session-roles',
  name: 'Session Roles',
  register(ctx) {
    const orderListeners = new Set()
    let upstreamDisposers = []
    let lastNotifiedData
    let snapshotConn
    let snapshotProf
    let snapshotData
    let snapshotToken = 0

    const activeProfile = () => normalizeProfileName(readAtom(host && host.state && host.state.profile, 'default'))
    const activeConnection = () => normalizeConnectionName(readAtom(host && host.state && host.state.connectionId, null))
    const currentStateData = () =>
      queryClient && typeof queryClient.getQueryData === 'function'
        ? queryClient.getQueryData(stateQueryKey(activeConnection(), activeProfile()))
        : undefined
    const getOrderSnapshot = () => {
      const conn = activeConnection()
      const prof = activeProfile()
      const data = currentStateData()
      if (conn !== snapshotConn || prof !== snapshotProf || data !== snapshotData) {
        snapshotConn = conn
        snapshotProf = prof
        snapshotData = data
        snapshotToken += 1
      }
      return snapshotToken
    }
    const gatewayOpen = () => {
      const atomLike = host && host.state && host.state.gateway
      if (!atomLike || typeof atomLike.get !== 'function') return true
      return readAtom(atomLike, 'open') === 'open'
    }
    const notifyOrder = () => {
      for (const listener of [...orderListeners]) {
        try {
          listener()
        } catch {
          // Isolate listener errors.
        }
      }
    }
    const notifyIfDataChanged = () => {
      const nextData = currentStateData()
      if (nextData !== lastNotifiedData) {
        lastNotifiedData = nextData
        notifyOrder()
      }
    }
    const ensureOrderState = (force) => {
      if (!gatewayOpen()) return
      if (!queryClient || typeof queryClient.fetchQuery !== 'function') return
      const key = stateQueryKey(activeConnection(), activeProfile())
      try {
        Promise.resolve(
          queryClient.fetchQuery({
            queryKey: key,
            queryFn: () => host.request('plugin.session-roles.state', {}),
            staleTime: force ? 0 : 15000,
          })
        ).catch(() => undefined)
      } catch {
        // Non-fatal: normal ordering applies when role state is unavailable.
      }
    }
    const attachUpstream = () => {
      lastNotifiedData = currentStateData()
      const disposers = []
      const cache = queryClient && typeof queryClient.getQueryCache === 'function' ? queryClient.getQueryCache() : null
      if (cache && typeof cache.subscribe === 'function') {
        disposers.push(
          cache.subscribe((event) => {
            if (!event || (event.type !== 'updated' && event.type !== 'removed')) return
            const key = event.query && event.query.queryKey
            if (Array.isArray(key) && key[0] === 'session-roles' && key[1] === 'state') {
              notifyIfDataChanged()
            }
          })
        )
      }
      const profileAtom = host && host.state && host.state.profile
      if (profileAtom && typeof profileAtom.listen === 'function') {
        disposers.push(
          profileAtom.listen(() => {
            lastNotifiedData = currentStateData()
            notifyOrder()
            ensureOrderState(false)
          })
        )
      }
      const connectionAtom = host && host.state && host.state.connectionId
      if (connectionAtom && typeof connectionAtom.listen === 'function') {
        disposers.push(
          connectionAtom.listen(() => {
            lastNotifiedData = currentStateData()
            notifyOrder()
            ensureOrderState(false)
          })
        )
      }
      const gatewayAtom = host && host.state && host.state.gateway
      if (gatewayAtom && typeof gatewayAtom.listen === 'function') {
        disposers.push(
          gatewayAtom.listen((nextState) => {
            if (nextState === 'open') {
              ensureOrderState(false)
            }
          })
        )
      }
      upstreamDisposers = disposers
    }
    const detachUpstream = () => {
      const list = upstreamDisposers
      upstreamDisposers = []
      for (const dispose of list) {
        try {
          if (typeof dispose === 'function') dispose()
        } catch {
          // Ignore teardown errors.
        }
      }
    }
    const subscribeOrder = (listener) => {
      if (typeof listener !== 'function') return () => {}
      orderListeners.add(listener)
      if (orderListeners.size === 1) {
        attachUpstream()
      }
      ensureOrderState(false)
      return () => {
        orderListeners.delete(listener)
        if (orderListeners.size === 0) {
          detachUpstream()
        }
      }
    }
    const projectSessionPriority = (session) => {
      const profile = activeProfile()
      const connection = activeConnection()
      const state = currentStateData()
      return resolveProjectSessionPriority(state, session, {
        activeProfile: profile,
        activeConnection: connection,
      })
    }

    const invalidate = () => {
      queryClient.invalidateQueries({ queryKey: ['session-roles', 'state'] })
      if (orderListeners.size > 0) {
        ensureOrderState(true)
      }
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
    if (PROJECT_SESSION_ORDER_AREA) {
      ctx.register({
        id: 'session-roles.project-order',
        area: PROJECT_SESSION_ORDER_AREA,
        data: {
          getSnapshot: getOrderSnapshot,
          priority: projectSessionPriority,
          subscribe: subscribeOrder,
        },
      })
    }
  },
}

export default plugin
