import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import type { ApiResult, BatchSummary, QuestionPayload, QuestionRow, QuestionsApi } from './api'
import {
  $conflict,
  $draftBusy,
  $focusedSession,
  $includes,
  $localDrafts,
  $notice,
  $press,
  $sessions,
  answerReady,
  batchStatus,
  batchStillOutstanding,
  bindQuestionsApi,
  disposeQuestionsStore,
  draftForRow,
  flushDraft,
  questionStatus,
  refreshSession,
  resetQuestionsState,
  type SessionState,
  stageDraft,
  submitSelected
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
    question: 'What should we do?',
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

function session(rows: QuestionRow[], inFlight: BatchSummary | null = null): SessionState {
  return { batchForQuestion: {}, batches: {}, inFlight, rows, status: 'ready' }
}

function fakeApi(overrides: Partial<QuestionsApi> = {}): QuestionsApi {
  return {
    canCaptureSecret: () => true,
    captureSecret: vi.fn(),
    get: vi.fn(),
    list: vi.fn(async () => ({
      data: { in_flight: null, ok: true, questions: [], session_id: 's' },
      status: 200
    })),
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
  $focusedSession.set('s')
})

afterEach(() => {
  disposeQuestionsStore()
  vi.clearAllMocks()
})

describe('question status words', () => {
  const submittedRow = question({ id: 'q1', state: 'submitted' })

  it('maps every native (status, outcome) pair the pane words', () => {
    expect(batchStatus({ ...baseBatch(), state: 'committed' })).toEqual({ kind: 'waiting' })
    expect(batchStatus({ ...baseBatch(), native_status: 'queued', state: 'accepted' })).toEqual({ kind: 'queued' })
    expect(batchStatus({ ...baseBatch(), native_status: 'started', state: 'accepted' })).toEqual({ kind: 'sent' })
    expect(
      batchStatus({ ...baseBatch(), native_outcome: 'steering', native_status: 'started', state: 'accepted' })
    ).toEqual({ kind: 'steering' })
    expect(batchStatus({ ...baseBatch(), state: 'delivered' })).toEqual({ kind: 'sent' })
    expect(batchStatus({ ...baseBatch(), state: 'unknown' })).toEqual({ kind: 'delivery-unknown' })
    expect(
      batchStatus({ ...baseBatch(), native_outcome: 'interrupted', native_status: 'terminal', state: 'stopped' })
    ).toEqual({ kind: 'stopped', outcome: 'interrupted' })
    expect(batchStatus({ ...baseBatch(), state: 'cancelled' })).toBeNull()
  })

  it('keeps only waiting, queued, unknown, and steering batches outstanding', () => {
    expect(batchStillOutstanding({ ...baseBatch(), state: 'committed' })).toBe(true)
    expect(batchStillOutstanding({ ...baseBatch(), native_status: 'queued', state: 'accepted' })).toBe(true)
    expect(batchStillOutstanding({ ...baseBatch(), state: 'unknown' })).toBe(true)
    expect(
      batchStillOutstanding({ ...baseBatch(), native_outcome: 'steering', native_status: 'started', state: 'accepted' })
    ).toBe(true)
    expect(batchStillOutstanding({ ...baseBatch(), native_status: 'started', state: 'accepted' })).toBe(false)
    expect(batchStillOutstanding({ ...baseBatch(), state: 'delivered' })).toBe(false)
    expect(batchStillOutstanding({ ...baseBatch(), state: 'cancelled' })).toBe(false)
    expect(batchStillOutstanding(null)).toBe(false)
  })

  it('keeps a submitted question submitted across sent, queued, and delivery-unknown', () => {
    expect(questionStatus(submittedRow, null)).toEqual({ kind: 'waiting' })
    expect(
      questionStatus(submittedRow, { ...baseBatch(), native_status: 'queued', state: 'accepted' })
    ).toEqual({ kind: 'queued' })
    expect(questionStatus(submittedRow, { ...baseBatch(), state: 'unknown' })).toEqual({
      kind: 'delivery-unknown'
    })
  })

  it('uses the settlement source on the same record', () => {
    expect(
      questionStatus(question({ id: 'q1', settlement_source: 'chat', state: 'resolved' }), null)
    ).toEqual({ kind: 'resolved', source: 'chat' })
    expect(
      questionStatus(question({ id: 'q1', settlement_source: 'other', state: 'resolved' }), null)
    ).toEqual({ kind: 'resolved', source: 'other' })
    expect(questionStatus(question({ id: 'q1', state: 'withdrawn' }), null)).toEqual({ kind: 'withdrawn' })
  })
})

describe('drafts and Include', () => {
  it('treats whitespace as no answer and a staged answer as ready', () => {
    const row = question({ id: 'q1' })

    expect(answerReady(row, '   ')).toBe(false)
    expect(answerReady(row, 'Postgres')).toBe(true)
    expect(answerReady(question({ id: 'q2', choices: ['A', 'B'], multi_select: true }), '[]')).toBe(false)
    expect(answerReady(question({ id: 'q2', choices: ['A', 'B'], multi_select: true }), '["A"]')).toBe(true)
  })

  it('keeps typed text and says the question list is busy on a busy save', async () => {
    const saveDraft = vi.fn(async () => ({
      data: { error: 'busy', ok: false, question: question({ id: 'q1' }) },
      status: 503
    }))

    bindQuestionsApi(fakeApi({ saveDraft }))
    $sessions.set({ s: session([question({ id: 'q1' })]) })

    stageDraft('q1', 'half typed')
    flushDraft('q1')

    await vi.waitFor(() => expect(saveDraft).toHaveBeenCalledTimes(1))

    expect($draftBusy.get().q1).toBe(true)
    expect($localDrafts.get().q1).toBe('half typed')
    expect($sessions.get().s.rows[0].draft).toBeNull()
  })
})

describe('submit', () => {
  const batch = (state = 'committed'): BatchSummary => ({
    ...baseBatch(),
    id: 'press-1',
    state
  })

  it('sends one press id and one frozen payload for the included subset', async () => {
    const submit = vi.fn(async (_press: string, _ids: string[], _answers: Record<string, string>) => ({
      data: { batch: batch(), created: true, ok: true },
      status: 200
    }))

    const rows = [
      question({ draft: 'Postgres', id: 'q1', question: 'Which DB?' }),
      question({ draft: 'Blue', id: 'q2', question: 'Region?' }),
      question({ id: 'q3', question: 'Free?' })
    ]

    bindQuestionsApi(fakeApi({ submit }))
    $sessions.set({ s: session(rows) })
    $includes.set(new Set(['q1', 'q2']))

    submitSelected()

    await vi.waitFor(() => expect(submit).toHaveBeenCalledTimes(1))

    const [pressId, ids, answers] = submit.mock.calls[0]

    expect(pressId).toMatch(/[0-9a-z-]{8,}/i)
    expect(ids).toEqual(['q1', 'q2'])
    expect(answers).toEqual({ q1: 'Postgres', q2: 'Blue' })
    expect(submit).toHaveBeenCalledTimes(1)

    await vi.waitFor(() => expect($sessions.get().s.rows.map(row => row.id)).toEqual(['q3']))
  })

  it('keeps every draft and allows another press after a known noncommit', async () => {
    const submit = vi.fn(async () => ({
      data: { error: 'nothing_sent' as const, kind: 'refused', ok: false },
      status: 409
    }))

    bindQuestionsApi(fakeApi({ submit }))
    $sessions.set({ s: session([question({ draft: 'A', id: 'q1' })]) })
    $includes.set(new Set(['q1']))

    submitSelected()
    await vi.waitFor(() => expect(submit).toHaveBeenCalledTimes(1))
    await vi.waitFor(() => expect($notice.get()).toBe('nothing-sent'))

    expect($sessions.get().s.rows).toHaveLength(1)
    expect($localDrafts.get().q1).toBeUndefined()
    expect($sessions.get().s.rows[0].draft).toBe('A')
    expect($press.get()).toBeNull()

    submitSelected()
    await vi.waitFor(() => expect(submit).toHaveBeenCalledTimes(2))
  })

  it('refuses an overlap whole and names the settled questions by original wording', async () => {
    const rows = [
      question({ draft: 'Postgres', id: 'q1', question: 'Which DB?' }),
      question({ draft: 'Blue', id: 'q2', question: 'Which region?' })
    ]

    const submit = vi.fn(async () => ({
      data: {
        error: 'admission_conflict' as const,
        kind: 'conflict',
        ok: false,
        settled_question_ids: ['q2']
      },
      status: 409
    }))

    bindQuestionsApi(
      fakeApi({
        list: vi.fn(async () => ({
          data: { in_flight: null, ok: true, questions: rows, session_id: 's' },
          status: 200
        })),
        submit
      })
    )
    await refreshSession('s')
    $includes.set(new Set(['q1', 'q2']))

    submitSelected()
    await vi.waitFor(() => expect(submit).toHaveBeenCalledTimes(1))
    await vi.waitFor(() => expect($conflict.get()).toEqual(['Which region?']))

    expect($sessions.get().s.rows.map(row => row.id)).toEqual(['q1'])
    expect($includes.get().has('q1')).toBe(true)
    expect($includes.get().has('q2')).toBe(false)
    expect($localDrafts.get().q2).toBeUndefined()
  })

  it('does not treat an uncertain press as Nothing sent', async () => {
    const submit = vi.fn(async () => {
      throw new Error('socket closed')
    })

    const list = vi.fn(async () => ({
      data: { in_flight: null, ok: true, questions: [question({ draft: 'A', id: 'q1' })], session_id: 's' },
      status: 200
    }))

    bindQuestionsApi(fakeApi({ list, submit }))
    $sessions.set({ s: session([question({ draft: 'A', id: 'q1' })]) })
    $includes.set(new Set(['q1']))

    submitSelected()
    await vi.waitFor(() => expect($press.get()?.state).toBe('unknown'))

    expect($notice.get()).toBeNull()
    expect($sessions.get().s.rows).toHaveLength(1)
    await vi.waitFor(() => expect(list).toHaveBeenCalledTimes(1))

    submitSelected()
    await Promise.resolve()
    expect(submit).toHaveBeenCalledTimes(1)
  })

  it('takes one list read for not_yet_knowable and keeps the subset blocked', async () => {
    const submit = vi.fn(async () => ({
      data: { error: 'not_yet_knowable' as const, kind: 'pending', ok: false },
      status: 409
    }))

    const list = vi.fn(async () => ({
      data: { in_flight: null, ok: true, questions: [question({ draft: 'A', id: 'q1' })], session_id: 's' },
      status: 200
    }))

    bindQuestionsApi(fakeApi({ list, submit }))
    $sessions.set({ s: session([question({ draft: 'A', id: 'q1' })]) })
    $includes.set(new Set(['q1']))

    submitSelected()
    await vi.waitFor(() => expect($press.get()?.state).toBe('unknown'))
    await vi.waitFor(() => expect(list).toHaveBeenCalledTimes(1))

    expect($press.get()?.questionIds).toEqual(['q1'])

    submitSelected()
    await Promise.resolve()
    expect(submit).toHaveBeenCalledTimes(1)
  })
})

describe('draft generations', () => {
  it('drops the local copy after a save so a later shared draft shows', async () => {
    const shared = question({ draft: 'Other viewer', id: 'q1' })

    const saveDraft = vi.fn(async () => ({
      data: { ok: true, question: question({ draft: 'Mine', id: 'q1' }) },
      status: 200
    }))

    const list = vi.fn(async () => ({
      data: { in_flight: null, ok: true, questions: [shared], session_id: 's' },
      status: 200
    }))

    bindQuestionsApi(fakeApi({ list, saveDraft }))
    $sessions.set({ s: session([question({ id: 'q1' })]) })

    stageDraft('q1', 'Mine')
    flushDraft('q1')

    await vi.waitFor(() => expect(saveDraft).toHaveBeenCalledTimes(1))
    await vi.waitFor(() => expect($localDrafts.get().q1).toBeUndefined())

    await refreshSession('s')

    expect(draftForRow($sessions.get().s.rows[0])).toBe('Other viewer')
  })

  it('ignores a slow save that resolves after a newer edit', async () => {
    const slow = deferred<ApiResult<QuestionPayload>>()

    const saveDraft = vi
      .fn()
      .mockImplementationOnce(() => slow.promise)
      .mockImplementationOnce(async () => ({
        data: { ok: true, question: question({ draft: 'second', id: 'q1' }) },
        status: 200
      }))

    bindQuestionsApi(fakeApi({ saveDraft }))
    $sessions.set({ s: session([question({ id: 'q1' })]) })

    stageDraft('q1', 'first')
    flushDraft('q1')
    await vi.waitFor(() => expect(saveDraft).toHaveBeenCalledTimes(1))

    stageDraft('q1', 'second')
    slow.resolve({ data: { ok: true, question: question({ draft: 'first', id: 'q1' }) }, status: 200 })
    await Promise.resolve()
    await Promise.resolve()

    expect($localDrafts.get().q1).toBe('second')
    expect($sessions.get().s.rows[0].draft).toBeNull()

    flushDraft('q1')
    await vi.waitFor(() => expect(saveDraft).toHaveBeenCalledTimes(2))
    await vi.waitFor(() => expect($localDrafts.get().q1).toBeUndefined())

    expect($sessions.get().s.rows[0].draft).toBe('second')
  })
})

function deferred<T>(): { promise: Promise<T>; resolve: (value: T) => void } {
  const { promise, resolve } = Promise.withResolvers<T>()

  return { promise, resolve }
}

function baseBatch(): BatchSummary {
  return {
    id: 'b',
    native_outcome: '',
    native_status: '',
    question_ids: [],
    refusal: null,
    state: 'committed'
  }
}
