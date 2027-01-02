/**
 * Pure role-lookup and glyph helpers absorbed from the retired session-roles
 * desktop plugin: assignment resolution across profiles/segments, Option C dot
 * tone mapping, icon validation, and owner-first project ordering.
 */

import type {
  ProjectsRoleAssignment,
  ProjectsRoleIconSpec,
  ProjectsRoleProfileState,
  ProjectsRolesState
} from './types'

const PATH_RE = /^[MmLlHhVvCcSsQqTtAaZz0-9.,+\-\s]+$/
const COLOR_NAMES = new Set(['teal', 'amethyst', 'sapphire', 'emerald', 'amber', 'rose'])

export type RoleColorName = 'amber' | 'amethyst' | 'emerald' | 'rose' | 'sapphire' | 'teal'

export const COLOR_PALETTE: Record<RoleColorName, { icon: string }> = {
  teal: { icon: '#2dd4bf' },
  amethyst: { icon: '#c084fc' },
  sapphire: { icon: '#38bdf8' },
  emerald: { icon: '#34d399' },
  amber: { icon: '#f59e0b' },
  rose: { icon: '#fb7185' }
}

export const BUILTIN_ICONS: Record<string, ProjectsRoleIconSpec> = {
  owner: {
    paths: ['M2.2 12.5h11.6l1-7.2-3.3 2.5L8 3.2 4.5 7.8 1.2 5.3l1 7.2z'],
    circles: [],
    color: 'teal',
    strokeWidth: '1.6'
  },
  manager: {
    paths: ['M8 1.8L9.9 6.1L14.2 8L9.9 9.9L8 14.2L6.1 9.9L1.8 8L6.1 6.1z'],
    circles: [],
    color: 'amethyst',
    strokeWidth: '1.55'
  },
  worker: {
    paths: [
      'M6.8 1.8h2.4l.4 1.6 1.3.7 1.5-.6 1.2 2.1-1.2 1.1v2.6l1.2 1.1-1.2 2.1-1.5-.6-1.3.7-.4 1.6H6.8l-.4-1.6-1.3-.7-1.5.6-1.2-2.1 1.2-1.1V6.7L2.4 5.6l1.2-2.1 1.5.6 1.3-.7z M10 8a2 2 0 1 0-4 0 2 2 0 1 0 4 0z'
    ],
    circles: [],
    color: 'emerald',
    strokeWidth: '1.55'
  },
  chief: {
    paths: ['M8 1.8L14.2 7.2H12.4V13.8H3.6V7.2H1.8z'],
    circles: [],
    color: 'amber',
    strokeWidth: '1.55'
  }
}

export const HEXAGON: ProjectsRoleIconSpec = {
  paths: ['M8 2l5.2 3v6L8 14l-5.2-3V5L8 2z'],
  circles: [],
  color: 'sapphire',
  strokeWidth: '1.55'
}

export const CLOSED_PATH_RE = /[zZ]\s*$/

const DOT_STATE_COLOR: Record<string, string> = {
  'needs-input': 'var(--color-amber-500, #f59e0b)',
  working: 'var(--ui-accent)',
  stalled: 'var(--ui-accent)',
  delegating: 'var(--ui-accent)',
  background: 'var(--ui-text-tertiary)',
  unread: 'var(--ui-success)',
  draft: 'var(--ui-text-quaternary)'
}

export interface DotTone {
  color: string
  filled: boolean
  hubHollow: boolean
  isLiveStatus: boolean
  opacity: number
  strokeWidth: string
}

export interface ValidatedIconSpec {
  circles: Array<{ cx: number; cy: number; r: number }>
  color: RoleColorName
  paths: string[]
}

export interface RoleBadgeModel {
  aria: string
  ariaRole: 'img' | 'status'
  circles: Array<{ cx: number; cy: number; r: number }>
  filled: boolean
  hubHollow: boolean
  iconColor: string
  invalid: boolean
  name: string
  opacity: number
  paths: string[]
  strokeWidth: string
  tip: string
}

export interface RoleSessionTarget {
  _lineage_ids?: unknown
  _lineage_root_id?: unknown
  connection_id?: unknown
  id?: unknown
  profile?: unknown
}

export interface RoleLookupOptions {
  activeConnection?: null | string
  activeProfile?: null | string
}

export interface BadgeOptions {
  dotState?: unknown
  projectColor?: null | string
  statusLabel?: string
}

/** Option C (Quiet Idle + Crisp Active): map SessionStatusDot state, project
 *  colour, and role colour onto icon colour, fill, stroke weight, opacity, and
 *  hub style. A set project colour still wins for idle project sessions.
 *  Standalone chats (no project colour) idle in the role colour, including a
 *  profile override from role-meta, before quaternary. Live states keep
 *  DOT_STATE_COLOR. */
export function resolveDotTone(
  dotState: unknown,
  projectColor: null | string | undefined,
  roleColor: null | string | undefined
): DotTone {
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
      isLiveStatus: state !== 'draft'
    }
  }

  return { color, filled: false, strokeWidth: '1.4', opacity: 0.78, hubHollow: false, isLiveStatus: false }
}

function finiteIn(value: unknown, low: number, high: number): value is number {
  return typeof value === 'number' && Number.isFinite(value) && value >= low && value <= high
}

function isPlainObject(value: unknown): value is Record<string, unknown> {
  return Boolean(value) && typeof value === 'object' && !Array.isArray(value)
}

function hasOnlyAllowedIconKeys(record: Record<string, unknown>): boolean {
  const allowed = new Set(['paths', 'circles', 'color', 'source', 'strokeWidth', 'stroke_width'])

  for (const key of Object.keys(record)) {
    if (!allowed.has(key)) {
      return false
    }
  }

  return true
}

function validateIconPaths(value: unknown): string[] | null {
  if (!Array.isArray(value) || value.length < 1 || value.length > 8) {
    return null
  }

  const clean: string[] = []

  for (const item of value) {
    if (typeof item !== 'string' || item.length < 1 || item.length > 256 || !PATH_RE.test(item)) {
      return null
    }

    clean.push(item)
  }

  return clean
}

function validateIconCircle(item: unknown): { cx: number; cy: number; r: number } | null {
  if (!isPlainObject(item)) {
    return null
  }

  const keys = Object.keys(item)
  const required = ['cx', 'cy', 'r']

  if (keys.length !== required.length || !required.every(key => keys.includes(key))) {
    return null
  }

  if (!finiteIn(item.cx, 0, 16) || !finiteIn(item.cy, 0, 16) || !finiteIn(item.r, 0.2, 6)) {
    return null
  }

  return { cx: item.cx, cy: item.cy, r: item.r }
}

function validateIconCircles(value: unknown): Array<{ cx: number; cy: number; r: number }> | null {
  const raw = value == null ? [] : value

  if (!Array.isArray(raw) || raw.length > 4) {
    return null
  }

  const circles: Array<{ cx: number; cy: number; r: number }> = []

  for (const item of raw) {
    const circle = validateIconCircle(item)

    if (!circle) {
      return null
    }

    circles.push(circle)
  }

  return circles
}

function validateIconColor(value: unknown): RoleColorName | null {
  const color = value == null ? 'sapphire' : value

  return typeof color === 'string' && COLOR_NAMES.has(color) ? (color as RoleColorName) : null
}

export function validateIconSpec(spec: unknown): ValidatedIconSpec | null {
  if (!isPlainObject(spec) || !hasOnlyAllowedIconKeys(spec)) {
    return null
  }

  const paths = validateIconPaths(spec.paths)

  if (!paths) {
    return null
  }

  const circles = validateIconCircles(spec.circles)

  if (!circles) {
    return null
  }

  const color = validateIconColor(spec.color)

  if (!color) {
    return null
  }

  return { paths, circles, color }
}

function lookupAssignmentInMap(
  assignments: unknown,
  segments: unknown,
  sessionId: null | string | undefined
): ProjectsRoleAssignment | null {
  if (!sessionId) {
    return null
  }

  const map =
    assignments && typeof assignments === 'object' && !Array.isArray(assignments)
      ? (assignments as Record<string, ProjectsRoleAssignment>)
      : {}

  if (Object.prototype.hasOwnProperty.call(map, sessionId)) {
    return map[sessionId] ?? null
  }

  const segMap =
    segments && typeof segments === 'object' && !Array.isArray(segments) ? (segments as Record<string, unknown>) : {}
  const mapped = Object.prototype.hasOwnProperty.call(segMap, sessionId) ? segMap[sessionId] : null

  if (typeof mapped === 'string' && Object.prototype.hasOwnProperty.call(map, mapped)) {
    return map[mapped] ?? null
  }

  return null
}

export function lookupAssignment(state: null | ProjectsRolesState | undefined, sessionId: string) {
  if (!state || typeof state !== 'object' || !sessionId) {
    return null
  }

  return lookupAssignmentInMap(state.assignments, state.active_segment_to_root, sessionId)
}

export function normalizeProfileName(value: unknown): string {
  return typeof value === 'string' && value.trim() ? value.trim() : 'default'
}

export function normalizeConnectionName(value: unknown): string {
  const trimmed = typeof value === 'string' ? value.trim() : ''

  return !trimmed || trimmed === 'local' ? 'local' : trimmed
}

function candidateSessionIds(session: RoleSessionTarget): string[] {
  const ids: string[] = []
  const push = (value: unknown) => {
    if (typeof value === 'string') {
      const trimmed = value.trim()

      if (trimmed && !ids.includes(trimmed)) {
        ids.push(trimmed)
      }
    }
  }

  push(session._lineage_root_id)
  push(session.id)

  if (Array.isArray(session._lineage_ids)) {
    for (const alias of session._lineage_ids) {
      push(alias)
    }
  }

  return ids
}

function lookupInMapList(
  assignments: unknown,
  segments: unknown,
  ids: readonly string[]
): ProjectsRoleAssignment | null {
  for (const id of ids) {
    const entry = lookupAssignmentInMap(assignments, segments, id)

    if (entry) {
      return entry
    }
  }

  return null
}

function lookupProfileBucket(
  profiles: Record<string, ProjectsRoleProfileState>,
  sessionProfile: string,
  ids: readonly string[]
): ProjectsRoleAssignment | null {
  if (!Object.prototype.hasOwnProperty.call(profiles, sessionProfile)) {
    return null
  }

  const bucket = profiles[sessionProfile]

  if (!bucket || typeof bucket !== 'object') {
    return null
  }

  return lookupInMapList(bucket.assignments, bucket.active_segment_to_root, ids)
}

function lookupFlatProfile(
  state: ProjectsRolesState,
  ids: readonly string[],
  sessionProfile: string,
  activeProfile: string
): ProjectsRoleAssignment | null {
  for (const id of ids) {
    const entry = lookupAssignment(state, id)

    if (entry && normalizeProfileName(entry.profile ?? activeProfile) === sessionProfile) {
      return entry
    }
  }

  return null
}

export function lookupAssignmentForSession(
  state: null | ProjectsRolesState | undefined,
  session: null | RoleSessionTarget | undefined,
  options?: RoleLookupOptions
): ProjectsRoleAssignment | null {
  if (!state || typeof state !== 'object' || !session || typeof session !== 'object') {
    return null
  }

  const opts = options ?? {}
  const activeProfile = normalizeProfileName(opts.activeProfile)
  const activeConnection = normalizeConnectionName(opts.activeConnection)
  const rowConnection = typeof session.connection_id === 'string' ? session.connection_id.trim() : ''

  if (rowConnection && normalizeConnectionName(rowConnection) !== activeConnection) {
    return null
  }

  const sessionProfile = normalizeProfileName(session.profile)
  const ids = candidateSessionIds(session)

  if (ids.length === 0) {
    return null
  }

  const profiles = state.profiles

  if (profiles && typeof profiles === 'object' && !Array.isArray(profiles)) {
    return lookupProfileBucket(profiles, sessionProfile, ids)
  }

  return lookupFlatProfile(state, ids, sessionProfile, activeProfile)
}

export function resolveProjectSessionPriority(
  state: null | ProjectsRolesState | undefined,
  session: null | RoleSessionTarget | undefined,
  options?: RoleLookupOptions
): number {
  const entry = lookupAssignmentForSession(state, session, options)

  return entry && entry.role === 'owner' ? 1 : 0
}

function roleIcon(state: null | ProjectsRolesState | undefined, name: string): null | ProjectsRoleIconSpec {
  const roles = (state && state.roles) || []

  for (const role of roles) {
    if (role && role.name === name) {
      return role.icon || null
    }
  }

  return null
}

function chooseIcon(
  name: string,
  icon: null | ProjectsRoleIconSpec | undefined
): { kind: string; spec: ProjectsRoleIconSpec } {
  if (icon && icon.source === 'custom') {
    const custom = validateIconSpec(icon)

    if (custom) {
      return { spec: custom, kind: 'custom' }
    }
  }

  if (Object.prototype.hasOwnProperty.call(BUILTIN_ICONS, name)) {
    return { spec: BUILTIN_ICONS[name], kind: name }
  }

  const loose = icon ? validateIconSpec(icon) : null

  if (loose && (!icon?.source || icon.source === 'custom')) {
    return { spec: loose, kind: 'custom' }
  }

  return { spec: HEXAGON, kind: 'fallback' }
}

export function resolveBadge(
  state: null | ProjectsRolesState | undefined,
  sessionId: string,
  options?: BadgeOptions
): RoleBadgeModel | null {
  const entry = lookupAssignment(state, sessionId)

  if (!entry || !entry.role) {
    return null
  }

  const name = String(entry.role)
  // A multiplexed sibling row carries its own profile's icon. Launch rows do not,
  // and keep resolving through this home's role list.
  const icon = entry.icon || roleIcon(state, name)
  const opts = options ?? {}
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
      strokeWidth: '1.55'
    }
  }

  const chosen = chooseIcon(name, icon)
  const palette = COLOR_PALETTE[chosen.spec.color as RoleColorName]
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
    paths: chosen.spec.paths || [],
    circles: chosen.spec.circles || [],
    strokeWidth: tone.strokeWidth
  }
}
