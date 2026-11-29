import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import type { BatchSummary, QuestionRow, QuestionsApi } from './api'
import { QuestionDetail } from './detail'
import { QuestionsPane } from './pane'
import {
  $detailId,
  $detailSnapshot,
  $focusedSession,
  $includes,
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

function session(rows: QuestionRow[], patch: Partial<SessionState> = {}): SessionState {
  return { batchForQuestion: {}, batches: {}, inFlight: null, rows, status: 'ready', ...patch }
}

function mount(row: QuestionRow, patch: Partial<SessionState> = {}) {
  $focusedSession.set('s')
  $sessions.set({ s: session([row], patch) })
  $detailId.set(row.id)
  $detailSnapshot.set(row)
}

let api: QuestionsApi

beforeEach(() => {
  resetQuestionsState()
  api = fakeApi({
    saveDraft: vi.fn(async (id: string, draft: null | string) => ({
      data: { ok: true, question: question({ draft, id }) },
      status: 200
    }))
  })
  bindQuestionsApi(api)
})

afterEach(() => {
  cleanup()
  disposeQuestionsStore()
  vi.clearAllMocks()
})

describe('the detail renders the stored snapshot whole', () => {
  it('keeps line breaks in the question, explanation, and per-option paragraphs', () => {
    const row = question({
      choice_explanations: ['Strong typing\nPro: joins\nCon: heavier', 'One file'],
      choices: ['Postgres (Recommended)', 'SQLite'],
      explanation: 'We need durable storage.',
      id: 'q-deep',
      question: 'Which database?\nPick one.',
      recommendation: 'Postgres is the safer default.'
    })

    mount(row)
    render(<QuestionDetail />)

    expect(screen.getByRole('heading').textContent).toContain('Which database?\nPick one.')
    expect(screen.getByText('We need durable storage.')).toBeTruthy()

    const paragraph = screen.getByText(/Pro: joins/)

    expect(paragraph.textContent).toContain('Strong typing\nPro: joins\nCon: heavier')
    expect(paragraph.className).toContain('whitespace-pre-wrap')
    expect(screen.getByText('(Recommended)')).toBeTruthy()
    expect(screen.getByText('Suggestion:')).toBeTruthy()
    expect(screen.getByText(/Postgres is the safer default/)).toBeTruthy()
    expect(screen.getByLabelText('Other (type your own answer)')).toBeTruthy()
    expect(screen.getByText('Pick one')).toBeTruthy()
  })

  it('uses the free-text field and no Other row for a choice-less question', () => {
    mount(question({ id: 'q-free' }))
    render(<QuestionDetail />)

    expect(screen.getByPlaceholderText('Type your answer…')).toBeTruthy()
    expect(screen.queryByLabelText('Other (type your own answer)')).toBeNull()
  })

  it('renders a multi-select prompt with its hint', () => {
    mount(question({ choices: ['A', 'B', 'C'], id: 'q-multi', multi_select: true }))
    render(<QuestionDetail />)

    expect(screen.getByText('Select all that apply')).toBeTruthy()
    expect(screen.getAllByRole('checkbox')).toHaveLength(3)
  })
})

describe('detail footer actions', () => {
  it('replaces the include checkbox with Back and Save & Send when only one question is open', async () => {
    mount(question({ id: 'q1' }))
    render(<QuestionDetail />)

    expect(screen.queryByRole('checkbox', { name: /Include in next submit/ })).toBeNull()
    expect(screen.queryByRole('button', { name: 'Next' })).toBeNull()

    const send = screen.getByRole('button', { name: 'Save & Send' }) as HTMLButtonElement

    expect(send.disabled).toBe(true)
    expect(screen.getByText('No answer yet')).toBeTruthy()

    fireEvent.change(screen.getByPlaceholderText('Type your answer…'), { target: { value: 'Postgres' } })

    await waitFor(() => expect(send.disabled).toBe(false))
    await waitFor(() => expect(api.saveDraft).toHaveBeenCalled())
  })

  it('stages a single choice as the bare choice text', async () => {
    mount(question({ choices: ['Postgres (Recommended)', 'SQLite'], id: 'q1' }))
    render(<QuestionDetail />)

    fireEvent.click(screen.getAllByRole('radio')[0])

    await waitFor(() => expect(api.saveDraft).toHaveBeenCalledWith('q1', 'Postgres'))
  })

  it('stages a multi-select set as one JSON answer', async () => {
    mount(question({ choices: ['A', 'B', 'C'], id: 'q1', multi_select: true }))
    render(<QuestionDetail />)

    const choices = screen.getAllByRole('checkbox')

    fireEvent.click(choices[0])
    fireEvent.click(choices[2])

    await waitFor(() => expect(api.saveDraft).toHaveBeenCalledWith('q1', '["A","C"]'))
  })

  it('does not enable Save & Send for a whitespace-only answer', () => {
    mount(question({ id: 'q1' }))
    render(<QuestionDetail />)

    fireEvent.change(screen.getByPlaceholderText('Type your answer…'), { target: { value: '   ' } })

    const send = screen.getByRole('button', { name: 'Save & Send' }) as HTMLButtonElement

    expect(send.disabled).toBe(true)
  })

  it('walks through Next to add to the batch, hides Next on the last question, and Save & Send sends the whole batch', async () => {
    const rows = [
      question({ choices: ['A1', 'A2'], id: 'q1', question: 'First?' }),
      question({ choices: ['B1', 'B2'], id: 'q2', question: 'Second?' }),
      question({ choices: ['C1', 'C2'], id: 'q3', question: 'Third?' }),
      question({ choices: ['D1', 'D2'], id: 'q4', question: 'Fourth?' })
    ]

    const submit = vi.fn(async (_pressId: string, questionIds: string[]) => ({
      data: {
        batch: {
          id: 'b-all',
          native_outcome: '',
          native_status: '',
          question_ids: questionIds,
          refusal: null,
          state: 'committed'
        },
        ok: true
      },
      status: 200
    }))

    api = fakeApi({
      saveDraft: vi.fn(async (id: string, draft: null | string) => ({
        data: { ok: true, question: { ...(rows.find(row => row.id === id) ?? rows[0]), draft } },
        status: 200
      })),
      submit
    })
    bindQuestionsApi(api)

    $focusedSession.set('s')
    $sessions.set({ s: session(rows) })
    $detailId.set('q1')
    $detailSnapshot.set(rows[0])

    render(<QuestionsPane />)

    // Q1 -> Next adds q1 to batch and opens q2.
    expect((screen.getByRole('button', { name: 'Next' }) as HTMLButtonElement).disabled).toBe(true)
    fireEvent.click(screen.getAllByRole('radio')[0])
    fireEvent.click(screen.getByRole('button', { name: 'Next' }))

    expect($includes.get().has('q1')).toBe(true)
    expect($detailId.get()).toBe('q2')
    expect(screen.getByRole('heading').textContent).toBe('Second?')

    // Q2 -> Next adds q2 and opens q3.
    fireEvent.click(screen.getAllByRole('radio')[1])
    fireEvent.click(screen.getByRole('button', { name: 'Next' }))
    expect($detailId.get()).toBe('q3')

    // Q3 -> Next adds q3 and opens q4.
    fireEvent.click(screen.getAllByRole('radio')[0])
    fireEvent.click(screen.getByRole('button', { name: 'Next' }))
    expect($detailId.get()).toBe('q4')

    // On Q4 (last remaining question): Next is hidden; before answering, Send (3) is available.
    expect(screen.queryByRole('button', { name: 'Next' })).toBeNull()
    expect(screen.getByRole('button', { name: 'Send (3)' })).toBeTruthy()

    // Picking an option on Q4 switches to Save & Send (4) and sends q1..q4 together.
    fireEvent.click(screen.getAllByRole('radio')[1])
    const sendAll = screen.getByRole('button', { name: 'Save & Send (4)' })

    fireEvent.click(sendAll)

    await waitFor(() => expect(submit).toHaveBeenCalledTimes(1))
    expect(submit).toHaveBeenCalledWith(expect.any(String), ['q1', 'q2', 'q3', 'q4'], {
      q1: 'A1',
      q2: 'B2',
      q3: 'C1',
      q4: 'D2'
    })
  })

  it('Back flushes a staged option and returns to the list without submitting', async () => {
    const row = question({ choices: ['Postgres', 'SQLite'], id: 'q1' })

    mount(row)
    render(<QuestionsPane />)

    fireEvent.click(screen.getAllByRole('radio')[1])
    fireEvent.click(screen.getByRole('button', { name: 'Back' }))

    expect(screen.queryByTestId('questions-detail')).toBeNull()
    expect(api.saveDraft).toHaveBeenCalledWith('q1', 'SQLite')
    expect(api.submit).not.toHaveBeenCalled()
    expect(api.withdraw).not.toHaveBeenCalled()
  })
})

describe('choice keyboard shortcuts', () => {
  it('selects a choice by letter from the initial question focus', async () => {
    mount(question({ choices: ['Postgres', 'SQLite'], id: 'q1' }))
    render(<QuestionDetail />)

    const heading = screen.getByRole('heading')

    expect(heading.matches(':focus')).toBe(true)
    fireEvent.keyDown(heading, { key: 'b' })

    await waitFor(() => expect(api.saveDraft).toHaveBeenCalledWith('q1', 'SQLite'))
  })

  it('selects a choice by digit from a focused radio', async () => {
    mount(question({ choices: ['Postgres', 'SQLite'], id: 'q1' }))
    render(<QuestionDetail />)

    const radios = screen.getAllByRole('radio')

    radios[0].focus()
    fireEvent.keyDown(radios[0], { key: '2' })

    await waitFor(() => expect(api.saveDraft).toHaveBeenCalledWith('q1', 'SQLite'))
  })

  it('moves focus between choices with arrows without staging', () => {
    mount(question({ choices: ['Postgres', 'SQLite'], id: 'q1' }))
    render(<QuestionDetail />)

    const radios = screen.getAllByRole('radio')

    radios[0].focus()
    fireEvent.keyDown(radios[0], { key: 'ArrowDown' })

    expect(radios[1].matches(':focus')).toBe(true)
    expect(api.saveDraft).not.toHaveBeenCalled()
  })

  it('leaves the free-text field alone', () => {
    mount(question({ id: 'q1' }))
    render(<QuestionDetail />)

    const field = screen.getByPlaceholderText('Type your answer…')

    field.focus()
    fireEvent.keyDown(field, { key: '1' })

    expect(api.saveDraft).not.toHaveBeenCalled()
  })

  it('leaves text inputs and modifier keys alone', () => {
    mount(question({ choices: ['Postgres', 'SQLite'], id: 'q1' }))
    render(<QuestionDetail />)

    const other = screen.getByLabelText('Other (type your own answer)')
    const radios = screen.getAllByRole('radio')

    other.focus()
    fireEvent.keyDown(other, { key: '1' })
    fireEvent.keyDown(radios[0], { key: '1', ctrlKey: true })
    fireEvent.keyDown(window, { key: '1' })

    expect(api.saveDraft).not.toHaveBeenCalled()
  })
})

describe('closing and settlement', () => {
  it('shows the chat sentence on an open question', () => {
    mount(question({ id: 'q1' }))
    render(<QuestionDetail />)

    expect(screen.getByText('Answering in chat leaves this open until the model resolves it.')).toBeTruthy()
  })

  it('Escape closes the detail without withdrawing or submitting', () => {
    mount(question({ id: 'q1', draft: 'Postgres' }))
    render(<QuestionsPane />)

    fireEvent.keyDown(window, { key: 'Escape' })

    expect(screen.queryByTestId('questions-detail')).toBeNull()
    expect(screen.getByRole('button', { name: /Which database/ }).matches(':focus')).toBe(true)
    expect(api.withdraw).not.toHaveBeenCalled()
    expect(api.submit).not.toHaveBeenCalled()
  })

  it('Back closes the detail and leaves the question open', () => {
    const row = question({ id: 'q1' })

    mount(row)
    render(<QuestionDetail />)

    fireEvent.click(screen.getByRole('button', { name: 'Back' }))

    expect(screen.queryByTestId('questions-detail')).toBeNull()
    expect($sessions.get().s.rows[0].state).toBe('open')
    expect(api.withdraw).not.toHaveBeenCalled()
  })

  it('does not offer Save & Send without an answer', () => {
    mount(question({ id: 'q1' }))
    render(<QuestionDetail />)

    const submit = screen.getByRole('button', { name: 'Save & Send' }) as HTMLButtonElement

    expect(submit.disabled).toBe(true)
    fireEvent.click(submit)
    expect(api.submit).not.toHaveBeenCalled()
  })

  it('updates the status in place to each settlement word', () => {
    const row = question({ id: 'q1' })

    mount(row)
    render(<QuestionDetail />)

    act(() => {
      $sessions.set({ s: session([]) })
      $detailSnapshot.set({ ...row, settlement_source: 'chat', state: 'resolved' })
    })
    expect(screen.getByText('Resolved from chat')).toBeTruthy()

    act(() => $detailSnapshot.set({ ...row, settlement_source: 'pane-tool', state: 'resolved' }))
    expect(screen.getByText('Resolved')).toBeTruthy()
    expect(screen.getByText('pane-tool')).toBeTruthy()

    act(() => $detailSnapshot.set({ ...row, state: 'withdrawn' }))
    expect(screen.getByText('Withdrawn')).toBeTruthy()
  })

  it('follows the same press from Waiting to send through Queued to Sent', () => {
    const row = question({ id: 'q1', state: 'submitted' })

    const batch: BatchSummary = {
      id: 'b1',
      native_outcome: '',
      native_status: '',
      question_ids: ['q1'],
      refusal: null,
      state: 'committed'
    }

    mount(row, { batchForQuestion: { q1: 'b1' }, batches: { b1: batch } })
    render(<QuestionDetail />)

    expect(screen.getByText('Waiting to send')).toBeTruthy()

    act(() =>
      $sessions.set({
        s: session([row], {
          batchForQuestion: { q1: 'b1' },
          batches: { b1: { ...batch, native_status: 'queued', state: 'accepted' } }
        })
      })
    )
    expect(screen.getByText('Queued')).toBeTruthy()

    act(() =>
      $sessions.set({
        s: session([row], {
          batchForQuestion: { q1: 'b1' },
          batches: { b1: { ...batch, native_status: 'started', state: 'accepted' } }
        })
      })
    )
    expect(screen.getByText('Sent')).toBeTruthy()
  })
})
