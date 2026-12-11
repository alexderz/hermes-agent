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

  it('supports Send & Next across sessions, Send & Stay on the last question, and Send & Open', async () => {
    const first = question({
      choices: ['Postgres', 'SQLite'],
      created: 100,
      id: 'q-first',
      question: 'Which store for Worker?',
      session_id: 'session-a'
    })

    const second = question({
      choices: ['Yes', 'No'],
      created: 200,
      id: 'q-second',
      question: 'Ship tonight?',
      session_id: 'session-b'
    })

    const rowsById: Record<string, QuestionRow> = { 'q-first': first, 'q-second': second }

    const submit = vi.fn(async (_pressId: string, questionIds: string[]) => ({
      data: {
        batch: {
          id: `b-${questionIds[0]}`,
          native_outcome: '',
          native_status: 'started',
          question_ids: questionIds,
          refusal: null,
          state: 'accepted'
        },
        created: true,
        ok: true
      },
      status: 200
    }))

    const saveDraft = vi.fn(async (id: string, draft: null | string) => ({
      data: { ok: true, question: { ...rowsById[id], draft } },
      status: 200
    }))

    const api = fakeApi({
      get: vi.fn(async (id: string) => ({ data: { ok: true, question: rowsById[id] }, status: 200 })),
      listAll: vi.fn(async () => ({
        data: {
          ok: true,
          sessions: [
            group({
              project_id: 'p1',
              project_name: 'Alpha Project',
              questions: [first],
              root_session_id: 'session-a',
              title: 'Alpha Session'
            }),
            group({
              project_id: 'p2',
              project_name: 'Beta Project',
              questions: [second],
              root_session_id: 'session-b',
              title: 'Beta Session'
            })
          ],
          total_open: 2
        },
        status: 200
      })),
      saveDraft,
      submit
    })

    $focusedSession.set('focused-session')
    bindQuestionsApi(api)
    const onOpenSession = vi.fn()

    render(<AllQuestionsPage onOpenSession={onOpenSession} />)

    await waitFor(() => expect(screen.getByText('Which store for Worker?')).toBeTruthy())
    fireEvent.click(screen.getByText('Which store for Worker?'))

    await waitFor(() => expect(screen.getByTestId('all-questions-detail')).toBeTruthy())
    fireEvent.click(screen.getByLabelText(/Postgres/))

    // Send & Next submits q-first and immediately advances to q-second in Beta Session.
    fireEvent.click(screen.getByRole('button', { name: 'Send & Next' }))

    await waitFor(() => expect(submit).toHaveBeenCalledTimes(1))
    expect(submit.mock.calls[0]?.slice(1)).toEqual([['q-first'], { 'q-first': 'Postgres' }])
    expect(onOpenSession).not.toHaveBeenCalled()
    await waitFor(() => expect(screen.getByRole('heading', { name: 'Ship tonight?' })).toBeTruthy())

    // On the last open question, both Send & Stay and Send & Open are shown.
    expect(screen.getByRole('button', { name: 'Send & Stay' })).toBeTruthy()
    fireEvent.click(screen.getByLabelText(/Yes/))
    fireEvent.click(screen.getByRole('button', { name: 'Send & Open' }))

    await waitFor(() => expect(submit).toHaveBeenCalledTimes(2))
    expect(submit.mock.calls[1]?.slice(1)).toEqual([['q-second'], { 'q-second': 'Yes' }])
    await waitFor(() => expect(onOpenSession).toHaveBeenCalledWith('session-b'))
    await waitFor(() => expect(screen.getByText('No open questions')).toBeTruthy())
  })

  it('stays on All Questions when clicking Send & Stay on the last open question', async () => {
    const row = question({
      choices: ['Postgres', 'SQLite'],
      created: 100,
      id: 'q-last',
      question: 'Final question?',
      session_id: 'other-session'
    })

    const submit = vi.fn(async () => ({
      data: {
        batch: {
          id: 'b-last',
          native_outcome: '',
          native_status: 'started',
          question_ids: ['q-last'],
          refusal: null,
          state: 'accepted'
        },
        created: true,
        ok: true
      },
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
      saveDraft: vi.fn(async (_id: string, draft: null | string) => ({
        data: { ok: true, question: { ...row, draft } },
        status: 200
      })),
      submit
    })

    bindQuestionsApi(api)
    const onOpenSession = vi.fn()

    render(<AllQuestionsPage onOpenSession={onOpenSession} />)

    await waitFor(() => expect(screen.getByText('Final question?')).toBeTruthy())
    fireEvent.click(screen.getByText('Final question?'))
    await waitFor(() => expect(screen.getByTestId('all-questions-detail')).toBeTruthy())

    fireEvent.click(screen.getByLabelText(/SQLite/))
    fireEvent.click(screen.getByRole('button', { name: 'Send & Stay' }))

    await waitFor(() => expect(submit).toHaveBeenCalledTimes(1))
    expect(onOpenSession).not.toHaveBeenCalled()
    await waitFor(() => expect(screen.getByText('No open questions')).toBeTruthy())
  })

  it('keeps an open detail when a refresh drops the question from the list', async () => {
    const row = question({ id: 'q-hold', question: 'Hold this open?' })
    const listAll = vi
      .fn()
      .mockResolvedValueOnce({
        data: {
          ok: true,
          sessions: [group({ questions: [row], root_session_id: 's1', title: 'Held' })],
          total_open: 1
        },
        status: 200
      })
      .mockResolvedValueOnce({ data: { ok: true, sessions: [], total_open: 0 }, status: 200 })

    bindQuestionsApi(fakeApi({ get: vi.fn(async () => ({ data: { ok: true, question: row }, status: 200 })), listAll }))
    render(<AllQuestionsPage />)

    await waitFor(() => expect(screen.getByText('Hold this open?')).toBeTruthy())
    fireEvent.click(screen.getByText('Hold this open?'))
    await waitFor(() => expect(screen.getByTestId('all-questions-detail')).toBeTruthy())

    fireEvent.click(screen.getByRole('button', { name: 'Refresh' }))

    await waitFor(() => expect(listAll).toHaveBeenCalledTimes(2))
    expect(screen.getByTestId('all-questions-detail')).toBeTruthy()
    expect(screen.queryByText('No open questions')).toBeNull()
  })

  it('keeps a pinned detail when a refresh errors with an empty list', async () => {
    const row = question({ id: 'q-hold', question: 'Hold this open?' })
    const listAll = vi
      .fn()
      .mockResolvedValueOnce({
        data: {
          ok: true,
          sessions: [group({ questions: [row], root_session_id: 's1', title: 'Held' })],
          total_open: 1
        },
        status: 200
      })
      .mockResolvedValueOnce({ data: { ok: true, sessions: [], total_open: 0 }, status: 200 })
      .mockResolvedValueOnce({ data: { ok: false }, status: 500 })

    bindQuestionsApi(fakeApi({ get: vi.fn(async () => ({ data: { ok: true, question: row }, status: 200 })), listAll }))
    render(<AllQuestionsPage />)

    await waitFor(() => expect(screen.getByText('Hold this open?')).toBeTruthy())
    fireEvent.click(screen.getByText('Hold this open?'))
    await waitFor(() => expect(screen.getByTestId('all-questions-detail')).toBeTruthy())

    fireEvent.click(screen.getByRole('button', { name: 'Refresh' }))
    await waitFor(() => expect(listAll).toHaveBeenCalledTimes(2))

    fireEvent.click(screen.getByRole('button', { name: 'Refresh' }))
    await waitFor(() => expect(listAll).toHaveBeenCalledTimes(3))

    expect(screen.getByTestId('all-questions-detail')).toBeTruthy()
    expect(screen.getByRole('heading', { name: 'Hold this open?' })).toBeTruthy()
    expect(screen.queryByTestId('all-questions-error')).toBeNull()
  })

  it('does not Send & Next to an unrelated question when the open one left the list', async () => {
    const held = question({
      choices: ['Keep', 'Drop'],
      id: 'q-hold',
      question: 'Hold this open?',
      session_id: 's1'
    })
    const other = question({
      choices: ['Yes', 'No'],
      id: 'q-other',
      question: 'Unrelated ask?',
      session_id: 's2'
    })
    const rowsById: Record<string, QuestionRow> = { 'q-hold': held, 'q-other': other }
    const listAll = vi
      .fn()
      .mockResolvedValueOnce({
        data: {
          ok: true,
          sessions: [
            group({ questions: [held], root_session_id: 's1', title: 'Held' }),
            group({ questions: [other], root_session_id: 's2', title: 'Other' })
          ],
          total_open: 2
        },
        status: 200
      })
      .mockResolvedValueOnce({
        data: {
          ok: true,
          sessions: [group({ questions: [other], root_session_id: 's2', title: 'Other' })],
          total_open: 1
        },
        status: 200
      })

    const submit = vi.fn(async () => ({
      data: {
        batch: {
          id: 'b-hold',
          native_outcome: '',
          native_status: 'started',
          question_ids: ['q-hold'],
          refusal: null,
          state: 'accepted'
        },
        created: true,
        ok: true
      },
      status: 200
    }))

    bindQuestionsApi(
      fakeApi({
        get: vi.fn(async (id: string) => ({ data: { ok: true, question: rowsById[id] }, status: 200 })),
        listAll,
        saveDraft: vi.fn(async (id: string, draft: null | string) => ({
          data: { ok: true, question: { ...rowsById[id], draft } },
          status: 200
        })),
        submit
      })
    )
    render(<AllQuestionsPage />)

    await waitFor(() => expect(screen.getByText('Hold this open?')).toBeTruthy())
    fireEvent.click(screen.getByText('Hold this open?'))
    await waitFor(() => expect(screen.getByTestId('all-questions-detail')).toBeTruthy())
    fireEvent.click(screen.getByLabelText(/Keep/))

    fireEvent.click(screen.getByRole('button', { name: 'Refresh' }))
    await waitFor(() => expect(listAll).toHaveBeenCalledTimes(2))

    expect(screen.queryByRole('button', { name: 'Send & Next' })).toBeNull()
    expect(screen.getByRole('button', { name: 'Send & Stay' })).toBeTruthy()

    fireEvent.click(screen.getByRole('button', { name: 'Send & Stay' }))
    await waitFor(() => expect(submit).toHaveBeenCalledTimes(1))
    await waitFor(() => expect(screen.queryByTestId('all-questions-detail')).toBeNull())
    expect(screen.queryByRole('heading', { name: 'Unrelated ask?' })).toBeNull()
  })
})
