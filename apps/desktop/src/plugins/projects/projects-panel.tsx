/**
 * The one unified right-side Projects panel: Stage 1 ships **Work** and
 * **Threads** as tabs over the same pane (`projects:panel`), so Stage 3 can add
 * a **Questions** tab without renaming the pane.
 *
 * Work shows active supervised outcomes, the responsible supervisor and
 * assignee, the last material change, what happens next or what the item waits
 * on (truthful quota / external / question / operator waits), evidence refs,
 * and an independent "Needs input" indicator linked to Questions (count only —
 * question content and secrets never enter this pane).
 *
 * Threads shows open and settled linked threads, message counts, suggested
 * folder reference, lock state, and click-only open / follow-up navigation.
 *
 * Rows are fixed height and tabular so updates never move the layout; there is
 * no auto-paging. Renders nothing while there are no threads and no work items.
 */

import { Badge, Button, Codicon, host, useValue } from '@hermes/plugin-sdk'
import { type ReactNode, useState } from 'react'

import { messageCountLabel } from './message-footer'
import {
  $projectsFollowUpRequests,
  $projectsThreads,
  $projectsWorkItems,
  followUpFromSettlement,
  openProjectsThread
} from './store'
import type { ProjectsThread, ProjectsWaitKind, ProjectsWorkItem, ProjectsWorkStatus } from './types'

export type ProjectsPanelTab = 'threads' | 'work'

/** Ordered tab list; Stage 3 appends Questions as a third entry. */
export const PROJECTS_PANEL_TABS: readonly { id: ProjectsPanelTab; label: string }[] = [
  { id: 'work', label: 'Work' },
  { id: 'threads', label: 'Threads' }
]

export function waitLabel(waitKind: ProjectsWaitKind): null | string {
  switch (waitKind) {
    case 'quota':
      return 'Waiting on quota'

    case 'external':
      return 'Waiting on external'

    case 'question':
      return 'Waiting on answer'

    case 'operator':
      return 'Waiting on operator'

    default:
      return null
  }
}

export function workStatusLabel(status: ProjectsWorkStatus): string {
  switch (status) {
    case 'active':
      return 'Active'

    case 'waiting':
      return 'Waiting'

    case 'blocked':
      return 'Blocked'

    case 'done':
      return 'Done'
  }
}

function statusVariant(status: ProjectsWorkStatus): 'destructive' | 'muted' | 'success' | 'warn' {
  switch (status) {
    case 'active':
      return 'success'

    case 'waiting':
      return 'warn'

    case 'blocked':
      return 'destructive'

    case 'done':
      return 'muted'
  }
}

function WorkRow({ item }: { item: ProjectsWorkItem }): ReactNode {
  const wait = waitLabel(item.waitKind)

  return (
    <li
      className="flex h-32 flex-col gap-1 overflow-hidden border-b border-(--ui-stroke-tertiary) px-3 py-2 text-xs"
      data-assignment-id={item.assignmentId}
      data-testid="projects-work-item"
    >
      <div className="flex min-w-0 items-center gap-2">
        <span className="min-w-0 flex-1 truncate font-medium" title={item.outcome}>
          {item.outcome}
        </span>
        <Badge data-testid="projects-work-status" size="xs" variant={statusVariant(item.status)}>
          {workStatusLabel(item.status)}
        </Badge>
      </div>
      <div className="flex min-w-0 items-center gap-1.5 text-muted-foreground">
        <span className="min-w-0 truncate">Supervisor: {item.supervisorTitle}</span>
        <span aria-hidden>·</span>
        <span className="min-w-0 truncate">Assignee: {item.assigneeTitle}</span>
        <span className="ml-auto shrink-0 tabular-nums">Attempt {item.attempt}</span>
      </div>
      <div className="min-w-0 truncate text-muted-foreground">Last change: {item.lastMaterialChange}</div>
      <div className="flex min-w-0 items-center gap-1.5">
        {wait ? (
          <Badge data-testid="projects-work-wait" size="xs" variant="warn">
            {wait}
          </Badge>
        ) : null}
        <span className="min-w-0 flex-1 truncate" title={item.nextOrWait}>
          {item.nextOrWait}
        </span>
      </div>
      <div className="flex min-w-0 items-center gap-1.5">
        {item.needsUser ? (
          <button
            aria-label={
              item.linkedQuestionCount > 0
                ? `Needs input · ${item.linkedQuestionCount} linked ${item.linkedQuestionCount === 1 ? 'question' : 'questions'}`
                : 'Needs input'
            }
            className="inline-flex shrink-0 cursor-pointer items-center gap-1 rounded-[3px] bg-amber-500/10 px-1.5 py-px text-[0.65rem] font-medium text-amber-600 dark:text-amber-300"
            data-testid="projects-needs-user"
            onClick={() => host.navigate('/questions')}
            type="button"
          >
            <Codicon aria-hidden name="comment-discussion" size="0.625rem" />
            <span>Needs input</span>
            {item.linkedQuestionCount > 0 ? <span className="tabular-nums">{item.linkedQuestionCount}</span> : null}
          </button>
        ) : null}
        {item.evidenceRefs.length > 0 ? (
          <span
            className="min-w-0 flex-1 truncate text-muted-foreground"
            data-testid="projects-work-evidence"
            title={item.evidenceRefs.join(' · ')}
          >
            {item.evidenceRefs.join(' · ')}
          </span>
        ) : null}
      </div>
    </li>
  )
}

function ThreadRow({ showProject, thread }: { showProject: boolean; thread: ProjectsThread }): ReactNode {
  const followUpRequests = useValue($projectsFollowUpRequests)
  const followUp = followUpRequests[thread.threadSessionId]
  const followUpPending = Boolean(followUp?.pending)
  const settled = thread.state === 'settled'
  const count = messageCountLabel(thread.messageCount)
  const stateLabel = settled ? 'Settled' : 'Open'

  return (
    <li
      className="flex h-16 items-center gap-2 overflow-hidden border-b border-(--ui-stroke-tertiary) px-3 py-2 text-xs"
      data-project-id={thread.projectId}
      data-state={thread.state}
      data-testid="projects-thread-row"
    >
      <button
        aria-label={`Open ${settled ? 'settled ' : ''}thread · ${count}`}
        className="flex min-w-0 flex-1 cursor-pointer flex-col gap-0.5 text-left"
        data-testid="projects-thread-open"
        onClick={() => openProjectsThread(thread)}
        type="button"
      >
        <span className="flex min-w-0 items-center gap-1.5">
          <Codicon aria-hidden name={settled ? 'lock' : 'comment-discussion'} size="0.75rem" />
          <span className="min-w-0 truncate font-medium">{count}</span>
          <Badge data-testid="projects-thread-state" size="xs" variant={settled ? 'muted' : 'default'}>
            {stateLabel}
          </Badge>
          {showProject ? <span className="min-w-0 truncate text-muted-foreground">{thread.projectId}</span> : null}
        </span>
        {followUp?.error ? (
          <span
            className="min-w-0 truncate text-destructive"
            data-testid="projects-follow-up-error"
            role="alert"
            title={followUp.error}
          >
            {followUp.error}
          </span>
        ) : thread.suggestedFolder ? (
          <span
            className="min-w-0 truncate text-muted-foreground"
            data-testid="projects-thread-folder"
            title={thread.suggestedFolder}
          >
            {thread.suggestedFolder}
          </span>
        ) : (
          <span className="min-w-0 truncate text-muted-foreground">{thread.anchorMessageId}</span>
        )}
      </button>
      {settled ? (
        <Button
          aria-busy={followUpPending || undefined}
          data-testid="projects-thread-follow-up"
          disabled={followUpPending}
          onClick={() => void followUpFromSettlement(thread.threadSessionId)}
          size="xs"
          type="button"
          variant="secondary"
        >
          {followUpPending ? 'Following up…' : 'Follow up'}
        </Button>
      ) : null}
    </li>
  )
}

export function ProjectsPanel({ projectId }: { projectId?: string } = {}): ReactNode {
  const allThreads = useValue($projectsThreads)
  const allWorkItems = useValue($projectsWorkItems)
  const workItems = projectId ? allWorkItems.filter(item => item.projectId === projectId) : allWorkItems
  const threads = projectId ? allThreads.filter(thread => thread.projectId === projectId) : allThreads
  const [selectedTab, setSelectedTab] = useState<ProjectsPanelTab>(() => (workItems.length > 0 ? 'work' : 'threads'))
  const tab: ProjectsPanelTab =
    selectedTab === 'work' && workItems.length === 0 && threads.length > 0
      ? 'threads'
      : selectedTab === 'threads' && threads.length === 0 && workItems.length > 0
        ? 'work'
        : selectedTab

  if (workItems.length === 0 && threads.length === 0) {
    return null
  }

  return (
    <aside className="flex h-full min-h-0 flex-col overflow-hidden" data-testid="projects-panel">
      <header className="flex shrink-0 items-center gap-2 border-b border-(--ui-stroke-secondary) px-3 py-2 text-xs font-medium">
        <Codicon aria-hidden name="project" size="0.8125rem" />
        <span>Projects</span>
      </header>
      <div
        aria-label="Projects sections"
        className="flex shrink-0 items-center gap-1 border-b border-(--ui-stroke-secondary) px-2 py-1"
        role="tablist"
      >
        {PROJECTS_PANEL_TABS.map(entry => (
          <button
            aria-controls={`projects-panel-${entry.id}`}
            aria-selected={tab === entry.id}
            className={
              tab === entry.id
                ? 'inline-flex cursor-pointer items-center gap-1 rounded-[3px] bg-(--ui-bg-quaternary) px-2 py-1 text-xs font-medium text-foreground'
                : 'inline-flex cursor-pointer items-center gap-1 rounded-[3px] px-2 py-1 text-xs text-muted-foreground hover:bg-(--chrome-action-hover) hover:text-foreground'
            }
            data-testid={`projects-tab-${entry.id}`}
            id={`projects-tab-${entry.id}`}
            key={entry.id}
            onClick={() => setSelectedTab(entry.id)}
            role="tab"
            type="button"
          >
            <span>{entry.label}</span>
            <span className="tabular-nums text-muted-foreground">
              {entry.id === 'work' ? workItems.length : threads.length}
            </span>
          </button>
        ))}
      </div>
      {tab === 'work' ? (
        <div
          aria-labelledby="projects-tab-work"
          className="min-h-0 flex-1 overflow-y-auto"
          data-testid="projects-work-section"
          id="projects-panel-work"
          role="tabpanel"
        >
          {workItems.length > 0 ? (
            <ul>
              {workItems.map(item => (
                <WorkRow item={item} key={item.assignmentId} />
              ))}
            </ul>
          ) : (
            <p className="px-3 py-2 text-xs text-muted-foreground" data-testid="projects-work-empty">
              No active work
            </p>
          )}
        </div>
      ) : (
        <div
          aria-labelledby="projects-tab-threads"
          className="min-h-0 flex-1 overflow-y-auto"
          data-testid="projects-threads-section"
          id="projects-panel-threads"
          role="tabpanel"
        >
          {threads.length > 0 ? (
            <ul>
              {threads.map(thread => (
                <ThreadRow key={thread.threadSessionId} showProject={!projectId} thread={thread} />
              ))}
            </ul>
          ) : (
            <p className="px-3 py-2 text-xs text-muted-foreground" data-testid="projects-threads-empty">
              No linked threads
            </p>
          )}
        </div>
      )}
    </aside>
  )
}
