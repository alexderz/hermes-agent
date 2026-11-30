/**
 * One question, rendered whole from the stored snapshot: wording with line
 * breaks, explanation, one card per choice with its stored paragraph, the
 * native recommended marker, the suggestion line, Other or free text, the
 * protected entry, and the footer. Nothing here rewrites or summarizes the
 * payload, and closing submits and withdraws nothing.
 */

import { Badge, Button, Codicon, ErrorState, Input, Skeleton, Textarea, useValue } from '@hermes/plugin-sdk'
import { type KeyboardEvent, useEffect, useRef } from 'react'

import type { QuestionRow } from './api'
import { statusLabel, text } from './i18n'
import { SecretPanel } from './secret'
import {
  $canCapture,
  $detailSnapshot,
  $detailStatus,
  $focusedSession,
  $includes,
  $localDrafts,
  $press,
  $sessions,
  answerReady,
  bareChoice,
  batchIdsWith,
  closeDetail,
  detailRow,
  flushDraft,
  nextQuestionId,
  questionStatus,
  readStage,
  RECOMMENDED_LABEL,
  refreshDetail,
  saveAndNext,
  type Stage,
  stageDraft,
  stageText,
  type StatusView,
  submitWithCurrent,
  withdrawQuestion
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

function shortKeyIndex(key: string, count: number): null | number {
  if (key.length !== 1 || count === 0) {
    return null
  }

  const digit = Number.parseInt(key, 10)

  if (Number.isInteger(digit)) {
    return digit >= 1 && digit <= count ? digit - 1 : null
  }

  const letter = key.toUpperCase().charCodeAt(0) - 65

  return letter >= 0 && letter < count ? letter : null
}

function isTypingTarget(target: EventTarget | null): boolean {
  if (!(target instanceof HTMLElement)) {
    return false
  }

  if (target.isContentEditable || target.tagName === 'TEXTAREA' || target.tagName === 'SELECT') {
    return true
  }

  if (!(target instanceof HTMLInputElement)) {
    return false
  }

  return (
    target.type !== 'radio' &&
    target.type !== 'checkbox' &&
    target.type !== 'button' &&
    target.type !== 'submit' &&
    target.type !== 'reset'
  )
}

function DetailFallback({ status, hasSnapshot }: { hasSnapshot: boolean; status: 'error' | 'idle' | 'loading' | 'ready' }) {
  if (status === 'error') {
    return (
      <div className="grid h-full place-items-center p-4" data-testid="questions-detail-error">
        <ErrorState title={text.list.unavailable}>
          <Button onClick={refreshDetail} size="sm" type="button" variant="secondary">
            {text.list.tryAgain}
          </Button>
          <Button onClick={closeDetail} size="sm" type="button" variant="ghost">
            {text.detail.backToList}
          </Button>
        </ErrorState>
      </div>
    )
  }

  if (status === 'idle' && !hasSnapshot) {
    return null
  }

  return (
    <div className="grid gap-2 p-3">
      <Skeleton className="h-6 w-2/3" />
      <Skeleton className="h-24 w-full" />
      <Skeleton className="h-10 w-full" />
    </div>
  )
}

function DetailStatus({ status }: { status: StatusView }) {
  return (
    <div className="mb-2 flex items-center gap-2">
      <Badge size="xs" variant={pillVariant(status)}>
        {statusLabel(status)}
      </Badge>
      {status.kind === 'resolved' && status.source && status.source !== 'chat' ? (
        <span className="text-xs text-muted-foreground">{status.source}</span>
      ) : null}
    </div>
  )
}

function SuggestionLine({ recommendation }: { recommendation: string }) {
  if (!recommendation.trim()) {
    return null
  }

  return (
    <p className="mt-2 whitespace-pre-wrap break-words text-xs text-muted-foreground">
      <span className="font-medium text-(--ui-text-primary)">{text.detail.suggestion}</span> {recommendation}
    </p>
  )
}

function ChoiceBlock({
  onOther,
  onToggle,
  row,
  stage
}: {
  onOther: (value: string) => void
  onToggle: (choice: string) => void
  row: QuestionRow
  stage: Stage
}) {
  const hint = row.multi_select ? text.detail.multiHint : text.detail.pickOne

  return (
    <div className="mt-3">
      <div className="text-xs text-muted-foreground">{hint}</div>
      <div aria-label={hint} className="mt-1 grid gap-1" role="group">
        {row.choices.map((choice, index) => {
          const bare = bareChoice(choice)
          const paragraph = row.choice_explanations[index] ?? ''

          return (
            <label
              className="flex cursor-pointer items-start gap-2 rounded-[0.25rem] px-1.5 py-1 text-sm hover:bg-(--chrome-action-hover)"
              key={`${choice}-${index}`}
            >
              <input
                checked={stage.selected.includes(bare)}
                className="mt-0.5 accent-primary"
                data-choice-control
                name={`question-${row.id}`}
                onChange={() => onToggle(choice)}
                type={row.multi_select ? 'checkbox' : 'radio'}
              />
              <span className="min-w-0 flex-1">
                <span className="flex flex-wrap items-center gap-1">
                  <span className="wrap-anywhere">{bare}</span>
                  {index === 0 ? <span className="text-xs text-muted-foreground">{RECOMMENDED_LABEL}</span> : null}
                </span>
                {paragraph.trim() ? (
                  <span className="mt-1 block whitespace-pre-wrap break-words text-xs text-muted-foreground">
                    {paragraph}
                  </span>
                ) : null}
              </span>
            </label>
          )
        })}
      </div>

      <label className="mt-2 grid gap-1 text-xs text-muted-foreground">
        <span>{text.detail.other}</span>
        <Input onChange={event => onOther(event.target.value)} value={stage.other} />
      </label>

      <SuggestionLine recommendation={row.recommendation} />
    </div>
  )
}

function FreeTextBlock({
  draft,
  onBlur,
  onChange,
  recommendation
}: {
  draft: string
  onBlur: () => void
  onChange: (value: string) => void
  recommendation: string
}) {
  return (
    <div className="mt-3 grid gap-1">
      <Textarea
        onBlur={onBlur}
        onChange={event => onChange(event.target.value)}
        placeholder={text.detail.freeText}
        rows={4}
        value={draft}
      />
      <SuggestionLine recommendation={recommendation} />
    </div>
  )
}

function AnswerArea({
  draft,
  onFreeText,
  onOther,
  onToggle,
  row,
  stage
}: {
  draft: string
  onFreeText: (value: string) => void
  onOther: (value: string) => void
  onToggle: (choice: string) => void
  row: QuestionRow
  stage: Stage
}) {
  if (row.secret_kind) {
    return <SecretPanel row={row} />
  }

  if (row.choices.length > 0) {
    return <ChoiceBlock onOther={onOther} onToggle={onToggle} row={row} stage={stage} />
  }

  return (
    <FreeTextBlock
      draft={draft}
      onBlur={() => flushDraft(row.id)}
      onChange={onFreeText}
      recommendation={row.recommendation}
    />
  )
}

function DetailHeader({
  backLabel,
  onBack,
  onOpenSession,
  onWithdraw,
  open,
  openCount,
  sending
}: {
  backLabel?: string
  onBack: () => void
  onOpenSession?: () => void
  onWithdraw: () => void
  open: boolean
  openCount: number
  sending: boolean
}) {
  return (
    <div className="flex shrink-0 items-center justify-between gap-2 px-3 pt-2">
      <Button onClick={onBack} size="micro" type="button" variant="ghost">
        {backLabel ?? text.detail.back(openCount)}
      </Button>
      <div className="flex items-center gap-1">
        {onOpenSession ? (
          <Button onClick={onOpenSession} size="micro" type="button" variant="ghost">
            {text.allPage.openChat}
          </Button>
        ) : null}
        {open ? (
          <Button disabled={sending} onClick={onWithdraw} size="micro" type="button" variant="ghost">
            {text.detail.withdraw}
          </Button>
        ) : null}
      </div>
    </div>
  )
}

function footerLabels({
  allView,
  hasNext,
  hasNextAfterSend,
  ready,
  sendCount,
  sending
}: {
  allView: boolean
  hasNext: boolean
  hasNextAfterSend: boolean
  ready: boolean
  sendCount: number
  sending: boolean
}): { helper: string; openLabel: string; sendLabel: string } {
  if (allView) {
    const sendLabel = sending
      ? text.status.sending
      : hasNextAfterSend
        ? sendCount > 1
          ? text.allPage.sendAndNextCount(sendCount)
          : text.allPage.sendAndNext
        : sendCount > 1
          ? text.allPage.sendAndStayCount(sendCount)
          : text.allPage.sendAndStay

    const openLabel = sending
      ? text.status.sending
      : sendCount > 1
        ? text.allPage.sendAndOpenCount(sendCount)
        : text.allPage.sendAndOpen

    const helper =
      !ready && sendCount === 0
        ? text.detail.noAnswer
        : hasNextAfterSend
          ? text.allPage.submitHelperNext
          : text.allPage.submitHelperStay

    return { helper, openLabel, sendLabel }
  }

  const sendLabel = sending
    ? text.status.sending
    : ready
      ? sendCount > 1
        ? text.detail.saveAndSendCount(sendCount)
        : text.detail.saveAndSend
      : sendCount > 0
        ? text.detail.sendBatchCount(sendCount)
        : text.detail.saveAndSend

  const helper =
    !ready && sendCount === 0
      ? text.detail.noAnswer
      : hasNext
        ? text.detail.submitHelper
        : text.detail.submitHelperLast

  return { helper, openLabel: '', sendLabel }
}

function DetailFooter({
  allView,
  hasNext,
  hasNextAfterSend,
  onBack,
  onNext,
  onSend,
  onSendAndOpen,
  ready,
  sendCount,
  sending
}: {
  allView: boolean
  hasNext: boolean
  hasNextAfterSend: boolean
  onBack: () => void
  onNext: () => void
  onSend: () => void
  onSendAndOpen?: () => void
  ready: boolean
  sendCount: number
  sending: boolean
}) {
  const { helper, openLabel, sendLabel } = footerLabels({
    allView,
    hasNext,
    hasNextAfterSend,
    ready,
    sendCount,
    sending
  })

  return (
    <div className="shrink-0 border-t border-(--ui-stroke-secondary) p-3">
      <div className="flex min-w-0 flex-wrap items-center gap-1.5">
        <Button onClick={onBack} size="sm" type="button" variant="ghost">
          <Codicon name="close" size="0.8125rem" />
          {text.detail.backAction}
        </Button>
        {hasNext ? (
          <Button disabled={!ready || sending} onClick={onNext} size="sm" type="button" variant="secondary">
            <Codicon name="save" size="0.8125rem" />
            {text.detail.nextAction}
          </Button>
        ) : null}
        <div className="ml-auto flex flex-wrap items-center gap-1.5">
          {onSendAndOpen ? (
            <Button
              disabled={sendCount === 0 || sending}
              onClick={onSendAndOpen}
              size="sm"
              type="button"
              variant="secondary"
            >
              <Codicon name="go-to-file" size="0.8125rem" />
              {openLabel}
            </Button>
          ) : null}
          <Button disabled={sendCount === 0 || sending} onClick={onSend} size="sm" type="button">
            <Codicon name="send" size="0.8125rem" />
            {sendLabel}
          </Button>
        </div>
      </div>
      <p className="mt-1.5 text-xs text-muted-foreground">{helper}</p>
    </div>
  )
}

function handleChoiceKeys(
  event: KeyboardEvent<HTMLDivElement>,
  choices: string[],
  onToggle: (choice: string) => void
) {
  if (
    event.defaultPrevented ||
    event.metaKey ||
    event.ctrlKey ||
    event.altKey ||
    isTypingTarget(event.target) ||
    choices.length === 0
  ) {
    return
  }

  if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
    event.preventDefault()

    const controls = [...event.currentTarget.querySelectorAll<HTMLElement>('[data-choice-control]')]
    const current = controls.indexOf(event.target as HTMLElement)
    const step = event.key === 'ArrowDown' ? 1 : -1
    const next = current < 0 ? 0 : (current + step + controls.length) % controls.length

    controls[next]?.focus()

    return
  }

  const index = shortKeyIndex(event.key, choices.length)

  if (index !== null) {
    event.preventDefault()
    onToggle(choices[index])
  }
}

export function QuestionDetail({
  backLabel,
  hasNextAfterSend = false,
  onAfterSend,
  onOpenSession,
  onSendAndOpen,
  sessionTitle
}: {
  backLabel?: string
  hasNextAfterSend?: boolean
  onAfterSend?: () => void
  onOpenSession?: () => void
  onSendAndOpen?: () => void
  sessionTitle?: string
} = {}) {
  const sessions = useValue($sessions)
  const localDrafts = useValue($localDrafts)
  const detailStatus = useValue($detailStatus)
  const snapshot = useValue($detailSnapshot)
  const press = useValue($press)
  const focused = useValue($focusedSession)
  useValue($includes)
  useValue($canCapture)

  const row = detailRow()
  const titleRef = useRef<HTMLHeadingElement>(null)
  const countSession = row?.session_id ?? focused
  const openCount = countSession ? (sessions[countSession]?.rows.length ?? 0) : 0

  useEffect(() => {
    titleRef.current?.focus()
  }, [row?.id])

  if (!row) {
    return <DetailFallback hasSnapshot={Boolean(snapshot)} status={detailStatus} />
  }

  const state = sessions[row.session_id]
  const batchId = state?.batchForQuestion[row.id]
  const batch = batchId ? state?.batches[batchId] : state?.inFlight
  const status = questionStatus(row, batch)
  const draft = localDrafts[row.id] ?? row.draft ?? ''
  const stage = readStage(row, draft)
  const ready = answerReady(row, draft)
  const sending = press?.state === 'sending'
  const open = row.state === 'open'
  const hasNext = open && nextQuestionId(row.id) !== null
  const sendCount = open ? batchIdsWith(row.id).length : 0

  const handleBack = () => {
    flushDraft(row.id)
    closeDetail()
  }

  const setStage = (next: Stage) => {
    stageDraft(row.id, stageText(row, next))
  }

  const toggleChoice = (choice: string) => {
    if (!open) {
      return
    }

    const bare = bareChoice(choice)

    if (!row.multi_select) {
      setStage({ other: '', selected: [bare] })

      return
    }

    setStage({
      ...stage,
      selected: stage.selected.includes(bare)
        ? stage.selected.filter(value => value !== bare)
        : [...stage.selected, bare]
    })
  }

  const onKeyDown = (event: KeyboardEvent<HTMLDivElement>) => {
    if (open) {
      handleChoiceKeys(event, row.choices, toggleChoice)
    }
  }

  const handleSend = () => {
    void submitWithCurrent(row.id).then(sent => {
      if (sent) {
        onAfterSend?.()
      }
    })
  }

  const handleSendAndOpen = onSendAndOpen
    ? () => {
        void submitWithCurrent(row.id).then(sent => {
          if (sent) {
            onSendAndOpen()
          }
        })
      }
    : undefined

  return (
    <div className="flex h-full min-h-0 flex-col" data-testid="questions-detail" onKeyDown={onKeyDown}>
      <DetailHeader
        backLabel={backLabel}
        onBack={handleBack}
        onOpenSession={onOpenSession}
        onWithdraw={() => void withdrawQuestion(row.id)}
        open={open}
        openCount={openCount}
        sending={sending}
      />

      <div className="min-h-0 flex-1 overflow-y-auto px-3 py-2">
        {sessionTitle ? (
          <div className="mb-1.5 truncate text-xs font-medium text-muted-foreground">{sessionTitle}</div>
        ) : null}
        <DetailStatus status={status} />

        <h2
          className="whitespace-pre-wrap break-words text-sm font-medium outline-none"
          ref={titleRef}
          tabIndex={-1}
        >
          {row.question}
        </h2>
        {row.explanation.trim() ? (
          <p className="mt-2 whitespace-pre-wrap break-words text-xs text-muted-foreground">{row.explanation}</p>
        ) : null}

        {open ? (
          <AnswerArea
            draft={draft}
            onFreeText={value => stageDraft(row.id, value)}
            onOther={value => setStage(row.multi_select ? { ...stage, other: value } : { other: value, selected: [] })}
            onToggle={toggleChoice}
            row={row}
            stage={stage}
          />
        ) : null}

        {open ? <div className="mt-3 text-xs text-muted-foreground">{text.detail.chatSettlement}</div> : null}
      </div>

      {open ? (
        <DetailFooter
          allView={Boolean(onAfterSend || onSendAndOpen)}
          hasNext={hasNext}
          hasNextAfterSend={hasNextAfterSend}
          onBack={handleBack}
          onNext={() => saveAndNext(row.id)}
          onSend={handleSend}
          onSendAndOpen={handleSendAndOpen}
          ready={ready}
          sendCount={sendCount}
          sending={sending}
        />
      ) : null}
    </div>
  )
}
