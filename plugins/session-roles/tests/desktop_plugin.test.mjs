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
export const SESSION_ROW_AREAS = { leading: 'session-row.leading', trailing: 'session-row.trailing' }
export function Tip(props) { return props }
export const host = {
  state: { profile: { get() { return 'default' } } },
  request() { return Promise.resolve(globalThis.__QUERY_DATA) },
}
export const queryClient = {
  invalidateQueries(arg) { globalThis.__INVALIDATED = arg },
}
export function useQuery() { return globalThis.__QUERY }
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
  resolveBadge,
  renderBadge,
  RoleBadge,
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

const crown = BUILTIN_ICONS['project-owner'].paths[0]
const state = {
  assignments: {
    root: { role: 'project-owner', source: 'explicit', invalid_reason: null },
  },
  roles: [
    {
      name: 'project-owner',
      icon: { source: 'builtin', paths: ['M0 0'], circles: [], color: 'rose' },
    },
  ],
  active_segment_to_root: { tip: 'root' },
}

const owner = resolveBadge(state, 'root')
assert(owner.name === 'project-owner', 'owner role name')
assert(owner.label === undefined, 'icon only, no text label')
assert(owner.paths[0] === crown, 'locked crown, not rpc geometry')
assert(owner.iconColor === COLOR_PALETTE.teal.icon, 'teal icon')
assert(owner.strokeWidth === '1.6', 'crown stroke')
assert(resolveBadge(state, 'tip').name === 'project-owner', 'owner via active segment')
assert(resolveBadge(state, 'missing') === null, 'untagged')

state.assignments.root.role = null
assert(resolveBadge(state, 'root') === null, 'tombstone')
state.assignments.root.role = 'project-owner'

state.roles[0].icon = {
  source: 'custom',
  paths: ['M1 1h4'],
  circles: [{ cx: 2, cy: 2, r: 0.4 }],
  color: 'amber',
}
const custom = resolveBadge(state, 'root')
assert(custom.paths[0] === 'M1 1h4', 'custom override')
assert(custom.iconColor === '#f59e0b', 'amber')
assert(custom.strokeWidth === '1.55', 'custom stroke')

state.roles[0].icon = { source: 'custom', paths: ['<bad>'], color: 'amber' }
assert(resolveBadge(state, 'root').paths[0] === crown, 'invalid custom falls back')

state.assignments.reviewer = { role: 'reviewer', source: 'explicit', invalid_reason: null }
state.roles.push({ name: 'reviewer', icon: { source: 'fallback', paths: HEXAGON.paths, color: 'sapphire' } })
const hex = resolveBadge(state, 'reviewer')
assert(hex.name === 'reviewer', 'custom slug')
assert(hex.label === undefined, 'no text label on custom role')
assert(hex.paths[0] === HEXAGON.paths[0], 'hexagon')

state.assignments.reviewer.invalid_reason = 'rendered section is too long.'
const warn = resolveBadge(state, 'reviewer')
assert(warn.invalid && warn.iconColor === '#fb7185', 'rose warning')
assert(warn.tip === 'Role reviewer invalid: rendered section is too long.', 'warning tip')
const warned = renderBadge(warn)
assert(warned.type.name === 'Tip' || warned.props.label === warn.tip, 'tip wrapper')
const bang = warned.props.children.props.children
assert(!Array.isArray(bang), 'single invalid glyph, no text sibling')
assert(bang.props.children === '!', 'bang')
assert(bang.props['aria-hidden'] === 'true', 'bang aria-hidden')
assert(warned.props.children.props['aria-label'] === warn.tip, 'aria')

const drawn = renderBadge(owner)
const svg = drawn.props.children.props.children
assert(!Array.isArray(svg), 'icon-only child, no label span')
assert(svg.type === 'svg', 'svg element')
assert(svg.props['aria-hidden'] === 'true', 'svg aria-hidden')
assert(svg.props.viewBox === '0 0 16 16', 'viewBox')
assert(svg.props.width === '13' && svg.props.height === '13', '13px')
assert(svg.props.style.display === 'block', 'svg display block')
assert(svg.props.dangerouslySetInnerHTML === undefined, 'no innerHTML')
assert(svg.props.children.some((child) => child.type === 'path'), 'path node')

const orch = {
  assignments: { root: { role: 'orchestrator', source: 'explicit', invalid_reason: null } },
  roles: [{ name: 'orchestrator', icon: { source: 'builtin', paths: ['M0 0'], color: 'teal' } }],
  active_segment_to_root: {},
}
const fan = resolveBadge(orch, 'root')
assert(fan.name === 'orchestrator', 'orch role name')
assert(fan.label === undefined, 'icon only for orch')
assert(fan.circles[0].r === 1.6, 'dispatch circle')
assert(fan.paths.length === 6, 'fan paths')
assert(fan.iconColor === '#c084fc', 'amethyst')

globalThis.__QUERY = { isLoading: true }
assert(RoleBadge({ sessionId: 'root' }) === null, 'loading')
globalThis.__QUERY = { isError: true, isLoading: false, data: state }
assert(RoleBadge({ sessionId: 'root' }) === null, 'rpc error')
globalThis.__QUERY = {
  isLoading: false,
  isError: false,
  data: { assignments: {}, roles: [], active_segment_to_root: {} },
}
assert(RoleBadge({ sessionId: 'root' }) === null, 'empty state')
globalThis.__QUERY = { isLoading: false, isError: false, data: 'nope' }
assert(RoleBadge({ sessionId: 'root' }) === null, 'bad payload')

globalThis.__QUERY = { isLoading: false, isError: false, data: state }
state.assignments.reviewer.invalid_reason = null
const badge = RoleBadge({ sessionId: 'reviewer' })
assert(badge.props.label === 'Role: reviewer', 'live badge tip')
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
assert(seen.slots[0].area === 'session-row.leading', 'leading area')
assert(seen.slots[0].data.render({ sessionId: 'root' }).type === RoleBadge, 'data.render')
assert(source.includes('dangerouslySetInnerHTML') === false, 'source has no innerHTML')

console.log('desktop plugin checks passed')
