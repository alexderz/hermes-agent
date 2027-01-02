// model-routing usage meter for the Hermes desktop app: compact status-bar chips (provider icon
// tinted by status + signed pace headroom; today/week pay-per-use spend) and a popover with full
// subscription detail, pay-per-use spend/rates, and read-only last-24h model usage from state.db.
import {
  Button, Popover, PopoverContent, PopoverTrigger, STATUSBAR_AREAS, Tip, host, queryClient, useComposerSession, useQuery, useValue
} from '@hermes/plugin-sdk'
import { useEffect, useState } from 'react'
import { jsx, jsxs } from 'react/jsx-runtime'

const ID = 'model-routing'
const stateQueryKey = profile => [ID, 'state', profile || '']
const MODELS_24H_KEY = [ID, 'models-24h']
const SESSION_USAGE_KIND = 'session-usage'
const SESSION_USAGE_EVENT_TYPES = ['session.updated', 'message.complete']
const SESSION_UPDATED_BLOCKED_STATUSES = new Set(['refused', 'confirmation_required', 'deferred'])
const MODEL_PILL_TRAIL_AREA = 'composer.modelPillTrail'
const POOL_LABEL = { 'agy-gemini': 'Gemini', 'agy-3p': 'Claude/GPT' }
const ACCOUNT_STATUS_LABEL = {
  ok: 'ok',
  failed: 'failed',
  signed_out: 'signed out',
  missing: 'missing',
  remapped: 'login changed'
}
const VALUE_NONE = {
  get() {
    return null
  },
  listen() {
    return () => {}
  }
}
const useHostValue = typeof useValue === 'function' ? useValue : () => null
const useReadComposerSession = typeof useComposerSession === 'function' ? useComposerSession : () => null

const TONE_COLOR = {
  good: 'var(--ui-accent, #3b82f6)',
  warn: '#f59e0b',
  bad: 'var(--ui-danger, #ef4444)',
  muted: 'var(--ui-text-tertiary, #717d94)'
}

const HOT_PACE_DELTA = -14
const SHORT_WARN_LEFT = 15
const SHORT_MIN_LEFT = 3
const HEALTH_LABEL = {
  ok: 'ok',
  hot: 'hot',
  benched: 'benched',
  exhausted: 'exhausted',
  paused: 'paused',
  manual: 'manual-only',
  disabled: 'disabled',
  stale: 'stale',
  error: 'no data'
}
const HEALTH_TONE = {
  ok: 'good',
  hot: 'warn',
  benched: 'bad',
  exhausted: 'bad',
  paused: 'muted',
  manual: 'muted',
  disabled: 'muted',
  stale: 'muted',
  error: 'muted'
}

function shortLeftOf(c) {
  if (Number.isFinite(c.short_left_percent)) return c.short_left_percent
  if (Number.isFinite(c.short_used_percent)) return 100 - c.short_used_percent
  return null
}

// Same fuel-gauge contract as pace.pool_health; the server sends health, this fallback keeps
// older cached state honest without ever inventing a "recommended model".
function healthOf(c) {
  if (c.health) return c.health
  if (c.reason === 'disabled') return 'disabled'
  if (!c.fresh) return c.reason === 'reading stale' ? 'stale' : 'error'
  if (c.reserve_only) return 'manual'
  if (Number.isFinite(c.used_percent) && c.used_percent >= 100) return 'exhausted'
  if (c.summary && Number.isFinite(c.summary.remaining_percent) && c.summary.remaining_percent <= 0) return 'exhausted'
  const left = shortLeftOf(c)
  if (left != null && left < SHORT_MIN_LEFT) return 'benched'
  if (Number.isFinite(c.pace_delta) && c.pace_delta <= HOT_PACE_DELTA) return 'hot'
  if (left != null && left <= SHORT_WARN_LEFT) return 'hot'
  return 'ok'
}

function tone(c) {
  const health = healthOf(c)
  return [HEALTH_TONE[health] || 'muted', HEALTH_LABEL[health] || health]
}

const pct = v => (!Number.isFinite(v) ? '–' : v > 0 && v < 1 ? '<1%' : `${Math.round(v)}%`)
const signed = v => {
  if (!Number.isFinite(v)) return ''
  const n = Math.round(v) || 0
  return `${n > 0 ? '+' : ''}${n}pp`
}
const paceChip = v => {
  if (!Number.isFinite(v)) return null
  const n = Math.round(v) || 0
  return n > 0 ? `+${n}` : `${n}`
}
const money = v => Number.isFinite(v) ? `$${v.toFixed(2)}` : '–'
const barDollar = v => {
  if (!Number.isFinite(v)) return '–'
  if (v === 0) return '$0'
  const sign = v < 0 ? '-' : ''
  const abs = Math.abs(v)
  if (abs < 1) return `${sign}${money(abs).replace(/\.00$/, '').replace(/(\.\d)0$/, '$1')}`
  return `${sign}$${Math.round(abs)}`
}
const remaining = v => Number.isFinite(v) ? Math.max(0, Math.min(100, 100 - v)) : null
const isAgy = c => c.id === 'agy' || c.display_only

function compactCount(v) {
  if (!Number.isFinite(v) || v < 0) return '–'
  const fmt = (n, suffix) => `${n.toFixed(n >= 10 ? 0 : 1).replace(/\.0$/, '')}${suffix}`
  if (v >= 999_500_000) return fmt(v / 1e9, 'B')
  if (v >= 999_500) return fmt(v / 1e6, 'M')
  if (v >= 999.5) return fmt(v / 1e3, 'k')
  return String(Math.round(v))
}

function shortModelLabel(model) {
  const s = String(model || '')
  const slash = s.lastIndexOf('/')
  return slash >= 0 && slash < s.length - 1 ? s.slice(slash + 1) : s
}

function valueStyle(t) {
  if (t === 'bad') return { color: TONE_COLOR.bad, fontWeight: 700 }
  if (t === 'warn') return { color: TONE_COLOR.warn, fontWeight: 600 }
  return undefined
}

function ProviderIcon({ id, tone: t = 'muted', size = 12 }) {
  const color = TONE_COLOR[t] || TONE_COLOR.muted
  let glyph
  if (id === 'supergrok') {
    glyph = jsx('path', {
      fill: 'none', stroke: 'currentColor', strokeWidth: '1.7', strokeLinecap: 'round',
      d: 'M11.8 4.4A5.2 5.2 0 1 0 12.9 9.6M4.2 12.2 12.4 2.6'
    })
  } else if (id === 'codex') {
    glyph = [
      jsx('circle', { cx: '8', cy: '8', r: '2.1', fill: 'none', stroke: 'currentColor', strokeWidth: '1.35' }, 'c'),
      jsx('path', {
        fill: 'none', stroke: 'currentColor', strokeWidth: '1.35', strokeLinecap: 'round',
        d: 'M8 2.2a2.6 2.6 0 0 1 2.4 3.6M13 5.1a2.6 2.6 0 0 1-1.9 3.9M13 10.9a2.6 2.6 0 0 1-4.3.3M8 13.8a2.6 2.6 0 0 1-2.4-3.6M3 10.9a2.6 2.6 0 0 1 1.9-3.9M3 5.1a2.6 2.6 0 0 1 4.3-.3'
      }, 'p')
    ]
  } else if (id === 'agy') {
    glyph = jsx('path', {
      fill: 'currentColor',
      d: 'M8 1.2c.6 3.5 3.3 6.2 6.8 6.8-3.5.6-6.2 3.3-6.8 6.8-.6-3.5-3.3-6.2-6.8-6.8 3.5-.6 6.2-3.3 6.8-6.8Z'
    })
  } else if (id === 'claude') {
    glyph = jsx('path', {
      fill: 'none', stroke: 'currentColor', strokeWidth: '1.6', strokeLinecap: 'round',
      d: 'M8 2v12M2 8h12M3.8 3.8l8.4 8.4M12.2 3.8l-8.4 8.4'
    })
  } else if (id === 'cheaperinference') {
    glyph = [
      jsx('path', {
        fill: 'none', stroke: 'currentColor', strokeWidth: '1.45', strokeLinejoin: 'round',
        d: 'M2.5 8.5V3.5a1 1 0 0 1 1-1h5l5.3 5.3a1.1 1.1 0 0 1 0 1.6l-3.9 3.9a1.1 1.1 0 0 1-1.6 0L2.5 8.5Z'
      }, 't'),
      jsx('circle', { cx: '5.5', cy: '5.5', r: '1', fill: 'currentColor' }, 'h')
    ]
  } else if (id === 'openrouter') {
    glyph = jsx('path', {
      fill: 'none', stroke: 'currentColor', strokeWidth: '1.5', strokeLinecap: 'round', strokeLinejoin: 'round',
      d: 'M2 8h3.5c1.5 0 2.2-3.5 4.2-3.5H14M11.6 2.3 14 4.5l-2.4 2.2M5.5 8c1.5 0 2.2 3.5 4.2 3.5H14M11.6 9.3 14 11.5l-2.4 2.2'
    })
  } else {
    glyph = jsx('circle', { cx: '8', cy: '8', r: '3.5', fill: 'none', stroke: 'currentColor', strokeWidth: '1.5' })
  }
  return jsx('svg', {
    'aria-hidden': 'true',
    'data-provider-icon': id,
    'data-tone': t,
    width: size,
    height: size,
    viewBox: '0 0 16 16',
    style: { color, flexShrink: 0, display: 'inline-block' },
    children: glyph
  })
}

function windowWord(windowKind) {
  if (windowKind === 'weekly') return 'weekly'
  if (windowKind === '5h') return '5-hour'
  return windowKind || 'window'
}

function agySummary(c) {
  const summary = c.fresh ? c.summary : null
  return summary && Number.isFinite(summary.remaining_percent) ? summary : null
}

function agyPace(c) {
  const summary = agySummary(c)
  return summary && Number.isFinite(summary.pace_delta) ? summary.pace_delta : null
}

function agyAccess(c) {
  const summary = agySummary(c)
  if (!c.fresh) return 'Antigravity quota unavailable. Other model groups are separate.'
  if (!summary) return 'Antigravity has no weekly group reading. Other model groups are separate.'
  const windowKind = windowWord(summary.window)
  const pace = agyPace(c)
  const paceText = pace == null ? '' : ` Pace headroom ${signed(pace)}.`
  const reserveText = c.reserve_only ? ' In reserve.' : ''
  if (summary.remaining_percent === 0) {
    return `Antigravity ${summary.group_name} ${windowKind} allowance is exhausted, 0% remaining.${paceText}${reserveText} Other model groups are separate.`
  }
  return `Antigravity ${summary.group_name} ${windowKind} ${pct(summary.remaining_percent)} remaining.${paceText}${reserveText} Other model groups are separate.`
}

function agyTone(c) {
  if (!c.fresh) return 'muted'
  const health = healthOf(c)
  return HEALTH_TONE[health] || 'muted'
}

function orTone(o) {
  if (Number.isFinite(o.today) && o.today >= 30) return 'bad'
  if ((Number.isFinite(o.today) && o.today >= 20) || (Number.isFinite(o.balance) && o.balance < 15)) return 'warn'
  return 'muted'
}

function ciTone(spend) {
  if (spend && Number.isFinite(spend.balance) && spend.balance < 15) return 'warn'
  return 'muted'
}

// Keep a single compact status-bar row; tighten slightly on very narrow phone screens.
const METER_CSS = `
  [data-usage-compact] { display: none; }
  [data-usage-full], [data-usage-compact] { max-width: 100%; min-width: 0; font-variant-numeric: tabular-nums; }
  [data-slot="statusbar"] > [data-subscription-meter-slot] {
    flex-shrink: 0;
    min-width: 0;
    max-width: calc(100dvw - 2.5rem);
  }
  @media (max-width: 600px) {
    [data-usage-full] { display: none !important; }
    [data-usage-compact] { display: inline-flex; }
  }
  @media (max-width: 400px) {
    [data-usage-compact] {
      gap: 5px !important;
      font-size: 10.5px !important;
      letter-spacing: -0.02em;
    }
    [data-usage-compact] > span { gap: 2px !important; }
    [data-usage-compact] svg[data-provider-icon] {
      width: 11px !important;
      height: 11px !important;
    }
  }
`

function Row({ c }) {
  const [t, word] = tone(c)
  const paceStr = paceChip(c.pace_delta)
  return jsxs('div', {
    style: { display: 'grid', gridTemplateColumns: 'minmax(0, 1fr) auto', gap: '2px 12px', padding: '5px 0',
      borderBottom: '1px solid var(--ui-stroke-secondary)', minWidth: 0 },
    children: [
      jsxs('div', { style: { display: 'flex', alignItems: 'center', gap: 6, fontWeight: 600, minWidth: 0, overflowWrap: 'anywhere' }, children: [
        jsx(ProviderIcon, { id: c.id, tone: t }), `${c.name}${c.plan ? ` ${c.plan}` : ''}`
      ] }),
      jsxs('div', { style: { fontWeight: 700, fontSize: 14, fontVariantNumeric: 'tabular-nums', textAlign: 'right' }, children: [
        pct(remaining(c.used_percent)),
        paceStr != null ? ' ' : null,
        paceStr != null ? jsx('span', { style: { fontWeight: 600, fontSize: 12.5, marginLeft: 4, ...(valueStyle(t) || { color: 'var(--ui-text-secondary)' }) }, children: paceStr }) : null
      ] }),
      jsx('div', { style: { color: 'var(--ui-text-tertiary)', fontSize: 10.5 }, children:
        `${word} · resets ${c.reset_label || '?'}` +
        (c.short_used_percent != null ? ` · 5-hour ${pct(remaining(c.short_used_percent))}` : '') }),
      jsx('div', { style: { color: 'var(--ui-text-tertiary)', fontSize: 10.5, textAlign: 'right', fontVariantNumeric: 'tabular-nums' }, children:
        c.pace_used_percent != null ? `target ${pct(remaining(c.pace_used_percent))}` : '' })
    ]
  })
}

function groupMetric(group) {
  const buckets = group.buckets || []
  return buckets.find(bucket => bucket.window === 'weekly' && Number.isFinite(bucket.remaining_percent))
    || buckets.find(bucket => Number.isFinite(bucket.remaining_percent))
    || null
}

const rate = v => !Number.isFinite(v) ? '–' : v === 0 ? 'free' : String(Number(v.toPrecision(3)))

function Section({ label, title, children }) {
  return jsxs('div', { style: { marginTop: 6, minWidth: 0 }, children: [
    jsx('div', {
      title,
      style: { fontSize: 9.5, fontWeight: 700, letterSpacing: '.07em', textTransform: 'uppercase',
        color: 'var(--ui-text-quaternary)', borderBottom: '1px solid var(--ui-stroke-secondary)',
        paddingBottom: 2, marginBottom: 1 },
      children: label
    }),
    ...children
  ] })
}

function AgyDetails({ c }) {
  const groups = c.fresh ? (c.groups || []) : []
  const summary = agySummary(c)
  const t = agyTone(c)
  const paceStr = summary ? paceChip(summary.pace_delta) : null
  return jsxs('div', {
    'data-agy-details': '',
    style: { padding: '5px 0', borderBottom: '1px solid var(--ui-stroke-secondary)', minWidth: 0 },
    children: [
      jsxs('div', { style: { display: 'grid', gridTemplateColumns: 'minmax(0, 1fr) auto', gap: '2px 12px', alignItems: 'center' }, children: [
        jsxs('div', { style: { display: 'flex', alignItems: 'center', gap: 6, fontWeight: 600, minWidth: 0 }, children: [
          jsx(ProviderIcon, { id: 'agy', tone: t }), 'Antigravity',
          jsx('span', { 'data-agy-health': c.health || healthOf(c), style: { fontSize: 10, fontWeight: 600, color: TONE_COLOR[t] || TONE_COLOR.muted }, children: HEALTH_LABEL[c.health || healthOf(c)] || c.health || healthOf(c) })
        ] }),
        summary ? jsxs('div', { 'data-agy-summary': '', style: { textAlign: 'right', fontWeight: 700, fontSize: 14, fontVariantNumeric: 'tabular-nums' }, children: [
          pct(summary.remaining_percent),
          paceStr != null ? ' ' : null,
          paceStr != null
            ? jsx('span', { 'data-agy-pace': '', style: { fontSize: 12.5, fontWeight: 600, marginLeft: 4, ...(valueStyle(t) || { color: 'var(--ui-text-secondary)' }) },
                children: paceStr })
            : null
        ] }) : null
      ] }),
      groups.length ? groups.map(group => {
        const metric = groupMetric(group)
        const groupPace = paceChip(group.pace_delta)
        const groupHealth = group.health || healthOf(group)
        const groupTone = HEALTH_TONE[groupHealth] || 'muted'
        return jsxs('div', {
          'data-agy-group': group.name,
          style: { minWidth: 0, marginTop: 3, paddingLeft: 6, borderLeft: '2px solid var(--ui-stroke-secondary)' },
          children: [
            jsxs('div', { style: { display: 'grid', gridTemplateColumns: 'minmax(0, 1fr) auto', gap: '2px 8px', alignItems: 'baseline' }, children: [
              jsxs('div', { style: { display: 'flex', alignItems: 'center', gap: 5, fontWeight: 600, minWidth: 0, overflowWrap: 'anywhere' }, children: [
                group.name,
                jsx('span', {
                  'data-agy-group-health': group.pool_id || group.name,
                  style: { fontSize: 10, fontWeight: 600, flexShrink: 0, color: TONE_COLOR[groupTone] || TONE_COLOR.muted },
                  children: HEALTH_LABEL[groupHealth] || groupHealth
                })
              ] }),
              metric ? jsxs('div', { 'data-agy-metric': metric.id, style: { fontWeight: 700, fontVariantNumeric: 'tabular-nums', textAlign: 'right' }, children: [
                pct(metric.remaining_percent),
                groupPace != null ? ' ' : null,
                groupPace != null ? jsx('span', { style: { fontSize: 11, fontWeight: 600, marginLeft: 3, ...(valueStyle(groupTone) || { color: 'var(--ui-text-secondary)' }) }, children: groupPace }) : null
              ] }) : null
            ] }),
            ...(group.buckets || []).map(bucket => jsx('div', {
              'data-agy-bucket': bucket.id,
              style: { color: 'var(--ui-text-tertiary)', fontSize: 10.5, minWidth: 0, overflowWrap: 'anywhere', fontVariantNumeric: 'tabular-nums' },
              children: `${windowWord(bucket.window)} ${pct(bucket.remaining_percent)} remaining, resets ${bucket.reset_label || '?'}`
            }, bucket.id)),
            group.eligible === false && group.reason ? jsx('div', {
              style: { color: TONE_COLOR.bad, fontSize: 10, minWidth: 0, overflowWrap: 'anywhere' },
              children: group.reason
            }) : group.reserve_only ? jsx('div', {
              style: { color: TONE_COLOR.muted, fontSize: 10, minWidth: 0, overflowWrap: 'anywhere' },
              children: group.reason || 'in reserve'
            }) : null
          ]
        }, group.name)
      }) : jsx('div', {
        style: { color: 'var(--ui-text-tertiary)', fontSize: 11 },
        children: c.reason || 'quota unavailable'
      })
    ]
  })
}

function sessionQueryKey(profile, sessionId, model) {
  return [ID, SESSION_USAGE_KIND, profile || '', sessionId || '', model || '']
}

function readHostAtom(atomLike) {
  try {
    return atomLike && typeof atomLike.get === 'function' ? atomLike.get() : null
  } catch (e) {
    return null
  }
}

function normalizeId(value) {
  return typeof value === 'string' ? value.trim() : ''
}

function sessionUsageEventTarget(event) {
  if (!event || typeof event.type !== 'string') return null
  if (!SESSION_USAGE_EVENT_TYPES.includes(event.type)) return null
  const payload = event.payload && typeof event.payload === 'object' ? event.payload : null
  if (event.type === 'session.updated') {
    if (!payload || payload.operation !== 'model') return null
    if (SESSION_UPDATED_BLOCKED_STATUSES.has(payload.status)) return null
  }
  const eventSid = normalizeId(event.session_id)
  const payloadStored = payload ? normalizeId(payload.stored_session_id) : ''
  const focusedStored = normalizeId(readHostAtom(host && host.state && host.state.focusedStoredSessionId))
  const focusedRuntime = normalizeId(readHostAtom(host && host.state && host.state.focusedSessionId))
  const targetIds = [focusedStored, focusedRuntime].filter(Boolean)
  const eventIds = [eventSid, payloadStored].filter(Boolean)
  if (!targetIds.length || !eventIds.length) return null
  if (!eventIds.some(id => targetIds.includes(id))) return null
  const focusedProfile = normalizeId(readHostAtom(host && host.state && host.state.focusedSessionProfile))
  const eventProfile = normalizeId(event.profile)
  if (eventProfile && focusedProfile && eventProfile !== focusedProfile) return null
  const profile = focusedProfile || eventProfile
  const sessionId = focusedStored || payloadStored || eventSid || focusedRuntime
  if (!sessionId) return null
  return { profile, sessionId }
}

function subscribeSessionUsageEvents(ctx) {
  if (!ctx || typeof ctx.onEvent !== 'function') return
  const listener = event => {
    const target = sessionUsageEventTarget(event)
    if (!target) return
    if (!queryClient || typeof queryClient.invalidateQueries !== 'function') return
    queryClient.invalidateQueries({ queryKey: [ID, SESSION_USAGE_KIND, target.profile, target.sessionId] })
  }
  for (const type of SESSION_USAGE_EVENT_TYPES) ctx.onEvent(type, listener)
}

function useSessionUsage(ctx, profile, sessionId, model, enabled) {
  return useQuery({
    queryKey: sessionQueryKey(profile, sessionId, model),
    queryFn: () => ctx.rest(
      `/session-usage?session_id=${encodeURIComponent(sessionId || '')}`,
      profile ? { profile } : {}
    ),
    enabled: Boolean(enabled && sessionId),
    staleTime: 5000,
    refetchInterval: 30000,
    retry: false
  }) || {}
}

function resetLabel(iso) {
  if (!iso) return ''
  const date = new Date(iso)
  if (Number.isNaN(date.getTime())) return ''
  return date.toLocaleString([], { weekday: 'short', hour: 'numeric', minute: '2-digit' })
}

function windowLine(word, left, resetAt) {
  const when = resetLabel(resetAt)
  return when
    ? `${word} ${pct(left)} remaining · resets ${when}`
    : `${word} ${pct(left)} remaining · reset time unknown`
}

const WINDOW_STYLE = {
  color: 'var(--ui-text-tertiary)',
  fontSize: 10.5,
  minWidth: 0,
  overflowWrap: 'anywhere',
  fontVariantNumeric: 'tabular-nums'
}

const PILL_LOGIN_STYLE = {
  display: 'inline-block',
  maxWidth: 76,
  overflow: 'hidden',
  textOverflow: 'ellipsis',
  whiteSpace: 'nowrap',
  flexShrink: 0,
  paddingLeft: 5,
  marginLeft: 1,
  borderLeft: '1px solid var(--ui-stroke-secondary)',
  fontSize: 10,
  lineHeight: 1.2,
  color: 'var(--ui-text-tertiary)',
  verticalAlign: 'middle'
}

function poolModifier(health) {
  if (health === 'ok') return 'good'
  if (health === 'hot') return 'warn'
  if (health === 'benched' || health === 'exhausted') return 'bad'
  return 'muted'
}

function accountTone(status) {
  return status === 'ok' ? 'good' : 'bad'
}

function SessionQuotaSection({ usage }) {
  if (!usage || usage.state === 'none') return null
  if (usage.state === 'pending' || usage.pending) {
    return jsx(Section, {
      label: 'This session',
      children: [jsx('div', {
        'data-session-quota': 'pending',
        style: { padding: '5px 0', borderBottom: '1px solid var(--ui-stroke-secondary)', fontSize: 11, color: 'var(--ui-text-tertiary)' },
        children: 'Antigravity login pending assignment.'
      })]
    })
  }
  const login = usage.login
  if (!login) return null
  const status = login.status || 'ok'
  const statusWord = ACCOUNT_STATUS_LABEL[status] || status
  const statusTone = accountTone(status)
  const pool = login.pool || null
  const poolId = login.pool_id || ''
  const poolHealth = pool ? (pool.health || 'error') : null
  const poolTone = poolHealth ? poolModifier(poolHealth) : 'muted'
  const poolWord = poolHealth ? (HEALTH_LABEL[poolHealth] || poolHealth) : null
  return jsx(Section, {
    label: 'This session',
    title: 'The saved Antigravity login this session draws from and its own quota pools. It never re-picks a login.',
    children: [jsxs('div', {
      'data-session-quota': '',
      'data-session-login': login.id || '',
      'data-session-pool': poolId,
      style: { padding: '5px 0', borderBottom: '1px solid var(--ui-stroke-secondary)', minWidth: 0 },
      children: [
        jsxs('div', {
          style: { display: 'grid', gridTemplateColumns: 'minmax(0, 1fr) auto', gap: '2px 8px', alignItems: 'baseline' },
          children: [
            jsxs('div', {
              style: { display: 'flex', alignItems: 'center', gap: 6, fontWeight: 600, minWidth: 0, overflowWrap: 'anywhere' },
              children: [
                jsx(ProviderIcon, { id: 'agy', tone: statusTone }),
                jsx('span', { 'data-session-login-name': '', style: { minWidth: 0 }, children: login.label || login.id || 'Unknown' }),
                jsx('span', {
                  'data-session-status': status,
                  style: { fontSize: 10, fontWeight: 600, flexShrink: 0, color: TONE_COLOR[statusTone] || TONE_COLOR.muted },
                  children: statusWord
                })
              ]
            }),
            poolWord ? jsx('span', {
              'data-session-pool-health': poolHealth || '',
              style: { fontSize: 10, fontWeight: 600, flexShrink: 0, color: TONE_COLOR[poolTone] || TONE_COLOR.muted },
              children: `${POOL_LABEL[poolId] || poolId} ${poolWord}`
            }) : null
          ]
        }),
        login.stale ? jsx('div', {
          'data-session-stale': '',
          style: { ...WINDOW_STYLE, color: 'var(--ui-text-quaternary)', fontSize: 10 },
          children: 'Reading is stale.'
        }) : null,
        pool ? jsx('div', {
          'data-session-window': 'short',
          style: WINDOW_STYLE,
          children: windowLine('5-hour', pool.short_left, pool.short_reset_at)
        }) : null,
        pool ? jsx('div', {
          'data-session-window': 'weekly',
          style: WINDOW_STYLE,
          children: windowLine('weekly', pool.weekly_left, pool.weekly_reset_at)
        }) : null,
        !pool && status === 'ok' ? jsx('div', {
          'data-session-window-missing': '',
          style: WINDOW_STYLE,
          children: poolId ? `${POOL_LABEL[poolId] || poolId} reading unavailable.` : 'Pool reading unavailable.'
        }) : null
      ]
    })]
  })
}

function AgyLoginsSection({ accounts, activeLoginId }) {
  const entries = Object.entries(accounts || {}).sort((a, b) => {
    const pa = Number.isFinite(a[1] && a[1].priority) ? a[1].priority : 0
    const pb = Number.isFinite(b[1] && b[1].priority) ? b[1].priority : 0
    if (pa !== pb) return pa - pb
    return String((a[1] && a[1].label) || a[0]).localeCompare(String((b[1] && b[1].label) || b[0]))
  })
  if (!entries.length) return null
  return jsx(Section, {
    label: 'Antigravity logins',
    title: 'Each configured Antigravity login with its own quota pools, in priority order. A session stays on its saved login.',
    children: entries.map(([id, account]) => {
      const status = account.status || 'failed'
      const tone = accountTone(status)
      const pools = ['agy-gemini', 'agy-3p'].filter(poolId => account.pools && account.pools[poolId])
      return jsxs('div', {
        'data-agy-login': id,
        'data-active-login': id === activeLoginId ? 'true' : undefined,
        style: { padding: '4px 0', borderBottom: '1px dotted var(--ui-stroke-secondary)', minWidth: 0 },
        children: [
          jsxs('div', {
            style: { display: 'grid', gridTemplateColumns: 'minmax(0, 1fr) auto', gap: '2px 8px', alignItems: 'baseline' },
            children: [
              jsxs('div', {
                style: { display: 'flex', alignItems: 'center', gap: 5, fontWeight: 600, minWidth: 0, overflowWrap: 'anywhere' },
                children: [
                  jsx(ProviderIcon, { id: 'agy', tone }),
                  account.label || id,
                  id === activeLoginId
                    ? jsx('span', {
                        'data-login-active-tag': '',
                        style: { fontSize: 9.5, fontWeight: 500, color: 'var(--ui-text-tertiary)', flexShrink: 0 },
                        children: 'this session'
                      })
                    : null
                ]
              }),
              jsx('span', {
                'data-login-status': status,
                style: { fontSize: 10, fontWeight: 600, flexShrink: 0, color: TONE_COLOR[tone] || TONE_COLOR.muted },
                children: ACCOUNT_STATUS_LABEL[status] || status
              })
            ]
          }),
          pools.length ? pools.map(poolId => {
            const pool = account.pools[poolId] || {}
            const health = pool.health || 'error'
            const poolTone = poolModifier(health)
            const paceStr = paceChip(pool.pace)
            return jsxs('div', {
              'data-login-pool': poolId,
              style: { marginTop: 2, paddingLeft: 6, borderLeft: '2px solid var(--ui-stroke-secondary)', minWidth: 0 },
              children: [
                jsxs('div', {
                  style: { display: 'flex', justifyContent: 'space-between', gap: 8, fontSize: 11, fontWeight: 600, minWidth: 0 },
                  children: [
                    jsx('span', { style: { minWidth: 0, overflowWrap: 'anywhere' }, children: POOL_LABEL[poolId] || poolId }),
                    jsxs('span', {
                      style: { fontSize: 10, fontWeight: 600, flexShrink: 0, fontVariantNumeric: 'tabular-nums', color: TONE_COLOR[poolTone] || TONE_COLOR.muted },
                      children: [HEALTH_LABEL[health] || health, paceStr != null ? ` ${paceStr}` : '']
                    })
                  ]
                }),
                jsx('div', {
                  'data-login-window': 'short',
                  style: WINDOW_STYLE,
                  children: windowLine('5-hour', pool.short_left, pool.short_reset_at)
                }),
                jsx('div', {
                  'data-login-window': 'weekly',
                  style: WINDOW_STYLE,
                  children: windowLine('weekly', pool.weekly_left, pool.weekly_reset_at)
                })
              ]
            }, poolId)
          }) : jsx('div', {
            style: { ...WINDOW_STYLE, paddingLeft: 6, fontSize: 10 },
            children: 'No pool reading.'
          }, 'no-pools')
        ]
      }, id)
    })
  })
}

function SessionLoginLabel({ ctx }) {
  const session = useReadComposerSession()
  const profile = useHostValue((host && host.state && host.state.focusedSessionProfile) || VALUE_NONE)
  const model = useHostValue((host && host.state && host.state.model) || VALUE_NONE)
  const sessionId = session ? (session.storedSessionId || session.sessionId) : null
  const stateQ = useQuery({
    queryKey: stateQueryKey(profile),
    queryFn: () => ctx.rest('/state', profile ? { profile } : {}),
    staleTime: 30000,
    refetchInterval: 60000
  }) || {}
  const accountsOn = Boolean(stateQ.data && stateQ.data.agy_accounts)
  const usageQ = useSessionUsage(ctx, profile, sessionId, model, accountsOn)
  if (!accountsOn || !sessionId || !usageQ.data) return null
  const usage = usageQ.data
  if (usage.state === 'pending' || usage.pending) {
    return jsx('span', {
      'data-session-login-label': 'pending',
      title: 'Antigravity login pending assignment',
      style: PILL_LOGIN_STYLE,
      children: 'pending'
    })
  }
  if (usage.state !== 'bound' || !usage.login) return null
  const login = usage.login
  const label = login.label || login.id || 'Unknown'
  const status = login.status || 'ok'
  const poolWord = login.pool_id ? (POOL_LABEL[login.pool_id] || login.pool_id) : ''
  const detail = status === 'ok' ? (poolWord ? `${poolWord} pool` : 'quota source') : (ACCOUNT_STATUS_LABEL[status] || status)
  const title = `Antigravity quota source: ${label} · ${detail}`
  return jsx('span', {
    'data-session-login-label': login.id || 'bound',
    'data-session-login-status': status,
    title,
    style: PILL_LOGIN_STYLE,
    children: label
  })
}

function activeSessionLoginId(usage) {
  const login = usage && usage.login
  if (!login) return null
  if (login.status === 'remapped' || login.status === 'missing') return null
  return login.id || null
}

function configuredAgyChip(usage) {
  if (!usage || usage.pending || usage.state !== 'bound') return null
  const login = usage.login
  if (!login || login.status !== 'ok' || login.stale) return null
  const pool = login.pool
  if (!pool) return null
  const weekly = pool.weekly_left
  const pace = pool.pace
  if (!Number.isFinite(weekly) && !Number.isFinite(pace)) return null
  const health = pool.health || 'error'
  const t = HEALTH_TONE[health] || 'muted'
  const poolId = login.pool_id || ''
  const poolLabel = POOL_LABEL[poolId] || poolId || 'quota'
  const value = Number.isFinite(weekly) && weekly <= 0 ? '0%' : (paceChip(pace) ?? pct(weekly))
  const remainingText = Number.isFinite(weekly) ? `${pct(weekly)} remaining` : 'reading unavailable'
  const paceText = Number.isFinite(pace) ? ` Pace headroom ${signed(pace)}.` : ''
  const label = `Antigravity ${login.label || login.id || 'login'} ${poolLabel} weekly ${remainingText}.${paceText} Status ${HEALTH_LABEL[health] || health}.`
  return jsxs('span', {
    'data-agy-chip': '',
    'data-agy-chip-login': login.id || '',
    'data-agy-chip-pool': poolId,
    'aria-label': label,
    title: label,
    style: { display: 'inline-flex', alignItems: 'center', gap: 3 },
    children: [
      jsx(ProviderIcon, { id: 'agy', tone: t }),
      jsx('span', { style: valueStyle(t), children: value })
    ]
  }, 'agy')
}

function PaygSection({ data }) {
  const o = data.openrouter || {}
  const ci = data.cheaperinference || {}
  const models = (ci.status === 'ok' ? (ci.models || []) : [])
    .filter(row => String(row.id).startsWith('deepseek') && !String(row.id).endsWith('-ultrafast'))
    .slice(0, 2)
  const spend = ci.status === 'ok' ? (ci.spend || null) : null
  const shortModel = id => String(id).replace(/^deepseek-v4\.1-flash-/, '').replace(/-/g, ' ')
  return jsx(Section, { label: 'Pay per use', children: [
    jsxs('div', {
      'data-payg-openrouter': '',
      style: { display: 'grid', gridTemplateColumns: 'minmax(0, 1fr) auto', gap: '1px 10px', padding: '3px 0',
        borderBottom: '1px dotted var(--ui-stroke-secondary)', minWidth: 0 },
      children: [
        jsxs('div', { style: { display: 'flex', alignItems: 'center', gap: 6, fontWeight: 600, minWidth: 0 }, children: [
          jsx(ProviderIcon, { id: 'openrouter', tone: orTone(o) }), 'OpenRouter'
        ] }),
        jsx('div', { style: { fontWeight: 700, textAlign: 'right', fontVariantNumeric: 'tabular-nums' }, children: `D ${money(o.today)}  W ${money(o.week)}` }),
        jsx('div', { style: { color: 'var(--ui-text-tertiary)', fontSize: 10.5 }, children: 'UTC spend' }),
        jsx('div', { style: { color: 'var(--ui-text-tertiary)', fontSize: 10.5, textAlign: 'right', fontVariantNumeric: 'tabular-nums' }, children: `M ${money(o.month)} · bal ${money(o.balance)}` })
      ]
    }),
    jsxs('div', {
      'data-payg-cheaperinference': '',
      style: { display: 'grid', gridTemplateColumns: 'minmax(0, 1fr) auto', gap: '1px 10px', padding: '3px 0',
        borderBottom: '1px dotted var(--ui-stroke-secondary)', minWidth: 0 },
      children: [
        jsxs('div', { style: { display: 'flex', alignItems: 'center', gap: 6, fontWeight: 600, minWidth: 0 }, children: [
          jsx(ProviderIcon, { id: 'cheaperinference', tone: ciTone(spend) }), 'Cheaper Inference'
        ] }),
        jsx('div', { style: { fontWeight: 700, textAlign: 'right', fontVariantNumeric: 'tabular-nums' }, children:
          spend ? `D ${money(spend.today)}  W ${money(spend.week)}` : '–' }),
        jsx('div', { style: { color: 'var(--ui-text-tertiary)', fontSize: 10.5 }, children: 'UTC spend' }),
        jsx('div', {
          title: Number.isFinite(spend?.balance) ? 'Available wallet balance, after holds for unsettled requests' : undefined,
          style: { color: 'var(--ui-text-tertiary)', fontSize: 10.5, textAlign: 'right', fontVariantNumeric: 'tabular-nums' }, children:
          spend ? `M ${money(spend.month)}${Number.isFinite(spend.balance) ? ` · bal ${money(spend.balance)}` : ''}`
            : (ci.spend_error || ci.error || 'spend unavailable') })
      ]
    }),
    models.length ? jsxs('div', { 'data-ci-rates': '', style: { paddingTop: 2, minWidth: 0 }, children: [
      jsx('div', { style: { fontSize: 10, color: 'var(--ui-text-tertiary)', paddingBottom: 1 }, children: 'deepseek · $/M in/out' }),
      ...models.map(row => jsxs('div', {
        'data-ci-model': row.id,
        style: { display: 'grid', gridTemplateColumns: 'minmax(0, 1fr) 46px 46px 30px', gap: '0 6px',
          fontSize: 10.5, fontVariantNumeric: 'tabular-nums', padding: '1px 0', minWidth: 0 },
        children: [
          jsx('span', { title: row.id, style: { fontWeight: row.id === ci.active_model ? 700 : 500 }, children: shortModel(row.id) }),
          jsx('span', { style: { textAlign: 'right' }, children: rate(row.input) }),
          jsx('span', { style: { textAlign: 'right' }, children: rate(row.output) }),
          jsx('span', { style: { textAlign: 'right', color: 'var(--ui-text-tertiary)' },
            children: row.discount ? `-${Math.round(row.discount)}%` : '—' })
        ]
      }, row.id)),
      models.some(row => row.id === ci.active_model)
        ? jsx('div', { style: { color: 'var(--ui-text-tertiary)', fontSize: 10, paddingTop: 1 }, children: 'Bold = current model' })
        : null
    ] }) : null
  ] })
}

function Models24hSection({ stats }) {
  const rows = Array.isArray(stats?.models) ? stats.models : []
  if (!rows.length) return null
  const totals = stats?.totals || null
  const totalFresh = totals ? (Number(totals.input_tokens || 0) + Number(totals.output_tokens || 0)) : null
  return jsx(Section, {
    label: 'Last 24h · models',
    title: 'Sessions started in the last 24 hours from Hermes state.db (read-only, no extra storage).',
    children: [
      jsxs('div', {
        'data-models-24h': '',
        style: { paddingTop: 1, minWidth: 0 },
        children: [
          jsxs('div', {
            style: { display: 'grid', gridTemplateColumns: 'minmax(0, 1fr) 36px 44px 42px', gap: '0 6px',
              fontSize: 9.5, color: 'var(--ui-text-quaternary)', paddingBottom: 1 },
            children: [
              jsx('span', { children: 'Model' }),
              jsx('span', { style: { textAlign: 'right' }, children: 'Calls' }),
              jsx('span', { style: { textAlign: 'right' }, children: 'In/Out' }),
              jsx('span', { style: { textAlign: 'right' }, children: 'Cache' })
            ]
          }),
          ...rows.map(row => {
            const fresh = Number(row.input_tokens || 0) + Number(row.output_tokens || 0)
            const tip = `${row.model} (${row.provider || 'other'}): ${row.api_calls || 0} calls, ` +
              `${compactCount(row.input_tokens || 0)} in, ${compactCount(row.output_tokens || 0)} out, ` +
              `${compactCount(row.cache_read_tokens || 0)} cached`
            return jsxs('div', {
              'data-model-24h-row': `${row.provider || 'other'}:${row.model}`,
              title: tip,
              style: { display: 'grid', gridTemplateColumns: 'minmax(0, 1fr) 36px 44px 42px', gap: '0 6px',
                alignItems: 'center', fontSize: 10.5, fontVariantNumeric: 'tabular-nums', padding: '1.5px 0', minWidth: 0 },
              children: [
                jsxs('span', { style: { display: 'inline-flex', alignItems: 'center', gap: 5, minWidth: 0, overflow: 'hidden' }, children: [
                  jsx(ProviderIcon, { id: row.provider || 'other', tone: 'muted', size: 11 }),
                  jsx('span', { style: { overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }, children: shortModelLabel(row.model) })
                ] }),
                jsx('span', { style: { textAlign: 'right' }, children: compactCount(row.api_calls || 0) }),
                jsx('span', { style: { textAlign: 'right' }, children: compactCount(fresh) }),
                jsx('span', { style: { textAlign: 'right', color: 'var(--ui-text-tertiary)' }, children: compactCount(row.cache_read_tokens || 0) })
              ]
            }, `${row.provider || 'other'}:${row.model}`)
          }),
          totals ? jsx('div', {
            'data-models-24h-totals': '',
            style: { color: 'var(--ui-text-quaternary)', fontSize: 10, paddingTop: 2, fontVariantNumeric: 'tabular-nums' },
            children: `Total: ${compactCount(totals.api_calls || 0)} calls · ${compactCount(totalFresh)} in/out · ${compactCount(totals.cache_read_tokens || 0)} cached`
          }) : null
        ]
      })
    ]
  })
}

function RolePolicySection({ policy }) {
  if (!policy) return null
  const groups = Array.isArray(policy.role_groups) ? policy.role_groups : []
  const pools = Object.entries(policy.pools || {}).filter(([, entry]) => entry && entry.status && entry.status !== 'normal')
  if (!groups.length && !pools.length && !policy.error) return null
  return jsx(Section, {
    label: 'Role policy',
    title: policy.path || 'model-policy.yaml',
    children: [
      ...groups.map((group, idx) => jsx('div', {
        'data-policy-role': idx,
        style: { fontSize: 10.5, padding: '1.5px 0', minWidth: 0, overflowWrap: 'anywhere' },
        children: `${group.roles.join(' / ')} -> ${group.model || '?'}`
      }, `${idx}:${group.roles.join(',')}`)),
      pools.length ? jsx('div', {
        'data-policy-pools': '',
        style: { color: 'var(--ui-text-tertiary)', fontSize: 10, paddingTop: 1 },
        children: `Pools: ${pools.map(([id, entry]) => `${id} ${entry.status}`).join(' · ')}`
      }) : null,
      policy.error ? jsx('div', { style: { color: TONE_COLOR.warn, fontSize: 10 }, children: policy.error }) : null
    ]
  })
}

function Panel({ data, ctx }) {
  const [busy, setBusy] = useState(false)
  const focusedSessionId = useHostValue((host && host.state && host.state.focusedStoredSessionId) || VALUE_NONE)
  const focusedProfile = useHostValue((host && host.state && host.state.focusedSessionProfile) || VALUE_NONE)
  const hostModel = useHostValue((host && host.state && host.state.model) || VALUE_NONE)
  const accounts = data.agy_accounts && data.agy_accounts.accounts ? data.agy_accounts.accounts : null
  const sessionUsage = useSessionUsage(ctx, focusedProfile, focusedSessionId, hostModel, Boolean(accounts))
  const { data: models24h } = useQuery({
    queryKey: MODELS_24H_KEY,
    queryFn: () => ctx.rest('/models-24h'),
    staleTime: 60000,
    retry: false
  })
  const refresh = async () => {
    const profile = focusedProfile
    setBusy(true)
    try {
      const fresh = await ctx.rest('/refresh', {
        method: 'POST',
        timeoutMs: 90000,
        ...(profile ? { profile } : {})
      })
      queryClient.setQueryData(stateQueryKey(profile), fresh)
      queryClient.invalidateQueries({ queryKey: MODELS_24H_KEY })
      if (queryClient && typeof queryClient.invalidateQueries === 'function') {
        queryClient.invalidateQueries({ queryKey: [ID, SESSION_USAGE_KIND, profile || ''] })
      }
    } catch (e) {
      queryClient.invalidateQueries({ queryKey: stateQueryKey(profile) })
    } finally {
      setBusy(false)
    }
  }
  const subs = (data.cards || []).filter(c => !isAgy(c))
  const readable = subs.filter(c => Number.isFinite(remaining(c.used_percent)))
  const blank = subs.filter(c => !Number.isFinite(remaining(c.used_percent)))
  const agyCard = (data.cards || []).find(isAgy)
  return jsxs('div', {
    'data-subscription-panel': '',
    style: { fontSize: 12, padding: 4, minWidth: 0, maxWidth: '100%', maxHeight: 'min(84dvh, calc(100dvh - 40px))', overflow: 'auto', overflowWrap: 'anywhere' },
    children: [
    jsxs('div', { style: { display: 'flex', justifyContent: 'space-between', alignItems: 'baseline', gap: 8, fontWeight: 600 }, children: [
      jsx('span', { children: 'Usage' }),
      jsx('span', { style: { color: 'var(--ui-text-quaternary)', fontSize: 10, fontWeight: 400 },
        children: data.written_at ? `read ${new Date(data.written_at).toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' })}` : 'not read yet' })
    ] }),
    accounts ? jsx(SessionQuotaSection, { usage: sessionUsage.data || null }) : null,
    jsx(Section, { label: 'Subscriptions', children: [
      ...readable.map(c => jsx(Row, { c }, c.id)),
      (agyCard && !accounts) ? jsx(AgyDetails, { c: agyCard }, 'agy') : null,
      blank.length ? jsx('div', { style: { color: 'var(--ui-text-quaternary)', fontSize: 10, paddingTop: 2 },
        children: `No reading: ${blank.map(c => c.name).join(', ')}` }) : null
    ] }),
    accounts ? jsx(AgyLoginsSection, {
      accounts,
      activeLoginId: activeSessionLoginId(sessionUsage.data || null)
    }) : null,
    jsx(PaygSection, { data }),
    jsx(Models24hSection, { stats: models24h }),
    jsx(RolePolicySection, { policy: data.policy }),
    jsx('div', { 'data-routing-summary': '', style: { color: 'var(--ui-text-quaternary)', fontSize: 10, margin: '6px 0 6px' }, children:
      'Quota percentages are remaining; +/- is pace headroom in percentage points. ' +
      'Fuel gauge only: it reports quota and never picks or switches a model.' }),
    jsxs('div', { style: { display: 'flex', justifyContent: 'space-between', alignItems: 'center' }, children: [
      jsx('span', { style: { color: 'var(--ui-text-quaternary)', fontSize: 10 },
        children: 'Antigravity pools are separate; each is paced on its own week.' }),
      jsx(Button, { variant: 'ghost', size: 'sm', disabled: busy, onClick: refresh, children: busy ? 'Reading…' : 'Refresh' })
    ] })
  ] })
}

function Meter({ ctx }) {
  const [open, setOpen] = useState(false)
  const focusedSessionId = useHostValue((host && host.state && host.state.focusedStoredSessionId) || VALUE_NONE)
  const focusedProfile = useHostValue((host && host.state && host.state.focusedSessionProfile) || VALUE_NONE)
  const hostModel = useHostValue((host && host.state && host.state.model) || VALUE_NONE)
  const { data, error } = useQuery({
    queryKey: stateQueryKey(focusedProfile),
    queryFn: () => ctx.rest('/state', focusedProfile ? { profile: focusedProfile } : {}),
    refetchInterval: 60000,
    staleTime: 30000
  })
  const accounts = data && data.agy_accounts && data.agy_accounts.accounts ? data.agy_accounts.accounts : null
  const configured = Boolean(accounts)
  const sessionUsage = useSessionUsage(ctx, focusedProfile, focusedSessionId, hostModel, configured)
  const hasData = Boolean(data)
  // Mark the statusbar slot wrapper that holds the meter (the bar's last
  // cluster) once the meter renders so the layout rule stays static instead of
  // using a `:has` selector.
  useEffect(() => {
    if (!hasData) return
    const slots = [...document.querySelectorAll('[data-subscription-meter]')]
      .map(button => {
        const last = button.closest('[data-slot="statusbar"]')?.lastElementChild
        return last?.contains(button) ? last : null
      })
      .filter(Boolean)
    for (const slot of slots) slot.setAttribute('data-subscription-meter-slot', '')
    return () => {
      for (const slot of slots) slot.removeAttribute('data-subscription-meter-slot')
    }
  }, [hasData])
  if (error && !data) {
    return jsx(Tip, { label: 'Usage meter: the model-routing backend is not reachable. Is the plugin enabled in plugins.enabled?',
      children: jsx('span', { style: { fontSize: 11, color: 'var(--ui-text-quaternary)', padding: '0 6px' }, children: 'usage –' }) })
  }
  if (!data) return null
  const o = data.openrouter || {}
  const ci = data.cheaperinference || {}
  const ciSpend = ci.status === 'ok' ? (ci.spend || null) : null
  const configuredChip = configured ? configuredAgyChip(sessionUsage.data || null) : null
  const hasAgyCard = (data.cards || []).some(isAgy)
  const subChips = (data.cards || []).flatMap(c => {
    if (isAgy(c)) {
      if (configured) return configuredChip ? [configuredChip] : []
      const summary = agySummary(c)
      if (!summary) return []
      const label = `${agyAccess(c)} Status ${HEALTH_LABEL[healthOf(c)] || healthOf(c)}.`
      const t = agyTone(c)
      const value = summary.remaining_percent <= 0 ? '0%' : (paceChip(summary.pace_delta) ?? pct(summary.remaining_percent))
      return [jsxs('span', {
        'data-agy-chip': '', 'aria-label': label, title: label,
        style: { display: 'inline-flex', alignItems: 'center', gap: 3 },
        children: [
          jsx(ProviderIcon, { id: 'agy', tone: t }),
          jsx('span', { style: valueStyle(t), children: value })
        ]
      }, c.id)]
    }
    const left = remaining(c.used_percent)
    if (!Number.isFinite(left)) return []
    const [t, word] = tone(c)
    const paceLabel = Number.isFinite(c.pace_delta) ? `, pace headroom ${signed(c.pace_delta)}` : ''
    const label = `${c.name} ${pct(left)} remaining${paceLabel}, ${word}`
    const value = left <= 0 ? '0%' : (paceChip(c.pace_delta) ?? pct(left))
    return [jsxs('span', {
      'data-sub-chip': c.id, 'aria-label': label, title: label,
      style: { display: 'inline-flex', alignItems: 'center', gap: 3 },
      children: [
        jsx(ProviderIcon, { id: c.id, tone: t }),
        jsx('span', { style: valueStyle(t), children: value })
      ]
    }, c.id)]
  })
  if (configured && !hasAgyCard && configuredChip) subChips.push(configuredChip)
  const ciT = ciTone(ciSpend)
  const ciDetail = ciSpend
    ? `Cheaper Inference spending: today (UTC) ${money(ciSpend.today)}, this week (UTC) ${money(ciSpend.week)}` +
      `, this month (UTC) ${money(ciSpend.month)}`
    : 'Cheaper Inference spend unavailable'
  const ciChip = ciSpend
    ? jsxs('span', { 'data-ci-chip': '', 'aria-label': ciDetail, title: ciDetail,
        style: { display: 'inline-flex', alignItems: 'center', gap: 3 }, children: [
          jsx(ProviderIcon, { id: 'cheaperinference', tone: ciT }),
          jsx('span', { style: valueStyle(ciT), children: `${barDollar(ciSpend.today)}/${barDollar(ciSpend.week)}` })
        ] }, 'ci')
    : null
  const orT = orTone(o)
  const costDetail = `OpenRouter spending: today (UTC) ${money(o.today)}, this week (UTC) ${money(o.week)}`
  const cost = jsxs('span', {
    'data-or-chip': '', 'aria-label': costDetail, title: costDetail,
    style: { display: 'inline-flex', alignItems: 'center', gap: 3 },
    children: [
      jsx(ProviderIcon, { id: 'openrouter', tone: orT }),
      jsx('span', { style: valueStyle(orT), children: `${barDollar(o.today)}/${barDollar(o.week)}` })
    ]
  }, 'or')
  const paygChips = [ciChip, cost].filter(Boolean)
  const sep = subChips.length && paygChips.length
    ? jsx('span', { 'aria-hidden': 'true', style: { width: 1, height: 10, background: 'var(--ui-stroke-secondary)', flexShrink: 0 } }, 'sep')
    : null
  const barItems = [...subChips, sep, ...paygChips]
  return jsxs(Popover, { open, onOpenChange: setOpen, children: [
    jsx('style', { children: METER_CSS }),
    jsx(PopoverTrigger, { asChild: true, children: jsxs(Button, {
      variant: 'ghost', size: 'micro', 'aria-label': 'Subscription usage',
      'data-subscription-meter': '',
      children: [
        jsxs('span', { 'data-usage-full': '', style: { display: 'inline-flex', alignItems: 'center', flexWrap: 'nowrap', whiteSpace: 'nowrap', gap: 9, fontSize: 11, color: 'var(--ui-text-secondary)' }, children: barItems }, 'full'),
        jsxs('span', { 'data-usage-compact': '', style: { alignItems: 'center', flexWrap: 'nowrap', whiteSpace: 'nowrap', gap: 7, fontSize: 11, color: 'var(--ui-text-secondary)' }, children: barItems }, 'compact')
      ]
    }) }),
    jsx(PopoverContent, {
      side: 'top', align: 'end', collisionPadding: 8,
      style: { width: 'min(360px, calc(100dvw - 16px))', maxWidth: 'calc(100dvw - 16px)' },
      children: jsx(Panel, { data, ctx })
    })
  ] })
}

export default {
  id: ID,
  name: 'Usage meter',
  register(ctx) {
    subscribeSessionUsageEvents(ctx)
    ctx.register({ id: 'meter', area: STATUSBAR_AREAS.right, order: 5, render: () => jsx(Meter, { ctx }) })
    ctx.register({
      id: 'model-login',
      area: MODEL_PILL_TRAIL_AREA,
      order: 5,
      render: () => jsx(SessionLoginLabel, { ctx })
    })
  }
}
