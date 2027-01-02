/**
 * Linked settlement outcome card for Project Chat (General). Informational
 * settlements stay a quiet, click-to-expand "Thread settled" line;
 * consequential settlements state what was decided or changed directly, with
 * provenance to the locked thread, evidence refs and Follow up. A cross-project
 * handoff renders a direct link to the destination project's own color-coded
 * chat — the thread itself never transfers.
 */

import { Badge, Button, Codicon, host, useValue } from '@hermes/plugin-sdk'
import { type ReactNode, useState } from 'react'

import { $projectsFollowUpRequests, followUpFromSettlement, openProjectsThread } from './store'
import type { ProjectsThread, ProjectsThreadHandoff } from './types'

const SAFE_COLOR = /^(?:#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8})|(?:rgb|rgba|hsl|hsla)\(\s*[0-9.%,\s/+-]+\))$/
const HERMES_PROJECT_LINK = /^hermes:\/\/project\/([A-Za-z0-9_-]+)\/chat(?:\?([A-Za-z0-9._~%&=+-]*))?$/
const APP_PATH_LINK = /^\/[A-Za-z0-9._~%/+-]*(?:\?[A-Za-z0-9._~%&=+-]*)?$/

/** A color is used only when it is a plain hex/rgb/hsl literal — never `url(...)`. */
export function safeProjectColor(color?: null | string): string | undefined {
  const value = color?.trim()

  if (!value || !SAFE_COLOR.test(value)) {
    return undefined
  }

  return value
}

export interface HandoffTarget {
  href: string
  /** Validated session id of the destination project's owner chat, when present. */
  sessionId?: string
  /** Internal app path for explicit non-`/project/` routes. */
  path: string
}

function queryParam(query: string | undefined, name: string): string | undefined {
  if (!query) {
    return undefined
  }

  for (const pair of query.split('&')) {
    const index = pair.indexOf('=')
    const rawKey = index === -1 ? pair : pair.slice(0, index)
    const rawValue = index === -1 ? '' : pair.slice(index + 1)

    if (rawKey !== name || !rawValue) {
      continue
    }

    try {
      const decoded = decodeURIComponent(rawValue)
      return /^[A-Za-z0-9._:+-]+$/.test(decoded) ? decoded : undefined
    } catch {
      return undefined
    }
  }

  return undefined
}

/**
 * Validate a handoff destination link. Accepts an internal app path or the
 * backend's `hermes://project/<id>/chat?...` link; anything else (external
 * URL, `url(...)`, traversal, control characters) is refused.
 */
export function resolveHandoffLink(link: string): HandoffTarget | null {
  const value = link.trim()

  if (!value || /\s/.test(value)) {
    return null
  }

  const hasControl = [...value].some(char => {
    const code = char.charCodeAt(0)
    return code < 0x20 || code === 0x7f
  })
  const lower = value.toLowerCase()
  const isHermes = value.startsWith('hermes://')

  if (
    hasControl ||
    value.includes('..') ||
    lower.includes('%2e%2e') ||
    lower.includes('%2e.') ||
    lower.includes('.%2e') ||
    lower.includes('%2f') ||
    lower.includes('%5c') ||
    value.includes('\\') ||
    (!isHermes && value.includes('//'))
  ) {
    return null
  }

  const hermesMatch = HERMES_PROJECT_LINK.exec(value)

  if (hermesMatch) {
    const sessionId = queryParam(hermesMatch[2], 'session')
    return {
      href: value,
      path: `/${value.slice('hermes://'.length)}`,
      ...(sessionId ? { sessionId } : {})
    }
  }

  if (value.includes(':')) {
    return null
  }

  if (!APP_PATH_LINK.test(value)) {
    return null
  }

  return { href: value, path: value }
}

function folderBadge(thread: ProjectsThread): ReactNode {
  if (!thread.suggestedFolder) {
    return null
  }

  return (
    <Badge
      className="min-w-0 truncate"
      data-testid="projects-settlement-folder"
      size="xs"
      title={thread.suggestedFolder}
      variant="muted"
    >
      {thread.suggestedFolder}
    </Badge>
  )
}

function HandoffLink({
  handoff,
  onOpenDestination
}: {
  handoff: ProjectsThreadHandoff
  onOpenDestination?: (path: string) => void
}): ReactNode {
  const target = resolveHandoffLink(handoff.destinationChatLink)
  const color = safeProjectColor(handoff.targetProjectColor)
  const label = handoff.targetProjectLabel.trim() || handoff.targetProjectId
  const targetSessionId = handoff.targetChatId.trim() || target?.sessionId || ''
  const openDestination = () => {
    if (!target) {
      return
    }

    if (targetSessionId) {
      if (typeof host.openSession === 'function') {
        void host.openSession(targetSessionId)
      }
      return
    }

    if (!target.path.startsWith('/project/')) {
      const navigate = onOpenDestination ?? host.navigate
      navigate(target.path)
    }
  }
  const swatch = color ? (
    <span
      aria-hidden
      className="inline-block size-2 shrink-0 rounded-full"
      data-color={color}
      data-testid="projects-handoff-swatch"
      style={{ backgroundColor: color }}
    />
  ) : null
  const className =
    'inline-flex max-w-full items-center gap-1.5 rounded-[3px] border border-(--ui-stroke-secondary) bg-(--ui-bg-quaternary)/40 px-1.5 py-0.5 text-xs font-medium text-foreground transition-colors hover:bg-(--chrome-action-hover)'

  if (!target) {
    return (
      <span
        className="inline-flex max-w-full items-center gap-1.5 text-xs text-muted-foreground"
        data-safe="false"
        data-testid="projects-handoff-link"
      >
        {swatch}
        <span className="min-w-0 truncate">{label} chat</span>
      </span>
    )
  }

  return (
    <a
      className={className}
      data-safe="true"
      data-testid="projects-handoff-link"
      href={target.href}
      onClick={event => {
        event.preventDefault()
        openDestination()
      }}
    >
      {swatch}
      <span className="min-w-0 truncate">Open {label} chat</span>
    </a>
  )
}

export function SettlementCard({
  onOpenDestination,
  onOpenThread,
  thread
}: {
  onOpenDestination?: (path: string) => void
  onOpenThread?: (thread: ProjectsThread) => void
  thread: ProjectsThread
}): ReactNode {
  const [expanded, setExpanded] = useState(false)
  const followUpRequests = useValue($projectsFollowUpRequests)
  const followUp = followUpRequests[thread.threadSessionId]
  const followUpPending = Boolean(followUp?.pending)
  const settlement = thread.settlement

  if (!settlement) {
    return null
  }

  const openThread = () => (onOpenThread ?? openProjectsThread)(thread)
  const outcome = settlement.outcome.trim()
  const evidence = settlement.evidenceRefs ?? []
  const handoff = settlement.handoff

  if (!settlement.consequential) {
    return (
      <div className="flex flex-col gap-1 text-xs" data-consequential="false" data-testid="projects-settlement-card">
        <button
          aria-expanded={expanded}
          className="flex w-full cursor-pointer items-center gap-1.5 text-left text-muted-foreground transition-colors hover:text-foreground"
          data-testid="projects-settlement-toggle"
          onClick={() => setExpanded(open => !open)}
          type="button"
        >
          <Codicon aria-hidden name={expanded ? 'chevron-down' : 'chevron-right'} size="0.75rem" />
          <span>Thread settled</span>
        </button>
        {expanded ? (
          <div className="flex flex-col gap-1 pl-4" data-testid="projects-settlement-body">
            <p className="whitespace-pre-wrap text-foreground">{outcome}</p>
            <div className="flex flex-wrap items-center gap-2">
              <Button
                data-testid="projects-settlement-provenance"
                onClick={openThread}
                size="xs"
                type="button"
                variant="text"
              >
                Open settled thread
              </Button>
              {folderBadge(thread)}
            </div>
            {handoff ? <HandoffLink handoff={handoff} onOpenDestination={onOpenDestination} /> : null}
          </div>
        ) : null}
      </div>
    )
  }

  return (
    <div
      className="flex flex-col gap-1.5 rounded-md border border-(--ui-stroke-secondary) bg-(--ui-bg-quaternary)/40 p-2 text-xs"
      data-consequential="true"
      data-testid="projects-settlement-card"
    >
      <div className="flex items-center gap-1.5 font-medium">
        <Codicon aria-hidden name="lock" size="0.75rem" />
        <span>Thread settled</span>
      </div>
      <p className="whitespace-pre-wrap text-foreground" data-testid="projects-settlement-outcome">
        {outcome}
      </p>
      <div className="flex flex-wrap items-center gap-2">
        <Button
          data-testid="projects-settlement-provenance"
          onClick={openThread}
          size="xs"
          type="button"
          variant="text"
        >
          Open settled thread
        </Button>
        {folderBadge(thread)}
      </div>
      {evidence.length > 0 ? (
        <ul className="flex flex-wrap gap-1" data-testid="projects-settlement-evidence">
          {evidence.map(ref => (
            <li key={ref}>
              <Badge size="xs" variant="outline">
                {ref}
              </Badge>
            </li>
          ))}
        </ul>
      ) : null}
      {handoff ? <HandoffLink handoff={handoff} onOpenDestination={onOpenDestination} /> : null}
      <div className="flex flex-wrap items-center gap-2">
        <Button
          aria-busy={followUpPending || undefined}
          disabled={followUpPending}
          onClick={() => void followUpFromSettlement(thread.threadSessionId)}
          size="sm"
          type="button"
          variant="secondary"
        >
          {followUpPending ? 'Following up…' : 'Follow up'}
        </Button>
        {followUp?.error ? (
          <span
            className="min-w-0 truncate text-destructive"
            data-testid="projects-follow-up-error"
            role="alert"
            title={followUp.error}
          >
            {followUp.error}
          </span>
        ) : null}
      </div>
    </div>
  )
}
