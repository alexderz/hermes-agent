import { cleanup, render, within } from '@testing-library/react'
import type { ReactNode } from 'react'
import { afterEach, expect, it, vi } from 'vitest'

// The plugin's public JS entry is intentionally untyped; exercise its registered UI.
// @ts-expect-error -- standalone plugin entry has no TypeScript declaration
import plugin from '../../../../plugins/model-routing/desktop/plugin.js'

const fixture = vi.hoisted(() => ({
  showPanel: false,
  models24h: {
    window_hours: 24,
    scope: 'new_sessions',
    models: [
      { model: 'deepseek-v4.1-flash-1017', provider: 'cheaperinference', api_calls: 2204, input_tokens: 6_971_308, output_tokens: 969_453, cache_read_tokens: 109_434_180 },
      { model: 'gemini-4-neon', provider: 'agy', api_calls: 28, input_tokens: 5_235_024, output_tokens: 974_530, cache_read_tokens: 116_218_423 },
      { model: 'deepseek/deepseek-v4.1-flash-1017', provider: 'openrouter', api_calls: 1073, input_tokens: 1_923_686, output_tokens: 623_127, cache_read_tokens: 206_114_688 }
    ] as Array<Record<string, unknown>>,
    totals: { api_calls: 3305, input_tokens: 14_130_018, output_tokens: 2_567_110, cache_read_tokens: 431_767_291, models: 3 } as Record<string, unknown> | null
  },
  data: {
    cards: [
      { id: 'claude', name: 'Claude', used_percent: 40 as number | null | undefined,
        short_used_percent: 15 as number | null | undefined, pace_used_percent: 9 as number | null | undefined,
        fresh: true, eligible: true, pace_delta: 2 as number | null | undefined },
      { id: 'codex', name: 'ChatGPT', used_percent: 70, fresh: true, eligible: true, pace_delta: 3 },
      { id: 'supergrok', name: 'SuperGrok', used_percent: 15, fresh: true, eligible: true, pace_delta: 4 }
    ],
    pick: null as Record<string, unknown> | null,
    on_demand: { active: false, reason: '' } as Record<string, unknown>,
    openrouter: { week: 12.34 as number | null | undefined, today: 1.23 as number | null | undefined, month: 35.04, balance: 92.66 },
    cheaperinference: {
      status: 'ok' as string,
      spend: { today: 0.42, week: 1.9, month: 4.47, balance: 7.5 } as Record<string, unknown> | null,
      active_model: 'deepseek-v4.1-flash-1017' as string | null,
      models: [
        { id: 'deepseek-v4.1-flash-1017', provider: 'DeepSeek', input: 0.066, output: 0.264, discount: 56 },
        { id: 'deepseek-v4.1-flash-1017-fast', provider: 'DeepSeek', input: 0.51, output: 2.04, discount: 15 }
      ] as Array<Record<string, unknown>>
    }
  }
}))

vi.mock('@hermes/plugin-sdk', () => ({
  Button: ({ children, 'aria-label': label }: { children: ReactNode; 'aria-label': string }) => (
    <button aria-label={label}>{children}</button>
  ),
  Popover: ({ children }: { children: ReactNode }) => <>{children}</>,
  PopoverContent: ({ children }: { children: ReactNode }) => fixture.showPanel ? <div data-testid="usage-panel">{children}</div> : null,
  PopoverTrigger: ({ children }: { children: ReactNode }) => <>{children}</>,
  STATUSBAR_AREAS: { right: 'right' },
  Tip: ({ children }: { children: ReactNode }) => <>{children}</>,
  queryClient: {},
  useQuery: ({ queryKey }: { queryKey?: string[] }) => {
    if (queryKey?.[1] === 'models-24h') {return { data: fixture.models24h }}

    return { data: fixture.data }
  }
}))

afterEach(() => {
  cleanup()
  fixture.showPanel = false
  Object.assign(fixture.data.cards[0], { used_percent: 40, short_used_percent: 15, pace_used_percent: 9, pace_delta: 2 })
  fixture.data.openrouter.week = 12.34
  fixture.data.openrouter.today = 1.23
  fixture.data.openrouter.balance = 92.66
  fixture.models24h.models = [
    { model: 'deepseek-v4.1-flash-1017', provider: 'cheaperinference', api_calls: 2204, input_tokens: 6_971_308, output_tokens: 969_453, cache_read_tokens: 109_434_180 },
    { model: 'gemini-4-neon', provider: 'agy', api_calls: 28, input_tokens: 5_235_024, output_tokens: 974_530, cache_read_tokens: 116_218_423 },
    { model: 'deepseek/deepseek-v4.1-flash-1017', provider: 'openrouter', api_calls: 1073, input_tokens: 1_923_686, output_tokens: 623_127, cache_read_tokens: 206_114_688 }
  ]
  fixture.models24h.totals = { api_calls: 3305, input_tokens: 14_130_018, output_tokens: 2_567_110, cache_read_tokens: 431_767_291, models: 3 }
})

function meter() {
  let draw: (() => ReactNode) | undefined
  plugin.register({ register: (item: { render: () => ReactNode }) => { draw = item.render } })
  expect(draw).toBeTypeOf('function')

  return draw!()
}

it('shows provider icons with signed pace and today/week spend pairs without provider words', () => {
  const { container } = render(meter())

  for (const selector of ['[data-usage-compact]', '[data-usage-full]']) {
    const row = container.querySelector(selector)!
    expect(row.querySelector('[data-sub-chip="claude"]')?.textContent).toBe('+2')
    expect(row.querySelector('[data-sub-chip="codex"]')?.textContent).toBe('+3')
    expect(row.querySelector('[data-sub-chip="supergrok"]')?.textContent).toBe('+4')
    expect(row.querySelector('[data-sub-chip="claude"] [data-provider-icon="claude"]')?.getAttribute('data-tone')).toBe('good')
    expect(row.querySelector('[data-sub-chip="codex"] [data-provider-icon="codex"]')?.getAttribute('data-tone')).toBe('good')
    expect(row.querySelector('[data-sub-chip="supergrok"] [data-provider-icon="supergrok"]')?.getAttribute('data-tone')).toBe('good')
    expect(row.querySelector('[data-ci-chip]')?.textContent).toBe('$0.42/$2')
    expect(row.querySelector('[data-or-chip]')?.textContent).toBe('$1/$12')
    expect(row.querySelector('[data-or-chip]')?.getAttribute('aria-label')).toContain('today (UTC) $1.23')
    expect(row.querySelector('[data-or-chip]')?.getAttribute('aria-label')).toContain('this week (UTC) $12.34')
    expect(row.querySelector('[data-sub-chip="claude"]')?.getAttribute('aria-label')).toContain('60% remaining')
    expect(row.textContent).not.toMatch(/\b(Cl|GPT|Gr|CI|OR|left)\b/i)
    expect(row.querySelectorAll('[data-provider-icon][data-tone="good"]')).toHaveLength(3)
  }
})

it('shows unavailable cost as unknown while preserving real zero and sub-dollar cents', () => {
  const { container, rerender } = render(meter())
  const readouts = () => [...container.querySelectorAll('[data-usage-compact], [data-usage-full]')]

  for (const value of [null, undefined, Number.NaN, Number.POSITIVE_INFINITY]) {
    fixture.data.openrouter.week = value
    fixture.data.openrouter.today = 1.23
    rerender(meter())

    for (const row of readouts()) { expect(row.querySelector('[data-or-chip]')?.textContent).toBe('$1/–') }

    fixture.data.openrouter.week = 12.34
    fixture.data.openrouter.today = value
    rerender(meter())

    for (const row of readouts()) { expect(row.querySelector('[data-or-chip]')?.textContent).toBe('–/$12') }
  }

  for (const [value, label] of [[0, '$0'], [0.01, '$0.01'], [0.4, '$0.4'], [0.42, '$0.42'], [1, '$1'], [1.9, '$2'], [19.39, '$19'], [35.26, '$35']] as const) {
    fixture.data.openrouter.today = value
    fixture.data.openrouter.week = value
    rerender(meter())

    for (const row of readouts()) {
      expect(row.querySelector('[data-or-chip]')?.textContent).toBe(`${label}/${label}`)
      expect(row.querySelector('[data-or-chip]')?.getAttribute('aria-label')).toContain(`today (UTC) $${value.toFixed(2)}`)
    }
  }
})

it('colours OpenRouter icon by daily spend cap and low balance', () => {
  const { container, rerender } = render(meter())
  expect(container.querySelector('[data-usage-full] [data-or-chip] [data-provider-icon]')?.getAttribute('data-tone')).toBe('muted')

  fixture.data.openrouter.today = 22
  rerender(meter())
  expect(container.querySelector('[data-usage-full] [data-or-chip] [data-provider-icon]')?.getAttribute('data-tone')).toBe('warn')

  fixture.data.openrouter.today = 30
  rerender(meter())
  expect(container.querySelector('[data-usage-full] [data-or-chip] [data-provider-icon]')?.getAttribute('data-tone')).toBe('bad')

  fixture.data.openrouter.today = 2
  fixture.data.openrouter.balance = 10
  rerender(meter())
  expect(container.querySelector('[data-usage-full] [data-or-chip] [data-provider-icon]')?.getAttribute('data-tone')).toBe('warn')
})

it('uses remaining quota and signed pace consistently in the bar and popup', () => {
  fixture.showPanel = true
  const card = fixture.data.cards[0]
  Object.assign(card, { used_percent: 21, short_used_percent: 15, pace_used_percent: 9, pace_delta: -12 })
  const { container, getByTestId } = render(meter())
  const panel = getByTestId('usage-panel')
  const row = within(panel).getByText('Claude').parentElement!

  expect(row.children[1].textContent).toBe('79% -12')
  expect(row.children[2].textContent).toContain('5-hour 85%')
  expect(row.children[3].textContent).toBe('target 91%')
  expect(panel.textContent).toContain('Subscriptions')
  expect(panel.textContent).not.toContain('% used')
  expect(panel.textContent).toContain('percentage points')

  for (const bar of container.querySelectorAll('[data-usage-compact], [data-usage-full]')) {
    const chip = bar.querySelector('[data-sub-chip="claude"]')!
    expect(chip.textContent).toBe('-12')
    expect(chip.querySelector('[data-provider-icon]')?.getAttribute('data-tone')).toBe('warn')
    expect(chip.getAttribute('aria-label')).toContain('79% remaining')
    expect(chip.getAttribute('aria-label')).toContain('-12pp')
  }
})

it('falls back to remaining percent in bar when pace is absent and hides blank readings without duplicating rows', () => {
  fixture.showPanel = true
  const card = fixture.data.cards[0]
  const { container, getByTestId, rerender } = render(meter())

  Object.assign(card, { used_percent: 99.6, pace_delta: null })
  rerender(meter())

  for (const bar of container.querySelectorAll('[data-usage-compact], [data-usage-full]')) {
    expect(bar.querySelector('[data-sub-chip="claude"]')?.textContent).toBe('<1%')
  }

  for (const used of [null, undefined, Number.NaN, Number.POSITIVE_INFINITY] as const) {
    Object.assign(card, { used_percent: used, short_used_percent: used, pace_used_percent: used, pace_delta: null })
    rerender(meter())

    for (const bar of container.querySelectorAll('[data-usage-compact], [data-usage-full]')) {
      expect(bar.querySelector('[data-sub-chip="claude"]')).toBeNull()
    }

    const panel = getByTestId('usage-panel')
    expect(panel.textContent).toContain('No reading: Claude')
    expect(panel.textContent).not.toContain('– P:')
  }
})

const agyGroups = [
  {
    name: 'Gemini Models', tag: 'G',
    buckets: [
      { id: 'gemini-weekly', window: 'weekly', remaining_percent: 42, reset_label: 'Fri 12:00 PM' },
      { id: 'gemini-5h', window: '5h', remaining_percent: 90, reset_label: 'Sun 4:00 PM' }
    ]
  },
  {
    name: 'Claude and GPT models', tag: 'CG',
    buckets: [
      { id: '3p-weekly', window: 'weekly', remaining_percent: 15, reset_label: 'Thu 6:00 AM' },
      { id: '3p-5h', window: '5h', remaining_percent: 0, reset_label: 'Sun 2:00 PM' }
    ]
  },
  {
    name: 'Gemini 4 Argon', tag: 'Ar',
    buckets: [
      { id: 'gemini-argon-wtu-weekly', window: 'weekly', remaining_percent: 0.4, reset_label: 'Sat 6:00 PM' }
    ]
  }
]

function showAgy(card: Record<string, unknown>) {
  const cards = fixture.data.cards as Array<Record<string, unknown>>
  fixture.data.cards = [...cards.filter(item => item.id !== 'agy'), card] as typeof fixture.data.cards
}

function agyCard(overrides: Record<string, unknown> = {}) {
  return {
    id: 'agy', name: 'Antigravity', display_only: true, fresh: true, eligible: false,
    plan: null, used_percent: null, pace_delta: null, pace_used_percent: null,
    summary: { group_name: 'Gemini 4 Argon', tag: 'Ar', window: 'weekly', remaining_percent: 0.4 },
    groups: agyGroups,
    ...overrides
  }
}

afterEach(() => {
  fixture.data.cards = fixture.data.cards.filter(item => item.id !== 'agy')
  fixture.data.pick = null
  fixture.data.on_demand = { active: false, reason: '' }
})

it('shows Antigravity remaining percent when unpaced and signed pace when paced', () => {
  fixture.showPanel = true
  showAgy(agyCard())
  const { container, getByTestId, rerender } = render(meter())

  for (const selector of ['[data-usage-compact]', '[data-usage-full]']) {
    const chip = container.querySelector(`${selector} [data-agy-chip]`)!
    expect(chip.textContent).toBe('<1%')
    expect(chip.querySelector('[data-provider-icon="agy"]')?.getAttribute('data-tone')).toBe('bad')
    const label = chip.getAttribute('aria-label') || ''
    expect(label).toContain('Gemini 4 Argon')
    expect(label).toContain('<1% remaining')
    expect(label.toLowerCase()).toContain('other model groups are separate')
  }

  expect(getByTestId('usage-panel').querySelector('[data-agy-summary]')?.textContent).toBe('<1%')

  showAgy(agyCard({
    summary: { group_name: 'Gemini Models', tag: 'G', window: 'weekly', remaining_percent: 35, pace_delta: 12.3, pace_used_percent: 22.7 }
  }))
  rerender(meter())

  for (const selector of ['[data-usage-compact]', '[data-usage-full]']) {
    const chip = container.querySelector(`${selector} [data-agy-chip]`)!
    expect(chip.textContent).toBe('+12')
    expect(chip.querySelector('[data-provider-icon="agy"]')?.getAttribute('data-tone')).toBe('good')
    expect(chip.getAttribute('aria-label')).toContain('Pace headroom +12pp')
  }

  expect(getByTestId('usage-panel').querySelector('[data-agy-pace]')?.textContent).toBe('+12')
})

it('keeps Antigravity unknown, full, tiny and zero distinct and shows every group in popup', () => {
  fixture.showPanel = true
  const { container, getByTestId, rerender } = render(meter())

  showAgy(agyCard({ fresh: false, reason: 'no reading', summary: null, groups: [] }))
  rerender(meter())

  for (const row of container.querySelectorAll('[data-usage-compact], [data-usage-full]')) {
    expect(row.querySelector('[data-agy-chip]')).toBeNull()
  }

  expect(getByTestId('usage-panel').querySelector('[data-agy-details]')?.textContent).toContain('no reading')

  showAgy(agyCard({
    summary: { group_name: 'Gemini Models', tag: 'G', window: 'weekly', remaining_percent: 0 },
    groups: agyGroups
  }))
  rerender(meter())

  for (const row of container.querySelectorAll('[data-usage-compact], [data-usage-full]')) {
    const chip = row.querySelector('[data-agy-chip]')!
    expect(chip.textContent).toBe('0%')
    expect(chip.getAttribute('aria-label')).toContain('exhausted')
  }

  const details = getByTestId('usage-panel').querySelector('[data-agy-details]')!
  expect(details.textContent).toContain('Claude and GPT models')
  expect(details.textContent).toContain('Gemini 4 Argon')
  expect(details.textContent).toContain('resets Sun 4:00 PM')
})

it('colours the Antigravity icon by the Gemini pace, then remaining quota', () => {
  const cases: Array<[number, number | null, string]> = [
    [35, 12, 'good'], [35, -3, 'warn'], [21, -56, 'warn'],
    [0, -40, 'bad'], [0, 0, 'bad'],
    [100, null, 'good'], [20, null, 'warn'], [9, null, 'bad'], [0, null, 'bad']
  ]

  for (const [left, pace, tone] of cases) {
    const summary: Record<string, unknown> = { group_name: 'Gemini Models', tag: 'G', window: 'weekly', remaining_percent: left }

    if (pace != null) {
      summary.pace_delta = pace
    }

    showAgy(agyCard({ summary }))
    const { container, unmount } = render(meter())
    const chip = container.querySelector('[data-usage-compact] [data-agy-chip]')!
    expect(chip.querySelector('[data-tone]')?.getAttribute('data-tone')).toBe(tone)

    if (left === 0) {
      expect(chip.textContent).toBe('0%')
    }

    unmount()
  }
})

it('shows Cheaper Inference rates and last-24h model usage in the popup', () => {
  fixture.showPanel = true
  const { getByTestId, rerender } = render(meter())
  const panel = getByTestId('usage-panel')
  const ci = panel.querySelector('[data-payg-cheaperinference]')!
  const rates = panel.querySelector('[data-ci-rates]')!
  const models24h = panel.querySelector('[data-models-24h]')!

  expect(panel.textContent).toContain('Subscriptions')
  expect(panel.textContent).toContain('Pay per use')
  expect(panel.textContent).toContain('Last 24h · models')
  expect(ci.textContent).toContain('D $0.42  W $1.90')
  expect(ci.textContent).toContain('M $4.47 · bal $7.50')
  expect(rates.querySelectorAll('[data-ci-model]')).toHaveLength(2)
  expect(rates.textContent).toContain('1017 fast')

  expect(models24h.querySelectorAll('[data-model-24h-row]')).toHaveLength(3)
  const ciModel = models24h.querySelector('[data-model-24h-row="cheaperinference:deepseek-v4.1-flash-1017"]')!
  expect(ciModel.textContent).toContain('deepseek-v4.1-flash-1017')
  expect(ciModel.textContent).toContain('2.2k')
  expect(ciModel.textContent).toContain('7.9M')
  expect(ciModel.textContent).toContain('109M')
  const orModel = models24h.querySelector('[data-model-24h-row="openrouter:deepseek/deepseek-v4.1-flash-1017"]')!
  expect(orModel.textContent).toContain('deepseek-v4.1-flash-1017')
  expect(orModel.textContent).not.toContain('deepseek/deepseek')
  expect(models24h.querySelector('[data-models-24h-totals]')?.textContent).toContain('3.3k calls')

  // Empty 24h response omits the section cleanly
  fixture.models24h.models = []
  fixture.models24h.totals = null
  rerender(meter())
  expect(getByTestId('usage-panel').querySelector('[data-models-24h]')).toBeNull()
})

it('shows the picked Antigravity pool or on-demand Cheaper Inference DeepSeek clearly in the popup', () => {
  fixture.showPanel = true
  const scoredGroups = [
    { ...agyGroups[0], pool_id: 'agy-gemini', pace_delta: 36.9, eligible: true, picked: true, reason: '' },
    { ...agyGroups[1], pool_id: 'agy-3p', pace_delta: -48.8, eligible: false, picked: false, reason: 'Five Hour Limit Remaining nearly empty (0% left)' }
  ]
  showAgy(agyCard({
    display_only: false,
    eligible: true,
    picked: true,
    picked_pool: 'agy-gemini',
    summary: { group_name: 'Gemini Models', tag: 'G', window: 'weekly', remaining_percent: 39.1, pace_delta: 36.9, pace_used_percent: 97.9 },
    groups: scoredGroups
  }))
  fixture.data.pick = { subscription: 'agy-gemini', provider: 'hermes-agy', model: 'gemini-4-neon' }
  fixture.data.on_demand = { active: false, reason: '' }

  const { container, getByTestId, rerender } = render(meter())
  const panel = getByTestId('usage-panel')
  expect(panel.querySelector('[data-agy-group-pick="agy-gemini"]')?.textContent).toContain('pick')
  expect(panel.querySelector('[data-agy-details]')?.textContent).toContain('nearly empty')
  expect(panel.querySelector('[data-routing-summary]')?.textContent).toContain('Routing: Antigravity Gemini (gemini-4-neon).')

  // Switch to on-demand Cheaper Inference DeepSeek when all big subs are negative pace
  showAgy(agyCard({
    display_only: false,
    eligible: true,
    picked: false,
    picked_pool: null,
    summary: { group_name: 'Gemini Models', tag: 'G', window: 'weekly', remaining_percent: 45, pace_delta: -5, pace_used_percent: 50 },
    groups: scoredGroups.map(g => ({ ...g, picked: false }))
  }))
  fixture.data.pick = { subscription: 'cheaperinference', provider: 'custom:cheaperinference', model: 'deepseek-v4.1-flash-1017' }
  fixture.data.on_demand = { active: true, reason: 'all eligible subscriptions are over pace' }
  rerender(meter())

  const updated = getByTestId('usage-panel')
  expect(updated.querySelector('[data-payg-pick="cheaperinference"]')?.textContent).toContain('pick')
  expect(updated.querySelector('[data-routing-summary]')?.textContent).toContain('Routing: on-demand Cheaper Inference (deepseek-v4.1-flash-1017).')

  // Reserve-only subscription renders muted "in reserve" instead of green "under pace",
  // mixed Antigravity reserve keeps non-muted chip tone, and total outage renders neutral text.
  Object.assign(fixture.data.cards[0], { reserve_only: true, reason: 'in reserve', pace_delta: 20 })
  showAgy(agyCard({
    display_only: false,
    eligible: true,
    reserve_only: false,
    summary: { group_name: 'Gemini Models', tag: 'G', window: 'weekly', remaining_percent: 45, pace_delta: -5, pace_used_percent: 50 },
    groups: [
      { ...agyGroups[0], pool_id: 'agy-gemini', pace_delta: -5, eligible: true, reserve_only: false, picked: false, reason: '' },
      { ...agyGroups[1], pool_id: 'agy-3p', pace_delta: 25, eligible: true, reserve_only: true, picked: false, reason: 'in reserve' }
    ]
  }))
  fixture.data.pick = null
  fixture.data.on_demand = { active: true, reason: 'no eligible subscriptions' }
  rerender(meter())

  const outage = getByTestId('usage-panel')
  const claudeRow = within(outage).getByText('Claude').parentElement!
  expect(claudeRow.textContent).toContain('in reserve')
  expect(claudeRow.querySelector('[data-provider-icon="claude"]')?.getAttribute('data-tone')).toBe('muted')
  expect(container.querySelector('[data-usage-compact] [data-agy-chip] [data-provider-icon="agy"]')?.getAttribute('data-tone')).toBe('warn')
  expect(outage.querySelector('[data-agy-details]')?.textContent).toContain('in reserve')
  expect(outage.querySelector('[data-routing-summary]')?.textContent).toContain('No routing pick (on-demand unavailable).')
  expect(outage.querySelector('[data-routing-summary]')?.textContent).not.toContain('Cheaper Inference')

  // All eligible Antigravity pools in reserve -> muted tone even with positive pace, plus "In reserve." aria-label.
  showAgy(agyCard({
    display_only: false,
    eligible: true,
    reserve_only: true,
    reason: 'in reserve',
    summary: { group_name: 'Gemini Models', tag: 'G', window: 'weekly', remaining_percent: 75, pace_delta: 25, pace_used_percent: 50 },
    groups: [
      { ...agyGroups[0], pool_id: 'agy-gemini', pace_delta: 25, eligible: true, reserve_only: true, picked: false, reason: 'in reserve' },
      { ...agyGroups[1], pool_id: 'agy-3p', pace_delta: 20, eligible: true, reserve_only: true, picked: false, reason: 'in reserve' }
    ]
  }))
  rerender(meter())
  const reserveChip = container.querySelector('[data-usage-compact] [data-agy-chip]')!
  expect(reserveChip.querySelector('[data-provider-icon="agy"]')?.getAttribute('data-tone')).toBe('muted')
  expect(reserveChip.getAttribute('aria-label')).toContain('In reserve.')

  // All Antigravity pools benched (display_only=false, eligible=false) -> bad tone even with positive weekly pace.
  showAgy(agyCard({
    display_only: false,
    eligible: false,
    reserve_only: false,
    reason: 'Five Hour Limit Remaining nearly empty (0% left)',
    summary: { group_name: 'Gemini Models', tag: 'G', window: 'weekly', remaining_percent: 75, pace_delta: 25, pace_used_percent: 50 },
    groups: [
      { ...agyGroups[0], pool_id: 'agy-gemini', pace_delta: 25, eligible: false, reserve_only: false, picked: false, reason: 'Five Hour Limit Remaining nearly empty (0% left)' }
    ]
  }))
  rerender(meter())
  expect(container.querySelector('[data-usage-compact] [data-agy-chip] [data-provider-icon="agy"]')?.getAttribute('data-tone')).toBe('bad')

  delete (fixture.data.cards[0] as Record<string, unknown>).reserve_only
  delete (fixture.data.cards[0] as Record<string, unknown>).reason
})
