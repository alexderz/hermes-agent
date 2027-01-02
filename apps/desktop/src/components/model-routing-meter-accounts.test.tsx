import { act, cleanup, fireEvent, render, waitFor, within } from '@testing-library/react'
import type { ReactNode } from 'react'
import { afterEach, expect, it, vi } from 'vitest'

// Exercise the published plugin JS entry (untyped) against synthetic meter payloads.
// @ts-expect-error -- standalone plugin entry has no TypeScript declaration
import plugin from '../../../../plugins/model-routing/desktop/plugin.js'

const NOW = '2027-01-01T12:00:00Z'

const accountsFixture = () => ({
  schema: 1,
  stale_after_s: 7200,
  accounts: {
    work: {
      label: 'Account A',
      priority: 0,
      status: 'ok',
      observed_at: NOW,
      models: ['gemini-4-neon', 'claude-opus-5-5'],
      pools: {
        'agy-gemini': {
          health: 'ok',
          eligible: true,
          weekly_left: 42,
          short_left: 90,
          weekly_reset_at: '2027-01-05T00:00:00Z',
          short_reset_at: '2027-01-01T14:00:00Z',
          pace: 6.5
        },
        'agy-3p': {
          health: 'hot',
          eligible: true,
          weekly_left: 15,
          short_left: 70,
          weekly_reset_at: '2027-01-04T20:00:00Z',
          short_reset_at: '2027-01-01T15:00:00Z',
          pace: -14
        }
      }
    },
    backup: {
      label: 'Account B',
      priority: 1,
      status: 'ok',
      observed_at: NOW,
      models: ['gemini-4-neon'],
      pools: {
        'agy-gemini': {
          health: 'ok',
          eligible: true,
          weekly_left: 88,
          short_left: 95,
          weekly_reset_at: '2027-01-05T06:00:00Z',
          short_reset_at: '2027-01-01T16:00:00Z',
          pace: 22
        }
      }
    },
    default: {
      label: 'Account Legacy',
      priority: 2,
      status: 'signed_out',
      observed_at: NOW,
      pools: {}
    }
  }
})

const boundUsage = (over: Record<string, unknown> = {}) => {
  const { login: loginOver, ...rest } = over
  return {
    configured: true,
    state: 'bound',
    pending: false,
    ...rest,
    login: {
      id: 'work',
      label: 'Account A',
      priority: 0,
      status: 'ok',
      observed_at: NOW,
      stale: false,
      model: 'gemini-4-neon',
      pool_id: 'agy-gemini',
      pool: {
        health: 'ok',
        eligible: true,
        weekly_left: 42,
        short_left: 90,
        weekly_reset_at: '2027-01-05T00:00:00Z',
        short_reset_at: '2027-01-01T14:00:00Z',
        pace: 6.5
      },
      ...(loginOver as Record<string, unknown> | undefined)
    }
  }
}

const fixture = vi.hoisted(() => ({
  showPanel: false,
  focusedProfile: 'default',
  focusedSessionId: 'sess-bound' as string | null,
  model: 'gemini-4-neon',
  composerSession: { sessionId: 'runtime-bound', storedSessionId: 'sess-bound' } as {
    sessionId: null | string
    storedSessionId: null | string
  } | null,
  stateData: null as Record<string, unknown> | null,
  stateByProfile: {} as Record<string, Record<string, unknown> | undefined>,
  useStateByProfile: false,
  usageBySession: {} as Record<string, Record<string, unknown> | undefined>,
  models24h: { window_hours: 24, scope: 'new_sessions', models: [], totals: null },
  queries: [] as Array<{ queryKey?: unknown[]; enabled?: boolean; queryFn?: () => Promise<unknown> }>,
  restCalls: [] as Array<{ path: string; opts?: Record<string, unknown> }>,
  restHandler: null as null | ((path: string, opts?: Record<string, unknown>) => Promise<unknown> | undefined),
  setQueryDataCalls: [] as Array<[unknown, unknown]>,
  invalidateCalls: [] as Array<Record<string, unknown>>
}))

vi.mock('@hermes/plugin-sdk', () => ({
  Button: ({
    children,
    onClick,
    disabled,
    'aria-label': label
  }: {
    children?: ReactNode
    onClick?: () => void
    disabled?: boolean
    'aria-label'?: string
  }) => (
    <button aria-label={label} disabled={disabled} onClick={onClick}>
      {children}
    </button>
  ),
  Popover: ({ children }: { children: ReactNode }) => <>{children}</>,
  PopoverContent: ({ children }: { children: ReactNode }) =>
    fixture.showPanel ? <div data-testid="usage-panel">{children}</div> : null,
  PopoverTrigger: ({ children }: { children: ReactNode }) => <>{children}</>,
  STATUSBAR_AREAS: { right: 'right' },
  Tip: ({ children }: { children: ReactNode }) => <>{children}</>,
  host: {
    state: {
      focusedSessionProfile: { get: () => fixture.focusedProfile, listen: () => () => {} },
      focusedStoredSessionId: { get: () => fixture.focusedSessionId, listen: () => () => {} },
      model: { get: () => fixture.model, listen: () => () => {} }
    }
  },
  queryClient: {
    invalidateQueries: (arg: Record<string, unknown>) => {
      fixture.invalidateCalls.push(arg)
    },
    setQueryData: (key: unknown, data: unknown) => {
      fixture.setQueryDataCalls.push([key, data])
    }
  },
  useComposerSession: () => fixture.composerSession,
  useQuery: (options: { enabled?: boolean; queryKey?: unknown[]; queryFn?: () => Promise<unknown> }) => {
    fixture.queries.push(options)
    if (options?.enabled === false) {
      return { data: undefined }
    }
    const key = options?.queryKey
    if (key?.[1] === 'models-24h') {
      return { data: fixture.models24h }
    }
    if (key?.[1] === 'session-usage') {
      return { data: fixture.usageBySession[`${String(key[2])}:${String(key[3])}`] }
    }
    if (key?.[1] === 'state') {
      if (fixture.useStateByProfile) {
        return { data: fixture.stateByProfile[String(key[2] ?? '')] }
      }
      return { data: fixture.stateData }
    }
    return { data: fixture.stateData }
  },
  useValue: (store: { get?: () => unknown } | null) => (typeof store?.get === 'function' ? store.get() : null)
}))

const baseCards = () => [
  {
    id: 'claude',
    name: 'Claude',
    used_percent: 40,
    short_used_percent: 15,
    pace_used_percent: 9,
    fresh: true,
    eligible: true,
    pace_delta: 2,
    health: 'ok'
  },
  {
    id: 'agy',
    name: 'Antigravity',
    display_only: true,
    fresh: true,
    eligible: false,
    health: 'ok',
    summary: { group_name: 'Gemini Models', tag: 'G', window: 'weekly', remaining_percent: 35 },
    groups: [
      {
        name: 'Gemini Models',
        tag: 'G',
        buckets: [
          { id: 'gemini-weekly', window: 'weekly', remaining_percent: 42, reset_label: 'Fri 12:00 PM' },
          { id: 'gemini-5h', window: '5h', remaining_percent: 90, reset_label: 'Sun 4:00 PM' }
        ]
      }
    ]
  }
]

const baseState = (over: Record<string, unknown> = {}) => ({
  written_at: NOW,
  cards: baseCards(),
  pick: null,
  on_demand: { active: false, reason: '' },
  policy: null,
  openrouter: { today: 1.23, week: 12.34, month: 35.04, balance: 92.66 },
  cheaperinference: { status: 'ok', spend: null, models: [] },
  ...over
})

const legacyAgyCard = (over: Record<string, unknown> = {}) => ({
  id: 'agy',
  name: 'Antigravity',
  display_only: true,
  fresh: true,
  eligible: false,
  health: 'exhausted',
  summary: { group_name: 'Gemini 4 Argon', tag: 'Ar', window: 'weekly', remaining_percent: 8, pace_delta: -30 },
  groups: [
    {
      name: 'Gemini 4 Argon',
      tag: 'Ar',
      buckets: [{ id: 'argon-weekly', window: 'weekly', remaining_percent: 8, reset_label: 'Sat 6:00 PM' }]
    }
  ],
  ...over
})

const namedOnlyAccounts = () => {
  const accounts = accountsFixture().accounts
  const { default: _removed, ...rest } = accounts
  return { ...accountsFixture(), accounts: rest }
}

const claudeCard = () => ({
  id: 'claude',
  name: 'Claude',
  used_percent: 40,
  short_used_percent: 15,
  pace_used_percent: 9,
  fresh: true,
  eligible: true,
  pace_delta: 2,
  health: 'ok'
})

const agyChip = (container: Element, selector = '[data-usage-compact]') =>
  container.querySelector(`${selector} [data-agy-chip]`)

function registerPlugin() {
  const items: Array<{ id?: string; area?: string; render?: () => ReactNode }> = []
  plugin.register({
    ...ctx(),
    register: (item: { id?: string; area?: string; render?: () => ReactNode }) => items.push(item)
  })
  return items
}

function renderMeter() {
  const items = registerPlugin()
  const item = items.find(entry => entry.id === 'meter')
  expect(item?.render).toBeTypeOf('function')
  return item!.render!()
}

function renderPillLabel() {
  const items = registerPlugin()
  const item = items.find(entry => entry.id === 'model-login')
  expect(item?.area).toBe('composer.modelPillTrail')
  expect(item?.render).toBeTypeOf('function')
  return item!.render!()
}

function ctx() {
  return {
    rest: (path: string, opts?: Record<string, unknown>) => {
      fixture.restCalls.push({ path, ...(opts ? { opts } : {}) })
      const handled = fixture.restHandler?.(path, opts)
      return handled || Promise.resolve({})
    }
  }
}

afterEach(() => {
  cleanup()
  fixture.showPanel = false
  fixture.focusedProfile = 'default'
  fixture.focusedSessionId = 'sess-bound'
  fixture.model = 'gemini-4-neon'
  fixture.composerSession = { sessionId: 'runtime-bound', storedSessionId: 'sess-bound' }
  fixture.stateData = null
  fixture.stateByProfile = {}
  fixture.useStateByProfile = false
  fixture.usageBySession = {}
  fixture.restHandler = null
  fixture.setQueryDataCalls = []
  fixture.invalidateCalls = []
  fixture.queries = []
  fixture.restCalls = []
})

it('keeps the legacy popover unchanged when no login accounts are configured', () => {
  fixture.showPanel = true
  fixture.stateData = baseState()
  fixture.focusedSessionId = null
  const { container, getByTestId } = render(renderMeter())
  const panel = getByTestId('usage-panel')

  expect(panel.querySelector('[data-agy-details]')).not.toBeNull()
  expect(panel.querySelector('[data-session-quota]')).toBeNull()
  expect(panel.querySelector('[data-agy-login]')).toBeNull()
  expect(container.querySelector('[data-session-login-label]')).toBeNull()
})

it('shows the saved login, its pool and separate 5-hour and weekly windows for the session', () => {
  fixture.showPanel = true
  fixture.stateData = baseState({ agy_accounts: accountsFixture() })
  fixture.usageBySession['default:sess-bound'] = boundUsage()
  const { getByTestId } = render(renderMeter())
  const panel = getByTestId('usage-panel')

  // Multi-login mode replaces the single default-login card with per-login readings.
  expect(panel.querySelector('[data-agy-details]')).toBeNull()

  const sessionQuota = panel.querySelector('[data-session-quota]')!
  expect(sessionQuota.getAttribute('data-session-login')).toBe('work')
  expect(sessionQuota.getAttribute('data-session-pool')).toBe('agy-gemini')
  expect(sessionQuota.textContent).toContain('Account A')
  expect(sessionQuota.textContent).toContain('ok')
  expect(sessionQuota.textContent).toContain('Gemini ok')
  const short = sessionQuota.querySelector('[data-session-window="short"]')!
  const weekly = sessionQuota.querySelector('[data-session-window="weekly"]')!
  expect(short.textContent).toMatch(/^5-hour 90% remaining · resets /)
  expect(weekly.textContent).toMatch(/^weekly 42% remaining · resets /)
  expect(short.textContent).not.toBe(weekly.textContent)

  // N configured logins, sorted by priority, with this session's login marked.
  const logins = [...panel.querySelectorAll('[data-agy-login]')]
  expect(logins.map(el => el.getAttribute('data-agy-login'))).toEqual(['work', 'backup', 'default'])
  expect(logins[0].getAttribute('data-active-login')).toBe('true')
  expect(logins[0].textContent).toContain('Account A')
  expect(logins[0].textContent).toContain('this session')
  expect(logins[1].getAttribute('data-active-login')).toBeNull()
  expect(logins[1].textContent).toContain('Account B')
  expect(logins[2].textContent).toContain('Account Legacy')
  expect(logins[2].textContent).toContain('signed out')

  const workPools = [...logins[0].querySelectorAll('[data-login-pool]')]
  expect(workPools.map(el => el.getAttribute('data-login-pool'))).toEqual(['agy-gemini', 'agy-3p'])
  expect(workPools[0].querySelector('[data-login-window="short"]')?.textContent).toMatch(/^5-hour 90% remaining/)
  expect(workPools[0].querySelector('[data-login-window="weekly"]')?.textContent).toMatch(/^weekly 42% remaining/)
  expect(workPools[0].textContent).toContain('Gemini')
  expect(workPools[0].textContent).toContain('+7')
  expect(workPools[1].textContent).toContain('-14')

  // Never a recommendation and never private binding data.
  expect(panel.textContent).not.toMatch(/recommend/i)
  expect(panel.textContent).not.toContain('abababab')
  expect(panel.textContent).not.toContain('/absolute/private')
})

it('shows pending assignment without inventing a login', () => {
  fixture.showPanel = true
  fixture.stateData = baseState({ agy_accounts: accountsFixture() })
  fixture.usageBySession['default:sess-bound'] = { configured: true, state: 'pending', pending: true, login: null }
  const { getByTestId } = render(renderMeter())
  const panel = getByTestId('usage-panel')

  expect(panel.querySelector('[data-session-quota="pending"]')?.textContent).toContain('pending assignment')
  expect(panel.querySelector('[data-session-login]')).toBeNull()
  const logins = [...panel.querySelectorAll('[data-agy-login]')]
  expect(logins).toHaveLength(3)
  expect(logins.every(el => el.getAttribute('data-active-login') === null)).toBe(true)
})

it('never shows a new balance for a remapped or missing login', () => {
  fixture.showPanel = true
  fixture.stateData = baseState({ agy_accounts: accountsFixture() })
  fixture.usageBySession['default:sess-bound'] = boundUsage({
    login: { id: 'work', label: 'Account A', status: 'remapped', pool_id: null, pool: null }
  })
  const { getByTestId, rerender } = render(renderMeter())
  const panel = getByTestId('usage-panel')
  const sessionQuota = panel.querySelector('[data-session-quota]')!

  expect(sessionQuota.textContent).toContain('Account A')
  expect(sessionQuota.textContent).toContain('login changed')
  expect(sessionQuota.querySelector('[data-session-window="short"]')).toBeNull()
  expect(sessionQuota.querySelector('[data-session-window="weekly"]')).toBeNull()
  expect(sessionQuota.textContent).not.toContain('42%')

  // The replacement account stays listed with its own available quota, but never as this session.
  const logins = [...panel.querySelectorAll('[data-agy-login]')]
  expect(logins.map(el => el.getAttribute('data-agy-login'))).toEqual(['work', 'backup', 'default'])
  const work = panel.querySelector('[data-agy-login="work"]')!
  expect(work.getAttribute('data-active-login')).toBeNull()
  expect(work.querySelector('[data-login-active-tag]')).toBeNull()
  expect(work.textContent).not.toContain('this session')
  expect(work.textContent).toContain('Account A')
  expect(work.textContent).toContain('Gemini')
  expect(work.textContent).toContain('+7')
  expect(panel.querySelectorAll('[data-active-login="true"]')).toHaveLength(0)

  // A saved login id absent from the snapshot is missing: no account row is marked for it.
  fixture.usageBySession['default:sess-bound'] = boundUsage({
    login: { id: 'removed-login', label: 'removed-login', status: 'missing', pool_id: null, pool: null }
  })
  rerender(renderMeter())
  const missingPanel = getByTestId('usage-panel')
  expect(missingPanel.querySelectorAll('[data-active-login="true"]')).toHaveLength(0)
  expect(missingPanel.querySelector('[data-agy-login="removed-login"]')).toBeNull()
  expect(missingPanel.querySelector('[data-agy-login="work"]')?.getAttribute('data-active-login')).toBeNull()
})

it('still marks the session marker when the saved login identity matches but is signed out', () => {
  fixture.showPanel = true
  fixture.stateData = baseState({ agy_accounts: accountsFixture() })
  fixture.usageBySession['default:sess-bound'] = boundUsage({
    login: { id: 'default', label: 'Account Legacy', status: 'signed_out', pool_id: null, pool: null }
  })
  const { getByTestId } = render(renderMeter())
  const panel = getByTestId('usage-panel')
  const legacy = panel.querySelector('[data-agy-login="default"]')!
  expect(legacy.getAttribute('data-active-login')).toBe('true')
  expect(legacy.textContent).toContain('this session')
  expect(panel.querySelectorAll('[data-active-login="true"]')).toHaveLength(1)
})

it('flags a stale reading beside the session login', () => {
  fixture.showPanel = true
  fixture.stateData = baseState({ agy_accounts: accountsFixture() })
  fixture.usageBySession['default:sess-bound'] = boundUsage({ login: { stale: true } })
  const { getByTestId } = render(renderMeter())
  const sessionQuota = getByTestId('usage-panel').querySelector('[data-session-quota]')!

  expect(sessionQuota.querySelector('[data-session-stale]')?.textContent).toContain('stale')
})

it('shows the compact active login label beside the model for the focused session', () => {
  fixture.stateData = baseState({ agy_accounts: accountsFixture() })
  fixture.usageBySession['default:sess-bound'] = boundUsage()
  const { container } = render(<>{renderPillLabel()}</>)
  const label = container.querySelector('[data-session-login-label]')

  expect(label?.textContent).toBe('Account A')
  expect(label?.getAttribute('data-session-login-label')).toBe('work')
  expect(label?.getAttribute('data-session-login-status')).toBe('ok')
  expect(label?.getAttribute('title')).toContain('Account A')
  expect(label?.getAttribute('title')).toContain('Gemini')

  const sessionQuery = fixture.queries.find(q => (q.queryKey as unknown[] | undefined)?.[1] === 'session-usage')
  expect(sessionQuery?.queryKey).toEqual(['model-routing', 'session-usage', 'default', 'sess-bound', 'gemini-4-neon'])
  expect(sessionQuery?.enabled).toBe(true)
  const stateQuery = fixture.queries.find(q => (q.queryKey as unknown[] | undefined)?.[1] === 'state')
  expect(stateQuery?.queryFn).toBeTypeOf('function')
})

it('queries the plugin route with the session id and explicit profile', async () => {
  fixture.stateData = baseState({ agy_accounts: accountsFixture() })
  fixture.usageBySession['default:sess-bound'] = boundUsage()
  render(<>{renderPillLabel()}</>)
  const sessionQuery = fixture.queries.find(q => (q.queryKey as unknown[] | undefined)?.[1] === 'session-usage')
  expect(sessionQuery?.queryFn).toBeTypeOf('function')

  await sessionQuery!.queryFn!()
  expect(fixture.restCalls).toContainEqual({
    path: '/session-usage?session_id=sess-bound',
    opts: { profile: 'default' }
  })

  const stateQuery = fixture.queries.find(q => (q.queryKey as unknown[] | undefined)?.[1] === 'state')
  expect(stateQuery?.queryKey).toEqual(['model-routing', 'state', 'default'])
  expect(stateQuery?.queryFn).toBeTypeOf('function')
  await stateQuery!.queryFn!()
  expect(fixture.restCalls).toContainEqual({ path: '/state', opts: { profile: 'default' } })
})

it('renders a pending pill label only when configured, and nothing for a non-Agy session', () => {
  fixture.stateData = baseState({ agy_accounts: accountsFixture() })
  fixture.usageBySession['default:sess-bound'] = { configured: true, state: 'pending', pending: true, login: null }
  const { container, rerender } = render(<>{renderPillLabel()}</>)
  expect(container.querySelector('[data-session-login-label]')?.textContent).toBe('pending')

  fixture.usageBySession['default:sess-bound'] = { configured: true, state: 'none', pending: false, login: null }
  rerender(<>{renderPillLabel()}</>)
  expect(container.querySelector('[data-session-login-label]')).toBeNull()

  fixture.usageBySession['default:sess-bound'] = boundUsage()
  fixture.stateData = baseState()
  rerender(<>{renderPillLabel()}</>)
  expect(container.querySelector('[data-session-login-label]')).toBeNull()
})

it('keeps the current tab label after a rapid tab switch and a late former-session response', () => {
  fixture.stateData = baseState({ agy_accounts: accountsFixture() })
  fixture.usageBySession['default:sess-old'] = boundUsage()
  fixture.usageBySession['default:sess-new'] = undefined
  fixture.composerSession = { sessionId: 'runtime-old', storedSessionId: 'sess-old' }

  const { container, rerender } = render(<>{renderPillLabel()}</>)
  expect(container.querySelector('[data-session-login-label]')?.textContent).toBe('Account A')

  // Rapid switch to a session whose lookup has not answered yet: no stale label.
  fixture.composerSession = { sessionId: 'runtime-new', storedSessionId: 'sess-new' }
  rerender(<>{renderPillLabel()}</>)
  expect(container.querySelector('[data-session-login-label]')).toBeNull()

  // New session answers: shows the new login.
  fixture.usageBySession['default:sess-new'] = boundUsage({
    login: {
      id: 'backup',
      label: 'Account B',
      pool_id: 'agy-gemini',
      pool: {
        health: 'ok',
        eligible: true,
        weekly_left: 88,
        short_left: 95,
        weekly_reset_at: '2027-01-05T06:00:00Z',
        short_reset_at: '2027-01-01T16:00:00Z',
        pace: 22
      }
    }
  })
  rerender(<>{renderPillLabel()}</>)
  expect(container.querySelector('[data-session-login-label]')?.textContent).toBe('Account B')

  // Late former-session response lands: must not overwrite the current label.
  fixture.usageBySession['default:sess-old'] = boundUsage({ login: { id: 'work', label: 'Account A' } })
  rerender(<>{renderPillLabel()}</>)
  expect(container.querySelector('[data-session-login-label]')?.textContent).toBe('Account B')
})

it('re-keys the lookup on profile and model changes', () => {
  fixture.stateData = baseState({ agy_accounts: accountsFixture() })
  fixture.usageBySession['default:sess-bound'] = boundUsage()
  const { container, rerender } = render(<>{renderPillLabel()}</>)
  expect(container.querySelector('[data-session-login-label]')?.textContent).toBe('Account A')

  fixture.focusedProfile = 'work-profile'
  fixture.model = 'claude-opus-5-5'
  fixture.usageBySession['work-profile:sess-bound'] = boundUsage({
    login: { id: 'backup', label: 'Account B', model: 'claude-opus-5-5', pool_id: 'agy-3p', pool: null }
  })
  rerender(<>{renderPillLabel()}</>)

  const keys = fixture.queries
    .filter(q => (q.queryKey as unknown[] | undefined)?.[1] === 'session-usage')
    .map(q => q.queryKey)
  expect(keys).toContainEqual(['model-routing', 'session-usage', 'default', 'sess-bound', 'gemini-4-neon'])
  expect(keys).toContainEqual(['model-routing', 'session-usage', 'work-profile', 'sess-bound', 'claude-opus-5-5'])
  const stateKeys = fixture.queries
    .filter(q => (q.queryKey as unknown[] | undefined)?.[1] === 'state')
    .map(q => q.queryKey)
  expect(stateKeys).toContainEqual(['model-routing', 'state', 'default'])
  expect(stateKeys).toContainEqual(['model-routing', 'state', 'work-profile'])
  expect(container.querySelector('[data-session-login-label]')?.textContent).toBe('Account B')
})

it('keeps the status-bar chips and small-screen markup unchanged by the login label', () => {
  fixture.showPanel = true
  fixture.stateData = baseState({ agy_accounts: accountsFixture() })
  fixture.usageBySession['default:sess-bound'] = boundUsage()
  const { container } = render(renderMeter())

  for (const selector of ['[data-usage-compact]', '[data-usage-full]']) {
    expect(container.querySelector(`${selector} [data-agy-chip]`)).not.toBeNull()
  }
  // The popup stays inside the panel container and adds no second status-bar chip.
  const panel = within(container).getByTestId('usage-panel')
  expect(panel.querySelector('[data-session-login-name]')?.textContent).toBe('Account A')
  expect(container.querySelector('[data-session-login-label]')).toBeNull()
})

it('reads the compact agy chip from the saved login pool, not a different legacy card reading', () => {
  fixture.stateData = baseState({
    agy_accounts: accountsFixture(),
    cards: [claudeCard(), legacyAgyCard()]
  })
  fixture.usageBySession['default:sess-bound'] = boundUsage()
  const { container } = render(renderMeter())

  for (const selector of ['[data-usage-compact]', '[data-usage-full]']) {
    const chip = agyChip(container, selector)
    expect(chip).not.toBeNull()
    expect(chip!.textContent).toBe('+7')
    expect(chip!.querySelector('[data-provider-icon="agy"]')?.getAttribute('data-tone')).toBe('good')
    expect(chip!.getAttribute('data-agy-chip-login')).toBe('work')
    expect(chip!.getAttribute('data-agy-chip-pool')).toBe('agy-gemini')
    const label = chip!.getAttribute('aria-label') || ''
    expect(label).toContain('Account A')
    expect(label).toContain('Gemini')
    expect(label).toContain('42% remaining')
    expect(label).toContain('Pace headroom +7pp')
    expect(label).not.toContain('8%')
    expect(label).not.toContain('-30')
    expect(label).not.toContain('Argon')
    expect(container.querySelectorAll(`${selector} [data-agy-chip]`)).toHaveLength(1)
  }
})

it('hides the compact agy chip instead of substituting a legacy or other login reading', () => {
  const cases: Array<[string, Record<string, unknown> | undefined]> = [
    ['pending', { configured: true, state: 'pending', pending: true, login: null }],
    ['remapped', boundUsage({ login: { status: 'remapped', pool_id: null, pool: null } })],
    ['signed out', boundUsage({ login: { status: 'signed_out', pool_id: null, pool: null } })],
    ['missing', boundUsage({ login: { status: 'missing', pool_id: null, pool: null } })],
    ['failed', boundUsage({ login: { status: 'failed', pool_id: null, pool: null } })],
    ['stale', boundUsage({ login: { stale: true } })],
    ['none', { configured: true, state: 'none', pending: false, login: null }],
    ['pool missing', boundUsage({ login: { pool: null } })],
    ['loading', undefined]
  ]
  for (const [name, usage] of cases) {
    fixture.stateData = baseState({
      agy_accounts: accountsFixture(),
      cards: [claudeCard(), legacyAgyCard()]
    })
    fixture.usageBySession['default:sess-bound'] = usage
    const { container, unmount } = render(renderMeter())
    for (const selector of ['[data-usage-compact]', '[data-usage-full]']) {
      expect(agyChip(container, selector), name).toBeNull()
    }
    unmount()
  }
})

it('shows the saved login chip for a named-only config with no legacy agy card', () => {
  fixture.showPanel = true
  fixture.stateData = baseState({
    agy_accounts: namedOnlyAccounts(),
    cards: [claudeCard()]
  })
  fixture.usageBySession['default:sess-bound'] = boundUsage()
  const { container, getByTestId } = render(renderMeter())

  for (const selector of ['[data-usage-compact]', '[data-usage-full]']) {
    const chip = agyChip(container, selector)
    expect(chip).not.toBeNull()
    expect(chip!.textContent).toBe('+7')
    expect(chip!.querySelector('[data-provider-icon="agy"]')?.getAttribute('data-tone')).toBe('good')
    expect(chip!.getAttribute('aria-label')).toContain('Account A')
    expect(chip!.getAttribute('aria-label')).toContain('42% remaining')
  }
  const panel = getByTestId('usage-panel')
  expect(panel.querySelector('[data-agy-details]')).toBeNull()
  expect(panel.querySelectorAll('[data-agy-login]')).toHaveLength(2)

  fixture.usageBySession['default:sess-bound'] = { configured: true, state: 'pending', pending: true, login: null }
  const pending = render(renderMeter())
  expect(agyChip(pending.container)).toBeNull()
  pending.unmount()
})

it('scopes /state to the focused profile and shows no former profile identity while the next loads', async () => {
  const otherState = baseState({
    agy_accounts: {
      schema: 1,
      stale_after_s: 7200,
      accounts: {
        work: {
          label: 'Other Login',
          priority: 0,
          status: 'ok',
          observed_at: NOW,
          models: ['gemini-4-neon'],
          pools: {
            'agy-gemini': {
              health: 'ok',
              eligible: true,
              weekly_left: 77,
              short_left: 80,
              weekly_reset_at: '2027-01-05T00:00:00Z',
              short_reset_at: '2027-01-01T14:00:00Z',
              pace: 10
            }
          }
        }
      }
    }
  })
  fixture.showPanel = true
  fixture.useStateByProfile = true
  fixture.stateByProfile.default = baseState({ agy_accounts: accountsFixture() })
  fixture.stateByProfile['other-profile'] = undefined
  fixture.usageBySession['default:sess-bound'] = boundUsage()
  fixture.usageBySession['other-profile:sess-bound'] = boundUsage({ login: { label: 'Other Login' } })

  const { container, getByTestId, rerender } = render(renderMeter())
  expect(getByTestId('usage-panel').textContent).toContain('Account A')
  expect(getByTestId('usage-panel').textContent).toContain('Account B')

  const defaultStateQuery = fixture.queries.find(
    q =>
      (q.queryKey as unknown[] | undefined)?.[1] === 'state' && (q.queryKey as unknown[] | undefined)?.[2] === 'default'
  )
  expect(defaultStateQuery?.queryKey).toEqual(['model-routing', 'state', 'default'])
  await defaultStateQuery!.queryFn!()
  expect(fixture.restCalls).toContainEqual({ path: '/state', opts: { profile: 'default' } })

  // Switch profile before the other profile's /state arrives: no former profile identity.
  fixture.focusedProfile = 'other-profile'
  rerender(renderMeter())
  expect(container.querySelector('[data-testid="usage-panel"]')).toBeNull()
  expect(container.textContent).not.toContain('Account A')
  expect(container.textContent).not.toContain('Account B')

  const otherStateQuery = fixture.queries.find(
    q =>
      (q.queryKey as unknown[] | undefined)?.[1] === 'state' &&
      (q.queryKey as unknown[] | undefined)?.[2] === 'other-profile'
  )
  expect(otherStateQuery?.queryKey).toEqual(['model-routing', 'state', 'other-profile'])
  await otherStateQuery!.queryFn!()
  expect(fixture.restCalls).toContainEqual({ path: '/state', opts: { profile: 'other-profile' } })

  // A late former-profile /state answer must not appear under the focused profile.
  fixture.stateByProfile.default = baseState({ agy_accounts: accountsFixture(), written_at: '2027-01-01T12:30:00Z' })
  rerender(renderMeter())
  expect(container.querySelector('[data-testid="usage-panel"]')).toBeNull()

  fixture.stateByProfile['other-profile'] = otherState
  rerender(renderMeter())
  const panel = getByTestId('usage-panel')
  expect(panel.textContent).toContain('Other Login')
  expect(panel.textContent).not.toContain('Account A')
  expect(panel.textContent).not.toContain('Account B')
})

it('keeps a late refresh response on the profile that started it and never overwrites the focused profile', async () => {
  const otherState = baseState({
    agy_accounts: {
      schema: 1,
      stale_after_s: 7200,
      accounts: {
        work: {
          label: 'Other Login',
          priority: 0,
          status: 'ok',
          observed_at: NOW,
          models: ['gemini-4-neon'],
          pools: {
            'agy-gemini': {
              health: 'ok',
              eligible: true,
              weekly_left: 77,
              short_left: 80,
              weekly_reset_at: '2027-01-05T00:00:00Z',
              short_reset_at: '2027-01-01T14:00:00Z',
              pace: 10
            }
          }
        }
      }
    }
  })
  const freshDefault = baseState({
    written_at: '2027-01-01T13:00:00Z',
    agy_accounts: accountsFixture()
  })
  fixture.showPanel = true
  fixture.useStateByProfile = true
  fixture.stateByProfile.default = baseState({ agy_accounts: accountsFixture() })
  fixture.stateByProfile['other-profile'] = otherState
  fixture.usageBySession['default:sess-bound'] = boundUsage()
  fixture.usageBySession['other-profile:sess-bound'] = boundUsage({ login: { label: 'Other Login' } })

  let resolveRefresh!: (value: unknown) => void
  const refreshPromise = new Promise(resolve => {
    resolveRefresh = resolve
  })
  fixture.restHandler = path => (path === '/refresh' ? refreshPromise : undefined)

  const { getByTestId, getByText, rerender } = render(renderMeter())
  fireEvent.click(getByText('Refresh'))
  await waitFor(() => expect(fixture.restCalls.some(call => call.path === '/refresh')).toBe(true))
  expect(fixture.restCalls.find(call => call.path === '/refresh')?.opts).toEqual({
    method: 'POST',
    timeoutMs: 90000,
    profile: 'default'
  })

  // The user moves to another profile while the first profile's refresh is still in flight.
  fixture.focusedProfile = 'other-profile'
  rerender(renderMeter())
  expect(getByTestId('usage-panel').textContent).toContain('Other Login')

  await act(async () => {
    resolveRefresh(freshDefault)
    await refreshPromise
  })

  expect(fixture.setQueryDataCalls).toContainEqual([['model-routing', 'state', 'default'], freshDefault])
  expect(fixture.setQueryDataCalls.map(call => call[0])).not.toContainEqual(['model-routing', 'state', 'other-profile'])
  expect(fixture.invalidateCalls).toContainEqual({ queryKey: ['model-routing', 'session-usage', 'default'] })
  expect(fixture.invalidateCalls.map(call => call.queryKey)).not.toContainEqual([
    'model-routing',
    'session-usage',
    'other-profile'
  ])
  expect(getByTestId('usage-panel').textContent).toContain('Other Login')
  expect(getByTestId('usage-panel').textContent).not.toContain('Account A')
})

it('invalidates only the requesting profile state key when refresh fails', async () => {
  fixture.showPanel = true
  fixture.useStateByProfile = true
  fixture.stateByProfile.default = baseState({ agy_accounts: accountsFixture() })
  fixture.stateByProfile['other-profile'] = baseState({ agy_accounts: namedOnlyAccounts() })
  fixture.restHandler = path => (path === '/refresh' ? Promise.reject(new Error('offline')) : undefined)

  const { getByText, rerender } = render(renderMeter())
  fireEvent.click(getByText('Refresh'))
  await waitFor(() => expect(fixture.invalidateCalls.length).toBeGreaterThan(0))
  expect(fixture.invalidateCalls).toContainEqual({ queryKey: ['model-routing', 'state', 'default'] })
  expect(fixture.invalidateCalls.map(call => call.queryKey)).not.toContainEqual([
    'model-routing',
    'state',
    'other-profile'
  ])

  fixture.focusedProfile = 'other-profile'
  rerender(renderMeter())
  await waitFor(() => expect(getByText('Refresh')).toBeTruthy())
  fixture.invalidateCalls = []
  fireEvent.click(getByText('Refresh'))
  await waitFor(() => expect(fixture.invalidateCalls.length).toBeGreaterThan(0))
  expect(fixture.invalidateCalls).toContainEqual({ queryKey: ['model-routing', 'state', 'other-profile'] })
  expect(fixture.invalidateCalls.map(call => call.queryKey)).not.toContainEqual(['model-routing', 'state', 'default'])
})

it('follows tab and profile switches without showing the former session chip while loading', () => {
  fixture.stateData = baseState({
    agy_accounts: accountsFixture(),
    cards: [claudeCard(), legacyAgyCard()]
  })
  fixture.focusedSessionId = 'sess-old'
  fixture.usageBySession['default:sess-old'] = boundUsage()
  const { container, rerender } = render(renderMeter())
  expect(agyChip(container)?.textContent).toBe('+7')

  // Switch tab: new session lookup not answered yet -> chip disappears, never the old one.
  fixture.focusedSessionId = 'sess-new'
  fixture.usageBySession['default:sess-new'] = undefined
  rerender(renderMeter())
  expect(agyChip(container)).toBeNull()

  // New session answers with its own login/pool.
  fixture.usageBySession['default:sess-new'] = boundUsage({
    login: {
      id: 'backup',
      label: 'Account B',
      pool_id: 'agy-gemini',
      pool: {
        health: 'ok',
        eligible: true,
        weekly_left: 88,
        short_left: 95,
        weekly_reset_at: '2027-01-05T06:00:00Z',
        short_reset_at: '2027-01-01T16:00:00Z',
        pace: 22
      }
    }
  })
  rerender(renderMeter())
  expect(agyChip(container)?.textContent).toBe('+22')
  expect(agyChip(container)?.getAttribute('aria-label')).toContain('Account B')

  // Late former-session answer must not overwrite the current tab chip.
  fixture.usageBySession['default:sess-old'] = boundUsage({
    login: {
      pool: {
        health: 'ok',
        eligible: true,
        weekly_left: 5,
        short_left: 5,
        weekly_reset_at: null,
        short_reset_at: null,
        pace: -40
      }
    }
  })
  rerender(renderMeter())
  expect(agyChip(container)?.textContent).toBe('+22')
  expect(agyChip(container)?.getAttribute('aria-label')).toContain('Account B')

  // Profile switch re-keys the lookup and shows the other profile's saved login.
  fixture.focusedProfile = 'other-profile'
  fixture.usageBySession['other-profile:sess-new'] = undefined
  rerender(renderMeter())
  expect(agyChip(container)).toBeNull()
  fixture.usageBySession['other-profile:sess-new'] = boundUsage({
    login: {
      id: 'work',
      label: 'Account A',
      pool: {
        health: 'hot',
        eligible: true,
        weekly_left: 15,
        short_left: 70,
        weekly_reset_at: '2027-01-04T20:00:00Z',
        short_reset_at: '2027-01-01T15:00:00Z',
        pace: -14
      }
    }
  })
  rerender(renderMeter())
  expect(agyChip(container)?.textContent).toBe('-14')
  expect(agyChip(container)?.getAttribute('aria-label')).toContain('Account A')
  expect(agyChip(container)?.querySelector('[data-provider-icon="agy"]')?.getAttribute('data-tone')).toBe('warn')

  const keys = fixture.queries
    .filter(q => (q.queryKey as unknown[] | undefined)?.[1] === 'session-usage')
    .map(q => q.queryKey)
  expect(keys).toContainEqual(['model-routing', 'session-usage', 'default', 'sess-old', 'gemini-4-neon'])
  expect(keys).toContainEqual(['model-routing', 'session-usage', 'default', 'sess-new', 'gemini-4-neon'])
  expect(keys).toContainEqual(['model-routing', 'session-usage', 'other-profile', 'sess-new', 'gemini-4-neon'])
})

const overrideBackupUsage = () =>
  boundUsage({
    login: {
      id: 'backup',
      label: 'Account B',
      pool_id: 'agy-gemini',
      pool: {
        health: 'ok',
        eligible: true,
        weekly_left: 88,
        short_left: 95,
        weekly_reset_at: '2027-01-05T06:00:00Z',
        short_reset_at: '2027-01-01T16:00:00Z',
        pace: 22
      }
    }
  })

it('shows the saved login override across pill label, compact chip, active marker and session windows', () => {
  fixture.showPanel = true
  fixture.stateData = baseState({
    agy_accounts: accountsFixture(),
    cards: [claudeCard(), legacyAgyCard()]
  })
  fixture.usageBySession['default:sess-bound'] = overrideBackupUsage()
  const { container, getByTestId, unmount } = render(renderMeter())
  const panel = getByTestId('usage-panel')
  const sessionQuota = panel.querySelector('[data-session-quota]')!
  expect(sessionQuota.getAttribute('data-session-login')).toBe('backup')
  expect(sessionQuota.textContent).toContain('Account B')
  expect(sessionQuota.textContent).toContain('Gemini ok')
  expect(sessionQuota.textContent).toContain('5-hour 95% remaining')
  expect(sessionQuota.textContent).toContain('weekly 88% remaining')
  expect(sessionQuota.textContent).not.toContain('Account A')
  expect(sessionQuota.textContent).not.toContain('Account Legacy')

  const logins = [...panel.querySelectorAll('[data-agy-login]')]
  expect(logins.find(el => el.getAttribute('data-agy-login') === 'backup')?.getAttribute('data-active-login')).toBe(
    'true'
  )
  expect(logins.find(el => el.getAttribute('data-agy-login') === 'work')?.getAttribute('data-active-login')).toBeNull()
  expect(
    logins.find(el => el.getAttribute('data-agy-login') === 'default')?.getAttribute('data-active-login')
  ).toBeNull()

  for (const selector of ['[data-usage-compact]', '[data-usage-full]']) {
    const chip = agyChip(container, selector)
    expect(chip).not.toBeNull()
    expect(chip!.textContent).toBe('+22')
    expect(chip!.getAttribute('data-agy-chip-login')).toBe('backup')
    expect(chip!.getAttribute('aria-label')).toContain('Account B')
    expect(chip!.getAttribute('aria-label')).toContain('88% remaining')
    expect(chip!.getAttribute('aria-label')).not.toContain('Account A')
    expect(chip!.querySelector('[data-provider-icon="agy"]')?.getAttribute('data-tone')).toBe('good')
  }
  unmount()

  const pill = render(<>{renderPillLabel()}</>)
  const label = pill.container.querySelector('[data-session-login-label]')
  expect(label?.textContent).toBe('Account B')
  expect(label?.getAttribute('data-session-login-label')).toBe('backup')
  expect(label?.getAttribute('title')).toContain('Account B')
  expect(label?.getAttribute('title')).not.toContain('Account A')
})

it('shows the override login for an override-only session instead of the signed-out legacy default', () => {
  fixture.showPanel = true
  fixture.stateData = baseState({
    agy_accounts: accountsFixture(),
    cards: [claudeCard(), legacyAgyCard()]
  })
  fixture.usageBySession['default:sess-bound'] = overrideBackupUsage()
  const { container, getByTestId } = render(renderMeter())
  const panel = getByTestId('usage-panel')
  const sessionQuota = panel.querySelector('[data-session-quota]')!
  expect(sessionQuota.textContent).toContain('Account B')
  expect(sessionQuota.textContent).not.toContain('Account Legacy')
  expect(panel.querySelector('[data-agy-login="default"]')?.getAttribute('data-active-login')).toBeNull()
  expect(panel.querySelector('[data-agy-login="backup"]')?.getAttribute('data-active-login')).toBe('true')
  expect(agyChip(container)?.textContent).toBe('+22')

  const pill = render(<>{renderPillLabel()}</>)
  expect(pill.container.querySelector('[data-session-login-label]')?.textContent).toBe('Account B')
})

it('hides session attribution and readings when the backend reports no valid login (malformed override)', () => {
  fixture.showPanel = true
  fixture.stateData = baseState({
    agy_accounts: accountsFixture(),
    cards: [claudeCard(), legacyAgyCard()]
  })
  fixture.usageBySession['default:sess-bound'] = {
    configured: true,
    state: 'none',
    pending: false,
    login: null
  }
  const { container, getByTestId } = render(renderMeter())
  const panel = getByTestId('usage-panel')
  expect(panel.querySelector('[data-session-quota]')).toBeNull()
  expect(panel.querySelectorAll('[data-active-login="true"]')).toHaveLength(0)
  for (const selector of ['[data-usage-compact]', '[data-usage-full]']) {
    expect(agyChip(container, selector)).toBeNull()
  }

  const pill = render(<>{renderPillLabel()}</>)
  expect(pill.container.querySelector('[data-session-login-label]')).toBeNull()
})

it('shows missing or remapped override login as unavailable without ordinary readings or active marker', () => {
  const cases = [
    { status: 'missing', id: 'reserve', label: 'reserve', word: 'missing' },
    { status: 'remapped', id: 'backup', label: 'Account B', word: 'login changed' }
  ]
  for (const item of cases) {
    fixture.showPanel = true
    fixture.stateData = baseState({
      agy_accounts: accountsFixture(),
      cards: [claudeCard(), legacyAgyCard()]
    })
    fixture.usageBySession['default:sess-bound'] = boundUsage({
      login: {
        id: item.id,
        label: item.label,
        status: item.status,
        pool_id: null,
        pool: null
      }
    })
    const { container, getByTestId, unmount } = render(renderMeter())
    const panel = getByTestId('usage-panel')
    const sessionQuota = panel.querySelector('[data-session-quota]')!
    expect(sessionQuota.getAttribute('data-session-login')).toBe(item.id)
    expect(sessionQuota.textContent).toContain(item.label)
    expect(sessionQuota.textContent).toContain(item.word)
    expect(sessionQuota.querySelector('[data-session-window]')).toBeNull()
    expect(sessionQuota.textContent).not.toContain('Account A')
    expect(panel.querySelectorAll('[data-active-login="true"]')).toHaveLength(0)
    for (const selector of ['[data-usage-compact]', '[data-usage-full]']) {
      expect(agyChip(container, selector)).toBeNull()
    }
    unmount()

    const pill = render(<>{renderPillLabel()}</>)
    const label = pill.container.querySelector('[data-session-login-label]')
    expect(label?.textContent).toBe(item.label)
    expect(label?.getAttribute('data-session-login-label')).toBe(item.id)
    expect(label?.getAttribute('data-session-login-status')).toBe(item.status)
    pill.unmount()
  }
})

it('restores the ordinary login across meter and pill after the override is returned', () => {
  fixture.showPanel = true
  fixture.stateData = baseState({
    agy_accounts: accountsFixture(),
    cards: [claudeCard(), legacyAgyCard()]
  })
  fixture.usageBySession['default:sess-bound'] = overrideBackupUsage()
  const { container, getByTestId, rerender, unmount } = render(renderMeter())
  expect(agyChip(container)?.textContent).toBe('+22')
  expect(getByTestId('usage-panel').querySelector('[data-session-quota]')?.getAttribute('data-session-login')).toBe(
    'backup'
  )

  fixture.usageBySession['default:sess-bound'] = boundUsage()
  rerender(renderMeter())
  expect(agyChip(container)?.textContent).toBe('+7')
  expect(agyChip(container)?.getAttribute('data-agy-chip-login')).toBe('work')
  const panel = getByTestId('usage-panel')
  const sessionQuota = panel.querySelector('[data-session-quota]')!
  expect(sessionQuota.getAttribute('data-session-login')).toBe('work')
  expect(sessionQuota.textContent).toContain('Account A')
  expect(sessionQuota.textContent).toContain('weekly 42% remaining')
  expect(sessionQuota.textContent).not.toContain('Account B')
  expect(panel.querySelector('[data-agy-login="work"]')?.getAttribute('data-active-login')).toBe('true')
  expect(panel.querySelector('[data-agy-login="backup"]')?.getAttribute('data-active-login')).toBeNull()
  unmount()

  const pill = render(<>{renderPillLabel()}</>)
  expect(pill.container.querySelector('[data-session-login-label]')?.textContent).toBe('Account A')
})

it('uses clear wording when a multi-login reset time is unavailable or invalid', () => {
  const accounts = accountsFixture()
  accounts.accounts.backup.pools['agy-gemini'].short_reset_at = null as unknown as string
  accounts.accounts.backup.pools['agy-gemini'].weekly_reset_at = 'not-a-date'
  fixture.showPanel = true
  fixture.stateData = baseState({ agy_accounts: accounts, cards: [] })
  const usageWith = (shortReset: unknown, weeklyReset: unknown) =>
    boundUsage({
      login: {
        id: 'backup',
        label: 'Account B',
        pool_id: 'agy-gemini',
        pool: {
          health: 'ok',
          eligible: true,
          weekly_left: 88,
          short_left: 95,
          weekly_reset_at: weeklyReset,
          short_reset_at: shortReset,
          pace: 22
        }
      }
    })
  fixture.usageBySession['default:sess-bound'] = usageWith(null, null)
  const view = render(renderMeter())
  let panel = view.getByTestId('usage-panel')
  let quota = panel.querySelector('[data-session-quota]')!
  expect(quota.querySelector('[data-session-window="short"]')?.textContent).toBe(
    '5-hour 95% remaining · reset time unknown'
  )
  expect(quota.querySelector('[data-session-window="weekly"]')?.textContent).toBe(
    'weekly 88% remaining · reset time unknown'
  )
  expect(panel.textContent).not.toContain('resets ?')
  expect(panel.textContent).not.toContain('?')

  const loginRow = panel.querySelector('[data-agy-login="backup"]')!
  expect(loginRow.querySelector('[data-login-window="short"]')?.textContent).toBe(
    '5-hour 95% remaining · reset time unknown'
  )
  expect(loginRow.querySelector('[data-login-window="weekly"]')?.textContent).toBe(
    'weekly 88% remaining · reset time unknown'
  )

  // Known short reset keeps its countdown wording; invalid weekly reset stays unknown.
  fixture.usageBySession['default:sess-bound'] = usageWith('2027-01-01T16:00:00Z', 'not-a-date')
  view.rerender(renderMeter())
  panel = view.getByTestId('usage-panel')
  quota = panel.querySelector('[data-session-quota]')!
  expect(quota.querySelector('[data-session-window="short"]')?.textContent).toMatch(/^5-hour 95% remaining · resets /)
  expect(quota.querySelector('[data-session-window="short"]')?.textContent).not.toContain('unknown')
  expect(quota.querySelector('[data-session-window="weekly"]')?.textContent).toBe(
    'weekly 88% remaining · reset time unknown'
  )
  expect(panel.textContent).not.toContain('resets ?')

  // Missing short reset with a known weekly reset covers the other reset field.
  fixture.usageBySession['default:sess-bound'] = usageWith('', '2027-01-05T06:00:00Z')
  view.rerender(renderMeter())
  panel = view.getByTestId('usage-panel')
  quota = panel.querySelector('[data-session-quota]')!
  expect(quota.querySelector('[data-session-window="short"]')?.textContent).toBe(
    '5-hour 95% remaining · reset time unknown'
  )
  expect(quota.querySelector('[data-session-window="weekly"]')?.textContent).toMatch(/^weekly 88% remaining · resets /)
  expect(panel.textContent).not.toContain('resets ?')
})
