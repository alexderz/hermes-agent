/**
 * Hermes-wide open questions page mounted at `/questions` (ROUTES_AREA).
 * Lists every open question across all sessions in the active profile,
 * grouped by Project -> Session with open counts, collapsible groups,
 * Project (A-Z) or Newest sorting, inline answering via QuestionDetail,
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
import { useEffect, useMemo, useRef, useState } from 'react'

import type { QuestionRow, SessionQuestionGroup } from './api'
import { QuestionDetail } from './detail'
import { statusLabel, text } from './i18n'
import { RaisedHandIcon } from './icons'
import {
  $allQuestions,
  $allQuestionsStatus,
  $canCapture,
  $detailId,
  $includes,
  $localDrafts,
  $sessions,
  batchIdsWith,
  closeDetail,
  formatDraft,
  openQuestion,
  refreshAllQuestions,
  statusForRow,
  type StatusView
} from './store'

type SortMode = 'newest' | 'project'

export interface ProjectQuestionGroup {
  key: string
  latestQuestionAt: number
  name: string
  openCount: number
  sessions: SessionQuestionGroup[]
  unnamed: boolean
}

const NO_PROJECT_KEY = '__no_project__'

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

function compareProjects(left: ProjectQuestionGroup, right: ProjectQuestionGroup, mode: SortMode): number {
  if (mode === 'newest' && right.latestQuestionAt !== left.latestQuestionAt) {
    return right.latestQuestionAt - left.latestQuestionAt
  }

  if (left.unnamed !== right.unnamed) {
    return left.unnamed ? 1 : -1
  }

  const cmp = left.name.localeCompare(right.name, undefined, { numeric: true, sensitivity: 'base' })

  return cmp !== 0 ? cmp : left.key.localeCompare(right.key)
}

function sortSessions(sessions: readonly SessionQuestionGroup[], mode: SortMode): SessionQuestionGroup[] {
  const sorted = [...sessions]

  sorted.sort((left, right) => {
    if (mode === 'newest' && right.latest_question_at !== left.latest_question_at) {
      return right.latest_question_at - left.latest_question_at
    }

    return compareBySession(left, right)
  })

  return sorted
}

export function groupByProject(
  sessions: readonly SessionQuestionGroup[],
  mode: SortMode
): ProjectQuestionGroup[] {
  const buckets = new Map<string, ProjectQuestionGroup>()

  for (const session of sessions) {
    const rawName = (session.project_name ?? '').trim()
    const rawId = (session.project_id ?? '').trim()
    const unnamed = !rawName
    const key = unnamed ? NO_PROJECT_KEY : rawId || rawName.toLocaleLowerCase()
    const existing = buckets.get(key)

    if (existing) {
      existing.sessions.push(session)
      existing.openCount += session.open_count
      existing.latestQuestionAt = Math.max(existing.latestQuestionAt, session.latest_question_at)
    } else {
      buckets.set(key, {
        key,
        latestQuestionAt: session.latest_question_at,
        name: unnamed ? text.allPage.noProject : rawName,
        openCount: session.open_count,
        sessions: [session],
        unnamed
      })
    }
  }

  const projects = [...buckets.values()].map(project => ({
    ...project,
    sessions: sortSessions(project.sessions, mode)
  }))

  projects.sort((left, right) => compareProjects(left, right, mode))

  return projects
}

function filterGroups(groups: readonly SessionQuestionGroup[], query: string): SessionQuestionGroup[] {
  const needle = query.trim().toLocaleLowerCase()

  if (!needle) {
    return [...groups]
  }

  const matched: SessionQuestionGroup[] = []

  for (const group of groups) {
    const headerHit =
      (group.project_name ?? '').toLocaleLowerCase().includes(needle) ||
      group.title.toLocaleLowerCase().includes(needle) ||
      group.root_session_id.toLocaleLowerCase().includes(needle) ||
      group.session_id.toLocaleLowerCase().includes(needle)

    if (headerHit) {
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

function toggleKey(current: ReadonlySet<string>, key: string): Set<string> {
  const next = new Set(current)

  if (next.has(key)) {
    next.delete(key)
  } else {
    next.add(key)
  }

  return next
}

function nextVisibleQuestionId(
  orderedIds: readonly string[],
  currentId: string,
  excluding: readonly string[]
): null | string {
  const index = orderedIds.indexOf(currentId)

  // A pinned detail can outlive the row that opened it. The first remaining
  // question belongs to another chat — Send & Next must not jump there.
  if (index < 0) {
    return null
  }

  const skip = new Set([currentId, ...excluding])
  const wrapped = [...orderedIds.slice(index + 1), ...orderedIds.slice(0, index)]

  return wrapped.find(id => !skip.has(id)) ?? null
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
  collapsed,
  group,
  onOpenSession,
  onSelectQuestion,
  onToggleCollapse
}: {
  activeQuestionId: null | string
  collapsed: boolean
  group: SessionQuestionGroup
  onOpenSession?: (sessionId: string) => void
  onSelectQuestion: (questionId: string) => void
  onToggleCollapse: () => void
}) {
  const title = displayTitle(group)

  return (
    <section
      className="min-w-0 rounded-md border border-(--ui-stroke-secondary) bg-(--ui-bg-secondary)/60"
      data-session-group={group.root_session_id}
    >
      <header className="flex min-w-0 items-center justify-between gap-2 px-2.5 py-2">
        <button
          aria-expanded={!collapsed}
          className="flex min-w-0 flex-1 items-center gap-2 text-left hover:text-foreground"
          data-session-toggle={group.root_session_id}
          onClick={onToggleCollapse}
          type="button"
        >
          <Codicon
            className="shrink-0 text-muted-foreground"
            name={collapsed ? 'chevron-right' : 'chevron-down'}
            size="0.875rem"
          />
          <span className="inline-flex shrink-0 items-center text-amber-500">
            <RaisedHandIcon size={13} />
          </span>
          <h3 className="min-w-0 truncate text-sm font-medium text-foreground" title={title}>
            {title}
          </h3>
          <Badge className="shrink-0" size="xs" variant="muted">
            {group.open_count}
          </Badge>
          {group.pinned ? (
            <Badge className="shrink-0" size="xs" variant="muted">
              {text.allPage.pinned}
            </Badge>
          ) : null}
          {group.archived ? (
            <Badge className="shrink-0" size="xs" variant="muted">
              {text.allPage.archived}
            </Badge>
          ) : null}
        </button>
        {onOpenSession ? (
          <Button onClick={() => onOpenSession(group.session_id)} size="micro" type="button" variant="ghost">
            <Codicon name="go-to-file" size="0.75rem" />
            {text.allPage.openChat}
          </Button>
        ) : null}
      </header>
      {collapsed ? null : (
        <ul className="grid min-w-0 gap-1.5 border-t border-(--ui-stroke-secondary) p-2">
          {group.questions.map(row => (
            <SessionQuestionItem
              active={activeQuestionId === row.id}
              key={row.id}
              onSelect={() => onSelectQuestion(row.id)}
              row={row}
            />
          ))}
        </ul>
      )}
    </section>
  )
}

function ProjectGroupSection({
  activeQuestionId,
  collapsed,
  collapsedSessions,
  onOpenSession,
  onSelectQuestion,
  onToggleProject,
  onToggleSession,
  project
}: {
  activeQuestionId: null | string
  collapsed: boolean
  collapsedSessions: ReadonlySet<string>
  onOpenSession?: (sessionId: string) => void
  onSelectQuestion: (questionId: string) => void
  onToggleProject: () => void
  onToggleSession: (rootSessionId: string) => void
  project: ProjectQuestionGroup
}) {
  return (
    <section className="min-w-0" data-project-group={project.key}>
      <button
        aria-expanded={!collapsed}
        className="flex w-full min-w-0 items-center gap-2 rounded-md px-2 py-1.5 text-left hover:bg-(--chrome-action-hover)"
        data-project-toggle={project.key}
        onClick={onToggleProject}
        type="button"
      >
        <Codicon
          className="shrink-0 text-muted-foreground"
          name={collapsed ? 'chevron-right' : 'chevron-down'}
          size="0.875rem"
        />
        <Codicon
          className="shrink-0 text-muted-foreground"
          name={project.unnamed ? 'inbox' : 'folder'}
          size="0.875rem"
        />
        <h2
          className="min-w-0 truncate text-xs font-semibold tracking-wide text-muted-foreground uppercase"
          title={project.name}
        >
          {project.name}
        </h2>
        <Badge className="shrink-0" size="xs" variant="muted">
          {project.openCount}
        </Badge>
      </button>
      {collapsed ? null : (
        <div className="mt-1.5 grid min-w-0 gap-2 pl-2">
          {project.sessions.map(group => (
            <SessionGroupSection
              activeQuestionId={activeQuestionId}
              collapsed={collapsedSessions.has(group.root_session_id)}
              group={group}
              key={group.root_session_id}
              onOpenSession={onOpenSession}
              onSelectQuestion={onSelectQuestion}
              onToggleCollapse={() => onToggleSession(group.root_session_id)}
            />
          ))}
        </div>
      )}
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
  useValue($includes)
  useValue($localDrafts)
  const [sortMode, setSortMode] = useState<SortMode>('project')
  const [query, setQuery] = useState('')
  const [collapsedProjects, setCollapsedProjects] = useState<ReadonlySet<string>>(() => new Set())
  const [collapsedSessions, setCollapsedSessions] = useState<ReadonlySet<string>>(() => new Set())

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

  const visibleProjects = useMemo(
    () => groupByProject(filterGroups(groups, query), sortMode),
    [groups, query, sortMode]
  )

  const visibleQuestionIds = useMemo(
    () => visibleProjects.flatMap(project => project.sessions.flatMap(session => session.questions.map(row => row.id))),
    [visibleProjects]
  )

  const totalOpen = useMemo(() => groups.reduce((sum, group) => sum + group.open_count, 0), [groups])

  const activeGroup = useMemo(
    () => (detailId ? groups.find(group => group.questions.some(row => row.id === detailId)) : undefined),
    [detailId, groups]
  )
  // A list refresh can omit the open question for a turn (counts event, empty
  // snapshot) without the user leaving it. Keep the last group so the detail
  // does not fall back to the list until Back/Escape actually clears detailId.
  const pinnedGroup = useRef<SessionQuestionGroup | undefined>(undefined)

  if (activeGroup) {
    pinnedGroup.current = activeGroup
  }

  if (!detailId) {
    pinnedGroup.current = undefined
  }

  const shownGroup = activeGroup ?? (detailId ? pinnedGroup.current : undefined)

  const nextAfterSendId = detailId ? nextVisibleQuestionId(visibleQuestionIds, detailId, batchIdsWith(detailId)) : null

  const loading = (status === 'idle' || status === 'loading') && groups.length === 0
  const hasDetail = Boolean(detailId && shownGroup)

  const activeHeader = shownGroup
    ? shownGroup.project_name?.trim()
      ? `${shownGroup.project_name.trim()} · ${displayTitle(shownGroup)}`
      : displayTitle(shownGroup)
    : undefined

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
              ['project', text.allPage.sortProject],
              ['newest', text.allPage.sortNewest]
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

      {/* A failed refresh must not replace a pinned detail with the full-page error. */}
      {status === 'error' && groups.length === 0 && !hasDetail ? (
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
      ) : groups.length === 0 && !hasDetail ? (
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
            {visibleProjects.length === 0 ? (
              <EmptyState description={text.allPage.noMatchesBody} title={text.allPage.noMatchesTitle} />
            ) : (
              <div className="grid min-w-0 gap-4">
                {visibleProjects.map(project => (
                  <ProjectGroupSection
                    activeQuestionId={detailId}
                    collapsed={collapsedProjects.has(project.key)}
                    collapsedSessions={collapsedSessions}
                    key={project.key}
                    onOpenSession={onOpenSession}
                    onSelectQuestion={openQuestion}
                    onToggleProject={() => setCollapsedProjects(current => toggleKey(current, project.key))}
                    onToggleSession={sid => setCollapsedSessions(current => toggleKey(current, sid))}
                    project={project}
                  />
                ))}
              </div>
            )}
          </div>

          {hasDetail && shownGroup ? (
            <div
              className="min-h-0 overflow-hidden md:border-l md:border-(--ui-stroke-secondary)"
              data-testid="all-questions-detail"
            >
              <QuestionDetail
                backLabel={text.allPage.backToAll}
                hasNextAfterSend={nextAfterSendId !== null}
                key={detailId}
                onAfterSend={() => {
                  if (nextAfterSendId) {
                    openQuestion(nextAfterSendId)
                  } else {
                    closeDetail()
                  }
                }}
                onOpenSession={onOpenSession ? () => onOpenSession(shownGroup.session_id) : undefined}
                onSendAndOpen={
                  onOpenSession
                    ? () => {
                        closeDetail()
                        onOpenSession(shownGroup.session_id)
                      }
                    : undefined
                }
                sessionTitle={activeHeader}
              />
            </div>
          ) : null}
        </div>
      )}
    </div>
  )
}
