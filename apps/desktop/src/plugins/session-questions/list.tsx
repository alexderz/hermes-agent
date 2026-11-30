/**
 * The open question list inside the Questions pane: one card per open
 * question, the in-flight/conflict lines, and the pinned submit footer. The
 * list is rendered from the store's route snapshot; it never measures or
 * rewrites the question payload.
 */

import { Badge, Button, cn, EmptyState, ErrorState, Skeleton, useValue } from '@hermes/plugin-sdk'
import { type RefObject, useEffect, useRef } from 'react'

import type { QuestionRow } from './api'
import { statusLabel, text } from './i18n'
import {
  $canCapture,
  $conflict,
  $draftBusy,
  $focusedSession,
  $focusRow,
  $includes,
  $notice,
  $press,
  $sessions,
  $totalOpenCount,
  answerReady,
  batchStatus,
  batchStillOutstanding,
  dismissConflict,
  formatDraft,
  openQuestion,
  retryList,
  statusForRow,
  type StatusView,
  submitSelected,
  toggleInclude
} from './store'

function pillVariant(status: StatusView): 'muted' | 'success' | 'warn' {
  switch (status.kind) {
    case 'receipt':

    case 'resolved':

    case 'sent':
      return 'success'

    case 'delivery-unknown':

    case 'needs-entry':

    case 'nothing-sent':

    case 'steering':
      return 'warn'

    default:
      return 'muted'
  }
}

function metaFor(row: QuestionRow): string {
  if (row.secret_kind) {
    return row.secret_facts.name ?? row.secret_kind
  }

  if (row.choices.length === 0) {
    return 'Free text'
  }

  const hasParagraphs = row.choice_explanations.some(paragraph => paragraph.trim().length > 0)

  return hasParagraphs ? `${row.choices.length} options · pros & cons` : `${row.choices.length} choices`
}

function QuestionCard({ questionId }: { questionId: string }) {
  const sessions = useValue($sessions)
  const includes = useValue($includes)
  const busy = useValue($draftBusy)
  useValue($canCapture)

  const row = Object.values(sessions)
    .flatMap(state => state.rows)
    .find(candidate => candidate.id === questionId)

  if (!row) {
    return null
  }

  const status = statusForRow(row)
  const draft = formatDraft(row)
  const ready = answerReady(row)
  const included = includes.has(row.id)

  return (
    <li
      className={cn(
        // `min-w-0` on the card AND the row: the question text is a one-line
        // `truncate` nowrap, whose min-content width would otherwise hold the
        // grid track open past a 344px drawer (a real sideways scroll).
        'min-w-0 rounded-md border border-(--ui-stroke-secondary) bg-(--ui-bg-quaternary)/40 p-2',
        included && 'border-primary/40'
      )}
      data-question-id={row.id}
    >
      <div className="flex min-w-0 items-start gap-2">
        <label className="flex shrink-0 items-center gap-1 pt-0.5 text-xs text-muted-foreground">
          <input
            aria-label={`Include in next submit: ${row.question}`}
            checked={included}
            className="size-3.5 accent-primary"
            disabled={!ready}
            onChange={event => toggleInclude(row.id, event.target.checked)}
            type="checkbox"
          />
          {text.list.include}
        </label>

        <button
          className="min-w-0 flex-1 text-left"
          data-question-open={row.id}
          onClick={() => openQuestion(row.id)}
          type="button"
        >
          <span className="flex items-start justify-between gap-2">
            <span className="min-w-0 flex-1 truncate text-sm">{row.question}</span>
            <Badge size="xs" variant={pillVariant(status)}>
              {statusLabel(status)}
            </Badge>
          </span>
          <span className="mt-0.5 flex flex-wrap items-center gap-x-1 text-xs text-muted-foreground">
            {draft.trim() ? `${text.list.draft} ${draft}` : `${text.list.status} ${statusLabel(status)}`}
            {!draft.trim() && !row.secret_kind ? ` · ${text.list.noDraft}` : ''}
          </span>
          <span className="mt-0.5 flex flex-wrap items-center gap-x-1 text-xs text-muted-foreground">
            <span className={row.secret_kind && row.secret_facts.name ? 'font-mono' : undefined}>{metaFor(row)}</span>
            <span aria-hidden>·</span>
            <span className="text-primary">{text.list.openCard}</span>
          </span>
        </button>
      </div>
      {busy[row.id] ? (
        <p className="mt-1 text-xs text-amber-600 dark:text-amber-300">
          Not saved yet. The question list is busy.
        </p>
      ) : null}
      {!ready ? <p className="mt-1 text-xs text-muted-foreground">{text.detail.noAnswer}</p> : null}
    </li>
  )
}

function InflightLine() {
  const sessions = useValue($sessions)
  const focused = useValue($focusedSession)
  const state = focused ? sessions[focused] : undefined
  const status = batchStatus(state?.inFlight)

  if (!batchStillOutstanding(state?.inFlight) || !status) {
    return null
  }

  return (
    <div className="mb-2 flex items-center gap-2 text-xs text-muted-foreground" data-testid="questions-inflight">
      <Badge size="xs" variant="warn">
        {statusLabel(status)}
      </Badge>
      <span>{text.list.inFlight}</span>
    </div>
  )
}

function ConflictLine() {
  const conflict = useValue($conflict)

  if (!conflict) {
    return null
  }

  return (
    <div className="mb-2 rounded-md border border-amber-500/30 bg-amber-500/10 p-2 text-xs" data-testid="questions-conflict">
      <div className="flex items-start justify-between gap-2">
        <span className="font-medium">{text.list.conflict}</span>
        <Button onClick={dismissConflict} size="micro" type="button" variant="ghost">
          {text.list.dismiss}
        </Button>
      </div>
      <ul className="mt-1 list-disc pl-4">
        {conflict.map((wording, index) => (
          <li key={`${wording}-${index}`}>{wording}</li>
        ))}
      </ul>
    </div>
  )
}

function EmptyBody({
  onClose,
  onOpenAll,
  totalOpen
}: {
  onClose?: () => void
  onOpenAll?: () => void
  totalOpen: number
}) {
  return (
    <div className="flex flex-col items-center gap-3 pb-4">
      <EmptyState className="min-h-36" description={text.empty.body} title={text.empty.title} />
      {onClose || (onOpenAll && totalOpen > 0) ? (
        <div className="flex flex-wrap items-center justify-center gap-2">
          {onClose ? (
            <Button onClick={onClose} size="sm" type="button" variant="secondary">
              {text.empty.close}
            </Button>
          ) : null}
          {onOpenAll && totalOpen > 0 ? (
            <Button onClick={onOpenAll} size="sm" type="button" variant="ghost">
              {text.empty.allQuestions(totalOpen)}
            </Button>
          ) : null}
        </div>
      ) : null}
    </div>
  )
}

function NoticeLines({ notice, pressUnknown }: { notice: 'nothing-sent' | 'unavailable' | null; pressUnknown: boolean }) {
  return (
    <>
      {notice === 'nothing-sent' ? (
        <div className="mb-2 text-xs font-medium text-amber-600 dark:text-amber-300" data-testid="questions-nothing-sent">
          {text.status.nothingSent}
        </div>
      ) : null}
      {notice === 'unavailable' ? (
        <div className="mb-2 text-xs text-muted-foreground">{text.list.unavailable}</div>
      ) : null}
      {pressUnknown ? (
        <div className="mb-2 text-xs font-medium text-amber-600 dark:text-amber-300">{text.status.deliveryUnknown}</div>
      ) : null}
    </>
  )
}

function CardArea({
  hasInFlight,
  listRef,
  onClose,
  onOpenAll,
  rows,
  totalOpen
}: {
  hasInFlight: boolean
  listRef: RefObject<HTMLUListElement | null>
  onClose?: () => void
  onOpenAll?: () => void
  rows: QuestionRow[]
  totalOpen: number
}) {
  if (rows.length > 0) {
    return (
      <ul className="grid min-w-0 gap-2" ref={listRef}>
        {rows.map(row => (
          <QuestionCard key={row.id} questionId={row.id} />
        ))}
      </ul>
    )
  }

  return hasInFlight ? null : <EmptyBody onClose={onClose} onOpenAll={onOpenAll} totalOpen={totalOpen} />
}

function ListFooter({ count, sending }: { count: number; sending: boolean }) {
  const label = sending ? text.status.sending : count > 0 ? text.list.submitCount(count) : text.list.submit

  return (
    <div className="shrink-0 border-t border-(--ui-stroke-secondary) p-3">
      <Button
        className="w-full"
        disabled={count === 0 || sending}
        onClick={submitSelected}
        size="sm"
        type="button"
        variant={count > 0 ? 'default' : 'secondary'}
      >
        {label}
      </Button>
      <p className="mt-1 text-center text-xs text-muted-foreground">
        {count > 0 ? text.list.submitHelper : text.list.submitNone}
      </p>
    </div>
  )
}

export function QuestionList({
  onClose,
  onOpenAll
}: {
  onClose?: () => void
  onOpenAll?: () => void
} = {}) {
  const focused = useValue($focusedSession)
  const sessions = useValue($sessions)
  const includes = useValue($includes)
  const press = useValue($press)
  const notice = useValue($notice)
  const conflict = useValue($conflict)
  const focusRow = useValue($focusRow)
  const totalOpen = useValue($totalOpenCount)
  const listRef = useRef<HTMLUListElement>(null)
  const state = focused ? sessions[focused] : undefined
  const rows = state?.rows ?? []
  const loading = !state || state.status === 'idle' || state.status === 'loading'

  useEffect(() => {
    if (!focusRow) {
      return
    }

    const node = listRef.current?.querySelector<HTMLElement>(`[data-question-open="${focusRow}"]`)

    node?.focus()
    $focusRow.set(null)
  }, [focusRow])

  if (state?.status === 'error' && rows.length === 0) {
    return (
      <div className="grid h-full place-items-center p-4" data-testid="questions-error">
        <ErrorState title={text.list.unavailable}>
          <Button onClick={retryList} size="sm" type="button" variant="secondary">
            {text.list.tryAgain}
          </Button>
        </ErrorState>
      </div>
    )
  }

  if (loading && rows.length === 0) {
    return (
      <div className="grid gap-2 p-3" data-testid="questions-skeleton">
        {[0, 1, 2].map(index => (
          <Skeleton className="h-16 w-full" key={index} />
        ))}
      </div>
    )
  }

  const blocked = new Set(press?.state === 'unknown' ? press.questionIds : [])
  const selected = rows.filter(row => includes.has(row.id) && answerReady(row) && !blocked.has(row.id))

  return (
    <div className="flex h-full min-h-0 flex-col">
      <div className="min-h-0 flex-1 overflow-y-auto px-3 py-2">
        {conflict ? <ConflictLine /> : <InflightLine />}
        <NoticeLines notice={notice} pressUnknown={press?.state === 'unknown'} />
        <CardArea
          hasInFlight={batchStillOutstanding(state?.inFlight)}
          listRef={listRef}
          onClose={onClose}
          onOpenAll={onOpenAll}
          rows={rows}
          totalOpen={totalOpen}
        />
      </div>
      {rows.length > 0 ? <ListFooter count={selected.length} sending={press?.state === 'sending'} /> : null}
    </div>
  )
}
