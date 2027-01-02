import { QueryClientProvider } from '@tanstack/react-query'
import { cleanup, render } from '@testing-library/react'
import type { ReactNode } from 'react'
import { afterEach, expect, it, vi } from 'vitest'

import { emitGatewayEvent, onGatewayEvent } from '@/contrib/events'

// @ts-expect-error -- standalone plugin entry has no TypeScript declaration
import plugin from '../../../../plugins/model-routing/desktop/plugin.js'

const fixture = vi.hoisted(() => {
  const NOW = '2027-01-01T21:03:54+00:00'
  const pool = (weekly: number, short: number, pace: number) => ({
    health: 'ok',
    eligible: true,
    weekly_left: weekly,
    short_left: short,
    weekly_reset_at: null,
    short_reset_at: null,
    pace
  })
  const payload = (id: string, label: string, weekly: number, short: number, pace: number, stale = false) => ({
    configured: true,
    state: 'bound',
    pending: false,
    login: {
      id,
      label,
      priority: id === 'primary' ? 0 : 1,
      status: 'ok',
      observed_at: NOW,
      stale,
      model: 'gemini-4-neon',
      pool_id: 'agy-gemini',
      pool: pool(weekly, short, pace)
    }
  })
  const state = {
    written_at: NOW,
    cards: [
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
      }
    ],
    pick: null,
    on_demand: { active: false, reason: '' },
    policy: null,
    openrouter: { today: 1.23, week: 12.34, month: 35.04, balance: 92.66 },
    cheaperinference: { status: 'ok', spend: null, models: [] },
    agy_accounts: {
      schema: 1,
      stale_after_s: 7200,
      accounts: {
        primary: {
          label: 'Account Primary',
          priority: 0,
          status: 'ok',
          observed_at: NOW,
          pools: { 'agy-gemini': pool(42, 90, 6.5) }
        },
        reserve: {
          label: 'Account Reserve',
          priority: 1,
          status: 'ok',
          observed_at: NOW,
          pools: { 'agy-gemini': pool(88, 95, 22) }
        }
      }
    }
  }
  return {
    stage: 'ordinary' as 'ordinary' | 'reserve' | 'returned' | 'stale',
    payloads: {
      ordinary: payload('primary', 'Account Primary', 42, 90, 6.5),
      reserve: payload('reserve', 'Account Reserve', 88, 95, 22),
      returned: payload('primary', 'Account Primary', 42, 90, 6.5),
      stale: payload('primary', 'Account Primary', 42, 90, 6.5, true)
    },
    state,
    requests: [] as string[],
    restCalls: [] as string[],
    contributions: [] as Array<{ id?: string; area?: string; render?: () => ReactNode }>,
    disposers: [] as Array<() => void>,
    composerSession: { sessionId: 'runtime-sync', storedSessionId: 'sess-sync' },
    held: null as null | { resolve: (value: unknown) => void; promise: Promise<unknown> },
    holdNextSessionUsage: false
  }
})

vi.mock('@hermes/plugin-sdk', async () => {
  const React = await import('react')
  const { QueryClient, useQuery } = await import('@tanstack/react-query')
  const { useStore } = await import('@nanostores/react')
  const { atom } = await import('nanostores')
  const hostState = {
    focusedSessionProfile: atom('default'),
    focusedSessionId: atom('runtime-sync'),
    focusedStoredSessionId: atom('sess-sync'),
    model: atom('gemini-4-neon')
  }
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false, refetchOnWindowFocus: false } }
  })
  return {
    queryClient,
    useQuery,
    useValue: useStore,
    host: { state: hostState },
    STATUSBAR_AREAS: { left: 'statusBar.left', right: 'statusBar.right' },
    useComposerSession: () => fixture.composerSession,
    Button: ({ children, ...rest }: { children?: ReactNode } & Record<string, unknown>) =>
      React.createElement('button', rest, children),
    Popover: ({ children }: { children?: ReactNode }) => React.createElement(React.Fragment, null, children),
    PopoverTrigger: ({ children }: { children?: ReactNode }) => React.createElement(React.Fragment, null, children),
    PopoverContent: ({ children, style }: { children?: ReactNode; style?: Record<string, unknown> }) =>
      React.createElement('div', { 'data-testid': 'usage-panel', style }, children),
    Tip: ({ children }: { children?: ReactNode }) => React.createElement(React.Fragment, null, children),
    __syncTest: { hostState }
  }
})

import * as sdk from '@hermes/plugin-sdk'

const testSdk = sdk as unknown as {
  queryClient: { clear: () => void }
  __syncTest: {
    hostState: {
      focusedSessionProfile: { set: (value: string) => void }
      focusedSessionId: { set: (value: string | null) => void }
      focusedStoredSessionId: { set: (value: string | null) => void }
      model: { set: (value: string) => void }
    }
  }
}

function ctx() {
  return {
    register: (contribution: { id?: string; area?: string; render?: () => ReactNode }) => {
      fixture.contributions.push(contribution)
      return () => {}
    },
    onEvent: (type: string, listener: (event: unknown) => void) => {
      const dispose = onGatewayEvent(type, listener)
      fixture.disposers.push(dispose)
      return dispose
    },
    rest: (path: string) => {
      fixture.restCalls.push(path)
      if (path === '/state') {
        return Promise.resolve(fixture.state)
      }
      if (path === '/models-24h') {
        return Promise.resolve({ models: [], totals: null })
      }
      if (path === '/refresh') {
        return Promise.resolve(fixture.state)
      }
      if (path.startsWith('/session-usage')) {
        fixture.requests.push(fixture.stage)
        const value = JSON.parse(JSON.stringify(fixture.payloads[fixture.stage]))
        if (fixture.holdNextSessionUsage) {
          fixture.holdNextSessionUsage = false
          let resolve!: (data: unknown) => void
          const promise = new Promise(done => {
            resolve = done
          })
          fixture.held = { resolve, promise }
          return promise
        }
        return Promise.resolve(value)
      }
      return Promise.resolve({})
    }
  }
}

function renderConsumers() {
  plugin.register(ctx())
  const meter = fixture.contributions.find(item => item.id === 'meter')!
  const pill = fixture.contributions.find(item => item.id === 'model-login')!
  return render(
    <QueryClientProvider client={testSdk.queryClient as never}>
      {meter.render!()}
      {pill.render!()}
    </QueryClientProvider>
  )
}

const event = (type: string, payload: Record<string, unknown>, overrides: Record<string, unknown> = {}) =>
  ({ type, session_id: 'sess-sync', profile: 'default', payload, ...overrides }) as never

function sessionLogin(container: Element) {
  return container.querySelector('[data-session-quota]')?.getAttribute('data-session-login') || null
}
function agyChip(container: Element) {
  return container.querySelector('[data-usage-compact] [data-agy-chip]')
}
function pillLabel(container: Element) {
  return container.querySelector('[data-session-login-label]')?.textContent || null
}

function resetAll() {
  cleanup()
  fixture.disposers.splice(0).forEach(dispose => dispose())
  fixture.contributions = []
  fixture.requests = []
  fixture.restCalls = []
  fixture.stage = 'ordinary'
  fixture.composerSession = { sessionId: 'runtime-sync', storedSessionId: 'sess-sync' }
  fixture.held = null
  fixture.holdNextSessionUsage = false
  testSdk.queryClient.clear()
  testSdk.__syncTest.hostState.focusedSessionProfile.set('default')
  testSdk.__syncTest.hostState.focusedSessionId.set('runtime-sync')
  testSdk.__syncTest.hostState.focusedStoredSessionId.set('sess-sync')
  testSdk.__syncTest.hostState.model.set('gemini-4-neon')
}

afterEach(resetAll)

it('refreshes the focused session over actual session.updated and message.complete events without Refresh or poll', async () => {
  const { container } = renderConsumers()
  await vi.waitFor(() => expect(sessionLogin(container)).toBe('primary'))
  expect(agyChip(container)?.textContent).toBe('+7')
  expect(pillLabel(container)).toBe('Account Primary')
  expect(fixture.requests).toEqual(['ordinary'])

  fixture.stage = 'reserve'
  emitGatewayEvent(
    event('session.updated', {
      session_id: 'sess-sync',
      operation: 'model',
      status: 'applied',
      model: 'gemini-4-neon',
      provider: 'hermes-agy',
      revision: 2
    })
  )
  await vi.waitFor(() => expect(sessionLogin(container)).toBe('reserve'))
  expect(agyChip(container)?.textContent).toBe('+22')
  expect(pillLabel(container)).toBe('Account Reserve')
  expect(fixture.requests).toEqual(['ordinary', 'reserve'])
  expect(fixture.restCalls).not.toContain('/refresh')

  fixture.stage = 'returned'
  emitGatewayEvent(event('message.complete', { text: 'done', status: 'complete' }))
  await vi.waitFor(() => expect(sessionLogin(container)).toBe('primary'))
  expect(agyChip(container)?.textContent).toBe('+7')
  expect(pillLabel(container)).toBe('Account Primary')
  expect(fixture.requests).toEqual(['ordinary', 'reserve', 'returned'])

  fixture.stage = 'stale'
  emitGatewayEvent(event('message.complete', { text: 'done', status: 'complete' }))
  await vi.waitFor(() => expect(container.querySelector('[data-session-stale]')?.textContent).toContain('stale'))
  expect(agyChip(container)).toBeNull()
  expect(pillLabel(container)).toBe('Account Primary')
  expect(fixture.requests).toEqual(['ordinary', 'reserve', 'returned', 'stale'])
})

it('ignores stream chunks, heartbeats and non-committed mutation frames', async () => {
  const { container } = renderConsumers()
  await vi.waitFor(() => expect(sessionLogin(container)).toBe('primary'))
  fixture.stage = 'reserve'

  for (const type of [
    'message.delta',
    'message.interim',
    'reasoning.delta',
    'tool.start',
    'tool.complete',
    'status.update'
  ]) {
    emitGatewayEvent(event(type, { text: 'x', running: true }))
  }
  emitGatewayEvent(event('session.info', { running: true, model: 'gemini-4-neon', provider: 'hermes-agy' }))
  emitGatewayEvent(event('session.info', { running: true, model: 'gemini-4-neon', provider: 'hermes-agy' }))
  for (const status of ['refused', 'confirmation_required', 'deferred']) {
    emitGatewayEvent(
      event('session.updated', { session_id: 'sess-sync', operation: 'model', status, model: 'gemini-4-neon' })
    )
  }
  emitGatewayEvent(event('session.updated', { session_id: 'sess-sync', operation: 'reasoning', status: 'applied' }))
  await new Promise(resolve => setTimeout(resolve, 120))
  expect(fixture.requests).toEqual(['ordinary'])
  expect(sessionLogin(container)).toBe('primary')

  emitGatewayEvent(
    event('session.updated', {
      session_id: 'sess-sync',
      operation: 'model',
      status: 'applied',
      model: 'gemini-4-neon',
      revision: 3
    })
  )
  await vi.waitFor(() => expect(sessionLogin(container)).toBe('reserve'))
  expect(fixture.requests).toEqual(['ordinary', 'reserve'])
})

it('ignores events for other sessions or profiles and follows focus/profile switch', async () => {
  const { container } = renderConsumers()
  await vi.waitFor(() => expect(sessionLogin(container)).toBe('primary'))
  fixture.stage = 'reserve'
  emitGatewayEvent(event('message.complete', { text: 'other', status: 'complete' }, { session_id: 'other-sess' }))
  emitGatewayEvent(
    event(
      'session.updated',
      { session_id: 'sess-sync', operation: 'model', status: 'applied' },
      { profile: 'other-profile' }
    )
  )
  await new Promise(resolve => setTimeout(resolve, 80))
  expect(fixture.requests).toEqual(['ordinary'])
  expect(sessionLogin(container)).toBe('primary')

  testSdk.__syncTest.hostState.focusedSessionProfile.set('other-profile')
  testSdk.__syncTest.hostState.focusedSessionId.set('runtime-other')
  testSdk.__syncTest.hostState.focusedStoredSessionId.set('sess-other')
  fixture.composerSession = { sessionId: 'runtime-other', storedSessionId: 'sess-other' }
  await vi.waitFor(() => expect(sessionLogin(container)).toBe('reserve'))
  const afterSwitch = fixture.requests.length
  expect(afterSwitch).toBeGreaterThanOrEqual(2)

  fixture.stage = 'returned'
  emitGatewayEvent(
    event('message.complete', { text: 'old', status: 'complete' }, { session_id: 'sess-sync', profile: 'default' })
  )
  await new Promise(resolve => setTimeout(resolve, 80))
  expect(fixture.requests).toHaveLength(afterSwitch)

  emitGatewayEvent(
    event(
      'session.updated',
      { session_id: 'sess-other', operation: 'model', status: 'applied', model: 'gemini-4-neon', revision: 4 },
      { session_id: 'sess-other', profile: 'other-profile' }
    )
  )
  await vi.waitFor(() => expect(fixture.requests.length).toBeGreaterThan(afterSwitch))
  await vi.waitFor(() => expect(sessionLogin(container)).toBe('primary'))
})

it('drops a late former-session refetch response after focus switches', async () => {
  const { container } = renderConsumers()
  await vi.waitFor(() => expect(sessionLogin(container)).toBe('primary'))

  fixture.stage = 'reserve'
  fixture.holdNextSessionUsage = true
  emitGatewayEvent(
    event('session.updated', {
      session_id: 'sess-sync',
      operation: 'model',
      status: 'applied',
      model: 'gemini-4-neon',
      revision: 5
    })
  )
  await vi.waitFor(() => expect(fixture.held).not.toBeNull())
  expect(fixture.requests).toEqual(['ordinary', 'reserve'])

  fixture.stage = 'returned'
  testSdk.__syncTest.hostState.focusedSessionId.set('runtime-other')
  testSdk.__syncTest.hostState.focusedStoredSessionId.set('sess-other')
  fixture.composerSession = { sessionId: 'runtime-other', storedSessionId: 'sess-other' }
  await vi.waitFor(() => expect(fixture.requests).toContain('returned'))
  await vi.waitFor(() => expect(sessionLogin(container)).toBe('primary'))
  const afterSwitch = fixture.requests.length

  const held = fixture.held!
  fixture.held = null
  held.resolve(JSON.parse(JSON.stringify(fixture.payloads.reserve)))
  await new Promise(resolve => setTimeout(resolve, 80))
  expect(fixture.requests).toHaveLength(afterSwitch)
  expect(sessionLogin(container)).toBe('primary')
  expect(pillLabel(container)).toBe('Account Primary')
})

it('removes event subscriptions when disposed, so unloaded plugins issue no requests', async () => {
  const { container } = renderConsumers()
  await vi.waitFor(() => expect(sessionLogin(container)).toBe('primary'))
  expect(fixture.requests).toEqual(['ordinary'])
  expect(fixture.disposers.length).toBeGreaterThan(0)
  fixture.disposers.splice(0).forEach(dispose => dispose())

  fixture.stage = 'reserve'
  emitGatewayEvent(
    event('session.updated', {
      session_id: 'sess-sync',
      operation: 'model',
      status: 'applied',
      model: 'gemini-4-neon',
      revision: 6
    })
  )
  emitGatewayEvent(event('message.complete', { text: 'done', status: 'complete' }))
  await new Promise(resolve => setTimeout(resolve, 100))
  expect(fixture.requests).toEqual(['ordinary'])
  expect(sessionLogin(container)).toBe('primary')
})
