import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { AllQuestionsPage } from './all-questions-page'
import type { QuestionRow, QuestionsApi, SessionQuestionGroup } from './api'
import { $focusedSession, bindQuestionsApi, disposeQuestionsStore, resetQuestionsState } from './store'

function question(overrides: Partial<QuestionRow> & { id: string }): QuestionRow {
  return {
    choice_explanations: [],
    choices: [],
    created: 0,
    draft: null,
    explanation: '',
    idempotency_key: null,
    multi_select: false,
    question: 'Which option?',
    recommendation: '',
    safe_receipt: null,
    secret_facts: {},
    secret_kind: '',
    session_id: 's1',
    settlement_source: null,
    state: 'open',
    updated: 0,
    ...overrides
  }
}

function group(
  overrides: Partial<SessionQuestionGroup> & { questions: QuestionRow[]; root_session_id: string }
): SessionQuestionGroup {
  return {
    archived: false,
    latest_question_at: Math.max(...overrides.questions.map(q => q.created), 0),
    open_count: overrides.questions.length,
    pinned: false,
    session_id: overrides.root_session_id,
    source: 'local',
    title: '',
    ...overrides
  }
}

function fakeApi(overrides: Partial<QuestionsApi> = {}): QuestionsApi {
  return {
    canCaptureSecret: () => true,
    captureSecret: vi.fn(),
    get: vi.fn(),
    list: vi.fn(),
    listAll: vi.fn(),
    openCounts: vi.fn(),
    saveDraft: vi.fn(),
    secretFacts: vi.fn(),
    stageReceipt: vi.fn(),
    submit: vi.fn(),
    withdraw: vi.fn(),
    ...overrides
  } as QuestionsApi
}

beforeEach(() => {
  resetQuestionsState()
})

afterEach(() => {
  cleanup()
  disposeQuestionsStore()
  vi.clearAllMocks()
})

describe('AllQuestionsPage', () => {
  it('groups questions by session, sorts by Session/Newest/Most open, and filters', async () => {
    const groups: SessionQuestionGroup[] = [
      group({
        latest_question_at: 200,
        questions: [question({ created: 200, id: 'q-z1', question: 'Deploy Z?', session_id: 's-z' })],
        root_session_id: 's-z',
        title: 'Zeta Ops'
      }),
      group({
        latest_question_at: 100,
        questions: [
          question({ created: 90, id: 'q-a1', question: 'Pick Alpha DB?', session_id: 's-a' }),
          question({ created: 100, id: 'q-a2', question: 'Enable Alpha cache?', session_id: 's-a' })
        ],
        root_session_id: 's-a',
        title: 'Alpha Build'
      }),
      group({
        latest_question_at: 300,
        questions: [question({ created: 300, id: 'q-u1', question: 'Untitled ask?', session_id: 's-u' })],
        root_session_id: 's-u',
        title: ''
      })
    ]

    const api = fakeApi({
      listAll: vi.fn(async () => ({
        data: { ok: true, sessions: groups, total_open: 4 },
        status: 200
      }))
    })

    bindQuestionsApi(api)
    const onOpenSession = vi.fn()
    const { container } = render(<AllQuestionsPage onOpenSession={onOpenSession} />)

    await waitFor(() => expect(screen.getByText('4 open questions across 3 sessions')).toBeTruthy())

    const sectionOrder = () =>
      [...container.querySelectorAll<HTMLElement>('[data-session-group]')].map(el => el.dataset.sessionGroup)

    // Default: sorted by session title (titled A-Z first, untitled last).
    expect(sectionOrder()).toEqual(['s-a', 's-z', 's-u'])

    fireEvent.click(screen.getByRole('button', { name: 'Newest' }))
    expect(sectionOrder()).toEqual(['s-u', 's-z', 's-a'])

    fireEvent.click(screen.getByRole('button', { name: 'Most open' }))
    expect(sectionOrder()).toEqual(['s-a', 's-z', 's-u'])

    // Filter by question text.
    fireEvent.change(screen.getByPlaceholderText('Filter sessions or questions…'), { target: { value: 'cache' } })
    expect(sectionOrder()).toEqual(['s-a'])
    expect(screen.getByText('Enable Alpha cache?')).toBeTruthy()
    expect(screen.queryByText('Pick Alpha DB?')).toBeNull()

    fireEvent.click(screen.getByRole('button', { name: 'Open chat' }))
    expect(onOpenSession).toHaveBeenCalledWith('s-a')
  })

  it('opens a question from a non-focused session inline and submits its answer', async () => {
    const row = question({
      choices: ['Postgres', 'SQLite'],
      created: 100,
      id: 'q-other',
      question: 'Which store for Worker?',
      session_id: 'other-session'
    })

    const submit = vi.fn(async () => ({
      data: {
        batch: {
          id: 'b-1',
          native_outcome: '',
          native_status: 'started',
          question_ids: ['q-other'],
          refusal: null,
          state: 'accepted'
        },
        created: true,
        ok: true
      },
      status: 200
    }))

    const saveDraft = vi.fn(async (_id: string, draft: null | string) => ({
      data: { ok: true, question: { ...row, draft } },
      status: 200
    }))

    const api = fakeApi({
      get: vi.fn(async () => ({ data: { ok: true, question: row }, status: 200 })),
      listAll: vi.fn(async () => ({
        data: {
          ok: true,
          sessions: [group({ questions: [row], root_session_id: 'other-session', title: 'Worker Session' })],
          total_open: 1
        },
        status: 200
      })),
      saveDraft,
      submit
    })

    // Focused chat is a different session than the question we answer on /questions.
    $focusedSession.set('focused-session')
    bindQuestionsApi(api)

    render(<AllQuestionsPage />)

    await waitFor(() => expect(screen.getByText('Which store for Worker?')).toBeTruthy())
    fireEvent.click(screen.getByText('Which store for Worker?'))

    await waitFor(() => expect(screen.getByTestId('all-questions-detail')).toBeTruthy())
    fireEvent.click(screen.getByLabelText(/Postgres/))
    fireEvent.click(screen.getByRole('button', { name: 'Save & Send' }))

    await waitFor(() => expect(submit).toHaveBeenCalledTimes(1))
    expect(submit.mock.calls[0]?.slice(1)).toEqual([['q-other'], { 'q-other': 'Postgres' }])
    await waitFor(() => expect(screen.getByText('No open questions')).toBeTruthy())
  })
})
