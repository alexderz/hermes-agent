/**
 * The pane's only backend door: typed calls through `ctx.rest` (namespaced to
 * `/api/plugins/session-questions`) plus the one viewer-socket RPC the
 * protected capture needs (`secret.capture`). The route contract is the one
 * `plugins/session-questions/dashboard/plugin_api.py` documents; the pane never
 * names another plugin route and never sends a secret value over REST.
 */

import type { PluginRestOptions } from '@hermes/plugin-sdk'

export type RestFn = <T>(path: string, options?: PluginRestOptions) => Promise<T>
export type RequestFn = <T>(method: string, params: Record<string, unknown>) => Promise<T>
export type ProfileGetter = () => null | string | undefined

export interface QuestionRow {
  choice_explanations: string[]
  choices: string[]
  created: number
  draft: null | string
  explanation: string
  id: string
  idempotency_key: null | string
  multi_select: boolean
  question: string
  recommendation: string
  safe_receipt: null | Record<string, unknown>
  secret_facts: Record<string, string>
  secret_kind: '' | 'secret_env' | 'secret_file'
  session_id: string
  settlement_source: null | string
  state: 'open' | 'resolved' | 'submitted' | 'withdrawn'
  updated: number
}

export interface BatchSummary {
  batch_id?: string
  id: string
  native_outcome: string
  native_status: string
  question_ids: string[]
  refusal: null | string
  state: string
}

export interface BatchRow extends BatchSummary {
  admission_id?: null | string
  created?: number
  frozen_text?: string
  payload_digest?: string
  session_id?: string
  updated?: number
}

export interface ListPayload {
  error?: string
  in_flight: BatchSummary | null
  ok: boolean
  questions: QuestionRow[]
  session_id: string
}

export interface OpenCountsPayload {
  counts: Record<string, number>
  error?: string
  ok: boolean
  total_open?: number
}

export interface SessionQuestionGroup {
  archived: boolean
  latest_question_at: number
  open_count: number
  pinned: boolean
  project_id?: string
  project_name?: string
  questions: QuestionRow[]
  root_session_id: string
  session_id: string
  source: string
  title: string
}

export interface ListAllPayload {
  error?: string
  ok: boolean
  sessions: SessionQuestionGroup[]
  total_open: number
}

export interface QuestionPayload {
  error?: string
  ok: boolean
  question: QuestionRow
}

export interface SecretFactsPayload {
  error?: string
  ok: boolean
  question_id: string
  safe_receipt: null | Record<string, unknown>
  secret_facts: Record<string, string>
  secret_kind: '' | 'secret_env' | 'secret_file'
  session_id: string
}

export interface SubmitPayload {
  batch?: BatchRow
  created?: boolean
  error?: string
  kind?: string
  ok: boolean
  reason?: string
  settled_question_ids?: string[]
}

export interface WithdrawPayload {
  changed: boolean
  error?: string
  ok: boolean
  question: QuestionRow
}

/** The receipt `secret.capture` returns: safe facts only, never the value. */
export interface SecretCaptureResult {
  byte_count?: null | number
  bytes?: null | number
  group?: null | string
  kind: string
  mode?: null | string
  name?: null | string
  owner?: null | string
  path?: null | string
  saved_to?: null | string
  stored_as?: null | string
  warning?: null | string
}

export interface ApiResult<T> {
  data: T
  status: number
}

export interface QuestionsApi {
  canCaptureSecret: () => boolean
  captureSecret: (sessionId: string, questionId: string, value: string) => Promise<SecretCaptureResult>
  get: (questionId: string) => Promise<ApiResult<QuestionPayload>>
  list: (sessionId: string) => Promise<ApiResult<ListPayload>>
  listAll?: () => Promise<ApiResult<ListAllPayload>>
  openCounts?: () => Promise<ApiResult<OpenCountsPayload>>
  saveDraft: (questionId: string, draft: null | string) => Promise<ApiResult<QuestionPayload>>
  secretFacts: (questionId: string) => Promise<ApiResult<SecretFactsPayload>>
  stageReceipt: (questionId: string, receipt: Record<string, unknown>) => Promise<ApiResult<QuestionPayload>>
  submit: (pressId: string, questionIds: string[], answers: Record<string, string>) => Promise<ApiResult<SubmitPayload>>
  withdraw: (questionId: string) => Promise<ApiResult<WithdrawPayload>>
}

interface ErrorEnvelope {
  body: null | Record<string, unknown>
  status: number
}

/** The `"<status>: <json>"` tail a route refusal carries. The desktop bridge
 *  rethrows it as `Error: Error invoking remote method 'hermes:api': Error: 409:
 *  {...}`, so the envelope is matched at the start or directly after `Error:`,
 *  never on an incidental number inside prose — otherwise every refusal
 *  (conflict, nothing sent, unavailable) reads as an unknown outcome in the
 *  real app. */
const REFUSAL_TAIL = /(?:^|Error:\s+)([1-5]\d{2}):\s*([\s\S]*)$/

function errorEnvelope(error: unknown): ErrorEnvelope | null {
  if (!error || typeof error !== 'object') {
    return null
  }

  const statusCode = 'statusCode' in error ? error.statusCode : undefined
  const message = error instanceof Error ? error.message : ''
  const match = REFUSAL_TAIL.exec(message)
  const status = typeof statusCode === 'number' ? statusCode : match ? Number(match[1]) : 0

  if (!status) {
    return null
  }

  const raw = match ? match[2] : ''

  try {
    const parsed = JSON.parse(raw)

    return parsed && typeof parsed === 'object' && !Array.isArray(parsed)
      ? { body: parsed as Record<string, unknown>, status }
      : { body: null, status }
  } catch {
    return { body: null, status }
  }
}

async function call<T>(rest: RestFn, path: string, options?: PluginRestOptions): Promise<ApiResult<T>> {
  try {
    return { data: await rest<T>(path, options), status: 200 }
  } catch (error) {
    const envelope = errorEnvelope(error)

    if (envelope) {
      return { data: (envelope.body ?? {}) as T, status: envelope.status }
    }

    throw error
  }
}

const encode = (value: string) => encodeURIComponent(value)

/** Project a `secret.capture` result to exactly the receipt keys the route
 *  accepts for this question's kind. Unknown, null, and cross-kind keys are
 *  dropped, and `value` is never in the result to begin with. */
export function projectSafeReceipt(
  kind: '' | 'secret_env' | 'secret_file',
  facts: Record<string, string>,
  result: SecretCaptureResult
): Record<string, unknown> {
  if (kind === 'secret_env') {
    const name = facts.name

    if (!name) {
      return {}
    }

    const receipt: Record<string, unknown> = { kind: 'secret_env', name }

    if (typeof result.stored_as === 'string' && result.stored_as === name) {
      receipt.stored_as = result.stored_as
    }

    return receipt
  }

  if (kind === 'secret_file') {
    const path = facts.path

    if (!path) {
      return {}
    }

    const receipt: Record<string, unknown> = { kind: 'secret_file', path }

    if (typeof result.saved_to === 'string' && result.saved_to === path) {
      receipt.saved_to = result.saved_to
    }

    for (const field of ['mode', 'owner', 'group'] as const) {
      const value = facts[field]

      if (value) {
        receipt[field] = value
      }
    }

    for (const field of ['bytes', 'byte_count'] as const) {
      const value = result[field]

      if (typeof value === 'number' && Number.isInteger(value) && value >= 0) {
        receipt[field] = value
      }
    }

    return receipt
  }

  return {}
}

function explicitProfile(getProfile?: ProfileGetter): string | undefined {
  const profile = (getProfile?.() ?? '').trim()

  return profile || undefined
}

export function createApi(rest: RestFn, request?: RequestFn, getProfile?: ProfileGetter): QuestionsApi {
  return {
    canCaptureSecret: () => typeof request === 'function',
    captureSecret: async (sessionId, questionId, value) => {
      if (!request) {
        // Code only. The store classifies method-not-found from this number and never reads the message.
        throw Object.assign(new Error('secret.capture is not available'), { code: -32601 })
      }

      const profile = explicitProfile(getProfile)

      return request<SecretCaptureResult>('secret.capture', {
        question_id: questionId,
        session_id: sessionId,
        value,
        ...(profile ? { profile } : {})
      })
    },
    get: questionId =>
      call<QuestionPayload>(rest, `/questions/${encode(questionId)}/get`, { method: 'POST', body: {} }),
    list: sessionId => call<ListPayload>(rest, '/questions/list', { method: 'POST', body: { session_id: sessionId } }),
    listAll: () => call<ListAllPayload>(rest, '/questions/list-all', { method: 'POST', body: {} }),
    openCounts: () => call<OpenCountsPayload>(rest, '/questions/open-counts', { method: 'POST', body: {} }),
    saveDraft: (questionId, draft) =>
      call<QuestionPayload>(rest, `/questions/${encode(questionId)}/draft`, {
        method: 'PUT',
        body: { draft }
      }),
    secretFacts: questionId =>
      call<SecretFactsPayload>(rest, `/questions/${encode(questionId)}/secret-facts`, {
        method: 'POST',
        body: {}
      }),
    stageReceipt: (questionId, receipt) =>
      call<QuestionPayload>(rest, `/questions/${encode(questionId)}/secret-receipt`, {
        method: 'POST',
        body: { receipt }
      }),
    submit: (pressId, questionIds, answers) =>
      call<SubmitPayload>(rest, '/batches/submit', {
        method: 'POST',
        body: { press_id: pressId, question_ids: questionIds, answers }
      }),
    withdraw: questionId =>
      call<WithdrawPayload>(rest, `/questions/${encode(questionId)}/withdraw`, {
        method: 'POST',
        body: {}
      })
  }
}
