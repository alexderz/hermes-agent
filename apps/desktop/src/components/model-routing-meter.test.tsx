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
        fresh: true, eligible: true, pace_delta: 2 as number | null | undefined, health: 'ok' as string | undefined },
      { id: 'codex', name: 'ChatGPT', used_percent: 70, fresh: true, eligible: true, pace_delta: 3, health: 'ok' },
      { id: 'supergrok', name: 'SuperGrok', used_percent: 15, fresh: true, eligible: true, pace_delta: 4, health: 'ok' }
    ],
    pick: null as Record<string, unknown> | null,
    on_demand: { active: false, reason: '' } as Record<string, unknown>,
    policy: {
      path: '/tmp/model-policy.yaml',
      role_groups: [
        { roles: ['owner', 'manager', 'architect', 'reviewer'], provider: 'hermes-agy', model: 'gemini-4-neon' },
        { roles: ['builder', 'worker', 'auxiliary'], provider: 'custom:cheaperinference', model: 'deepseek-v4.1-flash-1017' }
      ],
      pools: { 'agy-3p': { status: 'manual_only' }, codex: { status: 'manual_only' } }
    } as Record<string, unknown> | null,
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
  host: {
    state: {
      focusedSessionProfile: { get: () => 'default', listen: () => () => {} },
      focusedStoredSessionId: { get: () => null, listen: () => () => {} },
      model: { get: () => '', listen: () => () => {} }
    }
  },
  queryClient: {},
  useComposerSession: () => null,
  useQuery: ({ queryKey }: { queryKey?: string[] }) => {
    if (queryKey?.[1] === 'models-24h') {return { data: fixture.models24h }}

    return { data: fixture.data }
  },
  useValue: (store: { get?: () => unknown } | null) => (typeof store?.get === 'function' ? store.get() : null)
}))

afterEach(() => {
  cleanup()
  fixture.showPanel = false
  Object.assign(fixture.data.cards[0], { used_percent: 40, short_used_percent: 15, pace_used_percent: 9, pace_delta: 2, health: 'ok' })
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
  const items: Array<{ area?: string; render?: () => ReactNode }> = []
  plugin.register({ register: (item: { area?: string; render?: () => ReactNode }) => { items.push(item) } })
  const draw = items.find(item => item.area === 'right')?.render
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
  const { container, getByTestId, rerender } = render(meter())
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
    expect(chip.querySelector('[data-provider-icon]')?.getAttribute('data-tone')).toBe('good')
    expect(chip.getAttribute('aria-label')).toContain('79% remaining')
    expect(chip.getAttribute('aria-label')).toContain('-12pp')
  }

  // Only a real lead on pace turns amber; a small dip stays green.
  Object.assign(card, { pace_delta: -14, health: 'hot' })
  rerender(meter())

  for (const bar of container.querySelectorAll('[data-usage-compact], [data-usage-full]')) {
    const chip = bar.querySelector('[data-sub-chip="claude"]')!
    expect(chip.textContent).toBe('-14')
    expect(chip.querySelector('[data-provider-icon]')?.getAttribute('data-tone')).toBe('warn')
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
  showAgy(agyCard({ health: 'hot' }))
  const { container, getByTestId, rerender } = render(meter())

  for (const selector of ['[data-usage-compact]', '[data-usage-full]']) {
    const chip = container.querySelector(`${selector} [data-agy-chip]`)!
    expect(chip.textContent).toBe('<1%')
    expect(chip.querySelector('[data-provider-icon="agy"]')?.getAttribute('data-tone')).toBe('warn')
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

it('colours the Antigravity icon by its fuel-gauge health, always with a word', () => {
  const cases: Array<[string, string, string]> = [
    ['ok', 'good', 'ok'],
    ['hot', 'warn', 'hot'],
    ['benched', 'bad', 'benched'],
    ['exhausted', 'bad', 'exhausted'],
    ['paused', 'muted', 'paused'],
    ['manual', 'muted', 'manual-only'],
    ['error', 'muted', 'no data']
  ]

  for (const [health, tone, word] of cases) {
    showAgy(agyCard({
      health,
      summary: { group_name: 'Gemini Models', tag: 'G', window: 'weekly', remaining_percent: 35 }
    }))
    const { container, unmount } = render(meter())
    const chip = container.querySelector('[data-usage-compact] [data-agy-chip]')!
    expect(chip.querySelector('[data-tone]')?.getAttribute('data-tone')).toBe(tone)
    expect(chip.getAttribute('aria-label')).toContain(`Status ${word}.`)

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

it('shows fuel-gauge health per pool and the role policy, never a pick', () => {
  fixture.showPanel = true
  const scoredGroups = [
    { ...agyGroups[0], pool_id: 'agy-gemini', health: 'ok', pace_delta: 36.9, eligible: true, reason: '' },
    { ...agyGroups[1], pool_id: 'agy-3p', health: 'benched', pace_delta: -48.8, eligible: false, reason: 'Five Hour Limit Remaining nearly empty (0% left)' }
  ]
  showAgy(agyCard({
    display_only: false,
    eligible: true,
    health: 'hot',
    summary: { group_name: 'Gemini Models', tag: 'G', window: 'weekly', remaining_percent: 39.1, pace_delta: -16.9, pace_used_percent: 97.9 },
    groups: scoredGroups
  }))

  const { container, getByTestId, rerender } = render(meter())
  const panel = getByTestId('usage-panel')
  expect(panel.querySelector('[data-agy-group-health="agy-gemini"]')?.textContent).toBe('ok')
  expect(panel.querySelector('[data-agy-group-health="agy-3p"]')?.textContent).toBe('benched')
  expect(panel.querySelector('[data-agy-details]')?.textContent).toContain('nearly empty')
  expect(panel.textContent).not.toMatch(/current pick|· pick/)
  expect(panel.querySelector('[data-routing-summary]')?.textContent).toContain('Fuel gauge only')
  expect(panel.querySelector('[data-routing-summary]')?.textContent).not.toMatch(/Routing:/)

  expect(panel.textContent).toContain('Role policy')
  const roles = panel.querySelectorAll('[data-policy-role]')
  expect(roles.length).toBe(2)
  expect(roles[0].textContent).toBe('owner / manager / architect / reviewer -> gemini-4-neon')
  expect(roles[1].textContent).toBe('builder / worker / auxiliary -> deepseek-v4.1-flash-1017')
  expect(panel.querySelector('[data-policy-pools]')?.textContent).toContain('agy-3p manual_only')

  // A reserve-only subscription and a paused pool read muted; each keeps its word.
  Object.assign(fixture.data.cards[0], { reserve_only: true, reason: 'in reserve', pace_delta: 20, health: 'manual' })
  showAgy(agyCard({
    display_only: false,
    eligible: true,
    health: 'paused',
    summary: { group_name: 'Gemini Models', tag: 'G', window: 'weekly', remaining_percent: 75 },
    groups: [{ ...agyGroups[0], pool_id: 'agy-gemini', health: 'paused', eligible: true, reason: '' }]
  }))
  rerender(meter())

  const updated = getByTestId('usage-panel')
  const claudeRow = within(updated).getByText('Claude').parentElement!
  expect(claudeRow.textContent).toContain('manual-only')
  expect(claudeRow.querySelector('[data-provider-icon="claude"]')?.getAttribute('data-tone')).toBe('muted')
  expect(container.querySelector('[data-usage-compact] [data-agy-chip] [data-provider-icon="agy"]')?.getAttribute('data-tone')).toBe('muted')
  expect(updated.querySelector('[data-agy-details]')?.textContent).toContain('paused')

  // A benched pool is the only red state here, even with a positive weekly pace.
  showAgy(agyCard({
    display_only: false,
    eligible: false,
    health: 'benched',
    reason: 'Five Hour Limit Remaining nearly empty (0% left)',
    summary: { group_name: 'Gemini Models', tag: 'G', window: 'weekly', remaining_percent: 75 },
    groups: [
      { ...agyGroups[0], pool_id: 'agy-gemini', health: 'benched', eligible: false, reason: 'Five Hour Limit Remaining nearly empty (0% left)' }
    ]
  }))
  rerender(meter())
  expect(container.querySelector('[data-usage-compact] [data-agy-chip] [data-provider-icon="agy"]')?.getAttribute('data-tone')).toBe('bad')

  delete (fixture.data.cards[0] as Record<string, unknown>).reserve_only
  delete (fixture.data.cards[0] as Record<string, unknown>).reason
})
