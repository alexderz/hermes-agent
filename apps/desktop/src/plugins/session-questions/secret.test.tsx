import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, type Mock, vi } from 'vitest'

import type { QuestionRow, QuestionsApi } from './api'
import { QuestionDetail } from './detail'
import {
  $canCapture,
  $detailId,
  $detailSnapshot,
  $focusedSession,
  $sessions,
  bindQuestionsApi,
  disposeQuestionsStore,
  resetQuestionsState
} from './store'

const VALUE = 'hunter2-do-not-leak'
const MULTILINE = 'alpha-secret-line\nbeta-secret-line'
const NORMALIZED = 'alpha-secret-line beta-secret-line'

function echoedError(data: { reason: string }): Error {
  return Object.assign(new Error(`capture failed:\n${MULTILINE}`), {
    data: { detail: NORMALIZED, reason: data.reason }
  })
}

function expectNoEcho(alert: HTMLElement): void {
  const rendered = `${alert.textContent ?? ''}\n${screen.getByTestId('questions-secret').textContent ?? ''}`

  expect(rendered).not.toContain(MULTILINE)
  expect(rendered).not.toContain(NORMALIZED)
  expect(rendered).not.toContain('alpha-secret-line')
  expect(rendered).not.toContain('beta-secret-line')
  expect(rendered).not.toContain('Existing file was not overwritten')
}

async function submitEcho(): Promise<void> {
  fireEvent.click(screen.getByRole('button', { name: 'Enter via native protected prompt' }))
  fireEvent.change(screen.getByLabelText('Value'), { target: { value: MULTILINE } })
  fireEvent.click(screen.getByRole('button', { name: 'Save' }))
  await waitFor(() => expect(screen.getByRole('alert')).toBeTruthy())
}

function secretQuestion(overrides: Partial<QuestionRow> = {}): QuestionRow {
  return {
    choice_explanations: [],
    choices: [],
    created: 0,
    draft: null,
    explanation: '',
    id: 'q-secret',
    idempotency_key: null,
    multi_select: false,
    question: 'Enter the deployment key.',
    recommendation: '',
    safe_receipt: null,
    secret_facts: { name: 'API_KEY' },
    secret_kind: 'secret_env',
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

function mount(row: QuestionRow) {
  $focusedSession.set('s')
  $sessions.set({
    s: { batchForQuestion: {}, batches: {}, inFlight: null, rows: [row], status: 'ready' }
  })
  $detailId.set(row.id)
  $detailSnapshot.set(row)
}

let api: QuestionsApi
let stageReceipt: Mock
let captureSecret: Mock

beforeEach(() => {
  localStorage.clear()
  resetQuestionsState()
  stageReceipt = vi.fn(async (_id: string, receipt: Record<string, unknown>) => ({
    data: { ok: true, question: secretQuestion({ safe_receipt: receipt }) },
    status: 200
  }))
  captureSecret = vi.fn(async () => ({ kind: 'secret_env', name: 'API_KEY', stored_as: 'API_KEY' }))
  api = fakeApi({ captureSecret, stageReceipt })
  bindQuestionsApi(api)
})

afterEach(() => {
  cleanup()
  disposeQuestionsStore()
  vi.clearAllMocks()
})

describe('protected entry', () => {
  it('sends the value only to the native method and stages the safe receipt', async () => {
    const row = secretQuestion()

    mount(row)
    render(<QuestionDetail />)

    expect(screen.getByText('API_KEY')).toBeTruthy()
    fireEvent.click(screen.getByRole('button', { name: 'Enter via native protected prompt' }))

    const input = screen.getByLabelText('Value')

    expect(input.getAttribute('type')).toBe('password')
    expect(input.getAttribute('autoComplete')).toBe('off')

    fireEvent.change(input, { target: { value: VALUE } })
    fireEvent.click(screen.getByRole('button', { name: 'Save' }))

    await waitFor(() => expect(captureSecret).toHaveBeenCalledTimes(1))
    await waitFor(() => expect(stageReceipt).toHaveBeenCalledTimes(1))

    expect(captureSecret.mock.calls[0]).toEqual(['s', 'q-secret', VALUE])

    const receipt = stageReceipt.mock.calls[0][1] as Record<string, unknown>

    expect(receipt).toEqual({ kind: 'secret_env', name: 'API_KEY', stored_as: 'API_KEY' })
    expect(JSON.stringify(receipt)).not.toContain(VALUE)
    expect(JSON.stringify(stageReceipt.mock.calls)).not.toContain(VALUE)
    expect(api.submit).not.toHaveBeenCalled()
    expect(api.saveDraft).not.toHaveBeenCalled()
    expect(localStorage.length).toBe(0)

    expect(screen.queryByDisplayValue(VALUE)).toBeNull()
    expect(screen.getAllByText('Receipt ready').length).toBeGreaterThan(0)
    expect(screen.getByText('Stored as')).toBeTruthy()
  })

  it('cancels without calling either door and leaves the question open', () => {
    const row = secretQuestion()

    mount(row)
    render(<QuestionDetail />)

    fireEvent.click(screen.getByRole('button', { name: 'Enter via native protected prompt' }))
    fireEvent.change(screen.getByLabelText('Value'), { target: { value: VALUE } })
    fireEvent.click(screen.getByRole('button', { name: 'Cancel' }))

    expect(captureSecret).not.toHaveBeenCalled()
    expect(stageReceipt).not.toHaveBeenCalled()
    expect(screen.queryByLabelText('Value')).toBeNull()
    expect($sessions.get().s.rows[0].state).toBe('open')
    expect(localStorage.length).toBe(0)
  })

  it('clears the masked value when the panel unmounts', () => {
    mount(secretQuestion())
    const view = render(<QuestionDetail />)

    fireEvent.click(screen.getByRole('button', { name: 'Enter via native protected prompt' }))

    const input = screen.getByLabelText('Value') as HTMLInputElement

    fireEvent.change(input, { target: { value: VALUE } })
    view.unmount()

    expect(input.value).toBe('')
  })

  it('shows No protected entry here when the method is unavailable', async () => {
    captureSecret = vi.fn(async () => {
      throw Object.assign(new Error(`secret.capture is not available\n${MULTILINE}`), {
        code: -32601,
        data: { detail: NORMALIZED, reason: NORMALIZED }
      })
    })
    bindQuestionsApi({ ...api, captureSecret })

    mount(secretQuestion())
    render(<QuestionDetail />)

    fireEvent.click(screen.getByRole('button', { name: 'Enter via native protected prompt' }))
    fireEvent.change(screen.getByLabelText('Value'), { target: { value: MULTILINE } })
    fireEvent.click(screen.getByRole('button', { name: 'Save' }))

    const alert = await screen.findByRole('alert')

    expect(alert.textContent).toBe('Protected entry is unavailable right now.')
    expectNoEcho(alert)
    expect(screen.getAllByText('No protected entry here').length).toBeGreaterThan(0)
    expect(screen.queryByLabelText('Value')).toBeNull()
    expect(stageReceipt).not.toHaveBeenCalled()
    expect($canCapture.get()).toBe(false)
    expect($sessions.get().s.rows[0].state).toBe('open')
  })

  it('shows an inline error when capture is refused, with the input cleared and the secret absent', async () => {
    stageReceipt = vi.fn(async () => ({ data: { ok: false }, status: 400 }))
    bindQuestionsApi({ ...api, stageReceipt })
    mount(secretQuestion())
    render(<QuestionDetail />)

    fireEvent.click(screen.getByRole('button', { name: 'Enter via native protected prompt' }))
    fireEvent.change(screen.getByLabelText('Value'), { target: { value: VALUE } })
    fireEvent.click(screen.getByRole('button', { name: 'Save' }))

    const alert = await screen.findByRole('alert')

    expect(alert.textContent).toBe('The protected value was not saved.')
    expect(alert.textContent).not.toContain(VALUE)
    expect((screen.getByLabelText('Value') as HTMLInputElement).value).toBe('')
    expect(screen.queryByDisplayValue(VALUE)).toBeNull()
    expect(screen.getByTestId('questions-secret').textContent).not.toContain(VALUE)

    fireEvent.change(screen.getByLabelText('Value'), { target: { value: 'x' } })
    expect(screen.queryByRole('alert')).toBeNull()

    fireEvent.click(screen.getByRole('button', { name: 'Cancel' }))
    expect(screen.queryByRole('alert')).toBeNull()
    expect(screen.queryByLabelText('Value')).toBeNull()
  })

  it('maps a thrown refusal to the fixed message and never paints echoed secret text', async () => {
    captureSecret = vi.fn(async () => {
      throw echoedError({ reason: 'secret_capture_refused' })
    })
    bindQuestionsApi({ ...api, captureSecret })
    mount(secretQuestion())
    render(<QuestionDetail />)

    await submitEcho()

    const alert = await screen.findByRole('alert')

    expect(alert.textContent).toBe('The protected value was not saved.')
    expectNoEcho(alert)
    expect((screen.getByLabelText('Value') as HTMLInputElement).value).toBe('')

    fireEvent.change(screen.getByLabelText('Value'), { target: { value: 'x' } })
    expect(screen.queryByRole('alert')).toBeNull()
  })

  it('maps a thrown cancellation to the fixed message and never paints echoed secret text', async () => {
    captureSecret = vi.fn(async () => {
      throw echoedError({ reason: NORMALIZED })
    })
    bindQuestionsApi({ ...api, captureSecret })
    mount(secretQuestion())
    render(<QuestionDetail />)

    await submitEcho()

    const alert = await screen.findByRole('alert')

    expect(alert.textContent).toBe('The protected entry was cancelled. Nothing was saved.')
    expectNoEcho(alert)
    expect((screen.getByLabelText('Value') as HTMLInputElement).value).toBe('')

    fireEvent.click(screen.getByRole('button', { name: 'Cancel' }))
    expect(screen.queryByRole('alert')).toBeNull()
    expect(screen.queryByLabelText('Value')).toBeNull()
  })

  it('maps a structured unavailable reason to the fixed message and clears the alert on retype', async () => {
    captureSecret = vi.fn(async () => {
      throw echoedError({ reason: 'storage_unavailable' })
    })
    bindQuestionsApi({ ...api, captureSecret })
    mount(secretQuestion())
    render(<QuestionDetail />)

    await submitEcho()

    const alert = await screen.findByRole('alert')

    expect(alert.textContent).toBe('Protected entry is unavailable right now.')
    expectNoEcho(alert)
    expect(screen.queryByLabelText('Value')).toBeNull()
    expect($canCapture.get()).toBe(true)
    expect(screen.queryByDisplayValue(MULTILINE)).toBeNull()
  })

  it('maps a profile_mismatch refusal to the fixed refused message rather than cancelled', async () => {
    captureSecret = vi.fn(async () => {
      throw echoedError({ reason: 'profile_mismatch' })
    })
    bindQuestionsApi({ ...api, captureSecret })
    mount(secretQuestion())
    render(<QuestionDetail />)

    await submitEcho()

    const alert = await screen.findByRole('alert')

    expect(alert.textContent).toBe('The protected value was not saved.')
    expectNoEcho(alert)
    expect((screen.getByLabelText('Value') as HTMLInputElement).value).toBe('')
  })
})
