// DER-1041 login-recovery error card: the rendered card for a pinned-login
// failure. Drives the real Python-generated wire fixture (lib/error-surface*.ts)
// through the real Thread/TurnErrorCard renderer.
import { AssistantRuntimeProvider, type ThreadMessage, useExternalStoreRuntime } from '@assistant-ui/react'
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react'
import { MemoryRouter, useLocation } from 'react-router'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { en } from '@/i18n/en'
import { parseErrorSurface } from '@/lib/error-surface'
import fixture from '@/lib/error-surface-login-recovery.fixture.json'
import { $currentModel, $modelPickerOpen } from '@/store/session'

import { stubThreadEnvironment } from '../test-utils'

import { Thread } from '.'

const startManualProviderOAuth = vi.hoisted(() => vi.fn())

vi.mock('@/store/onboarding', async importOriginal => ({
  ...(await importOriginal<Record<string, unknown>>()),
  startManualProviderOAuth: (...args: unknown[]) => startManualProviderOAuth(...args)
}))

stubThreadEnvironment()

const thread = en.assistant.thread
const createdAt = new Date('2027-01-01T00:00:00.000Z')
const cases = fixture as unknown as Record<
  string,
  { result: Record<string, unknown>; surface: Record<string, unknown> }
>

const parsedCase = (name: string, patch: Record<string, unknown> = {}) => {
  const raw = { ...cases[name].surface, ...patch }
  const surface = parseErrorSurface(raw, String(cases[name].result.error ?? ''))

  expect(surface, name).not.toBeNull()
  return surface!
}

function failedMessage(
  surface: Record<string, unknown> | ReturnType<typeof parseErrorSurface>,
  error = 'login_unavailable:weekly'
) {
  return {
    id: 'assistant-login-recovery',
    role: 'assistant',
    content: [],
    status: { type: 'incomplete', reason: 'error', error },
    createdAt,
    metadata: {
      unstable_state: null,
      unstable_annotations: [],
      unstable_data: [],
      steps: [],
      custom: { errorSurface: surface }
    }
  } as unknown as ThreadMessage
}

function LocationProbe() {
  const location = useLocation()

  return <span data-testid="location">{`${location.pathname}${location.search}`}</span>
}

function Harness({ assistant, onReload }: { assistant: ThreadMessage; onReload?: () => Promise<void> }) {
  const runtime = useExternalStoreRuntime<ThreadMessage>({
    messages: [assistant],
    isRunning: false,
    isDisabled: false,
    onNew: async () => {},
    ...(onReload ? { onReload } : {})
  })

  return (
    <MemoryRouter initialEntries={['/session/synthetic']}>
      <AssistantRuntimeProvider runtime={runtime}>
        <Thread />
      </AssistantRuntimeProvider>
      <LocationProbe />
    </MemoryRouter>
  )
}

const cardButtons = () => screen.getAllByRole('button').filter(button => button.classList.contains('aui-error-btn'))

beforeEach(() => {
  $modelPickerOpen.set(false)
  $currentModel.set('gemini-4-neon')
  startManualProviderOAuth.mockClear()
})

afterEach(() => {
  cleanup()
  $modelPickerOpen.set(false)
  vi.useRealTimers()
})

describe('login-recovery error card', () => {
  it('signed out: names the login, opens the session model picker, never signs in to the default', async () => {
    const surface = parsedCase('signed_out')
    render(<Harness assistant={failedMessage(surface, 'login_unavailable:signed_out')} />)

    expect(await screen.findByText(thread.errorLoginTitle('Account A'))).toBeTruthy()
    expect(screen.getByText(thread.errorLoginSignedOut('Account A'))).toBeTruthy()
    expect(screen.queryByRole('alert')).toBeTruthy()

    const buttons = cardButtons()
    expect(buttons.map(button => button.textContent)).toEqual([thread.errorChooseModel])
    expect(screen.queryByRole('button', { name: /sign in again/i })).toBeNull()
    expect(screen.queryByRole('button', { name: /api key/i })).toBeNull()
    expect(screen.queryByRole('button', { name: /billing/i })).toBeNull()

    fireEvent.click(buttons[0])
    expect($modelPickerOpen.get()).toBe(true)
    expect(screen.getByTestId('location').textContent).toBe('/session/synthetic')
    expect(startManualProviderOAuth).not.toHaveBeenCalled()

    // Cancelling the picker leaves the session model untouched (no silent switch).
    act(() => $modelPickerOpen.set(false))
    expect($modelPickerOpen.get()).toBe(false)
    expect($currentModel.get()).toBe('gemini-4-neon')
  })

  it('weekly limit with a future reset: choose model plus an explicit retry-at-reset opt-in', async () => {
    const onReload = vi.fn(async () => {})
    const resetsAt = Math.floor(Date.now() / 1000) + 600
    const surface = parsedCase('weekly_future', { resets_at: resetsAt })

    render(<Harness assistant={failedMessage(surface)} onReload={onReload} />)

    expect(await screen.findByText(thread.errorLoginTitle('Account A'))).toBeTruthy()
    expect(
      screen.getByText((_, node) => {
        const text = node?.textContent ?? ''
        return (
          node?.classList.contains('aui-error-card-body') === true &&
          text.includes('Account A') &&
          text.includes(thread.errorLoginLimitWeekly)
        )
      })
    ).toBeTruthy()
    const labels = cardButtons().map(button => button.textContent)
    expect(labels).toHaveLength(2)
    expect(labels[0]).toBe(thread.errorChooseModel)
    expect(labels[1]).toMatch(/^Retry at \d\d:\d\d$/)

    // Nothing fires on its own: arming needs the click.
    expect(screen.queryByTestId('error-retry-scheduled')).toBeNull()
    expect(onReload).not.toHaveBeenCalled()

    const arm = cardButtons()[1]
    fireEvent.click(arm)
    expect(screen.getByTestId('error-retry-scheduled')).toBeTruthy()

    fireEvent.click(screen.getByRole('button', { name: thread.errorRetryScheduledCancel }))
    expect(screen.queryByTestId('error-retry-scheduled')).toBeNull()
    expect(onReload).not.toHaveBeenCalled()
  })

  it('offers no replay when a tool may already have run', async () => {
    const onReload = vi.fn(async () => {})
    const surface = parsedCase('quota_tools_ran')

    render(<Harness assistant={failedMessage(surface, 'login_unavailable:quota')} onReload={onReload} />)

    expect(await screen.findByText(thread.errorLoginTitle('Account C'))).toBeTruthy()
    expect(screen.getAllByText(/Account C/).length).toBeGreaterThanOrEqual(1)
    expect(cardButtons().map(button => button.textContent)).toEqual([thread.errorChooseModel])
    expect(screen.queryByRole('button', { name: /retry/i })).toBeNull()
  })

  it('missing pinned login: only choose another model, no default sign-in', async () => {
    const surface = parsedCase('missing_pinned')

    render(<Harness assistant={failedMessage(surface, 'login_unavailable:missing')} />)

    expect(await screen.findByText(thread.errorLoginTitle('Account D'))).toBeTruthy()
    expect(screen.getByText(thread.errorLoginMissing('Account D'))).toBeTruthy()
    expect(cardButtons().map(button => button.textContent)).toEqual([thread.errorChooseModel])
  })

  it('unrelated provider auth card keeps its existing sign-in recovery', async () => {
    const surface = parsedCase('unrelated_auth')

    render(<Harness assistant={failedMessage(surface, 'HTTP 401: token rejected')} />)

    expect(await screen.findByRole('button', { name: thread.errorRetry })).toBeTruthy()
    expect(screen.queryByRole('button', { name: thread.errorChooseModel })).toBeNull()
    expect(screen.getByRole('button', { name: thread.errorUpdateApiKey })).toBeTruthy()
  })

  it('unrelated rate-limit card keeps Retry at reset', async () => {
    const resetsAt = Math.floor(Date.now() / 1000) + 600
    const surface = parsedCase('unrelated_rate_limit', { resets_at: resetsAt })

    render(<Harness assistant={failedMessage(surface, 'HTTP 429: slow down')} />)

    expect(await screen.findByRole('button', { name: /^Retry at \d\d:\d\d$/ })).toBeTruthy()
    expect(screen.getByRole('button', { name: thread.errorRetry })).toBeTruthy()
    expect(screen.queryByRole('button', { name: thread.errorChooseModel })).toBeNull()
  })
})
