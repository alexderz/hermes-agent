import { mkdtempSync, readFileSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { pathToFileURL } from 'node:url'

const sourceUrl = new URL('../desktop/plugin.js', import.meta.url)
const source = readFileSync(sourceUrl, 'utf8')
const dir = mkdtempSync(join(tmpdir(), 'session-roles-desktop-'))

writeFileSync(
  join(dir, 'sdk-stub.js'),
  `
export const PROJECT_SESSION_ORDER_AREA = 'projectSession.order'
export const SESSION_ROW_AREAS = {
  lead: 'sessionRow.lead',
  leading: 'sessionRow.leading',
  trailing: 'sessionRow.trailing',
}
export function Tip(props) { return props }
export const host = {
  state: {
    profile: { get() { return globalThis.__PROFILE || 'default' }, listen(fn) { globalThis.__PROFILE_LISTENER = fn; return () => { globalThis.__PROFILE_LISTENER = null } } },
    connectionId: { get() { return globalThis.__CONNECTION ?? null }, listen(fn) { globalThis.__CONN_LISTENER = fn; return () => { globalThis.__CONN_LISTENER = null } } },
    gateway: { get() { return globalThis.__GATEWAY || 'open' }, listen(fn) { globalThis.__GW_LISTENER = fn; return () => { globalThis.__GW_LISTENER = null } } },
  },
  request() { return Promise.resolve(globalThis.__QUERY_DATA) },
}
export const queryClient = {
  invalidateQueries(arg) { globalThis.__INVALIDATED = arg },
  getQueryData(key) { return globalThis.__CACHE_BY_KEY ? globalThis.__CACHE_BY_KEY[JSON.stringify(key)] : globalThis.__QUERY_DATA },
  fetchQuery(opts) {
    globalThis.__FETCHED = (globalThis.__FETCHED || 0) + 1
    globalThis.__LAST_FETCH_KEY = opts.queryKey
    return Promise.resolve(opts.queryFn()).then((data) => {
      if (globalThis.__CACHE_BY_KEY) globalThis.__CACHE_BY_KEY[JSON.stringify(opts.queryKey)] = data
      if (globalThis.__CACHE_LISTENER) globalThis.__CACHE_LISTENER({ type: 'updated', query: { queryKey: opts.queryKey } })
      return data
    })
  },
  getQueryCache() {
    return {
      subscribe(fn) {
        globalThis.__CACHE_LISTENER = fn
        return () => { globalThis.__CACHE_LISTENER = null }
      },
    }
  },
}
export function useQuery(opts) { globalThis.__LAST_USE_QUERY_OPTS = opts; return globalThis.__QUERY }
export function useValue(atom) { return atom.get() }
`,
)
writeFileSync(
  join(dir, 'jsx-stub.js'),
  `
export function jsx(type, props, key) {
  return { type, props: props || {}, key: key ?? props?.key }
}
export function jsxs(type, props, key) {
  return { type, props: props || {}, key: key ?? props?.key }
}
`,
)

const rewritten = source
  .replaceAll("from '@hermes/plugin-sdk'", "from './sdk-stub.js'")
  .replaceAll("from 'react/jsx-runtime'", "from './jsx-stub.js'")
writeFileSync(join(dir, 'plugin.js'), rewritten)

const plugin = await import(pathToFileURL(join(dir, 'plugin.js')).href)
const {
  COLOR_PALETTE,
  BUILTIN_ICONS,
  HEXAGON,
  validateIconSpec,
  resolveDotTone,
  resolveBadge,
  renderBadge,
  RoleBadge,
  lookupAssignmentForSession,
  resolveProjectSessionPriority,
  stateQueryKey,
  default: descriptor,
} = plugin

function assert(cond, message) {
  if (!cond) throw new Error(message)
}

assert(validateIconSpec({ paths: ['M8 2l5.2 3'], color: 'emerald' }).color === 'emerald', 'valid spec')
assert(validateIconSpec({ paths: ['M8 2'], color: null }).color === 'sapphire', 'null color')
assert(validateIconSpec({ paths: ['<script>alert(1)</script>'] }) === null, 'script path')
assert(validateIconSpec({ paths: ['M1e2 3'] }) === null, 'exponent')
assert(validateIconSpec({ paths: ['M1 2'], circles: [{ cx: true, cy: 1, r: 1 }] }) === null, 'bool')
assert(validateIconSpec({ paths: ['M1 2'], onclick: 'no' }) === null, 'unexpected key')
assert(validateIconSpec({ paths: ['M1 2'], circles: [{ cx: 1, cy: 1, r: 0.1 }] }) === null, 'tiny radius')
assert(
  validateIconSpec({
    paths: ['M1 2'],
    circles: [{ cx: 3, cy: 8, r: 1.6 }],
    color: 'amethyst',
    source: 'custom',
    strokeWidth: '1.55',
  }).paths[0] === 'M1 2',
  'rpc envelope',
)

const crown = BUILTIN_ICONS.owner.paths[0]
const star = BUILTIN_ICONS.manager.paths[0]
const gear = BUILTIN_ICONS.worker.paths[0]
const state = {
  assignments: {
    root: { role: 'owner', source: 'explicit', invalid_reason: null },
  },
  roles: [
    {
      name: 'owner',
      icon: { source: 'builtin', paths: ['M0 0'], circles: [], color: 'rose' },
    },
  ],
  active_segment_to_root: { tip: 'root' },
}

// Option C (Quiet Idle + Crisp Active) dot-tone resolution
assert(COLOR_PALETTE.teal.icon === '#2dd4bf', 'palette preserved')
const idleProj = resolveDotTone('idle', '#cf2d56')
assert(idleProj.color === '#cf2d56' && !idleProj.filled && idleProj.opacity === 0.78 && idleProj.strokeWidth === '1.4', 'idle project tone')
const idleNone = resolveDotTone('idle', null)
assert(idleNone.color === 'var(--ui-text-quaternary)' && !idleNone.filled && idleNone.opacity === 0.78, 'idle ungrouped tone')
const idleRole = resolveDotTone('idle', null, '#f59e0b')
assert(idleRole.color === '#f59e0b' && !idleRole.filled && idleRole.opacity === 0.78, 'idle role color when no project')
const idleProjectWins = resolveDotTone('idle', '#cf2d56', '#f59e0b')
assert(idleProjectWins.color === '#cf2d56', 'project color still wins over role color')
const workingIgnoresRole = resolveDotTone('working', null, '#f59e0b')
assert(workingIgnoresRole.color === 'var(--ui-accent)' && workingIgnoresRole.filled, 'working ignores role color')
const needsInputIgnoresRole = resolveDotTone('needs-input', null, '#2dd4bf')
assert(needsInputIgnoresRole.color === 'var(--color-amber-500, #f59e0b)' && needsInputIgnoresRole.filled, 'needs-input ignores role color')
const workingTone = resolveDotTone('working', '#cf2d56')
assert(workingTone.color === 'var(--ui-accent)' && workingTone.filled && workingTone.opacity === 1 && workingTone.strokeWidth === '1.65' && workingTone.isLiveStatus, 'working tone')
const needsInputTone = resolveDotTone('needs-input', '#cf2d56')
assert(needsInputTone.color === 'var(--color-amber-500, #f59e0b)' && needsInputTone.filled && needsInputTone.isLiveStatus, 'needs-input tone')
const unreadTone = resolveDotTone('unread', '#cf2d56')
assert(unreadTone.color === 'var(--ui-success)' && unreadTone.filled && unreadTone.isLiveStatus, 'unread tone')
const stalledTone = resolveDotTone('stalled', '#cf2d56')
assert(stalledTone.color === 'var(--ui-accent)' && !stalledTone.filled && stalledTone.hubHollow && stalledTone.opacity === 0.62 && stalledTone.strokeWidth === '1.25' && stalledTone.isLiveStatus, 'stalled tone')
const delegatingTone = resolveDotTone('delegating', '#cf2d56', '#f59e0b')
assert(delegatingTone.color === 'var(--ui-accent)' && !delegatingTone.filled && delegatingTone.hubHollow && delegatingTone.opacity === 1 && delegatingTone.strokeWidth === '1.25' && delegatingTone.isLiveStatus, 'delegating tone')
const bgTone = resolveDotTone('background', '#cf2d56')
assert(bgTone.color === 'var(--ui-text-tertiary)' && !bgTone.filled && bgTone.hubHollow && bgTone.opacity === 1 && bgTone.isLiveStatus, 'background tone')
const draftTone = resolveDotTone('draft', '#cf2d56')
assert(draftTone.color === 'var(--ui-text-quaternary)' && !draftTone.filled && draftTone.hubHollow && !draftTone.isLiveStatus, 'draft tone')

const owner = resolveBadge(state, 'root', { dotState: 'idle', projectColor: '#cf2d56' })
assert(owner.name === 'owner', 'owner role name')
assert(owner.label === undefined, 'icon only, no text label')
assert(owner.paths[0] === crown, 'locked crown, not rpc geometry')
assert(owner.iconColor === '#cf2d56', 'idle crown inherits project color')
assert(owner.opacity === 0.78 && owner.strokeWidth === '1.4' && !owner.filled, 'quiet idle crown')
assert(owner.ariaRole === 'img', 'idle aria role is img')
assert(resolveBadge(state, 'tip').name === 'owner', 'owner via active segment')
assert(resolveBadge(state, 'missing') === null, 'untagged')

const ownerDelegating = resolveBadge(state, 'root', { dotState: 'delegating', projectColor: '#cf2d56', statusLabel: 'Background running' })
assert(ownerDelegating.iconColor === 'var(--ui-accent)' && !ownerDelegating.filled && ownerDelegating.hubHollow && ownerDelegating.opacity === 1, 'delegating crown active hollow')
assert(ownerDelegating.ariaRole === 'status', 'delegating aria role is status')
assert(ownerDelegating.tip === 'Role: owner · Background running', 'delegating tooltip')

const ownerWorking = resolveBadge(state, 'root', { dotState: 'working', projectColor: '#cf2d56', statusLabel: 'Running' })
assert(ownerWorking.iconColor === 'var(--ui-accent)' && ownerWorking.filled && ownerWorking.opacity === 1, 'working crown active')
assert(ownerWorking.tip === 'Role: owner · Running', 'combined role + status tooltip')
assert(ownerWorking.ariaRole === 'status', 'active aria role is status')
const drawnWorkingCrown = renderBadge(ownerWorking)
assert(drawnWorkingCrown.props.children.props.role === 'status', 'rendered span role status')
const workingPath = drawnWorkingCrown.props.children.props.children.props.children[0]
assert(workingPath.props.fill === 'currentColor' && workingPath.props.fillOpacity === '0.88' && workingPath.props.fillRule === 'evenodd', 'closed crown fills when active')
assert(workingPath.key === 'p0' && workingPath.props.key === undefined, 'key passed as 3rd arg, not inside props')

state.assignments.root.role = null
assert(resolveBadge(state, 'root') === null, 'tombstone')
state.assignments.root.role = 'owner'

state.roles[0].icon = {
  source: 'custom',
  paths: ['M1 1h4', 'M2 2h4v4z'],
  circles: [{ cx: 2, cy: 2, r: 0.4 }],
  color: 'amber',
}
const customActive = resolveBadge(state, 'root', { dotState: 'unread', projectColor: '#cf2d56', statusLabel: 'Finished' })
assert(customActive.paths[0] === 'M1 1h4', 'custom override')
assert(customActive.iconColor === 'var(--ui-success)', 'custom icon inherits dot status color')
assert(customActive.strokeWidth === '1.65', 'active custom stroke')
const customSvgChildren = renderBadge(customActive).props.children.props.children.props.children
assert(customSvgChildren[0].props.fill === undefined, 'open custom path stays stroke-only')
assert(customSvgChildren[1].props.fill === 'currentColor', 'closed custom path fills when active')

state.roles[0].icon = { source: 'custom', paths: ['<bad>'], color: 'amber' }
assert(resolveBadge(state, 'root').paths[0] === crown, 'invalid custom falls back')

state.assignments.reviewer = { role: 'reviewer', source: 'explicit', invalid_reason: null }
state.roles.push({ name: 'reviewer', icon: { source: 'fallback', paths: HEXAGON.paths, color: 'sapphire' } })
const hex = resolveBadge(state, 'reviewer', { dotState: 'idle', projectColor: null })
assert(hex.name === 'reviewer', 'custom slug')
assert(hex.label === undefined, 'no text label on custom role')
assert(hex.paths[0] === HEXAGON.paths[0], 'hexagon')
assert(hex.iconColor === '#38bdf8', 'ungrouped idle uses role color')

state.assignments.reviewer.invalid_reason = 'rendered section is too long.'
const warn = resolveBadge(state, 'reviewer', { dotState: 'needs-input', statusLabel: 'Needs input' })
assert(warn.invalid && warn.iconColor === '#fb7185', 'rose warning')
assert(warn.tip === 'Role reviewer invalid: rendered section is too long. · Needs input', 'warning tip with status')
const warned = renderBadge(warn)
assert(warned.type.name === 'Tip' || warned.props.label === warn.tip, 'tip wrapper')
const bang = warned.props.children.props.children
assert(!Array.isArray(bang), 'single invalid glyph, no text sibling')
assert(bang.props.children === '!', 'bang')
assert(bang.props['aria-hidden'] === 'true', 'bang aria-hidden')
assert(warned.props.children.props.role === 'status', 'warning span role')
assert(warned.props.children.props['aria-label'] === warn.tip, 'aria')

const drawn = renderBadge(owner)
assert(drawn.props.children.props.role === 'img', 'idle span role img')
const svg = drawn.props.children.props.children
assert(!Array.isArray(svg), 'icon-only child, no label span')
assert(svg.type === 'svg', 'svg element')
assert(svg.props['aria-hidden'] === 'true', 'svg aria-hidden')
assert(svg.props.viewBox === '0 0 16 16', 'viewBox')
assert(svg.props.width === '13' && svg.props.height === '13', '13px')
assert(svg.props.style.display === 'block', 'svg display block')
assert(svg.props.style.opacity === 0.78, 'idle opacity')
assert(svg.props.dangerouslySetInnerHTML === undefined, 'no innerHTML')
assert(svg.props.children.some((child) => child.type === 'path'), 'path node')

const mgrState = {
  assignments: {
    root: { role: 'manager', source: 'explicit', invalid_reason: null },
    work: { role: 'worker', source: 'explicit', invalid_reason: null },
  },
  roles: [
    { name: 'manager', icon: { source: 'builtin', paths: ['M0 0'], color: 'teal' } },
    { name: 'worker', icon: { source: 'builtin', paths: ['M0 0'], color: 'rose' } },
  ],
  active_segment_to_root: {},
}
const mgrIdle = resolveBadge(mgrState, 'root', { dotState: 'idle', projectColor: '#cf2d56' })
assert(mgrIdle.name === 'manager', 'manager role name')
assert(mgrIdle.label === undefined, 'icon only for manager')
assert(mgrIdle.paths[0] === star && mgrIdle.circles.length === 0, 'locked 4-point compass star')
assert(mgrIdle.iconColor === '#cf2d56', 'idle manager inherits project color')

const mgrActive = resolveBadge(mgrState, 'root', { dotState: 'needs-input', projectColor: '#cf2d56' })
assert(mgrActive.filled && mgrActive.iconColor === 'var(--color-amber-500, #f59e0b)', 'needs-input amber star')
const mgrActivePath = renderBadge(mgrActive).props.children.props.children.props.children[0]
assert(mgrActivePath.props.fill === 'currentColor' && mgrActivePath.props.fillRule === 'evenodd', 'filled star')

const mgrStalled = resolveBadge(mgrState, 'root', { dotState: 'stalled', projectColor: '#cf2d56' })
assert(mgrStalled.hubHollow && !mgrStalled.filled && mgrStalled.opacity === 0.62, 'stalled manager')

const workerActive = resolveBadge(mgrState, 'work', { dotState: 'working', projectColor: '#cf2d56' })
assert(workerActive.name === 'worker', 'worker role name')
assert(workerActive.paths[0] === gear && workerActive.circles.length === 0, 'locked 6-tooth gear')
assert(workerActive.filled && workerActive.iconColor === 'var(--ui-accent)', 'working gear active')
const workerPath = renderBadge(workerActive).props.children.props.children.props.children[0]
assert(workerPath.props.fill === 'currentColor' && workerPath.props.fillRule === 'evenodd', 'gear evenodd transparent center')

const chiefHouse = 'M8 1.8L14.2 7.2H12.4V13.8H3.6V7.2H1.8z'
assert(BUILTIN_ICONS.chief.paths.length === 1 && BUILTIN_ICONS.chief.paths[0] === chiefHouse, 'locked house outline')
assert(BUILTIN_ICONS.chief.circles.length === 0, 'chief has no interior marks')
assert(BUILTIN_ICONS.chief.color === 'amber' && BUILTIN_ICONS.chief.strokeWidth === '1.55', 'chief amber spec')
assert((chiefHouse.match(/z/gi) || []).length === 1, 'single closed outline')
const chiefState = {
  assignments: {
    root: { role: 'chief', source: 'explicit', invalid_reason: null },
  },
  roles: [
    { name: 'chief', icon: { source: 'builtin', paths: ['M0 0'], color: 'teal' } },
  ],
  active_segment_to_root: {},
}
const chiefIdleProject = resolveBadge(chiefState, 'root', { dotState: 'idle', projectColor: '#cf2d56' })
assert(chiefIdleProject.paths.length === 1 && chiefIdleProject.paths[0] === chiefHouse, 'locked chief geometry')
assert(chiefIdleProject.circles.length === 0, 'idle chief has no circles')
assert(chiefIdleProject.iconColor === '#cf2d56' && !chiefIdleProject.filled, 'idle chief keeps project color')
const chiefIdleSolo = resolveBadge(chiefState, 'root', { dotState: 'idle', projectColor: null })
assert(chiefIdleSolo.iconColor === '#f59e0b' && !chiefIdleSolo.filled && chiefIdleSolo.opacity === 0.78, 'standalone chief idles amber')
const idleNodes = renderBadge(chiefIdleSolo).props.children.props.children.props.children
assert(idleNodes.length === 1 && idleNodes[0].type === 'path' && idleNodes[0].props.d === chiefHouse, 'idle house is one stroke')
assert(idleNodes[0].props.fill === undefined, 'idle house stays hollow')
const chiefWorking = resolveBadge(chiefState, 'root', { dotState: 'working', projectColor: null })
assert(chiefWorking.filled && chiefWorking.iconColor === 'var(--ui-accent)', 'working chief uses accent')
const chiefPaths = renderBadge(chiefWorking).props.children.props.children.props.children
assert(chiefPaths.length === 1, 'working house has no interior nodes')
assert(chiefPaths[0].props.d === chiefHouse && chiefPaths[0].props.fill === 'currentColor' && chiefPaths[0].props.fillRule === 'evenodd', 'filled house is one silhouette')
const chiefStalled = resolveBadge(chiefState, 'root', { dotState: 'stalled', projectColor: null })
assert(chiefStalled.hubHollow && !chiefStalled.filled, 'stalled chief is hollow')
const stalledHouse = renderBadge(chiefStalled).props.children.props.children.props.children
assert(stalledHouse.length === 1 && stalledHouse[0].type === 'path' && stalledHouse[0].props.fill === undefined, 'stalled house stays a stroke')
const chiefNeeds = resolveBadge(chiefState, 'root', { dotState: 'needs-input', projectColor: null })
assert(chiefNeeds.filled && chiefNeeds.iconColor === 'var(--color-amber-500, #f59e0b)', 'needs-input chief stays status amber')
chiefState.roles[0].icon = {
  source: 'custom',
  paths: ['M1 1h4z'],
  circles: [],
  color: 'rose',
}
const chiefOverride = resolveBadge(chiefState, 'root', { dotState: 'idle', projectColor: null })
assert(chiefOverride.iconColor === '#fb7185' && chiefOverride.paths[0] === 'M1 1h4z', 'role-meta color override idles in that color')
const ownerSolo = resolveBadge(state, 'root', { dotState: 'idle', projectColor: null })
assert(ownerSolo.iconColor === '#2dd4bf', 'standalone owner idles in role color')

const fallbackDot = { type: 'span', props: { className: 'default-dot' } }
globalThis.__QUERY = { isLoading: true }
assert(RoleBadge({ sessionId: 'root', fallback: fallbackDot }) === fallbackDot, 'loading returns fallback dot')
assert(RoleBadge({ sessionId: 'root' }) === null, 'loading without fallback returns null')
globalThis.__QUERY = { isError: true, isLoading: false, data: state }
assert(RoleBadge({ sessionId: 'root', fallback: fallbackDot }) === fallbackDot, 'rpc error returns fallback dot')
globalThis.__QUERY = {
  isLoading: false,
  isError: false,
  data: { assignments: {}, roles: [], active_segment_to_root: {} },
}
assert(RoleBadge({ sessionId: 'root', fallback: fallbackDot }) === fallbackDot, 'untagged returns fallback dot')
globalThis.__QUERY = { isLoading: false, isError: false, data: 'nope' }
assert(RoleBadge({ sessionId: 'root', fallback: fallbackDot }) === fallbackDot, 'bad payload returns fallback dot')

globalThis.__QUERY = { isLoading: false, isError: false, data: state }
state.assignments.reviewer.invalid_reason = null
const badge = RoleBadge({ sessionId: 'reviewer', dotState: 'working', projectColor: '#cf2d56', statusLabel: 'Running', fallback: fallbackDot })
assert(badge.props.label === 'Role: reviewer · Running', 'live badge tip')
assert(badge.props.children.props.children.type === 'svg', 'live badge renders svg only')

const seen = { events: [], slots: [] }
descriptor.register({
  onEvent(name, fn) {
    seen.events.push(name)
    fn()
  },
  register(slot) {
    seen.slots.push(slot)
  },
})
assert(seen.events.includes('plugin.session-roles.assignments.changed'), 'assign event')
assert(seen.events.includes('plugin.session-roles.roles.changed'), 'role event')
assert(globalThis.__INVALIDATED.queryKey[0] === 'session-roles', 'invalidate prefix')
assert(seen.slots[0].id === 'session-roles.badge', 'slot id')
assert(seen.slots[0].area === 'sessionRow.lead', 'lead area')
assert(seen.slots[0].data.render({ sessionId: 'root', dotState: 'idle', projectColor: null, fallback: fallbackDot }).type === RoleBadge, 'data.render')
assert(seen.slots[1].id === 'session-roles.project-order', 'project order slot id')
assert(seen.slots[1].area === 'projectSession.order', 'project order area')
assert(typeof seen.slots[1].data.priority === 'function', 'project order priority fn')
assert(typeof seen.slots[1].data.subscribe === 'function', 'project order subscribe fn')
assert(source.includes('dangerouslySetInnerHTML') === false, 'source has no innerHTML')

// Prototype-named role slugs stay safe (fall back to hexagon instead of Object.prototype methods)
const protoState = {
  assignments: { root: { role: 'toString', source: 'explicit', invalid_reason: null } },
  roles: [],
  active_segment_to_root: {},
}
const protoBadge = resolveBadge(protoState, 'root', { dotState: 'idle', projectColor: null })
assert(protoBadge.paths[0] === HEXAGON.paths[0], 'prototype role slug falls back to hexagon')

// RoleBadge catches unexpected exceptions and fails open to fallback dot
globalThis.__QUERY = {
  isLoading: false,
  isError: false,
  get data() {
    throw new Error('boom')
  },
}
assert(RoleBadge({ sessionId: 'root', fallback: fallbackDot }) === fallbackDot, 'exception returns fallback dot')

// Older host without SESSION_ROW_AREAS.lead falls back to SESSION_ROW_AREAS.leading
const legacyDir = mkdtempSync(join(tmpdir(), 'session-roles-desktop-legacy-'))
writeFileSync(
  join(legacyDir, 'sdk-stub.js'),
  `
export const SESSION_ROW_AREAS = { leading: 'sessionRow.leading', trailing: 'sessionRow.trailing' }
export function Tip(props) { return props }
export const host = { state: { profile: { get() { return 'default' } } }, request() { return Promise.resolve(null) } }
export const queryClient = { invalidateQueries() {} }
export function useQuery() { return {} }
export function useValue(atom) { return atom.get() }
`,
)
writeFileSync(join(legacyDir, 'jsx-stub.js'), readFileSync(join(dir, 'jsx-stub.js'), 'utf8'))
writeFileSync(join(legacyDir, 'plugin.js'), rewritten)
const legacyPlugin = (await import(pathToFileURL(join(legacyDir, 'plugin.js')).href)).default
const legacySlots = []
legacyPlugin.register({ onEvent() {}, register(slot) { legacySlots.push(slot) } })
assert(legacySlots[0].area === 'sessionRow.leading', 'legacy host falls back to leading area')
assert(legacySlots.length === 1, 'legacy host without PROJECT_SESSION_ORDER_AREA skips order slot')

const multiplexState = {
  assignments: {
    primary: { role: 'chief', source: 'explicit', invalid_reason: null },
    sibling: {
      role: 'chief',
      source: 'explicit',
      invalid_reason: null,
      profile: 'peer',
      icon: { source: 'custom', paths: ['M1 1h4z'], circles: [], color: 'teal' },
    },
    builtinPeer: {
      role: 'chief',
      source: 'explicit',
      invalid_reason: null,
      profile: 'peer',
      icon: { source: 'builtin', paths: ['M9 9h2z'], circles: [], color: 'rose' },
    },
    fallbackPeer: {
      role: 'reviewer',
      source: 'explicit',
      invalid_reason: null,
      profile: 'peer',
      icon: { source: 'fallback', paths: ['M9 9h2z'], circles: [], color: 'rose' },
    },
  },
  roles: [
    { name: 'chief', icon: { source: 'custom', paths: ['M2 2h4z'], circles: [], color: 'amethyst' } },
    { name: 'reviewer', icon: { source: 'custom', paths: ['M3 3h4z'], circles: [], color: 'rose' } },
  ],
  active_segment_to_root: { siblingTip: 'sibling' },
}
const primaryChief = resolveBadge(multiplexState, 'primary', { dotState: 'idle', projectColor: null })
assert(primaryChief.paths[0] === 'M2 2h4z' && primaryChief.iconColor === '#c084fc', 'primary chief uses launch role color')
const siblingChief = resolveBadge(multiplexState, 'sibling', { dotState: 'idle', projectColor: null })
assert(siblingChief.paths[0] === 'M1 1h4z' && siblingChief.iconColor === '#2dd4bf', 'sibling chief uses its own custom icon')
const siblingViaTip = resolveBadge(multiplexState, 'siblingTip', { dotState: 'idle', projectColor: null })
assert(siblingViaTip.iconColor === '#2dd4bf', 'sibling segment uses the carried icon')
const builtinPeer = resolveBadge(multiplexState, 'builtinPeer', { dotState: 'idle', projectColor: null })
assert(builtinPeer.paths[0] === chiefHouse && builtinPeer.iconColor === '#f59e0b', 'builtin sibling icon stays the locked chief')
const fallbackPeer = resolveBadge(multiplexState, 'fallbackPeer', { dotState: 'idle', projectColor: null })
assert(fallbackPeer.paths[0] === HEXAGON.paths[0] && fallbackPeer.iconColor === '#38bdf8', 'fallback sibling icon does not use loose geometry')

// Project-session priority resolution: owner === 1, all other roles/untagged === 0, profile & connection isolated
assert(
  JSON.stringify(stateQueryKey(null, 'default')) === JSON.stringify(['session-roles', 'state', 'local', 'default']),
  'local connection normalizes to local in query key'
)
assert(
  JSON.stringify(stateQueryKey('remote-box', 'default')) === JSON.stringify(['session-roles', 'state', 'remote-box', 'default']),
  'remote connection scoped in query key'
)
assert(
  JSON.stringify(globalThis.__LAST_USE_QUERY_OPTS.queryKey) === JSON.stringify(['session-roles', 'state', 'local', 'default']),
  'RoleBadge includes normalized connection in query key'
)

const scopedState = {
  assignments: {
    shared: { role: 'worker', source: 'explicit', invalid_reason: null },
    defaultOwnerRoot: { role: 'owner', source: 'explicit', invalid_reason: null },
    peerOnlyOwner: { role: 'owner', source: 'explicit', invalid_reason: null, profile: 'peer' },
  },
  active_segment_to_root: {
    defaultOwnerTip: 'defaultOwnerRoot',
  },
  profiles: {
    default: {
      assignments: {
        shared: { role: 'worker', source: 'explicit', invalid_reason: null },
        defaultOwnerRoot: { role: 'owner', source: 'explicit', invalid_reason: null },
        managerChat: { role: 'manager', source: 'explicit', invalid_reason: null },
        clearedChat: { role: null, source: 'explicit', invalid_reason: null },
      },
      active_segment_to_root: {
        defaultOwnerTip: 'defaultOwnerRoot',
      },
    },
    peer: {
      assignments: {
        shared: { role: 'owner', source: 'explicit', invalid_reason: null },
        peerOnlyOwner: { role: 'owner', source: 'explicit', invalid_reason: null },
      },
      active_segment_to_root: {
        peerTip: 'peerOnlyOwner',
      },
    },
  },
}
assert(resolveProjectSessionPriority(scopedState, { id: 'defaultOwnerRoot', profile: 'default' }) === 1, 'owner root gets 1')
assert(resolveProjectSessionPriority(scopedState, { id: 'defaultOwnerTip', profile: 'default' }) === 1, 'owner segment tip gets 1')
assert(resolveProjectSessionPriority(scopedState, { id: 'rotated', _lineage_root_id: 'defaultOwnerRoot', profile: 'default' }) === 1, 'owner via lineage root gets 1')
assert(resolveProjectSessionPriority(scopedState, { id: 'managerChat', profile: 'default' }) === 0, 'manager gets 0')
assert(resolveProjectSessionPriority(scopedState, { id: 'clearedChat', profile: 'default' }) === 0, 'cleared tombstone gets 0')
assert(resolveProjectSessionPriority(scopedState, { id: 'shared', profile: 'default' }) === 0, 'default shared-id worker gets 0')
assert(resolveProjectSessionPriority(scopedState, { id: 'shared', profile: 'peer' }) === 1, 'peer colliding shared-id owner gets 1')
assert(resolveProjectSessionPriority(scopedState, { id: 'peerTip', profile: 'peer' }) === 1, 'peer segment tip gets 1')
assert(resolveProjectSessionPriority(scopedState, { id: 'peerTip', profile: 'default' }) === 0, 'peer segment never leaks to default')
assert(resolveProjectSessionPriority(scopedState, { id: 'defaultOwnerRoot', profile: 'default', connection_id: 'remote-box' }) === 0, 'foreign connection never borrows local owner')
assert(resolveProjectSessionPriority(scopedState, { id: 'defaultOwnerRoot', profile: 'default', connection_id: 'local' }) === 1, 'local connection matches local gateway')
assert(resolveProjectSessionPriority(null, { id: 'defaultOwnerRoot', profile: 'default' }) === 0, 'empty state fails open')

// Legacy backend without `profiles` map still isolates by entry.profile vs activeProfile
const flatOnlyState = {
  assignments: {
    defOwner: { role: 'owner', source: 'explicit', invalid_reason: null },
    peerOwner: { role: 'owner', source: 'explicit', invalid_reason: null, profile: 'peer' },
  },
  active_segment_to_root: {},
}
assert(resolveProjectSessionPriority(flatOnlyState, { id: 'defOwner', profile: 'default' }, { activeProfile: 'default' }) === 1, 'flat default owner matches default')
assert(resolveProjectSessionPriority(flatOnlyState, { id: 'defOwner', profile: 'peer' }, { activeProfile: 'default' }) === 0, 'flat default owner does not bleed into peer')
assert(resolveProjectSessionPriority(flatOnlyState, { id: 'peerOwner', profile: 'peer' }, { activeProfile: 'default' }) === 1, 'flat peer owner matches peer')
assert(resolveProjectSessionPriority(flatOnlyState, { id: 'peerOwner', profile: 'default' }, { activeProfile: 'default' }) === 0, 'flat peer owner does not bleed into default')
assert(lookupAssignmentForSession(scopedState, { id: 'defaultOwnerRoot', profile: 'toString' }) === null, 'prototype profile key stays safe')

// Reactive subscription notifies on data change and ignores non-data cache events
globalThis.__PROFILE = 'default'
globalThis.__CONNECTION = null
globalThis.__GATEWAY = 'open'
globalThis.__CACHE_BY_KEY = {}
globalThis.__FETCHED = 0
globalThis.__QUERY_DATA = scopedState
const orderEvents = {}
const orderSlots = []
descriptor.register({
  onEvent(name, fn) { orderEvents[name] = fn },
  register(slot) { orderSlots.push(slot) },
})
const orderSlot = orderSlots.find((s) => s.id === 'session-roles.project-order')
const snapBefore = orderSlot.data.getSnapshot()
let notifications = 0
const unsub = orderSlot.data.subscribe(() => { notifications += 1 })
await new Promise((r) => setTimeout(r, 0))
assert(notifications === 1, 'initial async state load notifies subscriber once')
assert(orderSlot.data.getSnapshot() !== snapBefore, 'snapshot token advances when state loads')
assert(orderSlot.data.priority({ id: 'defaultOwnerRoot', profile: 'default' }) === 1, 'priority reads loaded query data')
// Non-data cache events (e.g. observerAdded) do not trigger spurious re-sorts
globalThis.__CACHE_LISTENER({ type: 'observerAdded', query: { queryKey: stateQueryKey('local', 'default') } })
assert(notifications === 1, 'observerAdded ignored')

// Switching connections (local -> remote-box, both profile 'default') never bleeds local cached roles and triggers a fresh fetch
const fetchesBeforeSwitch = globalThis.__FETCHED
globalThis.__CONNECTION = 'remote-box'
globalThis.__QUERY_DATA = {
  assignments: { remoteOwner: { role: 'owner', source: 'explicit', invalid_reason: null } },
  active_segment_to_root: {},
  profiles: {
    default: {
      assignments: { remoteOwner: { role: 'owner', source: 'explicit', invalid_reason: null } },
      active_segment_to_root: {},
    },
  },
}
globalThis.__CONN_LISTENER('remote-box')
// Immediately after switch (before remote fetch settles): local's cached owner must NOT bleed onto remote-box
assert(orderSlot.data.priority({ id: 'defaultOwnerRoot', profile: 'default', connection_id: 'remote-box' }) === 0, 'local cached owner does not bleed after connection switch')
assert(globalThis.__FETCHED === fetchesBeforeSwitch + 1, 'connection switch triggers fresh fetch under remote query key')
assert(
  JSON.stringify(globalThis.__LAST_FETCH_KEY) === JSON.stringify(['session-roles', 'state', 'remote-box', 'default']),
  'remote fetch uses remote connection query key'
)
await new Promise((r) => setTimeout(r, 0))
assert(orderSlot.data.priority({ id: 'remoteOwner', profile: 'default', connection_id: 'remote-box' }) === 1, 'remote owner resolves after remote fetch')
assert(orderSlot.data.priority({ id: 'defaultOwnerRoot', profile: 'default', connection_id: 'remote-box' }) === 0, 'local owner still absent on remote connection')

// Live role clear event refetches and notifies subscriber
globalThis.__QUERY_DATA = { assignments: {}, active_segment_to_root: {}, profiles: { default: { assignments: {}, active_segment_to_root: {} } } }
const notificationsBeforeClear = notifications
orderEvents['plugin.session-roles.assignments.changed']()
await new Promise((r) => setTimeout(r, 0))
assert(notifications === notificationsBeforeClear + 1, 'assignments.changed refetches and notifies subscriber')
assert(orderSlot.data.priority({ id: 'remoteOwner', profile: 'default', connection_id: 'remote-box' }) === 0, 'cleared owner drops back to 0')
unsub()
assert(globalThis.__CACHE_LISTENER === null, 'unsubscribe cleans up cache listener')

console.log('desktop plugin checks passed')
