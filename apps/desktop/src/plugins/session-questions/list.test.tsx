import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import type { BatchSummary, QuestionRow, QuestionsApi } from './api'
import { QuestionList } from './list'
import {
  $conflict,
  $focusedSession,
  $includes,
  $localDrafts,
  $sessions,
  bindQuestionsApi,
  disposeQuestionsStore,
  resetQuestionsState,
  type SessionState
} from './store'

function question(overrides: Partial<QuestionRow> & { id: string }): QuestionRow {
  return {
    choice_explanations: [],
    choices: [],
    created: 0,
    draft: null,
    explanation: '',
    idempotency_key: null,
    multi_select: false,
    question: 'Which database?',
    recommendation: '',
    safe_receipt: null,
    secret_facts: {},
    secret_kind: '',
    session_id: 's',
    settlement_source: null,
    state: 'open',
    updated: 0,
    ...overrides
  }
}

function fakeApi(overrides: Partial<QuestionsApi> = {}): QuestionsApi {
  return {
    canCaptureSecret: () => true,
    captureSecret: vi.fn(),
    get: vi.fn(),
    list: vi.fn(),
    saveDraft: vi.fn(),
    secretFacts: vi.fn(),
    stageReceipt: vi.fn(),
    submit: vi.fn(),
    withdraw: vi.fn(),
    ...overrides
  } as QuestionsApi
}

function state(rows: QuestionRow[], patch: Partial<SessionState> = {}): SessionState {
  return { batchForQuestion: {}, batches: {}, inFlight: null, rows, status: 'ready', ...patch }
}

function mount(rows: QuestionRow[], patch: Partial<SessionState> = {}) {
  $focusedSession.set('s')
  $sessions.set({ s: state(rows, patch) })
}

let api: QuestionsApi

beforeEach(() => {
  resetQuestionsState()
  api = fakeApi()
  bindQuestionsApi(api)
})

afterEach(() => {
  cleanup()
  disposeQuestionsStore()
  vi.clearAllMocks()
})

describe('list states', () => {
  it('shows the empty state at zero open questions and no in-flight batch', () => {
    mount([])
    render(<QuestionList />)

    expect(screen.getByText('No open questions')).toBeTruthy()
    expect(
      screen.getByText('When the agent registers questions on this session, they appear here without blocking chat.')
    ).toBeTruthy()
    expect(screen.queryByRole('button', { name: /Submit selected/ })).toBeNull()
  })

  it('shows skeleton rows while the first read is in flight', () => {
    $focusedSession.set('s')
    $sessions.set({})
    render(<QuestionList />)

    expect(screen.getByTestId('questions-skeleton')).toBeTruthy()
  })

  it('shows the unavailable state and retries on demand', async () => {
    mount([], { status: 'error' })
    render(<QuestionList />)

    expect(screen.getByText('Questions are unavailable right now.')).toBeTruthy()
    fireEvent.click(screen.getByRole('button', { name: 'Try again' }))

    await waitFor(() => expect(api.list).toHaveBeenCalled())
  })

  it('shows one in-flight line with the batch words', () => {
    const inFlight: BatchSummary = {
      id: 'b1',
      native_outcome: '',
      native_status: '',
      question_ids: ['q1'],
      refusal: null,
      state: 'committed'
    }

    mount([question({ id: 'q1' })], { inFlight })
    render(<QuestionList />)

    expect(screen.getByTestId('questions-inflight')).toBeTruthy()
    expect(screen.getByText('Earlier answer batch in flight')).toBeTruthy()
    expect(screen.getByText('Waiting to send')).toBeTruthy()
  })

  it('shows no in-flight line and the empty state for a sent batch', () => {
    mount([], {
      inFlight: {
        id: 'b-sent',
        native_outcome: '',
        native_status: 'started',
        question_ids: [],
        refusal: null,
        state: 'accepted'
      }
    })
    render(<QuestionList />)

    expect(screen.queryByTestId('questions-inflight')).toBeNull()
    expect(screen.getByText('No open questions')).toBeTruthy()
  })

  it('replaces the in-flight line with an active conflict line', () => {
    act(() => $conflict.set(['Which region?']))
    mount([question({ id: 'q1' })], {
      inFlight: {
        id: 'b1',
        native_outcome: '',
        native_status: '',
        question_ids: ['q1'],
        refusal: null,
        state: 'committed'
      }
    })
    render(<QuestionList />)

    expect(screen.getByText('Batch not sent — conflict')).toBeTruthy()
    expect(screen.queryByTestId('questions-inflight')).toBeNull()
  })

  it('dismisses the conflict line without changing the list', () => {
    act(() => $conflict.set(['Which region?', 'Which DB?']))
    mount([question({ id: 'q1' })])
    render(<QuestionList />)

    expect(screen.getByText('Batch not sent — conflict')).toBeTruthy()
    expect(screen.getByText('Which region?')).toBeTruthy()
    fireEvent.click(screen.getByRole('button', { name: 'Dismiss' }))

    expect($conflict.get()).toBeNull()
    expect(screen.queryByText('Batch not sent — conflict')).toBeNull()
  })
})

describe('list cards and footer', () => {
  it('disables Include until an answer exists and shows the card lines', () => {
    const row = question({
      choice_explanations: ['Strong\nPro: joins', 'Simple'],
      choices: ['Postgres', 'SQLite'],
      draft: 'Postgres',
      id: 'q1',
      question: 'Which database?'
    })

    mount([row])
    render(<QuestionList />)

    expect(screen.getByText('Which database?')).toBeTruthy()
    expect(screen.getByText(/Draft: Postgres/)).toBeTruthy()
    expect(screen.getByText('2 options · pros & cons')).toBeTruthy()
    expect(screen.getByText('Tap to read & answer ›')).toBeTruthy()

    const include = screen.getByRole('checkbox', {
      name: 'Include in next submit: Which database?'
    }) as HTMLInputElement

    expect(include.disabled).toBe(false)
  })

  it('keeps Include disabled with No answer yet and the Submit selected caption at zero', () => {
    mount([question({ id: 'q1' })])
    render(<QuestionList />)

    const include = screen.getByRole('checkbox', { name: /Include in next submit/ }) as HTMLInputElement

    expect(include.disabled).toBe(true)
    expect(screen.getByText('No answer yet')).toBeTruthy()

    const submit = screen.getByRole('button', { name: 'Submit selected' }) as HTMLButtonElement

    expect(submit.disabled).toBe(true)
    expect(screen.getByText('None included yet — stage and check any question above.')).toBeTruthy()
  })

  it('pins Submit selected (N) with its helper when included', () => {
    mount([question({ draft: 'Postgres', id: 'q1' }), question({ draft: 'Blue', id: 'q2' })])
    $includes.set(new Set(['q1', 'q2']))
    $localDrafts.set({ q1: 'Postgres', q2: 'Blue' })
    render(<QuestionList />)

    expect(screen.getByRole('button', { name: 'Submit selected (2)' })).toBeTruthy()
    expect(screen.getByText('Sends the included questions together as one message.')).toBeTruthy()
  })

  it('renders the secret name in mono and Receipt ready when staged', () => {
    const row = question({
      id: 'q1',
      safe_receipt: { kind: 'secret_env', name: 'API_KEY' },
      secret_facts: { name: 'API_KEY' },
      secret_kind: 'secret_env'
    })

    mount([row])
    render(<QuestionList />)

    expect(screen.getByText('API_KEY')).toBeTruthy()
    expect(screen.getAllByText('Receipt ready').length).toBeGreaterThan(0)
    const include = screen.getByRole('checkbox', { name: /Include in next submit/ }) as HTMLInputElement

    expect(include.disabled).toBe(false)
  })

  it('shows No answer yet for a secret with no receipt', () => {
    mount([
      question({
        id: 'q1',
        secret_facts: { name: 'API_KEY' },
        secret_kind: 'secret_env'
      })
    ])
    render(<QuestionList />)

    expect(screen.getByText('No answer yet')).toBeTruthy()
    const include = screen.getByRole('checkbox', { name: /Include in next submit/ }) as HTMLInputElement

    expect(include.disabled).toBe(true)
  })
})
