/**
 * This window's Questions state. The store after a route read is the source of
 * truth for open questions, drafts, receipts, and batch receipts; Include
 * marks, the open detail, the conflict notice, and the press memory are window
 * memory that dies on reload. Nothing here polls: a read happens on focus, on
 * a scoped session event, on an explicit retry, and once for an uncertain press.
 *
 * Secret values never enter this module's state. `captureSecret` passes the
 * caller's value straight to the native RPC and stores only the projected safe
 * receipt. A failure is a closed status code. Exception text, including a
 * gateway `detail`, is never read into a return value or any atom.
 */

import { randomUuid } from '@hermes/plugin-sdk'
import { atom } from 'nanostores'

import {
  type ApiResult,
  type BatchSummary,
  projectSafeReceipt,
  type QuestionRow,
  type QuestionsApi,
  type SecretCaptureResult,
  type SessionQuestionGroup,
  type SubmitPayload
} from './api'

export const RECOMMENDED_LABEL = '(Recommended)'

export type StatusView =
  | {
      kind:
        | 'delivery-unknown'
        | 'needs-entry'
        | 'no-entry'
        | 'nothing-sent'
        | 'open'
        | 'queued'
        | 'receipt'
        | 'sending'
        | 'sent'
        | 'staged'
        | 'steering'
        | 'waiting'
        | 'withdrawn'
    }
  | { kind: 'resolved'; source?: string }
  | { kind: 'stopped'; outcome: string }

export interface SessionState {
  batchForQuestion: Record<string, string>
  batches: Record<string, BatchSummary>
  inFlight: BatchSummary | null
  rows: QuestionRow[]
  status: 'error' | 'idle' | 'loading' | 'ready'
}

export interface PressState {
  id: string
  questionIds: string[]
  state: 'sending' | 'unknown'
}

export interface Stage {
  other: string
  selected: string[]
}

const emptySession = (): SessionState => ({
  batchForQuestion: {},
  batches: {},
  inFlight: null,
  rows: [],
  status: 'idle'
})

export const $allQuestions = atom<SessionQuestionGroup[]>([])
export const $allQuestionsStatus = atom<'error' | 'idle' | 'loading' | 'ready'>('idle')
export const $canCapture = atom<boolean>(false)
export const $conflict = atom<null | string[]>(null)
export const $detailId = atom<null | string>(null)
export const $detailSnapshot = atom<null | QuestionRow>(null)
export const $detailStatus = atom<'error' | 'idle' | 'loading' | 'ready'>('idle')
export const $draftBusy = atom<Record<string, boolean>>({})
export const $focusedSession = atom<null | string>(null)
export const $focusRow = atom<null | string>(null)
export const $includes = atom<ReadonlySet<string>>(new Set())
export const $localDrafts = atom<Record<string, string>>({})
export const $notice = atom<'nothing-sent' | 'unavailable' | null>(null)
export const $openCounts = atom<Record<string, number>>({})
export const $press = atom<null | PressState>(null)
export const $sessions = atom<Record<string, SessionState>>({})
export const $totalOpenCount = atom<number>(0)
const $knownWordings = atom<Record<string, string>>({})

let api: null | QuestionsApi = null
const draftTimers = new Map<string, ReturnType<typeof setTimeout>>()
const draftGen = new Map<string, number>()
const loadTokens: Record<string, number> = {}
let allQuestionsToken = 0
let detailToken = 0
let detailOpenSeq = 0
let openCountsToken = 0
let storeEpoch = 0

export function bindQuestionsApi(next: QuestionsApi): void {
  api = next
  $canCapture.set(next.canCaptureSecret())
}

function requireApi(): QuestionsApi {
  if (!api) {
    throw new Error('Questions API is not bound')
  }

  return api
}

function patchSession(sessionId: string, update: (state: SessionState) => SessionState): void {
  if (!api) {
    return
  }

  const current = $sessions.get()
  const state = current[sessionId] ?? emptySession()

  $sessions.set({ ...current, [sessionId]: update(state) })
}

function rememberWordings(rows: readonly QuestionRow[]): void {
  if (rows.length === 0) {
    return
  }

  const current = $knownWordings.get()
  const next = { ...current }

  for (const row of rows) {
    next[row.id] = row.question
  }

  $knownWordings.set(next)
}

function setSnapshot(row: QuestionRow): void {
  rememberWordings([row])
  $detailSnapshot.set(row)
}

function mergeQuestion(row: QuestionRow): void {
  if (!api) {
    return
  }

  rememberWordings([row])
  patchSession(row.session_id, state => ({
    ...state,
    rows:
      row.state === 'open'
        ? state.rows.some(existing => existing.id === row.id)
          ? state.rows.map(existing => (existing.id === row.id ? row : existing))
          : [...state.rows, row]
        : state.rows.filter(existing => existing.id !== row.id)
  }))
  syncOpenCount(row.session_id, $sessions.get()[row.session_id]?.rows.length ?? 0)
  syncAllQuestionsRow(row)

  if ($detailSnapshot.get()?.id === row.id) {
    $detailSnapshot.set(row)
  }

  if (row.state !== 'open') {
    const includes = new Set($includes.get())

    includes.delete(row.id)
    $includes.set(includes)
  }
}

function syncAllQuestionsRow(row: QuestionRow): void {
  const groups = $allQuestions.get()

  if (groups.length === 0) {
    return
  }

  let changed = false
  const next: SessionQuestionGroup[] = []

  for (const group of groups) {
    const exists = group.questions.some(candidate => candidate.id === row.id)

    if (!exists) {
      next.push(group)

      continue
    }

    changed = true

    const questions =
      row.state === 'open'
        ? group.questions.map(candidate => (candidate.id === row.id ? row : candidate))
        : group.questions.filter(candidate => candidate.id !== row.id)

    if (questions.length > 0) {
      next.push({ ...group, open_count: questions.length, questions })
    }
  }

  if (changed) {
    $allQuestions.set(next)
  }
}

function removeRows(ids: readonly string[]): void {
  const gone = new Set(ids)

  patchAllSessions(state => ({ ...state, rows: state.rows.filter(row => !gone.has(row.id)) }))

  for (const [sessionId, state] of Object.entries($sessions.get())) {
    syncOpenCount(sessionId, state.rows.length)
  }

  const groups = $allQuestions.get()

  if (groups.length > 0) {
    const nextGroups = groups
      .map(group => {
        const questions = group.questions.filter(row => !gone.has(row.id))

        return questions.length > 0 ? { ...group, open_count: questions.length, questions } : null
      })
      .filter((group): group is SessionQuestionGroup => group !== null)

    $allQuestions.set(nextGroups)
  }

  const includes = new Set($includes.get())

  ids.forEach(id => includes.delete(id))
  $includes.set(includes)
}

function patchAllSessions(update: (state: SessionState) => SessionState): void {
  const current = $sessions.get()
  const next: Record<string, SessionState> = {}

  for (const [sessionId, state] of Object.entries(current)) {
    next[sessionId] = update(state)
  }

  $sessions.set(next)
}

function rememberBatch(batch: BatchSummary): void {
  patchAllSessions(state => {
    const batches = { ...state.batches, [batch.id]: batch }
    const batchForQuestion = { ...state.batchForQuestion }

    for (const questionId of batch.question_ids) {
      batchForQuestion[questionId] = batch.id
    }

    const inFlight =
      batch.state === 'committed' || batch.state === 'accepted' || batch.state === 'unknown'
        ? batch
        : state.inFlight?.id === batch.id
          ? null
          : state.inFlight

    return { ...state, batchForQuestion, batches, inFlight }
  })
}

export function sessionState(sessionId: null | string): SessionState | undefined {
  return sessionId ? $sessions.get()[sessionId] : undefined
}

export function focusedState(): SessionState | undefined {
  return sessionState($focusedSession.get())
}

export function rowFor(questionId: string): QuestionRow | null {
  for (const state of Object.values($sessions.get())) {
    const row = state.rows.find(candidate => candidate.id === questionId)

    if (row) {
      return row
    }
  }

  const snapshot = $detailSnapshot.get()

  return snapshot?.id === questionId ? snapshot : null
}

export function bareChoice(choice: string): string {
  return choice.endsWith(RECOMMENDED_LABEL)
    ? choice.slice(0, -RECOMMENDED_LABEL.length).trim()
    : choice
}

function parseMulti(draft: string): null | string[] {
  try {
    const parsed = JSON.parse(draft)

    return Array.isArray(parsed) && parsed.every(value => typeof value === 'string') ? parsed : null
  } catch {
    return null
  }
}

/** Split a stored draft back into the controls the detail shows: the selected
 *  bare choices and the Other/free-text remainder. A multi-select draft is the
 *  JSON array the clarify card also writes; anything else is text. */
export function readStage(row: QuestionRow, draft: string): Stage {
  if (row.choices.length === 0) {
    return { other: draft, selected: [] }
  }

  const bare = row.choices.map(bareChoice)
  const bareDraft = bareChoice(draft)

  if (!row.multi_select) {
    return bare.includes(bareDraft)
      ? { other: '', selected: [bareDraft] }
      : { other: draft, selected: [] }
  }

  const values = parseMulti(draft)

  if (!values) {
    return { other: draft, selected: [] }
  }

  const normalized = values.map(bareChoice)
  const selected = normalized.filter(value => bare.includes(value))
  const other = normalized.filter(value => !bare.includes(value)).join(', ')

  return { other, selected }
}

export function draftForRow(row: QuestionRow): string {
  return $localDrafts.get()[row.id] ?? row.draft ?? ''
}

export function answerReady(row: QuestionRow, draft = draftForRow(row)): boolean {
  if (row.secret_kind) {
    return Boolean(row.safe_receipt)
  }

  const stage = readStage(row, draft)

  return stage.selected.length > 0 || stage.other.trim().length > 0
}

export function answerForRow(row: QuestionRow): null | string {
  if (row.secret_kind) {
    return null
  }

  const draft = draftForRow(row)
  const stage = readStage(row, draft)

  if (row.choices.length > 0 && row.multi_select) {
    const combined = [...stage.selected.map(bareChoice), ...(stage.other.trim() ? [stage.other.trim()] : [])]

    return combined.length > 0 ? JSON.stringify(combined) : null
  }

  if (row.choices.length > 0) {
    return stage.selected.length > 0 ? bareChoice(stage.selected[0]) : stage.other.trim() || null
  }

  return draft.trim() || null
}

export function formatDraft(row: QuestionRow, draft = draftForRow(row)): string {
  if (!row.choices.length || !row.multi_select) {
    const stage = readStage(row, draft)

    return stage.selected.length > 0 ? bareChoice(stage.selected[0]) : draft
  }

  const stage = readStage(row, draft)

  return [...stage.selected.map(bareChoice), ...(stage.other.trim() ? [stage.other.trim()] : [])].join(', ')
}

/** The stored draft text for a staged control state. Multi-select is the JSON
 *  array the clarify card also writes; single-select is the bare choice. */
export function stageText(row: QuestionRow, stage: Stage): string {
  if (row.choices.length === 0) {
    return stage.other
  }

  if (!row.multi_select) {
    return stage.selected[0] ?? stage.other
  }

  const combined = [...stage.selected.map(bareChoice), ...(stage.other.trim() ? [stage.other.trim()] : [])]

  return combined.length > 0 ? JSON.stringify(combined) : ''
}

export function batchStatus(batch: BatchSummary | null | undefined): null | StatusView {
  if (!batch) {
    return null
  }

  switch (batch.state) {
    case 'accepted':
      if (batch.native_outcome === 'steering') {
        return { kind: 'steering' }
      }

      if (batch.native_status === 'queued') {
        return { kind: 'queued' }
      }

      if (batch.native_status === 'started') {
        return { kind: 'sent' }
      }

      return { kind: 'waiting' }

    case 'cancelled':
      return null

    case 'committed':
      return { kind: 'waiting' }

    case 'delivered':
      return { kind: 'sent' }

    case 'refused':
      return { kind: 'nothing-sent' }

    case 'stopped':
      return { kind: 'stopped', outcome: batch.native_outcome || 'stopped' }

    case 'unknown':
      return { kind: 'delivery-unknown' }

    default:
      return { kind: 'waiting' }
  }
}

/** Whether an in-flight summary still needs the row, badge, or pane. A batch
 *  the native receipt calls `started` (or terminal `completed`) is `Sent`: it
 *  leaves the open list's in-flight line and the openers' presence. */
export function batchStillOutstanding(batch: BatchSummary | null | undefined): boolean {
  const status = batchStatus(batch)

  return Boolean(status && status.kind !== 'sent')
}

export function questionStatus(row: QuestionRow, batch: BatchSummary | null | undefined): StatusView {
  if (row.state === 'resolved') {
    return { kind: 'resolved', source: row.settlement_source ?? undefined }
  }

  if (row.state === 'withdrawn') {
    return { kind: 'withdrawn' }
  }

  if (row.state === 'submitted') {
    return batchStatus(batch) ?? { kind: 'waiting' }
  }

  if (row.secret_kind) {
    if (row.safe_receipt) {
      return { kind: 'receipt' }
    }

    return { kind: $canCapture.get() ? 'needs-entry' : 'no-entry' }
  }

  return row.draft?.trim() ? { kind: 'staged' } : { kind: 'open' }
}

export function statusForRow(row: QuestionRow): StatusView {
  const state = sessionState(row.session_id)
  const batchId = state?.batchForQuestion[row.id]
  const batch = batchId ? state?.batches[batchId] : state?.inFlight

  return questionStatus(row, batch)
}

export function detailRow(): QuestionRow | null {
  const id = $detailId.get()
  const snapshot = $detailSnapshot.get()

  if (!id) {
    return null
  }

  if (snapshot?.id === id) {
    const live = rowFor(id)

    return live ?? snapshot
  }

  return rowFor(id)
}

function clearQuestionTransient(): void {
  $detailId.set(null)
  $detailSnapshot.set(null)
  $detailStatus.set('idle')
  $includes.set(new Set())
  $conflict.set(null)
  $notice.set(null)
  $press.set(null)
}

export function setFocusedSession(
  sessionId: null | string,
  options?: { preserveDetail?: boolean }
): Promise<void> {
  if ($focusedSession.get() === sessionId) {
    // A repeat call still drops Include marks and an open detail unless the
    // caller is preserving them (same-chat rebind, same-turn reopen).
    if (!options?.preserveDetail) {
      clearQuestionTransient()
    }

    return Promise.resolve()
  }

  $focusedSession.set(sessionId)

  if (!options?.preserveDetail) {
    clearQuestionTransient()
  }

  return sessionId ? refreshSession(sessionId) : Promise.resolve()
}

export async function refreshSession(sessionId = $focusedSession.get()): Promise<void> {
  if (!sessionId || !api) {
    return
  }

  const epoch = storeEpoch
  const token = (loadTokens[sessionId] ?? 0) + 1

  loadTokens[sessionId] = token
  patchSession(sessionId, state => ({ ...state, status: state.status === 'ready' ? 'ready' : 'loading' }))

  try {
    const result = await requireApi().list(sessionId)

    if (epoch !== storeEpoch || loadTokens[sessionId] !== token) {
      return
    }

    if (result.status !== 200 || !result.data.ok || !Array.isArray(result.data.questions)) {
      patchSession(sessionId, state => ({ ...state, status: 'error' }))

      return
    }

    const questions = result.data.questions
    const inFlight = result.data.in_flight ?? null

    rememberWordings(questions)
    patchSession(sessionId, state => {
      const batches = { ...state.batches }
      const batchForQuestion = { ...state.batchForQuestion }

      if (inFlight) {
        batches[inFlight.id] = inFlight

        for (const questionId of inFlight.question_ids) {
          batchForQuestion[questionId] = inFlight.id
        }
      }

      return { batches, batchForQuestion, inFlight, rows: questions, status: 'ready' }
    })
    syncOpenCount(sessionId, questions.length)

    if ($detailId.get()) {
      void refreshDetail()
    }

    reconcileUnknownPress(sessionId)
  } catch {
    if (loadTokens[sessionId] === token) {
      patchSession(sessionId, state => ({ ...state, status: 'error' }))
    }
  }
}

function syncOpenCount(sessionId: string, count: number): void {
  const current = $openCounts.get()
  const previous = current[sessionId] ?? 0

  if (count > 0) {
    if (previous !== count) {
      $openCounts.set({ ...current, [sessionId]: count })
      $totalOpenCount.set(Math.max(0, $totalOpenCount.get() + (count - previous)))
    }

    return
  }

  if (sessionId in current) {
    const next = { ...current }

    delete next[sessionId]
    $openCounts.set(next)
    $totalOpenCount.set(Math.max(0, $totalOpenCount.get() - previous))
  }
}

export async function refreshOpenCounts(): Promise<void> {
  if (!api?.openCounts) {
    return
  }

  const epoch = storeEpoch
  const token = (openCountsToken += 1)

  try {
    const result = await api.openCounts()

    if (epoch !== storeEpoch || openCountsToken !== token) {
      return
    }

    if (result.status !== 200 || !result.data.ok || !result.data.counts || typeof result.data.counts !== 'object') {
      return
    }

    const clean: Record<string, number> = {}

    for (const [sessionId, value] of Object.entries(result.data.counts)) {
      if (typeof value === 'number' && Number.isInteger(value) && value > 0) {
        clean[sessionId] = value
      }
    }

    $openCounts.set(clean)

    const reported = result.data.total_open

    const total =
      typeof reported === 'number' && Number.isInteger(reported) && reported >= 0
        ? reported
        : Object.values(clean).reduce((sum, value) => sum + value, 0)

    $totalOpenCount.set(total)
  } catch {
    // Silent fallback when the backend does not expose /questions/open-counts yet.
  }
}

function applyAllQuestionsSnapshot(groups: SessionQuestionGroup[], reportedTotal: unknown): void {
  const allRows = groups.flatMap(group => group.questions)

  rememberWordings(allRows)

  const byStoredSession = new Map<string, QuestionRow[]>()

  for (const row of allRows) {
    const list = byStoredSession.get(row.session_id) ?? []

    list.push(row)
    byStoredSession.set(row.session_id, list)
  }

  const currentSessions = $sessions.get()
  const nextSessions: Record<string, SessionState> = { ...currentSessions }

  for (const [sid, rows] of byStoredSession.entries()) {
    const existing = currentSessions[sid] ?? emptySession()

    nextSessions[sid] = { ...existing, rows, status: 'ready' }
  }

  $sessions.set(nextSessions)
  $allQuestions.set(groups)
  $allQuestionsStatus.set('ready')

  const counts: Record<string, number> = {}

  for (const group of groups) {
    if (group.open_count <= 0) {
      continue
    }

    counts[group.root_session_id] = group.open_count
    counts[group.session_id] = group.open_count

    for (const row of group.questions) {
      if (!(row.session_id in counts)) {
        counts[row.session_id] = group.open_count
      }
    }
  }

  $openCounts.set(counts)

  const total =
    typeof reportedTotal === 'number' && Number.isInteger(reportedTotal) && reportedTotal >= 0
      ? reportedTotal
      : groups.reduce((sum, group) => sum + group.open_count, 0)

  $totalOpenCount.set(total)
}

export async function refreshAllQuestions(): Promise<void> {
  if (!api?.listAll) {
    return
  }

  const epoch = storeEpoch
  const token = (allQuestionsToken += 1)

  if ($allQuestionsStatus.get() !== 'ready') {
    $allQuestionsStatus.set('loading')
  }

  try {
    const result = await api.listAll()

    if (epoch !== storeEpoch || allQuestionsToken !== token) {
      return
    }

    if (result.status !== 200 || !result.data.ok || !Array.isArray(result.data.sessions)) {
      $allQuestionsStatus.set('error')

      return
    }

    applyAllQuestionsSnapshot(result.data.sessions, result.data.total_open)
  } catch {
    if (epoch === storeEpoch && allQuestionsToken === token) {
      $allQuestionsStatus.set('error')
    }
  }
}

export async function refreshDetail(): Promise<void> {
  const id = $detailId.get()

  if (!id || !api) {
    return
  }

  const epoch = storeEpoch
  const token = ++detailToken

  if (!$detailSnapshot.get()) {
    $detailStatus.set('loading')
  }

  try {
    const result = await requireApi().get(id)

    if (epoch !== storeEpoch || token !== detailToken || $detailId.get() !== id) {
      return
    }

    if (result.status === 200 && result.data.ok && result.data.question) {
      setSnapshot(result.data.question)
      $detailStatus.set('ready')

      return
    }

    $detailStatus.set('error')
  } catch {
    if (token === detailToken) {
      $detailStatus.set('error')
    }
  }
}

/** Monotonic id of the latest openQuestion call, including a reopen of the same id. */
export function detailOpenGeneration(): number {
  return detailOpenSeq
}

export function openQuestion(questionId: string): void {
  detailOpenSeq += 1

  const row = rowFor(questionId)

  $detailId.set(questionId)
  $detailStatus.set('loading')

  if (row) {
    setSnapshot(row)
  }

  void refreshDetail()
}

export function closeDetail(): void {
  const id = $detailId.get()

  $detailId.set(null)
  $detailSnapshot.set(null)
  $detailStatus.set('idle')

  if (id) {
    $focusRow.set(id)
  }
}

function clearDraftTimer(questionId: string): void {
  const timer = draftTimers.get(questionId)

  if (timer) {
    clearTimeout(timer)
    draftTimers.delete(questionId)
  }
}

function setDraftBusy(questionId: string, busy: boolean): void {
  const current = $draftBusy.get()

  if (busy) {
    $draftBusy.set({ ...current, [questionId]: true })

    return
  }

  if (questionId in current) {
    const next = { ...current }

    delete next[questionId]
    $draftBusy.set(next)
  }
}

async function saveDraftNow(questionId: string): Promise<void> {
  const written = $localDrafts.get()[questionId]

  if (written === undefined || !api) {
    return
  }

  clearDraftTimer(questionId)

  const epoch = storeEpoch
  const generation = draftGen.get(questionId) ?? 0
  const current = () => epoch === storeEpoch && (draftGen.get(questionId) ?? 0) === generation

  try {
    const result = await requireApi().saveDraft(questionId, written.trim() ? written : null)

    if (!current()) {
      return
    }

    if (result.status === 503 || result.data?.error === 'busy') {
      setDraftBusy(questionId, true)

      return
    }

    setDraftBusy(questionId, false)

    if (result.status === 200 && result.data.ok && result.data.question) {
      mergeQuestion(result.data.question)

      // Fall through to the server row: a later shared draft then shows
      // immediately instead of this window's completed local copy.
      const local = $localDrafts.get()[questionId]

      if (local === written) {
        const next = { ...$localDrafts.get() }

        delete next[questionId]
        $localDrafts.set(next)
      }

      return
    }

    void refreshSession()
  } catch {
    if (current()) {
      setDraftBusy(questionId, false)
    }
  }
}

export function stageDraft(questionId: string, value: string): void {
  draftGen.set(questionId, (draftGen.get(questionId) ?? 0) + 1)
  $localDrafts.set({ ...$localDrafts.get(), [questionId]: value })

  const row = rowFor(questionId)

  if (row && !answerReady(row, value)) {
    const includes = new Set($includes.get())

    if (includes.delete(questionId)) {
      $includes.set(includes)
    }
  }

  clearDraftTimer(questionId)
  draftTimers.set(questionId, setTimeout(() => void saveDraftNow(questionId), 250))
}

export function flushDraft(questionId: string): void {
  void saveDraftNow(questionId)
}

export function toggleInclude(questionId: string, next: boolean): void {
  const row = rowFor(questionId)
  const includes = new Set($includes.get())

  if (next) {
    if (!row || !answerReady(row)) {
      return
    }

    includes.add(questionId)
  } else {
    includes.delete(questionId)
  }

  $includes.set(includes)
}

function applySubmitSuccess(ids: readonly string[], batch: BatchSummary | undefined): void {
  if (batch) {
    rememberBatch(batch)
  }

  removeRows(ids)
  $press.set(null)
  $notice.set(null)

  const snapshot = $detailSnapshot.get()

  if (snapshot && ids.includes(snapshot.id)) {
    $detailSnapshot.set({ ...snapshot, state: 'submitted' })
  }
}

/** A scoped read settles an uncertain press once its snapshot is no longer a
 *  set of still-open questions with no batch. Until then it stays unknown. */
function reconcileUnknownPress(sessionId: string): void {
  const press = $press.get()

  if (!press || press.state !== 'unknown' || $focusedSession.get() !== sessionId) {
    return
  }

  const state = $sessions.get()[sessionId]

  if (!state) {
    return
  }

  const unresolved = press.questionIds.some(
    questionId => state.rows.some(row => row.id === questionId) && !state.batchForQuestion[questionId]
  )

  if (!unresolved) {
    $press.set(null)
  }
}

function applyConflict(ids: readonly string[], settled: readonly string[]): void {
  const known = $knownWordings.get()
  const wordings = (settled.length > 0 ? settled : ids).map(id => known[id] ?? id)

  if (settled.length > 0) {
    removeRows(settled)
  }

  $conflict.set(wordings)
  $press.set(null)
  $notice.set(null)
}

function noteUncertainPress(pressId: string, ids: readonly string[], sessionId: null | string): void {
  $press.set({ id: pressId, questionIds: [...ids], state: 'unknown' })

  if (sessionId) {
    // One owner-state read for this attempt; reconcileUnknownPress clears the
    // block once the questions are gone or covered by a batch.
    void refreshSession(sessionId)
  }
}

function applyRefusal(
  result: ApiResult<SubmitPayload>,
  ids: readonly string[],
  pressId: string,
  sessionId: null | string
): void {
  const data = result.data ?? {}
  const settled = Array.isArray(data.settled_question_ids) ? data.settled_question_ids : []

  if (data.error === 'admission_conflict' || data.kind === 'conflict' || settled.length > 0) {
    applyConflict(ids, settled)

    return
  }

  if (data.error === 'not_yet_knowable' || data.kind === 'pending') {
    noteUncertainPress(pressId, ids, sessionId)

    return
  }

  if (data.error === 'authority_unavailable') {
    $press.set(null)
    $notice.set('unavailable')

    return
  }

  if (data.error === 'nothing_sent' || data.error === 'store_busy' || result.status === 503) {
    $press.set(null)
    $notice.set('nothing-sent')

    return
  }

  if (result.status === 400) {
    $press.set(null)
    $notice.set('nothing-sent')

    return
  }

  noteUncertainPress(pressId, ids, sessionId)
}

async function submitIds(ids: readonly string[]): Promise<boolean> {
  if (!api || ids.length === 0) {
    return false
  }

  const epoch = storeEpoch
  const sessionId = rowFor(ids[0])?.session_id ?? $focusedSession.get()
  const state = sessionState(sessionId)
  const press = $press.get()
  const blocked = new Set(press?.state === 'unknown' ? press.questionIds : [])

  const rows = (state?.rows ?? []).filter(
    row => ids.includes(row.id) && row.state === 'open' && !blocked.has(row.id)
  )

  const questionIds: string[] = []
  const answers: Record<string, string> = {}

  for (const row of rows) {
    if (row.secret_kind) {
      if (row.safe_receipt) {
        questionIds.push(row.id)
      }

      continue
    }

    const answer = answerForRow(row)

    if (answer) {
      questionIds.push(row.id)
      answers[row.id] = answer
    }
  }

  if (questionIds.length === 0) {
    return false
  }

  const pressId = randomUuid()

  $press.set({ id: pressId, questionIds, state: 'sending' })
  $notice.set(null)

  try {
    const result = await requireApi().submit(pressId, questionIds, answers)

    if (epoch !== storeEpoch) {
      return false
    }

    if (result.status === 200 && result.data.ok) {
      applySubmitSuccess(questionIds, result.data.batch ?? undefined)

      return true
    }

    applyRefusal(result, questionIds, pressId, sessionId)

    return false
  } catch {
    if (epoch === storeEpoch) {
      noteUncertainPress(pressId, questionIds, sessionId)
    }

    return false
  }
}

export function submitOne(questionId: string): void {
  void submitIds([questionId])
}

export function nextQuestionId(currentId: string): null | string {
  const ownerSession = rowFor(currentId)?.session_id ?? $focusedSession.get()
  const rows = sessionState(ownerSession)?.rows ?? []
  const includes = $includes.get()
  const press = $press.get()
  const blocked = new Set(press?.state === 'unknown' ? press.questionIds : [])
  const index = rows.findIndex(row => row.id === currentId)
  const ordered = index >= 0 ? [...rows.slice(index + 1), ...rows.slice(0, index)] : rows

  const candidate = ordered.find(
    row => row.id !== currentId && row.state === 'open' && !includes.has(row.id) && !blocked.has(row.id)
  )

  return candidate?.id ?? null
}

export function batchIdsWith(currentId: string): string[] {
  const ownerSession = rowFor(currentId)?.session_id ?? $focusedSession.get()
  const rows = sessionState(ownerSession)?.rows ?? []
  const includes = $includes.get()
  const press = $press.get()
  const blocked = new Set(press?.state === 'unknown' ? press.questionIds : [])

  return rows
    .filter(
      row =>
        row.state === 'open' &&
        !blocked.has(row.id) &&
        answerReady(row) &&
        (includes.has(row.id) || row.id === currentId)
    )
    .map(row => row.id)
}

export function saveAndNext(currentId: string): void {
  const row = rowFor(currentId)

  if (!row || row.state !== 'open' || !answerReady(row)) {
    return
  }

  flushDraft(currentId)
  toggleInclude(currentId, true)

  const nextId = nextQuestionId(currentId)

  if (nextId) {
    openQuestion(nextId)
  } else {
    closeDetail()
  }
}

export function submitWithCurrent(currentId: string): Promise<boolean> {
  flushDraft(currentId)

  return submitIds(batchIdsWith(currentId))
}

export function submitSelected(): void {
  const state = focusedState()
  const includes = $includes.get()
  const press = $press.get()
  const blocked = new Set(press?.state === 'unknown' ? press.questionIds : [])

  const ids = (state?.rows ?? [])
    .filter(row => includes.has(row.id) && answerReady(row) && !blocked.has(row.id))
    .map(row => row.id)

  void submitIds(ids)
}

export function dismissConflict(): void {
  $conflict.set(null)
}

export async function withdrawQuestion(questionId: string): Promise<void> {
  if (!api) {
    return
  }

  const epoch = storeEpoch

  try {
    const result = await requireApi().withdraw(questionId)

    if (epoch !== storeEpoch) {
      return
    }

    if (result.status === 200 && result.data.ok && result.data.question) {
      mergeQuestion(result.data.question)

      if ($detailSnapshot.get()?.id === questionId) {
        $detailSnapshot.set(result.data.question)
      }

      return
    }

    void refreshDetail()
  } catch {
    void refreshDetail()
  }
}

export async function stageReceipt(
  questionId: string,
  receipt: Record<string, unknown>
): Promise<boolean> {
  if (!api) {
    return false
  }

  const epoch = storeEpoch

  try {
    const result = await requireApi().stageReceipt(questionId, receipt)

    if (epoch !== storeEpoch) {
      return false
    }

    if (result.status === 200 && result.data.ok && result.data.question) {
      mergeQuestion(result.data.question)

      return true
    }
  } catch {
    return false
  }

  return false
}

/** JSON-RPC method-not-found. Only this numeric code counts — never the message. */
const JSON_RPC_METHOD_NOT_FOUND = -32601

/** Closed `error.data.reason` codes. Any other string, including echoed secret text, is ignored. */
const REFUSED_REASONS = new Set(['invalid_params', 'permission_denied', 'secret_capture_refused'])
const UNAVAILABLE_REASONS = new Set(['authority_unavailable', 'storage_unavailable'])

function captureCode(error: unknown): number | undefined {
  if (!error || typeof error !== 'object' || !('code' in error)) {
    return undefined
  }

  const code = (error as { code?: unknown }).code

  return typeof code === 'number' && Number.isInteger(code) ? code : undefined
}

/** Structured reason code only. `detail` and `message` are never read. */
function captureReasonCode(error: unknown): string | undefined {
  if (!error || typeof error !== 'object' || !('data' in error)) {
    return undefined
  }

  const data = (error as { data?: unknown }).data

  if (!data || typeof data !== 'object' || Array.isArray(data) || !('reason' in data)) {
    return undefined
  }

  const reason = (data as { reason?: unknown }).reason

  return typeof reason === 'string' ? reason : undefined
}

function captureStatusFromError(error: unknown): Exclude<SecretCaptureStatus, 'staged'> {
  if (captureCode(error) === JSON_RPC_METHOD_NOT_FOUND) {
    return 'unavailable'
  }

  const reason = captureReasonCode(error)

  if (reason && UNAVAILABLE_REASONS.has(reason)) {
    return 'unavailable'
  }

  if (reason && REFUSED_REASONS.has(reason)) {
    return 'refused'
  }

  return 'cancelled'
}

export type SecretCaptureStatus = 'cancelled' | 'refused' | 'staged' | 'unavailable'

/** Closed outcome. No free-text field: callers map `status` to fixed copy. */
export interface SecretCaptureOutcome {
  status: SecretCaptureStatus
}

function captureFailure(status: Exclude<SecretCaptureStatus, 'staged'>): SecretCaptureOutcome {
  return { status }
}

/** One protected capture: the value goes to the native method only; the plugin
 *  stores the projected safe receipt on the still-open question. */
export async function captureSecret(row: QuestionRow, value: string): Promise<SecretCaptureOutcome> {
  if (!api || !api.canCaptureSecret()) {
    $canCapture.set(false)

    return captureFailure('unavailable')
  }

  const sessionId = row.session_id || $focusedSession.get() || ''
  const epoch = storeEpoch
  let result: SecretCaptureResult

  try {
    result = await api.captureSecret(sessionId, row.id, value)
  } catch (error) {
    if (epoch !== storeEpoch) {
      return captureFailure('cancelled')
    }

    const status = captureStatusFromError(error)

    if (status === 'unavailable' && captureCode(error) === JSON_RPC_METHOD_NOT_FOUND) {
      $canCapture.set(false)
    }

    return captureFailure(status)
  }

  if (epoch !== storeEpoch) {
    return captureFailure('cancelled')
  }

  const receipt = projectSafeReceipt(row.secret_kind, row.secret_facts, result)

  if (Object.keys(receipt).length === 0) {
    return captureFailure('refused')
  }

  return (await stageReceipt(row.id, receipt)) ? { status: 'staged' } : captureFailure('refused')
}

export function retryList(): void {
  void refreshSession()
}

export function disposeQuestionsStore(): void {
  storeEpoch += 1
  allQuestionsToken += 1
  detailToken += 1
  openCountsToken += 1
  draftTimers.forEach(timer => clearTimeout(timer))
  draftTimers.clear()
  draftGen.clear()
  Object.keys(loadTokens).forEach(sessionId => delete loadTokens[sessionId])
  api = null
  resetQuestionsState()
}

/** Clear every window-memory atom. Called on unload and by component tests so
 *  one window's questions cannot leak into the next. */
export function resetQuestionsState(): void {
  $allQuestions.set([])
  $allQuestionsStatus.set('idle')
  $canCapture.set(false)
  $conflict.set(null)
  $detailId.set(null)
  $detailSnapshot.set(null)
  $detailStatus.set('idle')
  $draftBusy.set({})
  $focusedSession.set(null)
  $focusRow.set(null)
  $includes.set(new Set())
  $localDrafts.set({})
  $notice.set(null)
  $openCounts.set({})
  $press.set(null)
  $sessions.set({})
  $totalOpenCount.set(0)
  $knownWordings.set({})
}
