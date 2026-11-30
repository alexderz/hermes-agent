/**
 * Hermes-wide open questions page mounted at `/questions` (ROUTES_AREA).
 * Lists every open question across all sessions in the active profile,
 * grouped and sorted by session, with inline answering via QuestionDetail
 * and one-click jump into any session's chat.
 */

import {
  Badge,
  Button,
  cn,
  Codicon,
  EmptyState,
  ErrorState,
  Input,
  Skeleton,
  useValue
} from '@hermes/plugin-sdk'
import { useEffect, useMemo, useState } from 'react'

import type { QuestionRow, SessionQuestionGroup } from './api'
import { QuestionDetail } from './detail'
import { statusLabel, text } from './i18n'
import { RaisedHandIcon } from './icons'
import {
  $allQuestions,
  $allQuestionsStatus,
  $canCapture,
  $detailId,
  $localDrafts,
  $sessions,
  closeDetail,
  formatDraft,
  openQuestion,
  refreshAllQuestions,
  statusForRow,
  type StatusView
} from './store'

type SortMode = 'count' | 'newest' | 'session'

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

function displayTitle(group: SessionQuestionGroup): string {
  return group.title.trim() || text.allPage.untitledSession(group.root_session_id)
}

function compareBySession(left: SessionQuestionGroup, right: SessionQuestionGroup): number {
  const leftTitled = left.title.trim().length > 0 ? 0 : 1
  const rightTitled = right.title.trim().length > 0 ? 0 : 1

  if (leftTitled !== rightTitled) {
    return leftTitled - rightTitled
  }

  const leftKey = (left.title.trim() || left.root_session_id).toLocaleLowerCase()
  const rightKey = (right.title.trim() || right.root_session_id).toLocaleLowerCase()
  const cmp = leftKey.localeCompare(rightKey, undefined, { numeric: true, sensitivity: 'base' })

  return cmp !== 0 ? cmp : left.root_session_id.localeCompare(right.root_session_id)
}

export function sortSessionGroups(groups: readonly SessionQuestionGroup[], mode: SortMode): SessionQuestionGroup[] {
  const sorted = [...groups]

  sorted.sort((left, right) => {
    if (mode === 'newest') {
      if (right.latest_question_at !== left.latest_question_at) {
        return right.latest_question_at - left.latest_question_at
      }

      return compareBySession(left, right)
    }

    if (mode === 'count') {
      if (right.open_count !== left.open_count) {
        return right.open_count - left.open_count
      }

      return compareBySession(left, right)
    }

    return compareBySession(left, right)
  })

  return sorted
}

function filterGroups(groups: readonly SessionQuestionGroup[], query: string): SessionQuestionGroup[] {
  const needle = query.trim().toLocaleLowerCase()

  if (!needle) {
    return [...groups]
  }

  const matched: SessionQuestionGroup[] = []

  for (const group of groups) {
    const sessionHit =
      group.title.toLocaleLowerCase().includes(needle) ||
      group.root_session_id.toLocaleLowerCase().includes(needle) ||
      group.session_id.toLocaleLowerCase().includes(needle)

    if (sessionHit) {
      matched.push(group)

      continue
    }

    const questions = group.questions.filter(
      row =>
        row.question.toLocaleLowerCase().includes(needle) ||
        row.explanation.toLocaleLowerCase().includes(needle) ||
        row.choices.some(choice => choice.toLocaleLowerCase().includes(needle))
    )

    if (questions.length > 0) {
      matched.push({ ...group, open_count: questions.length, questions })
    }
  }

  return matched
}

function SessionQuestionItem({
  active,
  onSelect,
  row
}: {
  active: boolean
  onSelect: () => void
  row: QuestionRow
}) {
  useValue($sessions)
  useValue($localDrafts)
  useValue($canCapture)

  const status = statusForRow(row)
  const draft = formatDraft(row)

  return (
    <li>
      <button
        className={cn(
          'flex w-full min-w-0 flex-col gap-1 rounded-md border px-3 py-2 text-left transition-colors',
          active
            ? 'border-primary/50 bg-primary/10'
            : 'border-transparent bg-(--ui-bg-quaternary)/40 hover:border-(--ui-stroke-secondary) hover:bg-(--chrome-action-hover)'
        )}
        data-all-question-id={row.id}
        onClick={onSelect}
        type="button"
      >
        <span className="flex min-w-0 items-start justify-between gap-2">
          <span className="min-w-0 flex-1 whitespace-pre-wrap break-words text-sm font-medium text-foreground">
            {row.question}
          </span>
          <Badge className="shrink-0" size="xs" variant={pillVariant(status)}>
            {statusLabel(status)}
          </Badge>
        </span>
        <span className="flex flex-wrap items-center gap-x-1.5 text-xs text-muted-foreground">
          <span className={row.secret_kind && row.secret_facts.name ? 'font-mono' : undefined}>{metaFor(row)}</span>
          {draft.trim() ? (
            <>
              <span aria-hidden>·</span>
              <span className="truncate">
                {text.list.draft} {draft}
              </span>
            </>
          ) : null}
        </span>
      </button>
    </li>
  )
}

function SessionGroupSection({
  activeQuestionId,
  group,
  onOpenSession,
  onSelectQuestion
}: {
  activeQuestionId: null | string
  group: SessionQuestionGroup
  onOpenSession?: (sessionId: string) => void
  onSelectQuestion: (questionId: string) => void
}) {
  const title = displayTitle(group)

  return (
    <section
      className="min-w-0 rounded-lg border border-(--ui-stroke-secondary) bg-(--ui-bg-secondary)/60"
      data-session-group={group.root_session_id}
    >
      <header className="flex min-w-0 flex-wrap items-center justify-between gap-2 border-b border-(--ui-stroke-secondary) px-3 py-2">
        <div className="flex min-w-0 items-center gap-2">
          <span className="inline-flex shrink-0 items-center text-amber-500">
            <RaisedHandIcon size={14} />
          </span>
          <h2 className="min-w-0 truncate text-sm font-semibold text-foreground" title={title}>
            {title}
          </h2>
          <Badge size="xs" variant="muted">
            {group.open_count}
          </Badge>
          {group.pinned ? (
            <Badge size="xs" variant="muted">
              {text.allPage.pinned}
            </Badge>
          ) : null}
          {group.archived ? (
            <Badge size="xs" variant="muted">
              {text.allPage.archived}
            </Badge>
          ) : null}
        </div>
        {onOpenSession ? (
          <Button onClick={() => onOpenSession(group.session_id)} size="micro" type="button" variant="ghost">
            <Codicon name="go-to-file" size="0.75rem" />
            {text.allPage.openChat}
          </Button>
        ) : null}
      </header>
      <ul className="grid min-w-0 gap-1.5 p-2">
        {group.questions.map(row => (
          <SessionQuestionItem
            active={activeQuestionId === row.id}
            key={row.id}
            onSelect={() => onSelectQuestion(row.id)}
            row={row}
          />
        ))}
      </ul>
    </section>
  )
}

export function AllQuestionsPage({
  onOpenSession
}: {
  onOpenSession?: (sessionId: string) => void
} = {}) {
  const groups = useValue($allQuestions)
  const status = useValue($allQuestionsStatus)
  const detailId = useValue($detailId)
  const [sortMode, setSortMode] = useState<SortMode>('session')
  const [query, setQuery] = useState('')

  useEffect(() => {
    void refreshAllQuestions()
  }, [])

  useEffect(() => {
    if (!detailId) {
      return
    }

    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key !== 'Escape') {
        return
      }

      event.preventDefault()
      event.stopPropagation()
      closeDetail()
    }

    window.addEventListener('keydown', onKeyDown, true)

    return () => window.removeEventListener('keydown', onKeyDown, true)
  }, [detailId])

  const visibleGroups = useMemo(
    () => sortSessionGroups(filterGroups(groups, query), sortMode),
    [groups, query, sortMode]
  )

  const totalOpen = useMemo(() => groups.reduce((sum, group) => sum + group.open_count, 0), [groups])

  const activeGroup = useMemo(
    () => (detailId ? groups.find(group => group.questions.some(row => row.id === detailId)) : undefined),
    [detailId, groups]
  )

  const loading = (status === 'idle' || status === 'loading') && groups.length === 0
  const hasDetail = Boolean(detailId && activeGroup)

  return (
    <div className="flex h-full min-h-0 flex-col" data-testid="all-questions-page">
      <div className="shrink-0 border-b border-(--ui-stroke-secondary) px-4 py-3">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex min-w-0 items-center gap-2">
            <span className="inline-flex shrink-0 items-center text-amber-500">
              <RaisedHandIcon size={16} />
            </span>
            <h1 className="truncate text-base font-semibold text-foreground">{text.allPage.title}</h1>
            {totalOpen > 0 ? (
              <Badge size="xs" variant="muted">
                {text.allPage.summary(totalOpen, groups.length)}
              </Badge>
            ) : null}
          </div>
          <Button onClick={() => void refreshAllQuestions()} size="micro" type="button" variant="ghost">
            <Codicon name="refresh" size="0.75rem" />
            {text.allPage.refresh}
          </Button>
        </div>

        <div className="mt-2.5 flex flex-wrap items-center gap-2">
          <Input
            aria-label={text.allPage.searchPlaceholder}
            className="h-8 min-w-44 flex-1"
            onChange={event => setQuery(event.target.value)}
            placeholder={text.allPage.searchPlaceholder}
            value={query}
          />
          <div className="flex shrink-0 items-center gap-1" role="group">
            {([
              ['session', text.allPage.sortSession],
              ['newest', text.allPage.sortNewest],
              ['count', text.allPage.sortCount]
            ] as const).map(([mode, label]) => (
              <Button
                aria-pressed={sortMode === mode}
                key={mode}
                onClick={() => setSortMode(mode)}
                size="micro"
                type="button"
                variant={sortMode === mode ? 'secondary' : 'ghost'}
              >
                {label}
              </Button>
            ))}
          </div>
        </div>
      </div>

      {status === 'error' && groups.length === 0 ? (
        <div className="grid min-h-0 flex-1 place-items-center p-4" data-testid="all-questions-error">
          <ErrorState title={text.list.unavailable}>
            <Button onClick={() => void refreshAllQuestions()} size="sm" type="button" variant="secondary">
              {text.list.tryAgain}
            </Button>
          </ErrorState>
        </div>
      ) : loading ? (
        <div className="grid min-h-0 flex-1 content-start gap-3 p-4" data-testid="all-questions-skeleton">
          {[0, 1, 2].map(index => (
            <Skeleton className="h-24 w-full" key={index} />
          ))}
        </div>
      ) : groups.length === 0 ? (
        <div className="grid min-h-0 flex-1 place-items-center p-4">
          <EmptyState description={text.allPage.emptyBody} title={text.allPage.emptyTitle} />
        </div>
      ) : (
        <div
          className={cn(
            'grid min-h-0 flex-1',
            hasDetail && 'md:grid-cols-[minmax(0,1fr)_minmax(20rem,26rem)]'
          )}
        >
          <div className={cn('min-h-0 overflow-y-auto p-4', hasDetail && 'hidden md:block')}>
            {visibleGroups.length === 0 ? (
              <EmptyState description={text.allPage.noMatchesBody} title={text.allPage.noMatchesTitle} />
            ) : (
              <div className="grid min-w-0 gap-3">
                {visibleGroups.map(group => (
                  <SessionGroupSection
                    activeQuestionId={detailId}
                    group={group}
                    key={group.root_session_id}
                    onOpenSession={onOpenSession}
                    onSelectQuestion={openQuestion}
                  />
                ))}
              </div>
            )}
          </div>

          {hasDetail && activeGroup ? (
            <div
              className="min-h-0 overflow-hidden md:border-l md:border-(--ui-stroke-secondary)"
              data-testid="all-questions-detail"
            >
              <QuestionDetail
                backLabel={text.allPage.backToAll}
                key={detailId}
                onOpenSession={onOpenSession ? () => onOpenSession(activeGroup.session_id) : undefined}
                sessionTitle={displayTitle(activeGroup)}
              />
            </div>
          ) : null}
        </div>
      )}
    </div>
  )
}
