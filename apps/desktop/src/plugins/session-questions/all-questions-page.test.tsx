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
    project_id: '',
    project_name: '',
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
  it('groups by Project (A-Z) -> Session (A-Z), supports collapse, Newest sort, and filter', async () => {
    const groups: SessionQuestionGroup[] = [
      group({
        latest_question_at: 200,
        project_id: 'proj-z',
        project_name: 'Zeta Project',
        questions: [question({ created: 200, id: 'q-z1', question: 'Deploy Z?', session_id: 's-z' })],
        root_session_id: 's-z',
        title: 'Zeta Ops'
      }),
      group({
        latest_question_at: 100,
        project_id: 'proj-a',
        project_name: 'Alpha Project',
        questions: [question({ created: 100, id: 'q-ab1', question: 'Pick Alpha B?', session_id: 's-ab' })],
        root_session_id: 's-ab',
        title: 'Alpha Beta'
      }),
      group({
        latest_question_at: 90,
        project_id: 'proj-a',
        project_name: 'Alpha Project',
        questions: [
          question({ created: 80, id: 'q-aa1', question: 'Pick Alpha A?', session_id: 's-aa' }),
          question({ created: 90, id: 'q-aa2', question: 'Enable Alpha cache?', session_id: 's-aa' })
        ],
        root_session_id: 's-aa',
        title: 'Alpha Admin'
      }),
      group({
        latest_question_at: 300,
        project_id: '',
        project_name: '',
        questions: [question({ created: 300, id: 'q-u1', question: 'Loose ask?', session_id: 's-u' })],
        root_session_id: 's-u',
        title: 'Standalone'
      })
    ]

    const api = fakeApi({
      listAll: vi.fn(async () => ({
        data: { ok: true, sessions: groups, total_open: 5 },
        status: 200
      }))
    })

    bindQuestionsApi(api)
    const onOpenSession = vi.fn()
    const { container } = render(<AllQuestionsPage onOpenSession={onOpenSession} />)

    await waitFor(() => expect(screen.getByText('5 open questions across 4 sessions')).toBeTruthy())

    const projectOrder = () =>
      [...container.querySelectorAll<HTMLElement>('[data-project-group]')].map(el => el.dataset.projectGroup)

    const sessionOrder = () =>
      [...container.querySelectorAll<HTMLElement>('[data-session-group]')].map(el => el.dataset.sessionGroup)

    // Default: Project (A-Z, No project last) -> Session (A-Z).
    expect(projectOrder()).toEqual(['proj-a', 'proj-z', '__no_project__'])
    expect(sessionOrder()).toEqual(['s-aa', 's-ab', 's-z', 's-u'])

    // Project header displays aggregate count (3 for Alpha Project).
    const alphaHeader = container.querySelector('[data-project-toggle="proj-a"]')

    expect(alphaHeader?.textContent).toContain('Alpha Project')
    expect(alphaHeader?.textContent).toContain('3')

    // Collapsing a session hides its questions while keeping its header.
    fireEvent.click(container.querySelector('[data-session-toggle="s-aa"]')!)
    expect(screen.queryByText('Enable Alpha cache?')).toBeNull()
    fireEvent.click(container.querySelector('[data-session-toggle="s-aa"]')!)
    expect(screen.getByText('Enable Alpha cache?')).toBeTruthy()

    // Collapsing a project hides its sessions while keeping the project header + count.
    fireEvent.click(alphaHeader!)
    expect(container.querySelector('[data-session-group="s-aa"]')).toBeNull()
    fireEvent.click(alphaHeader!)
    expect(container.querySelector('[data-session-group="s-aa"]')).toBeTruthy()

    // Newest sort orders projects and sessions by latest open question first.
    fireEvent.click(screen.getByRole('button', { name: 'Newest' }))
    expect(projectOrder()).toEqual(['__no_project__', 'proj-z', 'proj-a'])
    expect(sessionOrder()).toEqual(['s-u', 's-z', 's-ab', 's-aa'])

    // Filter by question text narrows to the matching project and session.
    fireEvent.change(screen.getByPlaceholderText('Filter projects, sessions, or questions…'), {
      target: { value: 'cache' }
    })
    expect(projectOrder()).toEqual(['proj-a'])
    expect(sessionOrder()).toEqual(['s-aa'])
    expect(screen.getByText('Enable Alpha cache?')).toBeTruthy()
    expect(screen.queryByText('Pick Alpha A?')).toBeNull()

    fireEvent.click(screen.getByRole('button', { name: 'Open chat' }))
    expect(onOpenSession).toHaveBeenCalledWith('s-aa')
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
          sessions: [
            group({
              project_id: 'p1',
              project_name: 'Hermes Improvement',
              questions: [row],
              root_session_id: 'other-session',
              title: 'Worker Session'
            })
          ],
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
